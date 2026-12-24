"""Attach a Custom connector to one pool account.

POST /admin/connectors — Boss-approved design (2026-12-23/24), mirroring
POST /admin/connections and POST /admin/approve:
  1. admin-key auth + resolve the account (id / label / short name before
     "@"; bad, disabled or cookie-less account -> 400, never a silent
     fallback to another account)
  2. GEN_LOCK slot + per-account lease (busy -> 409, the caller retries)
  3. open the account's manual tab (its own isolated BrowserContext;
     generation never touches it)
  4. navigate to the service's fixed connect URL
     (https://muse.ai/connect/api-key?service=<service>&spec=<...>)
  5. wait up to ~30s for a visible, enabled "Continue" button, click it
     with a real mouse event
  6. wait for the API-key input, fill it with the `api_key` from the
     request body (React prototype setter first, Input.insertText
     fallback — the same trick engine._send uses for the chat box),
     then click "Add"; if a "Confirm" button appears instead, click
     that too (max 2 rounds total)
  7. verify: the page shows a connected state (or "already connected",
     which counts as attached); close the manual tab (only when this
     run opened it) and return the result
  8. audit log (JSONL) with one line per run — the api_key itself is
     NEVER written to the log, to any file, or to stdout. Only
     account_id, service, connector name, button clicked, verified
     and failed counts are logged. The scan never returns input values
     (only a `filled` boolean), and no exception text from the fill
     step is ever included in a failure reason, because the fill JS
     embeds the key.

Only "Continue", "Add" (and a second-round "Confirm") are ever clicked.
"Decline", "Cancel", "Remove" and "Disconnect" are never touched — the
button search matches only the allowed labels, so there is no path
that clicks them.

UNVERIFIED LIVE-PAGE DETAILS (2026-12-24 — the connect page has never
been driven live; Boss described the flow in words only, and the
specs below are from the two links he sent):
  - the "Continue" button label/selector ("Continue" is Boss's word;
    the code also matches a "Continue ..." prefix, e.g. "Continue to
    GitHub")
  - the API-key input selector (type / placeholder / aria-label /
    name — the code tries, in order: a password input mentioning
    "api", any password input, any input mentioning "api", any input
    mentioning "key", any visible text input)
  - the "Add" button label/selector ("Add" is Boss's word)
  - the connected-state sign after Add (the code accepts a "connected"
    / "already connected" marker, or the form disappearing)
  - whether the React prototype setter fills the field, or the
    Input.insertText fallback is the one that works
Live-test on acc8 (Muse6, pilot) before attaching to any other
account, and fix the selectors from what the live page actually shows.

`service` accepts "github" / "supabase", or the full connector names
"custom.muse-hub-github" / "custom.muse-hub-supabase". The connect
URLs are fixed per service (Boss, 2026-12-23); the `spec` query
parameter is base64 connector metadata (hosts, mode, token placement)
and contains no secret, so it is safe to keep in code.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time

from engine import MuseGenerationError

log = logging.getLogger("muse2api")

# Fixed connect URLs, one per service (Boss, 2026-12-23). The spec is
# base64 connector metadata — hosts, mode, token placement — no secret.
SERVICES = {
    "github": {
        "name": "custom.muse-hub-github",
        "url": ("https://muse.ai/connect/api-key?service=muse-hub-github"
                "&spec=eyJjb25uZWN0b3IiOnsiaG9zdHMiOlsicmF3LmdpdGh1YnVzZXJjb250ZW50LmNvbSIsImFwaS5naXRodWIuY29tIl0sIm1vZGUiOiJhcGlfa2V5IiwibmFtZSI6ImN1c3RvbS5tdXNlLWh1Yi1naXRodWIiLCJ0b2tlbl9wcm94eSI6W3siZmllbGQiOiJhY2Nlc3NfdG9rZW4iLCJwbGFjZW1lbnQiOiJiZWFyZXJfaGVhZGVyIn1dfSwidmVyc2lvbiI6Mn0"),
    },
    "supabase": {
        "name": "custom.muse-hub-supabase",
        "url": ("https://muse.ai/connect/api-key?service=muse-hub-supabase"
                "&spec=eyJjb25uZWN0b3IiOnsiaG9zdHMiOlsiYnh2bmNiZmZsZmVjbW14Y2tsc3Auc3VwYWJhc2UuY28iXSwibW9kZSI6ImFwaV9rZXkiLCJuYW1lIjoiY3VzdG9tLm11c2UtaHViLXN1cGFiYXNlIiwidG9rZW5fcHJveHkiOlt7ImZpZWxkIjoiYWNjZXNzX3Rva2VuIiwicGxhY2VtZW50Ijp7ImN1c3RvbV9oZWFkZXIiOiJhcGlrZXkifX1dfSwidmVyc2lvbiI6Mn0"),
    },
}

# Only these button labels are ever clicked.
CONTINUE_LABELS = ("Continue",)
ADD_LABELS = ("Add", "Confirm")
# Labels that must never be clicked (defensive: the search only ever
# looks for CONTINUE_LABELS / ADD_LABELS, so these cannot be picked by
# construction).
_FORBIDDEN_RE = re.compile(r"decline|deny|cancel|remove|disconnect", re.I)

# Bounds for one connectors call (the endpoint caps the whole run at
# 5 minutes, like approve and connections).
CONNECT_TIMEOUT = 300.0
GEN_LOCK_TIMEOUT = 120.0
CONTINUE_WAIT = 30.0    # the connect page loads slowly
INPUT_WAIT = 30.0       # the form renders after Continue is clicked
POLL_INTERVAL = 1.0     # re-scan for the button / input this often
CLICK_WAIT = 5.0        # settle time after each click
MAX_CLICK_ROUNDS = 2

AUDIT_FILENAME = "connector-audit.jsonl"
_AUDIT_LOCK = threading.Lock()

# ------------------------- service / api_key validation -------------------------

_SERVICE_HINT = ("expected a service: 'github' or 'supabase' "
                 "(or the full connector name 'custom.muse-hub-github' / "
                 "'custom.muse-hub-supabase').")


def normalize_service(value) -> str:
    """Normalize the `service` parameter to its short key ("github" or
    "supabase"). Accepts the short name or the full connector name,
    case-insensitive. Raises ValueError for anything else."""
    if value is None:
        raise ValueError(f"Missing service: {_SERVICE_HINT}")
    v = str(value).strip().lower()
    if not v:
        raise ValueError(f"Empty service: {_SERVICE_HINT}")
    if v in SERVICES:
        return v
    for key, info in SERVICES.items():
        if v == info["name"].lower():
            return key
    raise ValueError(f"Unknown service {value!r}: {_SERVICE_HINT}")


def validate_api_key(value) -> str:
    """Validate the `api_key` parameter. Returns the stripped key.
    Raises ValueError for a missing or empty value. No format is
    enforced — both services' keys are opaque to this endpoint."""
    if value is None:
        raise ValueError("Missing API key: expected a non-empty 'api_key'.")
    v = str(value).strip()
    if not v:
        raise ValueError("Empty API key: expected a non-empty 'api_key'.")
    return v


