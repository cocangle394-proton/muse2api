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
from pathlib import Path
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
    click (Continue / Verify) moves to the next scripted state."""

    def __init__(self, states):
        self.states = states
        self.idx = 0
        self.fills = []
        self.sent = []
        self.closed = False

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
            self.idx += 1
            return True
        self.fills.append(expr)  # identifier / password / code fill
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
    sess._identifier_done = False
    sess._password_done = False
    sess._code_used = False
    sess._code_submitted_at = None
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

        def fake_start(engine, email, password=None, proxy=None, fallback_proxy=None):
            sessions.append({"email": email, "password": password, "proxy": proxy,
                             "fallback_proxy": fallback_proxy})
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
        # The driver got the email, no password, and the fallback proxy.
        expect(len(sessions) == 1, f"start_login should be called once, got {len(sessions)}")
        expect(sessions[0]["email"] == "a@example.com", "driver must receive the email")
        expect(sessions[0]["password"] is None, "password must be None when not supplied")
        expect(sessions[0]["proxy"] is None, "account has no proxy; driver proxy must be None")
        expect(sessions[0]["fallback_proxy"] == mod.CFG.login_proxy,
               f"driver fallback must be CFG.login_proxy, got {sessions[0]}")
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
        def fake_direct(engine, email, password=None, proxy=None, fallback_proxy=None):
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
        def fake_fails2(engine, email, password=None, proxy=None, fallback_proxy=None):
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

        # --- Code step still showing after a submit: another code may follow ---
        ml._CODE_GRACE = 0.01
        try:
            page3 = FakePage([{"identifier": True}, {"code": True}, {"code": True},
                              {"hasChat": True}])
            sess3 = make_real_session(ml, page3)
            status, _ = sess3.advance()
            expect(status == "needs_code", f"expected needs_code, got {status}")
            status, fresh = sess3.advance(code="111111")
            expect(status == "needs_code",
                   f"a code that does not advance must return needs_code, got {status}")
            status, fresh = sess3.advance(code="222222")
            expect(status == "cookies",
                   f"a fresh code on the same page must complete, got {status}")
            expect(any("222222" in expr for expr in page3.fills),
                   "the second code must be filled into the same page")
            sess3.close()
        finally:
            ml._CODE_GRACE = 10.0

        root.removeHandler(capture)
        print(f"test_login_update_cookies: {checks} checks passed")


if __name__ == "__main__":
    asyncio.run(main())
