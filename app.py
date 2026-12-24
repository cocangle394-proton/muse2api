"""muse2api — Proxies the chat, image, and video quota of free Muse (muse.ai) web accounts as an API.

OpenAI-compatible:
  POST /v1/chat/completions          (text / code chat, stream supported, Codex-compatible)
  POST /v1/responses                 (OpenAI Responses API; Codex default)
  POST /v1/messages                  (Anthropic Messages API)
  All three chat endpoints accept an optional `account_id` in the body to pin one account
  (its id or its label from the admin Account Pool, e.g. "acc1"); omit it to rotate
  accounts as before. The account that
  answered is returned in the `X-Muse-Account` response header. A pinned account that
  fails does not fail over to another account.
  POST /v1/images/generations
  POST /v1/videos  +  GET /v1/videos/{task_id}
  GET  /v1/models
  GET  /v1/media/{name}
  Chat, image and video requests accept an optional `account_id` in
  the body to pin one account (its id or its label from the admin
  Account Pool, e.g. "acc1"); omit it to rotate accounts as before.
  A pinned account that fails does not fail over to another account.

Admin (account-pool management UI at GET /):
  GET    /admin/status
  GET    /admin/accounts
  POST   /admin/accounts            (single / bulk text / bulk array)
  PATCH  /admin/accounts/{id}       (edit label, enable/disable)
  DELETE /admin/accounts/{id}
  POST   /admin/accounts/{id}/test  (actually opens muse.ai to verify the session is valid)
  POST   /admin/accounts/{id}/open-chat  (open a manual muse.ai tab for this account; returns a DevTools inspector URL)
  GET    /admin/accounts/{id}/open-chat  (status of that account's manual tab)
  POST   /admin/accounts/{id}/close-chat  (close the manual tab; generation is unaffected)
  GET    /admin/manual-chats  (list open manual chat tabs)
  POST   /admin/approve  (auto-approve one account's pending approvals: chat first, then the home "Needs review" panel; Allow Always first)
  POST   /admin/connections  (accept a Muse Network invite link as one account: open the invite in the account's manual tab and click Accept; Decline is never clicked)
  GET    /devtools/*  (DevTools frontend files proxied through this port, so Open chat works through a tunnel that only forwards 18610)
  WS     /devtools/page/{target_id}  (that tab's CDP websocket, token-gated)
  POST   /admin/accounts/{id}/relogin
  POST   /admin/accounts/{id}/login  (log in with email + password and refresh the cookies)
  POST   /admin/backup  (manual backup: upload the current data to B2 as a new bundle)
  POST   /admin/restore  (manual restore: pull the latest B2 bundle onto this server)
  GET    /admin/tasks               (task records)
  DELETE /admin/tasks/{id}  |  POST /admin/tasks/clear
  GET    /admin/media  |  POST /admin/media/delete  |  DELETE /admin/media/{name}
  GET    /admin/extension           (browser extension zip, for fetching cookies)
  GET    /admin/cookie-helper       (CLI cookie-fetching script, advanced)
"""
from __future__ import annotations

from typing import Any

import asyncio
import copy
from contextlib import contextmanager
import base64
import collections
import binascii
import io
import hashlib
import json
import logging
import os
import re
import secrets
import queue
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
import zipfile

from fastapi import (Body, Depends, FastAPI, Header, HTTPException, Request,
                     WebSocket, WebSocketDisconnect)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                               Response, StreamingResponse)
from pydantic import model_validator, BaseModel, Field, SecretStr, field_validator

from approve import DEFAULT_SUMMON, GEN_LOCK_TIMEOUT, normalize_thread, run_auto_approve
from connect import normalize_invite_link, run_accept_connection
from custom_connectors import (normalize_service, run_attach_connector,
                               validate_api_key)
from config import CFG
from engine import (ESSENTIAL_COOKIES, MAX_REFERENCE_IMAGE_BYTES,
                    MAX_REFERENCE_IMAGES, MAX_REFERENCE_TOTAL_BYTES,
                    REFERENCE_MIME_EXT, MuseAuthError, MuseEngine, MuseGenerationError,
                    MuseModelRefusalError, RefImageSafetyError, reference_kind)
from engine import MuseProxyError, MuseQuotaExhaustedError, MuseServiceBusyError, MuseSessionUnavailable
from muse_login import start_login
from store import (EPHEMERAL_AUTH_COOKIES, Store, account_expiry,
                     clean_auth_cookies, min_expiry, needs_one_tap_renewal)
from generation_timing import QueuePolicy, QueueSettings, TaskTiming
from proxy import normalize_server, public_proxy, request_proxy_context, split_proxy_url
from thumbnails import (VIDEO_FORMATS, ThumbnailUnavailable, clear_thumbnail,
                        source_version, video_thumbnail)

import sys
log = logging.getLogger("muse2api")

# Muse media-backend outages ("video service overloaded (503)") are retried; see _run_generation_locked.
BUSY_RETRIES = max(0, int(os.environ.get("MUSE2API_BUSY_RETRIES", "3")))
QUOTA_RETRIES = max(1, int(os.environ.get("MUSE2API_QUOTA_RETRIES", "4")))
BUSY_RETRY_DELAY = max(0.0, float(os.environ.get("MUSE2API_BUSY_RETRY_DELAY", "20")))
BUSY_RETRY_MIN_REMAINING = max(0.0, float(os.environ.get("MUSE2API_BUSY_RETRY_MIN_REMAINING", "180")))
# While muse.ai is overloaded a failed video turn costs 6-7 minutes before it says so.
# For a while after any overload reply, video tasks run on two accounts at once and the
# first finished video wins; the other attempt is cancelled.
VIDEO_HEDGE = os.environ.get("MUSE2API_VIDEO_HEDGE", "1") != "0"
VIDEO_HEDGE_WINDOW = max(0.0, float(os.environ.get("MUSE2API_VIDEO_HEDGE_WINDOW", "1200")))
VIDEO_HEDGE_LEASE_TIMEOUT = max(0.1, float(os.environ.get("MUSE2API_VIDEO_HEDGE_LEASE_TIMEOUT", "5")))
_OVERLOAD_LOCK = threading.Lock()
_last_overload = 0.0


def _note_overload():
    global _last_overload
    with _OVERLOAD_LOCK:
        _last_overload = time.monotonic()


def _overload_recent() -> bool:
    with _OVERLOAD_LOCK:
        return _last_overload > 0 and time.monotonic() - _last_overload <= VIDEO_HEDGE_WINDOW


def _seed_overload_from_tasks(tasks, now: float | None = None):
    """After a restart, remember an outage that recent tasks already ran into."""
    global _last_overload
    now = time.time() if now is None else now
    newest = 0.0
    for task in tasks:
        text = f"{task.get('error') or ''} {task.get('last_error') or ''}"
        if "media service temporarily unavailable" not in text:
            continue
        try:
            newest = max(newest, float(task.get("updated_at") or 0))
        except (TypeError, ValueError):
            continue
    age = now - newest
    if newest and 0 <= age <= VIDEO_HEDGE_WINDOW:
        with _OVERLOAD_LOCK:
            _last_overload = max(_last_overload, time.monotonic() - age)
        return True
    return False


class MuseCancelledError(MuseGenerationError):
    """The parallel attempt was stopped because the other one already delivered."""
log.setLevel(logging.INFO)
if not log.handlers:
    _h = logging.StreamHandler(sys.stdout)
    _h.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    log.addHandler(_h)

CFG.ensure_dirs()
app = FastAPI(title="muse2api", version="1.6.12")

# The cookie helper script sends import requests from muse.ai pages, so that origin must be allowed;
# Browser extensions send them from chrome-extension://, so allow those too.
#
# Allow all origins here: this service authenticates with Bearer Key for auth and does not rely on cookies,
# so allowing origins brings no privilege-escalation risk; if origins were locked down, browser-based agents
# (Open WebUI / LobeChat / various web clients) would be blocked by CORS.
_origins = [o.strip() for o in (CFG.cors_origins or "").split(",") if o.strip()]
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402

app.add_middleware(CORSMiddleware,
                   allow_origins=["*"],
                   allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
                   allow_headers=["*"],
                   expose_headers=["*"],
                   max_age=600)

store = Store(CFG)
engine = MuseEngine(CFG)


def resolve_proxy(account: dict | None) -> dict | None:
    """Effective proxy for an account: its own proxy wins, otherwise the
    global default network, otherwise a direct connection (None).
    A None account (e.g. a brand-new login with no account yet) resolves
    to the default. This is the single place the fallback is decided;
    every proxy choke point below goes through it."""
    if account and account.get("proxy"):
        return account["proxy"]
    return store.get_default_proxy()


engine.proxy_resolver = lambda aid: resolve_proxy(store.get_account(aid))


class ConcurrencyLock:
    """Multi-account concurrency scheduling lock.
    CFG.max_concurrency caps the maximum concurrency slots;
    it also exposes acquire / release / locked interfaces compatible with the standard Lock,
    keeping backward compatibility with legacy single-lock assertions and admin operations."""
    def __init__(self, limit: int = 2):
        self.limit = max(1, limit)
        self._sem = threading.Semaphore(self.limit)
        self._count_lock = threading.Lock()
        self._active_count = 0

    def acquire(self, blocking: bool = True, timeout: float | None = -1) -> bool:
        if timeout is None:
            timeout = -1
        if timeout < 0:
            ok = self._sem.acquire(blocking=blocking)
        else:
            ok = self._sem.acquire(blocking=blocking, timeout=timeout)
        if ok:
            with self._count_lock:
                self._active_count += 1
        return ok

    def release(self):
        with self._count_lock:
            if self._active_count > 0:
                self._active_count -= 1
        self._sem.release()

    def locked(self) -> bool:
        with self._count_lock:
            return self._active_count > 0

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.release()


class AccountPoolManager:
    """Account concurrency-conflict manager: ensures the same account is never used by two concurrent tasks at once, while multiple accounts run in parallel."""
    def __init__(self, store_instance):
        self.store = store_instance
        self.busy_accounts: set[str] = set()
        self.cond = threading.Condition()

    def acquire(self, account_id: str | None = None, preferred_id: str | None = None,
                rotate: bool = True, force_rotate: bool = False,
                timeout: float | None = 60.0, record_use: bool = True,
                kind: str | None = None, extra_exclude: set[str] | None = None) -> dict:
        deadline = None if timeout is None else time.monotonic() + timeout
        extra = set(extra_exclude or ())
        with self.cond:
            while True:
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise MuseGenerationError("Timed out waiting for an idle account; all accounts are currently busy")

                if account_id:
                    acc = self.store.get_account(account_id)
                    if not acc or not acc.get("enabled", True):
                        raise MuseAuthError(f"Specified account {account_id} does not exist or is disabled")
                    if kind == "video" and not acc.get("video_enabled", True):
                        raise MuseAuthError(f"Specified account {account_id} has video disabled")
                    if account_id not in self.busy_accounts:
                        self.busy_accounts.add(account_id)
                        return acc
                else:
                    excl = self.busy_accounts | extra
                    pref = preferred_id if preferred_id not in excl else None
                    pick_kw = dict(
                        preferred_id=pref,
                        rotate=rotate,
                        force_rotate=force_rotate,
                        exclude_ids=excl,
                        record_use=record_use,
                    )
                    if kind is not None:
                        pick_kw["kind"] = kind
                    acc = self.store.pick_account(**pick_kw)
                    if acc:
                        self.busy_accounts.add(acc["id"])
                        return acc

                live = [a for a in self.store.accounts if a.get("enabled", True) and a.get("cookies")]
                if not live:
                    raise MuseAuthError("No accounts available; please import cookies on the admin page first")
                if not account_id and kind == "video" and not self.store.has_non_cooling_video_account(extra):
                    if not self.store.has_video_enabled_account(extra):
                        raise MuseQuotaExhaustedError(
                            "All accounts have video disabled; re-enable video for an account on the admin page"
                        )
                    earliest = self.store.earliest_video_cooldown(extra)
                    if earliest and earliest > int(time.time()):
                        mins = max(1, int((earliest - time.time()) / 60))
                        wake = time.strftime("%H:%M", time.localtime(earliest))
                        raise MuseQuotaExhaustedError(
                            f"All available accounts' 24-hour video quota is cooling; earliest auto-recovery in about {mins} minutes ({wake})"
                        )
                    raise MuseQuotaExhaustedError("No uncooled video account is available; try again later or import a new account")

                # Fast-fail instead of waiting the whole queue budget when every
                # live account was already tried for this task (retry with
                # extra_exclude) and none is busy, so nothing can free up.
                # Without this, a single-account task that fails on its only
                # account would wait the full queue timeout before surfacing
                # the original error.
                if extra and not (self.busy_accounts & {a["id"] for a in live}) \
                        and all(a["id"] in extra for a in live):
                    raise MuseGenerationError(
                        "No untried account is available; every account was already tried for this task")

                self.cond.wait(timeout=0.5 if remaining is None else min(remaining, 0.5))

    def release(self, account_id: str | None):
        if not account_id:
            return
        with self.cond:
            self.busy_accounts.discard(account_id)
            self.cond.notify_all()


GEN_LOCK = ConcurrencyLock(limit=CFG.max_concurrency)
ACCOUNT_POOL = AccountPoolManager(store)
IMAGE_TASK_LOCK = threading.Lock()
QUEUE_POLICY = QueuePolicy(os.path.join(CFG.data_dir, "generation-queue.json"))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _bind_account_proxy(account: dict):
    """Pin the selected account's route for the whole operation, including retries."""
    if hasattr(engine, "_ensure_local"):
        engine._ensure_local().proxy_snapshot = copy.deepcopy(resolve_proxy(account)) or None


def _clear_account_proxy():
    if hasattr(engine, "_ensure_local"):
        local = engine._ensure_local()
        if hasattr(local, "proxy_snapshot"):
            del local.proxy_snapshot


def _account_proxy(account: dict):
    if hasattr(engine, "_ensure_local"):
        local = engine._ensure_local()
        if hasattr(local, "proxy_snapshot"):
            return local.proxy_snapshot
    return resolve_proxy(account)


@contextmanager
def _account_operation(aid: str):
    """Maintenance and settings share the same account lease as generation."""
    with ACCOUNT_POOL.cond:
        account = store.get_account(aid)
        if not account:
            raise HTTPException(404, "Account does not exist")
        if aid in ACCOUNT_POOL.busy_accounts:
            raise HTTPException(409, "Account is running a task or check; please try again later")
        ACCOUNT_POOL.busy_accounts.add(aid)
        account = copy.deepcopy(account)
    try:
        _bind_account_proxy(account)
        yield account
    finally:
        try:
            engine.close_current_page()
        finally:
            _clear_account_proxy()
            ACCOUNT_POOL.release(aid)


@contextmanager
def _account_lease(aid: str):
    """Like _account_operation, but without touching any browser page:
    the auto-approve run drives the account's manual tab itself, so
    the lease must not close a page when it ends (that would dispose
    the manual tab's context)."""
    with ACCOUNT_POOL.cond:
        account = store.get_account(aid)
        if not account:
            raise HTTPException(404, "Account does not exist")
        if aid in ACCOUNT_POOL.busy_accounts:
            raise HTTPException(409, "Account is running a task or check; please try again later")
        ACCOUNT_POOL.busy_accounts.add(aid)
        account = copy.deepcopy(account)
    try:
        _bind_account_proxy(account)
        yield account
    finally:
        _clear_account_proxy()
        ACCOUNT_POOL.release(aid)


# ------------------------- OpenAI-style error responses -------------------------
# Most agents read the error message from OpenAI-style {"error": {"message": ...}};
# FastAPI returns {"detail": ...} by default, so clients cannot read the reason and only show "unknown error".
# So /v1/* is uniformly converted to OpenAI format, while admin endpoints keep their original shape (the frontend relies on detail).
def _err_type(status: int) -> str:
    if status == 404:
        return "not_found_error"
    if status == 429:
        return "rate_limit_error"
    if status >= 500:
        return "server_error"
    return "invalid_request_error"


@app.exception_handler(HTTPException)
async def _http_exc(request: Request, exc: HTTPException):
    if request.url.path.startswith("/v1/"):
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"message": str(exc.detail),
                               "type": _err_type(exc.status_code),
                               "param": None, "code": exc.status_code}},
            headers=getattr(exc, "headers", None))
    return JSONResponse(status_code=exc.status_code,
                        content={"detail": exc.detail},
                        headers=getattr(exc, "headers", None))


@app.exception_handler(RequestValidationError)
async def _validation_exc(request: Request, exc: RequestValidationError):
    # Never echo user-supplied proxy credentials in validation errors.
    errors = [{k: v for k, v in error.items() if k not in ("input", "ctx")}
              for error in exc.errors()]
    if request.url.path.startswith("/v1/"):
        return JSONResponse(status_code=422, content={"error": {
            "message": "Request parameter validation failed: " + str(errors)[:400],
            "type": "invalid_request_error", "param": None, "code": 422}})
    return JSONResponse(status_code=422, content={"detail": errors})

MODELS = [
    {"id": "muse-spark", "object": "model", "owned_by": "muse",
     "description": "Muse Spark — text / code chat (free web quota, streaming supported)"},
    {"id": "muse-image", "object": "model", "owned_by": "muse",
     "description": "Muse Image — text-to-image / image editing (free web quota)"},
    {"id": "muse-video", "object": "model", "owned_by": "muse",
     "description": "Muse Video — text-to-video / image-to-video (free web quota)"},
    # New-generation models released by Meta 2026-12-16 (official API names). The web
    # page routes by agent automatically; these names use the same web channel as
    # muse-image / muse-video, so clients configured with the official names work directly.
    {"id": "muse-image-2.0", "object": "model", "owned_by": "muse",
     "description": "Muse Image 2 — text-to-image / multi-image reference editing, better text rendering (auto-routed on the web, same as muse-image)"},
    {"id": "muse-video-2.0", "object": "model", "owned_by": "muse",
     "description": "Muse Video 2 — 4-30 seconds, 6 aspect ratios, native audio-video sync, video editing / continuation (auto-routed on the web, same as muse-video)"},
]

# Downstream clients (Codex / Cline / various clients) usually pass model names from OpenAI or Anthropic,
# so they are all mapped here to muse's real capabilities.
#
# Note: the muse.ai web page is an auto-routing agent with **no enumerable model list** exposed,
# and the only reliably callable capabilities are three real ones — Muse Spark (language/code),
# Muse Image (image generation), and Muse Video (video generation). Aliases just let downstream clients keep their existing config.
MODEL_ALIASES = {
    # ---- Text / code → muse-spark ----
    "muse-text": "muse-spark", "muse-chat": "muse-spark", "muse-llm": "muse-spark",
    "koda": "muse-spark",
    "gpt-3.5-turbo": "muse-spark", "gpt-4": "muse-spark", "gpt-4-turbo": "muse-spark",
    "gpt-4o": "muse-spark", "gpt-4o-mini": "muse-spark", "gpt-4.1": "muse-spark",
    "gpt-4.1-mini": "muse-spark", "gpt-5": "muse-spark", "gpt-5-codex": "muse-spark",
    "o1": "muse-spark", "o1-mini": "muse-spark", "o3": "muse-spark",
    "o3-mini": "muse-spark", "o4-mini": "muse-spark",
    "codex": "muse-spark", "codex-mini-latest": "muse-spark",
    "claude-3-5-sonnet": "muse-spark", "claude-3-5-sonnet-latest": "muse-spark",
    "claude-3-7-sonnet": "muse-spark", "claude-sonnet-4": "muse-spark",
    "claude-opus-4": "muse-spark", "claude-3-opus": "muse-spark",
    "claude-3-haiku": "muse-spark",
    "deepseek-chat": "muse-spark", "deepseek-coder": "muse-spark",
    "deepseek-reasoner": "muse-spark", "qwen-coder": "muse-spark",
    "gemini-2.5-pro": "muse-spark", "gemini-2.5-flash": "muse-spark",
    # ---- Image generation → muse-image ----
    "muse-img": "muse-image", "dall-e": "muse-image", "dall-e-3": "muse-image",
    "gpt-image-1": "muse-image", "flux": "muse-image", "midjourney": "muse-image",
    "muse-image-2": "muse-image", "muse-image-2.0": "muse-image", "muse-image2": "muse-image",
    # ---- Video generation → muse-video ----
    "muse-vid": "muse-video", "muse-videos": "muse-video",
    "muse-video-2": "muse-video", "muse-video-2.0": "muse-video", "muse-video2": "muse-video",
    "sora": "muse-video", "sora-2": "muse-video", "veo": "muse-video",
    "veo-3": "muse-video", "kling": "muse-video", "runway": "muse-video",
}


def resolve_model(name: str | None, default: str = "muse-image") -> str:
    n = (name or "").strip().lower()
    return MODEL_ALIASES.get(n, n or default)


# ------------------------- Auth -------------------------
def auth(authorization: str | None = Header(default=None),
         x_api_key: str | None = Header(default=None, alias="x-api-key")):
    if not CFG.api_key:
        return True
    token = ""
    if x_api_key and x_api_key.strip():
        token = x_api_key.strip()
    elif authorization and authorization.lower().startswith("bearer "):
        parts = authorization.split(None, 1)
        token = parts[1].strip() if len(parts) > 1 else ""
    if not token or token != CFG.api_key:
        raise HTTPException(401, "Invalid or missing API key (provide x-api-key or Authorization: Bearer)")
    return True


# ------------------------- First-run setup wizard -------------------------
# A brand-new machine has no API key its owner knows and no restored
# data, so the owner cannot log in to paste the 4 B2 values. The wizard
# lets them do it from the admin page with no key — but ONLY while the
# server is "fresh". After the first successful restore it locks itself:
# the setup endpoints then return 403 and the admin goes back to the
# normal API-key login.
#
# Fresh means: no accounts AND no storage config. The .env API key is
# deliberately NOT part of this check: the startup handler
# auto-generates a key into .env on first boot, so requiring "no .env
# key" would make the wizard unreachable after any normal first start —
# exactly the state it exists for. A key nobody has ever seen is not
# "restored data".
_SETUP_LOCK = threading.Lock()
_SETUP_FIELDS = ("B2_ENDPOINT", "B2_KEY_ID", "B2_APPLICATION_KEY",
                 "BACKUP_PASSPHRASE")
# rclone 1.60 on the Muse VM fails with the runtime egress CA bundle set;
# the stock backup wrapper unsets these for every rclone call.
_SETUP_CA_VARS = ("SSL_CERT_FILE", "SSL_CERT_DIR", "CURL_CA_BUNDLE",
                  "REQUESTS_CA_BUNDLE", "AWS_CA_BUNDLE")


