"""Log in to muse.ai in headless Chromium and refresh an account's
cookies. Used by POST /admin/accounts/{aid}/login.

Flow (Meta Account sign-in; the identifier-first -> verification-code
shape was verified live on 2026-12-02, the password step never appears
for this flow): muse.ai asks for an identifier ("Mobile number or email
address") + Continue, then usually a verification code (SMS/email),
sometimes a password. The driver fills whatever step appears instead
of assuming a single email+password form, and never hangs on a step it
cannot complete: a code / captcha step returns a clear error naming the
step.

Two-step OTP shape (this is the important part): step 1 drives the
browser to the code step and STOPS there, keeping the page and its
isolated browser context alive in a LoginSession; step 2 fills the code
into the SAME page, so the code the user received stays valid. Closing
the page between the steps destroys the login attempt and muse.ai
treats the next attempt as a new login (new code sent, old code
rejected) — that was the bug in the first version, which closed the
page in a finally and retried the code in a fresh browser.

The password / code are only ever held in memory for the duration of
the attempt: never written to disk, never logged, never returned in any
response. The login runs in a disposable isolated browser context, so
it never touches the generation browser's cookies.
"""
from __future__ import annotations

import json
import logging
import re
import shutil
import time

from engine import MuseAuthError, MuseGenerationError, MuseProxyError
from proxy import ensure_proxy_reachable

log = logging.getLogger(__name__)

LOGIN_URL = "https://muse.ai/"
CHAT_URL = "https://muse.ai/thread/new"

# Overall budget for one drive of the login flow (identifier -> code /
# password -> chat). Reset on every advance() call, so the user taking
# minutes to fetch the code does not eat the budget.
LOGIN_TIMEOUT = 150.0
_STEP_POLL = 1.0
# After a code is submitted, the code step may linger briefly while the
# page transitions; wait this long before concluding the code did not
# advance the flow (the caller may then ask for another code).
_CODE_GRACE = 10.0
# A filled field whose page has not advanced for this long gets its
# Continue/Verify button clicked again — the first click may have raced
# a page reload. (The reload-wipe case is handled by the value checks
# below; this covers a click that simply did not register.)
_STUCK_VALUE_RECLICK_AFTER = 15.0
# After Continue is clicked for the identifier, do not re-fill an empty
# identifier field for this long: the code step usually appears within
# a few seconds, and re-submitting the identifier in that window would
# send a SECOND code and invalidate the one the user is about to
# receive. If the code step never appears, the field is re-filled
# after the grace (the click simply did not register).
_IDENTIFIER_REFILL_GRACE = 5.0


# ---------------- Page probes (all return plain JSON-able values) ----------------
_STATE_JS = r"""(() => {
  const vis = e => e && e.getClientRects().length > 0
    && getComputedStyle(e).visibility !== 'hidden' && !e.disabled;
  const hasChat = !!document.querySelector('textarea');
  const text = (document.body ? document.body.innerText : '').slice(0, 4000);
  const lower = text.toLowerCase();
  const findInput = sels => {
    for (const s of sels) {
      const el = [...document.querySelectorAll(s)].find(vis);
      if (el) return true;
    }
    return false;
  };
  const code = findInput([
    'input[autocomplete="one-time-code"]',
    'input[inputmode="numeric"]',
    'input[inputmode="decimal"]',
    'input[name*="code" i]',
    'input[id*="code" i]',
    'input[id*="otp" i]',
    'input[name*="otp" i]',
    'input[placeholder*="code" i]',
    'input[placeholder*="verification" i]'
  ]);
  const password = findInput(['input[type="password"]']);
  const identifier = findInput([
    'input[type="email"]',
    'input[name="email"]',
    'input[autocomplete="username"]',
    'input[inputmode="email"]',
    'input[type="tel"]',
    'input[name*="phone" i]',
    'input[placeholder*="email" i]',
    'input[placeholder*="mobile number or email" i]',
    'input[type="text"]'
  ]);
  const captcha = /captcha|verify you are human|i'm not a robot|are you a robot|human verification/.test(lower)
    || !!document.querySelector('iframe[src*="captcha" i], iframe[src*="recaptcha" i], iframe[src*="hcaptcha" i]');
  const rejected = /incorrect|wrong password|invalid (email|password|code)|not recognized|try again|account (not found|doesn't exist)|couldn't log you in|login failed|sign-in failed|too many attempts/.test(lower);
  return JSON.stringify({url: location.href, hasChat, code, password,
                         identifier, captcha, rejected});
})()"""


