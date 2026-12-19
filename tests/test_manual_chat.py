"""No-network regression: the admin "Open chat" tab is isolated.

Opening a manual muse.ai tab for one account must:
- create its own BrowserContext (never reuse the generation page),
- leave the generation page untouched (open/close generation after
  the manual tab must not close it),
- reuse the same tab on a second open for the same account,
- dispose only its own context when closed.
"""
import importlib.util
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
spec = importlib.util.spec_from_file_location("manual_chat_engine", ROOT / "engine.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


class Browser:
    def __init__(self):
        self.lock = threading.Lock()
        self.next_id = 0
        self.disposed = []

    def send(self, method, params=None):
        if method == "Target.createBrowserContext":
            with self.lock:
                self.next_id += 1
                return {"result": {"browserContextId": f"ctx-{self.next_id}"}}
        if method == "Target.createTarget":
            return {"result": {"targetId": f"target-{params['browserContextId']}"}}
        if method == "Target.disposeBrowserContext":
            self.disposed.append(params["browserContextId"])
            return {"result": {}}
        return {"result": {}}


class Page:
    def __init__(self, url, timeout=180):
        self.ws_url = url
        self.closed = False
        self.navigated = []

    def send(self, method, params=None):
        if method == "Page.navigate":
            self.navigated.append(params["url"])
        if method == "Emulation.setDeviceMetricsOverride":
            self.metrics = params
        return {}

    def js(self, _script):
        return "ready"

    def close(self):
        self.closed = True


COOKIES = {"hatch_sess": "sess-value", "hatch_vml": "vml-value"}

with tempfile.TemporaryDirectory(prefix="muse-manual-chat-fixture-") as home:
    cfg = SimpleNamespace(profile_dir=home, download_dir=f"{home}/downloads", cdp_port=1)
    e = mod.MuseEngine(cfg)
    browser = Browser()
    e.browser = browser
    e.proc = SimpleNamespace(poll=lambda: None)  # start() then returns early

    with patch.object(mod, "CDP", Page):
        first = e.open_manual_chat(COOKIES, account_id="acc-1")
        assert first["target_id"] == "target-ctx-1", first
        assert first["ready"] is True and first["reused"] is False, first
        # Manual tab gets a desktop viewport, not the tall generation window.
        assert e._manual_tabs["acc-1"]["page"].metrics == {
            "width": 1920, "height": 1080,
            "deviceScaleFactor": 1, "mobile": False}
        # The manual tab must not become the generation page.
        assert e.page is None and e.current_context_id is None
        assert len(e._manual_tabs) == 1

        # Second open for the same account reuses the tab, no new context.
        second = e.open_manual_chat(COOKIES, account_id="acc-1")
        assert second["target_id"] == first["target_id"] and second["reused"] is True
        assert browser.next_id == 1, browser.next_id

        # A different account gets its own context.
        other = e.open_manual_chat(COOKIES, account_id="acc-2")
        assert other["target_id"] == "target-ctx-2", other
        assert browser.next_id == 2

        # Generation open/close must not touch the manual tabs.
        gen_page = e._open_page()
        e.page = gen_page
        assert e.current_context_id == "ctx-3"
        e.close_current_page()
        assert e.page is None
        assert "ctx-1" not in browser.disposed and "ctx-2" not in browser.disposed
        assert set(e.list_manual_chats()[i]["account_id"] for i in range(2)) == {"acc-1", "acc-2"}
        assert e.get_manual_chat("acc-1")["target_id"] == "target-ctx-1"

        # Closing one manual tab disposes only its own context.
        assert e.close_manual_chat(account_id="acc-1") is True
        assert "ctx-1" in browser.disposed and "ctx-2" not in browser.disposed
        assert e.close_manual_chat(account_id="acc-1") is False
        assert e.get_manual_chat("acc-1") is None
        assert e.close_manual_chat(target_id="target-ctx-2") is True
        assert not e._manual_tabs and not e._active_contexts

print("PASS: manual chat tab is isolated, reused per account, and closes cleanly")
