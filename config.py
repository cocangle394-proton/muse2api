"""muse2api configuration."""
from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field

_DEFAULT_BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _load_dotenv():
    """Auto-load the .env file in the project root (without overriding existing system environment variables)."""
    base = os.environ.get("MUSE2API_HOME") or _DEFAULT_BASE_DIR
    env_path = os.path.join(base, ".env")
    if not os.path.isfile(env_path):
        return
    try:
        with open(env_path, encoding="utf-8") as f:
            for line in f:
                s = line.strip()
                if not s or s.startswith("#") or "=" not in s:
                    continue
                k, v = s.split("=", 1)
                k = k.strip()
                v = v.strip().strip("'\"")
                if k and k not in os.environ:
                    os.environ[k] = v
    except OSError:
        pass


_load_dotenv()


def _env(key: str, default: str) -> str:
    return os.environ.get(key, default)


def _int_env(key: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(os.environ.get(key, str(default)).strip())))
    except (TypeError, ValueError):
        return default


def _detect_chromium() -> str:
    """Prefer MUSE2API_CHROMIUM; if unset or the path does not exist, auto-detect the system's installed Chromium/Chrome."""
    configured = os.environ.get("MUSE2API_CHROMIUM", "").strip()
    if configured and (os.path.isfile(configured) or shutil.which(configured)):
        return configured
    candidates = [
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/snap/bin/chromium",
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
        "chromium",
        "chromium-browser",
        "google-chrome",
        "chrome",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    ]
    for c in candidates:
        if os.path.isfile(c) or shutil.which(c):
            return c
    return configured or "chromium"


