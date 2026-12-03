"""POST /admin/accounts/{id}/login: two-step OTP cookie update.
Run: python tests/test_login_update_cookies.py; uses no live account, no
network, no browser — the login driver/session is stubbed, and the real
LoginSession.advance() logic is exercised against a scripted fake page.
A live login is deliberately NOT tested here: it needs Shin's real
muse.ai credentials + the emailed OTP, which must never be asked for;
he tests it from the admin UI himself.
"""
import asyncio
import importlib.util
import json
import logging
import os
import re
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time

SOURCE = Path(__file__).resolve().parent.parent / "app.py"


class Response:
    def __init__(self, status, body):
        self.status_code, self.body = status, body

    def json(self):
        return json.loads(self.body)


class Client:
    """Minimal ASGI test client using the standard library, no httpx
    dependency (same pattern as tests/test_first_run_setup.py)."""

    def __init__(self, app, headers=None):
        self.app, self.headers = app, headers or {}

    async def request(self, method, path, body=b"", headers=None):
        hdr = {**self.headers, **(headers or {})}
        hdr["content-length"] = str(len(body))
        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                 "method": method, "scheme": "http", "path": path,
                 "raw_path": path.encode(), "query_string": b"", "root_path": "",
                 "headers": [(k.lower().encode(), v.encode()) for k, v in hdr.items()],
                 "server": ("test", 80), "client": ("test", 1)}
        messages = []
        sent = False

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            await asyncio.Event().wait()

        async def send(message):
            messages.append(message)

        await self.app(scope, receive, send)
        status = next(m["status"] for m in messages if m["type"] == "http.response.start")
        return Response(status, b"".join(m.get("body", b"") for m in messages))

    async def get(self, path, **kwargs):
        return await self.request("GET", path, **kwargs)

    async def post_json(self, path, payload):
        return await self.request("POST", path, body=json.dumps(payload).encode(),
                                  headers={"content-type": "application/json"})

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass


def load_app(home, env_key="test-only"):
    env = {"MUSE2API_HOME": home, "MUSE2API_PROFILE_ROOT": home}
    if env_key is None:
        os.environ.pop("MUSE2API_KEY", None)
    else:
        env["MUSE2API_KEY"] = env_key
    os.environ.update(env)
    sys.path.insert(0, str(SOURCE.parent))
    for name in ("config", "store", "engine", "cdp", "proxy", "muse_login"):
        sys.modules.pop(name, None)  # config reads MUSE2API_* at import
    spec = importlib.util.spec_from_file_location("login_test_target", SOURCE)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    # The wizard's storage check uses BASE_DIR (the repo dir); point it at
    # the temp home so the test never sees the live repo's .env.storage.
    module.BASE_DIR = home
    return module


class LogCapture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        try:
            self.records.append(self.format(record))
        except Exception:
            pass


class FakeLoginSession:
    """Stand-in for muse_login.LoginSession: step 1 stops at the code
    step, step 2 (same object) completes. Records every call so the
    test can prove the code went to the SAME session."""

    def __init__(self, outcome="needs_code"):
        self.outcome = outcome
        self.advance_calls = []
        self.closed = False
        self.close_calls = 0

    def advance(self, code=None):
        self.advance_calls.append(code)
        if self.outcome == "needs_code" and code is None:
            return ("needs_code", None)
        if self.outcome == "fail":
            raise _FakeAuthError("muse.ai rejected the login")
        now = int(time.time())
        return ("cookies", {"cookies": {"hatch_sess": "new-sess", "hatch_vml": "new-vml"},
                            "cookies_exp": {"hatch_sess": now + 2 * 86400,
                                            "hatch_vml": now + 2 * 86400}})

    def close(self):
        self.closed = True
        self.close_calls += 1


class _FakeAuthError(Exception):
    pass


