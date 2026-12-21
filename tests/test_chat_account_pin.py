"""Pin one account for chat: /v1/chat/completions, /v1/responses, /v1/messages.

Run: python tests/test_chat_account_pin.py   (or: pytest tests/test_chat_account_pin.py)

A pinned account_id in the request body must be the account that
answers (and is named in the X-Muse-Account response header). A
pinned account that does not exist, is disabled, or has no cookies
is a 400 — never a silent fallback to rotation. And a pinned
request that fails must fail outright, never switch to a backup
account the way unpinned retries do.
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
HOME = tempfile.TemporaryDirectory(prefix="muse-chat-pin-test-")
os.environ.update(MUSE2API_HOME=HOME.name, MUSE2API_PROFILE_ROOT=HOME.name,
                  MUSE2API_KEY="pin-test-key", MUSE2API_AUTO_UPDATE="0")
import app  # noqa: E402

AUTH = {"Authorization": "Bearer pin-test-key"}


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


class ChatAccountPinTests(unittest.TestCase):
    def setUp(self):
        app.store.accounts = []
        app.store.tasks = {}
        self.a = app.store.add_account({"hatch_sess": "a"}, "a")
        self.b = app.store.add_account({"hatch_sess": "b"}, "b")
        # Healthy + recently synced, so _renew_and_persist short-circuits offline.
        for acc in (self.a, self.b):
            acc["ok"] = True
            acc["synced_at"] = int(time.time())
        self.calls: list[dict] = []

        def fake_stream(cookies, prompt, expires, timeout, account_id=None,
                        reference_images=None, pinned=False):
            self.calls.append({"cookies": dict(cookies), "account_id": account_id,
                               "pinned": pinned})
            yield from ["pinned ", "ok"]

        self._patch = patch.object(app, "safe_chat_stream", side_effect=fake_stream)
        self._patch.start()
        self.addCleanup(self._patch.stop)

    def _post(self, path, payload):
        return asyncio.run(asgi_post(path, payload, AUTH))

    def test_pinned_account_answers_chat(self):
        res = self._post("/v1/chat/completions", {
            "model": "muse-spark",
            "messages": [{"role": "user", "content": "hi"}],
            "account_id": self.b["id"]})
        self.assertEqual(res["status"], 200, res["body"])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0]["account_id"], self.b["id"])
        self.assertTrue(self.calls[0]["pinned"])
        self.assertEqual(self.calls[0]["cookies"], {"hatch_sess": "b"})
        self.assertEqual(res["headers"].get("x-muse-account"), self.b["id"])
        self.assertIn("pinned ok", res["body"].decode())

    def test_unpinned_rotates_and_is_not_pinned(self):
        res = self._post("/v1/chat/completions", {
            "model": "muse-spark",
            "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(res["status"], 200, res["body"])
        self.assertEqual(len(self.calls), 1)
        self.assertFalse(self.calls[0]["pinned"])
        self.assertEqual(res["headers"].get("x-muse-account"),
                         self.calls[0]["account_id"])
        self.assertIn(self.calls[0]["account_id"], (self.a["id"], self.b["id"]))

    def test_unknown_account_is_400_and_never_generates(self):
        res = self._post("/v1/chat/completions", {
            "model": "muse-spark",
            "messages": [{"role": "user", "content": "hi"}],
            "account_id": "no-such-account"})
        self.assertEqual(res["status"], 400, res["body"])
        self.assertEqual(self.calls, [])
        self.assertIn("no-such-account", res["body"].decode())

    def test_pinned_by_label_answers(self):
        # "b" is the label of the second account — no id to remember.
        res = self._post("/v1/chat/completions", {
            "model": "muse-spark",
            "messages": [{"role": "user", "content": "hi"}],
            "account_id": "b"})
        self.assertEqual(res["status"], 200, res["body"])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0]["account_id"], self.b["id"])
        self.assertTrue(self.calls[0]["pinned"])
        self.assertEqual(res["headers"].get("x-muse-account"), self.b["id"])

    def test_ambiguous_label_is_400(self):
        app.store.add_account({"hatch_sess": "b2"}, "b")
        res = self._post("/v1/chat/completions", {
            "model": "muse-spark",
            "messages": [{"role": "user", "content": "hi"}],
            "account_id": "b"})
        self.assertEqual(res["status"], 400, res["body"])
        self.assertEqual(self.calls, [])
        self.assertIn("Several accounts share the label", res["body"].decode())

    def test_pinned_by_short_name_of_email_label(self):
        # Live labels are email-style ("acc1@muse.crocoda.qzz.io");
        # the name before @ is enough.
        acc = app.store.add_account({"hatch_sess": "m"}, "mail@muse.example.io")
        acc["ok"] = True
        acc["synced_at"] = int(time.time())
        res = self._post("/v1/chat/completions", {
            "model": "muse-spark",
            "messages": [{"role": "user", "content": "hi"}],
            "account_id": "mail"})
        self.assertEqual(res["status"], 200, res["body"])
        self.assertEqual(self.calls[-1]["account_id"], acc["id"])
        self.assertEqual(res["headers"].get("x-muse-account"), acc["id"])

    def test_ambiguous_short_name_is_400(self):
        app.store.add_account({"hatch_sess": "m1"}, "mail@a.example.io")
        app.store.add_account({"hatch_sess": "m2"}, "mail@b.example.io")
        res = self._post("/v1/chat/completions", {
            "model": "muse-spark",
            "messages": [{"role": "user", "content": "hi"}],
            "account_id": "mail"})
        self.assertEqual(res["status"], 400, res["body"])
        self.assertEqual(self.calls, [])
        self.assertIn("Several accounts share the short name", res["body"].decode())

    def test_disabled_account_is_400(self):
        self.b["enabled"] = False
        res = self._post("/v1/chat/completions", {
            "model": "muse-spark",
            "messages": [{"role": "user", "content": "hi"}],
            "account_id": self.b["id"]})
        self.assertEqual(res["status"], 400, res["body"])
        self.assertEqual(self.calls, [])

    def test_responses_and_messages_accept_pin(self):
        res = self._post("/v1/responses", {
            "model": "muse-spark", "input": "hi",
            "account_id": self.b["id"]})
        self.assertEqual(res["status"], 200, res["body"])
        self.assertTrue(self.calls[-1]["pinned"])
        self.assertEqual(self.calls[-1]["account_id"], self.b["id"])
        self.assertEqual(res["headers"].get("x-muse-account"), self.b["id"])

        res = self._post("/v1/messages", {
            "model": "muse-spark",
            "messages": [{"role": "user", "content": "hi"}],
            "account_id": self.a["id"]})
        self.assertEqual(res["status"], 200, res["body"])
        self.assertTrue(self.calls[-1]["pinned"])
        self.assertEqual(self.calls[-1]["account_id"], self.a["id"])
        self.assertEqual(res["headers"].get("x-muse-account"), self.a["id"])


class PinnedRetryTests(unittest.TestCase):
    """The pin holds inside generation: a pinned failure must not
    silently switch to a backup account the way unpinned retries do."""

    def setUp(self):
        app.store.accounts = []
        app.store.tasks = {}
        self.a = app.store.add_account({"hatch_sess": "a"}, "a")
        self.b = app.store.add_account({"hatch_sess": "b"}, "b")
        for acc in (self.a, self.b):
            acc["ok"] = True
            acc["synced_at"] = int(time.time())
        self.calls: list[dict] = []

        def flaky_chat_stream(cookies, prompt, expires, timeout, account_id=None,
                              stop_event=None, reference_images=None):
            self.calls.append(dict(cookies))
            if len(self.calls) == 1:
                raise app.MuseGenerationError("boom")
            yield "recovered"

        patches = [
            patch.object(app.engine, "chat_stream", side_effect=flaky_chat_stream),
            patch.object(app.engine, "start", return_value=None),
            patch.object(app.engine, "close_current_page", return_value=None),
            patch.object(app.engine, "reset_thread", return_value=None),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_pinned_failure_does_not_switch_accounts(self):
        with self.assertRaises(app.MuseGenerationError):
            list(app.safe_chat_stream(
                {"hatch_sess": "b"}, "hi", None, 30,
                account_id=self.b["id"], pinned=True))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0], {"hatch_sess": "b"})

    def test_unpinned_failure_switches_to_backup(self):
        out = list(app.safe_chat_stream(
            {"hatch_sess": "b"}, "hi", None, 30,
            account_id=self.b["id"], pinned=False))
        self.assertEqual(out, ["recovered"])
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[0], {"hatch_sess": "b"})
        self.assertEqual(self.calls[1], {"hatch_sess": "a"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
