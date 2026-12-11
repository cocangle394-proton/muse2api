"""Run: PYTHONPATH=. venv/bin/python tests/test_default_proxy.py

Default network (global default proxy): resolver precedence, Store
persistence, admin endpoints, proxy-test fallback, and the backup
allowlist exclusion. Uses a temporary home and dummy proxy values only.
"""
import asyncio
import copy
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
HOME = tempfile.TemporaryDirectory(prefix="muse-default-proxy-")
os.environ.update(MUSE2API_HOME=HOME.name, MUSE2API_PROFILE_ROOT=HOME.name,
                  MUSE2API_KEY="test-only")
import app
import requests
from store import Store

DEFAULT = {"server": "socks5://default.example:1080", "username": "duser",
           "password": "dsecret-marker"}
OTHER = {"server": "http://other.example:8080", "username": "", "password": ""}
ACCOUNT_PROXY = {"server": "socks5://account.example:1080", "username": "auser",
                 "password": "asecret-marker"}


async def request(method, path, body=None, auth=True):
    payload = json.dumps(body).encode() if body is not None else b""
    messages = []
    headers = [(b"content-type", b"application/json"),
               (b"content-length", str(len(payload)).encode())]
    if auth:
        headers.append((b"authorization", b"Bearer test-only"))
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
             "method": method, "scheme": "http", "path": path, "raw_path": path.encode(),
             "query_string": b"", "root_path": "", "server": ("test", 80), "client": ("test", 1),
             "headers": headers}

    async def receive():
        return {"type": "http.request", "body": payload, "more_body": False}

    async def send(message):
        messages.append(message)

    await app.app(scope, receive, send)
    status = next(m["status"] for m in messages if m["type"] == "http.response.start")
    data = b"".join(m.get("body", b"") for m in messages)
    return status, json.loads(data) if data else None


def check(name, cond):
    assert cond, name
    print(f"  ok: {name}")


print("== resolver precedence ==")
assert app.store.get_default_proxy() is None
check("no default initially", True)
assert app.resolve_proxy(None) is None
assert app.resolve_proxy({}) is None
assert app.resolve_proxy({"proxy": None}) is None
check("direct when neither account nor default proxy is set", True)

app.store.set_default_proxy(dict(DEFAULT))
assert app.resolve_proxy(None) == DEFAULT
assert app.resolve_proxy({}) == DEFAULT
assert app.resolve_proxy({"proxy": None}) == DEFAULT
check("default used when the account has no proxy", True)
assert app.resolve_proxy({"proxy": ACCOUNT_PROXY}) == ACCOUNT_PROXY
check("account proxy wins over the default", True)

# engine.proxy_resolver goes through the same resolver.
acc = app.store.add_account({"hatch_sess": "cookie-marker", "hatch_vml": "fixture"})
aid = acc["id"]
assert app.engine.proxy_resolver(aid) == DEFAULT
check("engine.proxy_resolver returns the default for a proxy-less account", True)
app.store.update_account(aid, proxy=dict(ACCOUNT_PROXY))
assert app.engine.proxy_resolver(aid) == ACCOUNT_PROXY
check("engine.proxy_resolver returns the account proxy when set", True)
app.store.update_account(aid, proxy={})
assert app.engine.proxy_resolver(aid) == DEFAULT
check("clearing the account proxy restores the default", True)

print("== snapshot pinning ==")
with app._account_operation(aid) as snapshot:
    assert app._account_proxy(snapshot) == DEFAULT
    app.store.set_default_proxy(dict(OTHER))
    assert app._account_proxy(snapshot) == DEFAULT
    check("a bound operation keeps its pinned route when the default changes", True)
assert app._account_proxy(app.store.get_account(aid)) == OTHER
check("after the lease ends the new default applies", True)
app.store.set_default_proxy(dict(DEFAULT))
assert not hasattr(app.engine._ensure_local(), "proxy_snapshot")
check("no proxy snapshot leaks after the operation", True)

print("== store persistence ==")
got = app.store.get_default_proxy()
got["server"] = "http://tampered.example:1"
assert app.store.get_default_proxy()["server"] == DEFAULT["server"]
check("get_default_proxy returns a copy", True)
fresh = Store(app.CFG)
assert fresh.get_default_proxy() == DEFAULT
check("default proxy survives a Store reload (new instance reads the file)", True)
assert os.path.isfile(app.store.default_proxy_file)
assert app.store.default_proxy_file.endswith("data/default-proxy.json")
check("default proxy file lives under data/", True)
with open(app.store.default_proxy_file, encoding="utf-8") as f:
    assert json.load(f) == DEFAULT