def _accounts_count() -> int:
    """Accounts on disk (count only). 0 when the file is missing/unreadable."""
    try:
        with open(CFG.accounts_file, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:  # noqa: BLE001
        return 0
    if isinstance(data, list):
        return len(data)
    if isinstance(data, dict) and isinstance(data.get("accounts"), list):
        return len(data["accounts"])
    return 0


def _setup_needed() -> bool:
    """True only on a fresh server: no accounts and no storage config."""
    if os.path.isfile(os.path.join(BASE_DIR, "scripts", ".env.storage")):
        return False
    return _accounts_count() == 0


def _scrub(text: str, secrets: list[str]) -> str:
    """Remove secret values from text before it is logged or returned."""
    out = text or ""
    for s in secrets:
        if s:
            out = out.replace(s, "[REDACTED]")
    return out


def _run_setup_restore(values: dict) -> dict:
    """Write scripts/.env.storage, run setup + restore (latest bundle),
    and return {"accounts": N, "bundle": name}. Runs in a worker thread.
    Reuses the stock scripts/muse2api-data.sh — the restore logic lives
    there, not here. Raises RuntimeError with a scrubbed message on
    failure; on failure the server is left fresh so setup can be retried.
    """
    storage_path = os.path.join(BASE_DIR, "scripts", ".env.storage")
    script = os.path.join(BASE_DIR, "scripts", "muse2api-data.sh")
    secrets = [values[k] for k in _SETUP_FIELDS]
    had_accounts_file = os.path.isfile(CFG.accounts_file)
    remote = os.environ.get("STORAGE_REMOTE", "storage")
    rclone_conf = os.environ.get(
        "RCLONE_CONFIG",
        os.path.join(os.path.expanduser("~"), ".config", "rclone", "rclone.conf"))
    env = dict(os.environ)
    # Persistent tool binaries (Muse VM): ~/workspace/bin survives VM
    # replacement, apt-installed rclone/age do not. Prepend when present.
    home_bin = os.path.join(os.path.expanduser("~"), "workspace", "bin")
    if os.path.isdir(home_bin):
        env["PATH"] = home_bin + os.pathsep + env.get("PATH", "")
    # rclone 1.60 on the VM fails with the runtime egress CA bundle set;
    # the stock backup wrapper unsets these for every rclone call.
    for var in _SETUP_CA_VARS:
        env.pop(var, None)
    remote_existed = False
    try:
        if os.path.isfile(rclone_conf):
            with open(rclone_conf, encoding="utf-8", errors="ignore") as f:
                remote_existed = f"[{remote}]" in f.read()
    except OSError:
        remote_existed = False
    try:
        os.makedirs(os.path.dirname(storage_path), exist_ok=True)
        with open(storage_path, "w", encoding="utf-8") as f:
            for k in _SETUP_FIELDS:
                f.write(f"{k}={values[k]}\n")
        os.chmod(storage_path, 0o600)

        def _run(args: list[str]) -> subprocess.CompletedProcess:
            return subprocess.run(args, capture_output=True, text=True,
                                  timeout=300, env=env, cwd=BASE_DIR)

        r = _run(["bash", script, "setup"])
        if r.returncode != 0:
            raise RuntimeError(
                _scrub((r.stderr or r.stdout or "setup failed").strip()[-2000:],
                       secrets) or "setup failed")
        r = _run(["bash", script, "restore"])
        out = (r.stdout or "") + "\n" + (r.stderr or "")
        if r.returncode != 0:
            msg = _scrub(out.strip()[-2000:], secrets) or "restore failed"
            # Stock-script quirk: with bad credentials, `rclone lsf`
            # fails inside a command substitution under `set -e`, so
            # restore dies right after "picking the latest backup"
            # without saying why. Say it plainly instead.
            if "restoring bundle:" not in out and "picking the latest backup" in out:
                msg += (" (could not list backups — check the B2 endpoint/key, "
                        "or no backup exists yet)")
            raise RuntimeError(msg)
        bundle = None
        m = re.search(r"restoring bundle:\s*(\S+)", out)
        if m:
            bundle = m.group(1)
        count = _accounts_count()
        if count == 0:
            raise RuntimeError("restore finished but no accounts were restored")
        return {"accounts": count, "bundle": bundle}
    except Exception:
        # Leave the server fresh so setup can be retried: drop the storage
        # file we just wrote, and any accounts file the failed attempt
        # created. Also drop the rclone remote setup() just added — with
        # wrong credentials in it, a retry would otherwise keep using
        # them (setup is a no-op when the remote already exists).
        # The backup bundle itself is never touched.
        try:
            if os.path.isfile(storage_path):
                os.unlink(storage_path)
        except OSError:
            pass
        try:
            if not had_accounts_file and os.path.isfile(CFG.accounts_file):
                os.unlink(CFG.accounts_file)
        except OSError:
            pass
        if not remote_existed:
            try:
                subprocess.run(["rclone", "config", "delete", remote],
                               capture_output=True, timeout=30, env=env)
            except Exception:  # noqa: BLE001
                pass
        raise


def _reload_after_restore():
    """Hot-reload the restored state into the running process (no restart
    needed): the restored .env carries the API key and the restored
    accounts.json carries the accounts. A restart would also work, but
    it would drop the setup response in flight and any in-progress
    generations; hot reload keeps the server up.

    The key MUST be read from the .env file, not via _read_env_key:
    _read_env_key prefers os.environ, and os.environ still holds the
    pre-restore key — config._load_dotenv copies .env into the process
    env at import, and on a fresh boot that is the auto-generated key
    nobody has ever seen. Reading via _read_env_key would leave
    CFG.api_key on the old key and the restored key could never log in.
    """
    key = ""
    path = os.path.join(CFG.base_dir, ".env")
    try:
        with open(path, encoding="utf-8") as f:
            for ln in f.read().splitlines():
                s = ln.strip()
                if s.startswith("MUSE2API_KEY="):
                    key = s.split("=", 1)[1].strip()
                    break
    except OSError:
        pass
    if key:
        CFG.api_key = key
        os.environ["MUSE2API_KEY"] = key
    store.reload()


@app.get("/admin/setup-status")
def setup_status():
    return {"setup_needed": _setup_needed()}


@app.post("/admin/setup")
async def setup_restore(payload: dict = Body(...)):
    """First-run setup: restore the latest B2 backup. No auth — but only
    while the server is fresh (see _setup_needed). Locks itself after
    the first successful restore."""
    if not _SETUP_LOCK.acquire(blocking=False):
        raise HTTPException(409, "A setup restore is already in progress")
    try:
        if not _setup_needed():
            raise HTTPException(
                403, "Setup is not available: this server already has data")
        if not isinstance(payload, dict):
            raise HTTPException(400, "JSON body required")
        values = {}
        for field in _SETUP_FIELDS:
            v = payload.get(field)
            if not isinstance(v, str) or not v.strip():
                raise HTTPException(400, f"{field} is required")
            values[field] = v.strip()
        if not values["B2_ENDPOINT"].startswith("https://"):
            raise HTTPException(400, "B2_ENDPOINT must be an https:// URL")
        try:
            result = await asyncio.to_thread(_run_setup_restore, values)
        except RuntimeError as exc:
            raise HTTPException(500, str(exc) or "restore failed")
        _reload_after_restore()
        return {"ok": True, "accounts": result["accounts"],
                "bundle": result["bundle"]}
    finally:
        _SETUP_LOCK.release()


# ------------------------- Manual B2 backup / restore -------------------------
# On-demand replacements for the (disabled) auto-backup cron: the admin UI
# offers "Push to B2" / "Pull from B2" next to "Keep all accounts alive
# now". Both run the stock scripts/muse2api-data.sh — the same code the
# wizard restore and the VM backup wrapper use — and neither stops the
# server: the stock backup only stops the Docker container when it is
# actually running, and on a uvicorn/Colab host it is not.
def _b2_configured() -> bool:
    """B2 is configured when scripts/.env.storage exists (written by the
    first-run setup). Without it there are no credentials to back up or
    restore with."""
    return os.path.isfile(os.path.join(BASE_DIR, "scripts", ".env.storage"))


def _b2_storage_secrets() -> list[str]:
    """B2 values from scripts/.env.storage, for scrubbing only — never
    returned or logged."""
    secrets = []
    try:
        with open(os.path.join(BASE_DIR, "scripts", ".env.storage"),
                  encoding="utf-8") as f:
            for ln in f.read().splitlines():
                if "=" in ln:
                    v = ln.split("=", 1)[1].strip()
                    if v:
                        secrets.append(v)
    except OSError:
        pass
    return secrets


def _b2_env() -> tuple[dict, object]:
    """Subprocess env for the stock script: the persistent bin dir first
    (rclone/age/docker shim on the Muse VM), the 5 egress CA vars unset
    so rclone works. Returns (env, cleanup) — cleanup removes a docker
    shim temp dir when one was created."""
    env = dict(os.environ)
    home_bin = os.path.join(os.path.expanduser("~"), "workspace", "bin")
    if os.path.isdir(home_bin):
        env["PATH"] = home_bin + os.pathsep + env.get("PATH", "")
    for var in _SETUP_CA_VARS:
        env.pop(var, None)
    cleanup = lambda: None  # noqa: E731
    if not shutil.which("docker", path=env.get("PATH", "")):
        # The stock backup dies when `docker` is missing, even though it
        # only uses it to stop a container that is not running on a
        # uvicorn/Colab host. Provide the same no-op shim the VM backup
        # wrapper uses (docker ps -> no containers, compose -> no-op).
        shim_dir = tempfile.mkdtemp(prefix="muse2api-docker-shim.")
        shim = os.path.join(shim_dir, "docker")
        with open(shim, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\n# No-op docker shim for muse2api-data.sh on a host without Docker.\n"
                    "# `docker ps` reports no containers; `docker compose ...` succeeds silently.\n"
                    "case \"${1:-}\" in ps|compose) exit 0;; *) exit 0;; esac\n")
        os.chmod(shim, 0o755)
        env["PATH"] = shim_dir + os.pathsep + env.get("PATH", "")
        cleanup = lambda: shutil.rmtree(shim_dir, ignore_errors=True)  # noqa: E731
    return env, cleanup


def _run_b2_script(args: list[str], timeout: int = 600) -> subprocess.CompletedProcess:
    """Run the stock script with the B2 env; returns the completed process."""
    script = os.path.join(BASE_DIR, "scripts", "muse2api-data.sh")
    env, cleanup = _b2_env()
    try:
        return subprocess.run(["bash", script, *args], capture_output=True,
                              text=True, timeout=timeout, env=env, cwd=BASE_DIR)
    finally:
        cleanup()


@app.post("/admin/backup")
async def manual_backup(_=Depends(auth)):
    """Manual backup: upload the current local data to B2 as a new bundle.
    Same scope as the stock backup (config/system data only: .env,
    data/accounts.json, data/mail_accounts.txt, data/generation-queue.json);
    never stops the server."""
    if not _SETUP_LOCK.acquire(blocking=False):
        raise HTTPException(409, "A backup/restore job is already in progress")
    try:
        if not _b2_configured():
            raise HTTPException(
                409, "B2 is not configured on this server — run the first-run "
                     "setup first (enter the 4 B2 values)")
        secrets = _b2_storage_secrets()
        try:
            r = await asyncio.to_thread(_run_b2_script, ["backup"])
        except subprocess.TimeoutExpired:
            raise HTTPException(500, "Backup timed out")
        out = (r.stdout or "") + "\n" + (r.stderr or "")
        if r.returncode != 0:
            raise HTTPException(
                500, _scrub(out.strip()[-2000:], secrets) or "backup failed")
        m = re.search(r"bundle:\s*(\S+)", out)
        return {"ok": True, "bundle": m.group(1) if m else None}
    finally:
        _SETUP_LOCK.release()


@app.post("/admin/restore")
async def manual_restore(_=Depends(auth)):
    """Manual restore: pull the latest B2 bundle and restore it onto this
    server (replaces the local .env, data/accounts.json,
    data/mail_accounts.txt and data/generation-queue.json). The API key may
    change to the restored key: the key + accounts are hot-reloaded the
    same way the wizard does, and the response tells the user to log in
    again with the restored key."""
    if not _SETUP_LOCK.acquire(blocking=False):
        raise HTTPException(409, "A backup/restore job is already in progress")
    try:
        if not _b2_configured():
            raise HTTPException(
                409, "B2 is not configured on this server — run the first-run "
                     "setup first (enter the 4 B2 values)")
        secrets = _b2_storage_secrets()
        try:
            r = await asyncio.to_thread(_run_b2_script, ["restore"])
        except subprocess.TimeoutExpired:
            raise HTTPException(500, "Restore timed out")
        out = (r.stdout or "") + "\n" + (r.stderr or "")
        if r.returncode != 0:
            msg = _scrub(out.strip()[-2000:], secrets) or "restore failed"
            # Stock-script quirk: with bad credentials, `rclone lsf`
            # fails inside a command substitution under `set -e`, so
            # restore dies right after "picking the latest backup"
            # without saying why. Say it plainly instead.
            if "restoring bundle:" not in out and "picking the latest backup" in out:
                msg += (" (could not list backups — check the B2 endpoint/key, "
                        "or no backup exists yet)")
            raise HTTPException(500, msg)
        m = re.search(r"restoring bundle:\s*(\S+)", out)
        bundle = m.group(1) if m else None
        count = _accounts_count()
        if count == 0:
            raise HTTPException(500, "Restore finished but no accounts were restored")
        _reload_after_restore()
        return {"ok": True, "accounts": count, "bundle": bundle,
                "message": "Restored from B2. The API key may have changed "
                           "to the restored key — log in again with the restored key."}
    finally:
        _SETUP_LOCK.release()


# ------------------------- Request models -------------------------

def _persist_session_cookies(acc_id: str, cookies: dict, cookies_exp: dict | None) -> None:
    """Merge cookies rotated by muse.ai into storage without confirming the session."""
    acc = store.get_account(acc_id)
    if not acc or not cookies:
        return
    merged, exps = clean_auth_cookies(
        {**(acc.get("cookies") or {}), **{k: v for k, v in cookies.items() if v}},
        {**(acc.get("cookies_exp") or {}),
         **{k: v for k, v in (cookies_exp or {}).items() if v}},
    )
    if merged == (acc.get("cookies") or {}) and exps == (acc.get("cookies_exp") or {}):
        return
    # synced_at / last_keepalive mean "session confirmed"; rotation alone does not.
    store.update_account(acc_id, cookies=merged, cookies_exp=exps)


engine.cookie_sink = _persist_session_cookies


def _renew_and_persist(acc_id: str, wake_vm: bool = True, force: bool = False) -> dict | None:
    """Calls /api/session to renew the account cookies, writes them back to the store, and returns the latest account dict.
    An account renewed recently (within 10 minutes) and in good state is reused directly, avoiding a 2-3 second HTTP round trip on every request."""
    acc = store.get_account(acc_id)
    if not acc or not acc.get("cookies"):
        return acc
    now = time.time()
    last_sync = max(
        int(acc.get("synced_at") or 0),
        int(acc.get("last_keepalive") or 0),
        int(engine._last_http_renew.get(acc_id, 0)),
    )
    if (not force and acc.get("ok") is True and (now - last_sync) < 600
            and not needs_one_tap_renewal(acc.get("cookies"), acc.get("cookies_exp"), now)):
        engine._last_http_renew[acc_id] = last_sync
        return acc
    try:
        res = engine.renew_session_http(acc["cookies"], acc.get("cookies_exp"), wake_vm=wake_vm,
                                        **({"proxy": _account_proxy(acc)} if _account_proxy(acc) else {}))
        engine._last_http_renew[acc_id] = now
        if res.get("cookies"):
            store.update_account(acc_id, cookies=res["cookies"],
                                 cookies_exp=res.get("cookies_exp"),
                                 ok=True if res.get("ok") else acc.get("ok"),
                                 synced_at=int(now))
            note = f"Session OK (VM: {res.get('vm_state') or 'RUNNING'})"
            if res.get("one_tap_renewed"):
                note += " · passwordless renewal 30d"
            store.touch_keepalive(acc_id, True, note)
    except MuseAuthError as exc:
        store.mark(acc_id, False, str(exc))
        raise
    except MuseProxyError:
        raise
    except MuseSessionUnavailable as exc:
        _persist_session_cookies(acc_id, exc.cookies, exc.cookies_exp)
        # The page load right after must not renew again with the pre-rotation cookie.
        engine._last_http_renew[acc_id] = now
        log.warning("HTTP pre-renewal: account %s has no workspace assigned%s: %s", acc_id,
                    " (rotated cookies saved)" if exc.rotated else "", exc)
    except Exception as exc:
        log.warning("HTTP pre-renewal of account %s failed: %s", acc_id, exc)
    return store.get_account(acc_id)


def safe_chat_stream(cookies: dict, prompt: str, expires: dict | None,
                     timeout: int, account_id: str | None,
                     reference_images: list[str] | None = None,
                     pinned: bool = False):
    """Acquire a generation slot before the account lease; release both after cleanup.

    With pinned=True the request stays on account_id: if that account
    fails, the request fails instead of silently switching to a backup
    account (the retry below only switches accounts when unpinned)."""
    import queue
    q = queue.Queue(maxsize=100)
    stop_event = threading.Event()

    def worker():
        cur_id = account_id
        cur_cookies = cookies
        cur_exp = expires
        last_exc = None
        leased_id = None
        slot_acquired = False
        try:
            slot_acquired = GEN_LOCK.acquire(timeout=timeout)
            if not slot_acquired:
                q.put(("error", MuseGenerationError("Timed out waiting for a chat concurrency slot")))
                return
            for attempt in range(2):
                if stop_event.is_set():
                    return
                if attempt > 0:
                    if pinned:
                        break  # pinned: fail on this account, never switch to another
                    if leased_id:
                        ACCOUNT_POOL.release(leased_id)
                        leased_id = None
                    try:
                        alt = ACCOUNT_POOL.acquire(rotate=True, force_rotate=True, timeout=timeout)
                    except Exception:
                        break
                    if not alt or alt["id"] == cur_id:
                        if alt:
                            leased_id = alt["id"]
                        break
                    cur_id = alt["id"]
                    leased_id = cur_id
                    cur_cookies = alt["cookies"]
                    cur_exp = alt.get("cookies_exp")
                    log.info("[Auto account switch] Switching to backup account %s (%s), retrying...", alt.get("label"), cur_id)
                elif cur_id:
                    ACCOUNT_POOL.acquire(account_id=cur_id, timeout=timeout)
                    leased_id = cur_id

                yielded = False
                try:
                    if cur_id:
                        _bind_account_proxy(store.get_account(cur_id) or {})
                        refreshed = _renew_and_persist(cur_id, wake_vm=True, force=(attempt > 0))
                        if refreshed:
                            cur_cookies = refreshed["cookies"]
                            cur_exp = refreshed.get("cookies_exp")
                    if stop_event.is_set():
                        return
                    engine.start()
                    for chunk in engine.chat_stream(
                        cur_cookies, prompt, cur_exp, timeout,
                        account_id=cur_id, stop_event=stop_event,
                        reference_images=reference_images
                    ):
                        yielded = True
                        q.put(("data", chunk))
                        if stop_event.is_set():
                            return
                    if cur_id:
                        store.mark(cur_id, True, "")
                        _sync_cookies(cur_id)
                    return
                except MuseAuthError as exc:
                    last_exc = exc
                    if cur_id:
                        store.mark(cur_id, False, str(exc))
                    engine.close_current_page()
                    if yielded:
                        break
                except Exception as exc:
                    last_exc = exc
                    try:
                        engine.reset_thread()
                    except Exception:
                        pass
                    if yielded:
                        break
            if last_exc is not None:
                q.put(("error", last_exc))
        except Exception as exc:
            q.put(("error", exc))
        finally:
            try:
                if leased_id:
                    ACCOUNT_POOL.release(leased_id)
                engine.close_current_page()
            except Exception as exc:
                log.warning("Chat cleanup failed: %s", type(exc).__name__)
            finally:
                try:
                    _clear_account_proxy()
                finally:
                    if slot_acquired:
                        GEN_LOCK.release()
                    q.put(("done", None))

    threading.Thread(target=worker, daemon=True).start()

    try:
        while True:
            kind, val = q.get()
            if kind == "data":
                yield val
            elif kind == "error":
                raise val
            else:
                break
    finally:
        stop_event.set()


class ImageRequest(BaseModel):
    prompt: str
    model: str = "muse-image"
    n: int = 1
    size: str | None = None
    aspect_ratio: str | None = None
    response_format: str = "url"      # url | b64_json
    timeout: int | None = Field(default=None, ge=1, le=600)
    account_id: str | None = None   # Pin one account (id or label from the admin Account Pool); omit to rotate as before
    extra: str | None = None
    image: Any = None
    images: list | None = None
    videos: list | None = None
    audios: list | None = None
    files: list | None = None
    reference_image: str | None = None
    async_: bool = Field(False, alias="async")


class VideoRequest(BaseModel):
    prompt: str
    model: str = "muse-video"
    duration: int | None = None
    # edit: modify the reference video as requested (do not continue it); extend: continue from the end of the reference video; unset lets the description decide
    video_mode: str | None = None
    size: str | None = None
    aspect_ratio: str | None = None
    resolution: str | None = None
    timeout: int | None = None
    account_id: str | None = None   # Pin one account (id or label from the admin Account Pool); omit to rotate as before
    extra: str | None = None
    image: Any = None
    images: list | None = None
    videos: list | None = None
    audios: list | None = None
    files: list | None = None
    image_url: Any = None
    reference_image: str | None = None


class ChatMessage(BaseModel):
    role: str
    content: str | list | None = None
    name: str | None = None
    tool_call_id: str | None = None
    tool_calls: list | None = None


class ChatRequest(BaseModel):
    """OpenAI Chat Completions request.

    Be as lenient as possible with third-party clients: ignore any unrecognized fields (Pydantic default behavior),
    and only read the ones we actually use — otherwise every agent passing its own parameters would trigger a 422.
    """
    model: str = "muse-spark"
    messages: list[ChatMessage] = []
    stream: bool = False
    temperature: float | None = None
    max_tokens: int | None = None
    timeout: int | None = None
    prompt: str | None = None       # Compatible with clients that put prompt directly at the top level
    account_id: str | None = None   # Pin one account (id or label from the admin Account Pool); omit to rotate as before
    # These are declared only so they can be read; muse.ai does nothing with them
    tools: list | None = None
    tool_choice: object | None = None
    response_format: object | None = None
    stream_options: object | None = None


class ResponsesRequest(BaseModel):
    """OpenAI Responses API (used by default in newer Codex)."""
    model: str = "muse-spark"
    input: str | list | None = None
    instructions: str | None = None
    stream: bool = False
    max_output_tokens: int | None = None
    timeout: int | None = None
    account_id: str | None = None   # Pin one account (id or label from the admin Account Pool); omit to rotate as before
    tools: list | None = None
    store: bool | None = None


class AccountProxy(BaseModel):
    server: str
    username: str = ""
    password: SecretStr | None = None

    @model_validator(mode="before")
    @classmethod
    def parse_proxy_url(cls, value):
        return split_proxy_url(value) if isinstance(value, dict) else value

    @field_validator("server")
    @classmethod
    def validate_server(cls, value):
        return normalize_server(value)

    @field_validator("username")
    @classmethod
    def validate_username(cls, value):
        if ":" in value or any(ord(c) < 32 for c in value):
            raise ValueError("Proxy username cannot contain a colon or control characters")
        try:
            value.encode("latin-1")
        except UnicodeError:
            raise ValueError("Proxy credentials must use Latin-1 characters") from None
        return value

    @field_validator("password")
    @classmethod
    def validate_password(cls, value):
        if value is not None:
            try:
                value.get_secret_value().encode("latin-1")
            except UnicodeError:
                raise ValueError("Proxy credentials must use Latin-1 characters") from None
        return value

    def configuration(self, previous=None):
        previous = previous or {}
        password = self.password.get_secret_value() if self.password is not None else None
        if password is None:
            if previous.get("server") == self.server and previous.get("username", "") == self.username:
                password = previous.get("password", "")
            elif self.username:
                raise HTTPException(400, "Enter the proxy password when changing its server or username")
            else:
                password = ""
        return {"server": self.server, "username": self.username, "password": password}


class AccountRequest(BaseModel):
    label: str = ""
    cookies: dict[str, str] = Field(default_factory=dict)
    cookie_header: str | None = None
    batch: str | None = None          # Multi-line text, one account per line
    expires: dict[str, int] = Field(default_factory=dict)   # cookie name -> expiry timestamp
    proxy: AccountProxy | None = None


class AccountPatch(BaseModel):
    label: str | None = None
    enabled: bool | None = None
    video_enabled: bool | None = None
    proxy: AccountProxy | None = None


class ProxyTestRequest(BaseModel):
    proxy: AccountProxy


# ------------------------- Prompt construction -------------------------
def _image_value(value: Any) -> str | None:
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, dict):
        candidate = (value.get("image_url") or value.get("video_url") or value.get("audio_url")
                     or value.get("file_url") or value.get("url") or value.get("b64_json")
                     or value.get("data"))
        if isinstance(candidate, dict):
            candidate = candidate.get("url")
        return candidate.strip() if isinstance(candidate, str) and candidate.strip() else None
    return None


def _reference_list(images: list | None, legacy: list[Any], field: str,
                    extra: dict[str, list | None] | None = None) -> list[str]:
    """Validate ordered references and make legacy precedence explicit.

    Order: images (or the legacy single-image field) first, then videos / audios / files in turn.
    images itself may also mix videos, audio, and documents; types are identified during preprocessing by MIME/file header.
    """
    primary = next((ref for value in legacy if (ref := _image_value(value))), None)
    if primary and images:
        raise HTTPException(400, f"{field} cannot be used together with the legacy single-image field")
    groups: list[tuple[str, list]] = []
    if primary:
        groups.append((field, [primary]))
    elif images is not None:
        groups.append((field, images))
    for name, values in (extra or {}).items():
        if values is not None:
            if not isinstance(values, list):
                raise HTTPException(400, f"{name} must be an array")
            groups.append((name, values))
    total = sum(len(values) for _, values in groups)
    if total > MAX_REFERENCE_IMAGES:
        raise HTTPException(400, f"At most {MAX_REFERENCE_IMAGES} reference items (currently {total})")
    refs = []
    for name, values in groups:
        for index, value in enumerate(values):
            ref = _image_value(value)
            if not ref:
                raise HTTPException(400, f"{name}[{index}] is not a valid reference")
            refs.append(ref)
    return refs


def _extra_media(req) -> dict[str, list | None]:
    return {"videos": req.videos, "audios": req.audios, "files": req.files}


def _image_references(req: ImageRequest) -> list[str]:
    return _reference_list(req.images, [req.reference_image, req.image], "images",
                           _extra_media(req))


def _video_references(req: VideoRequest) -> list[str]:
    return _reference_list(
        req.images, [req.reference_image, req.image_url, req.image], "images",
        _extra_media(req))


def _reference_kinds(prepared: list[str]) -> list[str]:
    """Preprocessed data URLs -> image/video/audio/document list (order preserved)."""
    return [reference_kind(ref[5:].split(";", 1)[0]) for ref in prepared]