# ------------------------- pure decision logic -------------------------

def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


def _label_match(item: str, label: str) -> bool:
    """Exact match, or the label followed by a suffix (a count, a
    destination, ...)."""
    return item == label or item.startswith(label + " ") or item.startswith(label + "(")


def find_button(scan: dict, labels) -> str | None:
    """The first visible, enabled button whose text matches one of
    `labels`. Returns its text, or None. Decline/Cancel/Remove can
    never be returned: they are not in `labels`."""
    for btn in scan.get("buttons") or []:
        text = _norm(btn.get("text") or "")
        if (btn.get("visible") and not btn.get("disabled")
                and any(_label_match(text, label) for label in labels)
                and not _FORBIDDEN_RE.search(text)):
            return text
    return None


def _input_attrs_match(inp: dict, needle: str) -> bool:
    hay = " ".join([inp.get("name") or "", inp.get("id") or "",
                    inp.get("placeholder") or "", inp.get("aria") or ""]).lower()
    return needle in hay


def find_api_key_input(scan: dict) -> dict | None:
    """The API-key input on the scanned page, or None.

    UNVERIFIED fallback order (the live field's attributes are unknown
    until the page is driven live): a password input mentioning "api",
    any password input, any input mentioning "api", any input
    mentioning "key", any visible text input. Only visible, enabled
    inputs are considered. The scan never carries input values — only
    a `filled` boolean — so no key material passes through here.
    """
    inputs = [i for i in (scan.get("inputs") or [])
              if i.get("visible") and not i.get("disabled")]
    if not inputs:
        return None
    for pred in (
            lambda i: i.get("type") == "password" and _input_attrs_match(i, "api"),
            lambda i: i.get("type") == "password",
            lambda i: _input_attrs_match(i, "api"),
            lambda i: _input_attrs_match(i, "key"),
            lambda i: i.get("type") == "text",
    ):
        hit = next((i for i in inputs if pred(i)), None)
        if hit is not None:
            return hit
    return None


