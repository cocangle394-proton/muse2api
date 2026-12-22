"""Auto-approve: POST /admin/approve (approve.py + app wiring).

Run: python tests/test_auto_approve.py   (or: pytest tests/test_auto_approve.py)

Covers, without a browser or network:
- thread normalization: full link vs bare id, both normalized to
  https://muse.ai/thread/<uuid>; anything else (wrong host, wrong
  path, non-uuid id, and especially a chat title) is a ValueError.
- the button priority picker: Always allow wins when the menu offers
  it; falls back Allow -> Allow for this task -> Allow once -> Connect,
  then the primary button; Deny is never picked.
- card classification on the real card shapes seen live 2026-12-21
  (Tailscale card, muse2api card, collapsed "A task needs review").
- the endpoint through the real ASGI app: auth, required account_id,
  400 for unknown/disabled/cookie-less accounts and bad threads,
  409 for a busy account, and a stubbed run returning the result —
  with GEN_LOCK and the account lease released afterwards.
- the full orchestration against a scripted fake CDP page: chat
  summon -> card surfaces in the thread -> Always allow; then the
  home panel (Review -> wait -> Always allow) ends clear; an empty
  panel returns no approvals; a thread that does not load (e.g. it
  belongs to another account) lands in `failed` and the panel pass
  still runs.
"""
import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
HOME = tempfile.TemporaryDirectory(prefix="muse-approve-test-")
os.environ.update(MUSE2API_HOME=HOME.name, MUSE2API_PROFILE_ROOT=HOME.name,
                  MUSE2API_KEY="approve-test-key", MUSE2API_AUTO_UPDATE="0")
import app  # noqa: E402
import approve  # noqa: E402

AUTH = {"Authorization": "Bearer approve-test-key"}
UUID = "3a1a206b-8d49-4c1a-9e0a-1234567890ab"
THREAD_URL = f"https://muse.ai/thread/{UUID}"


async def asgi_post(path: str, payload: dict, headers: dict[str, str] | None = None):
    """POST through the real ASGI app so auth, validation and headers all run."""
    body = json.dumps(payload).encode("utf-8")
    req_headers = [(b"content-type", b"application/json"),
                   (b"content-length", str(len(body)).encode("ascii"))]
    for k, v in (headers or {}).items():
        req_headers.append((k.lower().encode("ascii"), v.encode("utf-8")))
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
             "method": "POST", "scheme": "http", "path": path,
             "raw_path": path.encode("ascii"), "query_string": b"", "root_path": "",
             "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 18610),
             "headers": req_headers}
    sent, out = [False], {"status": 0, "headers": {}, "body": b""}
    done = asyncio.Event()

    async def receive():
        if sent[0]:
            await done.wait()
            return {"type": "http.disconnect"}
        sent[0] = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(msg):
        if msg["type"] == "http.response.start":
            out["status"] = msg["status"]
            out["headers"] = {k.decode().lower(): v.decode() for k, v in msg["headers"]}
        elif msg["type"] == "http.response.body":
            out["body"] += msg.get("body", b"")
            if not msg.get("more_body", False):
                done.set()

    await app.app(scope, receive, send)
    return out


# ------------------------- thread normalization -------------------------