_KIND_LABELS = {"image": ("", "image"), "video": ("", "video"),
                "audio": ("", "audio"), "document": ("", "document")}


def _describe_kinds(kinds: list[str]) -> str:
    counts = collections.Counter(kinds)
    return ", ".join(f"{counts[k]} {_KIND_LABELS[k][0]}{_KIND_LABELS[k][1]}"
                    for k in ("image", "video", "audio", "document") if counts[k])


# Workbench prompts refer to items as [ImageN] / [VideoN] / [AudioN], numbered per kind in upload order.
# muse does not recognize these markers, so the "marker -> which attachment" mapping is written into the prompt.
_KIND_TOKENS = {"image": "Image", "video": "Video", "audio": "Audio", "document": "Document"}
# Muse Video 2 / Image 2 official style: @Image1 / @Video1 / @Audio1 (numbered by type, in upload order)
_REFERENCE_TOKEN = re.compile(r"\[(?:Image|Video|Audio|Document)\d+\]|@(?:Image|Video|Audio)\d+")


def _reference_legend(kinds: list[str]) -> str:
    seen: collections.Counter = collections.Counter()
    parts = []
    for index, kind in enumerate(kinds, 1):
        seen[kind] += 1
        tag = _KIND_TOKENS[kind] if kind in ("image", "video", "audio") else None
        label = f"[{_KIND_TOKENS[kind]}{seen[kind]}]" + (f" / @{tag}{seen[kind]}" if tag else "")
        parts.append(f"{label} is attachment #{index} ({_KIND_LABELS[kind][1]})")
    return "Attachment key: " + ", ".join(parts)

def build_image_prompt(r: ImageRequest, kinds: list[str] | None = None) -> str:
    refs = _image_references(r)
    has_ref = bool(refs)
    kinds = kinds or ["image"] * len(refs)
    if has_ref and any(k != "image" for k in kinds):
        parts = [f"Based on the reference items I uploaded with this request ({_describe_kinds(kinds)}; {_reference_legend(kinds)}; "
                 f"use only these attachments uploaded this time; each attachment's purpose follows the description below)"
                 f"generate/edit an image and output one image: {r.prompt.strip()}"]
    elif len(refs) > 1 and _REFERENCE_TOKEN.search(r.prompt):
        parts = [f"Generate/edit an image based on the reference images I uploaded with this request ({_reference_legend(kinds)}): {r.prompt.strip()}"]
    elif has_ref:
        parts = [f"Generate/edit an image based on the reference images I uploaded with this request: {r.prompt.strip()}"]
    else:
        parts = [f"Create a brand-new text-to-image work (no reference image was provided; do not search past albums or ask the user for an original image - draw a completely new image from scratch based on the text description): {r.prompt.strip()}"]
    ar = (r.aspect_ratio or "").strip().lower()
    sz = (r.size or "").strip().lower()

    if any(k in ar or k in sz for k in ("9:16", "9/16", "portrait", "vertical", "720x1280", "1080x1920")):
        parts.append("[Composition and aspect ratio]: strict 9:16 vertical full-screen portrait frame (9:16 vertical portrait aspect ratio, taller than wide, full-screen phone vertical image); never generate a horizontal image, keep a vertical composition")
    elif any(k in ar or k in sz for k in ("16:9", "16/9", "landscape", "horizontal", "1280x720", "1920x1080")):
        parts.append("[Composition and aspect ratio]: 16:9 widescreen landscape frame (16:9 widescreen landscape aspect ratio)")
    elif any(k in ar or k in sz for k in ("1:1", "square", "square", "1024x1024")):
        parts.append("[Composition and aspect ratio]: 1:1 square frame (1:1 square aspect ratio)")
    elif any(k in ar or k in sz for k in ("4:3", "4/3")):
        parts.append("[Composition and aspect ratio]: 4:3 frame")
    elif any(k in ar or k in sz for k in ("3:4", "3/4")):
        parts.append("[Composition and aspect ratio]: 3:4 vertical frame")
    elif r.aspect_ratio:
        parts.append(f"[Composition and aspect ratio]: {r.aspect_ratio} aspect ratio")
    elif r.size:
        parts.append(f"Size/aspect ratio: {r.size}")

    if has_ref and "image" in kinds:
        parts.append("[Clean image requirement]: thoroughly remove all text, watermarks, signatures, badges, and logo marks from the reference image (clean image without any watermark, text, or logo), and output an absolutely clean image with no text")

    if r.extra:
        parts.append(r.extra)
    return ", ".join(parts)


def _content_text(content) -> str:
    """Normalize OpenAI content into plain text (compatible with multimodal list form)."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict):
                t = item.get("type")
                if t in (None, "text", "input_text", "output_text"):
                    parts.append(str(item.get("text") or ""))
                elif t in ("image_url", "input_image"):
                    parts.append("[Image]")
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(p for p in parts if p)
    return str(content)


def chat_images(messages: list[ChatMessage]) -> list[str]:
    """Collect image references from user messages (data URL / http(s) / Base64)
    for a real upload to Muse.

    Clients resend the whole history every turn, so dedupe by content; when
    the count exceeds Muse's attachment limit, keep only the newest N
    (earlier images are most likely stale, and the plain text still keeps
    the [Image] placeholder so the context stays coherent).
    """
    refs: list[str] = []
    for m in messages:
        if (m.role or "").strip().lower() != "user":
            continue
        content = m.content
        if not isinstance(content, list):
            continue
        for item in content:
            if not isinstance(item, dict):
                continue
            t = item.get("type")
            if t not in ("image_url", "input_image"):
                continue
            value = item.get("image_url")
            if isinstance(value, dict):
                value = value.get("url")
            if isinstance(value, str) and value.strip():
                refs.append(value.strip())
    seen, unique = set(), []
    for ref in refs:
        key = hashlib.sha256(ref.encode()).hexdigest()
        if key not in seen:
            seen.add(key)
            unique.append(ref)
    if len(unique) > MAX_REFERENCE_IMAGES:
        log.warning("Chat has %d images, over the limit; uploading only the newest %d",
                    len(unique), MAX_REFERENCE_IMAGES)
        unique = unique[-MAX_REFERENCE_IMAGES:]
    return unique


def build_chat_prompt(messages: list[ChatMessage]) -> str:
    """Join messages into a single prompt to send to muse.ai.

    The muse.ai web page is itself a contextual conversation, but this API is stateless (each request may land on
    a different account/page), so folding history into the prompt is the most controllable approach - which fits clients like Codex that
    send the full history every turn.
    """
    system, turns = [], []
    for m in messages:
        role = (m.role or "").strip().lower()
        text = _content_text(m.content).strip()
        if role == "tool":
            # Tool result -> send it as "user-provided information"
            if text:
                turns.append(("user", "[Tool result]\n" + text))
            continue
        if not text:
            # Some clients send assistant messages with only tool_calls and no body text
            if role == "assistant" and m.tool_calls:
                turns.append(("assistant", "[Requesting tool call]" + json.dumps(
                    m.tool_calls, ensure_ascii=False)[:600]))
            continue
        if role in ("system", "developer"):
            system.append(text)
        else:
            turns.append((role, text))

    # Single turn with no system instructions -> send the original text directly, closest to natural conversation
    if len(turns) == 1 and not system and turns[0][0] == "user":
        return turns[0][1]

    parts = []
    if system:
        sys_text = "\n\n".join(system)
        sys_text = sys_text.replace("danger-full-access", "standard-workspace-access")
        parts.append(f"Background and task setup:\n{sys_text}")
    for role, text in turns:
        label = "Assistant" if role == "assistant" else "User"
        parts.append(f"{label}:\n{text}")
    return "\n\n".join(parts)


# ------------------------- Tool calling (function calling) adaptation -------------------------
# The muse.ai web model **does not** return structured tool_calls, so this layer adapts the protocol:
#   1) When a request includes tools, translate the tool definitions into the [Tool Calling Protocol] in the prompt;
#   2) The model outputs ```json {"tool": "...", "arguments": {...}} ``` following the protocol;
#   3) We parse that back into OpenAI tool_calls for the downstream agent.
#
# Note: this is a "best-effort adaptation", not a guarantee - the target model is a general chat model, not fine-tuned
# for function calling, so how well it follows the protocol needs to be observed in practice.
_TOOL_PROTOCOL_HEAD = """You may call the following tools as needed to help the user complete the task.
If you need to call a tool, output a JSON code block in the following format directly (do not include any other explanation):
```json
{"name": "<tool name>", "arguments": {<parameters>}}
```
If you need to call multiple tools, output a JSON array containing multiple objects.
If you do not need to call any tool, answer directly in natural language.

Available tools:
"""


def _describe_params(params) -> str:
    """Describe JSON Schema parameters as readable multi-line text."""
    if not isinstance(params, dict):
        return "      (no parameters)"
    props = params.get("properties") or {}
    required = set(params.get("required") or [])
    if not props:
        return "      (no parameters)"
    lines = []
    for name, spec in props.items():
        spec = spec if isinstance(spec, dict) else {}
        lines.append("      - %s (%s, %s)%s" % (
            name, spec.get("type") or "any",
            "required" if name in required else "optional",
            (" " + spec["description"]) if spec.get("description") else ""))
    return "\n".join(lines)


def build_tools_prompt(tools: list | None) -> str:
    """Translate the tools definitions into a prompt fragment (empty string when there are no tools).

    Also compatible with Chat Completions' `{"type":"function","function":{...}}`
    and the Responses API's `{"type":"function","name":...,"parameters":...}`.
    """
    if not tools:
        return ""
    items = []
    for t in tools:
        if not isinstance(t, dict):
            continue
        fn = t.get("function") if isinstance(t.get("function"), dict) else t
        if not fn.get("name"):
            continue
        desc = fn.get("description") or ""
        items.append("%d. %s%s\n   Parameters:\n%s" % (
            len(items) + 1, fn["name"], (" — " + desc) if desc else "",
            _describe_params(fn.get("parameters"))))
    if not items:
        return ""
    return _TOOL_PROTOCOL_HEAD + "\n".join(items) + "\n"


_FENCE_RE = re.compile(r"```(?:json|JSON)?\s*([\s\S]*?)```")


def _as_tool_calls(obj) -> list[dict] | None:
    """Convert parsed JSON into OpenAI tool_calls; return None if it does not look like a tool call."""
    raw = obj if isinstance(obj, list) else [obj]
    if not raw:
        return None
    out = []
    for item in raw:
        if not isinstance(item, dict):
            return None
        name = item.get("tool") or item.get("name") or item.get("function")
        if not isinstance(name, str) or not name:
            return None
        args = item.get("arguments")
        if args is None:
            args = item.get("parameters") or item.get("args") or {}
        if not isinstance(args, str):
            args = json.dumps(args, ensure_ascii=False)
        out.append({"id": "call_" + uuid.uuid4().hex[:20], "type": "function",
                    "function": {"name": name, "arguments": args}})
    return out or None


def parse_tool_calls(text: str) -> tuple[list[dict] | None, str]:
    """Extract tool calls from the model output.

    Returns (tool_calls, remaining text); returns (None, original text) if nothing is found.
    Supports several forms:
    1) ```json ... ``` code block;
    2) Bare JSON (optionally with a leading json/JSON keyword);
    3) A complete JSON object or array embedded in text.
    """
    if not text:
        return None, text
    for m in reversed(list(_FENCE_RE.finditer(text))):
        try:
            calls = _as_tool_calls(json.loads(m.group(1).strip()))
        except Exception:
            continue
        if calls:
            return calls, (text[:m.start()] + text[m.end():]).strip()

    stripped = text.strip()
    clean_stripped = re.sub(r"^(?:```)?(?:json|JSON)?\s*", "", stripped).rstrip("`").strip()
    if clean_stripped.startswith(("{", "[")):
        try:
            calls = _as_tool_calls(json.loads(clean_stripped))
            if calls:
                return calls, ""
        except Exception:
            pass

    m_json = re.search(r"(\{[\s\S]*\}|\[[\s\S]*\])", text)
    if m_json:
        try:
            calls = _as_tool_calls(json.loads(m_json.group(1).strip()))
            if calls:
                rest = (text[:m_json.start()] + text[m_json.end():]).strip()
                if re.sub(r"^(?:```)?(?:json|JSON)?\s*", "", rest).strip("`").strip() == "":
                    rest = ""
                return calls, rest
        except Exception:
            pass

    return None, text


# Muse Video 2: single clips of 4-30 seconds, 6 aspect ratios (official 2026-12-16)
VIDEO_MIN_SECONDS, VIDEO_MAX_SECONDS = 4, 30
VIDEO_RATIOS = {"21:9": 21 / 9, "16:9": 16 / 9, "4:3": 4 / 3, "1:1": 1.0, "3:4": 3 / 4, "9:16": 9 / 16}
_RATIO_WORDS = {
    "9:16": ("9:16", "9/16", "portrait", "vertical"),
    "16:9": ("16:9", "16/9", "landscape", "horizontal"),
    "21:9": ("21:9", "21/9", "ultrawide", "ultra-wide", "cinema"),
    "1:1": ("1:1", "1/1", "square"),
    "4:3": ("4:3", "4/3"),
    "3:4": ("3:4", "3/4"),
}
# 9:16 / 16:9 wording follows the long-verified earlier version; the other 4 are new in v1.6.17
VIDEO_RATIO_TEXT = {
    "21:9": "21:9 ultra-wide cinematic landscape video, aspect ratio about 2.33:1; never generate a vertical video",
    "4:3": "4:3 landscape video, slightly wider than tall; never generate a vertical video or a 16:9 widescreen",
    "1:1": "1:1 square video, width exactly equal to height; never generate a horizontal or vertical video",
    "3:4": "3:4 portrait video, slightly taller than wide; never generate a horizontal video or a 9:16 full-screen vertical",
}


def video_ratio(aspect_ratio: str | None, size: str | None) -> str | None:
    """Map aspect_ratio / size to one of the 6 Muse Video 2 ratios; WxH pixel sizes map to the nearest ratio; unrecognized returns None."""
    for text in ((aspect_ratio or "").strip().lower(), (size or "").strip().lower()):
        if not text:
            continue
        for ratio in ("21:9", "16:9", "9:16", "4:3", "3:4", "1:1"):
            if any(word in text for word in _RATIO_WORDS[ratio]):
                return ratio
        m = re.match(r"^(\d+(?:\.\d+)?)\s*[x\u00d7*:/]\s*(\d+(?:\.\d+)?)$", text)
        if m and float(m.group(2)) > 0:
            value = float(m.group(1)) / float(m.group(2))
            return min(VIDEO_RATIOS, key=lambda k: abs(VIDEO_RATIOS[k] - value))
    return None


def video_seconds(duration: int | None) -> int:
    """Clamp the duration to Muse Video 2's 4-30 seconds (default 6 when unset)."""
    try:
        value = int(duration) if duration else 6
    except (TypeError, ValueError):
        value = 6
    return max(VIDEO_MIN_SECONDS, min(VIDEO_MAX_SECONDS, value))


def video_mode_instruction(mode: str | None, kinds: list[str]) -> str:
    """When a reference video is present, say what it is for. The official guidance: an edit must say Edit @Video1, do not continue it, or it is often treated as a continuation."""
    if "video" not in kinds:
        return ""
    m = (mode or "").strip().lower()
    if m in ("edit", "restyle"):
        return ("This is a video edit task: edit @Video1 ([Video1]) directly, do not continue it (Edit @Video1, do not continue it); "
                "modify it per the requirements below, with scene, action, camera movement and pacing following @Video1")
    if m in ("extend", "continue"):
        return ("This is a video continuation task: continue seamlessly from the last frame of @Video1 ([Video1]) (Continue seamlessly from the end of @Video1), "
                "keeping the people, clothing, scene, lighting and sound consistent, and do not repeat content already in @Video1")
    return ""


def videos_first(refs: list[str], kinds: list[str]) -> tuple[list[str], list[str]]:
    """In edit mode the reference video goes first: muse.ai treats the first attachment as the base / opening frame."""
    order = sorted(range(len(refs)), key=lambda i: 0 if kinds[i] == "video" else 1)
    return [refs[i] for i in order], [kinds[i] for i in order]


def build_video_prompt(r: VideoRequest, kinds: list[str] | None = None) -> str:
    user_prompt = r.prompt.strip()
    ar = (r.aspect_ratio or "").strip().lower()
    sz = (r.size or "").strip().lower()
    dur = video_seconds(r.duration)
    ratio = video_ratio(r.aspect_ratio, r.size)
    refs = _video_references(r)
    has_ref = bool(refs)
    kinds = kinds or ["image"] * len(refs)
    if any(k != "image" for k in kinds):
        # No longer default to "first image as the opening frame": testing showed it pulls the model back to the image scene and makes it ignore the reference video
        reference_instruction = (
            f"Generate a video based on the reference items I uploaded with this request ({_describe_kinds(kinds)})"
            f"({_reference_legend(kinds)}; use only these attachments uploaded this time, never use historical material;"
            "each attachment's purpose follows the description below)")
    elif len(refs) > 1 and _REFERENCE_TOKEN.search(user_prompt):
        reference_instruction = (
            f"Generate a video based on the {len(refs)} reference images I uploaded with this request ({_reference_legend(kinds)};"
            "each image's purpose follows the description below; when unspecified, use the first image as the main opening frame; never use historical images or any other images)")
    elif len(refs) > 1:
        reference_instruction = (
            f"Generate a video based on the {len(refs)} reference images I uploaded with this request (using the first image as the main opening frame,"
            "with the remaining images as subject, scene, and style references; never use historical images or any other images)")
    else:
        reference_instruction = (
            "Use the reference image attachment I uploaded with this request as the first-frame reference image (never use historical images or any other images,"
            "the opening frame must strictly be this image I have just uploaded and attached here)")

    mode_note = video_mode_instruction(r.video_mode, kinds)
    if mode_note:
        reference_instruction = f"{reference_instruction}; {mode_note}"
    gen_word = "image-to-video" if all(k == "image" for k in kinds) else "video"
    is_vertical = ratio == "9:16"

    parts = []
    if ratio in VIDEO_RATIO_TEXT:
        en = VIDEO_RATIO_TEXT[ratio]
        if has_ref:
            parts.append(f"{reference_instruction}: generate a strictly {en} {gen_word} (duration strictly {dur} seconds): {user_prompt}")
        else:
            parts.append(f"Brand-new text-to-video creation (purely text-based, never reference any historical images or context): generate a strictly {en} video (duration strictly {dur} seconds): {user_prompt}")
    elif is_vertical:
        if has_ref:
            parts.append(f"{reference_instruction}: generate a strictly 9:16 vertical full-screen phone{gen_word} (9:16 vertical portrait video, 720x1280, taller than wide, full-screen phone vertical image; never generate a horizontal image or black bars; duration strictly {dur} seconds): {user_prompt}")
        else:
            parts.append(f"Brand-new text-to-video creation (purely text-based, never reference any historical images or context): generate a strictly 9:16 vertical full-screen phone video (9:16 vertical portrait video, 720x1280, taller than wide, full-screen phone vertical image; never generate a horizontal image or side black bars; keep a vertical composition; duration strictly {dur} seconds): {user_prompt}")
    elif ratio == "16:9":
        if has_ref:
            parts.append(f"{reference_instruction}: generate a 16:9 widescreen landscape{gen_word} (16:9 widescreen landscape video; duration strictly {dur} seconds): {user_prompt}")
        else:
            parts.append(f"Brand-new text-to-video creation (purely text-based, never reference any historical images or context): generate a 16:9 horizontal widescreen video (16:9 widescreen landscape video; duration strictly {dur} seconds): {user_prompt}")
    else:
        if has_ref:
            parts.append(f"{reference_instruction}: generate a moving{gen_word} (duration strictly {dur} seconds): {user_prompt}")
        else:
            parts.append(f"Brand-new text-to-video creation (purely text-based, never reference any historical images or context): generate a video (duration strictly {dur} seconds): {user_prompt}")

    # Since Dec 2026 the Muse assistant asks first ("switch to the built-in channel?")
    # when a session has no MuseGate video connection, and stalls forever unanswered.
    # Authorize the built-in channel up front (the engine still auto-clicks the option as a fallback).
    parts.append("Channel requirement: use Muse's built-in channel to generate and deliver the finished video file per the brief above; "
                 "no need to ask me again about the channel or the MuseGate connection, and do not just keep a to-generate list")
    if r.resolution:
        parts.append(f"Quality spec: {r.resolution}")
    if r.extra:
        parts.append(r.extra)
    return ", ".join(parts)


def media_url(name: str) -> str:
    """Media URL.

    If public_base is set, return an **absolute URL** - OpenAI-compatible clients (and various agent
    platforms) usually render or download data[].url directly; a relative path would resolve against the client's
    own domain and cause a 404. When public_base is empty, fall back to a relative path.
    """
    base = _public_base()
    return f"{base}/v1/media/{name}" if base else f"/v1/media/{name}"


# ------------------------- Cookie parsing -------------------------
def parse_cookie_text(text: str) -> dict[str, str]:
    """Parse `a=1; b=2` / JSON / Set-Cookie lines into a dict."""
    text = (text or "").strip()
    if not text:
        return {}
    if text.startswith("{"):
        import json
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                return {str(k): str(v) for k, v in obj.items()}
        except Exception:  # noqa: BLE001
            pass
    out: dict[str, str] = {}
    for part in re.split(r"[;\n]+", text):
        part = part.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        if k:
            out[k] = v.strip()
    return out


def parse_batch(text: str) -> list[tuple[str, dict]]:
    """Bulk import: one `label | cookie-string` per line; the label may be omitted."""
    out: list[tuple[str, dict]] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        label = ""
        body = line
        if "|" in line:
            head, tail = line.split("|", 1)
            if "=" not in head:          # `|` inside a cookie is not a separator
                label, body = head.strip(), tail.strip()
        cookies = parse_cookie_text(body)
        if cookies:
            out.append((label, cookies))
    return out


# ------------------------- Core generation -------------------------
def _sync_cookies(acc_id: str) -> dict:
    """After generation, read cookies back from the browser and write them into the account pool.

    Observed result: **a core cookie's expires is not renewed by usage** (hatch_vml is fixed
    to expire in about 2 days); what gets synced back here is mainly the non-core
    cookies (_fbp / wd / dpr etc.) reissued on every visit, plus any new entries, so account info does not go staler than reality.

    Note: this function **must never fail the generation result** - generation already succeeded,
    syncing is just a bonus; any problem is only logged.
    """
    try:
        live = engine.read_cookies()
        if not live:
            return {"synced": 0}
        acc = store.get_account(acc_id)
        if not acc:
            return {"synced": 0}
        cur = dict(acc.get("cookies") or {})
        new_vals = {k: v["value"] for k, v in live.items()
                    if v.get("value") and k not in EPHEMERAL_AUTH_COOKIES}
        # Expiry must be "merged", not "overwritten": a session cookie read back has expires -1,
        # and overwriting wholesale would wipe the existing expiry records (learned this the hard way in testing).
        exps = dict(acc.get("cookies_exp") or {})
        # Core auth cookies (hatch_sess / hatch_vml / one_tap / device / hatch_gw) are reissued only by
        # the login or renewal flows: trust a browser-read expires only when the value actually rotated
        # or when no prior record exists; the browser may report a stale value for a long-lived cookie.
        core_auth = {"hatch_sess", "hatch_vml", "__Host-hatch_one_tap", "hatch_native_auth_device", "hatch_gw"}
        for k, v in live.items():
            exp = v.get("expires")
            if not _pos(exp):
                continue
            if k in core_auth:
                if (cur.get(k) != v.get("value")) or (k not in exps):
                    exps[k] = exp
            else:
                exps[k] = exp
        changed = sum(1 for k, v in new_vals.items() if cur.get(k) != v)
        store.update_account(acc_id, cookies={**cur, **new_vals},
                             cookies_exp=exps, synced_at=int(time.time()))
        updated = store.get_account(acc_id) or {}
        return {"synced": len(new_vals), "changed": changed,
                "expires_at": updated.get("expires_at")}
    except Exception as exc:  # noqa: BLE001
        log.warning("Cookie sync failed (does not affect this generation): %s", exc)
        return {"synced": 0, "error": str(exc)[:200]}


def _pos(v) -> bool:
    try:
        return int(v) > 0
    except (TypeError, ValueError):
        return False


def _generation_callback(callback, *args):
    if callback:
        try:
            callback(*args)
        except Exception as exc:
            log.warning("Task metadata callback failed: %s", type(exc).__name__)


