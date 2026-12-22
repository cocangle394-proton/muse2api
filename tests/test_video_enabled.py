"""Per-account video flag: video_enabled (manual toggle + auto-disable
after 3 consecutive video HTTP 403s).

Run: python tests/test_video_enabled.py   (or: pytest tests/test_video_enabled.py)

Covers, without a browser or network:
- the video picker skips video-disabled accounts (like it already skips
  accounts in video cooldown); chat/image picking is unaffected — a
  video-disabled account still takes chat and image requests.
- a pinned video request to a video-disabled account fails fast with a
  clear 400 (no task created, no generation attempted); a pinned video
  to an enabled account queues normally.
- PATCH /admin/accounts/{aid} toggles video_enabled; manually
  re-enabling resets the 403 streak and the auto-disable note.
- auto-mark: exactly 3 consecutive video HTTP 403s disable video (not
  after 2); a non-403 video error does not count; a chat 403 does not
  count; a video success resets the streak.
- the pool acquire fail-fast distinguishes "all video disabled" from
  "all video cooling".
- the served admin page contains the Video toggle button and badge code.
"""
import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
HOME = tempfile.TemporaryDirectory(prefix="muse-video-enabled-test-")
os.environ.update(MUSE2API_HOME=HOME.name, MUSE2API_PROFILE_ROOT=HOME.name,
                  MUSE2API_KEY="video-enabled-test-key", MUSE2API_AUTO_UPDATE="0")
import app  # noqa: E402

AUTH = {"Authorization": "Bearer video-enabled-test-key"}
FORBIDDEN_403 = "/api/session HTTP 403: Access denied; check the server egress/region/access restrictions"


async def asgi_request(method: str, path: str, payload: dict | None = None,
                       headers: dict[str, str] | None = None):
    """One request through the real ASGI app so auth and validation run."""
    body = json.dumps(payload).encode("utf-8") if payload is not None else b""
    req_headers = [(b"content-type", b"application/json"),
                   (b"content-length", str(len(body)).encode("ascii"))]
    for k, v in (headers or {}).items():
        req_headers.append((k.lower().encode("ascii"), v.encode("utf-8")))
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
             "method": method, "scheme": "http", "path": path,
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


