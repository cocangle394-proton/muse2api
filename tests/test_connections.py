"""Accept a Muse Network invite: POST /admin/connections (connect.py + app wiring).

Run: python tests/test_connections.py   (or: pytest tests/test_connections.py)

Covers, without a browser or network:
- invite-link validation: only https://muse.ai/peer/accept with a
  non-empty fragment token is accepted (canonicalized); http, another
  host, another path, a missing/empty fragment or an empty value is a
  ValueError. The real invite link / token is NEVER used here — tests
  use https://muse.ai/peer/accept#pc1.TEST.
- the Accept-button picker: only a visible, enabled "Accept"/"Confirm"
  is ever returned; "Decline", "Not now" and disabled/invisible
  buttons are never picked.
- the endpoint through the real ASGI app: auth, required account_id /
  invite_link, 400 for unknown/disabled/cookie-less accounts and bad
  invite links, 409 for a busy account, and a stubbed run returning
  the result — with GEN_LOCK and the account lease released afterwards.
- the full orchestration against a scripted fake CDP page shaped like
  the real invite page inspected live 2026-12-22 as acc9 (title
  "(1) Muse7", "Wants to connect with you", plain <button> Accept /
  Decline / Not now): happy path (Accept clicked, verified, tab
  closed); a second confirmation button (Accept -> Confirm); an
  expired link (no Accept -> failed, zero clicks); an already-connected
  page (no Accept -> reported, nothing clicked); a reused tab is
  driven via the stored page and left open; the audit log never
  contains the invite token.
"""
import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
HOME = tempfile.TemporaryDirectory(prefix="muse-connect-test-")
os.environ.update(MUSE2API_HOME=HOME.name, MUSE2API_PROFILE_ROOT=HOME.name,
                  MUSE2API_KEY="connect-test-key", MUSE2API_AUTO_UPDATE="0")
import app  # noqa: E402
import connect  # noqa: E402

AUTH = {"Authorization": "Bearer connect-test-key"}
FAKE_LINK = "https://muse.ai/peer/accept#pc1.TESTTOKEN123"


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


# ------------------------- invite-link validation -------------------------

class NormalizeInviteLinkTests(unittest.TestCase):
    def test_valid_link_is_accepted(self):
        self.assertEqual(connect.normalize_invite_link(FAKE_LINK), FAKE_LINK)

    def test_link_is_canonicalized(self):
        url = "HTTPS://MUSE.AI/peer/accept/?x=1#pc1.TESTTOKEN123"
        self.assertEqual(connect.normalize_invite_link(url), FAKE_LINK)

    def test_http_is_rejected(self):
        with self.assertRaises(ValueError):
            connect.normalize_invite_link(
                "http://muse.ai/peer/accept#pc1.TESTTOKEN123")

    def test_wrong_host_is_rejected(self):
        with self.assertRaises(ValueError) as cm:
            connect.normalize_invite_link(
                "https://example.com/peer/accept#pc1.TESTTOKEN123")
        self.assertIn("muse.ai", str(cm.exception))

    def test_www_host_is_rejected(self):
        with self.assertRaises(ValueError):
            connect.normalize_invite_link(
                "https://www.muse.ai/peer/accept#pc1.TESTTOKEN123")

    def test_other_path_is_rejected(self):
        with self.assertRaises(ValueError):
            connect.normalize_invite_link("https://muse.ai/thread/abc#frag")

    def test_missing_fragment_is_rejected(self):
        with self.assertRaises(ValueError):
            connect.normalize_invite_link("https://muse.ai/peer/accept")
        with self.assertRaises(ValueError):
            connect.normalize_invite_link("https://muse.ai/peer/accept#")

    def test_empty_is_rejected(self):
        with self.assertRaises(ValueError):
            connect.normalize_invite_link(None)
        with self.assertRaises(ValueError):
            connect.normalize_invite_link("   ")


# ------------------------- Accept-button picker -------------------------

def _scan(*labels, connected=False, wants=True, expired=False):
    return {"title": "(1) Muse7", "text": "Connect with Jim Kelyin",
            "buttons": [{"text": t, "disabled": False, "visible": True}
                        for t in labels],
            "markers": {"expired": expired, "already": False,
                        "connected": connected, "wants": wants}}