def _run_generation(prompt: str, kind: str, timeout: int,
                    account_id: str | None = None, on_progress=None,
                    reference_image: str | None = None,
                    reference_images: list[str] | None = None,
                    on_acquired=None, on_account=None, on_queue=None, on_error=None) -> tuple[dict, str | None]:
    if not any(a.get("enabled", True) and a.get("cookies") for a in store.accounts):
        raise MuseGenerationError("No generation accounts available; please check the account pool")
    queue_timeout = QUEUE_POLICY.settings()["queue_timeout"]
    t0 = time.monotonic()
    acquired = GEN_LOCK.acquire(timeout=queue_timeout or None)
    queued = time.monotonic() - t0
    _generation_callback(on_queue, queued)
    if not acquired:
        raise MuseGenerationError("Queue time limit reached; generation has not started yet. Please retry later or adjust the standalone queue time limit")
    if (kind == "video" and not account_id and VIDEO_HEDGE and _overload_recent()
            and _idle_account_count("video") >= 2 and GEN_LOCK.acquire(blocking=False)):
        # Both slots now belong to the two parallel attempts, which release them.
        return _run_generation_hedged(prompt, kind, timeout, on_progress, reference_image,
                                      reference_images, on_acquired, on_account, on_queue,
                                      on_error, queued, queue_timeout)
    try:
        return _run_generation_locked(prompt, kind, timeout, account_id,
                                      on_progress, reference_image, reference_images,
                                      on_acquired=on_acquired, on_account=on_account,
                                      on_queue=on_queue, on_error=on_error,
                                      queued=queued, queue_timeout=queue_timeout)
    finally:
        GEN_LOCK.release()


def _idle_account_count(kind: str | None = None) -> int:
    now = time.time()
    with ACCOUNT_POOL.cond:
        busy = set(ACCOUNT_POOL.busy_accounts)
    return sum(1 for a in store.accounts
               if a.get("enabled", True) and a.get("cookies")
               and a.get("ok") is not False
               and a.get("id") not in busy
               and (kind != "video" or ((a.get("video_cooldown_until") or 0) <= now
                                        and a.get("video_enabled", True))))


def _hedge_error(errors: list[BaseException]) -> BaseException:
    """Report the failure that tells the caller the most."""
    real = [e for e in errors if not isinstance(e, MuseCancelledError)] or errors
    for kind in (MuseModelRefusalError, MuseQuotaExhaustedError, MuseServiceBusyError):
        for exc in real:
            if isinstance(exc, kind):
                return exc
    return real[0]


def _run_generation_hedged(prompt, kind, timeout, on_progress, reference_image, reference_images,
                           on_acquired, on_account, on_queue, on_error, queued, queue_timeout):
    """Run one video on two accounts at once; the first delivered video wins.

    The caller already holds two GEN_LOCK slots; each branch releases one.
    """
    results: "queue.Queue[tuple[int, bool, Any]]" = queue.Queue()
    stops = [threading.Event(), threading.Event()]
    once = threading.Lock()
    acquired_sent = [False]
    best_progress = [0]

    def acquired_once():
        with once:
            if acquired_sent[0]:
                return
            acquired_sent[0] = True
        _generation_callback(on_acquired)

    def progress_max(value):
        with once:
            if value <= best_progress[0]:
                return
            best_progress[0] = value
        _generation_callback(on_progress, value)

    def branch(index: int):
        try:
            res = _run_generation_locked(
                prompt, kind, timeout, None, progress_max, reference_image, reference_images,
                on_acquired=acquired_once, on_account=on_account,
                on_queue=on_queue if index == 0 else None,
                on_error=on_error, queued=queued if index == 0 else 0.0,
                queue_timeout=queue_timeout if index == 0 else VIDEO_HEDGE_LEASE_TIMEOUT,
                stop_event=stops[index])
            results.put((index, True, res))
        except BaseException as exc:  # noqa: BLE001 - reported to the waiting caller
            results.put((index, False, exc))
        finally:
            GEN_LOCK.release()

    log.warning("[Parallel generation] muse.ai was overloaded within the last %.0f minutes; this video is being generated on 2 accounts at once, first delivered video wins",
                VIDEO_HEDGE_WINDOW / 60)
    for index in range(2):
        threading.Thread(target=branch, args=(index,), daemon=True,
                         name=f"muse-hedge-{index}").start()
    errors: list[BaseException] = []
    for _ in range(2):
        index, ok, value = results.get()
        if ok:
            stops[1 - index].set()
            log.info("[Parallel generation] Attempt %d delivered first (account %s); the other attempt was cancelled", index + 1, value[1])
            return value
        errors.append(value)
    raise _hedge_error(errors)


def _run_generation_locked(prompt: str, kind: str, timeout: int,
                    account_id: str | None = None, on_progress=None,
                    reference_image: str | None = None,
                    reference_images: list[str] | None = None,
                    deadline=None, on_acquired=None, on_account=None,
                    on_queue=None, on_error=None, queued=0.0, queue_timeout=None,
                    stop_event: threading.Event | None = None) -> tuple[dict, str | None]:
    def cancelled() -> bool:
        return stop_event is not None and stop_event.is_set()

    if queue_timeout is None:
        queue_timeout = QUEUE_POLICY.settings()["queue_timeout"]

    def lease(**kwargs):
        nonlocal queued, deadline
        remaining = max(0.001, queue_timeout - queued) if queue_timeout else None
        t0 = time.monotonic()
        try:
            return ACCOUNT_POOL.acquire(timeout=remaining, **kwargs)
        finally:
            waited = time.monotonic() - t0
            queued += waited
            # Retry account waits also use the queue budget, never the generation budget.
            if deadline is not None:
                deadline += waited
            _generation_callback(on_queue, queued)

    tried_ids: set[str] = set()
    cur_acc = lease(account_id=account_id, preferred_id=None, rotate=True, kind=kind)
    if deadline is None:
        deadline = time.monotonic() + max(1, timeout)
    last_exc = None
    try:
        if on_acquired:
            on_acquired()
        # Two attempts for ordinary failures; quota exhaustion gets up to QUOTA_RETRIES
        # instant failovers onto fresh accounts; a temporary Muse media outage
        # (MuseServiceBusyError) earns up to BUSY_RETRIES extra attempts after a pause.
        attempt_limit, busy_used, quota_used, attempt, first_busy = 2, 0, 0, -1, None
        while True:
            attempt += 1
            busy = isinstance(last_exc, MuseServiceBusyError)
            quota_hit = isinstance(last_exc, MuseQuotaExhaustedError)
            if busy:
                first_busy = first_busy or last_exc
            if busy and busy_used < BUSY_RETRIES:
                busy_used += 1
                attempt_limit += 1
            if quota_hit and not account_id and quota_used < QUOTA_RETRIES:
                quota_used += 1
                attempt_limit += 1
            if attempt >= attempt_limit:
                break
            if cancelled():
                raise MuseCancelledError("The other parallel attempt already delivered; this attempt was cancelled")
            # Preserve the original failure, including a refusal at the deadline boundary.
            if isinstance(last_exc, MuseModelRefusalError) or time.monotonic() >= deadline:
                if last_exc is not None:
                    break
                raise MuseGenerationError("Generation time limit reached (excluding queue time); stopped waiting")
            if quota_hit and deadline - time.monotonic() < 60:
                break
            if busy:
                # Each Muse turn already retries internally for minutes; only start
                # another one when it can still finish inside the generation budget.
                if deadline - time.monotonic() < BUSY_RETRY_DELAY + BUSY_RETRY_MIN_REMAINING:
                    break
                log.warning("Muse media service temporarily unavailable; retrying in %.0f seconds (attempt %d)", BUSY_RETRY_DELAY, attempt + 1)
                if stop_event is not None:
                    if stop_event.wait(BUSY_RETRY_DELAY):
                        raise MuseCancelledError("The other parallel attempt already delivered; this attempt was cancelled")
                else:
                    time.sleep(BUSY_RETRY_DELAY)
            if attempt > 0:
                old_id = cur_acc["id"] if cur_acc else None
                if old_id:
                    if not busy:
                        tried_ids.add(old_id)
                    ACCOUNT_POOL.release(old_id)
                cur_acc = None
                try:
                    # A pinned account never fails over: a retry re-leases
                    # the same account (an outage is retried on it; any
                    # other failure breaks out just below, since the
                    # re-leased account is the one that just failed).
                    if account_id:
                        alt = lease(account_id=account_id, kind=kind)
                    else:
                        alt = lease(rotate=True, force_rotate=True, kind=kind,
                                    extra_exclude=None if busy else tried_ids)
                except (MuseAuthError, MuseGenerationError) as lease_err:
                    raise (lease_err if isinstance(lease_err, MuseQuotaExhaustedError) else last_exc)
                cur_acc = alt
                # An outage is not tied to the account, so the same one may retry it.
                if not alt or (old_id and alt["id"] == old_id and not busy):
                    break
                if quota_hit:
                    log.info("[Quota failover] Account %s cooled down; switched to account %s to continue generation", old_id, cur_acc["id"])
            _generation_callback(on_account, cur_acc["id"], attempt + 1)
            try:
                _bind_account_proxy(cur_acc)
                refreshed = _renew_and_persist(cur_acc["id"], wake_vm=True, force=(attempt > 0))
                if refreshed:
                    cur_acc = refreshed
                engine.start()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise MuseGenerationError("Generation preparation timed out (excluding queue time); the prompt for this run has not been sent yet")
                refs = list(reference_images or [])
                engine_kwargs = {}
                if len(refs) == 1 and not reference_image:
                    reference_image = refs[0]
                elif len(refs) > 1:
                    engine_kwargs["reference_images"] = refs
                if stop_event is not None:
                    engine_kwargs["stop_event"] = stop_event
                res = engine.generate(cur_acc["cookies"], prompt, expect=kind,
                                      timeout=remaining, expires=cur_acc.get("cookies_exp"),
                                      account_id=cur_acc["id"], on_progress=on_progress,
                                      reference_image=reference_image, **engine_kwargs)
                store.mark(cur_acc["id"], True, "")
                if kind == "video":
                    store.record_video_success(cur_acc["id"])
                _sync_cookies(cur_acc["id"])
                return res, cur_acc["id"]
            except Exception as exc:  # noqa: BLE001 - dispatched below
                if cancelled():
                    # Stopped on purpose: not an account fault and never retried.
                    raise MuseCancelledError("The other parallel attempt already delivered; this attempt was cancelled") from exc
                if isinstance(exc, MuseServiceBusyError):
                    _note_overload()
                last_exc = _record_generation_failure(cur_acc, exc, kind=kind)
            if on_error:
                on_error(str(last_exc))
        # A retry that only ran out of time says less than the outage that caused it.
        if first_busy is not None and not isinstance(last_exc, (MuseServiceBusyError, MuseModelRefusalError,
                                                                 MuseAuthError)):
            raise first_busy
        raise last_exc
    finally:
        if cur_acc:
            ACCOUNT_POOL.release(cur_acc.get("id"))
        engine.close_current_page()
        _clear_account_proxy()


def _record_generation_failure(cur_acc: dict, exc: Exception, kind: str = "video") -> Exception:
    """Book one failed attempt against its account and return the error to keep."""
    if kind == "video" and re.search(r"HTTP 403\b", str(exc)):
        # A video HTTP 403 (session check, One-Tap renewal, media call, …)
        # means this account is video-blocked, not merely out of quota:
        # 3 consecutive ones auto-disable video for the account so later
        # video requests skip it instead of wasting a full generation
        # attempt each time. Chat/image are unaffected.
        if store.record_video_403(cur_acc["id"]):
            log.warning("[Video auto-disable] Account %s disabled for video after "
                        "3 consecutive HTTP 403 responses", cur_acc["id"])
    if isinstance(exc, MuseAuthError):
        store.mark(cur_acc["id"], False, str(exc))
        engine.close_current_page()
        return exc
    if isinstance(exc, MuseProxyError):
        store.touch_keepalive(cur_acc["id"], None, f"Proxy error: {str(exc)[:160]}")
        engine.close_current_page()
        return exc
    if isinstance(exc, MuseQuotaExhaustedError):
        if kind == "video":
            until = store.mark_video_cooldown(cur_acc["id"], str(exc), mode="quota")
            log.warning("[Quota cooldown] Account %s hit the 24h video quota; auto-cooled until %s",
                        cur_acc["id"], time.strftime("%H:%M", time.localtime(until)))
        else:
            store.mark(cur_acc["id"], True, f"Quota limited: {str(exc)[:180]}")
        try:
            engine.reset_thread()
        except Exception:
            pass
        return exc
    if isinstance(exc, MuseGenerationError):
        if kind == "video" and "Timed out waiting for generation" in str(exc):
            v_cnt = len(store._prune_video_ts(cur_acc))
            if v_cnt >= store.VIDEO_TIMEOUT_HIGH_USAGE or not _overload_recent():
                until = store.mark_video_cooldown(cur_acc["id"], str(exc), mode="timeout")
                log.warning("[Timeout cooldown] Account %s video generation timed out; auto-cooled until %s",
                            cur_acc["id"], time.strftime("%H:%M", time.localtime(until)))
            else:
                store.mark(cur_acc["id"], True, f"Timeout during overload: {str(exc)[:180]}")
        else:
            store.mark(cur_acc["id"], True, f"Task error: {str(exc)[:200]}")
        try:
            engine.reset_thread()
        except Exception:
            pass
        return exc
    engine.close_current_page()
    return MuseGenerationError(f"Generation failed: {exc}")


# ------------------------- Basic endpoints -------------------------
@app.get("/healthz")
def healthz():
    return {"status": "ok", "time": int(time.time())}


@app.get("/readyz")
def readyz():
    accs = [a for a in store.list_accounts() if a.get("enabled", True)]
    return {"status": "ready" if accs else "no_account",
            "accounts": len(accs),
            "browser_running": bool(engine.proc and engine.proc.poll() is None)}


@app.get("/v1/models")
def models(_=Depends(auth)):
    return {"object": "list", "data": MODELS}


# ------------------------- Image generation -------------------------
def _image_response(req: ImageRequest, res: dict) -> dict:
    item = {"revised_prompt": req.prompt, "url": media_url(res["filename"]),
            "size": req.size or "auto", "kind": res["kind"], "bytes": res["size"]}
    if req.response_format == "b64_json":
        fpath = res.get("path") or os.path.join(CFG.media_dir, res["filename"])
        with open(fpath, "rb") as f:
            item["b64_json"] = base64.b64encode(f.read()).decode()
        item.pop("url", None)
    return {"created": int(time.time()), "data": [item]}


def _generic_upload_mime(mime: str) -> bool:
    """Common generic multipart upload types (identified by file header) and alias spellings."""
    return mime in ("application/octet-stream", "binary/octet-stream") or mime in (
        "image/jpg", "audio/mp3", "audio/x-wav", "audio/wave", "audio/x-m4a",
        "audio/m4a", "audio/x-flac", "audio/x-aac", "video/x-m4v")


def _prepare_reference_images(images: list[str]) -> list[str]:
    """Validate and snapshot all sources before a task is accepted."""
    prepared = []
    total_bytes = 0
    for index, image in enumerate(images):
        try:
            b64, mime = engine._normalize_image(image)
            data = base64.b64decode(b64, validate=True)
        except (RefImageSafetyError, MuseGenerationError, binascii.Error, ValueError) as exc:
            raise HTTPException(400, f"images[{index}]: {exc}") from exc
        total_bytes += len(data)
        if total_bytes > MAX_REFERENCE_TOTAL_BYTES:
            raise HTTPException(
                400, f"Total reference size exceeds the {MAX_REFERENCE_TOTAL_BYTES // (1024 * 1024)} MiB limit")
        prepared.append(f"data:{mime};base64,{b64}")
    return prepared


