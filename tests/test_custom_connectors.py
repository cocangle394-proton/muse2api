"""Attach a Custom connector: POST /admin/connectors (custom_connectors.py + app wiring).

Run: python tests/test_custom_connectors.py   (or: pytest tests/test_custom_connectors.py)

Covers, without a browser or network:
- service validation: "github" / "supabase" and the full connector
  names "custom.muse-hub-github" / "custom.muse-hub-supabase" (case
  and whitespace tolerant); unknown, empty or missing service is a
  ValueError. api_key is required and non-empty (ValueError otherwise).
  Only fake keys are used here ("test-key-123") — never a real key.
- the button picker: only a visible, enabled "Continue" / "Add" /
  "Confirm" is ever returned ("Continue to GitHub" matches by prefix);
  "Decline", "Cancel", "Remove" and disabled/invisible buttons are
  never picked.
- the API-key input picker: password input mentioning "api" first,
  then any password input, then any input mentioning "api", then any
  mentioning "key", then any visible text input; invisible inputs are
  never picked. The scan never carries input values, only `filled`.
- the endpoint through the real ASGI app: auth, required account_id,
  400 for unknown/disabled/cookie-less accounts, unknown service and
  missing/empty api_key, 409 for a busy account, and a stubbed run
  returning the result — with GEN_LOCK and the account lease released
  afterwards.
- the full orchestration against a scripted fake CDP page shaped like
  the connect flow Boss described (a "Continue" button, then an
  API-key form with an "Add" button, then a "connected" state):
  happy path (Continue -> fill -> Add, verified, tab closed); the
  supabase URL is used for service="supabase"; a second confirmation
  button (Add -> Confirm); the React-setter fill failing and the
  click + Input.insertText fallback typing the key; an already
  connected page (success, zero clicks); no Continue button (failed,
  zero clicks); no API-key field after Continue (failed, Add never
  clicked); a reused tab is driven via the stored page and left open;
  the audit log never contains the key.

The live connect page has NOT been driven (2026-12-24) — the Continue
label, the API-key field selector, the Add label and the connected
sign are Boss's description plus fallbacks. These tests pin the
intended flow; live-test on acc8 (Muse6, pilot) before attaching to
any other account.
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
HOME = tempfile.TemporaryDirectory(prefix="muse-connectors-test-")
os.environ.update(MUSE2API_HOME=HOME.name, MUSE2API_PROFILE_ROOT=HOME.name,
                  MUSE2API_KEY="connectors-test-key", MUSE2API_AUTO_UPDATE="0")
import app  # noqa: E402
import custom_connectors as cc  # noqa: E402

AUTH = {"Authorization": "Bearer connectors-test-key"}
FAKE_KEY = "test-key-123"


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


# ------------------------- service / api_key validation -------------------------

class NormalizeServiceTests(unittest.TestCase):
    def test_short_names_are_accepted(self):
        self.assertEqual(cc.normalize_service("github"), "github")
        self.assertEqual(cc.normalize_service("supabase"), "supabase")

    def test_full_connector_names_are_accepted(self):
        self.assertEqual(cc.normalize_service("custom.muse-hub-github"),
                         "github")
        self.assertEqual(cc.normalize_service("custom.muse-hub-supabase"),
                         "supabase")

    def test_case_and_whitespace_are_tolerated(self):
        self.assertEqual(cc.normalize_service("  GitHub  "), "github")
        self.assertEqual(cc.normalize_service("CUSTOM.MUSE-HUB-SUPABASE"),
                         "supabase")

    def test_unknown_service_is_rejected(self):
        with self.assertRaises(ValueError):
            cc.normalize_service("slack")
        with self.assertRaises(ValueError):
            cc.normalize_service("custom.muse-hub-slack")

    def test_missing_or_empty_service_is_rejected(self):
        with self.assertRaises(ValueError):
            cc.normalize_service(None)
        with self.assertRaises(ValueError):
            cc.normalize_service("   ")


class ValidateApiKeyTests(unittest.TestCase):
    def test_valid_key_is_returned_stripped(self):
        self.assertEqual(cc.validate_api_key("  test-key-123  "),
                         "test-key-123")

    def test_missing_or_empty_key_is_rejected(self):
        with self.assertRaises(ValueError):
            cc.validate_api_key(None)
        with self.assertRaises(ValueError):
            cc.validate_api_key("")
        with self.assertRaises(ValueError):
            cc.validate_api_key("   ")


# ------------------------- button / input pickers -------------------------

def _scan(*labels, inputs=None, connected=False, already=False, error=False):
    return {"title": "Connect", "text": "Connect a custom connector",
            "buttons": [{"text": t, "disabled": False, "visible": True}
                        for t in labels],
            "inputs": inputs or [],
            "markers": {"connected": connected, "already": already,
                        "error": error}}


def _input(type_="password", name="api_key", placeholder="Enter API key",
           visible=True):
    return {"type": type_, "name": name, "id": "", "placeholder": placeholder,
            "aria": "", "filled": False, "visible": visible}


class FindButtonTests(unittest.TestCase):
    def test_continue_is_found(self):
        self.assertEqual(
            cc.find_button(_scan("Decline", "Continue", "Cancel"), ("Continue",)),
            "Continue")

    def test_continue_prefix_is_matched(self):
        self.assertEqual(
            cc.find_button(_scan("Continue to GitHub"), ("Continue",)),
            "Continue to GitHub")

    def test_add_and_confirm_are_found(self):
        self.assertEqual(cc.find_button(_scan("Cancel", "Add"), ("Add", "Confirm")),
                         "Add")
        self.assertEqual(cc.find_button(_scan("Confirm"), ("Add", "Confirm")),
                         "Confirm")

    def test_decline_cancel_remove_are_never_picked(self):
        self.assertIsNone(
            cc.find_button(_scan("Decline", "Cancel", "Remove"),
                           ("Continue",)))
        self.assertIsNone(
            cc.find_button(_scan("Decline", "Cancel", "Remove"),
                           ("Add", "Confirm")))
        self.assertIsNone(
            cc.find_button(_scan("Decline", "Deny"), ("Continue",)))

    def test_disabled_or_invisible_buttons_are_not_picked(self):
        scan = _scan("Continue")
        scan["buttons"][0]["disabled"] = True
        self.assertIsNone(cc.find_button(scan, ("Continue",)))
        scan["buttons"][0]["disabled"] = False
        scan["buttons"][0]["visible"] = False
        self.assertIsNone(cc.find_button(scan, ("Continue",)))

    def test_page_state_classifies_markers(self):
        self.assertTrue(cc.page_state(_scan(connected=True))["connected"])
        self.assertTrue(cc.page_state(_scan(already=True))["already"])
        self.assertTrue(cc.page_state(_scan(error=True))["error"])
        self.assertEqual(cc.page_state(_scan("Continue"))["continue"],
                         "Continue")


class FindApiKeyInputTests(unittest.TestCase):
    def test_password_input_mentioning_api_wins(self):
        scan = _scan(inputs=[_input(type_="text", name="q"),
                             _input(type_="password", name="api_key")])
        self.assertEqual(cc.find_api_key_input(scan)["name"], "api_key")

    def test_any_password_input_beats_a_text_input_mentioning_api(self):
        scan = _scan(inputs=[_input(type_="text", name="api_token"),
                             _input(type_="password", name="secret")])
        self.assertEqual(cc.find_api_key_input(scan)["name"], "secret")

    def test_text_input_with_api_key_placeholder_is_found(self):
        scan = _scan(inputs=[_input(type_="text", name="",
                                     placeholder="Enter your API key")])
        self.assertIsNotNone(cc.find_api_key_input(scan))

    def test_bare_text_input_is_the_last_fallback(self):
        scan = _scan(inputs=[_input(type_="text", name="field")])
        self.assertIsNotNone(cc.find_api_key_input(scan))

    def test_no_input_or_invisible_input_is_none(self):
        self.assertIsNone(cc.find_api_key_input(_scan()))
        self.assertIsNone(cc.find_api_key_input(
            _scan(inputs=[_input(visible=False)])))


# ------------------------- endpoint (real ASGI app) -------------------------

class ConnectorsEndpointTests(unittest.TestCase):
    def setUp(self):
        app.store.accounts = []
        app.store.tasks = {}
        self.acc = app.store.add_account({"hatch_sess": "s"}, "acc1")
        self.no_cookies = app.store.add_account({}, "empty")
        self.run_calls: list[dict] = []

        def fake_run(engine, account, service=None, api_key=None, proxy=None,
                     data_dir=None):
            self.run_calls.append({"account_id": account["id"],
                                   "service": service, "api_key": api_key})
            return {"account_id": account["id"],
                    "account_label": account.get("label"),
                    "service": service,
                    "connector": cc.SERVICES[service]["name"],
                    "attached": True, "button": "Add", "buttons": ["Add"],
                    "verified": True, "already": False, "failed": [],
                    "tab_reused": False}

        self._patch = patch.object(app, "run_attach_connector",
                                   side_effect=fake_run)
        self._patch.start()
        self.addCleanup(self._patch.stop)

    def _post(self, payload, headers=AUTH):
        return asyncio.run(asgi_post("/admin/connectors", payload, headers))

    def test_happy_path(self):
        res = self._post({"account_id": "acc1", "service": "github",
                          "api_key": FAKE_KEY})
        self.assertEqual(res["status"], 200, res["body"])
        body = json.loads(res["body"])
        self.assertTrue(body["attached"])
        self.assertEqual(body["service"], "github")
        self.assertEqual(body["connector"], "custom.muse-hub-github")
        self.assertEqual(len(self.run_calls), 1)
        self.assertEqual(self.run_calls[0]["service"], "github")
        self.assertEqual(self.run_calls[0]["api_key"], FAKE_KEY)
        self.assertFalse(app.GEN_LOCK.locked())
        self.assertNotIn(self.acc["id"], app.ACCOUNT_POOL.busy_accounts)

    def test_service_by_full_connector_name(self):
        res = self._post({"account_id": "acc1",
                          "service": "custom.muse-hub-supabase",
                          "api_key": FAKE_KEY})
        self.assertEqual(res["status"], 200, res["body"])
        self.assertEqual(self.run_calls[0]["service"], "supabase")

    def test_no_auth_is_401(self):
        res = self._post({"account_id": "acc1", "service": "github",
                          "api_key": FAKE_KEY}, headers={})
        self.assertEqual(res["status"], 401, res["body"])
        self.assertEqual(self.run_calls, [])

    def test_missing_account_id_is_422(self):
        res = self._post({"service": "github", "api_key": FAKE_KEY})
        self.assertEqual(res["status"], 422, res["body"])
        self.assertEqual(self.run_calls, [])

    def test_missing_service_is_400(self):
        res = self._post({"account_id": "acc1", "api_key": FAKE_KEY})
        self.assertEqual(res["status"], 400, res["body"])
        self.assertEqual(self.run_calls, [])

    def test_missing_api_key_is_400(self):
        res = self._post({"account_id": "acc1", "service": "github"})
        self.assertEqual(res["status"], 400, res["body"])
        self.assertEqual(self.run_calls, [])

    def test_empty_api_key_is_400(self):
        res = self._post({"account_id": "acc1", "service": "github",
                          "api_key": "   "})
        self.assertEqual(res["status"], 400, res["body"])
        self.assertEqual(self.run_calls, [])

    def test_unknown_service_is_400(self):
        res = self._post({"account_id": "acc1", "service": "slack",
                          "api_key": FAKE_KEY})
        self.assertEqual(res["status"], 400, res["body"])
        self.assertEqual(self.run_calls, [])

    def test_unknown_account_is_400_and_never_runs(self):
        res = self._post({"account_id": "no-such-account",
                          "service": "github", "api_key": FAKE_KEY})
        self.assertEqual(res["status"], 400, res["body"])
        self.assertEqual(self.run_calls, [])

    def test_disabled_account_is_400(self):
        self.acc["enabled"] = False
        res = self._post({"account_id": "acc1", "service": "github",
                          "api_key": FAKE_KEY})
        self.assertEqual(res["status"], 400, res["body"])
        self.assertEqual(self.run_calls, [])

    def test_cookie_less_account_is_400(self):
        res = self._post({"account_id": "empty", "service": "github",
                          "api_key": FAKE_KEY})
        self.assertEqual(res["status"], 400, res["body"])
        self.assertEqual(self.run_calls, [])

    def test_busy_account_is_409(self):
        app.ACCOUNT_POOL.busy_accounts.add(self.acc["id"])
        self.addCleanup(app.ACCOUNT_POOL.busy_accounts.discard, self.acc["id"])
        res = self._post({"account_id": "acc1", "service": "github",
                          "api_key": FAKE_KEY})
        self.assertEqual(res["status"], 409, res["body"])
        self.assertEqual(self.run_calls, [])
        self.assertFalse(app.GEN_LOCK.locked())


# ------------------------- orchestration (scripted fake page) -------------------------

class FakePage:
    """A scripted connect page shaped like the flow Boss described:
    a "Continue" button (plus Decline / Cancel / Remove that must never
    be clicked), then an API-key form with an "Add" button, then a
    "connected" state. Stage 0 = connect page, 1 = form, 2 = confirm
    (confirm scenario only), 3 = done."""

    def __init__(self, scenario="pending"):
        self.scenario = scenario
        self.url = "https://muse.ai/thread/new"
        self.navigated: list[str] = []
        self.clicks: list[str] = []
        self.typed: list[str] = []   # Input.insertText texts
        self.fills: list[str] = []   # CONNECTOR_FILL expressions
        self._last_target: str | None = None
        self.stage = 0
        self.attached = False
        self.filled = False

    def send(self, method, params=None):
        if method == "Page.navigate":
            self.url = params["url"]
            self.navigated.append(params["url"])
        elif method == "Input.insertText":
            self.typed.append(params.get("text", ""))
            self.filled = True
        elif (method == "Input.dispatchMouseEvent"
                and params.get("type") == "mouseReleased"):
            t = self._last_target
            if t:
                self.clicks.append(t)
            if t == "continue":
                self.stage = 1
            elif t == "add":
                if self.scenario == "confirm" and self.stage == 1:
                    self.stage = 2
                else:
                    self.attached = True
                    self.stage = 3
            elif t == "confirm":
                self.attached = True
                self.stage = 3
        return {}

    def js(self, expr):
        if "CONNECTOR_SCAN" in expr:
            return json.dumps(self._scan())
        if "CONNECTOR_FILL" in expr:
            self.fills.append(expr)
            if self.scenario == "setter-fails":
                return json.dumps(False)
            self.filled = True
            return json.dumps(True)
        if "CONNECTOR_RECT" in expr:
            if '"Continue"' in expr:
                self._last_target = "continue"
            elif '"Add"' in expr:
                self._last_target = "add"
            elif '"Confirm"' in expr:
                self._last_target = "confirm"
            elif "input" in expr:
                self._last_target = "api-input"
            else:
                self._last_target = "other"
            return json.dumps({"x": 100, "y": 100})
        return None

    def _scan(self):
        if self.scenario == "already":
            return {"title": "Connect",
                    "text": "custom.muse-hub-github is already connected to this account.",
                    "buttons": [{"text": "Remove", "disabled": False,
                                 "visible": True}],
                    "inputs": [],
                    "markers": {"connected": True, "already": True,
                                "error": False}}
        if self.scenario == "nocontinue":
            return {"title": "Connect",
                    "text": "Loading the connector…",
                    "buttons": [], "inputs": [],
                    "markers": {"connected": False, "already": False,
                                "error": False}}
        if self.stage == 0:
            buttons = [{"text": t, "disabled": False, "visible": True}
                       for t in ("Continue", "Decline", "Cancel", "Remove")]
            return {"title": "Connect",
                    "text": "Connect custom.muse-hub-github to Muse. Continue to add your API key.",
                    "buttons": buttons, "inputs": [],
                    "markers": {"connected": False, "already": False,
                                "error": False}}
        if self.stage == 1:
            inputs = [] if self.scenario == "noinput" else [
                {"type": "password", "name": "api_key", "id": "",
                 "placeholder": "Enter API key", "aria": "",
                 "filled": self.filled, "visible": True}]
            buttons = [{"text": t, "disabled": False, "visible": True}
                       for t in ("Add", "Cancel")]
            return {"title": "Connect",
                    "text": "Enter your API key for custom.muse-hub-github.",
                    "buttons": buttons, "inputs": inputs,
                    "markers": {"connected": False, "already": False,
                                "error": False}}
        if self.stage == 2:  # confirm scenario, after Add
            buttons = [{"text": t, "disabled": False, "visible": True}
                       for t in ("Confirm", "Cancel")]
            return {"title": "Connect",
                    "text": "Confirm adding custom.muse-hub-github?",
                    "buttons": buttons, "inputs": [],
                    "markers": {"connected": False, "already": False,
                                "error": False}}
        return {"title": "Connect",
                "text": "custom.muse-hub-github is now connected.",
                "buttons": [], "inputs": [],
                "markers": {"connected": True, "already": False,
                            "error": False}}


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
    def _run(self, scenario, service="github", reused=False):
        page = FakePage(scenario)
        engine = StubEngine(page, reused=reused)
        account = {"id": "acc-1", "label": "acc1",
                   "cookies": {"hatch_sess": "s"}, "cookies_exp": {}}
        sleep = _fake_sleep_factory()
        with tempfile.TemporaryDirectory() as d:
            with patch.object(cc, "CONTINUE_WAIT", 0.5), \
                 patch.object(cc, "INPUT_WAIT", 0.5):
                result = cc.run_attach_connector(
                    engine, account, service=service, api_key=FAKE_KEY,
                    data_dir=d, timeout=300.0, sleep=sleep)
            audit = Path(d, cc.AUDIT_FILENAME)
            audit_text = audit.read_text() if audit.exists() else ""
            lines = audit_text.splitlines() if audit_text else []
        return result, page, engine, sleep, lines, audit_text

    def test_happy_path_attaches_and_verifies(self):
        result, page, engine, sleep, lines, audit_text = self._run("pending")
        self.assertTrue(result["attached"], result)
        self.assertEqual(result["button"], "Add")
        self.assertEqual(result["buttons"], ["Continue", "Add"])
        self.assertTrue(result["verified"])
        self.assertFalse(result["already"])
        self.assertEqual(result["failed"], [])
        self.assertEqual(result["service"], "github")
        self.assertEqual(result["connector"], "custom.muse-hub-github")
        self.assertEqual(page.clicks, ["continue", "add"])
        self.assertIn(cc.SERVICES["github"]["url"], page.navigated)
        self.assertEqual(engine.closed, ["acc-1"])
        # The key was filled via the React setter (fake key only).
        self.assertTrue(any(FAKE_KEY in f for f in page.fills))
        # Decline / Cancel / Remove were never clicked.
        self.assertNotIn("decline", page.clicks)
        self.assertNotIn("cancel", page.clicks)
        self.assertNotIn("remove", page.clicks)
        # The key is never written to the audit log.
        self.assertNotIn(FAKE_KEY, audit_text)
        self.assertNotIn("test-key", audit_text)
        self.assertTrue(any(json.loads(ln).get("event") == "attached"
                            for ln in lines))
        self.assertTrue(any(json.loads(ln).get("event") == "run"
                            for ln in lines))

    def test_supabase_service_uses_its_url(self):
        result, page, engine, sleep, lines, _ = self._run(
            "pending", service="supabase")
        self.assertTrue(result["attached"], result)
        self.assertEqual(result["service"], "supabase")
        self.assertEqual(result["connector"], "custom.muse-hub-supabase")
        self.assertIn(cc.SERVICES["supabase"]["url"], page.navigated)

    def test_confirmation_round_clicks_confirm_too(self):
        result, page, engine, sleep, lines, _ = self._run("confirm")
        self.assertTrue(result["attached"], result)
        self.assertEqual(result["button"], "Confirm")
        self.assertEqual(result["buttons"], ["Continue", "Add", "Confirm"])
        self.assertTrue(result["verified"])
        self.assertEqual(result["failed"], [])
        self.assertEqual(page.clicks, ["continue", "add", "confirm"])

    def test_setter_fallback_types_the_key(self):
        result, page, engine, sleep, lines, audit_text = self._run(
            "setter-fails")
        self.assertTrue(result["attached"], result)
        self.assertTrue(result["verified"])
        self.assertEqual(result["failed"], [])
        # The setter failed, so the field was clicked and the key typed.
        self.assertEqual(page.typed, [FAKE_KEY])
        self.assertIn("api-input", page.clicks)
        self.assertEqual(page.clicks, ["continue", "api-input", "add"])
        self.assertNotIn(FAKE_KEY, audit_text)

    def test_already_connected_is_success_without_clicking(self):
        result, page, engine, sleep, lines, _ = self._run("already")
        self.assertTrue(result["attached"], result)
        self.assertTrue(result["verified"])
        self.assertTrue(result["already"])
        self.assertIsNone(result["button"])
        self.assertEqual(result["failed"], [])
        self.assertEqual(page.clicks, [])
        self.assertEqual(engine.closed, ["acc-1"])

    def test_no_continue_fails_without_clicking(self):
        result, page, engine, sleep, lines, _ = self._run("nocontinue")
        self.assertFalse(result["attached"])
        self.assertIsNone(result["button"])
        self.assertEqual(len(result["failed"]), 1)
        self.assertIn("Continue", result["failed"][0]["reason"])
        self.assertEqual(page.clicks, [])
        self.assertEqual(engine.closed, ["acc-1"])

    def test_no_input_fails_without_clicking_add(self):
        result, page, engine, sleep, lines, _ = self._run("noinput")
        self.assertFalse(result["attached"])
        self.assertEqual(len(result["failed"]), 1)
        self.assertIn("API key field", result["failed"][0]["reason"])
        self.assertEqual(page.clicks, ["continue"])
        self.assertNotIn("add", page.clicks)

    def test_reused_tab_is_driven_via_stored_page_and_left_open(self):
        # Same regression as approve/connections: open_manual_chat
        # returns no "page" key, so the page must come from
        # get_manual_page, and a reused tab (someone else's open tab)
        # must be left open afterwards.
        result, page, engine, sleep, lines, _ = self._run("pending",
                                                          reused=True)
        self.assertTrue(result["tab_reused"])
        self.assertTrue(result["attached"], result)
        self.assertEqual(result["failed"], [])
        self.assertEqual(engine.closed, [],
                         "a reused tab must be left open, not closed")


if __name__ == "__main__":
    unittest.main(verbosity=2)