check("file content is the proxy dict", True)
app.store.set_default_proxy(None)
assert app.store.get_default_proxy() is None
assert not os.path.exists(app.store.default_proxy_file)
check("clearing the default removes the file", True)
with open(app.store.default_proxy_file, "w", encoding="utf-8") as f:
    f.write("{not json")
app.store.reload()
assert app.store.get_default_proxy() is None
check("a malformed default-proxy file means no default, not an error", True)
os.unlink(app.store.default_proxy_file)

print("== admin endpoints ==")
status, data = asyncio.run(request("GET", "/admin/default-proxy"))
assert status == 200 and data == {"proxy": None}, (status, data)
check("GET returns null when no default is set", True)

status, data = asyncio.run(request("GET", "/admin/default-proxy", auth=False))
assert status == 401, status
check("GET requires auth", True)

status, data = asyncio.run(request("PUT", "/admin/default-proxy", body=dict(DEFAULT)))
assert status == 200, (status, data)
assert data == {"proxy": {"server": DEFAULT["server"], "username": "duser",
                          "has_password": True}}, data
assert "dsecret-marker" not in json.dumps(data)
check("PUT sets the default and returns the public view without the password", True)
status, data = asyncio.run(request("GET", "/admin/default-proxy"))
assert status == 200 and data["proxy"]["server"] == DEFAULT["server"]
assert data["proxy"]["has_password"] is True
check("GET shows the saved default", True)

status, data = asyncio.run(request("PUT", "/admin/default-proxy",
                                   body={"server": "not a proxy url"}))
assert status in (400, 422), status
check("PUT rejects an invalid server", True)
status, data = asyncio.run(request("PUT", "/admin/default-proxy",
                                   body={"server": "ftp://proxy.example:21"}))
assert status in (400, 422), status
check("PUT rejects an unsupported scheme", True)

# Password rule: changing the server without the password is rejected,
# keeping server+username without the password preserves the saved one.
status, data = asyncio.run(request("PUT", "/admin/default-proxy",
                                   body={"server": "socks5://changed.example:1080",
                                         "username": "duser"}))
assert status == 400, (status, data)
check("changing the server without the password is rejected", True)
status, data = asyncio.run(request("PUT", "/admin/default-proxy",
                                   body={"server": DEFAULT["server"], "username": "duser"}))
assert status == 200, (status, data)
assert data["proxy"]["has_password"] is True
check("same server+username without a password keeps the saved password", True)

status, data = asyncio.run(request("PUT", "/admin/default-proxy", body=None))
assert status == 200 and data == {"proxy": None}, (status, data)
status, data = asyncio.run(request("GET", "/admin/default-proxy"))
assert status == 200 and data == {"proxy": None}
check("PUT null clears the default", True)

print("== proxy-test falls back to the default ==")
app.store.set_default_proxy(dict(DEFAULT))
seen = []


def exit_request(session, url, **kwargs):
    # A SOCKS5 default goes through the local relay, so the requests
    # proxy URL is the relay address, not the upstream proxy itself.
    assert kwargs["proxies"]["https"].startswith("http://127.0.0.1:")
    return SimpleNamespace(status_code=200, json=lambda: {"ip": "203.0.113.42"})


def renew(cookies, expires=None, **kwargs):
    seen.append(copy.deepcopy(kwargs))
    assert kwargs["proxy"] == DEFAULT and kwargs["wake_vm"] is False
    return {"ok": True, "status": "assigned"}


with patch("requests.Session.get", autospec=True, side_effect=exit_request), \
     patch.object(app.engine, "renew_session_http", side_effect=renew):
    result = app.test_account_proxy(aid)
assert result["ok"] and result["proxy_reachable"] and result["session_ok"]
assert result["exit_ip"] == "203.0.113.42"
assert "dsecret-marker" not in json.dumps(result)
assert seen
check("proxy test uses the default for a proxy-less account", True)

# Without any proxy at all the test endpoint reports the missing route.
app.store.set_default_proxy(None)
try:
    app.test_account_proxy(aid)
except app.HTTPException as exc:
    assert exc.status_code == 400
    assert "default network" in str(exc.detail)
else:
    raise AssertionError("proxy test without any proxy must fail with 400")
check("proxy test without any proxy mentions the default network", True)

print("== backup allowlist exclusion ==")
script = (ROOT / "scripts" / "muse2api-data.sh").read_text(encoding="utf-8")
assert "default-proxy" not in script
check("backup script never mentions default-proxy.json", True)
for name in (".env", "data/accounts.json", "data/mail_accounts.txt",
             "data/generation-queue.json"):
    assert name in script, name
check("backup script still covers exactly the four backed-up files", True)
gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
assert "data/default-proxy.json" in gitignore
check("default-proxy.json is gitignored", True)

print("PASS: default network resolution, persistence, admin API, proxy-test fallback, backup exclusion")
HOME.cleanup()