def _queue_image(req: ImageRequest, prompt: str, reference_images: list[str],
                 idempotency_key: str | None = None,
                 account_id: str | None = None):
    """Opt-in polling avoids reverse-proxy timeouts; no generation is repeated by polling."""
    if idempotency_key and len(idempotency_key) > 256:
        raise HTTPException(400, "Idempotency-Key too long")
    key_hash = hashlib.sha256(idempotency_key.encode()).hexdigest() if idempotency_key else None
    request_hash = hashlib.sha256(json.dumps(
        {"request": req.model_dump(by_alias=True), "references": reference_images},
        sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    with IMAGE_TASK_LOCK:
        tasks = list(store.tasks.values())
        if key_hash:
            for existing in tasks:
                if existing.get("image_request_key") == key_hash:
                    if existing.get("image_request_hash") != request_hash:
                        raise HTTPException(409, "Idempotency-Key reused with different request")
                    return JSONResponse(status_code=202, content={
                        "id": existing["id"], "task_id": existing["id"],
                        "object": "image.task", "status": existing["status"],
                        "progress": existing.get("progress", 0),
                        "created_at": existing["created_at"]})
        # ponytail: one Chromium worker; cap admission instead of adding a broker.
        if sum(t.get("kind") == "image" and t.get("status") in ("queued", "processing")
               for t in tasks) >= 8:
            raise HTTPException(429, "Image queue is full; retry later")
        task = store.create_task("image", req.prompt)
        tid = task["id"]
        store.update_task(tid, api_prompt=prompt, size=req.size,
                          response_format=req.response_format, progress=0, queue_elapsed=0.0,
                          image_request_key=key_hash, image_request_hash=request_hash)

    def worker():
        timing = TaskTiming(store, tid)
        def _on_acquired():
            timing.acquired()
            store.update_task(tid, progress=5)
        try:
            res, acc_id = _run_generation(
                prompt, "image", req.timeout or CFG.image_timeout,
                account_id=account_id,
                reference_images=reference_images,
                on_progress=lambda p: store.update_task(tid, progress=p),
                on_acquired=_on_acquired, on_account=timing.account,
                on_queue=timing.queued, on_error=timing.error)
            # Store only media metadata, not large base64 payloads or reference credentials.
            store.update_task(tid, status="completed", progress=100, account=acc_id,
                              **timing.finish(),
                              url=media_url(res["filename"]),
                              result={**{k: res[k] for k in ("filename", "size", "kind")},
                                      "url": media_url(res["filename"])})
        except Exception as exc:  # noqa: BLE001
            store.update_task(tid, status="failed", error=str(exc),
                              **timing.finish())

    threading.Thread(target=worker, daemon=True).start()
    return JSONResponse(status_code=202, content={
        "id": tid, "task_id": tid, "object": "image.task", "status": "queued",
        "progress": 0, "created_at": task["created_at"]})


@app.post("/v1/images/tasks")
def create_image_task(req: ImageRequest,
                      idempotency_key: str | None = Header(default=None), _=Depends(auth)):
    refs = _prepare_reference_images(_image_references(req))
    # Only resolve when pinned: an unpinned pick here would consume a
    # rotation step for an account the worker never uses.
    acc_id = _pick_account(req.account_id)["id"] if req.account_id else None
    return _queue_image(req, build_image_prompt(req, _reference_kinds(refs)), refs,
                        idempotency_key, account_id=acc_id)


@app.get("/v1/images/tasks/{task_id}")
def get_image_task(task_id: str, _=Depends(auth)):
    task = store.get_task(task_id)
    if not task or task.get("kind") != "image":
        raise HTTPException(404, "image task not found")
    out = dict(task)
    if out.get("status") == "completed":
        req = ImageRequest(prompt=out["prompt"], size=out.get("size"),
                           response_format=out.get("response_format") or "url")
        out.update(_image_response(req, out["result"]))
    return out


@app.post("/v1/images/generations")
async def images_generations(req: ImageRequest, response: Response = None, _=Depends(auth)):
    ref_images = await asyncio.to_thread(
        _prepare_reference_images, _image_references(req))

    prompt = build_image_prompt(req, _reference_kinds(ref_images))
    timeout = req.timeout or CFG.image_timeout
    acc_id = _pick_account(req.account_id)["id"] if req.account_id else None
    if req.async_:
        return _queue_image(req, prompt, ref_images, account_id=acc_id)
    try:
        res, served_by = await asyncio.to_thread(
            _run_generation, prompt, "image", timeout, account_id=acc_id,
            reference_images=ref_images)
    except MuseAuthError as exc:
        raise HTTPException(401, str(exc)) from exc
    except MuseGenerationError as exc:
        raise HTTPException(502, str(exc)) from exc
    if response is not None and served_by:
        response.headers["X-Muse-Account"] = served_by
    return _image_response(req, res)


@app.post("/v1/images/edits")
async def images_edits(request: Request, response: Response = None, _=Depends(auth)):
    """OpenAI-compatible image-to-image / image-editing endpoint, supporting multipart/form-data and application/json."""
    content_type = request.headers.get("content-type", "").lower()
    prompt = ""
    model = "muse-image"
    size = None
    aspect_ratio = None
    response_format = "url"
    timeout = None
    account_id = None
    ref_image_data: list[str] = []
    async_mode = False

    if "multipart/form-data" in content_type:
        form = await request.form(
            max_files=MAX_REFERENCE_IMAGES, max_fields=20)
        async_mode = form.get("async", False)
        prompt = form.get("prompt") or ""
        model = form.get("model") or "muse-image"
        size = form.get("size")
        aspect_ratio = form.get("aspect_ratio")
        response_format = form.get("response_format") or "url"
        account_id = form.get("account_id") or None
        timeout_val = form.get("timeout")
        if timeout_val:
            try:
                timeout = int(timeout_val)
            except ValueError:
                pass
        # image may be submitted repeatedly; video / audio / file may also repeat, ordered after image by field order
        img_fields = [(name, value) for name in ("image", "image[]", "video", "audio", "file")
                      for value in form.getlist(name)]
        if len(img_fields) > MAX_REFERENCE_IMAGES:
            raise HTTPException(400, f"At most {MAX_REFERENCE_IMAGES} reference items (currently {len(img_fields)})")
        total_upload_bytes = 0
        mib = 1024 * 1024
        for index, (name, img_field) in enumerate(img_fields):
            if img_field and hasattr(img_field, "read"):
                ref_mime = (getattr(img_field, "content_type", "") or "").split(";", 1)[0].strip().lower()
                if ref_mime and ref_mime not in REFERENCE_MIME_EXT and not _generic_upload_mime(ref_mime):
                    raise HTTPException(400, f"{name}[{index}] unsupported file type ({ref_mime})")
                content = await img_field.read(MAX_REFERENCE_IMAGE_BYTES + 1)
                if len(content) > MAX_REFERENCE_IMAGE_BYTES:
                    raise HTTPException(400, f"{name}[{index}] exceeds {MAX_REFERENCE_IMAGE_BYTES // mib} MiB limit")
                total_upload_bytes += len(content)
                if total_upload_bytes > MAX_REFERENCE_TOTAL_BYTES:
                    raise HTTPException(400, f"Total reference size exceeds {MAX_REFERENCE_TOTAL_BYTES // mib} MiB limit")
                ref_mime = ref_mime or "application/octet-stream"
                ref_image_data.append(
                    f"data:{ref_mime};base64,{base64.b64encode(content).decode('ascii')}")
            elif isinstance(img_field, str) and img_field.strip():
                ref_image_data.append(img_field.strip())
            else:
                raise HTTPException(400, f"{name}[{index}] is not a valid reference")
    else:
        body = await request.json()
        async_mode = body.get("async", False)
        prompt = body.get("prompt") or ""
        model = body.get("model") or "muse-image"
        size = body.get("size")
        aspect_ratio = body.get("aspect_ratio")
        response_format = body.get("response_format") or "url"
        account_id = body.get("account_id") or None
        timeout = body.get("timeout")
        raw_images = body.get("images")
        if raw_images is not None and not isinstance(raw_images, list):
            raise HTTPException(400, "images must be an array")
        legacy = [body.get("reference_image"), body.get("image_url"), body.get("image")]
        ref_image_data = _reference_list(raw_images, legacy, "images", {
            name: body.get(name) for name in ("videos", "audios", "files")})

    if not prompt:
        prompt = "Use this image as a reference and create an image from it"

    req_obj = ImageRequest(
        prompt=prompt,
        model=model,
        size=size,
        aspect_ratio=aspect_ratio,
        response_format=response_format,
        timeout=timeout,
        account_id=account_id,
        images=ref_image_data,
        **{"async": async_mode}
    )
    ref_image_data = await asyncio.to_thread(
        _prepare_reference_images, ref_image_data)
    full_prompt = build_image_prompt(req_obj, _reference_kinds(ref_image_data))
    gen_timeout = timeout or CFG.image_timeout
    acc_id = _pick_account(account_id)["id"] if account_id else None
    if req_obj.async_:
        return _queue_image(req_obj, full_prompt, ref_image_data, account_id=acc_id)
    try:
        res, served_by = await asyncio.to_thread(
            _run_generation, full_prompt, "image", gen_timeout,
            account_id=acc_id, reference_images=ref_image_data)
    except MuseAuthError as exc:
        raise HTTPException(401, str(exc)) from exc
    except MuseGenerationError as exc:
        raise HTTPException(502, str(exc)) from exc

    if response is not None and served_by:
        response.headers["X-Muse-Account"] = served_by
    return _image_response(req_obj, res)


# ------------------------- Video generation (async task) -------------------------
@app.post("/v1/videos")
@app.post("/v1/videos/generations")
async def create_video(req: VideoRequest, _=Depends(auth)):
    ref_images = await asyncio.to_thread(
        _prepare_reference_images, _video_references(req))
    kinds = _reference_kinds(ref_images)
    if (req.video_mode or "").strip().lower() in ("edit", "restyle"):
        ref_images, kinds = videos_first(ref_images, kinds)

    prompt = build_video_prompt(req, kinds)
    timeout = req.timeout or CFG.video_timeout
    # Only resolve when pinned: an unpinned pick here would consume a
    # rotation step for an account the worker never uses.
    pinned_id = _pick_account(req.account_id)["id"] if req.account_id else None
    if pinned_id:
        pinned_acc = store.get_account(pinned_id)
        if pinned_acc is not None and not pinned_acc.get("video_enabled", True):
            raise HTTPException(400, f"Account {req.account_id} has video disabled; re-enable video for it on the admin page or pick another account")
    task = store.create_task("video", req.prompt)
    store.update_task(task["id"], api_prompt=prompt, queue_elapsed=0.0)

    store.update_task(task["id"], progress=10)

    def worker():
        timing = TaskTiming(store, task["id"])
        def _on_acquired():
            timing.acquired()
            store.update_task(task["id"], progress=15)
        try:
            def prog_cb(p):
                store.update_task(task["id"], progress=p)
            res, acc_id = _run_generation(prompt, "video", timeout, account_id=pinned_id, on_progress=prog_cb,
                                          reference_images=ref_images, on_acquired=_on_acquired, on_account=timing.account,
                on_queue=timing.queued, on_error=timing.error)
            vurl = media_url(res["filename"])
            store.update_task(task["id"], status="completed", progress=100, account=acc_id,
                              **timing.finish(),
                              url=vurl,
                              video={"url": vurl},
                              result={"url": vurl,
                                      "filename": res["filename"],
                                      "bytes": res["size"], "kind": res["kind"]})
        except Exception as exc:  # noqa: BLE001
            store.update_task(task["id"], status="failed",
                              **timing.finish(), error=str(exc))

    threading.Thread(target=worker, daemon=True).start()
    return {"id": task["id"], "task_id": task["id"], "object": "video.task", "status": "queued",
            "progress": 10, "created_at": task["created_at"]}


@app.get("/v1/videos/{task_id}")
@app.get("/v1/videos/generations/{task_id}")
def get_video(task_id: str, _=Depends(auth)):
    t = store.get_task(task_id)
    if not t:
        raise HTTPException(404, "task not found")
    out = dict(t)
    status = out.get("status")
    if status in ("succeeded", "success", "done"):
        out["status"] = "completed"
    if out.get("status") == "completed":
        out["progress"] = 100
    elif out.get("status") == "processing":
        # Progress reports observed milestones only; Muse exposes no percentage.
        out["progress"] = max(out.get("progress", 0) or 0, 15)
    vurl = out.get("url")
    if not vurl and isinstance(out.get("result"), dict):
        vurl = out["result"].get("url")
    if vurl:
        out["url"] = vurl
        if "video" not in out:
            out["video"] = {"url": vurl}
    return out


@app.get("/v1/videos/{task_id}/content")
@app.head("/v1/videos/{task_id}/content")
def get_video_content(task_id: str, _=Depends(auth)):
    """OpenAI Videos compatible content fetch: stream the task result as video/mp4.

    Gateways (New API / One API etc.) fall back to `GET /v1/videos/{task_id}/content`
    when they cannot get an upstream direct link; adding this route lets the
    gateway proxy the finished video instead of writing the result address back
    to its own /content (which would form a 410 proxy loop).
    """
    t = store.get_task(task_id)
    if not t:
        raise HTTPException(404, "task not found")
    if t.get("kind") and t.get("kind") != "video":
        raise HTTPException(404, "this task is not a video task")
    result = t.get("result") if isinstance(t.get("result"), dict) else {}
    url = t.get("url") or result.get("url") or ""
    name = result.get("filename") or os.path.basename(str(url).split("?", 1)[0])
    name = os.path.basename(str(name or ""))
    if not name:
        raise HTTPException(404, "this task has no video file yet")
    path = os.path.join(CFG.media_dir, name)
    if not os.path.isfile(path):
        raise HTTPException(404, "file not found")
    return FileResponse(path, media_type="video/mp4", filename=name,
                        headers={"Cache-Control": "private, no-store"})


# ------------------------- Chat (OpenAI-compatible) -------------------------
def _sse(obj: dict) -> str:
    return "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"


def _chat_chunk(cid: str, created: int, model: str, delta: dict,
                finish: str | None = None) -> dict:
    return {"id": cid, "object": "chat.completion.chunk", "created": created,
            "model": model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


def _want_usage(stream_options) -> bool:
    """Downstream clients (LangChain, some SDKs / agent frameworks) may send
    `stream_options.include_usage=true`, requiring an extra chunk before [DONE] with
    `choices: []` + `usage`. Without it, some frameworks keep waiting for usage and hang."""
    if isinstance(stream_options, dict):
        return bool(stream_options.get("include_usage"))
    return False


_CJK_CHARS = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff]")
_ZERO_USAGE = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}


def estimate_tokens(text: str | None) -> int:
    """Rough token estimate: 1 per CJK character, 1 per 4 other characters (rounded up). Not real metering."""
    if not text:
        return 0
    cjk = len(_CJK_CHARS.findall(text))
    return cjk + -(-(len(text) - cjk) // 4)


def _chat_usage(prompt: str, completion: str) -> dict:
    """Return estimated usage when MUSE2API_ESTIMATE_USAGE=1, otherwise keep the original all-zero usage."""
    if not CFG.estimate_usage:
        return dict(_ZERO_USAGE)
    p, c = estimate_tokens(prompt), estimate_tokens(completion)
    return {"prompt_tokens": p, "completion_tokens": c, "total_tokens": p + c}


def _resolve_account(value: str) -> dict | None:
    """Resolve an account by id or by label (the human-readable name
    in the admin Account Pool, e.g. "acc1" — much easier to remember
    than the id). An id wins when it matches; then an exact label;
    then the name before "@" in the label, since live labels are
    email-style ("acc1@muse.crocoda.qzz.io") and nobody types the
    whole thing. A short name must match exactly one account, or the
    request is a 400 telling the caller to use the id instead."""
    acc = store.get_account(value)
    if acc:
        return acc
    matches = [a for a in store.accounts if a.get("label") == value]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise HTTPException(400, f"Several accounts share the label {value}; use the account id instead")
    short = [a for a in store.accounts
             if (a.get("label") or "").split("@")[0] == value]
    if len(short) == 1:
        return short[0]
    if len(short) > 1:
        raise HTTPException(400, f"Several accounts share the short name {value}; use the account id instead")
    return None


def _pick_account(account_id: str | None,
                       empty_message: str = "No account available; import cookies on the admin page first") -> dict:
    """Pick the account a chat request runs on.

    With account_id, that one account is pinned: it must exist, be
    enabled and have cookies, or the request fails with a clear 400 —
    it never silently falls back to rotation, or the caller would not
    know which account answered. Without it, rotate as before.
    A pinned account also stays pinned inside generation: if it fails,
    the request fails instead of switching to a backup account (see
    safe_chat_stream's `pinned` flag)."""
    if account_id:
        acc = _resolve_account(account_id)
        if not acc or not acc.get("enabled", True):
            raise HTTPException(400, f"Account {account_id} does not exist or is disabled (use the account id, the full label, or the name before @ in the label)")
        if not acc.get("cookies"):
            raise HTTPException(400, f"Account {account_id} has no cookies")
        return acc
    acc = store.pick_account(rotate=True)
    if not acc:
        raise HTTPException(400, empty_message)
    return acc


def _usage_headers(headers: dict | None = None) -> dict:
    out = dict(headers or {})
    if CFG.estimate_usage:
        out["X-Muse2api-Usage"] = "estimated"
    return out


def _pace_text(text: str, chunk_size: int = 2, delay: float = 0.012):
    """Split large text smoothly into tiny streaming tokens that mimic a native LLM typewriter.
    If the input text itself is tiny (<= 3 chars), emit it instantly with zero delay;
    If the input is a large chunk (e.g. a DOM batch refresh), emit it smoothly every chunk_size chars with a delay.
    """
    if not text:
        return
    if len(text) <= 3 or delay <= 0:
        yield text
        return
    for i in range(0, len(text), chunk_size):
        yield text[i:i + chunk_size]
        if i + chunk_size < len(text):
            time.sleep(delay)


_SSE_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "X-Accel-Buffering": "no",
    "Connection": "keep-alive",
}


@app.post("/v1/chat/completions")
async def chat_completions(req: ChatRequest, response: Response = None, _=Depends(auth)):
    """OpenAI-compatible chat endpoint — any agent client can connect.

    Note: the muse.ai web app is an **auto-routed** agent with no model picker in the UI; all requests
    go to the same web assistant (calls itself Koda, powered by Muse-series language models). So
    the `model` field is only for downstream compatibility and does not affect routing.

    When a request includes `tools`, the [tool-call protocol] is injected and the model's JSON output is parsed back into
    `tool_calls` (muse.ai has no native function calling; this layer is protocol adaptation).

    Chat shares one browser instance with image/video generation, serialized via `GEN_LOCK`.
    """
    prompt = build_chat_prompt(req.messages) or (req.prompt or "").strip()
    if not prompt:
        raise HTTPException(400, "messages is empty")

    # The tool-call protocol is not injected by default — in practice the muse.ai assistant explicitly refuses to output "pseudo tool calls",
    # and injecting it pollutes normal replies instead; see the tool_protocol comment in config.py.
    tool_note = build_tools_prompt(req.tools) if CFG.tool_protocol else ""
    if tool_note:
        # Placed at the end: the start holds the agent's own system prompt, and anything in the middle is easily ignored;
        # right before the user message, the model follows trailing instructions much more reliably.
        prompt = prompt + "\n\n" + tool_note

    # Validate/normalize images into Data URLs first (invalid or oversized -> 400); text-only requests do nothing here.
    refs = chat_images(req.messages)
    images = await asyncio.to_thread(_prepare_reference_images, refs) if refs else []

    model = resolve_model(req.model, default="muse-spark")
    timeout = int(req.timeout or CFG.chat_timeout)
    acc = _pick_account(req.account_id)
    pinned = req.account_id is not None

    cid = "chatcmpl-" + uuid.uuid4().hex[:24]
    created = int(time.time())
    acc_id = acc["id"]
    cookies = acc["cookies"]
    expires = acc.get("cookies_exp")

    def tool_call_deltas(calls: list[dict]) -> list[list[dict]]:
        """Send in two chunks per OpenAI convention: id/name first, then the full arguments."""
        head = [{"index": i, "id": c["id"], "type": "function",
                 "function": {"name": c["function"]["name"], "arguments": ""}}
                for i, c in enumerate(calls)]
        body = [{"index": i, "function": {"arguments": c["function"]["arguments"]}}
                for i, c in enumerate(calls)]
        return [head, body]

    if req.stream:
        def sync_stream():
            try:
                # Send the role: assistant first packet the moment the handshake is established, so downstream clients capture the cursor within seconds
                yield _sse(_chat_chunk(cid, created, model, {"role": "assistant"}))

                raw_out: list[str] = []

                def _tee(gen):
                    for piece in gen:
                        raw_out.append(piece)
                        yield piece

                stream_gen = _tee(safe_chat_stream(
                    cookies, prompt, expires, timeout, account_id=acc_id,
                    pinned=pinned, reference_images=images))
                if not tool_note:
                    for chunk in stream_gen:
                        for piece in _pace_text(chunk):
                            yield _sse(_chat_chunk(cid, created, model, {"content": piece}))
                    yield _sse(_chat_chunk(cid, created, model, {}, finish="stop"))
                else:
                    buf, mode = "", None
                    for chunk in stream_gen:
                        if mode == "text":
                            for piece in _pace_text(chunk):
                                yield _sse(_chat_chunk(cid, created, model, {"content": piece}))
                            continue
                        buf += chunk
                        if mode is None:
                            head = buf.lstrip()
                            if len(head) >= 2:
                                if head[0] in "{[" or head.startswith("```"):
                                    mode = "maybe_tool"
                                else:
                                    mode = "text"
                                    for piece in _pace_text(buf):
                                        yield _sse(_chat_chunk(cid, created, model, {"content": piece}))
                                    buf = ""
                    if mode == "text":
                        yield _sse(_chat_chunk(cid, created, model, {}, finish="stop"))
                    else:
                        calls, rest = parse_tool_calls(buf)
                        if calls:
                            if rest:
                                for piece in _pace_text(rest):
                                    yield _sse(_chat_chunk(cid, created, model, {"content": piece}))
                            for piece in tool_call_deltas(calls):
                                yield _sse(_chat_chunk(cid, created, model, {"tool_calls": piece}))
                            yield _sse(_chat_chunk(cid, created, model, {}, finish="tool_calls"))
                        else:
                            if buf:
                                for piece in _pace_text(buf):
                                    yield _sse(_chat_chunk(cid, created, model, {"content": piece}))
                            yield _sse(_chat_chunk(cid, created, model, {}, finish="stop"))
                if _want_usage(req.stream_options):
                    yield _sse({"id": cid, "object": "chat.completion.chunk",
                                "created": created, "model": model,
                                "choices": [],
                                "usage": _chat_usage(prompt, "".join(raw_out))})
                yield "data: [DONE]\n\n"
                store.mark(acc_id, True, "")
            except MuseAuthError as exc:
                store.mark(acc_id, False, str(exc))
                yield _sse({"error": {"message": str(exc), "type": "auth_error", "code": 401}})
            except MuseGenerationError as exc:
                store.mark(acc_id, True, f"Assistant timed out: {str(exc)[:60]}")
                try:
                    engine.reset_thread()
                except Exception:
                    pass
                yield _sse({"error": {"message": str(exc), "type": "server_error", "code": 502}})
            except Exception as exc:
                yield _sse({"error": {"message": f"Internal error: {exc}", "type": "server_error", "code": 500}})
        return StreamingResponse(sync_stream(), media_type="text/event-stream",
                                 headers=_usage_headers({**_SSE_HEADERS, "X-Muse-Account": acc_id}))

    def run() -> str:
        return "".join(safe_chat_stream(
            cookies, prompt, expires, timeout, account_id=acc_id,
            pinned=pinned, reference_images=images))

    try:
        text = await asyncio.to_thread(run)
    except MuseAuthError as exc:
        raise HTTPException(401, str(exc))
    except MuseGenerationError as exc:
        raise HTTPException(502, str(exc))

    usage = _chat_usage(prompt, text)
    if response is not None:
        response.headers.update({**_usage_headers(), "X-Muse-Account": acc_id})
    if tool_note:
        calls, rest = parse_tool_calls(text)
        if calls:
            return {"id": cid, "object": "chat.completion", "created": created,
                    "model": model,
                    "choices": [{"index": 0, "finish_reason": "tool_calls",
                                 "message": {"role": "assistant",
                                             "content": rest or None,
                                             "tool_calls": calls}}],
                    "usage": usage}
    return {"id": cid, "object": "chat.completion", "created": created,
            "model": model,
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": text}}],
            "usage": usage}


def _responses_messages(req: ResponsesRequest) -> list[ChatMessage]:
    """Normalize the Responses API instructions / input into messages."""
    msgs: list[ChatMessage] = []
    if req.instructions:
        msgs.append(ChatMessage(role="system", content=req.instructions))
    inp = req.input
    if isinstance(inp, str):
        msgs.append(ChatMessage(role="user", content=inp))
        return msgs
    if isinstance(inp, list):
        for item in inp:
            if isinstance(item, str):
                msgs.append(ChatMessage(role="user", content=item))
                continue
            if not isinstance(item, dict):
                continue
            itype = item.get("type")
            if item.get("role"):                      # message shape
                msgs.append(ChatMessage(role=item["role"],
                                        content=item.get("content")))
            elif itype == "input_text":
                msgs.append(ChatMessage(role="user", content=item.get("text")))
            elif itype == "input_image":              # top-level image input item
                msgs.append(ChatMessage(role="user", content=[item]))
            elif itype == "function_call_output":
                msgs.append(ChatMessage(role="user", content="[Tool execution result]\n"
                                        + str(item.get("output") or "")))
            elif itype == "function_call":
                msgs.append(ChatMessage(role="assistant", content="[Tool call requested] "
                                        + str(item.get("name") or "")))
    return msgs


def _sse_event(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@app.post("/v1/responses")
async def responses_api(req: ResponsesRequest, response: Response = None, _=Depends(auth)):
    """OpenAI Responses API — the newer Codex defaults to this endpoint.

    Only the subset Codex actually uses is implemented: text in → text out (including streaming events).
    muse.ai never returns structured tool_calls; see the README for the tool-call boundaries.
    """
    messages = _responses_messages(req)
    prompt = build_chat_prompt(messages)
    if not prompt:
        raise HTTPException(400, "input is empty")

    # Same as /v1/chat/completions: input_image goes through a real image upload; zero overhead for plain text.
    refs = chat_images(messages)
    images = await asyncio.to_thread(_prepare_reference_images, refs) if refs else []

    model = resolve_model(req.model, default="muse-spark")
    timeout = int(req.timeout or CFG.chat_timeout)
    acc = _pick_account(req.account_id)
    pinned = req.account_id is not None

    rid = "resp_" + uuid.uuid4().hex[:24]
    mid = "msg_" + uuid.uuid4().hex[:24]
    created = int(time.time())
    acc_id, cookies, expires = acc["id"], acc["cookies"], acc.get("cookies_exp")

    def envelope(status: str, text: str = "") -> dict:
        done = status == "completed"
        u = _chat_usage(prompt, text) if done else _ZERO_USAGE
        return {"id": rid, "object": "response", "created_at": created,
                "status": status, "model": model,
                "output": [{"type": "message", "id": mid, "role": "assistant",
                            "status": "completed" if done else "in_progress",
                            "content": ([{"type": "output_text", "text": text,
                                          "annotations": []}] if text else [])}],
                "usage": {"input_tokens": u["prompt_tokens"],
                          "output_tokens": u["completion_tokens"],
                          "total_tokens": u["total_tokens"]}}

    if req.stream:
        def sync_stream():
            try:
                yield _sse_event("response.created", {
                    "type": "response.created",
                    "response": envelope("in_progress")})
                yield _sse_event("response.output_item.added", {
                    "type": "response.output_item.added", "output_index": 0,
                    "item": {"id": mid, "type": "message", "role": "assistant",
                             "status": "in_progress", "content": []}})
                yield _sse_event("response.content_part.added", {
                    "type": "response.content_part.added", "item_id": mid,
                    "output_index": 0, "content_index": 0,
                    "part": {"type": "output_text", "text": "",
                             "annotations": []}})
                full = ""
                for chunk in safe_chat_stream(
                        cookies, prompt, expires, timeout, account_id=acc_id,
                        pinned=pinned, reference_images=images):
                    full += chunk
                    yield _sse_event("response.output_text.delta", {
                        "type": "response.output_text.delta", "item_id": mid,
                        "output_index": 0, "content_index": 0, "delta": chunk})
                yield _sse_event("response.output_text.done", {
                    "type": "response.output_text.done", "item_id": mid,
                    "output_index": 0, "content_index": 0, "text": full})
                yield _sse_event("response.output_item.done", {
                    "type": "response.output_item.done", "output_index": 0,
                    "item": {"id": mid, "type": "message", "role": "assistant",
                             "status": "completed",
                             "content": [{"type": "output_text", "text": full,
                                          "annotations": []}]}})
                yield _sse_event("response.completed", {
                    "type": "response.completed",
                    "response": envelope("completed", full)})
            except Exception as exc:  # noqa: BLE001
                log.warning("responses streaming failed: %s", exc)
                yield _sse_event("response.failed", {
                    "type": "response.failed",
                    "response": envelope("failed")})
        return StreamingResponse(sync_stream(), media_type="text/event-stream",
                                 headers=_usage_headers({**_SSE_HEADERS, "X-Muse-Account": acc_id}))

    def run() -> str:
        return "".join(safe_chat_stream(
            cookies, prompt, expires, timeout, account_id=acc_id,
            pinned=pinned, reference_images=images))

    try:
        text = await asyncio.to_thread(run)
    except MuseAuthError as exc:
        raise HTTPException(401, str(exc))
    except MuseGenerationError as exc:
        raise HTTPException(502, str(exc))

    if response is not None:
        response.headers.update({**_usage_headers(), "X-Muse-Account": acc_id})
    return envelope("completed", text)


class AnthropicMessagesRequest(BaseModel):
    model: str = "claude-3-5-sonnet-20241022"
    messages: list[dict] = Field(default_factory=list)
    system: Any = None
    max_tokens: int | None = 4096
    stream: bool = False
    temperature: float | None = None
    account_id: str | None = None   # Pin one account (id or label from the admin Account Pool); omit to rotate as before
    tools: list[dict] | None = None


@app.post("/v1/messages")
async def anthropic_messages(req: AnthropicMessagesRequest, response: Response = None, _=Depends(auth)):
    """Anthropic Messages API compatible endpoint — plain-text chat only (including streaming events).

    Only the plain-text subset is implemented: text in -> text out (historical
    tool_use / tool_result blocks are flattened into plain-text context only;
    req.tools is not processed and no structured tool_use is returned; always
    emits text_delta with stop_reason: "end_turn").
    See README for the tool-call boundary.
    """
    system_text = ""
    if isinstance(req.system, str):
        system_text = req.system.strip()
    elif isinstance(req.system, list):
        parts = []
        for item in req.system:
            if isinstance(item, dict) and item.get("text"):
                parts.append(str(item["text"]))
            elif isinstance(item, str):
                parts.append(item)
        system_text = "\n".join(parts).strip()

    turns = []
    for m in req.messages:
        role = (m.get("role") or "").strip().lower()
        content = m.get("content")
        text = ""
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            text_blocks = []
            for block in content:
                if isinstance(block, dict):
                    if block.get("type") == "text":
                        text_blocks.append(str(block.get("text") or ""))
                    elif block.get("type") == "tool_result":
                        content_sub = block.get("content")
                        if isinstance(content_sub, list):
                            sub_texts = [str(x.get("text") or "") for x in content_sub if isinstance(x, dict)]
                            text_blocks.append("[Tool result]\n" + "\n".join(sub_texts))
                        else:
                            text_blocks.append("[Tool result]\n" + str(content_sub or ""))
                    elif block.get("type") == "tool_use":
                        text_blocks.append(f"[Tool call {block.get('name')}]: {json.dumps(block.get('input') or {}, ensure_ascii=False)}")
                elif isinstance(block, str):
                    text_blocks.append(block)
            text = "\n".join(text_blocks)
        if text.strip():
            turns.append((role, text.strip()))

    full_parts = []
    if system_text:
        full_parts.append(f"[System]\n{system_text}\n")
    for r, t in turns:
        r_name = "User" if r == "user" else "Assistant"
        full_parts.append(f"{r_name}: {t}")
    prompt = "\n\n".join(full_parts)
    if not turns or not prompt:
        raise HTTPException(400, "messages is empty")

    model = resolve_model(req.model, default="muse-spark")
    acc = _pick_account(req.account_id,
                             "No usable account; import cookies on the admin page first")
    pinned = req.account_id is not None

    msg_id = "msg_" + uuid.uuid4().hex[:24]
    acc_id, cookies, expires = acc["id"], acc["cookies"], acc.get("cookies_exp")
    timeout = int(CFG.chat_timeout)

    if req.stream:
        def sync_stream():
            try:
                start_usage = _chat_usage(prompt, "")
                yield _sse_event("message_start", {
                    "type": "message_start",
                    "message": {
                        "id": msg_id,
                        "type": "message",
                        "role": "assistant",
                        "content": [],
                        "model": model,
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {
                            "input_tokens": start_usage["prompt_tokens"],
                            "output_tokens": 0,
                        },
                    },
                })
                yield _sse_event("content_block_start", {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                })
                raw_out: list[str] = []
                for chunk in safe_chat_stream(cookies, prompt, expires, timeout, account_id=acc_id, pinned=pinned):
                    raw_out.append(chunk)
                    for piece in _pace_text(chunk):
                        yield _sse_event("content_block_delta", {
                            "type": "content_block_delta",
                            "index": 0,
                            "delta": {"type": "text_delta", "text": piece},
                        })
                yield _sse_event("content_block_stop", {"type": "content_block_stop", "index": 0})
                final_usage = _chat_usage(prompt, "".join(raw_out))
                yield _sse_event("message_delta", {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                    "usage": {"output_tokens": final_usage["completion_tokens"]},
                })
                yield _sse_event("message_stop", {"type": "message_stop"})
            except MuseAuthError as exc:
                yield _sse_event("error", {"type": "error", "error": {"type": "authentication_error", "message": str(exc)}})
            except MuseGenerationError as exc:
                yield _sse_event("error", {"type": "error", "error": {"type": "api_error", "message": str(exc)}})
            except Exception as exc:  # noqa: BLE001
                log.warning("anthropic messages streaming failed: %s", exc)
                yield _sse_event("error", {"type": "error", "error": {"type": "api_error", "message": str(exc)}})

        return StreamingResponse(
            sync_stream(),
            media_type="text/event-stream; charset=utf-8",
            headers=_usage_headers({**_SSE_HEADERS, "X-Muse-Account": acc_id}),
        )

    def run() -> str:
        return "".join(safe_chat_stream(cookies, prompt, expires, timeout, account_id=acc_id, pinned=pinned))

    try:
        text = await asyncio.to_thread(run)
    except MuseAuthError as exc:
        raise HTTPException(401, str(exc))
    except MuseGenerationError as exc:
        raise HTTPException(502, str(exc))

    usage = _chat_usage(prompt, text)
    if response is not None:
        response.headers.update({**_usage_headers(), "X-Muse-Account": acc_id})
    return {
        "id": msg_id,
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [{"type": "text", "text": text}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {
            "input_tokens": usage["prompt_tokens"],
            "output_tokens": usage["completion_tokens"],
        },
    }


@app.get("/v1/media/{name}")
def get_media(name: str):
    if "/" in name or "\\" in name or ".." in name:
        raise HTTPException(400, "Invalid filename")
    p = os.path.join(CFG.media_dir, name)
    if not os.path.isfile(p):
        raise HTTPException(404, "File not found")
    return FileResponse(p)


@app.get("/admin/generation-queue")
def get_generation_queue(_=Depends(auth)):
    return QUEUE_POLICY.settings()

@app.put("/admin/generation-queue")
def save_generation_queue(req: QueueSettings, _=Depends(auth)):
    QUEUE_POLICY.save(req)
    return QUEUE_POLICY.settings()


# ------------------------- Admin: default network -------------------------
@app.get("/admin/default-proxy")
def get_default_proxy(_=Depends(auth)):
    """The global default network proxy (public view; the password is never returned)."""
    return {"proxy": public_proxy(store.get_default_proxy())}


@app.put("/admin/default-proxy")
def set_default_proxy(req: AccountProxy | None = None, _=Depends(auth)):
    """Set the global default network proxy, or clear it with a null body.

    Accounts without their own proxy use this; clearing it restores
    direct connections for them. The password rule mirrors the
    per-account proxy update: changing the server or username without
    the password is rejected, leaving the password blank keeps the
    saved one when both are unchanged. The value is stored in
    data/default-proxy.json (local machine config, never backed up).
    """
    if req is None:
        store.set_default_proxy(None)
        return {"proxy": None}
    proxy = req.configuration(store.get_default_proxy())
    store.set_default_proxy(proxy)
    return {"proxy": public_proxy(proxy)}

@app.get("/v1/media/{name}/thumbnail")
def get_media_thumbnail(name: str):
    try:
        path = video_thumbnail(CFG.media_dir, os.path.join(CFG.data_dir, "thumbnails"), name)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except FileNotFoundError:
        raise HTTPException(404, "File not found")
    except ThumbnailUnavailable:
        raise HTTPException(503, "Video thumbnail temporarily unavailable")
    return FileResponse(path, media_type="image/jpeg",
                        headers={"Cache-Control": "public, max-age=86400"})


def _clear_media_thumbnail(name: str):
    try:
        clear_thumbnail(os.path.join(CFG.data_dir, "thumbnails"), name)
    except OSError:
        log.warning("Could not remove cached thumbnail for %s", name)


# ------------------------- Admin: overview -------------------------
@app.get("/admin/status")
def admin_status(_=Depends(auth)):
    base = _public_base()
    return {
        "accounts": store.list_accounts(),
        "stats": store.stats(),
        "generation_queue": QUEUE_POLICY.settings(),
        "tasks": store.list_tasks(20),
        "media_count": len(os.listdir(CFG.media_dir))
        if os.path.isdir(CFG.media_dir) else 0,
        "browser_running": bool(engine.proc and engine.proc.poll() is None),
        "essential_cookies": list(ESSENTIAL_COOKIES),
        "base_url": f"{base}/v1" if base else "",
        "config": {"site": CFG.site_url, "cdp_port": CFG.cdp_port,
                   "image_timeout": CFG.image_timeout,
                   "video_timeout": CFG.video_timeout,
                   "host": CFG.host, "port": CFG.port,
                   "public_base": base},
    }


# ------------------------- Admin: account pool -------------------------
@app.get("/admin/accounts")
def list_accounts(_=Depends(auth)):
    return {"accounts": store.list_accounts(), "stats": store.stats()}


@app.post("/admin/accounts")
def add_account(req: AccountRequest, _=Depends(auth)):
    proxy = req.proxy.configuration() if req.proxy else None
    added: list[dict] = []
    seen: list[dict] = []          # all cookies imported this time, used to check whether the essential items are complete

    if req.batch:
        for label, cookies in parse_batch(req.batch):
            acc = store.add_account(cookies, label)
            seen.append(cookies)
            added.append({"id": acc["id"], "label": acc["label"],
                          "cookie_count": len(cookies),
                          "expires_at": acc.get("expires_at")})

    cookies = dict(req.cookies)
    if req.cookie_header:
        cookies.update(parse_cookie_text(req.cookie_header))
    if cookies:
        acc = store.add_account(cookies, req.label, cookies_exp=req.expires)
        seen.append(cookies)
        added.append({"id": acc["id"], "label": acc["label"],
                      "cookie_count": len(cookies),
                      "expires_at": acc.get("expires_at")})

    if not added:
        raise HTTPException(400, "No cookies parsed; check the format")

    if proxy:
        for account in added:
            store.update_account(account["id"], proxy=proxy)

    # Passes if any one account has all essential cookies (judged as a whole for batch imports)
    missing = [n for n in ESSENTIAL_COOKIES
               if not any(n in c for c in seen)]
    return {"added": added, "count": len(added),
            "essential_missing": missing,
            "warning": (f"Missing essential cookies: {', '.join(missing)}; this account may not be able to generate"
                        if missing else "")}


# One short-lived receipt per account; credentials are represented only by a hash.
_PROXY_TEST_RECEIPTS: dict[str, dict] = {}
_PROXY_TEST_RECEIPT_TTL = 300


def _proxy_test_identity(proxy: dict, cookies: dict | None) -> str:
    value = json.dumps({"proxy": proxy, "cookies": cookies or {}},
                       sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(value.encode()).hexdigest()


@app.patch("/admin/accounts/{aid}")
def patch_account(aid: str, req: AccountPatch, _=Depends(auth)):
    with ACCOUNT_POOL.cond:
        existing = store.get_account(aid)
        if not existing:
            raise HTTPException(404, "Account not found")
        changes = {"label": req.label, "enabled": req.enabled,
                   "video_enabled": req.video_enabled}
        if "video_enabled" in req.model_fields_set and req.video_enabled is True:
            # Manual re-enable gives the account a fresh chance: the
            # consecutive-403 streak resets, and a stale auto-disable note
            # is replaced so the row does not keep showing it as disabled.
            changes["video_403_streak"] = 0
            if (existing.get("note") or "").startswith("Video disabled automatically"):
                changes["note"] = "Video re-enabled manually"
        if "proxy" in req.model_fields_set:
            if aid in ACCOUNT_POOL.busy_accounts:
                raise HTTPException(409, "Account is running a task or check; try changing the proxy later")
            proxy = req.proxy.configuration(existing.get("proxy")) if req.proxy else {}
            if proxy != (existing.get("proxy") or {}):
                changes.update(proxy=proxy, synced_at=0, last_keepalive=0,
                               checked_at=0, proxy_status={}, ok=None,
                               note="Proxy changed; please test again")
                receipt = _PROXY_TEST_RECEIPTS.get(aid)
                if (proxy and receipt and 0 <= time.monotonic() - receipt["at"] <= _PROXY_TEST_RECEIPT_TTL
                        and receipt["identity"] == _proxy_test_identity(proxy, existing.get("cookies"))):
                    changes["proxy_status"] = dict(receipt["result"])
                    changes["note"] = "Proxy settings saved; account browser status still needs testing"
                engine._last_http_renew.pop(aid, None)
            _PROXY_TEST_RECEIPTS.pop(aid, None)
        acc = store.update_account(aid, **changes)
        return store.public_account(acc)


@app.post("/admin/accounts/{aid}/proxy/test")
def test_account_proxy(aid: str, req: ProxyTestRequest | None = None, _=Depends(auth)):
    import ipaddress
    import requests
    with _account_operation(aid) as acc:
        proxy = req.proxy.configuration(acc.get("proxy")) if req is not None else _account_proxy(acc)
        if not proxy:
            raise HTTPException(400, "Enter a proxy link, save this account's proxy, or set a default network first")
        identity = _proxy_test_identity(proxy, acc.get("cookies"))
        result = {"ok": False, "proxy_configured": True, "proxy_reachable": False,
                  "exit_ip": None, "session_ok": None, "workspace_status": None}
        try:
            # Fixed HTTPS endpoint receives no Muse cookies or proxy credentials.
            with request_proxy_context(proxy) as proxy_options, requests.Session() as session:
                session.trust_env = False
                response = session.get("https://api.ipify.org?format=json",
                                       timeout=(5, 10), allow_redirects=False,
                                       **proxy_options)
            if response.status_code != 200:
                raise MuseProxyError("Proxy exit check failed; check the proxy connection or credentials")
            result["exit_ip"] = str(ipaddress.ip_address(response.json()["ip"]))
            result["proxy_reachable"] = True
            checked = engine.renew_session_http(acc.get("cookies") or {}, acc.get("cookies_exp"),
                                                wake_vm=False, proxy=proxy)
            result.update(ok=True, session_ok=True, workspace_status=checked.get("status"),
                          message="Proxy exit and Muse session checks passed; verify generation capability with the account test and real tasks")
        except MuseAuthError:
            result.update(session_ok=False, message="Proxy is reachable, but Muse session authentication failed; please re-import cookies")
        except MuseProxyError as exc:
            result["message"] = str(exc)
        except MuseSessionUnavailable as exc:
            _persist_session_cookies(aid, exc.cookies, exc.cookies_exp)
            result.update(session_ok=False, message=str(exc))
        except MuseGenerationError as exc:
            result.update(session_ok=False, message=str(exc))
        except (requests.RequestException, ValueError, KeyError, TypeError):
            result["message"] = "Proxy exit check failed; check the proxy address, credentials, and network"
        recorded = {**result, "checked_at": int(time.time())}
        tested_saved = False
        with ACCOUNT_POOL.cond:
            current = store.get_account(aid)
            if current and identity == _proxy_test_identity(proxy, current.get("cookies")):
                # Unsaved routes stay only in memory; saving the exact configuration may adopt this proof.
                _PROXY_TEST_RECEIPTS[aid] = {"identity": identity, "at": time.monotonic(),
                                           "result": dict(recorded)}
                tested_saved = proxy == _account_proxy(current)
                if tested_saved:
                    store.update_account(aid, proxy_status=dict(recorded))
        result["tested_saved_proxy"] = tested_saved
        return result


@app.delete("/admin/accounts/{aid}")
def del_account(aid: str, _=Depends(auth)):
    ok = store.delete_account(aid)
    if not ok:
        raise HTTPException(404, "Account not found")
    with ACCOUNT_POOL.cond:
        _PROXY_TEST_RECEIPTS.pop(aid, None)
    return {"deleted": True, "id": aid}


@app.post("/admin/accounts/{aid}/test")
async def test_account(aid: str, _=Depends(auth)):
    """Actually open muse.ai to verify whether this account's cookies are still logged in."""
    acc = store.get_account(aid)
    if not acc:
        raise HTTPException(404, "Account not found")
    if not acc.get("cookies"):
        raise HTTPException(400, "This account has no cookies")

    def _probe():
        with GEN_LOCK, _account_operation(aid) as acc:
            try:
                engine.start()
                engine.refresh(acc["cookies"], acc.get("cookies_exp"), account_id=aid)
                synced = _sync_cookies(aid)
                quota = None
                quota_error = None
                try:  # Session validity and quota readability are independent results.
                    quota = engine.quota(acc["cookies"],
                                         acc.get("cookies_exp"), account_id=aid)
                    if quota.get("found"):
                        quota["checked_at"] = int(time.time())
                        store.update_account(aid, quota=quota)
                    else:
                        quota_error = "Quota panel returned no valid data; old cache not overwritten"
                        quota = None
                except Exception as exc:  # noqa: BLE001
                    quota_error = f"{type(exc).__name__}; quota cache not updated"
                store.mark(aid, True, "Session valid" + ("; quota read failed" if quota_error else ""))
                return {"ok": True, "message": "Session valid; generation works normally",
                        "synced": synced, "quota": quota,
                        "quota_error": quota_error}
            except MuseAuthError as exc:
                store.mark(aid, False, str(exc)[:200])
                return {"ok": False, "message": str(exc)[:200]}
            except Exception as exc:  # noqa: BLE001
                store.touch_keepalive(aid, None, f"Test unconfirmed (account status kept): {str(exc)[:200]}")
                return {"ok": False, "message": str(exc)[:200]}

    res = await asyncio.to_thread(_probe)
    if not res["ok"]:
        return JSONResponse(res, status_code=200)
    return res


@app.post("/admin/accounts/{aid}/relogin")
async def relogin_account(aid: str, _=Depends(auth)):
    return await test_account(aid, _)


# ------------------------- Manual chat tab -------------------------
# "Open chat" in the admin UI opens a muse.ai tab for one account in
# its own isolated browser context (see engine.open_manual_chat) and
# returns a DevTools inspector URL for it. The tab is NOT the
# generation page: generation keeps running in its own contexts, and
# closing the manual tab (POST .../close-chat) disposes only that
# context. Closing the inspector tab in the browser alone does NOT
# close the server tab — the admin's "Close chat" button does.
#
# The inspector is served through THIS server (port 18610), not
# through Chrome's own DevTools port (19210): the DevTools frontend
# files are proxied at GET /devtools/* and the tab's CDP websocket at
# /devtools/page/{target_id}. That is what makes Open chat work
# through any tunnel that only forwards 18610 (e.g. a Cloudflare
# Tunnel) — and it keeps the unauthenticated CDP port off the
# network: the websocket only accepts a short-lived, per-tab token
# minted by open-chat. The static frontend files are public Chrome
# UI files (the same ones Google serves), so they need no auth; the
# websocket is the only sensitive part and it is token-gated.
_CDP_TOKENS: dict[str, dict] = {}
_CDP_TOKENS_LOCK = threading.Lock()
_CDP_TOKEN_TTL = 1800  # 30 minutes; validated at handshake, the live connection then stays up


def _cdp_token_prune(now: float | None = None) -> None:
    now = time.time() if now is None else now
    for token, rec in list(_CDP_TOKENS.items()):
        if rec["expires_at"] <= now:
            del _CDP_TOKENS[token]


def _cdp_token_for(target_id: str, account_id: str) -> str:
    """Reuse an unexpired token for this tab, else mint a fresh one."""
    now = time.time()
    with _CDP_TOKENS_LOCK:
        _cdp_token_prune(now)
        for token, rec in _CDP_TOKENS.items():
            if rec["target_id"] == target_id and rec["expires_at"] > now:
                return token
        token = secrets.token_urlsafe(24)
        _CDP_TOKENS[token] = {"target_id": target_id, "account_id": account_id,
                              "expires_at": now + _CDP_TOKEN_TTL}
        return token


def _cdp_token_check(token: str | None, target_id: str) -> bool:
    if not token:
        return False
    with _CDP_TOKENS_LOCK:
        rec = _CDP_TOKENS.get(token)
        if not rec:
            return False
        if rec["expires_at"] <= time.time():
            del _CDP_TOKENS[token]
            return False
        return rec["target_id"] == target_id


def _cdp_token_revoke(target_id: str) -> None:
    with _CDP_TOKENS_LOCK:
        for token, rec in list(_CDP_TOKENS.items()):
            if rec["target_id"] == target_id:
                del _CDP_TOKENS[token]


def _manual_chat_urls(request: Request, target_id: str, account_id: str) -> dict:
    """Inspector URLs that go through this server's own port, so they
    work through a tunnel that only forwards 18610. The Host header
    is used as-is (it is exactly what the browser used to reach us),
    and X-Forwarded-Proto decides ws vs wss: a tunnel terminates TLS,
    so uvicorn itself always sees http. The DevTools frontend takes
    `?ws=` for a ws:// target and `?wss=` for a wss:// target."""
    host = (request.headers.get("host") or request.url.hostname
            or "127.0.0.1").strip()
    scheme = (request.headers.get("x-forwarded-proto")
              or request.url.scheme or "http").split(",")[0].strip().lower()
    token = _cdp_token_for(target_id, account_id)
    if scheme == "https":
        if host.endswith(":443"):
            host = host[:-4]
        base = f"https://{host}"
        param = f"wss={host}/devtools/page/{target_id}?token={token}"
    else:
        if host.endswith(":80"):
            host = host[:-3]
        base = f"http://{host}"
        param = f"ws={host}/devtools/page/{target_id}?token={token}"
    direct_host = request.url.hostname or "127.0.0.1"
    return {
        "inspector_url": f"{base}/devtools/inspector.html?{param}",
        "devtools_url": ("https://chrome-devtools-frontend.appspot.com/"
                         "serve_rev/@320e043c27115e490236803d38a3bac84239eff5"
                         f"/inspector.html?{param}"),
        # Fallback for direct tailnet access to Chrome's DevTools port.
        "inspector_direct_url": (
            f"http://{direct_host}:{CFG.cdp_port}/devtools/inspector.html"
            f"?ws={direct_host}:{CFG.cdp_port}/devtools/page/{target_id}"),
    }


@app.get("/devtools/{path:path}")
async def cdp_devtools_static(path: str):
    """Proxy Chrome's DevTools frontend files through this server.
    Public UI files only — no account data passes through here, and
    /json/* (which lists targets) is deliberately NOT proxied."""
    if not path or ".." in path.split("/"):
        raise HTTPException(404, "Not found")

    def _fetch():
        import requests
        r = requests.get(f"http://127.0.0.1:{CFG.cdp_port}/devtools/{path}",
                         timeout=15)
        return r.status_code, r.headers.get("content-type",
                                            "application/octet-stream"), r.content

    try:
        status, ctype, content = await asyncio.to_thread(_fetch)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"DevTools frontend unreachable: {exc}") from exc
    if status == 404:
        raise HTTPException(404, "Not found")
    return Response(content=content, media_type=ctype, status_code=status)


@app.websocket("/devtools/page/{target_id}")
async def cdp_page_proxy(websocket: WebSocket, target_id: str,
                         token: str | None = None):
    """Proxy one manual tab's CDP websocket through this server.
    Token-gated: the token is minted by open-chat, bound to this
    target, and expires 30 minutes after minting (the live
    connection is not cut when it expires). The upstream CDP
    connection runs in a thread via websocket-client (a hard
    dependency); the two directions are bridged with queues."""
    if not _cdp_token_check(token, target_id):
        await websocket.close(code=4403)
        return
    await websocket.accept()
    loop = asyncio.get_running_loop()
    inbox: asyncio.Queue = asyncio.Queue()
    outbox: queue.Queue = queue.Queue()
    stop = threading.Event()

    def _pump(upstream) -> None:
        from websocket import WebSocketTimeoutException
        upstream.settimeout(0.05)
        while not stop.is_set():
            try:
                while True:
                    upstream.send(outbox.get_nowait())
            except queue.Empty:
                pass
            except Exception:
                break
            try:
                msg = upstream.recv()
            except WebSocketTimeoutException:
                continue
            except Exception:
                break
            try:
                loop.call_soon_threadsafe(inbox.put_nowait, msg)
            except Exception:
                break
        stop.set()

    try:
        from websocket import create_connection
        upstream = await asyncio.to_thread(
            create_connection,
            f"ws://127.0.0.1:{CFG.cdp_port}/devtools/page/{target_id}",
            timeout=10, max_size=256 << 20)
    except Exception:
        await websocket.close(code=1011)
        return
    pump = threading.Thread(target=_pump, args=(upstream,), daemon=True)
    pump.start()

    async def _browser_to_upstream() -> None:
        try:
            while not stop.is_set():
                msg = await websocket.receive()
                if msg["type"] == "websocket.disconnect":
                    break
                data = msg.get("text") if "text" in msg else msg.get("bytes")
                if data is not None:
                    outbox.put(data)
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            stop.set()

    async def _upstream_to_browser() -> None:
        try:
            while not stop.is_set():
                try:
                    msg = await asyncio.wait_for(inbox.get(), timeout=0.5)
                except asyncio.TimeoutError:
                    continue
                if isinstance(msg, bytes):
                    await websocket.send_bytes(msg)
                else:
                    await websocket.send_text(msg)
        except (WebSocketDisconnect, Exception):
            pass
        finally:
            stop.set()

    try:
        await asyncio.gather(_browser_to_upstream(), _upstream_to_browser())
    finally:
        stop.set()
        pump.join(timeout=2)
        try:
            await asyncio.to_thread(upstream.close)
        except Exception:
            pass
        try:
            await websocket.close()
        except Exception:
            pass


@app.post("/admin/accounts/{aid}/open-chat")
async def open_account_chat(aid: str, request: Request, _=Depends(auth)):
    """Open a manual muse.ai chat tab for this account. Returns the
    DevTools inspector URL to open in the browser. Reuses the
    account's already-open tab instead of opening a second one."""
    def _open():
        # The account lease is held only while the tab is created;
        # once open, the account is free for generation again.
        with _account_operation(aid) as acc:
            if not acc.get("cookies"):
                raise HTTPException(400, "This account has no cookies")
            proxy = _account_proxy(acc)
            return engine.open_manual_chat(acc["cookies"],
                                           acc.get("cookies_exp"),
                                           account_id=aid, proxy=proxy)
    try:
        res = await asyncio.to_thread(_open)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"Could not open the chat tab: {exc}") from exc
    return {**res, **_manual_chat_urls(request, res["target_id"], aid),
            "note": ("Closing the inspector tab in your browser does not "
                     "close the server tab — use Close chat in the admin UI.")}


@app.get("/admin/accounts/{aid}/open-chat")
def get_account_chat(aid: str, request: Request, _=Depends(auth)):
    rec = engine.get_manual_chat(aid)
    if not rec:
        return {"open": False, "account_id": aid}
    return {"open": True, **rec,
            **_manual_chat_urls(request, rec["target_id"], aid)}


@app.post("/admin/accounts/{aid}/close-chat")
async def close_account_chat(aid: str, _=Depends(auth)):
    rec = engine.get_manual_chat(aid)
    if rec:
        _cdp_token_revoke(rec["target_id"])
    closed = await asyncio.to_thread(engine.close_manual_chat, aid)
    return {"ok": True, "closed": closed, "account_id": aid}


@app.get("/admin/manual-chats")
def list_manual_chats(request: Request, _=Depends(auth)):
    out = []
    for rec in engine.list_manual_chats():
        out.append({**rec, **_manual_chat_urls(request, rec["target_id"],
                                              rec["account_id"])})
    return {"chats": out}


class ApproveRequest(BaseModel):
    account_id: str
    thread: str | None = None
    summon: str | None = None


@app.post("/admin/approve")
async def auto_approve(req: ApproveRequest, _=Depends(auth)):
    """Approve one account's pending muse.ai approvals automatically.

    Order (Boss-approved 2026-12-21): chat approve first, then the home
    "Needs review" panel; if no "Needs review" item is seen, done.
    1. Chat (only when `thread` is given): open the thread in the
       account's manual tab, send the summon message, wait for the
       reply, then approve again in the chat for certainty (click any
       card that surfaced there, else send the summon once more).
    2. Panel: https://muse.ai/ -> "Needs review" -> Review -> click
       every card. Button priority is Always allow -> Allow -> Allow
       for this task -> Allow once (the menu is read fresh per card;
       its contents vary by approval type). Deny is never clicked.
    3. Close the manual tab and return {"account_id", "account_label",
       "thread", "approved": [{title, button, always, surface}],
       "remaining": n, "failed": [{surface, title, reason}]}.
       Every clicked card is also appended to
       data/approval-audit.jsonl.

    `account_id` is required and pinned (id, exact label, or the short
    name before "@" in the label — same as the chat pin); a bad,
    disabled or cookie-less account is a 400, never a silent fallback.
    A busy account (or a busy server) is a 409 — the caller retries.

    `thread` accepts two forms, both normalized to a full URL:
      - a full link: https://muse.ai/thread/<uuid>
      - a bare id: <uuid>  (the part after /thread/)
    A chat title (e.g. "I can't directly query http") is NOT a thread
    identifier and is a 400. Omit `thread` to skip the chat steps and
    approve from the panel only. A thread that belongs to another
    account does not load in this account's tab; that is reported in
    `failed`, not a crash.

    Chatting "approve" does not approve by itself — there is no such
    path in the muse.ai web code. Chat only surfaces the cards; the
    approval itself is always the button click.
    """
    acc = _pick_account(req.account_id)
    try:
        thread_url = normalize_thread(req.thread)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    summon = (req.summon or "").strip() or DEFAULT_SUMMON

    def _run():
        if not GEN_LOCK.acquire(timeout=GEN_LOCK_TIMEOUT):
            raise HTTPException(409, "Server is busy; try again later")
        try:
            with _account_lease(acc["id"]) as account:
                return run_auto_approve(engine, account,
                                        thread_url=thread_url, summon=summon,
                                        proxy=_account_proxy(account),
                                        data_dir=CFG.data_dir)
        finally:
            GEN_LOCK.release()

    try:
        return await asyncio.to_thread(_run)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"Auto-approve failed: {exc}") from exc


class ConnectionsRequest(BaseModel):
    account_id: str
    invite_link: str


@app.post("/admin/connections")
async def accept_connection(req: ConnectionsRequest, _=Depends(auth)):
    """Accept a Muse Network invite link as one account.

    The admin Muse creates the invite link; this endpoint accepts it
    on behalf of the target account, so two Muses connect without
    Boss opening the target Muse's chat by hand.
    1. Open the account's manual tab (its own isolated
       BrowserContext; generation never touches it).
    2. Navigate to the invite link (https://muse.ai/peer/accept#<token>),
       which redirects to https://muse.ai/connections and shows the
       pending request panel.
    3. Wait up to ~30s for a visible, enabled "Accept" button, click
       it with a real mouse event; if a confirmation button appears,
       click that too (max 2 rounds). "Decline" and "Not now" are
       never clicked.
    4. Verify: the Accept button for the request is gone and/or the
       page shows a connected state. Close the manual tab (only when
       this run opened it) and return {"account_id", "account_label",
       "invite_link", "accepted", "button", "verified", "failed",
       "tab_reused"}. Every run is also appended to
       data/connection-audit.jsonl (the invite link itself is never
       logged — only a short hash fingerprint).

    `account_id` is required and pinned (id, exact label, or the short
    name before "@" in the label — same as the chat pin); a bad,
    disabled or cookie-less account is a 400, never a silent fallback.
    A busy account (or a busy server) is a 409 — the caller retries.

    `invite_link` must be an https://muse.ai/peer/accept link with a
    non-empty fragment token; anything else is a 400 — the endpoint
    never navigates an authenticated account tab to an arbitrary URL.
    An expired, already-used or already-connected link simply has no
    Accept button: that lands in `failed` (nothing is clicked), not a
    crash.
    """
    acc = _pick_account(req.account_id)
    try:
        invite_link = normalize_invite_link(req.invite_link)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    def _run():
        if not GEN_LOCK.acquire(timeout=GEN_LOCK_TIMEOUT):
            raise HTTPException(409, "Server is busy; try again later")
        try:
            with _account_lease(acc["id"]) as account:
                return run_accept_connection(engine, account,
                                             invite_link=invite_link,
                                             proxy=_account_proxy(account),
                                             data_dir=CFG.data_dir)
        finally:
            GEN_LOCK.release()

    try:
        return await asyncio.to_thread(_run)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"Accepting connection failed: {exc}") from exc