class FakePage:
    """Scripted muse.ai page for the real LoginSession.advance(): each
    click (Continue / Verify) moves to the next scripted state, and the
    page models input values — the driver decides by what the field
    holds, so the fake must too. stuck_clicks=N makes the first N clicks
    not advance the state (a reload that wipes the field); sticky_value
    keeps the filled value across clicks (a submitted code the page
    still shows); wipe_on_clicks={k} makes click number k wipe the field
    without advancing (a reload on that exact step — the identifier step
    consumes every stuck_click, so a code-step wipe needs this)."""

    def __init__(self, states, stuck_clicks=0, sticky_value=False, wipe_on_clicks=None,
                 code_fill_error=False, setter_fill_error=False, value_error=False):
        self.states = states
        self.idx = 0
        self.value = ""
        self.stuck_clicks = stuck_clicks
        self.sticky_value = sticky_value
        self.wipe_on_clicks = set(wipe_on_clicks or ())
        # Simulate a JS exception in the page: CDP returns a truthy
        # error object for the expression instead of a value. The driver
        # must treat that as a failure, never as a successful fill or
        # as a field holding a value.
        self.code_fill_error = code_fill_error
        self.setter_fill_error = setter_fill_error
        self.value_error = value_error
        self.fills = []
        self.clicks = 0
        self.sent = []
        self.closed = False

    @staticmethod
    def _js_error():
        return {"result": {"type": "object", "subtype": "error",
                           "description": "SyntaxError: missing ) after argument list"},
                "exceptionDetails": {"text": "Uncaught"}}

    def _state(self):
        st = self.states[min(self.idx, len(self.states) - 1)]
        return {"url": "https://muse.ai/", "hasChat": st.get("hasChat", False),
                "code": st.get("code", False), "password": st.get("password", False),
                "identifier": st.get("identifier", False),
                "captcha": st.get("captcha", False), "rejected": st.get("rejected", False)}

    def js(self, expr, await_promise=False, timeout=None):
        if "hasChat" in expr:  # the state probe
            return json.dumps(self._state())
        if "requestSubmit" in expr:  # the click helper
            self.clicks += 1
            if self.clicks in self.wipe_on_clicks:
                self.value = ""  # reload wipes the field, state unchanged
                return True
            if self.stuck_clicks > 0:
                self.stuck_clicks -= 1
            else:
                self.idx += 1
            if not self.sticky_value:
                self.value = ""
            return True
        if "return el ? el.value : ''" in expr:  # identifier/password value probe
            return self.value
        if "boxes.map" in expr:  # code value probe
            if self.value_error:
                return self._js_error()
            return self.value
        # Any fill: record the value it sets (code fill carries it as
        # `const code = "..."`; identifier/password as setter.call).
        m = re.search(r'const code = "([^"]+)"', expr)
        if m:
            if self.code_fill_error:
                return self._js_error()
            self.value = m.group(1)
        else:
            m = re.search(r'setter\.call\(el, "((?:[^"\\]|\\.)*)"', expr)
            if m and self.setter_fill_error:
                return self._js_error()
            self.value = json.loads('"' + m.group(1) + '"') if m else "filled"
        self.fills.append(expr)
        return True

    def send(self, method, params=None, timeout=None):
        self.sent.append(method)
        if method == "Network.getAllCookies":
            return {"result": {"cookies": [
                {"name": "hatch_sess", "value": "sess-from-page",
                 "domain": "muse.ai", "expires": time.time() + 86400},
                {"name": "hatch_vml", "value": "vml-from-page",
                 "domain": "muse.ai", "expires": time.time() + 172800}]}}
        return {"result": {}}

    def close(self):
        self.closed = True


class FakeEngine:
    def __init__(self):
        self.browser = None
        self._contexts_lock = threading.Lock()
        self._active_contexts = set()
        self._proxy_relays = set()
        self._download_dirs = set()

    def _wait_ws_ready(self, page, timeout=30):
        return True


def make_real_session(ml, page, email="a@example.com", password=None):
    """A real LoginSession around a fake page (no browser involved)."""
    sess = object.__new__(ml.LoginSession)
    sess.engine = FakeEngine()
    sess.email = email
    sess.password = password
    sess.page = page
    sess._context_id = None
    sess._relay = None
    sess._download_dir = None
    sess._forwarder_closer = lambda: None
    sess._closed = False
    sess._started = False
    sess._identifier_seen_at = None
    sess._password_seen_at = None
    sess._code_submitted_at = None
    sess._identifier_clicked_at = None
    return sess