def _wait_task(task_id: str, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        task = app.store.get_task(task_id)
        if task and task.get("status") in ("completed", "failed"):
            return task
        time.sleep(0.05)
    raise AssertionError(f"task {task_id} did not finish in {timeout}s: {task}")


class VideoEnabledTests(unittest.TestCase):
    def setUp(self):
        app.store.accounts = []
        app.store.tasks = {}
        app.ACCOUNT_POOL.busy_accounts = set()
        self.a = app.store.add_account({"hatch_sess": "a"}, "a@muse.example.io")
        self.b = app.store.add_account({"hatch_sess": "b"}, "b@muse.example.io")
        for acc in (self.a, self.b):
            acc["ok"] = True
            acc["synced_at"] = int(time.time())
        self.calls: list[dict] = []

        def fake_generation(prompt, kind, timeout, account_id=None, **kw):
            self.calls.append({"kind": kind, "account_id": account_id})
            return ({"filename": "x.mp4", "size": 123, "kind": kind},
                    account_id or self.a["id"])

        self._patch = patch.object(app, "_run_generation", side_effect=fake_generation)
        self._patch.start()
        self.addCleanup(self._patch.stop)

    def _req(self, method, path, payload=None):
        return asyncio.run(asgi_request(method, path, payload, AUTH))

    def _fail_video_403(self, acc, kind="video"):
        return app._record_generation_failure(
            acc, app.MuseGenerationError(FORBIDDEN_403), kind=kind)

    def test_video_picker_skips_disabled_but_chat_and_image_do_not(self):
        # Missing field means enabled: both accounts are video candidates.
        self.assertEqual(app.store.pick_account(kind="video", record_use=False)["id"],
                         self.a["id"])
        self.b["video_enabled"] = False
        picked = app.store.pick_account(kind="video", record_use=False)
        self.assertEqual(picked["id"], self.a["id"])
        # Chat/image still use the video-disabled account: make it the
        # least-recently-used so rotation picks it for those kinds.
        self.a["last_used"] = time.time()
        self.b["last_used"] = 0
        self.assertEqual(app.store.pick_account(kind="image", record_use=False)["id"],
                         self.b["id"])
        self.assertEqual(app.store.pick_account(record_use=False)["id"],
                         self.b["id"])
        # All video-disabled -> no video candidate at all.
        self.a["video_enabled"] = False
        self.assertIsNone(app.store.pick_account(kind="video", record_use=False))
        self.assertIsNotNone(app.store.pick_account(record_use=False))

    def test_pinned_video_to_disabled_account_is_400(self):
        self.b["video_enabled"] = False
        res = self._req("POST", "/v1/videos",
                        {"prompt": "a cat walks", "duration": 5, "account_id": "b"})
        self.assertEqual(res["status"], 400, res["body"])
        self.assertIn("video disabled", res["body"].decode().lower())
        self.assertEqual(self.calls, [])
        self.assertEqual(len(app.store.tasks), 0)

    def test_pinned_video_to_enabled_account_queues(self):
        res = self._req("POST", "/v1/videos",
                        {"prompt": "a cat walks", "duration": 5, "account_id": "b"})
        self.assertEqual(res["status"], 200, res["body"])
        task = _wait_task(json.loads(res["body"])["id"])
        self.assertEqual(task["status"], "completed", task)
        self.assertEqual(task.get("account"), self.b["id"])
        self.assertEqual(len(self.calls), 1)

    def test_patch_toggles_video_flag(self):
        res = self._req("PATCH", f"/admin/accounts/{self.a['id']}",
                        {"video_enabled": False})
        self.assertEqual(res["status"], 200, res["body"])
        self.assertIs(res["body"] and json.loads(res["body"])["video_enabled"], False)
        listed = {x["id"]: x for x in
                  json.loads(self._req("GET", "/admin/accounts")["body"])["accounts"]}
        self.assertIs(listed[self.a["id"]]["video_enabled"], False)
        # Untouched fields stay untouched; re-enable works.
        res = self._req("PATCH", f"/admin/accounts/{self.a['id']}",
                        {"video_enabled": True})
        self.assertEqual(res["status"], 200, res["body"])
        self.assertIs(json.loads(res["body"])["video_enabled"], True)

    def test_auto_disable_after_exactly_three_consecutive_video_403s(self):
        self._fail_video_403(self.a)
        acc = app.store.get_account(self.a["id"])
        self.assertEqual(acc.get("video_403_streak"), 1)
        self.assertTrue(acc.get("video_enabled", True))
        self._fail_video_403(self.a)
        acc = app.store.get_account(self.a["id"])
        self.assertEqual(acc.get("video_403_streak"), 2)
        self.assertTrue(acc.get("video_enabled", True))
        self._fail_video_403(self.a)
        acc = app.store.get_account(self.a["id"])
        self.assertIs(acc.get("video_enabled"), False)
        self.assertEqual(acc.get("video_403_streak"), 0)
        self.assertIn("3 consecutive HTTP 403", acc.get("note") or "")
        # Disabled now: the video picker skips it.
        self.assertEqual(app.store.pick_account(kind="video", record_use=False)["id"],
                         self.b["id"])

    def test_non_403_video_error_and_chat_403_do_not_count(self):
        app._record_generation_failure(
            self.a, app.MuseGenerationError("boom"), kind="video")
        self.assertEqual(app.store.get_account(self.a["id"]).get("video_403_streak") or 0, 0)
        self._fail_video_403(self.a, kind="chat")
        self.assertEqual(app.store.get_account(self.a["id"]).get("video_403_streak") or 0, 0)
        self.assertTrue(app.store.get_account(self.a["id"]).get("video_enabled", True))

    def test_video_success_resets_streak(self):
        self._fail_video_403(self.a)
        self._fail_video_403(self.a)
        self.assertEqual(app.store.get_account(self.a["id"]).get("video_403_streak"), 2)
        app.store.record_video_success(self.a["id"])
        self.assertEqual(app.store.get_account(self.a["id"]).get("video_403_streak"), 0)
        # Two more 403s after the reset still leave video enabled.
        self._fail_video_403(self.a)
        self._fail_video_403(self.a)
        self.assertTrue(app.store.get_account(self.a["id"]).get("video_enabled", True))

    def test_manual_reenable_resets_streak_and_note(self):
        for _ in range(3):
            self._fail_video_403(self.a)
        self.assertIs(app.store.get_account(self.a["id"]).get("video_enabled"), False)
        res = self._req("PATCH", f"/admin/accounts/{self.a['id']}",
                        {"video_enabled": True})
        self.assertEqual(res["status"], 200, res["body"])
        acc = app.store.get_account(self.a["id"])
        self.assertIs(acc.get("video_enabled"), True)
        self.assertEqual(acc.get("video_403_streak"), 0)
        self.assertEqual(acc.get("note"), "Video re-enabled manually")

    def test_pool_acquire_fail_fast_when_all_video_disabled(self):
        self.a["video_enabled"] = False
        self.b["video_enabled"] = False
        with self.assertRaises(app.MuseQuotaExhaustedError) as cm:
            app.ACCOUNT_POOL.acquire(kind="video", timeout=0.1)
        self.assertIn("video disabled", str(cm.exception).lower())
        # ...while a cooling-only pool still reports the cooldown message.
        self.a["video_enabled"] = True
        self.b["video_enabled"] = True
        app.store.mark_video_cooldown(self.a["id"], "quota", mode="quota")
        app.store.mark_video_cooldown(self.b["id"], "quota", mode="quota")
        with self.assertRaises(app.MuseQuotaExhaustedError) as cm:
            app.ACCOUNT_POOL.acquire(kind="video", timeout=0.1)
        self.assertIn("cooling", str(cm.exception).lower())

    def test_admin_page_contains_toggle_and_badge(self):
        res = self._req("GET", "/")
        self.assertEqual(res["status"], 200, res["status"])
        html = res["body"].decode()
        self.assertIn("toggleVideo(", html)
        self.assertIn("Enable video", html)
        self.assertIn("Disable video", html)
        self.assertIn(">Video</span>", html)
        self.assertIn("Video generation enabled for this account", html)
        self.assertIn("Video generation disabled for this account", html)


if __name__ == "__main__":
    unittest.main(verbosity=2)