class NormalizeThreadTests(unittest.TestCase):
    def test_full_link_is_accepted(self):
        self.assertEqual(approve.normalize_thread(THREAD_URL), THREAD_URL)

    def test_full_link_is_canonicalized(self):
        url = ("https://muse.ai/thread/3A1A206B-8D49-4C1A-9E0A-1234567890AB/"
               "?foo=bar#frag")
        self.assertEqual(approve.normalize_thread(url), THREAD_URL)

    def test_bare_id_becomes_full_link(self):
        self.assertEqual(approve.normalize_thread(UUID), THREAD_URL)
        self.assertEqual(approve.normalize_thread(UUID.upper()), THREAD_URL)

    def test_empty_is_none(self):
        self.assertIsNone(approve.normalize_thread(None))
        self.assertIsNone(approve.normalize_thread(""))
        self.assertIsNone(approve.normalize_thread("   "))

    def test_wrong_host_is_rejected(self):
        with self.assertRaises(ValueError) as cm:
            approve.normalize_thread(f"https://example.com/thread/{UUID}")
        self.assertIn("muse.ai", str(cm.exception))

    def test_www_host_is_rejected(self):
        with self.assertRaises(ValueError):
            approve.normalize_thread(f"https://www.muse.ai/thread/{UUID}")

    def test_thread_new_is_not_a_thread(self):
        with self.assertRaises(ValueError):
            approve.normalize_thread("https://muse.ai/thread/new")

    def test_non_uuid_path_is_rejected(self):
        with self.assertRaises(ValueError):
            approve.normalize_thread("https://muse.ai/thread/not-a-uuid")

    def test_bare_non_uuid_is_rejected(self):
        with self.assertRaises(ValueError):
            approve.normalize_thread("abc123")

    def test_chat_title_is_rejected_with_a_clear_message(self):
        # A chat title is not an identifier — Boss, 2026-12-21.
        with self.assertRaises(ValueError) as cm:
            approve.normalize_thread("I can't directly query http")
        self.assertIn("chat title", str(cm.exception))
        self.assertIn("thread link", str(cm.exception))


# ------------------------- button priority -------------------------

class PickButtonTests(unittest.TestCase):
    def test_always_allow_wins(self):
        pick = approve.pick_button(["Allow once", "Always allow"], "Allow for this task")
        self.assertEqual(pick, {"button": "Always allow", "source": "menu",
                                "always": True})

    def test_falls_back_in_priority_order(self):
        self.assertEqual(
            approve.pick_button(["Allow", "Allow once"], None)["button"], "Allow")
        self.assertEqual(
            approve.pick_button(["Allow for this task"], None)["button"],
            "Allow for this task")
        self.assertEqual(
            approve.pick_button(["Allow once"], None)["button"], "Allow once")

    def test_empty_menu_falls_back_to_primary(self):
        pick = approve.pick_button([], "Allow for this task")
        self.assertEqual(pick, {"button": "Allow for this task",
                                "source": "primary", "always": False})

    def test_no_menu_no_primary_is_none(self):
        self.assertIsNone(approve.pick_button([], None))
        self.assertIsNone(approve.pick_button(["Deny"], None))

    def test_deny_is_never_picked(self):
        # Deny in the menu is ignored even when it is the only item;
        # the primary still wins over it.
        self.assertEqual(
            approve.pick_button(["Deny", "Allow"], None)["button"], "Allow")
        self.assertEqual(
            approve.pick_button(["Deny"], "Allow")["button"], "Allow")
        self.assertIsNone(approve.pick_button(["Deny"], "Deny"))

    def test_whitespace_and_suffixes_are_tolerated(self):
        pick = approve.pick_button(["  Always   allow  "], None)
        self.assertEqual(pick["button"], "Always allow")
        self.assertTrue(pick["always"])
        self.assertEqual(
            approve.pick_button(["Always allow (2)"], None)["button"],
            "Always allow (2)")

    def test_connect_is_picked_last(self):
        # Boss, 2026-12-22: many cards offer Connect instead of Allow.
        pick = approve.pick_button([], "Connect")
        self.assertEqual(pick, {"button": "Connect", "source": "primary",
                                "always": False})
        self.assertEqual(
            approve.pick_button(["Connect"], None)["button"], "Connect")
        # Allow once still beats Connect; Allow beats it from the menu.
        self.assertEqual(
            approve.pick_button(["Connect", "Allow once"], None)["button"],
            "Allow once")
        self.assertEqual(
            approve.pick_button(["Allow"], "Connect")["button"], "Allow")
        # "Connect to ..." variants match by prefix.
        pick = approve.pick_button([], "Connect to Google Drive")
        self.assertEqual(pick["button"], "Connect to Google Drive")
        self.assertEqual(pick["source"], "primary")
        # Deny still never wins over Connect.
        self.assertEqual(
            approve.pick_button(["Deny"], "Connect")["button"], "Connect")


# ------------------------- card classification -------------------------

