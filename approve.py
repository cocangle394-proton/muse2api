"""Auto-approve pending muse.ai approvals for one account.

POST /admin/approve — Boss-approved design (2026-12-21):
  1. admin-key auth + resolve the account (id / label / short name before
     "@"; bad, disabled or cookie-less account -> 400, never a silent
     fallback to another account)
  2. GEN_LOCK slot + per-account lease (busy -> 409, the caller retries)
  3. open the account's manual tab (its own isolated BrowserContext;
     generation never touches it)
  4. chat approve FIRST (only when `thread` is given): open the thread,
     send the summon message, wait for the Muse's reply
  5. chat approve AGAIN for certainty: click any card that surfaced in
     the thread; if none surfaced, send the summon once more and wait
  6. home-panel pass: https://muse.ai/ -> "Needs review" -> Review ->
     wait ~8s -> click every card per the button priority, loop until
     clear (max 5 rounds)
  7. no "Needs review" item -> done; close the manual tab; return the
     result: {approved, remaining, failed}
  8. audit log (JSONL) with one line per clicked card

Button priority (Boss rule: Always allow is mandatory whenever it is
offered): Always allow -> Allow -> Allow for this task -> Allow once
-> Connect. Some cards (e.g. linking an external service) offer a
"Connect" button instead of an Allow one — "Connect to ..." variants
match by prefix — and it is clicked last.
The dropdown menu is read fresh for every card — its contents vary by
approval type (the Tailscale card's menu had exactly one item, "Always
allow"; the muse2api card's menu did not yield it on the first run), so
nothing about the menu is assumed. No dropdown, or no usable menu item,
falls back to the card's primary button. Deny is never clicked.

Chatting "approve" does NOT approve by itself — there is no such path
in the muse.ai web code. Chat only surfaces the cards; the approval
itself is always the button click.

`thread` accepts two forms (both normalized to a full URL):
  - a full link: https://muse.ai/thread/<uuid>
  - a bare id: <uuid>  (the part after /thread/)
A chat title (e.g. "I can't directly query http") is NOT a thread
identifier and is rejected with a 400. A thread that belongs to another
account does not load in this account's tab; that is caught and reported
in `failed`, never a crash.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import logging
import os
import re
import threading
import time
import urllib.parse

from engine import MuseGenerationError

log = logging.getLogger("muse2api")

DEFAULT_SUMMON = ("I approve all pending requests. Please show the approval "
                  "cards again in this chat so I can click Allow on each of them.")

# Boss rule: Always allow is mandatory whenever it is offered.
BUTTON_PRIORITY = ("Always allow", "Allow", "Allow for this task", "Allow once", "Connect")
_ALLOW_BUTTONS = frozenset(BUTTON_PRIORITY) | {"More allow options"}
_DENY_RE = re.compile(r"deny", re.I)

# Bounds for one approve call (the endpoint caps the whole run at 5 minutes).
APPROVE_TIMEOUT = 300.0
GEN_LOCK_TIMEOUT = 120.0
REVIEW_WAIT = 8.0       # approvals snapshot is slow when the account is busy;
                        # a 3s wait after Review was proven too short (21/12)
CLICK_WAIT = 3.0        # settle time after each click
MENU_WAIT = 1.5         # let the dropdown menu mount before reading it
MAX_PANEL_ROUNDS = 5
CHAT_REPLY_TIMEOUT = 120.0
CHAT_REPLY_TIMEOUT_2 = 60.0

AUDIT_FILENAME = "approval-audit.jsonl"
_AUDIT_LOCK = threading.Lock()

# ------------------------- thread normalization -------------------------

_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_THREAD_PATH_RE = re.compile(r"^/thread/([0-9a-fA-F-]{36})/?$")

_THREAD_HINT = ("expected a thread link (https://muse.ai/thread/<uuid>) or a "
                "bare thread id (<uuid>). A chat title is not a thread "
                "identifier — copy the link from the thread's address bar "
                "instead.")


def normalize_thread(value) -> str | None:
    """Normalize the `thread` parameter to a full muse.ai thread URL.

    Accepts a full link (https://muse.ai/thread/<uuid>) or a bare id
    (<uuid>). Returns None for an empty value (chat steps are skipped).
    Raises ValueError with a clear message for anything else — including
    a chat title, which is not an identifier.
    """
    if value is None:
        return None
    v = str(value).strip()
    if not v:
        return None
    if "://" in v or v.startswith(("muse.ai/", "www.muse.ai/")):
        url = v if "://" in v else "https://" + v
        parsed = urllib.parse.urlparse(url)
        if (parsed.hostname or "").lower() != "muse.ai":
            raise ValueError(
                f"Invalid thread URL {v!r}: only muse.ai thread links are "
                f"accepted ({_THREAD_HINT})")
        m = _THREAD_PATH_RE.match(parsed.path or "")
        if not m or not _UUID_RE.match(m.group(1)):
            raise ValueError(
                f"Invalid thread URL {v!r}: {_THREAD_HINT}")
        return f"https://muse.ai/thread/{m.group(1).lower()}"
    if _UUID_RE.match(v):
        return f"https://muse.ai/thread/{v.lower()}"
    raise ValueError(f"Invalid thread {v!r}: {_THREAD_HINT}")


# ------------------------- pure decision logic -------------------------

def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


def _label_match(item: str, label: str) -> bool:
    """Exact match, or the label followed by a suffix (a count, a
    shortcut hint, ...)."""
    return item == label or item.startswith(label + " ") or item.startswith(label + "(")


def pick_button(menu_items, primary):
    """Pick the best button to click on one approval card.

    `menu_items` is the dropdown's item list (already read from the
    live menu), `primary` the card's primary button text. Returns
    {"button", "source", "always"} or None when nothing safe can be
    clicked. Deny is never picked — deny-ish items are filtered out
    before the priority walk, and an unknown primary is only used when
    it is the card's own primary approve button (never a deny label).
    """
    items = [_norm(i) for i in (menu_items or [])]
    items = [i for i in items if i and not _DENY_RE.search(i)]
    for label in BUTTON_PRIORITY:
        for item in items:
            if _label_match(item, label):
                return {"button": item, "source": "menu",
                        "always": label == "Always allow"}
    p = _norm(primary)
    if p and not _DENY_RE.search(p):
        for label in BUTTON_PRIORITY:
            if _label_match(p, label):
                return {"button": p, "source": "primary",
                        "always": label == "Always allow"}
        # Unknown label, but it IS the card's primary approve button.
        return {"button": p, "source": "primary", "always": False}
    return None


def is_approvable(card: dict) -> bool:
    """A card with an allow or connect action. The collapsed "A task
    needs review" summary (only a Review button) is not approvable."""
    return any(_label_match(b, label)
               for b in (card.get("buttons") or [])
               for label in _ALLOW_BUTTONS)