def page_state(scan: dict) -> dict:
    """Classify a scanned page: Continue / Add present, API-key input
    present, connected / already / error markers."""
    markers = scan.get("markers") or {}
    return {
        "continue": find_button(scan, CONTINUE_LABELS),
        "add": find_button(scan, ADD_LABELS),
        "input": find_api_key_input(scan),
        "connected": bool(markers.get("connected")),
        "already": bool(markers.get("already")),
        "error": bool(markers.get("error")),
    }


# ------------------------- audit log -------------------------

def audit_log(data_dir, record: dict) -> None:
    """Append one JSON line to data/connector-audit.jsonl. Best effort:
    a logging failure must never fail the connectors run. The api_key
    is NEVER logged — the record carries only account_id, service,
    connector name, button clicked, verified and failed counts."""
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
        log.warning("connector audit log failed: %s", exc)


# ------------------------- page driving (CDP) -------------------------
# UNVERIFIED selectors (2026-12-24): the connect page has never been
# driven live. Matching is by visible text first, with common-selector
# fallbacks for the input. Clicks use REAL mouse events at the
# element's center (a synthetic el.click() failed once on another
# element, so it is not relied on). The /* CONNECTOR_* */ markers let
# tests dispatch on the JS without a browser.

_SCAN_JS = r"""/* CONNECTOR_SCAN */(() => {
  const btns = [];
  for (const b of document.querySelectorAll('button')) {
    const t = (b.innerText || b.getAttribute('aria-label') || '').trim().replace(/\s+/g, ' ');
    const r = b.getBoundingClientRect();
    btns.push({text: t, disabled: !!b.disabled,
               visible: !!((r.width || r.height) || (b.offsetWidth || b.offsetHeight)) && !b.disabled});
  }
  const inputs = [];
  for (const el of document.querySelectorAll('input')) {
    const r = el.getBoundingClientRect();
    inputs.push({type: (el.type || '').toLowerCase(),
                 name: el.getAttribute('name') || '',
                 id: el.getAttribute('id') || '',
                 placeholder: el.getAttribute('placeholder') || '',
                 aria: el.getAttribute('aria-label') || '',
                 filled: !!(el.value || '').length,
                 visible: !!((r.width || r.height) || (el.offsetWidth || el.offsetHeight)) && !el.disabled});
  }
  const txt = (document.body ? document.body.innerText : '').replace(/\s+/g, ' ').trim();
  const low = txt.toLowerCase();
  return JSON.stringify({
    title: document.title || '',
    text: txt.slice(0, 800),
    buttons: btns.filter(b => b.text),
    inputs: inputs,
    markers: {
      connected: low.includes('connected') && !low.includes('not connected') && !low.includes('disconnected'),
      already: low.includes('already connected') || low.includes('already added'),
      error: low.includes('invalid') || low.includes('incorrect') || low.includes('failed')
    }
  });
})()"""