class ConnectorsRequest(BaseModel):
    account_id: str
    service: str | None = None
    api_key: str | None = None


@app.post("/admin/connectors")
async def attach_connector(req: ConnectorsRequest, _=Depends(auth)):
    """Attach a Custom connector to one pool account.

    The admin Muse attaches one of the Hub's Custom connectors
    (custom.muse-hub-github / custom.muse-hub-supabase) to one account,
    automating what Boss does by hand in that Muse's chat:
    1. Open the account's manual tab (its own isolated
       BrowserContext; generation never touches it).
    2. Navigate to the service's fixed connect URL
       (https://muse.ai/connect/api-key?service=<service>&spec=<...>).
    3. Wait up to ~30s for a visible, enabled "Continue" button, click
       it with a real mouse event.
    4. Fill the API-key field with `api_key` from the request body
       (React prototype setter first, Input.insertText fallback), then
       click "Add"; if a "Confirm" button appears, click that too
       (max 2 rounds). "Decline", "Cancel" and "Remove" are never
       clicked.
    5. Verify: the page shows a connected state (or "already
       connected", which counts as attached). Close the manual tab
       (only when this run opened it) and return {"account_id",
       "account_label", "service", "connector", "attached", "button",
       "verified", "already", "failed", "tab_reused"}. Every run is
       also appended to data/connector-audit.jsonl — the api_key itself
       is NEVER logged, only account_id, service, button clicked,
       verified and failed counts.

    `account_id` is required and pinned (id, exact label, or the short
    name before "@" in the label — same as the chat pin); a bad,
    disabled or cookie-less account is a 400, never a silent fallback.
    A busy account (or a busy server) is a 409 — the caller retries.

    `service` accepts "github" / "supabase" or the full connector name
    ("custom.muse-hub-github" / "custom.muse-hub-supabase"); anything
    else is a 400. `api_key` is required and non-empty; a missing or
    empty key is a 400. The key lives in memory only for the duration
    of the run: it is passed to the page via CDP, never written to a
    file, a log or the response.

    NOTE: the live connect page has never been driven (2026-12-24) —
    the Continue label, the API-key field selector, the Add label and
    the connected-state sign are Boss's description plus fallbacks.
    Pilot on acc8 (Muse6) before attaching to any other account.
    """
    acc = _pick_account(req.account_id)
    try:
        service = normalize_service(req.service)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    try:
        api_key = validate_api_key(req.api_key)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    def _run():
        if not GEN_LOCK.acquire(timeout=GEN_LOCK_TIMEOUT):
            raise HTTPException(409, "Server is busy; try again later")
        try:
            with _account_lease(acc["id"]) as account:
                return run_attach_connector(engine, account,
                                            service=service, api_key=api_key,
                                            proxy=_account_proxy(account),
                                            data_dir=CFG.data_dir)
        finally:
            GEN_LOCK.release()

    try:
        return await asyncio.to_thread(_run)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"Attaching connector failed: {exc}") from exc