class FindAcceptButtonTests(unittest.TestCase):
    def test_accept_is_found(self):
        self.assertEqual(
            connect.find_accept_button(_scan("Decline", "Accept", "Not now")),
            "Accept")

    def test_confirm_is_found_when_accept_is_gone(self):
        self.assertEqual(connect.find_accept_button(_scan("Confirm")), "Confirm")

    def test_decline_and_not_now_are_never_picked(self):
        self.assertIsNone(
            connect.find_accept_button(_scan("Decline", "Not now")))
        self.assertIsNone(
            connect.find_accept_button(_scan("Decline", "Deny", "Cancel")))

    def test_disabled_or_invisible_accept_is_not_picked(self):
        scan = _scan("Accept")
        scan["buttons"][0]["disabled"] = True
        self.assertIsNone(connect.find_accept_button(scan))
        scan["buttons"][0]["disabled"] = False
        scan["buttons"][0]["visible"] = False
        self.assertIsNone(connect.find_accept_button(scan))

    def test_page_state_classifies_markers(self):
        self.assertTrue(connect.page_state(_scan(expired=True))["expired"])
        self.assertTrue(connect.page_state(
            _scan("Accept"))["accept"] == "Accept")
        self.assertTrue(connect.page_state(
            _scan(connected=True, wants=False))["connected"])


# ------------------------- endpoint (real ASGI app) -------------------------

class ConnectionsEndpointTests(unittest.TestCase):
    def setUp(self):
        app.store.accounts = []
        app.store.tasks = {}
        self.acc = app.store.add_account({"hatch_sess": "s"}, "acc1")
        self.no_cookies = app.store.add_account({}, "empty")
        self.run_calls: list[dict] = []

        def fake_run(engine, account, invite_link=None, proxy=None,
                     data_dir=None):
            self.run_calls.append({"account_id": account["id"],
                                   "invite_link": invite_link})
            return {"account_id": account["id"],
                    "account_label": account.get("label"),
                    "invite_link": invite_link, "accepted": True,
                    "button": "Accept", "verified": True, "failed": [],
                    "tab_reused": False}

        self._patch = patch.object(app, "run_accept_connection",
                                   side_effect=fake_run)
        self._patch.start()
        self.addCleanup(self._patch.stop)

    def _post(self, payload, headers=AUTH):
        return asyncio.run(asgi_post("/admin/connections", payload, headers))

    def test_happy_path(self):
        res = self._post({"account_id": "acc1", "invite_link": FAKE_LINK})
        self.assertEqual(res["status"], 200, res["body"])
        body = json.loads(res["body"])
        self.assertTrue(body["accepted"])
        self.assertEqual(body["button"], "Accept")
        self.assertEqual(len(self.run_calls), 1)
        self.assertEqual(self.run_calls[0]["invite_link"], FAKE_LINK)
        self.assertFalse(app.GEN_LOCK.locked())
        self.assertNotIn(self.acc["id"], app.ACCOUNT_POOL.busy_accounts)

    def test_pinned_by_id(self):
        res = self._post({"account_id": self.acc["id"],
                          "invite_link": FAKE_LINK})
        self.assertEqual(res["status"], 200, res["body"])
        self.assertEqual(self.run_calls[0]["account_id"], self.acc["id"])

    def test_no_auth_is_401(self):
        res = self._post({"account_id": "acc1", "invite_link": FAKE_LINK},
                         headers={})
        self.assertEqual(res["status"], 401, res["body"])
        self.assertEqual(self.run_calls, [])

    def test_missing_account_id_is_422(self):
        res = self._post({"invite_link": FAKE_LINK})
        self.assertEqual(res["status"], 422, res["body"])
        self.assertEqual(self.run_calls, [])

    def test_missing_invite_link_is_422(self):
        res = self._post({"account_id": "acc1"})
        self.assertEqual(res["status"], 422, res["body"])
        self.assertEqual(self.run_calls, [])

    def test_unknown_account_is_400_and_never_runs(self):
        res = self._post({"account_id": "no-such-account",
                          "invite_link": FAKE_LINK})
        self.assertEqual(res["status"], 400, res["body"])
        self.assertEqual(self.run_calls, [])

    def test_disabled_account_is_400(self):
        self.acc["enabled"] = False
        res = self._post({"account_id": "acc1", "invite_link": FAKE_LINK})
        self.assertEqual(res["status"], 400, res["body"])
        self.assertEqual(self.run_calls, [])

    def test_cookie_less_account_is_400(self):
        res = self._post({"account_id": "empty", "invite_link": FAKE_LINK})
        self.assertEqual(res["status"], 400, res["body"])
        self.assertEqual(self.run_calls, [])

    def test_wrong_host_invite_link_is_400(self):
        res = self._post({"account_id": "acc1",
                          "invite_link": "https://example.com/peer/accept#x"})
        self.assertEqual(res["status"], 400, res["body"])
        self.assertIn("muse.ai", res["body"].decode())
        self.assertEqual(self.run_calls, [])

    def test_http_invite_link_is_400(self):
        res = self._post({"account_id": "acc1",
                          "invite_link": "http://muse.ai/peer/accept#x"})
        self.assertEqual(res["status"], 400, res["body"])
        self.assertEqual(self.run_calls, [])

    def test_invite_link_without_token_is_400(self):
        res = self._post({"account_id": "acc1",
                          "invite_link": "https://muse.ai/peer/accept"})
        self.assertEqual(res["status"], 400, res["body"])
        self.assertEqual(self.run_calls, [])

    def test_busy_account_is_409(self):
        app.ACCOUNT_POOL.busy_accounts.add(self.acc["id"])
        self.addCleanup(app.ACCOUNT_POOL.busy_accounts.discard, self.acc["id"])
        res = self._post({"account_id": "acc1", "invite_link": FAKE_LINK})
        self.assertEqual(res["status"], 409, res["body"])
        self.assertEqual(self.run_calls, [])
        self.assertFalse(app.GEN_LOCK.locked())