# The API-key input in the live DOM, same fallback order as
# find_api_key_input. UNVERIFIED — fix from the live page if wrong.
_API_KEY_INPUT_JS = ("""(function(){ const inputs = [...document.querySelectorAll('input')].filter(el => {"""
                      """ const r = el.getBoundingClientRect(); return !el.disabled && (r.width || r.height); });"""
                      """ const has = (el, s) => ((el.getAttribute('name')||'') + ' ' + (el.getAttribute('id')||'') + ' ' + (el.getAttribute('placeholder')||'') + ' ' + (el.getAttribute('aria-label')||'')).toLowerCase().includes(s);"""
                      """ return inputs.find(el => el.type === 'password' && has(el, 'api'))"""
                      """ || inputs.find(el => el.type === 'password')"""
                      """ || inputs.find(el => has(el, 'api'))"""
                      """ || inputs.find(el => has(el, 'key'))"""
                      """ || inputs.find(el => el.type === 'text') || null; })()""")


def _button_expr(labels) -> str:
    """JS expression finding a visible, enabled button whose text
    matches one of `labels`. Returns the element, or null."""
    want = json.dumps(list(labels))
    return ("[...document.querySelectorAll('button')].find(b => {"
            " const t = (b.innerText || '').trim().replace(/\\s+/g, ' ');"
            f" if (!{want}.some(l => t === l || t.startsWith(l + ' ') || t.startsWith(l + '('))) return false;"
            " const r = b.getBoundingClientRect();"
            " return !b.disabled && (r.width || r.height); })")


def _fill_js(api_key: str) -> str:
    """JS that fills the API-key field via the native input setter
    (React-controlled inputs ignore a plain el.value assignment — the
    same trick engine._send uses for the chat box). Returns JSON
    true/false — never the value. The key is embedded in the JS string
    itself, so callers must never log this expression or any exception
    raised by it. UNVERIFIED: the field selector and the setter
    approach on the live connect page."""
    return ("/* CONNECTOR_FILL */(() => { const el = " + _API_KEY_INPUT_JS + ";"
            " if (!el) return JSON.stringify(false);"
            " el.focus();"
            " const s = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;"
            f" s.call(el, {json.dumps(api_key)});"
            " el.dispatchEvent(new Event('input', {bubbles: true}));"
            " el.dispatchEvent(new Event('change', {bubbles: true}));"
            " return JSON.stringify(!!(el.value || '').length); })()")