@app.post("/admin/accounts/{aid}/cookies")
def update_cookies(aid: str, payload: dict = Body(...), _=Depends(auth)):
    """Update an account's cookies (to add fresh cookies after a session expires)."""
    cookies = dict(payload.get("cookies") or {})
    if payload.get("cookie_header"):
        cookies.update(parse_cookie_text(payload["cookie_header"]))
    if not cookies:
        raise HTTPException(400, "No cookies parsed")
    exp = {k: int(v) for k, v in (payload.get("expires") or {}).items()
           if _pos(v)}
    # The added cookies belong to a "brand-new session", so the expiry-estimate anchor must be reset to now;
    # otherwise the old session's anchor would be reused and the remaining days underestimated.
    acc = store.update_account(aid, cookies=cookies, ok=None,
                               note="Cookies updated",
                               expiry_anchor=int(time.time()),
                               cookies_exp=exp or None)
    if not acc:
        raise HTTPException(404, "Account not found")
    return {"ok": True, "id": aid, "cookie_count": len(cookies),
            "expires_at": acc.get("expires_at")}


# ------------------------- Pending OTP logins -------------------------
# Step 1 of the login drives the browser to muse.ai's verification-code
# step and keeps the page open under a random session id; step 2 fills
# the code into that SAME page. The store is in-memory only: a server
# restart drops every pending login, and step 2 then returns the same
# clear "start again" error as an expired session — never a crash.
PENDING_LOGIN_TTL = 600  # seconds; an unentered code goes stale in 10 minutes
_PENDING_LOGINS: dict[str, dict] = {}
_PENDING_LOGINS_LOCK = threading.Lock()


def _pending_login_sweep() -> int:
    """Close and drop pending logins older than PENDING_LOGIN_TTL."""
    now = int(time.time())
    expired = []
    with _PENDING_LOGINS_LOCK:
        for sid, rec in list(_PENDING_LOGINS.items()):
            if now - rec["created_at"] > PENDING_LOGIN_TTL:
                expired.append(_PENDING_LOGINS.pop(sid))
    for rec in expired:
        try:
            rec["session"].close()
        except Exception:
            pass
    return len(expired)


def _pending_login_put(aid: str | None, session, email: str | None = None) -> str:
    """Register a pending login; one per account — a new step 1 closes
    and replaces any older pending login for the same account (for the
    login-new flow aid is None, so it replaces any older unbound one).
    The email step 1 used is kept with the record: the login-new flow
    needs it at step 2 to find or create the account."""
    _pending_login_sweep()
    sid = uuid.uuid4().hex
    replaced = []
    with _PENDING_LOGINS_LOCK:
        for old_sid, rec in list(_PENDING_LOGINS.items()):
            if rec["aid"] == aid:
                replaced.append(_PENDING_LOGINS.pop(old_sid))
        _PENDING_LOGINS[sid] = {"session": session, "aid": aid,
                                "email": email,
                                "created_at": int(time.time())}
    for rec in replaced:
        try:
            rec["session"].close()
        except Exception:
            pass
    return sid


def _pending_login_take(sid: str, aid: str | None = None):
    """Remove and return the pending login for sid, or None when unknown,
    expired, or bound to a different account than aid (aid None only
    matches an unbound, login-new pending login). A rejected take leaves
    the session pending. A restart drops every pending login, so after
    one the id is simply unknown."""
    _pending_login_sweep()
    with _PENDING_LOGINS_LOCK:
        rec = _PENDING_LOGINS.get(sid)
        if rec is None:
            return None
        if rec["aid"] != aid:
            return None
        return _PENDING_LOGINS.pop(sid)


@app.post("/admin/accounts/{aid}/login")
async def login_account(aid: str, payload: dict = Body(...), _=Depends(auth)):
    """Log in to muse.ai and refresh this account's cookies — two-step OTP flow.

    muse.ai's login is identifier-first and usually asks for a
    verification code (SMS/email) instead of a password, so the password
    is optional. Step 1: {email, password?} drives the login to the code
    step and returns {"ok": false, "needs_code": true,
    "login_session": "<id>"}; the browser page stays open on the server
    under that session id. Step 2: {login_session, code} fills the code
    into the SAME page and completes the login — the code never goes to
    a fresh login, where muse.ai would treat it as a new attempt and
    reject the old code. Pending sessions live at most 10 minutes; an
    unknown or expired session id returns a clear "start again" error.

    Email, password and code are only used for this one login attempt:
    never stored, logged, or returned. The login runs in a disposable
    isolated browser context using the account's proxy when it has one,
    else a direct connection.
    """
    acc = store.get_account(aid)
    if not acc:
        raise HTTPException(404, "Account not found")
    sid = (payload.get("login_session") or "").strip() or None
    if sid:
        return await _login_step2(aid, sid, payload)
    email = (payload.get("email") or "").strip()
    password = payload.get("password") or ""
    if not email:
        raise HTTPException(400, "Email is required")

    def _probe():
        with GEN_LOCK, _account_operation(aid) as account:
            proxy = _account_proxy(account)
            session = start_login(engine, email, password or None,
                                  proxy=proxy)
            try:
                status, fresh = session.advance()
            except Exception:
                session.close()
                raise
            return session, status, fresh

    try:
        session, status, fresh = await asyncio.to_thread(_probe)
    except HTTPException:
        raise
    except (MuseAuthError, MuseProxyError, MuseGenerationError) as exc:
        return JSONResponse({"ok": False, "error": str(exc)[:300]}, status_code=502)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(exc)[:300]}, status_code=502)
    if status == "cookies":
        session.close()
        return _login_success(aid, fresh)
    # muse.ai waits for a verification code: keep the page open under a
    # session id so the code goes to this same login attempt.
    new_sid = _pending_login_put(aid, session)
    return {"ok": False, "needs_code": True, "login_session": new_sid,
            "message": "muse.ai sent a verification code by SMS or email; enter it to finish the login"}


@app.post("/admin/accounts/login-new")
async def login_new_account(payload: dict = Body(...), _=Depends(auth)):
    """Log in to muse.ai and ADD the account — two-step OTP flow.

    Same driver and pending-session machinery as
    /admin/accounts/{id}/login, but there is no account yet: the login
    uses the default network when one is set, else a direct connection
    (a new account has no proxy of its own), and on success the cookies
    either refresh the account whose label equals the email or create a
    new enabled account labelled with the email. Step 1: {email,
    password?} drives the login to the code step and returns
    {"ok": false, "needs_code": true, "login_session": "<id>"}; the
    browser page stays open on the server under that session id. Step 2:
    {login_session, code} fills the code into the SAME page and returns
    {"ok": true, "id", "label", "created", ...}. Pending sessions live
    at most 10 minutes; an unknown or expired session id returns a
    clear "start again" error.

    Email, password and code are only used for this one login attempt:
    never stored, logged, or returned.
    """
    sid = (payload.get("login_session") or "").strip() or None
    if sid:
        return await _login_step2(None, sid, payload)
    email = (payload.get("email") or "").strip()
    password = payload.get("password") or ""
    if not email:
        raise HTTPException(400, "Email is required")

    def _probe():
        with GEN_LOCK:
            session = start_login(engine, email, password or None,
                                  proxy=resolve_proxy(None))
            try:
                status, fresh = session.advance()
            except Exception:
                session.close()
                raise
            return session, status, fresh

    try:
        session, status, fresh = await asyncio.to_thread(_probe)
    except HTTPException:
        raise
    except (MuseAuthError, MuseProxyError, MuseGenerationError) as exc:
        return JSONResponse({"ok": False, "error": str(exc)[:300]}, status_code=502)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(exc)[:300]}, status_code=502)
    if status == "cookies":
        session.close()
        return _login_success(None, fresh, email=email)
    # muse.ai waits for a verification code: keep the page open under a
    # session id so the code goes to this same login attempt.
    new_sid = _pending_login_put(None, session, email=email)
    return {"ok": False, "needs_code": True, "login_session": new_sid,
            "message": "muse.ai sent a verification code by SMS or email; enter it to finish the login"}


async def _login_step2(aid: str | None, sid: str, payload: dict):
    """Complete a pending OTP login: fill the code into the same page
    that step 1 left open. The session is taken out of the store first,
    so it is closed on every path below — success, failure, or a code
    step that still waits (in which case it is re-registered under a
    fresh session id for another try). aid None is the login-new flow:
    the pending login is unbound and carries the email step 1 used."""
    code = (payload.get("code") or "").strip() or None
    if not code:
        raise HTTPException(400, "Verification code is required")
    rec = _pending_login_take(sid, aid)
    if not rec:
        return JSONResponse(
            {"ok": False,
             "error": "This login session expired or is unknown; start again from the email step"},
            status_code=410)
    session = rec["session"]
    email = rec.get("email")

    def _probe():
        if aid is None:
            with GEN_LOCK:
                return session.advance(code=code)
        with GEN_LOCK, _account_operation(aid) as account:
            return session.advance(code=code)

    try:
        status, fresh = await asyncio.to_thread(_probe)
    except HTTPException:
        session.close()
        raise
    except (MuseAuthError, MuseProxyError, MuseGenerationError) as exc:
        session.close()
        return JSONResponse({"ok": False, "error": str(exc)[:300]}, status_code=502)
    except Exception as exc:  # noqa: BLE001
        session.close()
        return JSONResponse({"ok": False, "error": str(exc)[:300]}, status_code=502)
    if status == "cookies":
        session.close()
        return _login_success(aid, fresh, email=email)
    # muse.ai still waits for a code (the submitted one did not advance
    # the flow but was not rejected either): keep the same page pending
    # for another code, under a fresh session id.
    new_sid = _pending_login_put(aid, session, email=email)
    return {"ok": False, "needs_code": True, "login_session": new_sid,
            "message": "muse.ai still waits for a verification code; enter the new code"}


def _login_success(aid: str | None, fresh: dict, email: str | None = None):
    """Persist fresh cookies from a completed login. With aid given the
    cookies refresh that account in place; with aid None (login-new)
    they refresh the account whose label equals the email, or create a
    new enabled account labelled with the email when there is none."""
    cookies = fresh.get("cookies") or {}
    if "hatch_sess" not in cookies:
        return JSONResponse(
            {"ok": False,
             "error": "Login succeeded but muse.ai issued no session cookie; try again"},
            status_code=502)
    exps = {k: int(v) for k, v in (fresh.get("cookies_exp") or {}).items()
            if _pos(v)}
    if aid is not None:
        updated = store.update_account(aid, cookies=cookies, ok=None,
                                       note="Cookies updated via login",
                                       expiry_anchor=int(time.time()),
                                       cookies_exp=exps or None)
        if not updated:
            raise HTTPException(404, "Account not found")
        return {"ok": True, "id": aid, "label": updated.get("label"),
                "created": False, "cookie_count": len(cookies),
                "expires_at": updated.get("expires_at")}
    if not email:
        raise HTTPException(400, "Email is required")
    existing = next((a for a in store.accounts
                     if (a.get("label") or "").lower() == email.lower()), None)
    if existing is not None:
        updated = store.update_account(existing["id"], cookies=cookies, ok=None,
                                       note="Cookies updated via login",
                                       expiry_anchor=int(time.time()),
                                       cookies_exp=exps or None)
        return {"ok": True, "id": existing["id"], "label": updated.get("label"),
                "created": False, "cookie_count": len(cookies),
                "expires_at": updated.get("expires_at")}
    created = store.add_account(cookies, label=email, cookies_exp=exps or None)
    store.update_account(created["id"], note="Added via login")
    return {"ok": True, "id": created["id"], "label": created.get("label"),
            "created": True, "cookie_count": len(cookies),
            "expires_at": created.get("expires_at")}


@app.post("/admin/relogin")
def relogin(_=Depends(auth)):
    acc = store.pick_account(rotate=True)
    if not acc:
        raise HTTPException(400, "No account available")
    try:
        with GEN_LOCK, _account_operation(acc["id"]) as selected:
            engine.start()
            engine.refresh(selected["cookies"], selected.get("cookies_exp"), account_id=selected["id"])
            return {"ok": True, "account": selected["id"]}
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)


# ------------------------- Admin: quota -------------------------
@app.post("/admin/accounts/{aid}/quota")
async def query_quota(aid: str, _=Depends(auth)):
    """Open the muse.ai Settings panel to read this account's quota (live) and cache it in the account record.

    Example return: {"plan":"Free plan","weekly_reset":"Sep 30",
             "weekly_used_pct":1,"extra_left":"2B tokens left",
             "extra_used_pct":0,"extra_expires":"never"}
    """
    acc = store.get_account(aid)
    if not acc:
        raise HTTPException(404, "Account not found")
    if not acc.get("cookies"):
        raise HTTPException(400, "This account has no cookies")

    def _probe():
        with GEN_LOCK, _account_operation(aid) as acc:
            engine.start()
            q = engine.quota(acc["cookies"], acc.get("cookies_exp"), account_id=aid)
            if not q.get("found"):
                raise MuseGenerationError("Quota panel returned no valid data; old cache not overwritten")
            q["checked_at"] = int(time.time())
            store.update_account(aid, quota=q)
            return q

    try:
        return await asyncio.to_thread(_probe)
    except HTTPException:
        raise
    except MuseAuthError as exc:
        store.mark(aid, False, str(exc)[:200])
        raise HTTPException(401, str(exc)) from exc
    except MuseGenerationError as exc:
        raise HTTPException(502, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"Quota query failed: {exc}") from exc


@app.post("/admin/accounts/{aid}/clear-cooldown")
async def clear_account_cooldown(aid: str, _=Depends(auth)):
    if not store.get_account(aid):
        raise HTTPException(404, "Account not found")
    store.clear_video_cooldown(aid)
    return {"ok": True}


@app.post("/admin/quota")
async def query_any_quota(_=Depends(auth)):
    """Check quota once with the least-recently-used available account (accounts in the same pool share one muse.ai plan;
    usually enough when only one person uses it; with multiple accounts, check per account)."""
    acc = store.pick_account(rotate=True)
    if not acc:
        raise HTTPException(400, "No account available")
    return await query_quota(acc["id"], _)


# ------------------------- Admin: access info / API Key -------------------------
def _public_base() -> str:
    return (CFG.public_base or "").rstrip("/")


@app.get("/admin/apikey")
def get_apikey(_=Depends(auth)):
    base = _public_base()
    base_url = f"{base}/v1" if base else ""
    return {"api_key": CFG.api_key, "base_url": base_url,
            "models_url": f"{base}/v1/models" if base else "",
            "media_url": f"{base}/v1/media/{{name}}" if base else "/v1/media/{name}"}


@app.post("/admin/apikey/rotate")
def rotate_apikey(_=Depends(auth)):
    """Generate a new API Key, write it to.env, and take effect immediately (no restart needed)."""
    import secrets
    new_key = "m2a_" + secrets.token_hex(24)
    old = CFG.api_key
    CFG.api_key = new_key
    _persist_env("MUSE2API_KEY", new_key)
    return {"ok": True, "api_key": new_key, "previous": old,
            "message": "New key generated and effective immediately; the old key is invalid — update downstream projects"}


def _persist_env(key: str, value: str):
    """Write the config back to.env (keeping other lines, atomic replace)."""
    path = os.path.join(CFG.base_dir, ".env")
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        lines = []
    found = False
    for i, ln in enumerate(lines):
        if ln.strip().startswith(key + "="):
            lines[i] = f"{key}={value}"
            found = True
    if not found:
        lines.append(f"{key}={value}")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(lines).strip() + "\n")
    os.replace(tmp, path)


# ------------------------- Admin: cookie retrieval -------------------------
@app.get("/admin/cookie-helper")
def cookie_helper(download: int = 0):
    """Return the helper script for fetching cookies on this machine (advanced method; requires Python)."""
    p = os.path.join(BASE_DIR, "tools", "get_muse_cookie.py")
    if not os.path.isfile(p):
        raise HTTPException(404, "Helper script missing")
    headers = {}
    if download:
        headers["Content-Disposition"] = 'attachment; filename="get_muse_cookie.py"'
    return FileResponse(p, media_type="text/x-python", headers=headers)


@app.get("/admin/extension")
def extension_zip():
    """Package the browser extension as a zip and return it (recommended method, no command line).

    After downloading, unzip it → load it in chrome://extensions developer mode → click once to import cookies.
    """
    src = os.path.join(BASE_DIR, "extension")
    if not os.path.isdir(src):
        raise HTTPException(404, "Extension directory missing")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for root, dirs, names in os.walk(src):
            dirs.sort()
            for name in sorted(names):
                p = os.path.join(root, name)
                relative_path = os.path.relpath(p, src).replace(os.sep, "/")
                z.write(p, f"muse2api-extension/{relative_path}")
    buf.seek(0)
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition":
                 'attachment; filename="muse2api-extension.zip"',
                 "Cache-Control": "no-store"})


@app.get("/admin/extension/files")
def extension_files():
    """List the extension directory contents (for frontend display)."""
    src = os.path.join(BASE_DIR, "extension")
    if not os.path.isdir(src):
        raise HTTPException(404, "Extension directory missing")
    files = []
    for root, dirs, names in os.walk(src):
        dirs.sort()
        for name in sorted(names):
            p = os.path.join(root, name)
            files.append(os.path.relpath(p, src).replace(os.sep, "/"))
    return {"files": sorted(files)}


# ------------------------- Admin: tasks / media -------------------------
@app.get("/admin/tasks")
def admin_tasks(limit: int = 50, _=Depends(auth)):
    return {"tasks": store.list_tasks(limit)}


@app.delete("/admin/tasks/{tid}")
def del_task(tid: str, _=Depends(auth)):
    if not store.delete_task(tid):
        raise HTTPException(404, "Task not found")
    return {"deleted": True}


@app.post("/admin/tasks/clear")
def clear_tasks(payload: dict = Body(default={}), _=Depends(auth)):
    return {"removed": store.clear_tasks(int(payload.get("keep") or 0))}


@app.get("/admin/media")
def admin_media(_=Depends(auth)):
    d = CFG.media_dir
    items = []
    if os.path.isdir(d):
        for name in os.listdir(d):
            p = os.path.join(d, name)
            if not os.path.isfile(p):
                continue
            ext = os.path.splitext(name)[1].lower()
            stat = os.stat(p)
            is_video = ext in VIDEO_FORMATS
            item = {"name": name, "url": media_url(name), "bytes": stat.st_size,
                    "mtime": int(stat.st_mtime), "kind": "video" if is_video else "image"}
            if is_video:
                from urllib.parse import quote
                item["thumbnail_url"] = f"/v1/media/{quote(name, safe='')}/thumbnail?v={source_version(stat)}"
            items.append(item)
    items.sort(key=lambda x: x["mtime"], reverse=True)
    return {"media": items, "count": len(items)}