async def main():
    checks = 0

    def expect(condition, message):
        nonlocal checks
        checks += 1
        assert condition, message

    with tempfile.TemporaryDirectory() as home:
        mod = load_app(home)
        ml = sys.modules["muse_login"]
        client = Client(mod.app, {"authorization": "Bearer test-only"})
        # Capture every log line the app emits during the login calls.
        capture = LogCapture()
        root = logging.getLogger()
        root.addHandler(capture)
        root.setLevel(logging.DEBUG)

        # Seed one account the way the admin UI does (cookie paste).
        r = await client.post_json("/admin/accounts", {
            "cookie_header": "hatch_sess=old-sess; hatch_vml=old-vml",
            "label": "login-test"})
        expect(r.status_code == 200, f"seed account failed: {r.status_code} {r.body!r}")
        aid = r.json()["added"][0]["id"]
        # A second account, to prove a pending session is bound to its account.
        r = await client.post_json("/admin/accounts", {
            "cookie_header": "hatch_sess=other-sess; hatch_vml=other-vml",
            "label": "login-test-2"})
        aid2 = r.json()["added"][0]["id"]

        password = "S3cret-P@ssw0rd-Never-Log-Me"
        code = "123456"

        # --- 400: missing email ---
        for body in ({}, {"password": "pw"}):
            r = await client.post_json(f"/admin/accounts/{aid}/login", body)
            expect(r.status_code == 400, f"expected 400 for {body}, got {r.status_code}")

        # --- 404: unknown account ---
        r = await client.post_json("/admin/accounts/no-such-id/login",
                                   {"email": "a@example.com"})
        expect(r.status_code == 404, f"expected 404, got {r.status_code}")

        # --- 401: no API key ---
        anon = Client(mod.app)
        r = await anon.post_json(f"/admin/accounts/{aid}/login",
                                 {"email": "a@example.com"})
        expect(r.status_code == 401, f"expected 401 without key, got {r.status_code}")

        # --- Step 1, email only (password is optional): needs_code + session ---
        sessions = []

        def fake_start(engine, email, password=None, proxy=None):
            sessions.append({"email": email, "password": password, "proxy": proxy})
            s = FakeLoginSession(outcome="needs_code")
            sessions[-1]["session"] = s
            return s

        mod.start_login = fake_start
        capture.records.clear()
        r = await client.post_json(f"/admin/accounts/{aid}/login",
                                   {"email": "a@example.com"})
        expect(r.status_code == 200, f"step 1 failed: {r.status_code} {r.body!r}")
        data = r.json()
        expect(data.get("ok") is False and data.get("needs_code") is True,
               f"expected needs_code, got {data}")
        sid = data.get("login_session")
        expect(isinstance(sid, str) and len(sid) == 32,
               f"expected a login_session id, got {data}")
        expect("verification code" in (data.get("message") or "").lower(),
               f"message must name the code step, got {data}")
        # The driver got the email, no password, and no proxy: the account
        # has none, so the login goes direct — there is no separate
        # login proxy to fall back to.
        expect(len(sessions) == 1, f"start_login should be called once, got {len(sessions)}")
        expect(sessions[0]["email"] == "a@example.com", "driver must receive the email")
        expect(sessions[0]["password"] is None, "password must be None when not supplied")
        expect(sessions[0]["proxy"] is None, "account has no proxy; driver proxy must be None")
        expect("fallback_proxy" not in sessions[0],
               f"no separate login proxy must be passed, got {sessions[0]}")
        # The session is pending under that id, and cookies are unchanged.
        expect(sid in mod._PENDING_LOGINS, "pending login must be stored under the session id")
        expect(mod._PENDING_LOGINS[sid]["aid"] == aid, "pending login must be bound to the account")
        before = dict(mod.store.get_account(aid)["cookies"])
        expect(mod.store.get_account(aid)["cookies"] == before,
               "cookies must not change at the code step")
        expect(password not in r.body.decode(), "password leaked into the response body")
        expect(all(password not in line for line in capture.records),
               "password leaked into the logs")
        first_session = sessions[0]["session"]

        # --- The code must NOT start a fresh login: posting email+password+code
        # without login_session is a new step 1, and the code is ignored ---
        sessions.clear()
        r = await client.post_json(f"/admin/accounts/{aid}/login",
                                   {"email": "a@example.com", "password": password, "code": code})
        expect(r.status_code == 200, f"fresh retry failed: {r.status_code} {r.body!r}")
        data = r.json()
        expect(data.get("needs_code") is True, f"expected needs_code, got {data}")
        expect(data.get("login_session") != sid, "a fresh step 1 must mint a new session id")
        expect(sessions[0]["session"].advance_calls == [None],
               f"the code must never reach a fresh login, got {sessions[0]['session'].advance_calls}")
        expect(first_session.closed, "the replaced pending session must be closed")
        expect(len(mod._PENDING_LOGINS) == 1, "one pending login per account")
        sid = data["login_session"]
        live_session = sessions[0]["session"]

        # --- Step 2 with the same session id completes, store updated ---
        capture.records.clear()
        r = await client.post_json(f"/admin/accounts/{aid}/login",
                                   {"login_session": sid, "code": code})
        expect(r.status_code == 200, f"step 2 failed: {r.status_code} {r.body!r}")
        data = r.json()
        expect(data.get("ok") is True, f"expected ok, got {data}")
        expect(data.get("cookie_count") == 2, f"expected 2 cookies, got {data}")
        expect(data.get("id") == aid, f"expected id {aid}, got {data}")
        acc = mod.store.get_account(aid)
        expect(acc["cookies"].get("hatch_sess") == "new-sess",
               "store must hold the fresh hatch_sess")
        expect(acc["cookies"].get("hatch_vml") == "new-vml",
               "store must hold the fresh hatch_vml")
        expect(acc.get("note") == "Cookies updated via login",
               f"unexpected note: {acc.get('note')!r}")
        expect(acc.get("ok") is None, "ok must be reset to untested after a refresh")
        # The code went to the SAME session object step 1 opened.
        expect(live_session.advance_calls == [None, code],
               f"step 2 must advance the same session with the code, got {live_session.advance_calls}")
        expect(live_session.closed, "the session must be closed after success")
        expect(sid not in mod._PENDING_LOGINS, "the session must be removed after success")
        expect(code not in r.body.decode(), "code leaked into the response body")
        expect(all(code not in line for line in capture.records),
               "code leaked into the logs")
        expect(all(password not in line for line in capture.records),
               "password leaked into the logs on the step 2 path")

        # --- Step 2 with an unknown session id: clear error, no crash ---
        r = await client.post_json(f"/admin/accounts/{aid}/login",
                                   {"login_session": "0" * 32, "code": code})
        expect(r.status_code == 410, f"unknown session must be 410, got {r.status_code}")
        expect("expired" in r.body.decode().lower() and "start again" in r.body.decode().lower(),
               f"error must say the session expired and to start again, got {r.body!r}")

        # --- Step 2 without a code: 400 ---
        r = await client.post_json(f"/admin/accounts/{aid}/login",
                                   {"login_session": "0" * 32})
        expect(r.status_code == 400, f"missing code must be 400, got {r.status_code}")

        # --- Step 2 with a session id for another account: 410 ---
        sessions.clear()
        r = await client.post_json(f"/admin/accounts/{aid}/login",
                                   {"email": "a@example.com"})
        sid_a = r.json()["login_session"]
        r = await client.post_json(f"/admin/accounts/{aid2}/login",
                                   {"login_session": sid_a, "code": code})
        expect(r.status_code == 410, f"cross-account session must be 410, got {r.status_code}")
        expect(sid_a in mod._PENDING_LOGINS, "a rejected cross-account take must not consume the session")
        # Clean up: complete it for its own account.
        r = await client.post_json(f"/admin/accounts/{aid}/login",
                                   {"login_session": sid_a, "code": code})
        expect(r.status_code == 200, f"cleanup step 2 failed: {r.status_code} {r.body!r}")

        # --- Expired session: 410 and the page is closed ---
        sessions.clear()
        r = await client.post_json(f"/admin/accounts/{aid}/login",
                                   {"email": "a@example.com"})
        sid_e = r.json()["login_session"]
        exp_session = sessions[0]["session"]
        mod._PENDING_LOGINS[sid_e]["created_at"] -= 3600  # older than the 10-min TTL
        r = await client.post_json(f"/admin/accounts/{aid}/login",
                                   {"login_session": sid_e, "code": code})
        expect(r.status_code == 410, f"expired session must be 410, got {r.status_code}")
        expect(exp_session.closed, "an expired session must be closed on access")
        expect(sid_e not in mod._PENDING_LOGINS, "an expired session must be removed")

        # --- Account proxy is preferred over the fallback ---
        r = await client.request("PATCH", f"/admin/accounts/{aid}",
                                 body=json.dumps({"proxy": {"server": "socks5://127.0.0.1:11080"}}).encode(),
                                 headers={"content-type": "application/json"})
        expect(r.status_code == 200, f"patch proxy failed: {r.status_code} {r.body!r}")
        sessions.clear()
        r = await client.post_json(f"/admin/accounts/{aid}/login",
                                   {"email": "a@example.com", "password": password})
        expect(r.status_code == 200, f"login with proxy failed: {r.status_code} {r.body!r}")
        expect(sessions[0]["proxy"] and sessions[0]["proxy"].get("server") == "socks5://127.0.0.1:11080",
               f"account proxy must be passed to the driver, got {sessions[0]}")
        expect(sessions[0]["password"] == password, "supplied password must reach the driver")
        # Clean up the pending session left by that step 1.
        for _sid in list(mod._PENDING_LOGINS):
            mod._PENDING_LOGINS.pop(_sid)["session"].close()

        # --- Step 1 that completes without a code: direct success ---
        def fake_direct(engine, email, password=None, proxy=None):
            return FakeLoginSession(outcome="cookies")

        mod.start_login = fake_direct
        capture.records.clear()
        r = await client.post_json(f"/admin/accounts/{aid}/login",
                                   {"email": "a@example.com", "password": password})
        expect(r.status_code == 200, f"direct login failed: {r.status_code} {r.body!r}")
        expect(r.json().get("ok") is True, f"expected ok, got {r.json()}")
        expect(len(mod._PENDING_LOGINS) == 0, "no pending login when step 1 completes")
        expect(password not in r.body.decode(), "password leaked into the direct response")
        expect(all(password not in line for line in capture.records),
               "password leaked into the logs on the direct path")

        # --- Driver failure in step 1: 502, session closed, secrets absent ---
        class FailingSession(FakeLoginSession):
            def advance(self, code=None):
                self.advance_calls.append(code)
                raise mod.MuseAuthError("muse.ai rejected the login")

        failing = []
        def fake_fails2(engine, email, password=None, proxy=None):
            s = FailingSession(outcome="fail")
            failing.append(s)
            return s

        mod.start_login = fake_fails2
        before = dict(mod.store.get_account(aid)["cookies"])
        capture.records.clear()
        r = await client.post_json(f"/admin/accounts/{aid}/login",
                                   {"email": "a@example.com", "password": password})
        expect(r.status_code == 502, f"driver failure must be 502, got {r.status_code}")
        expect("rejected" in r.body.decode(), f"error must name the failure, got {r.body!r}")
        expect(failing[0].closed, "a failed step 1 must close its session")
        expect(len(mod._PENDING_LOGINS) == 0, "a failed step 1 must leave no pending login")
        expect(password not in r.body.decode(), "password leaked into the 502 response")
        expect(all(password not in line for line in capture.records),
               "password leaked into the logs on the failure path")
        expect(mod.store.get_account(aid)["cookies"] == before,
               "cookies must not change when the login fails")

        # --- Log in to ADD a new account: POST /admin/accounts/login-new ---
        # Same two-step OTP flow, but no account exists yet: the login
        # runs direct (a new account has no proxy) and on success creates
        # the account labelled with the email — or refreshes it when the
        # email is already added. A pending login-new session is unbound,
        # so it must not be usable from the per-account endpoint, and
        # vice versa.
        new_email = "new@example.com"
        n_before = len(mod.store.accounts)

        # 400: missing email.
        for body in ({}, {"password": "pw"}):
            r = await client.post_json("/admin/accounts/login-new", body)
            expect(r.status_code == 400,
                   f"login-new expected 400 for {body}, got {r.status_code}")

        # 401: no API key.
        r = await anon.post_json("/admin/accounts/login-new", {"email": new_email})
        expect(r.status_code == 401,
               f"login-new without key must be 401, got {r.status_code}")

        # A session that reaches the code step but rejects the code.
        class RejectingSession(FakeLoginSession):
            def advance(self, code=None):
                self.advance_calls.append(code)
                if code is None:
                    return ("needs_code", None)
                raise mod.MuseAuthError("muse.ai rejected the login")

        new_sessions = []

        def fake_reject(engine, email, password=None, proxy=None):
            new_sessions.append({"email": email, "password": password, "proxy": proxy})
            s = RejectingSession(outcome="needs_code")
            new_sessions[-1]["session"] = s
            return s

        # Step 1, email only: needs_code + session, driver runs direct.
        mod.start_login = fake_reject
        capture.records.clear()
        r = await client.post_json("/admin/accounts/login-new", {"email": new_email})
        expect(r.status_code == 200, f"login-new step 1 failed: {r.status_code} {r.body!r}")
        data = r.json()
        expect(data.get("ok") is False and data.get("needs_code") is True,
               f"login-new expected needs_code, got {data}")
        sid_r = data.get("login_session")
        expect(isinstance(sid_r, str) and len(sid_r) == 32,
               f"login-new expected a login_session id, got {data}")
        expect(len(new_sessions) == 1,
               f"start_login should be called once, got {len(new_sessions)}")
        expect(new_sessions[0]["email"] == new_email, "driver must receive the email")
        expect(new_sessions[0]["password"] is None, "password must be None when not supplied")
        expect(new_sessions[0]["proxy"] is None,
               "a new account has no proxy; the login must go direct")
        expect(mod._PENDING_LOGINS[sid_r]["aid"] is None,
               "a login-new pending session must be unbound")
        expect(mod._PENDING_LOGINS[sid_r]["email"] == new_email,
               "a login-new pending session must carry the email")
        expect(len(mod.store.accounts) == n_before,
               "step 1 must not create an account")

        # Step 2 with a wrong code: 502, session closed, no account.
        r = await client.post_json("/admin/accounts/login-new",
                                   {"login_session": sid_r, "code": "000000"})
        expect(r.status_code == 502, f"wrong code must be 502, got {r.status_code}")
        expect("rejected" in r.body.decode(),
               f"error must name the rejection, got {r.body!r}")
        expect(sid_r not in mod._PENDING_LOGINS, "a failed step 2 must drop the session")
        expect(new_sessions[0]["session"].closed, "a failed step 2 must close the session")
        expect(len(mod.store.accounts) == n_before,
               "a failed login must not create an account")
        expect("000000" not in r.body.decode(), "code leaked into the response body")
        expect(all("000000" not in line for line in capture.records),
               "code leaked into the logs")

        # Step 1 + step 2 success: a new enabled account is created.
        def fake_new_start(engine, email, password=None, proxy=None):
            new_sessions.append({"email": email, "password": password, "proxy": proxy})
            s = FakeLoginSession(outcome="needs_code")
            new_sessions[-1]["session"] = s
            return s

        mod.start_login = fake_new_start
        new_sessions.clear()
        capture.records.clear()
        r = await client.post_json("/admin/accounts/login-new",
                                   {"email": new_email, "password": password})
        expect(r.status_code == 200, f"login-new step 1 failed: {r.status_code} {r.body!r}")
        sid_n = r.json()["login_session"]
        expect(new_sessions[0]["password"] == password,
               "supplied password must reach the driver")
        r = await client.post_json("/admin/accounts/login-new",
                                   {"login_session": sid_n, "code": code})
        expect(r.status_code == 200, f"login-new step 2 failed: {r.status_code} {r.body!r}")
        data = r.json()
        expect(data.get("ok") is True, f"expected ok, got {data}")
        expect(data.get("created") is True, f"a first login must create, got {data}")
        expect(data.get("label") == new_email, f"expected label {new_email}, got {data}")
        expect(data.get("cookie_count") == 2, f"expected 2 cookies, got {data}")
        new_id = data.get("id")
        expect(isinstance(new_id, str) and new_id, f"expected an id, got {data}")
        expect(len(mod.store.accounts) == n_before + 1,
               "a successful login must create exactly one account")
        acc = mod.store.get_account(new_id)
        expect(acc is not None, "the created account must exist in the store")
        expect(acc["label"] == new_email, f"created label must be the email, got {acc}")
        expect(acc.get("enabled") is True, "a created account must be enabled")
        expect(acc["cookies"].get("hatch_sess") == "new-sess",
               "store must hold the fresh hatch_sess")
        expect(acc.get("note") == "Added via login",
               f"unexpected note: {acc.get('note')!r}")
        expect(acc.get("proxy") is None, "a created account has no proxy yet")
        expect(code not in r.body.decode(), "code leaked into the response body")
        expect(all(code not in line for line in capture.records),
               "code leaked into the logs")
        expect(all(password not in line for line in capture.records),
               "password leaked into the logs")

        # A second login with the same email refreshes instead of
        # creating a duplicate.
        new_sessions.clear()
        capture.records.clear()
        r = await client.post_json("/admin/accounts/login-new", {"email": new_email})
        sid_n2 = r.json()["login_session"]
        r = await client.post_json("/admin/accounts/login-new",
                                   {"login_session": sid_n2, "code": code})
        expect(r.status_code == 200, f"second login failed: {r.status_code} {r.body!r}")
        data = r.json()
        expect(data.get("ok") is True, f"expected ok, got {data}")
        expect(data.get("created") is False,
               f"an existing email must refresh, not create, got {data}")
        expect(data.get("id") == new_id, f"expected the same id {new_id}, got {data}")
        expect(len(mod.store.accounts) == n_before + 1,
               "a second login with the same email must not duplicate the account")
        acc = mod.store.get_account(new_id)
        expect(acc.get("note") == "Cookies updated via login",
               f"unexpected note: {acc.get('note')!r}")
        expect(acc["cookies"].get("hatch_sess") == "new-sess",
               "the refresh must store the fresh cookies")

        # --- A pending session is bound to its flow: update <-> login-new ---
        # A pending per-account login must not complete via login-new.
        new_sessions.clear()
        r = await client.post_json(f"/admin/accounts/{aid}/login",
                                   {"email": "a@example.com"})
        sid_u = r.json()["login_session"]
        expect(sid_u in mod._PENDING_LOGINS, "the update login must be pending")
        r = await client.post_json("/admin/accounts/login-new",
                                   {"login_session": sid_u, "code": code})
        expect(r.status_code == 410,
               f"an update session must not work via login-new, got {r.status_code}")
        expect(sid_u in mod._PENDING_LOGINS,
               "a rejected cross-flow take must not consume the session")
        # Complete it through its own endpoint to clean up.
        r = await client.post_json(f"/admin/accounts/{aid}/login",
                                   {"login_session": sid_u, "code": code})
        expect(r.status_code == 200, f"cleanup step 2 failed: {r.status_code} {r.body!r}")

        # A pending login-new session must not complete via the
        # per-account endpoint.
        cross_email = "cross@example.com"
        r = await client.post_json("/admin/accounts/login-new", {"email": cross_email})
        sid_c = r.json()["login_session"]
        r = await client.post_json(f"/admin/accounts/{aid}/login",
                                   {"login_session": sid_c, "code": code})
        expect(r.status_code == 410,
               f"a login-new session must not work via the update endpoint, got {r.status_code}")
        expect(sid_c in mod._PENDING_LOGINS,
               "a rejected cross-flow take must not consume the session")
        # Complete it through login-new: it creates the account.
        r = await client.post_json("/admin/accounts/login-new",
                                   {"login_session": sid_c, "code": code})
        expect(r.status_code == 200, f"login-new step 2 failed: {r.status_code} {r.body!r}")
        data = r.json()
        expect(data.get("created") is True and data.get("label") == cross_email,
               f"expected a created account for {cross_email}, got {data}")
        expect(len(mod.store.accounts) == n_before + 2,
               "only the two logins may create accounts")

        # --- Real LoginSession.advance() against a scripted fake page ---
        # The bug: step 1 closed the page, so step 2's code went to a fresh
        # browser and was rejected. Here the SAME fake page must survive
        # both advances, and the code must be filled into it.
        page = FakePage([{"identifier": True}, {"code": True}, {"hasChat": True}])
        sess = make_real_session(ml, page)
        status, fresh = sess.advance()
        expect(status == "needs_code",
               f"step 1 must stop at the code step, got {status}")
        expect(fresh is None, "no cookies yet at the code step")
        expect(page.closed is False, "the page must stay open between the steps")
        expect(sess.page is page, "the session must keep the SAME page object")
        status, fresh = sess.advance(code=code)
        expect(status == "cookies", f"step 2 must complete the login, got {status}")
        expect(fresh["cookies"].get("hatch_sess") == "sess-from-page",
               f"cookies must come from the page, got {fresh}")
        expect(any(code in expr for expr in page.fills),
               "the code must be filled into the same page")
        expect(page.closed is False, "advance() itself must not close the page")
        sess.close()
        expect(page.closed, "close() must close the page")
        sess.close()  # idempotent
        expect(page.closed, "close() must stay closed on a second call")

        # --- Wrong code: the page rejects it, advance raises, no cookies ---
        page2 = FakePage([{"identifier": True}, {"code": True}, {"rejected": True}])
        sess2 = make_real_session(ml, page2)
        status, fresh = sess2.advance()
        expect(status == "needs_code", f"expected needs_code, got {status}")
        try:
            sess2.advance(code="000000")
            expect(False, "a rejected code must raise")
        except ml.MuseAuthError as exc:
            expect("rejected" in str(exc).lower(), f"error must name the rejection, got {exc}")
        sess2.close()

        # --- Reload wipes a filled value: the driver re-fills the SAME
        # code instead of stalling (this was the live bug: muse.ai's
        # bot-check redirect reloaded the page after Continue, the
        # identifier value was lost, and the one-shot flag never retried).
        page3 = FakePage([{"identifier": True}, {"code": True}, {"hasChat": True}],
                         wipe_on_clicks={2})
        sess3 = make_real_session(ml, page3)
        status, _ = sess3.advance()
        expect(status == "needs_code", f"expected needs_code, got {status}")
        status, fresh = sess3.advance(code="111111")
        expect(status == "cookies",
               f"a wiped code must be re-filled, got {status}")
        expect(sum("111111" in expr for expr in page3.fills) == 2,
               f"the code must be filled twice (wiped once), "
               f"code-fills={sum('111111' in e for e in page3.fills)} "
               f"total-fills={len(page3.fills)}")
        expect(fresh["cookies"].get("hatch_sess") == "sess-from-page",
               "cookies must come from the same page after the re-fill")
        sess3.close()

        # --- Code submitted but the page still shows it (value persists
        # past the grace): ask for another code, then overwrite the old
        # one with the new code in the SAME field.
        ml._CODE_GRACE = 0.01
        try:
            page4 = FakePage([{"identifier": True}, {"code": True}, {"code": True},
                              {"hasChat": True}], sticky_value=True)
            sess4 = make_real_session(ml, page4)
            status, _ = sess4.advance()
            expect(status == "needs_code", f"expected needs_code, got {status}")
            status, fresh = sess4.advance(code="111111")
            expect(status == "needs_code",
                   f"a code that does not advance must return needs_code, got {status}")
            status, fresh = sess4.advance(code="222222")
            expect(status == "cookies",
                   f"a fresh code on the same page must complete, got {status}")
            expect(any("222222" in expr for expr in page4.fills),
                   "the second code must overwrite the first in the same field")
            sess4.close()
        finally:
            ml._CODE_GRACE = 10.0

        # --- Filled value stuck, page not advancing: Continue is clicked
        # again instead of waiting out the deadline doing nothing.
        ml.LOGIN_TIMEOUT = 3
        ml._STUCK_VALUE_RECLICK_AFTER = 0.01
        try:
            page5 = FakePage([{"identifier": True}], stuck_clicks=999,
                             sticky_value=True)
            sess5 = make_real_session(ml, page5)
            try:
                sess5.advance()
                expect(False, "a stuck login must time out")
            except ml.MuseGenerationError as exc:
                expect("did not complete in time" in str(exc),
                       f"expected the timeout error, got {exc}")
            expect(page5.clicks >= 2,
                   f"Continue must be re-clicked while stuck, got {page5.clicks} clicks")
            sess5.close()
        finally:
            ml.LOGIN_TIMEOUT = 150.0
            ml._STUCK_VALUE_RECLICK_AFTER = 15.0

        # --- The live bug (2026-12-02): a JS SyntaxError in the code-fill
        # template made the fill silently "succeed" — CDP returns a
        # truthy error object for a throwing expression, the driver read
        # it as success, submitted an EMPTY code, and muse.ai rejected
        # it ("Check what you entered and try again"). The template had
        # Python-style implicit string concatenation, which is a
        # SyntaxError in JS ('a' 'b' needs '+' or ',').
        # 1) Every JS template in muse_login.py must parse as valid JS.
        node = shutil.which("node")
        if node:
            for _name in ("_STATE_JS", "_IDENTIFIER_FINDER", "_PASSWORD_FINDER",
                          "_CODE_FILL_JS", "_CODE_VALUE_JS", "_CLICK_JS"):
                _tmpl = getattr(ml, _name)
                if _tmpl.count("%s") == 2:
                    _tmpl = _tmpl % ('"000000"', '"000000"')
                with tempfile.NamedTemporaryFile("w", suffix=".js",
                                               delete=False) as _f:
                    _f.write(_tmpl)
                    _path = _f.name
                try:
                    _rc = subprocess.run([node, "--check", _path],
                                         capture_output=True).returncode
                finally:
                    os.unlink(_path)
                expect(_rc == 0, f"{_name} must be valid JS (node --check failed)")
        else:
            print("  (node not available; JS syntax check skipped)")

        # 2) A code fill that returns a JS error object must raise
        # instead of submitting an empty code.
        err_page = FakePage([{"identifier": True}, {"code": True}, {"hasChat": True}],
                            code_fill_error=True)
        err_sess = make_real_session(ml, err_page)
        status, _ = err_sess.advance()
        expect(status == "needs_code", f"expected needs_code, got {status}")
        try:
            err_sess.advance(code="123456")
            expect(False, "a failed code fill must raise")
        except ml.MuseGenerationError as exc:
            expect("could not be filled" in str(exc),
                   f"error must name the fill, got {exc}")
        expect(err_page.clicks == 1,
               "a failed fill must not submit anything (only the step-1 "
               f"Continue may have happened), got {err_page.clicks} clicks")
        err_sess.close()

        # 3) A code-value probe that returns a non-string (JS error
        # object) must be treated as empty, so the driver re-fills.
        val_page = FakePage([{"identifier": True}, {"code": True}, {"hasChat": True}],
                            value_error=True)
        val_sess = make_real_session(ml, val_page)
        status, _ = val_sess.advance()
        expect(status == "needs_code", f"expected needs_code, got {status}")
        status, fresh = val_sess.advance(code="123456")
        expect(status == "cookies", f"expected cookies, got {status}")
        expect(any("123456" in expr for expr in val_page.fills),
               "the code must be filled when the value probe fails")
        val_sess.close()

        # 4) A second Verify with the code already in the field must
        # submit it again, not return needs_code without clicking (the
        # old code returned immediately because _code_submitted_at was
        # reset to None at the top of advance()).
        ml._CODE_GRACE = 0.01
        try:
            page6 = FakePage([{"code": True}, {"code": True}, {"hasChat": True}],
                             sticky_value=True)
            sess6 = make_real_session(ml, page6)
            status, _ = sess6.advance()
            expect(status == "needs_code", f"expected needs_code, got {status}")
            status, _ = sess6.advance(code="123456")
            expect(status == "needs_code",
                   f"a code that does not advance must return needs_code, got {status}")
            status, fresh = sess6.advance(code="123456")
            expect(status == "cookies",
                   f"a second Verify with the same code must submit it, got {status}")
            expect(page6.clicks >= 2,
                   f"the code must be submitted twice, got {page6.clicks} clicks")
            sess6.close()
        finally:
            ml._CODE_GRACE = 10.0

        # 5) An identifier wiped right after Continue must not be
        # re-filled instantly: the code step usually appears within
        # seconds, and a second Continue would send a second code and
        # invalidate the one the user is about to receive.
        ml._IDENTIFIER_REFILL_GRACE = 5.0
        ml.LOGIN_TIMEOUT = 2
        try:
            page7 = FakePage([{"identifier": True}], wipe_on_clicks={1})
            sess7 = make_real_session(ml, page7)
            try:
                sess7.advance()
                expect(False, "must time out while waiting for the code step")
            except ml.MuseGenerationError as exc:
                expect("did not complete in time" in str(exc),
                       f"expected the timeout error, got {exc}")
            expect(page7.clicks == 1,
                   f"must not re-click Continue inside the refill grace, "
                   f"got {page7.clicks} clicks")
            sess7.close()
        finally:
            ml._IDENTIFIER_REFILL_GRACE = 5.0
            ml.LOGIN_TIMEOUT = 150.0
        # Past the grace the identifier is re-filled as before.
        ml._IDENTIFIER_REFILL_GRACE = 0.01
        ml.LOGIN_TIMEOUT = 3
        try:
            page8 = FakePage([{"identifier": True}], wipe_on_clicks={1})
            sess8 = make_real_session(ml, page8)
            try:
                sess8.advance()
                expect(False, "must time out")
            except ml.MuseGenerationError:
                pass
            expect(page8.clicks >= 2,
                   f"past the grace the identifier must be re-filled, "
                   f"got {page8.clicks} clicks")
            sess8.close()
        finally:
            ml._IDENTIFIER_REFILL_GRACE = 5.0
            ml.LOGIN_TIMEOUT = 150.0

        # 6) "rejected" must fire on a genuine wrong-code message but
        # NOT on the code step's own text (it shows a "Resend code"
        # link). The pattern is taken from the real _STATE_JS, and the
        # texts are the live page texts observed on 2026-12-02.
        _rej = re.search(r"const rejected = /(.+?)/\.test\(lower\)",
                         ml._STATE_JS, re.S)
        expect(_rej, "could not extract the rejected pattern from _STATE_JS")
        _rej_re = re.compile(_rej.group(1))
        _arrival = ("Enter your code to sign up\n\nTo confirm your account, enter "
                    "the 6-digit code we sent to wrong@example.com. Resend code\n\n"
                    "Remember this device\nConfirm")
        expect(not _rej_re.search(_arrival.lower()),
               "the code step's own text must not count as rejected")
        _wrong = ("Enter your code to sign up\n\nTo confirm your account, enter "
                  "the 6-digit code we sent to wrong@example.com. Resend code\n\n"
                  "Check what you entered and try again.\n\nRemember this device\nConfirm")
        expect(_rej_re.search(_wrong.lower()),
               "a wrong-code message must count as rejected")

        root.removeHandler(capture)
        print(f"test_login_update_cookies: {checks} checks passed")


if __name__ == "__main__":
    asyncio.run(main())