def is_collapsed(card: dict) -> bool:
    btns = card.get("buttons") or []
    return btns == ["Review"] or "A task needs review" in (card.get("text") or "")


def card_title(card: dict) -> str:
    return card.get("label") or (card.get("text") or "")[:120]


# ------------------------- audit log -------------------------

def audit_log(data_dir, record: dict) -> None:
    """Append one JSON line to data/approval-audit.jsonl. Best effort:
    a logging failure must never fail the approve run."""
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
        log.warning("approval audit log failed: %s", exc)


# ------------------------- page driving (CDP) -------------------------
# Selectors proven live 2026-12-21 on acc blackwolf54. Clicks use REAL
# mouse events at the element's center (a synthetic el.click() failed
# once on another element, so it is not relied on). The /* APPROVE_* */
# markers let tests dispatch on the JS without a browser.

_SCAN_JS = r"""/* APPROVE_SCAN */(() => {
  const sec = document.querySelector('section[aria-label="Needs review"]');
  const out = {panel: !!sec, sectionText: sec ? sec.innerText.replace(/\s+/g, ' ').trim().slice(0, 500) : null, cards: []};
  for (const card of document.querySelectorAll('[data-testid="hatch-inline-approval-card"]')) {
    const txt = (card.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 300);
    const btns = [...card.querySelectorAll('button')].map(b => (b.innerText || b.getAttribute('aria-label') || '').trim()).filter(Boolean);
    out.cards.push({label: card.getAttribute('aria-label'), text: txt, buttons: btns});
  }
  return JSON.stringify(out);
})()"""

_MENU_JS = r"""/* APPROVE_MENU */(() => {
  const items = [];
  for (const el of document.querySelectorAll('[role="menu"] [role="menuitem"], [role="menu"] [role="menuitemradio"], [role="menu"] button')) {
    items.push((el.innerText || '').trim().replace(/\s+/g, ' ').slice(0, 80));
  }
  return JSON.stringify(items);
})()"""