TAILSCALE_CARD = {"label": "Approval request for Tailscale",
                  "text": "Allow Muse4 to join a Tailscale network in Tailscale? "
                          "Muse4 wants to connect this device to your Tailscale network.",
                  "buttons": ["Allow", "More allow options", "Deny"]}
MUSE2API_CARD = {"label": "Approval request for Shell command",
                 "text": "Allow Muse4 to access muse2api? Muse4 wants to check "
                         "which models are available on the muse2api server.",
                 "buttons": ["Allow for this task", "More allow options", "Deny"]}
CONNECT_CARD = {"label": "Approval request for Google Drive",
                "text": "Connect Muse to Google Drive? Muse wants to access "
                        "your Google Drive.",
                "buttons": ["Connect", "Deny"]}
CONNECT_TO_CARD = {"label": "Approval request for Google Drive",
                   "text": "Connect Muse to Google Drive? Muse wants to access "
                           "your Google Drive.",
                   "buttons": ["Connect to Google Drive", "Deny"]}
COLLAPSED_CARD = {"label": None, "text": "A task needs review Review",
                  "buttons": ["Review"]}


class CardClassificationTests(unittest.TestCase):
    def test_real_cards_are_approvable(self):
        self.assertTrue(approve.is_approvable(TAILSCALE_CARD))
        self.assertTrue(approve.is_approvable(MUSE2API_CARD))

    def test_connect_cards_are_approvable(self):
        self.assertTrue(approve.is_approvable(CONNECT_CARD))
        self.assertTrue(approve.is_approvable(CONNECT_TO_CARD))

    def test_collapsed_summary_is_not_approvable(self):
        self.assertFalse(approve.is_approvable(COLLAPSED_CARD))
        self.assertTrue(approve.is_collapsed(COLLAPSED_CARD))
        self.assertFalse(approve.is_collapsed(TAILSCALE_CARD))

    def test_card_title_prefers_the_label(self):
        self.assertEqual(approve.card_title(TAILSCALE_CARD),
                         "Approval request for Tailscale")
        self.assertTrue(approve.card_title(COLLAPSED_CARD).startswith("A task"))


class AuditLogTests(unittest.TestCase):
    def test_jsonl_lines_carry_the_click(self):
        with tempfile.TemporaryDirectory() as d:
            approve.audit_log(d, {"event": "approved", "account_id": "a1",
                                  "account_label": "acc1", "thread": THREAD_URL,
                                  "title": "Approval request for Tailscale",
                                  "button": "Always allow", "always": True,
                                  "surface": "panel"})
            lines = Path(d, approve.AUDIT_FILENAME).read_text().splitlines()
            self.assertEqual(len(lines), 1)
            rec = json.loads(lines[0])
            self.assertEqual(rec["button"], "Always allow")
            self.assertTrue(rec["always"])
            self.assertEqual(rec["surface"], "panel")
            self.assertIn("ts", rec)


# ------------------------- endpoint (ASGI, run stubbed) -------------------------

