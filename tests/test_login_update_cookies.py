"""POST /admin/accounts/{id}/login: update cookies by logging in.
Run: python tests/test_login_update_cookies.py; uses no live account, no
network, no browser — the login driver is stubbed/mocked. A live login
is deliberately NOT tested here: it needs Shin's real muse.ai
credentials, which must never be asked for; he tests it from the admin
UI himself.
"""
import asyncio
import importlib.util
import json
import logging
import os
from pathlib import Path
import sys
import tempfile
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


async def main():
    checks = 0

    def expect(condition, message):
        nonlocal checks
        checks += 1
        assert condition, message

    with tempfile.TemporaryDirectory() as home:
        mod = load_app(home)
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

        # --- 400: missing email / password ---
        for body in ({}, {"email": "a@example.com"}, {"password": "pw"}):
            r = await client.post_json(f"/admin/accounts/{aid}/login", body)
            expect(r.status_code == 400, f"expected 400 for {body}, got {r.status_code}")

        # --- 404: unknown account ---
        r = await client.post_json("/admin/accounts/no-such-id/login",
                                   {"email": "a@example.com", "password": "pw"})
        expect(r.status_code == 404, f"expected 404, got {r.status_code}")

        # --- 401: no API key ---
        anon = Client(mod.app)
        r = await anon.post_json(f"/admin/accounts/{aid}/login",
                                 {"email": "a@example.com", "password": "pw"})
        expect(r.status_code == 401, f"expected 401 without key, got {r.status_code}")

        password = "S3cret-P@ssw0rd-Never-Log-Me"
        now = int(time.time())
        fresh_exp = {"hatch_sess": now + 2 * 86400, "hatch_vml": now + 2 * 86400}

        # --- Success path with the driver stubbed ---
        calls = []

        def fake_login(engine, email, password, proxy=None, fallback_proxy=None, code=None):
            calls.append({"email": email, "password": password, "proxy": proxy,
                          "fallback_proxy": fallback_proxy, "code": code})
            return {"cookies": {"hatch_sess": "new-sess", "hatch_vml": "new-vml"},
                    "cookies_exp": dict(fresh_exp)}

        mod.login_with_credentials = fake_login
        capture.records.clear()
        r = await client.post_json(f"/admin/accounts/{aid}/login",
                                   {"email": "a@example.com", "password": password})
        expect(r.status_code == 200, f"login failed: {r.status_code} {r.body!r}")
        data = r.json()
        expect(data.get("ok") is True, f"expected ok, got {data}")
        expect(data.get("cookie_count") == 2, f"expected 2 cookies, got {data}")
        expect(data.get("id") == aid, f"expected id {aid}, got {data}")
        expect(data.get("expires_at") == fresh_exp["hatch_vml"],
               f"expires_at should come from the fresh hatch_vml expiry, got {data}")
        # The store must hold the fresh cookies, not the old ones.
        acc = mod.store.get_account(aid)
        expect(acc["cookies"].get("hatch_sess") == "new-sess",
               "store must hold the fresh hatch_sess")
        expect(acc["cookies"].get("hatch_vml") == "new-vml",
               "store must hold the fresh hatch_vml")
        expect(acc.get("note") == "Cookies updated via login",
               f"unexpected note: {acc.get('note')!r}")
        expect(acc.get("ok") is None, "ok must be reset to untested after a refresh")
        # The driver got the account's proxy (none) and the fallback proxy.
        expect(len(calls) == 1, f"driver should be called once, got {len(calls)}")
        expect(calls[0]["proxy"] is None, "account has no proxy; driver proxy must be None")
        expect(calls[0]["fallback_proxy"] == mod.CFG.login_proxy,
               f"driver fallback must be CFG.login_proxy, got {calls[0]}")
        expect(calls[0]["email"] == "a@example.com", "driver must receive the email")
        # The password must never appear in the response or any log line.
        expect(password not in r.body.decode(), "password leaked into the response body")
        expect(all(password not in line for line in capture.records),
               "password leaked into the logs")
        expect(all("S3cret" not in line for line in capture.records),
               "password fragment leaked into the logs")

        # --- Account proxy is preferred over the fallback ---
        r = await client.request("PATCH", f"/admin/accounts/{aid}",
                                 body=json.dumps({"proxy": {"server": "socks5://127.0.0.1:11080"}}).encode(),
                                 headers={"content-type": "application/json"})
        expect(r.status_code == 200, f"patch proxy failed: {r.status_code} {r.body!r}")
        calls.clear()
        r = await client.post_json(f"/admin/accounts/{aid}/login",
                                   {"email": "a@example.com", "password": password})
        expect(r.status_code == 200, f"login with proxy failed: {r.status_code} {r.body!r}")
        expect(calls[0]["proxy"] and calls[0]["proxy"].get("server") == "socks5://127.0.0.1:11080",
               f"account proxy must be passed to the driver, got {calls[0]}")

        # --- needs_code: verification step, cookies unchanged ---
        before = dict(mod.store.get_account(aid)["cookies"])

        def fake_needs_code(engine, email, password, proxy=None, fallback_proxy=None, code=None):
            raise mod.LoginVerificationRequired(
                "muse.ai asked for a verification code")

        mod.login_with_credentials = fake_needs_code
        capture.records.clear()
        r = await client.post_json(f"/admin/accounts/{aid}/login",
                                   {"email": "a@example.com", "password": password})
        expect(r.status_code == 200, f"needs_code must be 200, got {r.status_code}")
        data = r.json()
        expect(data.get("ok") is False and data.get("needs_code") is True,
               f"expected needs_code, got {data}")
        expect("verification code" in (data.get("message") or "").lower(),
               f"message must name the code step, got {data}")
        expect(mod.store.get_account(aid)["cookies"] == before,
               "cookies must not change when a verification code is required")
        expect(password not in r.body.decode(), "password leaked into needs_code response")
        expect(all(password not in line for line in capture.records),
               "password leaked into the logs on the needs_code path")

        # --- Driver failure: 502 with a clear message, password still absent ---
        def fake_fails(engine, email, password, proxy=None, fallback_proxy=None, code=None):
            raise mod.MuseAuthError("muse.ai rejected the login")

        mod.login_with_credentials = fake_fails
        capture.records.clear()
        r = await client.post_json(f"/admin/accounts/{aid}/login",
                                   {"email": "a@example.com", "password": password})
        expect(r.status_code == 502, f"driver failure must be 502, got {r.status_code}")
        expect("rejected" in r.body.decode(), f"error must name the failure, got {r.body!r}")
        expect(password not in r.body.decode(), "password leaked into the 502 response")
        expect(all(password not in line for line in capture.records),
               "password leaked into the logs on the failure path")
        expect(mod.store.get_account(aid)["cookies"] == before,
               "cookies must not change when the login fails")

        root.removeHandler(capture)
        print(f"test_login_update_cookies: {checks} checks passed")


if __name__ == "__main__":
    asyncio.run(main())