# ------------------------- orchestration (scripted fake page) -------------------------

class FakePage:
    """A scripted /connections page shaped like the real invite page
    inspected live 2026-12-22 as acc9: title "(1) Muse7", an Accept /
    Decline / Not now button row, and a "Wants to connect" request that
    clears (and shows "Connected") once Accept is clicked."""

    def __init__(self, scenario="pending"):
        self.scenario = scenario
        self.url = "https://muse.ai/thread/new"
        self.navigated: list[str] = []
        self.clicks: list[str] = []
        self._last_target: str | None = None
        self.stage = 0  # confirm scenario: 0 = Accept, 1 = Confirm, 2 = done
        self.accepted = False

    def send(self, method, params=None):
        if method == "Page.navigate":
            # The invite link redirects to /connections.
            if params["url"].startswith("https://muse.ai/peer/accept"):
                self.url = "https://muse.ai/connections"
            else:
                self.url = params["url"]
            self.navigated.append(params["url"])
        elif (method == "Input.dispatchMouseEvent"
                and params.get("type") == "mouseReleased"):
            t = self._last_target
            if t:
                self.clicks.append(t)
            if t == "accept":
                if self.scenario == "confirm" and self.stage == 0:
                    self.stage = 1
                else:
                    self.accepted = True
            elif t == "confirm":
                self.accepted = True
                self.stage = 2
        return {}

    def js(self, expr):
        if "CONNECT_SCAN" in expr:
            return json.dumps(self._scan())
        if "CONNECT_RECT" in expr:
            if '"Confirm"' in expr or "'Confirm'" in expr:
                self._last_target = "confirm"
            elif '"Accept"' in expr or "'Accept'" in expr:
                self._last_target = "accept"
            else:
                self._last_target = "other"
            return json.dumps({"x": 100, "y": 100})
        return None

    def _scan(self):
        if self.scenario == "expired":
            return {"title": "(1) Muse7",
                    "text": "This invite link has expired.",
                    "buttons": [], "markers": {"expired": True, "already": False,
                                                "connected": False, "wants": False}}
        if self.scenario == "already":
            return {"title": "(1) Muse7",
                    "text": "Jim Kelyin is already connected with you.",
                    "buttons": [], "markers": {"expired": False, "already": True,
                                                "connected": True, "wants": False}}
        buttons = []
        if self.scenario == "confirm" and self.stage == 1:
            buttons.append({"text": "Confirm", "disabled": False, "visible": True})
        elif not self.accepted:
            buttons.append({"text": "Accept", "disabled": False, "visible": True})
        buttons.append({"text": "Decline", "disabled": False, "visible": True})
        buttons.append({"text": "Not now", "disabled": False, "visible": True})
        text = ("Connect with Jim Kelyin. Jim Kelyin wants to connect your "
                "Muses." if not self.accepted
                else "Jim Kelyin is now connected with you.")
        return {"title": "(1) Muse7", "text": text, "buttons": buttons,
                "markers": {"expired": False, "already": False,
                            "connected": self.accepted,
                            "wants": not self.accepted}}