class ApproveEndpointTests(unittest.TestCase):
    def setUp(self):
        app.store.accounts = []
        app.store.tasks = {}
        self.acc = app.store.add_account({"hatch_sess": "s"}, "acc1")
        self.no_cookies = app.store.add_account({}, "empty")
        self.run_calls: list[dict] = []

        def fake_run(engine, account, thread_url=None, summon=None,
                     proxy=None, data_dir=None):
            self.run_calls.append({"account_id": account["id"],
                                   "thread_url": thread_url,
                                   "summon": summon})
            return {"account_id": account["id"],
                    "account_label": account.get("label"),
                    "thread": thread_url, "approved": [], "remaining": 0,
                    "failed": [], "tab_reused": False}

        self._patch = patch.object(app, "run_auto_approve", side_effect=fake_run)
        self._patch.start()
        self.addCleanup(self._patch.stop)

    def _post(self, payload, headers=AUTH):
        return asyncio.run(asgi_post("/admin/approve", payload, headers))

    def test_happy_path_normalizes_bare_thread_id(self):
        res = self._post({"account_id": "acc1", "thread": UUID})
        self.assertEqual(res["status"], 200, res["body"])
        body = json.loads(res["body"])
        self.assertEqual(body["thread"], THREAD_URL)
        self.assertEqual(body["approved"], [])
        self.assertEqual(body["remaining"], 0)
        self.assertEqual(len(self.run_calls), 1)
        self.assertEqual(self.run_calls[0]["thread_url"], THREAD_URL)
        self.assertEqual(self.run_calls[0]["summon"], approve.DEFAULT_SUMMON)
        # Locks are released after the call.
        self.assertFalse(app.GEN_LOCK.locked())
        self.assertNotIn(self.acc["id"], app.ACCOUNT_POOL.busy_accounts)

    def test_pinned_by_id_and_custom_summon(self):
        res = self._post({"account_id": self.acc["id"], "summon": "approve it"})
        self.assertEqual(res["status"], 200, res["body"])
        self.assertEqual(self.run_calls[0]["account_id"], self.acc["id"])
        self.assertEqual(self.run_calls[0]["summon"], "approve it")
        self.assertIsNone(self.run_calls[0]["thread_url"])

    def test_no_auth_is_401(self):
        res = self._post({"account_id": "acc1"}, headers={})
        self.assertEqual(res["status"], 401, res["body"])
        self.assertEqual(self.run_calls, [])

    def test_missing_account_id_is_422(self):
        res = self._post({"thread": UUID})
        self.assertEqual(res["status"], 422, res["body"])
        self.assertEqual(self.run_calls, [])

    def test_unknown_account_is_400_and_never_runs(self):
        res = self._post({"account_id": "no-such-account"})
        self.assertEqual(res["status"], 400, res["body"])
        self.assertEqual(self.run_calls, [])

    def test_disabled_account_is_400(self):
        self.acc["enabled"] = False
        res = self._post({"account_id": "acc1"})
        self.assertEqual(res["status"], 400, res["body"])
        self.assertEqual(self.run_calls, [])

    def test_cookie_less_account_is_400(self):
        res = self._post({"account_id": "empty"})
        self.assertEqual(res["status"], 400, res["body"])
        self.assertEqual(self.run_calls, [])

    def test_chat_title_thread_is_400_with_a_clear_message(self):
        res = self._post({"account_id": "acc1",
                          "thread": "I can't directly query http"})
        self.assertEqual(res["status"], 400, res["body"])
        self.assertIn("chat title", res["body"].decode())
        self.assertEqual(self.run_calls, [])

    def test_wrong_host_thread_is_400(self):
        res = self._post({"account_id": "acc1",
                          "thread": f"https://example.com/thread/{UUID}"})
        self.assertEqual(res["status"], 400, res["body"])
        self.assertEqual(self.run_calls, [])

    def test_busy_account_is_409(self):
        app.ACCOUNT_POOL.busy_accounts.add(self.acc["id"])
        self.addCleanup(app.ACCOUNT_POOL.busy_accounts.discard, self.acc["id"])
        res = self._post({"account_id": "acc1"})
        self.assertEqual(res["status"], 409, res["body"])
        self.assertEqual(self.run_calls, [])
        self.assertFalse(app.GEN_LOCK.locked())


# ------------------------- orchestration (scripted fake page) -------------------------