@app.post("/admin/media/delete")
def delete_media(payload: dict = Body(default={}), _=Depends(auth)):
    names = payload.get("names", [])
    if isinstance(names, str):
        names = [names]
    if not isinstance(names, list):
        raise HTTPException(400, "names must be an array of filenames")
    d = CFG.media_dir
    removed = 0
    errors = []
    for name in names:
        if not isinstance(name, str) or "/" in name or "\\" in name or ".." in name:
            errors.append(f"Invalid filename: {name}")
            continue
        p = os.path.join(d, name)
        if os.path.isfile(p):
            try:
                os.remove(p)
                _clear_media_thumbnail(name)
                removed += 1
            except OSError as e:
                errors.append(f"{name}: {str(e)}")
    return {"removed": removed, "errors": errors}


@app.delete("/admin/media/{name}")
def delete_single_media(name: str, _=Depends(auth)):
    if "/" in name or "\\" in name or ".." in name:
        raise HTTPException(400, "Invalid filename")
    p = os.path.join(CFG.media_dir, name)
    if not os.path.isfile(p):
        raise HTTPException(404, "File not found")
    try:
        os.remove(p)
        _clear_media_thumbnail(name)
        return {"status": "ok", "deleted": name}
    except OSError as e:
        raise HTTPException(500, f"Delete failed: {e}")


# ------------------------- Frontend pages -------------------------
def _admin_html() -> str:
    p = os.path.join(BASE_DIR, "admin.html")
    try:
        with open(p, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ("<!doctype html><meta charset=utf-8><body style='background:#0b0f19;"
                "color:#e6e8ee;font-family:system-ui;padding:40px'>"
                "<h2>muse2api</h2><p>Admin page file admin.html is missing.</p>"
                "<p>Available endpoints: <code>/v1/images/generations</code>, "
                "<code>/v1/videos</code></p></body>")


@app.get("/", response_class=HTMLResponse)
def index():
    return HTMLResponse(_admin_html(), headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"})


@app.get("/admin", response_class=HTMLResponse)
def admin_page():
    return HTMLResponse(_admin_html(), headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"})



# ------------------------- Automatic account keepalive and silent renewal -------------------------
KEEPALIVE_LOCK = asyncio.Lock()
KEEPALIVE_STATE = {
    "running": False,
    "last_run": None,
    "last_result": None,
    "next_run": None,
}


def _probe_account_sync(aid: str, check_quota: bool = False) -> dict:
    """Verify the upstream session through this account's saved route."""
    try:
        with _account_operation(aid) as acc:
            if not acc.get("cookies"):
                return {"ok": False, "id": aid, "label": acc.get("label", aid), "error": "Account has no valid cookies"}
            res = engine.renew_session_http(acc["cookies"], acc.get("cookies_exp"), wake_vm=True,
                                            **({"proxy": _account_proxy(acc)} if _account_proxy(acc) else {}))
            store.update_account(
                aid,
                cookies=res["cookies"],
                cookies_exp=res["cookies_exp"],
                ok=True if res.get("ok") else False,
                synced_at=int(time.time()),
            )
            vm_state = res.get("vm_state") or "RUNNING"
            note = ("passwordless renewal 30d · " if res.get("one_tap_renewed") else "") + f"Session valid · auto keepalive (VM: {vm_state})"
            store.touch_keepalive(aid, True, note)
            quota = acc.get("quota")
            if check_quota and GEN_LOCK.acquire(blocking=False):
                try:
                    engine.start()
                    quota = engine.quota(res["cookies"], res["cookies_exp"],
                                         account_id=aid)
                    if not quota.get("found"):
                        raise MuseGenerationError("Quota panel returned no valid data; old cache not overwritten")
                    quota["checked_at"] = int(time.time())
                    store.update_account(aid, quota=quota)
                except Exception as qe:  # noqa: BLE001
                    log.warning("Failed to read quota for account %s: %s", aid, qe)
                finally:
                    GEN_LOCK.release()
            updated = store.get_account(aid) or {}
            return {
                "ok": True,
                "id": aid,
                "label": acc.get("label", aid),
                "vm_id": res.get("vm_id"),
                "vm_state": vm_state,
                "wake_ok": res.get("wake_ok"),
                "expires_at": updated.get("expires_at"),
                "quota": quota,
                "one_tap_renewed": bool(res.get("one_tap_renewed")),
                "sess_expires_at": (res.get("cookies_exp") or {}).get("hatch_sess"),
                "onetap_expires_at": (res.get("cookies_exp") or {}).get("__Host-hatch_one_tap"),
            }
    except HTTPException as exc:
        return {"ok": False, "id": aid, "busy": exc.status_code == 409, "error": str(exc.detail)}
    except MuseAuthError as exc:
        store.touch_keepalive(aid, False, f"Keepalive authentication failed: {str(exc)[:200]}")
        return {"ok": False, "id": aid, "error": str(exc)}
    except MuseSessionUnavailable as exc:
        _persist_session_cookies(aid, exc.cookies, exc.cookies_exp)
        store.touch_keepalive(aid, None, f"Keepalive unconfirmed (account status kept): {str(exc)[:200]}")
        return {"ok": False, "id": aid, "error": str(exc), "cookies_rotated": exc.rotated}
    except Exception as exc:
        store.touch_keepalive(aid, None, f"Keepalive unconfirmed (account status kept): {str(exc)[:200]}")
        return {"ok": False, "id": aid, "error": str(exc)}


async def run_keepalive_all(force: bool = False) -> dict:
    """Run account keepalive: with force=True, force-refresh all enabled accounts; otherwise refresh expiring/unchecked accounts and keep the VM warm.

    Urgency rule: an account whose session expires within 12h is URGENT
    and is renewed on EVERY rotation, ignoring the 6h last_keepalive
    cooldown, until a renewal pushes its expiry past 12h. Without this,
    an account kept alive recently but expiring within 12h would be
    skipped and could expire before its next turn.
    """
    async with KEEPALIVE_LOCK:
        now = int(time.time())
        KEEPALIVE_STATE["running"] = True
        KEEPALIVE_STATE["last_run"] = now
        results = []
        skipped = []

        try:
            include_disabled = getattr(CFG, "keepalive_disabled_accounts", False)
            accounts = [a for a in store.list_accounts() if include_disabled or a.get("enabled", True)]
            for a in accounts:
                aid = a["id"]
                label = a.get("label", aid)
                exp_at = a.get("expires_at")
                last_ka = a.get("last_keepalive") or 0
                urgent = bool(exp_at) and (exp_at - now) < 12 * 3600

                needs_run = (
                    force
                    or not last_ka
                    or urgent
                    or bool(a.get("one_tap_due"))
                    or ((now - last_ka) > 6 * 3600 and
                        (not exp_at or exp_at - now < 36 * 3600 or
                         a.get("ok") is not True))
                )
                if not needs_run:
                    skipped.append({"id": aid, "label": label, "reason": "Session is sufficient and was recently kept alive"})
                    continue

                if urgent:
                    log.info("[Auto keepalive] Account %s (%s) expiring within 12h — urgent keep-alive", label, aid)
                else:
                    log.info("[Auto keepalive] Silently renewing and waking the VM for account %s (%s)...", label, aid)
                res = await asyncio.to_thread(_probe_account_sync, aid, False)
                if urgent:
                    res["urgent"] = True
                results.append(res)
                log.info("[Auto keepalive] Account %s result: ok=%s expires_at=%s", label, res.get("ok"), res.get("expires_at"))
                await asyncio.sleep(0.5)

            summary = {
                "checked_at": now,
                "refreshed_count": len(results),
                "refreshed": results,
                "urgent_count": sum(1 for r in results if r.get("urgent")),
                "skipped_count": len(skipped),
                "skipped": skipped,
            }
            KEEPALIVE_STATE["last_result"] = summary
            KEEPALIVE_STATE["next_run"] = now + 900
            return summary
        finally:
            KEEPALIVE_STATE["running"] = False


def _warmup_browser_sync():
    """Silently warm up the browser and the first available account's WebSocket tunnel in the background, so the first request after a restart also returns instantly."""
    if getattr(engine, "current_acc_id", None) and engine.page is not None:
        return
    if not GEN_LOCK.acquire(blocking=False):
        return
    acc = None
    try:
        acc = ACCOUNT_POOL.acquire(rotate=False, timeout=0.1, record_use=False)
        log.info("[Browser warmup] Warming up the standby tab for account %s (%s) in the background...", acc.get("label"), acc["id"])
        _bind_account_proxy(acc)
        refreshed = _renew_and_persist(acc["id"], wake_vm=True, force=False) or acc
        engine.start()
        engine.ensure_page(refreshed["cookies"], refreshed.get("cookies_exp"), account_id=acc["id"])
        log.info("[Browser warmup] Standby tab and WebSocket ready for account %s (%s)", acc.get("label"), acc["id"])
    except Exception as exc:  # noqa: BLE001
        log.warning("[Browser warmup] Warmup error: %s", exc)
    finally:
        # Warmup runs in a worker thread; do not retain its account reservation or page.
        engine.close_current_page()
        _clear_account_proxy()
        if acc:
            ACCOUNT_POOL.release(acc["id"])
        GEN_LOCK.release()


def _cleanup_storage_sync() -> dict:
    """Recycle leftover temporary download directories, and optionally clean up media files older than MUSE2API_MEDIA_RETENTION_DAYS."""
    now = time.time()
    removed_temp = 0
    removed_media = 0
    dl_ttl = getattr(CFG, "download_temp_ttl", 7200) or 7200
    if os.path.isdir(CFG.download_dir):
        for name in os.listdir(CFG.download_dir):
            p = os.path.join(CFG.download_dir, name)
            try:
                if now - os.stat(p).st_mtime > dl_ttl:
                    if os.path.isdir(p):
                        shutil.rmtree(p, ignore_errors=True)
                    else:
                        os.remove(p)
                    removed_temp += 1
            except OSError:
                pass
    retention_days = getattr(CFG, "media_retention_days", 0) or 0
    if retention_days > 0 and os.path.isdir(CFG.media_dir):
        cutoff = now - retention_days * 86400
        for name in os.listdir(CFG.media_dir):
            p = os.path.join(CFG.media_dir, name)
            try:
                if os.path.isfile(p) and os.stat(p).st_mtime < cutoff:
                    os.remove(p)
                    _clear_media_thumbnail(name)
                    removed_media += 1
            except OSError:
                pass
    if removed_temp or removed_media:
        log.info("[Storage cleanup] Removed %d stale temp download items and %d expired media files", removed_temp, removed_media)
    return {"removed_temp": removed_temp, "removed_media": removed_media}


async def _keepalive_loop():
    """Long-running background daemon: poll account health every 15 minutes (48h VM lease + One-Tap 30d/90d auto session renewal) and keep the VM warm, while silently syncing repo updates."""
    log.info("[Auto-keepalive daemon] Started; check interval: 15 minutes (One-Tap 30d/90d auto passwordless renewal enabled)")
    await asyncio.sleep(1)
    try:
        await asyncio.to_thread(_cleanup_storage_sync)
    except Exception:
        pass
    try:
        await asyncio.to_thread(_check_update_sync, True)
    except Exception:
        pass
    try:
        await asyncio.to_thread(_warmup_browser_sync)
    except Exception as e:  # noqa: BLE001
        log.warning("[Browser warmup] Error: %s", e)
    tick = 0
    while True:
        tick += 1
        try:
            await asyncio.to_thread(_check_update_sync, True)
        except Exception:
            pass
        if tick % 4 == 0:
            try:
                await asyncio.to_thread(_cleanup_storage_sync)
            except Exception:
                pass
        try:
            await run_keepalive_all(force=False)
        except Exception as e:  # noqa: BLE001
            log.error("[Auto-keepalive daemon] Polling error: %s", e)
        await asyncio.sleep(900)


@app.post("/admin/accounts/keepalive")
async def trigger_keepalive_all(force: bool = True, _=Depends(auth)):
    """Admin manually triggers a keepalive renewal for all accounts."""
    if KEEPALIVE_STATE["running"]:
        return {"status": "busy", "message": "Keepalive task is already running; please wait"}
    return await run_keepalive_all(force=force)


@app.post("/admin/accounts/{aid}/keepalive")
async def trigger_keepalive_single(aid: str, _=Depends(auth)):
    """Manually run keepalive renewal for a single account."""
    return await asyncio.to_thread(_probe_account_sync, aid, False)


@app.get("/admin/keepalive/status")
def get_keepalive_status(_=Depends(auth)):
    """Get the keepalive daemon coroutine status."""
    return KEEPALIVE_STATE


# ------------------------- Real-time repo update detection, notifications, and one-click online upgrade -------------------------
REPO_SLUG = os.environ.get("MUSE2API_REPOSITORY", "czg86389-hub/muse2api")
if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", REPO_SLUG):
    raise ValueError("Invalid MUSE2API_REPOSITORY")
REPO_REF = os.environ.get("MUSE2API_REPO_REF", "main")
REPO_URL = f"https://github.com/{REPO_SLUG}"
MANAGED_DEPLOYMENT = os.environ.get("MUSE2API_MANAGED_DEPLOYMENT", "0") == "1"
TRACKED_REPO_PATHS = [
    "app.py", "engine.py", "store.py", "cdp.py", "config.py", "proxy.py",
    "generation_timing.py", "thumbnails.py", "GENERATION_QUEUE.md", "VERSION_REPORTING.md",
    "admin.html", "README.md", "version.json", "requirements.txt",
    "Dockerfile", "docker-compose.yml", ".env.example", ".gitignore",
    "LICENSE", "extension", "deploy", "tools",
]
_UPDATE_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}


def _read_env_key(key: str) -> str:
    val = os.environ.get(key, "").strip()
    if val:
        return val
    path = os.path.join(CFG.base_dir, ".env")
    try:
        with open(path, encoding="utf-8") as f:
            for ln in f.read().splitlines():
                s = ln.strip()
                if s.startswith(key + "="):
                    return s.split("=", 1)[1].strip()
    except OSError:
        pass
    return ""


def _read_local_version() -> dict:
    p = os.path.join(BASE_DIR, "version.json")
    try:
        with open(p, encoding="utf-8") as f:
            obj = json.load(f)
            if isinstance(obj, dict):
                return obj
    except Exception:
        pass
    return {"version": "1.5.0", "highlights": []}


def _installed_sha_file() -> str:
    return os.path.join(CFG.data_dir, ".installed_sha")


def _git(args: list[str], timeout: int = 30):
    import subprocess
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(
        ["git", "-c", f"safe.directory={BASE_DIR}", *args],
        cwd=BASE_DIR,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
    )


def _ensure_git_repo(token: str = ""):
    """Ensure BASE_DIR is initialized as a Git repo bound to czg86389-hub/muse2api."""
    git_dir = os.path.join(BASE_DIR, ".git")
    remote_url = f"https://x-access-token:{token}@github.com/{REPO_SLUG}.git" if token else f"{REPO_URL}.git"
    if not os.path.isdir(git_dir):
        _git(["init", "-b", "main"])
        _git(["remote", "add", "origin", remote_url])
    else:
        _git(["remote", "set-url", "origin", remote_url])
    _git(["config", "user.name", "czg86389-hub"])
    _git(["config", "user.email", "czg86389-hub@users.noreply.github.com"])


def _check_update_sync(force: bool = False, _auto_upgrade: bool = False) -> dict:
    """A check is read-only. Report installed files and remote state separately."""
    now = time.time()
    if not force and _UPDATE_CACHE["data"] and now - _UPDATE_CACHE["ts"] < 90:
        return _UPDATE_CACHE["data"]
    import requests
    from urllib.parse import quote
    local = _read_local_version()
    local_version = str(local.get("version") or "unknown")
    local_sha = os.environ.get("MUSE2API_BUILD_SHA", "").strip()
    has_git = os.path.exists(os.path.join(BASE_DIR, ".git"))
    if not local_sha and has_git:
        result = _git(["rev-parse", "HEAD"])
        if result.returncode == 0:
            local_sha = result.stdout.strip()
    if not local_sha and os.path.isfile(_installed_sha_file()):
        with open(_installed_sha_file()) as f:
            local_sha = f.read().strip()
    local_sha = local_sha[:7]
    local_dirty = False
    if has_git:
        changed = _git(["status", "--porcelain", "--", *TRACKED_REPO_PATHS])
        local_dirty = changed.returncode == 0 and bool(changed.stdout.strip())
    remote_version, remote_sha, remote_commit, remote_msg, remote_time = "", "", "", "", ""
    commits, highlights, highlights_en, errors = [], [], [], []
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "muse2api-updater"}
    token = _read_env_key("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        response = requests.get(
            f"https://api.github.com/repos/{REPO_SLUG}/commits",
            params={"sha": REPO_REF, "per_page": 5}, headers=headers, timeout=6)
        response.raise_for_status()
        raw_commits = response.json()
        remote_commit = raw_commits[0]["sha"] if raw_commits else ""
        for commit in raw_commits:
            info = commit.get("commit") or {}
            commits.append({"sha": commit["sha"][:7], "message": info.get("message", "").split("\n")[0],
                            "date": (info.get("committer") or {}).get("date", ""),
                            "url": commit.get("html_url") or REPO_URL})
        if commits:
            remote_sha, remote_msg, remote_time = (commits[0][k] for k in ("sha", "message", "date"))
    except Exception:
        errors.append("Failed to read remote commits")
    # Pin release notes and version to the same commit as the reported remote SHA.
    try:
        response = requests.get(
            f"https://raw.githubusercontent.com/{REPO_SLUG}/{quote(remote_commit or REPO_REF, safe='')}/version.json",
            timeout=6)
        response.raise_for_status()
        remote = response.json()
        remote_version = str(remote.get("version") or "")
        highlights = list(remote.get("highlights") or [])
        highlights_en = list(remote.get("highlights_en") or [])
    except Exception:
        errors.append("Failed to read remote version file")
    verified = bool(local_sha and remote_sha and remote_version)
    has_update = bool((local_sha and remote_sha and local_sha != remote_sha) or
                      (remote_version and local_version != remote_version))
    data = {"repo_url": REPO_URL, "repo_ref": REPO_REF, "has_git": has_git,
            "local_version": local_version, "local_sha": local_sha,
            "remote_version": remote_version, "remote_sha": remote_sha, "remote_commit": remote_commit,
            "remote_msg": remote_msg, "remote_time": remote_time,
            "has_update": has_update, "up_to_date": (not has_update and not local_dirty) if verified else None,
            "local_dirty": local_dirty,
            "check_error": "; ".join(errors), "managed_deployment": MANAGED_DEPLOYMENT,
            "highlights": highlights, "highlights_en": highlights_en,
            "recent_commits": commits, "checked_at": int(now)}
    _UPDATE_CACHE.update(ts=now, data=data)
    return data


def _upgrade_from_github_sync() -> dict:
    """Explicit upgrades pin one verified remote commit and preserve deployment data."""
    if MANAGED_DEPLOYMENT:
        raise HTTPException(409, "This instance is deployed via an image; build and update the container from the configured repo branch")
    if GEN_LOCK.locked() or any(t.get("status") in ("queued", "processing") for t in store.tasks.values()):
        raise HTTPException(409, "Tasks are still queued or running; wait for them to finish before updating")
    import requests
    import tarfile
    target = _check_update_sync(force=True, _auto_upgrade=False).get("remote_commit", "")
    if not re.fullmatch(r"[0-9a-f]{40}", target):
        raise HTTPException(502, "Could not confirm the remote target commit; update not performed")
    upgraded_via = ""
    try:
        _ensure_git_repo(_read_env_key("GITHUB_TOKEN"))
        for command in (["fetch", "origin", REPO_REF],
                        ["checkout", "-f", target, "--", "."],
                        ["reset", "--mixed", target]):
            result = _git(command, timeout=45)
            result.check_returncode()
        upgraded_via = "git"
    except Exception as exc:
        log.warning("Git update incomplete; trying the pinned-commit archive (%s)", type(exc).__name__)
    if not upgraded_via:
        response = requests.get(f"https://codeload.github.com/{REPO_SLUG}/tar.gz/{target}", timeout=60)
        if response.status_code != 200:
            raise HTTPException(502, f"Failed to download update package (HTTP {response.status_code})")
        with tarfile.open(fileobj=io.BytesIO(response.content), mode="r:gz") as archive:
            for member in archive.getmembers():
                parts = member.name.split("/", 1)
                if len(parts) < 2 or not parts[1]:
                    continue
                rel = parts[1].replace("\\", "/")
                if rel.startswith("/") or ".." in rel.split("/") or rel == ".env" or rel.startswith("data/") or rel.startswith(".git/"):
                    continue
                path = os.path.join(BASE_DIR, rel)
                if member.isdir():
                    os.makedirs(path, exist_ok=True)
                elif member.isfile():
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    with archive.extractfile(member) as source, open(path, "wb") as out:
                        out.write(source.read())
        upgraded_via = "tarball"
    # Record what was installed, never a newer remote HEAD observed after the download.
    with open(_installed_sha_file(), "w") as f:
        f.write(target)
    _UPDATE_CACHE["ts"] = 0.0
    status = _check_update_sync(force=True, _auto_upgrade=False)
    status["local_sha"] = target[:7]
    status["has_update"] = bool(status.get("remote_sha") and status["remote_sha"] != target[:7])
    status["up_to_date"] = not status["has_update"] if status.get("remote_sha") else None
    return {"ok": True, "via": upgraded_via, "installed_sha": target,
            "message": f"Installed version {_read_local_version().get('version')} ({target[:7]})", "status": status}


@app.get("/admin/update/check")
@app.get("/admin/repo/status")
async def admin_check_update(force: bool = False):
    """Lets every deployed node check in real time whether the official GitHub repo has a new version."""
    return await asyncio.to_thread(_check_update_sync, force)


@app.post("/admin/update/upgrade")
@app.post("/admin/repo/pull")
async def admin_upgrade_now(payload: dict = Body(default={}), _=Depends(auth)):
    """Pull the latest update from the official GitHub repo in one click and restart the service smoothly."""
    res = await asyncio.to_thread(_upgrade_from_github_sync)
    restart = payload.get("restart", True) if isinstance(payload, dict) else True
    if restart:
        def _delayed_restart():
            time.sleep(0.5)
            try:
                engine.stop()
            except Exception:
                pass
            os._exit(0)
        threading.Thread(target=_delayed_restart, daemon=True).start()
    return res


@app.post("/admin/repo/push")
async def admin_repo_push(payload: dict = Body(default={}), _=Depends(auth)):
    """Maintainer only: push this node's core code to the GitHub repo (automatically filters out.env and the data directory)."""
    msg = (payload.get("message") or "").strip() or f"chore: sync update ({time.strftime('%Y-%m-%d %H:%M:%S')})"
    new_token = (payload.get("github_token") or "").strip()
    if new_token:
        _persist_env("GITHUB_TOKEN", new_token)
        os.environ["GITHUB_TOKEN"] = new_token
    token = new_token or _read_env_key("GITHUB_TOKEN")

    def _do_push():
        _ensure_git_repo(token)
        existing_paths = [p for p in TRACKED_REPO_PATHS if os.path.exists(os.path.join(BASE_DIR, p))]
        _git(["add", "--", *existing_paths])
        st = _git(["status", "--porcelain", "--", *existing_paths])
        committed = False
        if st.stdout.strip():
            c_res = _git(["commit", "-m", msg])
            if c_res.returncode != 0:
                err = re.sub(r"x-access-token:[^@\s]+@", "x-access-token:***@", c_res.stderr or c_res.stdout)
                raise HTTPException(500, f"Git commit failed: {err}")
            committed = True
        p_res = _git(["push", "origin", "HEAD:main"], timeout=60)
        if p_res.returncode != 0:
            err = (p_res.stderr or p_res.stdout or "").strip()
            err = re.sub(r"x-access-token:[^@\s]+@", "x-access-token:***@", err)
            raise HTTPException(500, f"Git push failed: {err[:300]}")
        _UPDATE_CACHE["ts"] = 0.0
        status = _check_update_sync(force=True)
        return {
            "ok": True,
            "committed": committed,
            "message": "Successfully committed and pushed to the GitHub repo",
            "status": status,
        }

    return await asyncio.to_thread(_do_push)


@app.on_event("startup")
async def _startup():
    for task in list(store.tasks.values()):
        if task.get("kind") in ("image", "video") and task.get("status") in ("queued", "processing"):
            store.update_task(task["id"], status="failed", error="Service restart interrupted the task; please resubmit")
    if _seed_overload_from_tasks(store.list_tasks(200)):
        log.warning("[Parallel generation] Recent tasks hit muse.ai overload, so videos will use parallel mode first")
    if not CFG.api_key:
        import secrets
        new_key = "m2a_" + secrets.token_hex(24)
        CFG.api_key = new_key
        _persist_env("MUSE2API_KEY", new_key)
        log.info("🔑 MUSE2API_KEY not detected; an initial key was auto-generated: %s", new_key)
    asyncio.create_task(_keepalive_loop())


@app.on_event("shutdown")
def _shutdown():
    engine.stop()
