"""Pin one account for image + video: /v1/images/generations,
/v1/images/tasks, /v1/images/edits, /v1/videos.

Run: python tests/test_media_account_pin.py   (or: pytest tests/test_media_account_pin.py)

Same contract as chat: account_id accepts an id or a label (the
short name before @ in email-style labels). Omit it to rotate as
before. A pinned account that does not exist, is disabled, or has
no cookies is a 400 at request time — never a queued task that
fails later. A pinned generation that fails does not fail over to
another account (only a temporary outage is retried, on the same
account).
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
HOME = tempfile.TemporaryDirectory(prefix="muse-media-pin-test-")
os.environ.update(MUSE2API_HOME=HOME.name, MUSE2API_PROFILE_ROOT=HOME.name,
                  MUSE2API_KEY="media-pin-test-key", MUSE2API_AUTO_UPDATE="0")
import app  # noqa: E402

AUTH = {"Authorization": "Bearer media-pin-test-key"}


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


def _wait_task(task_id: str, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        task = app.store.get_task(task_id)
        if task and task.get("status") in ("completed", "failed"):
            return task
        time.sleep(0.05)
    raise AssertionError(f"task {task_id} did not finish in {timeout}s: {task}")


class MediaAccountPinTests(unittest.TestCase):
    def setUp(self):
        app.store.accounts = []
        app.store.tasks = {}
        self.a = app.store.add_account({"hatch_sess": "a"}, "a@muse.example.io")
        self.b = app.store.add_account({"hatch_sess": "b"}, "b@muse.example.io")
        for acc in (self.a, self.b):
            acc["ok"] = True
            acc["synced_at"] = int(time.time())
        self.calls: list[dict] = []

        def fake_generation(prompt, kind, timeout, account_id=None, **kw):
            self.calls.append({"kind": kind, "account_id": account_id})
            name = "x.webp" if kind == "image" else "x.mp4"
            return ({"filename": name, "size": 123, "kind": kind},
                    account_id or self.a["id"])

        self._patch = patch.object(app, "_run_generation", side_effect=fake_generation)
        self._patch.start()
        self.addCleanup(self._patch.stop)

    def _post(self, path, payload):
        return asyncio.run(asgi_post(path, payload, AUTH))

    def test_sync_image_pinned_by_label(self):
        res = self._post("/v1/images/generations", {
            "prompt": "a cat", "account_id": "b"})
        self.assertEqual(res["status"], 200, res["body"])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0], {"kind": "image", "account_id": self.b["id"]})
        self.assertEqual(res["headers"].get("x-muse-account"), self.b["id"])
        self.assertIn("x.webp", res["body"].decode())

    def test_sync_image_unknown_account_is_400(self):
        res = self._post("/v1/images/generations", {
            "prompt": "a cat", "account_id": "nope"})
        self.assertEqual(res["status"], 400, res["body"])
        self.assertEqual(self.calls, [])

    def test_async_image_task_pinned(self):
        res = self._post("/v1/images/tasks", {
            "prompt": "a cat", "account_id": "b"})
        self.assertEqual(res["status"], 202, res["body"])
        task_id = json.loads(res["body"])["id"]
        task = _wait_task(task_id)
        self.assertEqual(task["status"], "completed", task)
        self.assertEqual(task.get("account"), self.b["id"])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0]["account_id"], self.b["id"])

    def test_async_image_task_unknown_account_is_400(self):
        res = self._post("/v1/images/tasks", {
            "prompt": "a cat", "account_id": "nope"})
        self.assertEqual(res["status"], 400, res["body"])
        self.assertEqual(self.calls, [])
        self.assertEqual(len(app.store.tasks), 0)

    def test_video_task_pinned_by_label(self):
        res = self._post("/v1/videos", {
            "prompt": "a cat walks", "duration": 5, "account_id": "a"})
        self.assertEqual(res["status"], 200, res["body"])
        task_id = json.loads(res["body"])["id"]
        task = _wait_task(task_id)
        self.assertEqual(task["status"], "completed", task)
        self.assertEqual(task.get("account"), self.a["id"])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0], {"kind": "video", "account_id": self.a["id"]})

    def test_video_task_unknown_account_is_400(self):
        res = self._post("/v1/videos", {
            "prompt": "a cat walks", "duration": 5, "account_id": "nope"})
        self.assertEqual(res["status"], 400, res["body"])
        self.assertEqual(self.calls, [])
        self.assertEqual(len(app.store.tasks), 0)

    def test_unpinned_image_rotates(self):
        res = self._post("/v1/images/generations", {"prompt": "a cat"})
        self.assertEqual(res["status"], 200, res["body"])
        self.assertEqual(len(self.calls), 1)
        self.assertIsNone(self.calls[0]["account_id"])


class PinnedMediaRetryTests(unittest.TestCase):
    """A pinned image/video that hits quota fails on that account;
    unpinned, the same quota error fails over to another account."""

    def setUp(self):
        app.store.accounts = []
        app.store.tasks = {}
        self.a = app.store.add_account({"hatch_sess": "a"}, "a")
        self.b = app.store.add_account({"hatch_sess": "b"}, "b")
        for acc in (self.a, self.b):
            acc["ok"] = True
            acc["synced_at"] = int(time.time())
        self.calls: list[dict] = []

        def flaky_generate(cookies, prompt, expect, timeout, expires=None,
                           account_id=None, on_progress=None, **kw):
            self.calls.append(dict(cookies))
            if len(self.calls) == 1:
                raise app.MuseQuotaExhaustedError("24h quota hit")
            return {"filename": "x.webp", "size": 1, "kind": "image"}

        patches = [
            patch.object(app.engine, "generate", side_effect=flaky_generate),
            patch.object(app.engine, "start", return_value=None),
            patch.object(app.engine, "close_current_page", return_value=None),
            patch.object(app.engine, "reset_thread", return_value=None),
            patch.object(app.engine, "read_cookies", return_value={}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_pinned_quota_failure_does_not_switch(self):
        # timeout 300: the quota failover path needs >60s of budget left,
        # so a short timeout would skip the retry before it can be observed.
        with self.assertRaises(app.MuseQuotaExhaustedError):
            app._run_generation_locked("p", "image", 300, account_id=self.b["id"])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0], {"hatch_sess": "b"})

    def test_unpinned_quota_failure_switches_to_backup(self):
        res, served = app._run_generation_locked("p", "image", 300)
        # The first account hit quota; the retry must run on the OTHER
        # account (whichever the rotation picked first).
        self.assertEqual(len(self.calls), 2)
        self.assertNotEqual(self.calls[0], self.calls[1])
        second = self.a if self.calls[1] == {"hatch_sess": "a"} else self.b
        self.assertEqual(served, second["id"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