def _state(page) -> dict:
    try:
        return json.loads(page.js(_STATE_JS) or "{}")
    except Exception:
        return {}


def _set_value_js(finder_js: str, value: str) -> str:
    """JS that sets an input's value the React way (native setter + input
    event). The value is JSON-encoded into the expression; callers must
    never log the expression."""
    return ("(function(){var el=(%s);if(!el)return false;"
            "var setter=Object.getOwnPropertyDescriptor("
            "window.HTMLInputElement.prototype,'value').set;"
            "setter.call(el,%s);"
            "el.dispatchEvent(new Event('input',{bubbles:true}));"
            "el.dispatchEvent(new Event('change',{bubbles:true}));"
            "return true;})()") % (finder_js, json.dumps(value))


_IDENTIFIER_FINDER = """(() => {
  const vis = e => e && e.getClientRects().length > 0
    && getComputedStyle(e).visibility !== 'hidden' && !e.disabled;
  const sels = ['input[type="email"]','input[name="email"]',
    'input[autocomplete="username"]','input[inputmode="email"]',
    'input[type="tel"]','input[name*="phone" i]',
    'input[placeholder*="email" i]',
    'input[placeholder*="mobile number or email" i]',
    'input[type="text"]'];
  for (const s of sels) {
    const el = [...document.querySelectorAll(s)].find(vis);
    if (el) return el;
  }
  return null;
})()"""

_PASSWORD_FINDER = """(() => {
  const vis = e => e && e.getClientRects().length > 0
    && getComputedStyle(e).visibility !== 'hidden' && !e.disabled;
  return [...document.querySelectorAll('input[type="password"]')].find(vis) || null;
})()"""

_CODE_FILL_JS = """(function(){
  const vis = e => e && e.getClientRects().length > 0
    && getComputedStyle(e).visibility !== 'hidden' && !e.disabled;
  const single = [...document.querySelectorAll('input[autocomplete="one-time-code"],input[inputmode="numeric"],input[inputmode="decimal"],input[name*="code" i],input[id*="code" i],input[id*="otp" i],input[name*="otp" i]')].find(vis);
  const setter = Object.getOwnPropertyDescriptor(
    window.HTMLInputElement.prototype, 'value').set;
  const fill = (el, v) => { setter.call(el, v);
    el.dispatchEvent(new Event('input', {bubbles: true}));
    el.dispatchEvent(new Event('change', {bubbles: true})); };
  if (single) { fill(single, %s); return true; }
  const boxes = [...document.querySelectorAll('input')].filter(e =>
    vis(e) && ((e.getAttribute('maxlength') === '1') || (e.inputMode === 'numeric'))
    && e.type !== 'password' && e.type !== 'email');
  const code = %s;
  if (boxes.length >= code.length && boxes.length <= 8) {
    boxes.slice(0, code.length).forEach((el, i) => fill(el, code[i]));
    return true;
  }
  return false;
})()"""

_CODE_VALUE_JS = """(function(){
  const vis = e => e && e.getClientRects().length > 0
    && getComputedStyle(e).visibility !== 'hidden' && !e.disabled;
  const single = [...document.querySelectorAll('input[autocomplete="one-time-code"],input[inputmode="numeric"],input[inputmode="decimal"],input[name*="code" i],input[id*="code" i],input[id*="otp" i],input[name*="otp" i]')].find(vis);
  if (single) return single.value ? single.value : '';
  const boxes = [...document.querySelectorAll('input')].filter(e =>
    vis(e) && ((e.getAttribute('maxlength') === '1') || (e.inputMode === 'numeric'))
    && e.type !== 'password' && e.type !== 'email');
  return boxes.map(e => e.value ? e.value : '').join('');
})()"""


_CLICK_JS = """(function(){
  const vis = e => e && e.getClientRects().length > 0
    && getComputedStyle(e).visibility !== 'hidden' && !e.disabled;
  const labels = ['continue', 'next', 'sign in', 'log in', 'verify', 'submit', 'confirm'];
  const btns = [...document.querySelectorAll('button,[role="button"],input[type="submit"]')].filter(vis);
  for (const label of labels) {
    const b = btns.find(e => (e.textContent || e.value || '').trim().toLowerCase() === label);
    if (b) { b.click(); return true; }
  }
  const submit = btns.find(e => (e.getAttribute('type') || '') === 'submit');
  if (submit) { submit.click(); return true; }
  const form = document.querySelector('form');
  if (form) { form.requestSubmit ? form.requestSubmit() : form.submit(); return true; }
  return false;
})()"""


