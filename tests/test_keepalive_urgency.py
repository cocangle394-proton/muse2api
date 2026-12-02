"""Urgent keep-alive: an account expiring within 12h is renewed on EVERY
rotation, ignoring the 6h last_keepalive cooldown. Direct unit test of
run_keepalive_all with _probe_account_sync stubbed (no live account, no
network, no browser).
Run: python tests/test_keepalive_urgency.py
"""
import asyncio
import importlib.util
import logging
import os
from pathlib import Path
import sys
import tempfile
import time

SOURCE = Path(__file__).resolve().parent.parent / "app.py"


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
    spec = importlib.util.spec_from_file_location("keepalive_test_target", SOURCE)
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
        now = int(time.time())
        capture = LogCapture()
        root = logging.getLogger()
        root.addHandler(capture)
        root.setLevel(logging.DEBUG)

        def seed(label, exp_in, last_ka_ago, enabled=True, ok=True):
            acc = mod.store.add_account(
                {"hatch_sess": "sess-" + label, "hatch_vml": "vml-" + label},
                label,
                cookies_exp={"hatch_sess": now + 2 * 86400,
                             "hatch_vml": now + exp_in})
            aid = acc["id"]
            a = mod.store.get_account(aid)
            a["last_keepalive"] = now - last_ka_ago if last_ka_ago is not None else None
            mod.store.update_account(aid, ok=ok, enabled=enabled)
            return aid

        # A: urgent (expires in 6h) but kept alive 1h ago -> MUST be renewed.
        a_urgent_recent = seed("urgent-recent", 6 * 3600, 3600)
        # B: healthy (expires in 2 days), kept alive 1h ago -> MUST be skipped.
        a_healthy_recent = seed("healthy-recent", 2 * 86400, 3600)
        # C: urgent (expires in 6h), kept alive 7h ago -> renewed.
        a_urgent_old = seed("urgent-old", 6 * 3600, 7 * 3600)
        # D: urgent (expires in 1h) but DISABLED -> skipped (enabled only).
        a_urgent_disabled = seed("urgent-disabled", 3600, 3600, enabled=False)
        # E: already expired 1h ago, kept alive 1h ago -> renewed (urgent).
        a_expired_recent = seed("expired-recent", -3600, 3600)
        # F: no expiry recorded, kept alive 1h ago, ok=True -> skipped by
        # the old rule (no exp, but cooldown holds); proves the urgency
        # rule only fires when an expiry is actually known.
        a_no_exp = seed("no-expiry", 2 * 86400, 3600)
        a = mod.store.get_account(a_no_exp)
        a["cookies_exp"] = {}
        a["expires_at"] = None
        mod.store.update_account(a_no_exp)

        # Sanity: the seeded expiries / cooldowns are what the test thinks.
        listed = {x["label"]: x for x in mod.store.list_accounts()}
        expect(listed["urgent-recent"]["expires_at"] == now + 6 * 3600,
               "seed A expiry wrong")
        expect(listed["healthy-recent"]["expires_at"] == now + 2 * 86400,
               "seed B expiry wrong")
        expect(listed["urgent-recent"]["last_keepalive"] == now - 3600,
               "seed A last_keepalive wrong")

        probed = []

        def fake_probe(aid, check_quota=False):
            probed.append(aid)
            acc = mod.store.get_account(aid)
            return {"ok": True, "id": aid, "label": acc.get("label", aid),
                    "expires_at": now + 2 * 86400}

        mod._probe_account_sync = fake_probe
        capture.records.clear()
        summary = await mod.run_keepalive_all(force=False)

        expect(set(probed) == {a_urgent_recent, a_urgent_old, a_expired_recent},
               f"urgent accounts must be probed despite a recent keep-alive, got {probed}")
        expect(a_healthy_recent not in probed,
               "healthy account with a recent keep-alive must be skipped")
        expect(a_urgent_disabled not in probed,
               "disabled account must be skipped even when urgent")
        expect(a_no_exp not in probed,
               "account with no known expiry must keep the old cooldown behaviour")
        skipped_ids = {s["id"] for s in summary.get("skipped", [])}
        refreshed_ids = {r["id"] for r in summary.get("refreshed", [])}
        expect(a_healthy_recent in skipped_ids, "healthy account must be in skipped")
        # Disabled accounts are filtered out before the loop (same filter
        # as before): not probed and not listed as skipped either.
        expect(a_urgent_disabled not in skipped_ids
               and a_urgent_disabled not in refreshed_ids,
               "disabled account must not appear in the summary at all")
        expect(summary.get("refreshed_count") == 3,
               f"expected 3 refreshed, got {summary.get('refreshed_count')}")
        expect(summary.get("urgent_count") == 3,
               f"expected urgent_count 3, got {summary.get('urgent_count')}")
        expect(all(r.get("urgent") is True for r in summary.get("refreshed", [])),
               "every refreshed urgent result must be marked urgent in the summary")
        expect(summary.get("skipped_count") == 2,
               f"expected 2 skipped (healthy + no-expiry), got {summary.get('skipped_count')}")
        log_text = "\n".join(capture.records)
        expect("expiring within 12h — urgent keep-alive" in log_text,
               "the urgent reason must be logged clearly")
        expect("urgent-recent" in log_text, "urgent log must name the account")

        # force=True still renews everything enabled (unchanged behaviour).
        probed.clear()
        summary = await mod.run_keepalive_all(force=True)
        expect(set(probed) == {a_urgent_recent, a_healthy_recent, a_urgent_old,
                               a_expired_recent, a_no_exp},
               f"force must renew all enabled accounts, got {probed}")
        expect(a_urgent_disabled not in probed, "force must not renew disabled accounts")

        root.removeHandler(capture)
        print(f"test_keepalive_urgency: {checks} checks passed")


if __name__ == "__main__":
    asyncio.run(main())