class FakePage:
    """A scripted muse.ai page: serves scan/menu/rect answers and applies
    the state transitions a real click would cause (Review expands the
    panel, clicking Always allow clears the card)."""

    def __init__(self, scenario="panel"):
        self.scenario = scenario
        self.url = "https://muse.ai/thread/new"
        self.navigated: list[str] = []
        self.clicks: list[str] = []
        self._last_target: str | None = None
        self.panel_expanded = False
        self.panel_card_clicked = False
        self.panel_has_card = scenario in ("panel", "thread", "wrong-thread")
        self.thread_summoned = False
        self.thread_card_clicked = False
        self.composer_ok = scenario != "wrong-thread"
        self.menu_items = ["Always allow"]

    def send(self, method, params=None):
        if method == "Page.navigate":
            self.url = params["url"]
            self.navigated.append(params["url"])
        elif (method == "Input.dispatchMouseEvent"
                and params.get("type") == "mouseReleased"):
            t = self._last_target
            if t:
                self.clicks.append(t)
            if t == "review":
                self.panel_expanded = True
            elif t in ("menu-item", "primary"):
                if self.url.startswith("https://muse.ai/thread/"):
                    self.thread_card_clicked = True
                else:
                    self.panel_card_clicked = True
        return {}

    def js(self, expr):
        if "APPROVE_SCAN" in expr:
            return json.dumps(self._scan())
        if "APPROVE_MENU" in expr:
            return json.dumps(self.menu_items)
        if "APPROVE_RECT" in expr:
            if "menuitem" in expr:
                self._last_target = "menu-item"
            elif "data-hatch-approval-primary-action" in expr:
                self._last_target = "primary"
            elif 'aria-label="More allow options"' in expr:
                self._last_target = "dropdown"
            elif "Review" in expr:
                self._last_target = "review"
            else:
                self._last_target = "other"
            return json.dumps({"x": 100, "y": 100})
        if "document.querySelector('textarea')" in expr:
            return self.composer_ok
        return None

    def _scan(self):
        if self.url.startswith("https://muse.ai/thread/"):
            cards = []
            if self.thread_summoned and not self.thread_card_clicked:
                cards.append(dict(MUSE2API_CARD))
            return {"panel": False, "sectionText": None, "cards": cards}
        cards = []
        if self.panel_has_card and not self.panel_card_clicked:
            if self.panel_expanded:
                cards.append(dict(TAILSCALE_CARD))
            cards.append(dict(COLLAPSED_CARD))
        return {"panel": bool(cards), "sectionText": None, "cards": cards}


class StubEngine:
    """Minimal engine stand-in: a manual tab around the fake page, and
    send/poll helpers that pretend the Muse answers the summon.

    Mirrors the real engine: open_manual_chat returns only a JSON-safe
    summary (no "page" key) and the live page lives in the stored
    record, reachable via get_manual_page."""

    def __init__(self, page, reused=False):
        self.page = None
        self._page = page
        self._reused = reused
        self.sent: list[str] = []
        self.closed: list[str] = []

    def open_manual_chat(self, cookies, expires=None, account_id=None,
                         proxy=None, wait_timeout=60.0):
        return {"account_id": account_id, "target_id": "target-1",
                "ready": True, "reused": self._reused,
                "url": "https://muse.ai/thread/new"}

    def get_manual_page(self, account_id=None):
        return self._page

    def close_manual_chat(self, account_id=None, target_id=None):
        self.closed.append(account_id)
        return True

    def _send(self, prompt):
        self.sent.append(prompt)
        self._page.thread_summoned = True
        return "clicked"

    def _poll_chat(self):
        if self._page.thread_summoned:
            return (1, "Here are the pending approvals.", False)
        return (0, "", False)

    def _scroll_bottom(self):
        return None


def _fake_sleep_factory():
    calls: list[float] = []

    def sleep(seconds):
        calls.append(seconds)

    sleep.calls = calls  # type: ignore[attr-defined]
    return sleep