# A button that can approve a card: an Allow label, the "More allow
# options" dropdown, or a "Connect" button (exact, or "Connect to ..."
# for a named service). Boss, 2026-12-22: many approval cards offer
# Connect instead of Allow.
_APPROVABLE_BTN_JS = ("""(b => { const t = (b.innerText||'').trim(); """
                      """return ['Allow','Allow for this task','Allow once','Always allow','More allow options'].includes(t) """
                      """|| t === 'Connect' || t.startsWith('Connect '); })""")
# Same, without the dropdown (the primary fallback must be a clickable
# approve/connect button, not the menu opener).
_CLICKABLE_BTN_JS = ("""(b => { const t = (b.innerText||'').trim(); """
                     """return ['Allow','Allow for this task','Allow once','Always allow'].includes(t) """
                     """|| t === 'Connect' || t.startsWith('Connect '); })""")

# First approval card with an allow/connect action (re-queried fresh
# every time; the DOM re-renders after each click, so no element handle
# is kept).
_CARD_JS = ("[...document.querySelectorAll('[data-testid=\"hatch-inline-approval-card\"]')]"
            ".find(c => [...c.querySelectorAll('button')].some(" + _APPROVABLE_BTN_JS + "))")

_PRIMARY_JS = (_CARD_JS + """.querySelector('button[data-hatch-approval-primary-action="true"]') || [...""" + _CARD_JS + """.querySelectorAll('button')].find(""" + _CLICKABLE_BTN_JS + """)""")

_REVIEW_JS = """[...document.querySelectorAll('[data-testid="hatch-inline-approval-card"] button')].find(b => (b.innerText||'').trim() === 'Review')"""


def _rect_js(find_expr: str) -> str:
    return ("/* APPROVE_RECT */(() => { const el = " + find_expr + ";"
            " if (!el) return null;"
            " el.scrollIntoView({block: 'center'});"
            " const r = el.getBoundingClientRect();"
            " return JSON.stringify({x: Math.round(r.x + r.width / 2),"
            " y: Math.round(r.y + r.height / 2)}); })()")


def _menu_item_expr(text: str) -> str:
    t = json.dumps(text)
    return ("[...document.querySelectorAll('[role=\"menu\"] [role=\"menuitem\"], "
            "[role=\"menu\"] [role=\"menuitemradio\"], [role=\"menu\"] button')]"
            ".find(e => { const t = (e.innerText||'').trim().replace(/\\s+/g,' ');"
            f" return t === {t} || t.startsWith({t} + ' ') || t.startsWith({t} + '('); }})")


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


def scan_approvals(page) -> dict:
    """Current approval state of the page: {"panel", "sectionText",
    "cards": [{"label", "text", "buttons"}]}. Unreadable -> empty."""
    try:
        raw = page.js(_SCAN_JS)
        if raw:
            return json.loads(raw)
    except Exception:  # noqa: BLE001
        pass
    return {"panel": False, "sectionText": None, "cards": []}


def click_card(page, card: dict, sleep=time.sleep):
    """Click the best button on one approval card (menu first, then the
    primary button). Returns the pick dict, or None when nothing safe
    could be clicked."""
    menu_items: list[str] = []
    if "More allow options" in (card.get("buttons") or []):
        if click_element(page, _CARD_JS + """.querySelector('button[aria-label="More allow options"]')"""):
            sleep(MENU_WAIT)
            try:
                raw = page.js(_MENU_JS)
                menu_items = json.loads(raw) if raw else []
            except Exception:  # noqa: BLE001
                menu_items = []
    primary = next((b for b in (card.get("buttons") or [])
                    if any(_label_match(b, label)
                           for label in BUTTON_PRIORITY)), None)
    pick = pick_button(menu_items, primary)
    if not pick:
        return None
    if pick["source"] == "menu":
        if click_element(page, _menu_item_expr(pick["button"])):
            return pick
        # The menu item missed (menu closed?) — fall back to primary.
        fallback = pick_button([], primary)
        if fallback and click_element(page, _PRIMARY_JS):
            return fallback
        return None
    if click_element(page, _PRIMARY_JS):
        return pick
    return None