def _rect_js(find_expr: str) -> str:
    return ("/* CONNECTOR_RECT */(() => { const el = " + find_expr + ";"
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
    "inputs", "markers"}. Unreadable -> empty. Input values are never
    returned — only a `filled` boolean per input."""
    try:
        raw = page.js(_SCAN_JS)
        if raw:
            return json.loads(raw)
    except Exception:  # noqa: BLE001
        pass
    return {"title": "", "text": "", "buttons": [], "inputs": [],
            "markers": {}}


def fill_api_key(page, api_key: str) -> bool:
    """Fill the API-key field. Primary: the React prototype setter.
    Fallback: click the field and Input.insertText. Returns True when
    the field holds a value afterwards. The key itself is never
    returned, logged or included in any error — a failure is a plain
    boolean, and no exception text from the fill JS is ever surfaced
    (the JS embeds the key)."""
    try:
        raw = page.js(_fill_js(api_key))
        if raw:
            try:
                if json.loads(raw) is True:
                    return True
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        pass
    # Fallback: real click into the field, then type.
    try:
        if not click_element(page, _API_KEY_INPUT_JS):
            return False
        page.send("Input.insertText", {"text": api_key})
    except Exception:  # noqa: BLE001
        return False
    inp = find_api_key_input(scan_page(page))
    return bool(inp and inp.get("filled"))


def _wait_for_button(page, labels, timeout: float, sleep=time.sleep) -> dict:
    """Poll until a visible, enabled button matching `labels` appears
    or the timeout expires. Returns the last scan."""
    deadline = time.monotonic() + timeout
    scan = scan_page(page)
    while find_button(scan, labels) is None and time.monotonic() < deadline:
        sleep(POLL_INTERVAL)
        scan = scan_page(page)
    return scan


def _wait_for_input(page, timeout: float, sleep=time.sleep) -> dict:
    """Poll until an API-key input appears or the timeout expires.
    Returns the last scan."""
    deadline = time.monotonic() + timeout
    scan = scan_page(page)
    while find_api_key_input(scan) is None and time.monotonic() < deadline:
        sleep(POLL_INTERVAL)
        scan = scan_page(page)
    return scan


# ------------------------- orchestrator -------------------------

def run_attach_connector(engine, account: dict, service: str, api_key: str,
                         proxy=None, data_dir=None,
                         timeout: float = CONNECT_TIMEOUT,
                         sleep=time.sleep) -> dict:
    """Run the full attach-connector flow for one account on its manual
    tab.

    `engine` is the app's MuseEngine; `account` the resolved account
    dict (the caller holds the GEN_LOCK slot and the account lease);
    `service` the normalized short key ("github" / "supabase");
    `api_key` the key to fill in (memory-only: never logged, never
    returned, never included in a failure reason). Returns
    {"account_id", "account_label", "service", "connector",
    "attached", "button", "buttons", "verified", "already", "failed",
    "tab_reused"}. Never raises for a missing Continue button, a
    missing input, or a failed click — those land in `failed`; only a
    failure to open the manual tab itself propagates.
    """
    if service not in SERVICES:
        raise ValueError(f"Unknown service {service!r}: {_SERVICE_HINT}")
    info = SERVICES[service]
    connector_name = info["name"]
    url = info["url"]
    aid = account["id"]
    label = account.get("label") or aid
    started = time.monotonic()
    deadline = started + max(30.0, float(timeout))
    failed: list[dict] = []
    attached = False
    verified = False
    already = False
    button = None
    buttons: list[str] = []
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
            page.send("Page.navigate", {"url": url})
        except Exception as exc:  # noqa: BLE001
            failed.append({"surface": "connect", "title": connector_name,
                           "reason": f"could not open the connect page: {exc}"[:300]})
            return _finish(aid, label, service, connector_name, attached,
                           button, buttons, verified, already, failed,
                           tab_reused, data_dir, started)
        scan = _wait_for_button(
            page, CONTINUE_LABELS,
            timeout=min(CONTINUE_WAIT, max(0.0, deadline - time.monotonic())),
            sleep=sleep)
        state = page_state(scan)
        if state["continue"] is None:
            if state["already"] or state["connected"]:
                # Idempotent: the connector is already attached to this
                # account — nothing to click, and that is a success.
                attached = True
                verified = True
                already = bool(state["already"])
                audit_log(data_dir, {"event": "attached", "account_id": aid,
                                     "account_label": label,
                                     "service": service,
                                     "connector": connector_name,
                                     "button": None, "verified": True,
                                     "already": already})
                return _finish(aid, label, service, connector_name,
                               attached, button, buttons, verified, already,
                               failed, tab_reused, data_dir, started)
            if state["error"]:
                reason = ("the connect page shows an error and no "
                          "Continue button")
            else:
                reason = ("no Continue button appeared — the page may not "
                          "have loaded, or the connector may already be "
                          "attached")
            failed.append({"surface": "connect", "title": connector_name,
                           "reason": reason})
            return _finish(aid, label, service, connector_name, attached,
                           button, buttons, verified, already, failed,
                           tab_reused, data_dir, started)
        # Click Continue. Only Continue / Add / Confirm are ever
        # clicked — Decline / Cancel / Remove cannot be picked.
        if not click_element(page, _button_expr(CONTINUE_LABELS)):
            failed.append({"surface": "connect", "title": connector_name,
                           "reason": "could not click the Continue button"})
            return _finish(aid, label, service, connector_name, attached,
                           button, buttons, verified, already, failed,
                           tab_reused, data_dir, started)
        button = state["continue"]
        buttons.append(button)
        sleep(CLICK_WAIT)
        scan = _wait_for_input(
            page, timeout=min(INPUT_WAIT, max(0.0, deadline - time.monotonic())),
            sleep=sleep)
        if find_api_key_input(scan) is None:
            failed.append({"surface": "connect", "title": connector_name,
                           "reason": "no API key field appeared after "
                                     "Continue"})
            return _finish(aid, label, service, connector_name, attached,
                           button, buttons, verified, already, failed,
                           tab_reused, data_dir, started)
        if not fill_api_key(page, api_key):
            failed.append({"surface": "connect", "title": connector_name,
                           "reason": "could not enter the API key"})
            return _finish(aid, label, service, connector_name, attached,
                           button, buttons, verified, already, failed,
                           tab_reused, data_dir, started)
        # Click Add (and, if a confirmation button appears, that too —
        # at most 2 rounds total). Attached requires an Add/Confirm
        # click — a missing Add button is a failure, never a success.
        add_clicked = False
        add_click_failed = False
        for _ in range(MAX_CLICK_ROUNDS):
            label_clicked = find_button(scan_page(page), ADD_LABELS)
            if label_clicked is None:
                break
            if not click_element(page, _button_expr((label_clicked,))):
                add_click_failed = True
                failed.append({"surface": "connect", "title": connector_name,
                               "reason": "could not click the Add button"})
                break
            button = label_clicked
            buttons.append(button)
            add_clicked = True
            sleep(CLICK_WAIT)
            scan = scan_page(page)
            if find_button(scan, ADD_LABELS) is None:
                break
        scan = scan_page(page)
        state = page_state(scan)
        if add_clicked and state["add"] is None:
            attached = True
            already = bool(state["already"])
            # Positive confirmation: the page says connected, or the
            # form has gone (the input is no longer visible) on a page
            # that still reads. An empty/unreadable scan does not
            # count as verified.
            form_gone = not any(i.get("visible")
                                for i in (scan.get("inputs") or []))
            has_text = bool((scan.get("text") or "").strip())
            verified = bool(state["connected"] or state["already"]
                            or (form_gone and has_text))
            audit_log(data_dir, {"event": "attached", "account_id": aid,
                                 "account_label": label,
                                 "service": service,
                                 "connector": connector_name,
                                 "button": button, "verified": verified,
                                 "already": already})
        elif add_clicked:
            failed.append({"surface": "connect", "title": connector_name,
                           "reason": "Add button still present after "
                                     f"{MAX_CLICK_ROUNDS} clicks"})
        elif not add_click_failed:
            failed.append({"surface": "connect", "title": connector_name,
                           "reason": "no Add button appeared after the API "
                                     "key was entered"})
    finally:
        # Only close a tab this run opened. A reused tab belongs to
        # whoever opened it (Boss, another check) — closing it would
        # kill their open tab.
        if not tab_reused:
            try:
                engine.close_manual_chat(account_id=aid)
            except Exception:  # noqa: BLE001
                pass
    return _finish(aid, label, service, connector_name, attached, button,
                   buttons, verified, already, failed, tab_reused, data_dir,
                   started)


def _finish(aid, label, service, connector_name, attached, button, buttons,
            verified, already, failed, tab_reused, data_dir, started) -> dict:
    audit_log(data_dir, {"event": "run", "account_id": aid,
                         "account_label": label, "service": service,
                         "connector": connector_name, "attached": attached,
                         "button": button, "verified": verified,
                         "already": already, "failed": len(failed),
                         "duration_s": round(time.monotonic() - started, 1)})
    return {"account_id": aid, "account_label": label, "service": service,
            "connector": connector_name, "attached": attached,
            "button": button, "buttons": buttons, "verified": verified,
            "already": already, "failed": failed, "tab_reused": tab_reused}