class OrchestrationTests(unittest.TestCase):
    def _run(self, scenario, thread_url=None):
        page = FakePage(scenario)
        engine = StubEngine(page)
        account = {"id": "acc-1", "label": "acc1",
                   "cookies": {"hatch_sess": "s"}, "cookies_exp": {}}
        sleep = _fake_sleep_factory()
        with tempfile.TemporaryDirectory() as d:
            result = approve.run_auto_approve(
                engine, account, thread_url=thread_url,
                summon=approve.DEFAULT_SUMMON, data_dir=d,
                timeout=300.0, sleep=sleep)
            audit = Path(d, approve.AUDIT_FILENAME)
            lines = (audit.read_text().splitlines() if audit.exists() else [])
        return result, page, engine, sleep, lines

    def test_panel_only_flow_approves_with_always_allow(self):
        result, page, engine, sleep, lines = self._run("panel")
        self.assertEqual(result["remaining"], 0, result)
        self.assertEqual(result["failed"], [])
        self.assertEqual(result["approved"], [
            {"title": "Approval request for Tailscale", "button": "Always allow",
             "always": True, "surface": "panel"}])
        # Review was clicked to expand, then the dropdown, then Always allow.
        self.assertEqual(page.clicks, ["review", "dropdown", "menu-item"])
        self.assertIn("https://muse.ai/", page.navigated)
        self.assertEqual(engine.closed, ["acc-1"])
        # The 8s wait after Review really happened (a 3s wait was proven
        # too short on the live account).
        self.assertIn(approve.REVIEW_WAIT, sleep.calls)
        self.assertTrue(any(json.loads(ln).get("event") == "approved"
                            for ln in lines))
        self.assertTrue(any(json.loads(ln).get("event") == "run"
                            for ln in lines))

    def test_empty_panel_returns_no_approvals(self):
        result, page, engine, sleep, lines = self._run("empty")
        self.assertEqual(result["approved"], [])
        self.assertEqual(result["remaining"], 0)
        self.assertEqual(result["failed"], [])
        self.assertEqual(page.clicks, [])

    def test_thread_flow_summons_then_clicks_in_chat_then_panel(self):
        result, page, engine, sleep, lines = self._run("thread", THREAD_URL)
        self.assertEqual(result["remaining"], 0, result)
        self.assertEqual(result["failed"], [])
        self.assertEqual(
            [a["surface"] for a in result["approved"]], ["chat", "panel"])
        self.assertTrue(all(a["button"] == "Always allow"
                            for a in result["approved"]))
        self.assertTrue(all(a["always"] for a in result["approved"]))
        self.assertEqual(engine.sent, [approve.DEFAULT_SUMMON])
        self.assertIn(THREAD_URL, page.navigated)
        self.assertIn("review", page.clicks)

    def test_wrong_account_thread_is_failed_not_a_crash(self):
        # The thread never loads in this account's tab: the chat step
        # fails into `failed`, and the panel pass still runs.
        orig = approve._wait_for_composer
        approve._wait_for_composer = (  # keep the suite fast: short probe
            lambda page, timeout=15.0, sleep=None: orig(page, timeout=0.5,
                                                        sleep=sleep))
        try:
            result, page, engine, sleep, lines = self._run("wrong-thread",
                                                           THREAD_URL)
        finally:
            approve._wait_for_composer = orig
        self.assertEqual(result["remaining"], 0, result)
        self.assertEqual(len(result["failed"]), 1)
        self.assertEqual(result["failed"][0]["surface"], "chat")
        self.assertIn("another account", result["failed"][0]["reason"])
        # The panel card was still approved afterwards.
        self.assertEqual(len(result["approved"]), 1)
        self.assertEqual(result["approved"][0]["surface"], "panel")

    def test_reused_tab_is_driven_via_stored_page_and_left_open(self):
        # Regression: the first version read rec["page"] from
        # open_manual_chat, but the real engine returns only a JSON-safe
        # summary (no "page" key) — the live endpoint 500'd on every
        # call. The page must come from get_manual_page, and a reused
        # tab (someone else's open tab) must be left open afterwards.
        page = FakePage("panel")
        engine = StubEngine(page, reused=True)
        account = {"id": "acc-1", "label": "acc1",
                   "cookies": {"hatch_sess": "s"}, "cookies_exp": {}}
        sleep = _fake_sleep_factory()
        with tempfile.TemporaryDirectory() as d:
            result = approve.run_auto_approve(
                engine, account, summon=approve.DEFAULT_SUMMON,
                data_dir=d, timeout=300.0, sleep=sleep)
        self.assertEqual(result["tab_reused"], True)
        self.assertEqual(result["remaining"], 0, result)
        self.assertEqual(result["failed"], [])
        self.assertEqual(len(result["approved"]), 1)
        self.assertEqual(result["approved"][0]["button"], "Always allow")
        self.assertEqual(engine.closed, [],
                         "a reused tab must be left open, not closed")


if __name__ == "__main__":
    unittest.main(verbosity=2)