def _click_visible_cards(page, surface, account_id, label, thread_url,
                         data_dir, approved, failed, sleep=time.sleep,
                         limit: int = 10) -> int:
    """Click approvable cards one at a time, re-scanning after each
    click — the DOM re-renders after a click, so no card handle is
    kept across clicks. Returns how many were clicked."""
    clicked = 0
    for _ in range(limit):
        card = next((c for c in (scan_approvals(page).get("cards") or [])
                     if is_approvable(c)), None)
        if card is None:
            break
        title = card_title(card)
        pick = click_card(page, card, sleep=sleep)
        if pick:
            entry = {"title": title, "button": pick["button"],
                     "always": pick["always"], "surface": surface}
            approved.append(entry)
            audit_log(data_dir, {"event": "approved", "account_id": account_id,
                                 "account_label": label, "thread": thread_url,
                                 **entry})
            clicked += 1
            sleep(CLICK_WAIT)
        else:
            failed.append({"surface": surface, "title": title,
                           "reason": "no allow button could be clicked"})
            break
    return clicked


# ------------------------- chat steps -------------------------

@contextmanager
def _using_page(engine, page):
    """Drive the manual tab with the engine's send/poll helpers (they
    work on engine.page, which is thread-local, so this is safe in the
    approve worker thread). Restores whatever page was there before."""
    prev = engine.page
    engine.page = page
    try:
        yield
    finally:
        engine.page = prev


def _wait_for_composer(page, timeout: float = 15.0, sleep=time.sleep) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if page.js("!!document.querySelector('textarea')"):
                return True
        except Exception:  # noqa: BLE001
            pass
        sleep(0.5)
    return False


def _wait_for_reply(engine, page, timeout: float, sleep=time.sleep) -> bool:
    """Wait for the assistant to answer in the thread, or for an
    approval card to surface. True when a card is visible, or new agent
    text appeared and stabilized."""
    _, baseline_txt, _ = engine._poll_chat()
    deadline = time.monotonic() + timeout
    last_txt, stable = baseline_txt, 0
    while time.monotonic() < deadline:
        sleep(0.5)
        try:
            engine._scroll_bottom()
        except Exception:  # noqa: BLE001
            pass
        _, cur, has_stop = engine._poll_chat()
        if any(is_approvable(c)
               for c in scan_approvals(page).get("cards") or []):
            return True
        if cur and cur != baseline_txt:
            if cur != last_txt:
                last_txt, stable = cur, 0
            else:
                stable += 1
                if not has_stop and stable >= 4:  # ~2s stable, reply ended
                    return True
                if has_stop and stable >= 120:  # ~60s stable while "generating"
                    return True
    return False


def _chat_pass(engine, page, account_id, label, thread_url, summon,
               data_dir, approved, failed, deadline, sleep=time.sleep):
    """Steps 4-5: chat approve, wait, chat approve again for certainty.
    Any failure is recorded in `failed` and never aborts the panel
    pass — in particular a thread that belongs to another account
    simply does not load in this account's tab."""
    try:
        page.send("Page.navigate", {"url": thread_url})
        sleep(4.0)
        if not _wait_for_composer(page, timeout=15.0, sleep=sleep):
            raise MuseGenerationError(
                "Thread did not load in this account's tab — it may belong "
                "to another account or no longer exist")
        with _using_page(engine, page):
            engine._send(summon)
            _wait_for_reply(engine, page,
                            timeout=min(CHAT_REPLY_TIMEOUT,
                                        max(0.0, deadline - time.monotonic())),
                            sleep=sleep)
        clicked = _click_visible_cards(page, "chat", account_id, label,
                                       thread_url, data_dir, approved, failed,
                                       sleep=sleep)
        if not clicked and time.monotonic() < deadline:
            # No card surfaced: say it once more, then look again.
            with _using_page(engine, page):
                engine._send(summon)
                _wait_for_reply(engine, page,
                                timeout=min(CHAT_REPLY_TIMEOUT_2,
                                            max(0.0, deadline - time.monotonic())),
                                sleep=sleep)
            _click_visible_cards(page, "chat", account_id, label, thread_url,
                                 data_dir, approved, failed, sleep=sleep)
    except Exception as exc:  # noqa: BLE001
        failed.append({"surface": "chat", "title": thread_url,
                       "reason": str(exc)[:300]})


# ------------------------- panel pass -------------------------

