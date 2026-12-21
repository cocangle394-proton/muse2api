"""No-network regression: Open chat through port 18610 only.

The DevTools frontend is proxied at GET /devtools/* and the tab's CDP
websocket at /devtools/page/{target_id} (token-gated), so Open chat
works through any tunnel that only forwards 18610 — Chrome's own
DevTools port (19210) is never exposed to the browser.

Runs the real app in-process (uvicorn on 127.0.0.1:18777) against a
real local headless Chrome (CDP on 127.0.0.1:9333, started by the
caller, e.g. `chrome --headless=new --remote-debugging-port=9333`).
"""
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TMP = tempfile.mkdtemp(prefix="muse-cdp-proxy-fixture-")
os.environ["MUSE2API_HOME"] = TMP
os.environ["MUSE2API_KEY"] = "testkey-cdp-proxy"
os.environ["MUSE2API_CDP_PORT"] = "9333"
os.environ["MUSE2API_PORT"] = "18777"

import uvicorn  # noqa: E402
import app as app_mod  # noqa: E402
from starlette.requests import Request  # noqa: E402

BASE = "http://127.0.0.1:18777"

config = uvicorn.Config(app_mod.app, host="127.0.0.1", port=18777, log_level="error")
server = uvicorn.Server(config)
thread = threading.Thread(target=server.run, daemon=True)
thread.start()
try:
    for _ in range(50):
        try:
            if requests.get(BASE + "/", timeout=1).status_code == 200:
                break
        except Exception:
            time.sleep(0.2)
    else:
        raise AssertionError("test server did not start")

    # --- a real CDP target from the local Chrome ---
    targets = requests.get("http://127.0.0.1:9333/json/list", timeout=5).json()
    page_targets = [t for t in targets if t["type"] == "page"]
    assert page_targets, "local Chrome has no page target"
    target_id = page_targets[0]["id"]

    # --- token helpers ---
    token = app_mod._cdp_token_for(target_id, "acc-test")
    assert app_mod._cdp_token_check(token, target_id) is True
    assert app_mod._cdp_token_check(token, "other-target") is False
    assert app_mod._cdp_token_check("bogus", target_id) is False
    assert app_mod._cdp_token_for(target_id, "acc-test") == token, "reuse unexpired token"
    app_mod._cdp_token_revoke(target_id)
    assert app_mod._cdp_token_check(token, target_id) is False
    token = app_mod._cdp_token_for(target_id, "acc-test")

    # --- inspector URLs: http (Tailscale) vs https (Cloudflare Tunnel) ---
    def fake_request(host, proto=None):
        headers = [(b"host", host.encode())]
        if proto:
            headers.append((b"x-forwarded-proto", proto.encode()))
        scope = {"type": "http", "http_version": "1.1", "method": "GET",
                 "scheme": "http", "path": "/", "query_string": b"",
                 "headers": headers, "server": ("127.0.0.1", 18777),
                 "client": ("127.0.0.1", 1234)}
        return Request(scope)

    urls = app_mod._manual_chat_urls(fake_request("muse2api:18610"), target_id, "acc-test")
    assert urls["inspector_url"].startswith(
        "http://muse2api:18610/devtools/inspector.html?ws=muse2api:18610/devtools/page/"
        + target_id + "?token="), urls["inspector_url"]
    assert ":19210" not in urls["inspector_url"], "proxied URL must not mention the CDP port"
    urls = app_mod._manual_chat_urls(
        fake_request("abc.trycloudflare.com", "https"), target_id, "acc-test")
    assert urls["inspector_url"].startswith(
        "https://abc.trycloudflare.com/devtools/inspector.html?wss=abc.trycloudflare.com/devtools/page/"
        + target_id + "?token="), urls["inspector_url"]

    # --- static frontend proxy ---
    r = requests.get(BASE + "/devtools/inspector.html", timeout=10)
    assert r.status_code == 200 and "DevTools" in r.text, (r.status_code, r.text[:100])
    r = requests.get(BASE + "/devtools/entrypoints/inspector/inspector.js", timeout=10)
    assert r.status_code == 200 and "devtools_app" in r.text, r.status_code
    r = requests.get(BASE + "/devtools/../app.py", timeout=10)
    assert r.status_code in (400, 404), r.status_code
    r = requests.get(BASE + "/json/list", timeout=10)
    assert r.status_code == 404, "target list must not be proxied"

    # --- websocket proxy: no token / wrong token are refused ---
    from websocket import (create_connection,
                           WebSocketBadStatusException,
                           WebSocketConnectionClosedException)

    def ws_connect(url, timeout=10):
        return create_connection(url, timeout=timeout)

    try:
        ws = ws_connect(f"ws://127.0.0.1:18777/devtools/page/{target_id}")
        ws.recv()
        raise AssertionError("websocket without a token must be refused")
    except (WebSocketConnectionClosedException, WebSocketBadStatusException):
        pass  # 4403 close or 403 handshake rejection both refuse it

    # --- websocket proxy: a valid token bridges CDP ---
    ws = ws_connect(
        f"ws://127.0.0.1:18777/devtools/page/{target_id}?token={token}", timeout=15)
    try:
        ws.send(json.dumps({"id": 1, "method": "Runtime.evaluate",
                            "params": {"expression": "1+1", "returnByValue": True}}))
        reply = json.loads(ws.recv())
        assert reply.get("id") == 1, reply
        assert reply["result"]["result"]["value"] == 2, reply
    finally:
        ws.close()

    print("PASS: CDP proxy serves the frontend, gates the websocket by token, and bridges CDP through 18610")
finally:
    server.should_exit = True
    thread.join(timeout=10)