def _read_all_cookies(page) -> dict:
    """All cookies in this isolated context, restricted to muse.ai domains
    (Network.getAllCookies, so httpOnly cookies are included)."""
    try:
        msg = page.send("Network.getAllCookies", timeout=20)
    except Exception:
        return {"cookies": {}, "cookies_exp": {}}
    cookies, exps = {}, {}
    for c in (msg.get("result", {}).get("cookies") or []):
        domain = (c.get("domain") or "").lstrip(".")
        if not (domain == "muse.ai" or domain.endswith(".muse.ai")):
            continue
        name = c.get("name")
        if not name or not c.get("value"):
            continue
        cookies[name] = c["value"]
        try:
            exp = int(float(c.get("expires", -1)))
        except (TypeError, ValueError):
            exp = -1
        if exp > 0:
            exps[name] = exp
    return {"cookies": cookies, "cookies_exp": exps}


# ---------------- Driver ----------------
class LoginSession:
    """One headless-Chromium muse.ai login, kept open between the
    identifier step and the verification-code step.

    The session owns its page / browser context / proxy relay handles
    explicitly — NOT via the engine's thread-local page — so it survives
    across request threads (step 1 and step 2 run on different worker
    threads). Call close() on success, failure, expiry, or cancel; it
    is idempotent and never raises.
    """

    def __init__(self, engine, email, password=None, proxy=None,
                 fallback_proxy=None):
        self.engine = engine
        self.email = email
        self.password = password
        self.page = None
        self._context_id = None
        self._relay = None
        self._download_dir = None
        self._forwarder_closer = lambda: None  # noqa: E731
        self._closed = False
        self._started = False
        # When a filled field was last seen holding a value without the
        # page advancing (for the stuck-click re-click); None = not seen.
        self._identifier_seen_at = None
        self._password_seen_at = None
        self._code_submitted_at = None
        # When Continue was last clicked for the identifier; an empty
        # identifier field is not re-filled within
        # _IDENTIFIER_REFILL_GRACE of this, so a reload right after
        # Continue cannot trigger a second code send.
        self._identifier_clicked_at = None
        if proxy:
            proxy_dict = dict(proxy)
        elif fallback_proxy:
            proxy_dict = {"server": fallback_proxy}
        else:
            proxy_dict = None
        closer = lambda: None  # noqa: E731
        if proxy_dict:
            try:
                proxy_dict, closer = ensure_proxy_reachable(proxy_dict)
            except OSError as exc:
                raise MuseProxyError(str(exc)) from exc
        self._forwarder_closer = closer
        try:
            engine.start()
            page = engine._open_page(proxy=proxy_dict) if proxy_dict else engine._open_page()
        except Exception:
            try:
                closer()
            except Exception:
                pass
            raise
        self.page = page
        # The engine keeps the page / context / proxy relay in
        # thread-local storage belonging to this worker thread. The
        # session must outlive the thread, so take the handles over here
        # and clear the thread-locals — otherwise a later generation task
        # on this thread could reuse or close this login's page.
        local = engine._ensure_local()
        self._relay = getattr(local, "proxy_relay", None)
        local.proxy_relay = None
        self._download_dir = getattr(local, "download_dir", None)
        local.download_dir = None
        self._context_id = engine.current_context_id
        engine.current_context_id = None
        local.proxy_config = None

    def _field_value(self, finder_js: str) -> str:
        """Current value of the input found by finder_js ("" when the
        field is absent or empty). A JS error returns a dict, not a
        string — treat anything that is not a string as empty, so a
        failed probe can never masquerade as a filled field."""
        try:
            v = self.page.js(
                "(function(){var el=(%s);return el ? el.value : '';})()" % finder_js)
        except Exception:
            return ""
        return v if isinstance(v, str) else ""

    def _code_value(self) -> str:
        """Current value of the verification-code field (single input
        or joined one-digit boxes); "" when absent or empty. A JS error
        returns a dict, not a string — treat anything that is not a
        string as empty, so a failed probe can never masquerade as the
        code already being filled."""
        try:
            v = self.page.js(_CODE_VALUE_JS)
        except Exception:
            return ""
        return v if isinstance(v, str) else ""

    def advance(self, code=None):
        """Drive the login until a terminal outcome.

        Returns ("cookies", {"cookies": ..., "cookies_exp": ...}) when
        muse.ai shows a logged-in chat screen, or ("needs_code", None)
        when muse.ai waits for a verification code — the page stays open
        in that case, so the caller keeps this session and calls
        advance(code=...) with the code the user received.
        Raises MuseAuthError (wrong credentials / rejected),
        MuseProxyError (egress path failed), MuseGenerationError
        (captcha, timeout, unexpected page).
        """
        if code is not None:
            # A fresh code for this attempt: the field comparison in the
            # code branch decides whether it needs filling, so no flag
            # reset is needed — the new code overwrites an old one.
            self._code_submitted_at = None
        if not self._started:
            self.page.send("Page.navigate", {"url": LOGIN_URL})
            self._started = True
        # A step is driven by what the field HOLDS, not by a one-shot
        # flag: muse.ai may reload the page mid-login (e.g. its bot check
        # redirect), which wipes a filled value. The old code filled once
        # and then waited out the whole deadline on an empty field.
        # So: empty field -> fill + click (again, if needed); field
        # holding a value -> wait for the transition, re-clicking after
        # a while if the page still has not advanced.
        deadline = time.monotonic() + LOGIN_TIMEOUT
        while time.monotonic() < deadline:
            state = _state(self.page)
            if state.get("hasChat"):
                break
            if state.get("captcha"):
                raise MuseGenerationError(
                    "muse.ai showed a captcha / human-verification challenge; "
                    "log in manually in a browser and import the cookies instead")
            if state.get("rejected"):
                # Log what the page actually said (UI text only — input
                # values are not part of innerText, so no credential
                # can leak here); it is the only way to tell a genuine
                # rejection from a false-positive match.
                try:
                    snippet = (self.page.js(
                        "(document.body ? document.body.innerText : '')"
                        ".slice(0, 200)") or "")
                except Exception:
                    snippet = ""
                if not isinstance(snippet, str):
                    snippet = ""
                log.warning("login: muse.ai rejected the login; page text: %r",
                            snippet[:200])
                raise MuseAuthError(
                    "muse.ai rejected the login (wrong email, password or code); "
                    "check the credentials and try again")
            if state.get("code"):
                if code is None:
                    log.info("login: verification-code step reached; "
                             "waiting for the user code")
                    return ("needs_code", None)
                if self._code_value() != code:
                    # Empty, or still holding a previous code: fill the
                    # supplied code (a reload may have wiped the field).
                    # The fill JS returns True on success and False when
                    # no code field was found; a JS error returns an
                    # error object, which is truthy — so only an exact
                    # True counts as filled. (A SyntaxError in the fill
                    # JS once passed this check as "success" and the
                    # driver submitted an empty code, which muse.ai
                    # rejected — that was the live failure.)
                    fill_ok = self.page.js(
                        _CODE_FILL_JS % (json.dumps(code), json.dumps(code)))
                    if fill_ok is not True:
                        log.warning("login: code fill failed (result=%r)", fill_ok)
                        raise MuseGenerationError(
                            "muse.ai asked for a verification code but the code field "
                            "could not be filled; try again or log in manually")
                    log.info("login: verification code filled, submitting")
                    self._code_submitted_at = time.monotonic()
                    self.page.js(_CLICK_JS)
                    time.sleep(_STEP_POLL)
                    continue
                # The field already holds this exact code. If this
                # advance() call has not submitted it yet, submit it
                # now — a previous call may have returned needs_code
                # before clicking, and returning again without clicking
                # would leave the user stuck. Otherwise wait for the
                # page to accept it; past the grace, ask for another
                # code instead of retrying forever.
                if self._code_submitted_at is None:
                    log.info("login: code field already holds the code; "
                             "submitting it now")
                    self._code_submitted_at = time.monotonic()
                    self.page.js(_CLICK_JS)
                    time.sleep(_STEP_POLL)
                    continue
                if time.monotonic() < self._code_submitted_at + _CODE_GRACE:
                    time.sleep(_STEP_POLL)
                    continue
                log.info("login: code did not advance the flow; asking "
                         "for another code")
                return ("needs_code", None)
            if state.get("password"):
                if not self._field_value(_PASSWORD_FINDER):
                    if not self.password:
                        raise MuseAuthError(
                            "muse.ai asked for a password; enter the account password "
                            "and log in again")
                    if self.page.js(_set_value_js(_PASSWORD_FINDER, self.password)) is not True:
                        raise MuseGenerationError(
                            "muse.ai showed a password field that could not be filled")
                    self._password_seen_at = None
                    self.page.js(_CLICK_JS)
                    time.sleep(_STEP_POLL)
                    continue
                if self._password_seen_at is None:
                    self._password_seen_at = time.monotonic()
                elif time.monotonic() - self._password_seen_at > _STUCK_VALUE_RECLICK_AFTER:
                    self.page.js(_CLICK_JS)
                    self._password_seen_at = time.monotonic()
                time.sleep(_STEP_POLL)
                continue
            if state.get("identifier"):
                if not self._field_value(_IDENTIFIER_FINDER):
                    # The field is empty. If Continue was clicked very
                    # recently, the code step is probably about to
                    # appear — wait for it instead of re-filling and
                    # re-clicking, which would send a second code and
                    # invalidate the one the user is about to receive.
                    if (self._identifier_clicked_at is not None
                            and time.monotonic() - self._identifier_clicked_at
                            < _IDENTIFIER_REFILL_GRACE):
                        time.sleep(_STEP_POLL)
                        continue
                    if self.page.js(_set_value_js(_IDENTIFIER_FINDER, self.email)) is not True:
                        raise MuseGenerationError(
                            "muse.ai showed a sign-in field that could not be filled")
                    self._identifier_seen_at = None
                    self._identifier_clicked_at = time.monotonic()
                    self.page.js(_CLICK_JS)
                    time.sleep(_STEP_POLL)
                    continue
                if self._identifier_seen_at is None:
                    self._identifier_seen_at = time.monotonic()
                elif time.monotonic() - self._identifier_seen_at > _STUCK_VALUE_RECLICK_AFTER:
                    self.page.js(_CLICK_JS)
                    self._identifier_seen_at = time.monotonic()
                time.sleep(_STEP_POLL)
                continue
            time.sleep(_STEP_POLL)
        else:
            raise MuseGenerationError(
                "Login did not complete in time (no sign-in form and no chat "
                "screen appeared); check the server network and retry")
        # Confirm the session the same way the engine confirms a live session:
        # the chat page must show its input box.
        self.page.send("Page.navigate", {"url": CHAT_URL})
        if not self.engine._wait_ws_ready(self.page, timeout=30):
            raise MuseGenerationError(
                "Login finished but the muse.ai chat page did not load; "
                "the session could not be confirmed")
        try:
            has_input = bool(self.page.js("!!document.querySelector('textarea')"))
        except Exception:
            has_input = False
        if not has_input:
            raise MuseAuthError(
                "Login finished but muse.ai did not show a logged-in chat "
                "screen; the credentials may have been rejected")
        fresh = _read_all_cookies(self.page)
        if "hatch_sess" not in fresh["cookies"]:
            raise MuseAuthError(
                "Login finished but muse.ai issued no session cookie "
                "(hatch_sess); try again or import the cookies manually")
        return ("cookies", fresh)

    def close(self):
        """Release the page, its isolated browser context, the proxy
        relay and the forwarder. Idempotent; never raises."""
        if self._closed:
            return
        self._closed = True
        page, ctx_id = self.page, self._context_id
        self.page = None
        if page is not None:
            try:
                page.close()
            except Exception:
                pass
        browser = getattr(self.engine, "browser", None)
        if ctx_id and browser is not None:
            try:
                browser.send("Target.disposeBrowserContext",
                             {"browserContextId": ctx_id})
            except Exception:
                pass
            try:
                with self.engine._contexts_lock:
                    self.engine._active_contexts.discard(ctx_id)
            except Exception:
                pass
        if self._relay is not None:
            try:
                self._relay.close()
            except Exception:
                pass
            try:
                with self.engine._contexts_lock:
                    self.engine._proxy_relays.discard(self._relay)
            except Exception:
                pass
        if self._download_dir:
            shutil.rmtree(self._download_dir, ignore_errors=True)
            try:
                with self.engine._contexts_lock:
                    self.engine._download_dirs.discard(self._download_dir)
            except Exception:
                pass
        try:
            self._forwarder_closer()
        except Exception:
            pass


def start_login(engine, email, password=None, proxy=None,
                fallback_proxy=None):
    """Begin a muse.ai login attempt and return the live LoginSession.

    proxy: the account's configured proxy dict ({"server": ...}), if any.
    fallback_proxy: proxy URL string used when the account has no proxy
    (usually CFG.login_proxy); None means a direct connection.
    Raises MuseProxyError (egress path failed) or MuseGenerationError
    (browser / isolated context could not be started). The caller drives
    the session with advance() and must close() it on every path.
    """
    return LoginSession(engine, email, password, proxy, fallback_proxy)