def _panel_pass(page, account_id, label, thread_url, data_dir, approved,
                failed, deadline, sleep=time.sleep) -> int:
    """Step 6: home "Needs review" panel. Returns how many approvable
    cards remain afterwards (0 when the panel ended clear)."""
    try:
        page.send("Page.navigate", {"url": "https://muse.ai/"})
    except Exception as exc:  # noqa: BLE001
        failed.append({"surface": "panel", "title": "",
                       "reason": f"could not open the home page: {exc}"[:300]})
        return 0
    sleep(3.0)
    scan = scan_approvals(page)
    if not scan.get("cards") and not scan.get("panel"):
        return 0
    for _ in range(MAX_PANEL_ROUNDS):
        if time.monotonic() >= deadline:
            failed.append({"surface": "panel", "title": "",
                           "reason": "approve timed out"})
            return len([c for c in (scan.get("cards") or [])
                        if is_approvable(c)])
        scan = scan_approvals(page)
        cards = scan.get("cards") or []
        if not cards:
            return 0
        if not any(is_approvable(c) for c in cards):
            # Only the collapsed summary is visible — expand it.
            if not click_element(page, _REVIEW_JS):
                return len([c for c in cards if is_approvable(c)])
            sleep(REVIEW_WAIT)
            scan = scan_approvals(page)
            if not any(is_approvable(c) for c in scan.get("cards") or []):
                # The snapshot can be slow when the account is busy.
                sleep(REVIEW_WAIT)
                scan = scan_approvals(page)
            if not any(is_approvable(c) for c in scan.get("cards") or []):
                return 0  # stale summary, nothing real pending
        clicked = _click_visible_cards(page, "panel", account_id, label,
                                       thread_url, data_dir, approved, failed,
                                       sleep=sleep)
        if clicked == 0:
            return len([c for c in (scan_approvals(page).get("cards") or [])
                        if is_approvable(c)])
        sleep(CLICK_WAIT)
    return len([c for c in (scan_approvals(page).get("cards") or [])
                if is_approvable(c)])


# ------------------------- orchestrator -------------------------

def run_auto_approve(engine, account: dict, thread_url=None, summon=None,
                     proxy=None, data_dir=None, timeout: float = APPROVE_TIMEOUT,
                     sleep=time.sleep) -> dict:
    """Run the full auto-approve flow for one account on its manual tab.

    `engine` is the app's MuseEngine; `account` the resolved account
    dict (the caller holds the GEN_LOCK slot and the account lease).
    Returns {"account_id", "account_label", "thread", "approved",
    "remaining", "failed", "tab_reused"}. Never raises for a missing
    card or a failed chat step — those land in `failed`; only a failure
    to open the manual tab itself propagates.
    """
    aid = account["id"]
    label = account.get("label") or aid
    summon = (summon or "").strip() or DEFAULT_SUMMON
    started = time.monotonic()
    deadline = started + max(30.0, float(timeout))
    approved: list[dict] = []
    failed: list[dict] = []
    remaining = 0
    tab_reused = False
    try:
        rec = engine.open_manual_chat(account.get("cookies") or {},
                                      account.get("cookies_exp"),
                                      account_id=aid, proxy=proxy)
        tab_reused = bool(rec.get("reused"))
        # open_manual_chat returns only a JSON-safe summary — the live
        # page object lives in the engine's stored manual-tab record.
        # (The first version read rec["page"] and 500'd on every call.)
        page = rec.get("page") or engine.get_manual_page(aid)
        if page is None:
            raise MuseGenerationError(
                "Could not get the manual chat tab page")
        if thread_url:
            _chat_pass(engine, page, aid, label, thread_url, summon,
                       data_dir, approved, failed, deadline, sleep=sleep)
        if time.monotonic() < deadline:
            remaining = _panel_pass(page, aid, label, thread_url, data_dir,
                                    approved, failed, deadline, sleep=sleep)
        else:
            failed.append({"surface": "panel", "title": "",
                           "reason": "approve timed out"})
    finally:
        # Only close a tab this run opened. A reused tab belongs to
        # whoever opened it (Boss, another check) — closing it would
        # kill their open tab.
        if not tab_reused:
            try:
                engine.close_manual_chat(account_id=aid)
            except Exception:  # noqa: BLE001
                pass
    audit_log(data_dir, {"event": "run", "account_id": aid,
                         "account_label": label, "thread": thread_url,
                         "approved": len(approved), "remaining": remaining,
                         "failed": len(failed),
                         "duration_s": round(time.monotonic() - started, 1)})
    return {"account_id": aid, "account_label": label, "thread": thread_url,
            "approved": approved, "remaining": remaining, "failed": failed,
            "tab_reused": tab_reused}