@dataclass
class Config:
    base_dir: str = field(default_factory=lambda: _env("MUSE2API_HOME", _DEFAULT_BASE_DIR))
    host: str = field(default_factory=lambda: _env("MUSE2API_HOST", "0.0.0.0"))
    port: int = field(default_factory=lambda: int(_env("MUSE2API_PORT", "18610")))

    # Browser
    chromium: str = field(default_factory=_detect_chromium)
    cdp_port: int = field(default_factory=lambda: int(_env("MUSE2API_CDP_PORT", "19210")))
    home_dir: str = field(default_factory=lambda: _env("MUSE2API_HOME_DIR", os.path.expanduser("~")))
    extra_path: str = field(default_factory=lambda: _env("MUSE2API_EXTRA_PATH", "/snap/bin"))
    site_url: str = field(default_factory=lambda: _env("MUSE2API_SITE", "https://muse.ai/"))
    login_wait: int = field(default_factory=lambda: int(_env("MUSE2API_LOGIN_WAIT", "60")))

    # Browser profile root directory.
    # Pitfall learned the hard way: the snap build of Chromium is constrained by AppArmor and can only read/write paths under $HOME.
    # Passing --user-data-dir=/opt/... or /tmp/... does not error, but is silently ignored,
    # and the browser falls back to ~/snap/chromium/common/chromium.
    # So it must live under $HOME (do not use a dot-prefixed hidden directory; snap's home interface excludes hidden files).
    profile_root: str = field(
        default_factory=lambda: _env("MUSE2API_PROFILE_ROOT",
                                     os.path.join(os.path.expanduser("~"),
                                                  "muse2api-profiles")))

    # Authentication
    api_key: str = field(default_factory=lambda: _env("MUSE2API_KEY", ""))

    # Public address (shown as the "access address" on the admin page; leave empty and the page falls back to the current domain)
    public_base: str = field(
        default_factory=lambda: _env("MUSE2API_PUBLIC_BASE", ""))

    # Origins allowed to call the import endpoint cross-origin (used when the cookie helper script submits from a muse.ai page)
    cors_origins: str = field(
        default_factory=lambda: _env("MUSE2API_CORS_ORIGINS",
                                     "https://muse.ai,https://www.muse.ai"))

    # Generation
    image_timeout: int = field(default_factory=lambda: int(_env("MUSE2API_IMAGE_TIMEOUT", "240")))
    video_timeout: int = field(default_factory=lambda: int(_env("MUSE2API_VIDEO_TIMEOUT", "600")))
    chat_timeout: int = field(default_factory=lambda: int(_env("MUSE2API_CHAT_TIMEOUT", "300")))
    max_concurrency: int = field(default_factory=lambda: max(1, int(_env("MUSE2API_CONCURRENCY", "8"))))

    # Reference image input by default only allows the caller to provide data directly or a public URL.
    # Only trusted single-user deployments should explicitly set this to 1 to restore server-local files or private fetching.
    ref_image_local_files: bool = field(
        default_factory=lambda: _env("MUSE2API_REF_IMAGE_LOCAL_FILES", "0").strip() == "1")
    ref_image_private_fetch: bool = field(
        default_factory=lambda: _env("MUSE2API_REF_IMAGE_PRIVATE_FETCH", "0").strip() == "1")

    # Tool-calling (function calling) protocol adapter switch, **off by default**.
    # Testing shows muse.ai's assistant explicitly refuses to output "fake tool calls" (its words: "I won't output 'fake tool calls' in this JSON
    # format"); forcing the protocol in would instead pollute normal answers.
    # So by default only "parameter compatibility" is done (clients passing tools will not get a 422); nothing is injected or parsed.
    # If the target model's behavior changes, set MUSE2API_TOOL_PROTOCOL=1 to turn this adapter layer on and try again.
    tool_protocol: bool = field(
        default_factory=lambda: _env("MUSE2API_TOOL_PROTOCOL", "0").strip() != "0")

    # Usage estimation (off by default). The muse.ai web page returns no token counts, so usage is all 0 by default.
    # With MUSE2API_ESTIMATE_USAGE=1, chat endpoints (/v1/chat/completions, /v1/responses, /v1/messages)
    # estimate tokens by character: 1 per CJK character, 1 per 4 other characters; responses carry an
    # X-Muse2api-Usage: estimated header as a reminder that this is an estimate, not upstream metering.
    estimate_usage: bool = field(
        default_factory=lambda: _env("MUSE2API_ESTIMATE_USAGE", "0").strip() == "1")

    # Keepalive setting: whether to auto-keepalive disabled accounts, **off by default**.
    # When on, accounts manually disabled by an admin in the backend are still auto-kept-alive and VM-woken by the background daemon,
    # keeping the session alive, but they still will not take part in normal image/video generation or chat rotation.
    keepalive_disabled_accounts: bool = field(
        default_factory=lambda: _env("MUSE2API_KEEPALIVE_DISABLED_ACCOUNTS", "0").strip() != "0")

    # Time-to-live (seconds) for temporary files under data/downloads (default: 2 hours; minimum: 600s)
    download_temp_ttl: int = field(
        default_factory=lambda: _int_env("MUSE2API_DOWNLOAD_TEMP_TTL", 7200, 600, 86400))
    # Media retention window (days) for data/media (0 = keep forever)
    media_retention_days: int = field(
        default_factory=lambda: _int_env("MUSE2API_MEDIA_RETENTION_DAYS", 0, 0, 365))

    @property
    def data_dir(self) -> str:
        return os.path.join(self.base_dir, "data")

    @property
    def media_dir(self) -> str:
        return os.path.join(self.data_dir, "media")

    @property
    def download_dir(self) -> str:
        return os.path.join(self.data_dir, "downloads")

    @property
    def profile_dir(self) -> str:
        """Browser profile used for generation."""
        return os.path.join(self.profile_root, "generate")

    @property
    def accounts_file(self) -> str:
        return os.path.join(self.data_dir, "accounts.json")

    @property
    def tasks_file(self) -> str:
        return os.path.join(self.data_dir, "tasks.json")

    def ensure_dirs(self):
        for d in (self.base_dir, self.data_dir, self.media_dir, self.download_dir,
                  self.profile_dir):
            os.makedirs(d, exist_ok=True)


CFG = Config()