class StubEngine:
    """Minimal engine stand-in: a manual tab around the fake page.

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


def _fake_sleep_factory():
    calls: list[float] = []

    def sleep(seconds):
        calls.append(seconds)

    sleep.calls = calls  # type: ignore[attr-defined]
    return sleep


class OrchestrationTests(unittest.TestCase):
    def _run(self, scenario, reused=False):
        page = FakePage(scenario)
        engine = StubEngine(page, reused=reused)
        account = {"id": "acc-1", "label": "acc1",
                   "cookies": {"hatch_sess": "s"}, "cookies_exp": {}}
        sleep = _fake_sleep_factory()
        with tempfile.TemporaryDirectory() as d:
            with patch.object(connect, "ACCEPT_WAIT", 0.5):
                result = connect.run_accept_connection(
                    engine, account, invite_link=FAKE_LINK,
                    data_dir=d, timeout=300.0, sleep=sleep)
            audit = Path(d, connect.AUDIT_FILENAME)
            lines = (audit.read_text().splitlines() if audit.exists() else [])
            audit_text = audit.read_text() if audit.exists() else ""
        return result, page, engine, sleep, lines, audit_text

    def test_happy_path_accepts_and_verifies(self):
        result, page, engine, sleep, lines, audit_text = self._run("pending")
        self.assertTrue(result["accepted"], result)
        self.assertEqual(result["button"], "Accept")
        self.assertTrue(result["verified"])
        self.assertEqual(result["failed"], [])
        self.assertEqual(page.clicks, ["accept"])
        self.assertIn(FAKE_LINK, page.navigated)
        self.assertEqual(page.url, "https://muse.ai/connections")
        self.assertEqual(engine.closed, ["acc-1"])
        # Decline / Not now were never clicked.
        self.assertNotIn("decline", page.clicks)
        self.assertNotIn("not now", page.clicks)
        # The invite token is never written to the audit log.
        self.assertNotIn("TESTTOKEN123", audit_text)
        self.assertTrue(any(json.loads(ln).get("event") == "accepted"
                            for ln in lines))
        self.assertTrue(any(json.loads(ln).get("event") == "run"
                            for ln in lines))

    def test_confirmation_round_clicks_confirm_too(self):
        result, page, engine, sleep, lines, _ = self._run("confirm")
        self.assertTrue(result["accepted"], result)
        self.assertEqual(result["button"], "Confirm")
        self.assertTrue(result["verified"])
        self.assertEqual(result["failed"], [])
        self.assertEqual(page.clicks, ["accept", "confirm"])

    def test_expired_link_fails_without_clicking(self):
        result, page, engine, sleep, lines, _ = self._run("expired")
        self.assertFalse(result["accepted"])
        self.assertIsNone(result["button"])
        self.assertEqual(len(result["failed"]), 1)
        self.assertIn("expired", result["failed"][0]["reason"])
        self.assertEqual(page.clicks, [])
        self.assertEqual(engine.closed, ["acc-1"])

    def test_already_connected_is_reported_without_clicking(self):
        result, page, engine, sleep, lines, _ = self._run("already")
        self.assertFalse(result["accepted"])
        self.assertEqual(len(result["failed"]), 1)
        self.assertIn("already connected", result["failed"][0]["reason"])
        self.assertEqual(page.clicks, [])

    def test_reused_tab_is_driven_via_stored_page_and_left_open(self):
        # Same regression as approve: open_manual_chat returns no "page"
        # key, so the page must come from get_manual_page, and a reused
        # tab (someone else's open tab) must be left open afterwards.
        result, page, engine, sleep, lines, _ = self._run("pending",
                                                          reused=True)
        self.assertTrue(result["tab_reused"])
        self.assertTrue(result["accepted"], result)
        self.assertEqual(result["failed"], [])
        self.assertEqual(engine.closed, [],
                         "a reused tab must be left open, not closed")


if __name__ == "__main__":
    unittest.main(verbosity=2)
