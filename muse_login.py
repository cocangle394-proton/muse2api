"""Log in to muse.ai with email + password in headless Chromium and refresh
an account's cookies. Used by POST /admin/accounts/{aid}/login.

Flow (Meta Account sign-in, from public guides — NOT yet verified against
the live page: the only egress path to muse.ai from this VM, the SOCKS5
proxy 100.87.63.38:1080, was down when this was written, 2026-12-02, so
the selectors below are best-effort and must be checked on the first
live run):
  muse.ai hands off to auth.muse.ai; one identifier field ("Mobile number
  or email address") + Continue; then either a password field or a
  verification code (SMS/email), possibly 2FA. The driver therefore fills
  whatever step appears instead of assuming a single email+password form,
  and never hangs on a step it cannot complete: a code / captcha step
  returns a clear error naming the step.

The password / code are only ever held in memory for the duration of the
attempt: never written to disk, never logged, never returned in any
response. The login runs in a disposable isolated browser context, so it
never touches the generation browser's cookies.
"""
from __future__ import annotations

import json
import re
import time

from engine import MuseAuthError, MuseGenerationError, MuseProxyError
from proxy import ensure_proxy_reachable

LOGIN_URL = "https://muse.ai/"
CHAT_URL = "https://muse.ai/thread/new"

# Overall budget for the whole login flow (identifier -> code/password -> chat).
LOGIN_TIMEOUT = 150.0
_STEP_POLL = 1.0


class LoginVerificationRequired(MuseAuthError):
    """muse.ai asked for a verification code; the caller should ask the
    user for it and retry with the code."""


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
  const single = [...document.querySelectorAll(
    'input[autocomplete="one-time-code"],input[inputmode="numeric"],'
    'input[inputmode="decimal"],input[name*="code" i],input[id*="code" i],'
    'input[id*="otp" i],input[name*="otp" i]')].find(vis);
  const setter = Object.getOwnPropertyDescriptor(
    window.HTMLInputElement.prototype, 'value').set;
  const fill = (el, v) => { setter.call(el, v);
    el.dispatchEvent(new Event('input', {bubbles: true})); };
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
def login_with_credentials(engine, email, password, proxy=None,
                           fallback_proxy=None, code=None):
    """Drive a headless-Chromium login and return {"cookies", "cookies_exp"}.

    proxy: the account's configured proxy dict ({"server": ...}), if any.
    fallback_proxy: proxy URL string used when the account has no proxy
    (usually CFG.login_proxy); None means a direct connection.
    code: verification code for the second step, when the user supplied one.
    Raises LoginVerificationRequired (needs a code), MuseAuthError (wrong
    credentials / rejected), MuseProxyError (egress path failed),
    MuseGenerationError (captcha, timeout, unexpected page).
    """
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
    try:
        engine.start()
        page = engine._open_page(proxy=proxy_dict) if proxy_dict else engine._open_page()
        engine.page = page  # _close_page() releases this page + context.
        try:
            return _drive_login(engine, page, email, password, code)
        finally:
            engine._close_page()
    finally:
        closer()


def _drive_login(engine, page, email, password, code):
    page.send("Page.navigate", {"url": LOGIN_URL})
    deadline = time.monotonic() + LOGIN_TIMEOUT
    identifier_done = False
    password_done = False
    code_used = False
    while time.monotonic() < deadline:
        state = _state(page)
        if state.get("hasChat"):
            break
        if state.get("captcha"):
            raise MuseGenerationError(
                "muse.ai showed a captcha / human-verification challenge; "
                "log in manually in a browser and import the cookies instead")
        if state.get("rejected"):
            raise MuseAuthError(
                "muse.ai rejected the login (wrong email, password or code); "
                "check the credentials and try again")
        if state.get("code"):
            if not code or code_used:
                raise LoginVerificationRequired(
                    "muse.ai asked for a verification code (sent by SMS or "
                    "email); enter the code and log in again")
            if not page.js(_CODE_FILL_JS % (json.dumps(code), json.dumps(code))):
                raise MuseGenerationError(
                    "muse.ai asked for a verification code but the code field "
                    "could not be filled; try again or log in manually")
            code_used = True
            page.js(_CLICK_JS)
            time.sleep(_STEP_POLL)
            continue
        if state.get("password"):
            if password_done:
                time.sleep(_STEP_POLL)
                continue
            if not password:
                raise MuseAuthError(
                    "muse.ai asked for a password; enter the account password "
                    "and log in again")
            if not page.js(_set_value_js(_PASSWORD_FINDER, password)):
                raise MuseGenerationError(
                    "muse.ai showed a password field that could not be filled")
            password_done = True
            page.js(_CLICK_JS)
            time.sleep(_STEP_POLL)
            continue
        if state.get("identifier"):
            if identifier_done:
                time.sleep(_STEP_POLL)
                continue
            if not page.js(_set_value_js(_IDENTIFIER_FINDER, email)):
                raise MuseGenerationError(
                    "muse.ai showed a sign-in field that could not be filled")
            identifier_done = True
            page.js(_CLICK_JS)
            time.sleep(_STEP_POLL)
            continue
        time.sleep(_STEP_POLL)
    else:
        raise MuseGenerationError(
            "Login did not complete in time (no sign-in form and no chat "
            "screen appeared); check the server network and retry")
    # Confirm the session the same way the engine confirms a live session:
    # the chat page must show its input box.
    page.send("Page.navigate", {"url": CHAT_URL})
    if not engine._wait_ws_ready(page, timeout=30):
        raise MuseGenerationError(
            "Login finished but the muse.ai chat page did not load; "
            "the session could not be confirmed")
    try:
        has_input = bool(page.js("!!document.querySelector('textarea')"))
    except Exception:
        has_input = False
    if not has_input:
        raise MuseAuthError(
            "Login finished but muse.ai did not show a logged-in chat "
            "screen; the credentials may have been rejected")
    fresh = _read_all_cookies(page)
    if "hatch_sess" not in fresh["cookies"]:
        raise MuseAuthError(
            "Login finished but muse.ai issued no session cookie "
            "(hatch_sess); try again or import the cookies manually")
    return fresh
