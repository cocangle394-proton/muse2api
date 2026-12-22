"""Accept a Muse Network invite link as one account.

POST /admin/connections — Boss-approved design (2026-12-22), mirroring
POST /admin/approve:
  1. admin-key auth + resolve the account (id / label / short name before
     "@"; bad, disabled or cookie-less account -> 400, never a silent
     fallback to another account)
  2. GEN_LOCK slot + per-account lease (busy -> 409, the caller retries)
  3. open the account's manual tab (its own isolated BrowserContext;
     generation never touches it)
  4. navigate to the invite link (https://muse.ai/peer/accept#<token>),
     which redirects to https://muse.ai/connections and shows the
     pending request panel
  5. wait up to ~30s for a visible, enabled button with the exact text
     "Accept" (the page loads slowly), then click it with a real mouse
     event; if a second confirmation button appears, click that too
     (max 2 rounds total)
  6. verify: the Accept button for the request is gone and/or the page
     shows a connected state; close the manual tab (only when this run
     opened it) and return the result
  7. audit log (JSONL) with one line per run — the invite link itself
     is NEVER written to the log (only a short hash fingerprint, so the
     token cannot leak out of the log file)

Only "Accept" (and a second-round "Accept"/"Confirm") is ever clicked.
"Decline" and "Not now" are never touched — the button search matches
only the accept labels, so there is no path that clicks them.

The live invite page (inspected 2026-12-22 as acc9, read-only, no
clicks): title "(1) Muse7"; text "Connect with Jim Kelyin / Jim Kelyin
wants to connect your Muses." plus the Muse Network blurb and an
Activity entry "Jim Kelyin / 1m / Wants to connect with you." Buttons
are plain <button> elements, visible and enabled: "Accept" (no testid,
no aria-label — matched by exact visible text), "Decline", "Not now",
"Continue in chat", plus nav buttons. No inputs. No expired/invalid/
already markers were present on the live page.

`invite_link` validation: only https://muse.ai/peer/accept with a
non-empty fragment token is accepted. Anything else is a 400 — the
endpoint must never navigate an authenticated account tab to an
arbitrary URL.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
import urllib.parse

from engine import MuseGenerationError

log = logging.getLogger("muse2api")

# Only these button labels are ever clicked, in this order per round.
ACCEPT_LABELS = ("Accept", "Confirm")
# Labels that must never be clicked (defensive: the search only ever
# looks for ACCEPT_LABELS, so these cannot be picked by construction).
_FORBIDDEN_RE = re.compile(r"decline|deny|not now|cancel", re.I)

# Bounds for one connections call (the endpoint caps the whole run at
# 5 minutes, like approve).
CONNECT_TIMEOUT = 300.0
GEN_LOCK_TIMEOUT = 120.0
ACCEPT_WAIT = 30.0      # the /connections page redirects and loads slowly
POLL_INTERVAL = 1.0     # re-scan for the Accept button this often
CLICK_WAIT = 5.0        # settle time after each click
MAX_CLICK_ROUNDS = 2

AUDIT_FILENAME = "connection-audit.jsonl"
_AUDIT_LOCK = threading.Lock()

# ------------------------- invite-link validation -------------------------

_INVITE_HINT = ("expected a Muse invite link "
                "(https://muse.ai/peer/accept#<token>).")


def normalize_invite_link(value) -> str:
    """Validate and canonicalize the `invite_link` parameter.

    Only https://muse.ai/peer/accept with a non-empty fragment token
    is accepted. Returns the canonical link. Raises ValueError with a
    clear message for anything else (http, another host, another path,
    a missing or empty fragment, or an empty value).
    """
    if value is None:
        raise ValueError(f"Missing invite link: {_INVITE_HINT}")
    v = str(value).strip()
    if not v:
        raise ValueError(f"Empty invite link: {_INVITE_HINT}")
    parsed = urllib.parse.urlparse(v)
    if (parsed.scheme or "").lower() != "https":
        raise ValueError(
            f"Invalid invite link {v[:60]!r}: only https links are accepted "
            f"({_INVITE_HINT})")
    if (parsed.hostname or "").lower() != "muse.ai":
        raise ValueError(
            f"Invalid invite link {v[:60]!r}: only muse.ai invite links are "
            f"accepted ({_INVITE_HINT})")
    if (parsed.path or "").rstrip("/") != "/peer/accept":
        raise ValueError(
            f"Invalid invite link {v[:60]!r}: {_INVITE_HINT}")
    token = (parsed.fragment or "").strip()
    if not token:
        raise ValueError(
            f"Invalid invite link {v[:60]!r}: no invite token in the link "
            f"({_INVITE_HINT})")
    return f"https://muse.ai/peer/accept#{token}"


def _link_fingerprint(link: str) -> str:
    """Short hash of the invite link for the audit log — enough to
    correlate runs, with no token material in the log file."""
    return hashlib.sha256(link.encode()).hexdigest()[:12]


# ------------------------- pure decision logic -------------------------

def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


def find_accept_button(scan: dict, labels=ACCEPT_LABELS) -> str | None:
    """The first visible, enabled button whose exact text is one of
    `labels`. Returns its label, or None. Decline/Deny/Not now can
    never be returned: they are not in `labels`."""
    for btn in scan.get("buttons") or []:
        text = _norm(btn.get("text") or "")
        if (btn.get("visible") and not btn.get("disabled")
                and text in labels and not _FORBIDDEN_RE.search(text)):
            return text
    return None


def page_state(scan: dict) -> dict:
    """Classify a scanned page: expired/invalid link, already
    connected, or a pending request (Accept present)."""
    markers = scan.get("markers") or {}
    return {
        "expired": bool(markers.get("expired") or markers.get("invalid")),
        "already": bool(markers.get("already")),
        "connected": bool(markers.get("connected")),
        "wants": bool(markers.get("wants")),
        "accept": find_accept_button(scan),
    }


# ------------------------- audit log -------------------------

def audit_log(data_dir, record: dict) -> None:
    """Append one JSON line to data/connection-audit.jsonl. Best effort:
    a logging failure must never fail the connections run. The invite
    link itself is never logged — only its fingerprint."""
    if not data_dir:
        return
    try:
        path = os.path.join(data_dir, AUDIT_FILENAME)
        os.makedirs(data_dir, exist_ok=True)
        line = json.dumps({"ts": int(time.time()), **record},
                          ensure_ascii=False)
        with _AUDIT_LOCK:
            with open(path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
    except Exception as exc:  # noqa: BLE001
        log.warning("connection audit log failed: %s", exc)


# ------------------------- page driving (CDP) -------------------------
# Selectors from the live invite page (2026-12-22, acc9). Clicks use
# REAL mouse events at the element's center (a synthetic el.click()
# failed once on another element, so it is not relied on). The
# /* CONNECT_* */ markers let tests dispatch on the JS without a browser.

_SCAN_JS = r"""/* CONNECT_SCAN */(() => {
  const btns = [];
  for (const b of document.querySelectorAll('button')) {
    const t = (b.innerText || b.getAttribute('aria-label') || '').trim().replace(/\s+/g, ' ');
    const r = b.getBoundingClientRect();
    btns.push({text: t, disabled: !!b.disabled,
               visible: !!((r.width || r.height) || (b.offsetWidth || b.offsetHeight)) && !b.disabled});
  }
  const txt = (document.body ? document.body.innerText : '').replace(/\s+/g, ' ').trim();
  const low = txt.toLowerCase();
  return JSON.stringify({
    title: document.title || '',
    text: txt.slice(0, 800),
    buttons: btns.filter(b => b.text),
    markers: {
      expired: low.includes('expired') || low.includes('invalid') || low.includes('no longer valid'),
      already: low.includes('already connected'),
      connected: low.includes('connected'),
      wants: low.includes('wants to connect')
    }
  });
})()"""


def _accept_expr(labels=ACCEPT_LABELS) -> str:
    """JS expression finding a visible, enabled button whose exact text
    is one of `labels`. Returns the element, or null."""
    want = json.dumps(list(labels))
    return ("[...document.querySelectorAll('button')].find(b => {"
            " const t = (b.innerText || '').trim().replace(/\\s+/g, ' ');"
            f" if (!{want}.includes(t)) return false;"
            " const r = b.getBoundingClientRect();"
            " return !b.disabled && (r.width || r.height); })")


def _rect_js(find_expr: str) -> str:
    return ("/* CONNECT_RECT */(() => { const el = " + find_expr + ";"
            " if (!el) return null;"
            " el.scrollIntoView({block: 'center'});"
            " const r = el.getBoundingClientRect();"
            " return JSON.stringify({x: Math.round(r.x + r.width / 2),"
            " y: Math.round(r.y + r.height / 2)}); })()")


def click_element(page, find_expr: str) -> bool:
    """Real mouse click at the element's center (scrolls it into view
    first). Returns True when the click was dispatched."""
    try:
        raw = page.js(_rect_js(find_expr))
    except Exception:  # noqa: BLE001
        return False
    if not raw:
        return False
    try:
        pt = json.loads(raw)
        x, y = int(pt["x"]), int(pt["y"])
    except Exception:  # noqa: BLE001
        return False
    try:
        for kind in ("mousePressed", "mouseReleased"):
            page.send("Input.dispatchMouseEvent",
                      {"type": kind, "x": x, "y": y,
                       "button": "left", "clickCount": 1})
    except Exception:  # noqa: BLE001
        return False
    return True


def scan_page(page) -> dict:
    """Current state of the page: {"title", "text", "buttons",
    "markers"}. Unreadable -> empty."""
    try:
        raw = page.js(_SCAN_JS)
        if raw:
            return json.loads(raw)
    except Exception:  # noqa: BLE001
        pass
    return {"title": "", "text": "", "buttons": [], "markers": {}}


def _wait_for_accept(page, timeout: float, sleep=time.sleep) -> dict:
    """Poll until a visible, enabled Accept button appears (the
    /connections page redirects and loads slowly) or the timeout
    expires. Returns the last scan."""
    deadline = time.monotonic() + timeout
    scan = scan_page(page)
    while find_accept_button(scan) is None and time.monotonic() < deadline:
        sleep(POLL_INTERVAL)
        scan = scan_page(page)
    return scan


# ------------------------- orchestrator -------------------------

def run_accept_connection(engine, account: dict, invite_link: str,
                          proxy=None, data_dir=None,
                          timeout: float = CONNECT_TIMEOUT,
                          sleep=time.sleep) -> dict:
    """Run the full accept-connection flow for one account on its
    manual tab.

    `engine` is the app's MuseEngine; `account` the resolved account
    dict (the caller holds the GEN_LOCK slot and the account lease);
    `invite_link` the validated canonical invite link. Returns
    {"account_id", "account_label", "invite_link", "accepted",
    "button", "verified", "failed", "tab_reused"}. Never raises for a
    missing Accept button, an expired link, or a failed click — those
    land in `failed`; only a failure to open the manual tab itself
    propagates.
    """
    aid = account["id"]
    label = account.get("label") or aid
    started = time.monotonic()
    deadline = started + max(30.0, float(timeout))
    failed: list[dict] = []
    accepted = False
    verified = False
    button = None
    tab_reused = False
    try:
        rec = engine.open_manual_chat(account.get("cookies") or {},
                                      account.get("cookies_exp"),
                                      account_id=aid, proxy=proxy)
        tab_reused = bool(rec.get("reused"))
        # open_manual_chat returns only a JSON-safe summary — the live
        # page object lives in the engine's stored manual-tab record.
        # (The first approve version read rec["page"] and 500'd on
        # every call; that bug must not be reintroduced here.)
        page = rec.get("page") or engine.get_manual_page(aid)
        if page is None:
            raise MuseGenerationError(
                "Could not get the manual chat tab page")
        try:
            page.send("Page.navigate", {"url": invite_link})
        except Exception as exc:  # noqa: BLE001
            failed.append({"surface": "invite", "title": invite_link,
                           "reason": f"could not open the invite link: {exc}"[:300]})
            return _finish(aid, label, invite_link, accepted, button,
                           verified, failed, tab_reused, data_dir, started)
        scan = _wait_for_accept(
            page, timeout=min(ACCEPT_WAIT, max(0.0, deadline - time.monotonic())),
            sleep=sleep)
        state = page_state(scan)
        if state["accept"] is None:
            if state["expired"]:
                reason = ("invite link expired or invalid — no Accept "
                          "button on the page")
            elif state["already"]:
                reason = "already connected — no Accept button on the page"
            else:
                reason = ("no Accept button appeared — the link may be "
                          "expired, already used, or already connected")
            failed.append({"surface": "invite", "title": invite_link,
                           "reason": reason})
            return _finish(aid, label, invite_link, accepted, button,
                           verified, failed, tab_reused, data_dir, started)
        # Click Accept (and, if a confirmation button appears, that too
        # — at most 2 rounds total). Decline / Not now are never clicked.
        for _ in range(MAX_CLICK_ROUNDS):
            label_clicked = find_accept_button(scan_page(page))
            if label_clicked is None:
                break
            if not click_element(page, _accept_expr((label_clicked,))):
                failed.append({"surface": "invite", "title": invite_link,
                               "reason": "could not click the Accept button"})
                break
            button = label_clicked
            sleep(CLICK_WAIT)
            scan = scan_page(page)
            if find_accept_button(scan) is None:
                break
        scan = scan_page(page)
        state = page_state(scan)
        if button is not None and state["accept"] is None:
            accepted = True
            # Positive confirmation: the page says connected, or the
            # pending request ("wants to connect") is no longer listed.
            verified = bool(state["connected"] or not state["wants"])
            audit_log(data_dir, {"event": "accepted", "account_id": aid,
                                 "account_label": label,
                                 "invite_fingerprint": _link_fingerprint(invite_link),
                                 "button": button, "verified": verified})
        elif button is not None:
            failed.append({"surface": "invite", "title": invite_link,
                           "reason": "Accept button still present after "
                                     f"{MAX_CLICK_ROUNDS} clicks"})
    finally:
        # Only close a tab this run opened. A reused tab belongs to
        # whoever opened it (Boss, another check) — closing it would
        # kill their open tab.
        if not tab_reused:
            try:
                engine.close_manual_chat(account_id=aid)
            except Exception:  # noqa: BLE001
                pass
    return _finish(aid, label, invite_link, accepted, button, verified,
                   failed, tab_reused, data_dir, started)


def _finish(aid, label, invite_link, accepted, button, verified, failed,
            tab_reused, data_dir, started) -> dict:
    audit_log(data_dir, {"event": "run", "account_id": aid,
                         "account_label": label,
                         "invite_fingerprint": _link_fingerprint(invite_link),
                         "accepted": accepted, "button": button,
                         "verified": verified, "failed": len(failed),
                         "duration_s": round(time.monotonic() - started, 1)})
    return {"account_id": aid, "account_label": label,
            "invite_link": invite_link, "accepted": accepted,
            "button": button, "verified": verified, "failed": failed,
            "tab_reused": tab_reused}
