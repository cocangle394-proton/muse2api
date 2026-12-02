"""POST /admin/backup and POST /admin/restore: manual B2 backup / restore.
Run: python tests/test_b2_manual_backup.py; uses no live B2 account, no
network — the stock script runner is stubbed. A real end-to-end run
against a local rclone remote lives in ~/workspace/b2-verify.py (the
isolated temp-dir check); live B2 is only touched by Shin pressing the
buttons in the admin UI.
"""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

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

    async def post_json(self, path, payload=None):
        return await self.request("POST", path,
                                  body=json.dumps(payload or {}).encode(),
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
    spec = importlib.util.spec_from_file_location("b2_test_target", SOURCE)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    # The wizard's storage check uses BASE_DIR (the repo dir); point it at
    # the temp home so the test never sees the live repo's .env.storage.
    module.BASE_DIR = home
    return module


def write_storage(home, app_key="B2APPKEY-do-not-print-1234567890"):
    os.makedirs(os.path.join(home, "scripts"), exist_ok=True)
    with open(os.path.join(home, "scripts", ".env.storage"), "w") as f:
        f.write("B2_ENDPOINT=https://s3.us-west-004.backblazeb2.com\n")
        f.write("B2_KEY_ID=005testkeyid0000000000001\n")
        f.write(f"B2_APPLICATION_KEY={app_key}\n")
        f.write("BACKUP_PASSPHRASE=test-passphrase-do-not-print\n")
    return app_key


class FakeRun:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


async def main():
    checks = 0

    def expect(condition, message):
        nonlocal checks
        checks += 1
        assert condition, message

    with tempfile.TemporaryDirectory() as home:
        mod = load_app(home)
        client = Client(mod.app, {"authorization": "Bearer test-only"})

        # --- B2 not configured: clear 409 on both endpoints ---
        r = await client.post_json("/admin/backup")
        expect(r.status_code == 409, f"backup without B2 config must be 409, got {r.status_code}")
        expect("first-run setup" in r.body.decode(),
               f"backup 409 must say to run the first-run setup, got {r.body!r}")
        r = await client.post_json("/admin/restore")
        expect(r.status_code == 409, f"restore without B2 config must be 409, got {r.status_code}")
        expect("first-run setup" in r.body.decode(),
               f"restore 409 must say to run the first-run setup, got {r.body!r}")

        # --- B2 configured now; backup path with the script stubbed ---
        app_key = write_storage(home)
        calls = []

        def fake_backup(args, timeout=600):
            calls.append(list(args))
            return FakeRun(0, "backup done.\nbundle: muse2api-data-20261202-120000.tar.gz.age\n"
                              "sha256: abcd1234... (len 64)\nsize: 61669 bytes\naccounts: 1\n", "")

        mod._run_b2_script = fake_backup
        r = await client.post_json("/admin/backup")
        expect(r.status_code == 200, f"backup failed: {r.status_code} {r.body!r}")
        data = r.json()
        expect(data.get("ok") is True, f"expected ok, got {data}")
        expect(data.get("bundle") == "muse2api-data-20261202-120000.tar.gz.age",
               f"expected the bundle name, got {data}")
        expect(calls == [["backup"]], f"script must be called with ['backup'], got {calls}")

        # --- Backup failure: secret values are scrubbed from the error ---
        def fake_fails(args, timeout=600):
            return FakeRun(1, "", f"error: rclone failed with key {app_key} and bad endpoint")

        mod._run_b2_script = fake_fails
        r = await client.post_json("/admin/backup")
        expect(r.status_code == 500, f"failing backup must be 500, got {r.status_code}")
        expect(app_key not in r.body.decode(),
               "B2 application key leaked into the backup error response")
        expect("rclone failed" in r.body.decode(),
               f"error must still name the failure, got {r.body!r}")

        # --- Restore path with the script stubbed ---
        r = await client.post_json("/admin/accounts", {
            "cookie_header": "hatch_sess=old-sess; hatch_vml=old-vml",
            "label": "b2-restore-test"})
        expect(r.status_code == 200, f"seed account failed: {r.status_code} {r.body!r}")

        def fake_restore(args, timeout=600):
            calls.append(list(args))
            return FakeRun(0, "picking the latest backup on the remote...\n"
                              "restoring bundle: muse2api-data-20261127-073403.tar.gz.age\n"
                              "sha256 verified: abcd1234...\nrestore done.\naccounts: 1\n", "")

        mod._run_b2_script = fake_restore
        # The restored .env carries a different API key: the endpoint must
        # hot-reload it (wizard behaviour), so the old key stops working.
        key_b = "m2a_" + "b" * 48
        with open(os.path.join(home, ".env"), "w") as f:
            f.write(f"MUSE2API_KEY={key_b}\n")
        r = await client.post_json("/admin/restore")
        expect(r.status_code == 200, f"restore failed: {r.status_code} {r.body!r}")
        data = r.json()
        expect(data.get("ok") is True, f"expected ok, got {data}")
        expect(data.get("accounts") == 1, f"expected 1 reloaded account, got {data}")
        expect(data.get("bundle") == "muse2api-data-20261127-073403.tar.gz.age",
               f"expected the restored bundle name, got {data}")
        expect("log in again" in (data.get("message") or ""),
               f"restore must tell the user to log in again, got {data}")
        expect(mod.CFG.api_key == key_b,
               "CFG.api_key must be the restored key after restore")
        expect(calls[-1] == ["restore"], f"script must be called with ['restore'], got {calls}")
        # Old key is dead, new key works.
        anon_old = Client(mod.app, {"authorization": "Bearer test-only"})
        r = await anon_old.get("/admin/status")
        expect(r.status_code == 401, f"old key must 401 after restore, got {r.status_code}")
        client = Client(mod.app, {"authorization": f"Bearer {key_b}"})
        r = await client.get("/admin/status")
        expect(r.status_code == 200, f"restored key must work, got {r.status_code}")

        # --- A second B2 job while one holds the lock -> 409 ---
        expect(mod._SETUP_LOCK.acquire(blocking=False), "test could not take the B2 lock")
        try:
            r = await client.post_json("/admin/backup")
            expect(r.status_code == 409, f"concurrent backup must be 409, got {r.status_code}")
            expect("already in progress" in r.body.decode(),
                   f"409 must say a job is already in progress, got {r.body!r}")
        finally:
            mod._SETUP_LOCK.release()

        # --- _b2_env: CA vars unset, docker resolves to a no-op ---
        for var in mod._SETUP_CA_VARS:
            os.environ[var] = "/run/hatch/egress-tls/ca-bundle.pem"
        try:
            env, cleanup = mod._b2_env()
            try:
                expect(all(var not in env for var in mod._SETUP_CA_VARS),
                       "the 5 egress CA vars must be unset for rclone")
                docker = shutil.which("docker", path=env.get("PATH", ""))
                expect(bool(docker), "docker must resolve in the B2 env")
                p = subprocess.run([docker, "ps"], capture_output=True, text=True, timeout=10)
                expect(p.returncode == 0 and p.stdout == "",
                       f"docker ps shim must exit 0 with no output, got rc={p.returncode} out={p.stdout!r}")
                p = subprocess.run([docker, "compose", "up", "-d"],
                                   capture_output=True, text=True, timeout=10)
                expect(p.returncode == 0, "docker compose shim must exit 0")
            finally:
                cleanup()
        finally:
            for var in mod._SETUP_CA_VARS:
                os.environ.pop(var, None)

        print(f"test_b2_manual_backup: {checks} checks passed")


if __name__ == "__main__":
    asyncio.run(main())
