"""
The browser half of the applier: takes a FormSchema and a complete Plan and
puts the answers into the real form, by the ATS's own field ids, then submits
and proves it landed.

Nothing here decides an answer - the planner already did. If the plan is not
complete the executor refuses to start, so a half-filled application is never
left on an employer's site.

Per-ATS element mapping:
  greenhouse  every field is #<id>; selects are type-ahead comboboxes
              (type the option label, pick it from the listbox); location is
              the #candidate-location autocomplete; files are #resume /
              #cover_letter.
  ashby       text inputs are #<id>; choice fields are a container
              [data-field-path=<id>] holding option buttons / checkboxes;
              resume is #_systemfield_resume.
  lever       everything is [name=<id>]; radios and checkboxes carry the
              option text as their value; dropdowns are real <select>s;
              location is the #location-input type-ahead.
  rippling    each field sits in [data-testid=<key>]; inputs are
              [data-testid=input-<key>]; dropdowns open from a select-controller;
              radios are radio-label-<key>; 1-4 scales are <key>-item-N; dates
              are month/day/year boxes; location is a Google Places picker.

Captchas and security challenges require the user in the local browser.
"""
import os
import re
import time
import random
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

from .ats.base import FormSchema
from .planner import Answer, Plan
from .antibot import wait
from . import mailbox

CONFIRM = re.compile(
    r"thank(s| you) for (applying|your application|your interest)|application (has been |was )?"
    r"(submitted|received)|we('ve| have) received your application|successfully submitted",
    re.I)
VALIDATION = re.compile(r"(this field is|is) required|please (fill|complete|select|enter)|"
                        r"invalid (email|phone)|must be (a valid|at least|at most|filled|selected|checked)|"
                        r"missing entry for required field|form needs corrections", re.I)
# Greenhouse emails a code after submit; it is read from the inbox and typed in.
EMAIL_CODE = re.compile(r"verification code was sent to|enter the \d+-character code", re.I)
# Lever rejecting its own verification token: nothing was sent; submit again.
VERIFY_FAILED = re.compile(r"error verifying your application", re.I)
CAPTCHA_PENDING = re.compile(r"please complete the (re)?captcha|complete the captcha and resubmit", re.I)
SPAM_BLOCK = re.compile(r"flagged as possible spam", re.I)
ALREADY_APPLIED = re.compile(r"(you have|you've) applied (for|to) this (position|role|job) in the last", re.I)
CONFIRM_URL = re.compile(r"/(thanks|confirmation|application_confirmation)")

# These ATSes send an attached resume to the employer the moment it is
# attached, before Submit: a dry run must not attach anything there.
SENDS_ON_ATTACH = ("ashby", "lever")

SUBMIT = {
    "greenhouse": ["button:has-text('Submit application')", "button[type=submit]"],
    "ashby": ["button:has-text('Submit Application')", "button[type=submit]"],
    "lever": ["button:has-text('Submit application')", "#btn-submit", "button[type=submit]"],
    "rippling": ["button[type=submit]:has-text('Apply')", "button[type=submit]:has-text('Submit')",
                 "button[type=submit]"],
}


@dataclass
class Result:
    outcome: str                         # submitted | unconfirmed | dry_run | failed | handed_off
    detail: str = ""
    filled: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    confirmation: str = ""
    screenshot: str = ""
    captchas_solved: int = 0
    hold: str = ""                       # "" | you | bot_check: the job waits for you (see HandOff)
    captcha_miss: bool = False           # captcha failure recorded by the executor
    timings: Dict[str, float] = field(default_factory=dict)   # seconds per phase (open, files, parse, ...)
    slow: List[str] = field(default_factory=list)              # fields that took over 3s, by label


class HandOff(Exception):
    """The run stops here. `hold`: "you" parks the job for a step only you can
    do; "bot_check" also never re-runs it on its own (a second submit makes
    the site reject the next verification); "" fails it. `sent=False` means
    nothing reached the employer even after Submit was clicked."""

    def __init__(self, message: str, hold: str = "", sent: bool = None, captcha_miss: bool = False):
        super().__init__(message)
        self.hold, self.sent, self.captcha_miss = hold, sent, captcha_miss


# ------------------------------------------------------------- primitives

# Counts the page's own fetch/XHR requests in flight (analytics left out), so
# waits can end when an upload or resume parse has actually finished.
_NET_JS = r"""() => {
  if (window.__aaNet) return;
  const n = window.__aaNet = {inflight: 0, last: Date.now()};
  const skip = /google-analytics|googletagmanager|doubleclick|segment\.(io|com)|hotjar|sentry|datadoghq|amplitude|mixpanel|intercom|fullstory|clarity\.ms|browserbase/i;
  const begin = u => { if (skip.test(String(u || ''))) return false; n.inflight++; n.last = Date.now(); return true; };
  const end = () => { n.inflight = Math.max(0, n.inflight - 1); n.last = Date.now(); };
  const f = window.fetch;
  if (f) window.fetch = function (input) {
    const counted = begin(typeof input === 'string' ? input : input && input.url);
    const p = f.apply(this, arguments);
    if (counted) p.then(end, end);
    return p;
  };
  const open = XMLHttpRequest.prototype.open, send = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function (m, u) { this.__aaUrl = u; return open.apply(this, arguments); };
  XMLHttpRequest.prototype.send = function () {
    if (begin(this.__aaUrl)) this.addEventListener('loadend', end, {once: true});
    return send.apply(this, arguments);
  };
}"""

_QUIET_JS = r"""([cap, quiet]) => new Promise(done => {
  const n = window.__aaNet || {inflight: 0, last: 0};
  const start = Date.now();
  let dom = start;
  const mo = new MutationObserver(() => { dom = Date.now(); });
  mo.observe(document, {subtree: true, childList: true, attributes: true, characterData: true});
  const tick = () => {
    const now = Date.now();
    const idle = n.inflight === 0 && now - Math.max(n.last, dom) >= quiet;
    if (idle || now - start >= cap) { mo.disconnect(); done(idle); } else setTimeout(tick, 50);
  };
  setTimeout(tick, 50);
})"""


def _watch_net(page) -> None:
    try:
        page.evaluate(_NET_JS)
    except Exception:
        pass


def _quiet(page, cap_ms: int, quiet_ms: int = 600) -> None:
    """Wait until no request of the page's own is in flight and the page has
    stopped changing for quiet_ms; at most cap_ms. Replaces fixed pauses
    after uploads and resume parses, which were too long or too short."""
    try:
        page.evaluate(_QUIET_JS, [cap_ms, quiet_ms])
    except Exception:
        pass                             # navigated mid-wait: the next locator waits


# Plain text answers, set in one browser call. The native value setter plus an
# input event is what React-built forms (Greenhouse, Ashby) register;
# assigning el.value directly leaves them blank on submit.
_FIND_JS = r"""
  let el = null;
  for (const s of sels) { try { el = document.querySelector(s); } catch (e) {} if (el) break; }
  if (el && !/^(INPUT|TEXTAREA)$/.test(el.tagName))
    el = el.querySelector('textarea, input:not([type=hidden]):not([type=file])');
"""
_SET_TEXT_JS = r"""(items) => items.map(([sels, value]) => {""" + _FIND_JS + r"""
  if (!el || el.disabled || el.readOnly) return 'missing';
  const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  if (el.maxLength > 0) value = String(value).slice(0, el.maxLength);   // as typing would
  el.focus();
  Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, value);
  el.dispatchEvent(new Event('input', {bubbles: true}));
  el.dispatchEvent(new Event('change', {bubbles: true}));
  if (document.activeElement === el) el.blur();      // real blur + focusout: validation runs
  else {                                             // focus didn't take (background tab): say it anyway
    el.dispatchEvent(new FocusEvent('focusout', {bubbles: true}));
    el.dispatchEvent(new FocusEvent('blur'));
  }
  return 'set';
})"""

# Each field's value as the page holds it a moment later: true when it is the
# answer (after the field's own length cap), false when not, null when absent.
_CHECK_TEXT_JS = r"""(items) => new Promise(done => setTimeout(() => done(items.map(([sels, value]) => {""" + _FIND_JS + r"""
  if (!el) return null;
  let want = String(value).replace(/\r\n/g, '\n');
  if (el.maxLength > 0) want = want.slice(0, el.maxLength);
  return el.value.replace(/\r\n/g, '\n') === want;
})), 60))"""

TEXT_TYPES = ("text", "textarea", "email", "phone", "tel", "url", "number")


def _text_selectors(ats: str, a: Answer) -> Optional[List[str]]:
    """Where a plain text answer goes, or None for anything that needs the
    per-ATS filler (choices, files, location and date pickers)."""
    if a.field_type not in TEXT_TYPES or a.question_id == "location" or isinstance(a.value, list):
        return None
    q = a.question_id.replace("\\", "\\\\").replace("'", "\\'")
    if ats in ("greenhouse", "ashby"):
        return [f"[id='{q}']"]
    if ats == "lever":
        return [f"[name='{q}']"]
    if ats == "rippling":
        return [f"[data-testid='input-{q}']", f"[data-testid='{q}']"]
    if ats == "workday":                 # question_id is the field container's data-aa token
        return [f"[data-aa='{q}']"]
    return None


def fill_texts(page, ats: str, answers: List[Answer]) -> tuple:
    """Set plain text answers in one call and read them back in another.
    Returns (set, retry, absent): answers that took, answers to type one by
    one, answers whose field isn't on the page."""
    items = [[_text_selectors(ats, a), str(a.value)] for a in answers]
    if not items:
        return [], [], []
    try:
        page.evaluate(_SET_TEXT_JS, items)
        ok = page.evaluate(_CHECK_TEXT_JS, items)
    except Exception:
        ok = None
    if not isinstance(ok, list) or len(ok) != len(answers):
        return [], list(answers), []    # couldn't tell: the per-field filler does them all
    return ([a for a, k in zip(answers, ok) if k is True],
            [a for a, k in zip(answers, ok) if k is False],
            [a for a, k in zip(answers, ok) if k is None])


def recheck_texts(page, ats: str, answers: List[Answer]) -> List[Answer]:
    """Text answers the page no longer holds (a resume parse overwrote them)."""
    items = [[_text_selectors(ats, a), str(a.value)] for a in answers]
    if not items:
        return []
    try:
        ok = page.evaluate(_CHECK_TEXT_JS, items)
    except Exception:
        return list(answers)
    if not isinstance(ok, list) or len(ok) != len(answers):
        return list(answers)
    return [a for a, k in zip(answers, ok) if k is False]

def _type(loc, text: str):
    text = str(text)
    # `fill` sends the input events ATS-controlled fields need in one browser
    # command; per-character typing adds remote-browser latency.
    loc.fill(text)


def _keys(loc, text: str):
    """Send key events to type-ahead pickers that search while typing."""
    loc.fill("")
    loc.press_sequentially(str(text), delay=25)


_PICK_JS = r"""async ([sel, typed, rules, settle, cap]) => {
  const el = document.querySelector(sel);
  if (!el) return null;
  el.scrollIntoView({block: 'center'});
  if (typed !== null) {
    el.focus();
    const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, typed);
    el.dispatchEvent(new Event('input', {bubbles: true}));
  }
  const visible = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
  const options = () => {
    const lb = el.getAttribute('aria-controls') && document.getElementById(el.getAttribute('aria-controls'));
    return lb ? [...lb.querySelectorAll('[role=option]')].filter(visible) : [];
  };
  const start = Date.now();
  let last = '', since = Date.now();
  while (Date.now() - start < cap) {
    await new Promise(r => setTimeout(r, 60));
    const now = options().map(o => o.innerText.trim()).join('\n');
    if (now !== last) { last = now; since = Date.now(); continue; }
    if (now && Date.now() - since >= settle) break;
  }
  const opts = options();
  const text = o => o.innerText.trim().toLowerCase();
  for (const [mode, want] of rules) {
    const w = want.trim().toLowerCase();
    let hit = [];
    if (mode === 'exact') hit = opts.filter(o => text(o) === w);
    else if (mode === 'starts') hit = opts.filter(o => text(o).startsWith(w));
    else if (mode === 'contains') { hit = opts.filter(o => text(o).includes(w)); if (hit.length !== 1) hit = []; }
    else if (mode === 'regex') hit = opts.filter(o => new RegExp(want, 'i').test(o.innerText.trim()));
    if (hit.length) { const label = hit[0].innerText.trim(); hit[0].click(); return label; }
  }
  return null;
}"""


def _pick_in_page(page, selector: str, rules: List[list], typed: Optional[str] = None,
                  settle_ms: int = 250, cap_ms: int = 6000) -> Optional[str]:
    """One-call option pick (see _PICK_JS); None when nothing matched or the
    page couldn't run it, so the caller falls back to the step-by-step path."""
    try:
        got = page.evaluate(_PICK_JS, [selector, typed, rules, settle_ms, cap_ms])
    except Exception:
        return None
    return got if isinstance(got, str) else None


def _place_rules(value: str) -> List[list]:
    """Match the city and state, including qualified local place names."""
    city, _, state = (s.strip() for s in value.partition(","))
    rules = [["starts", w] for w in _place_options(value)]
    if state:
        full = STATE_NAMES.get(state.upper(), state)
        rules.append(["regex", rf"^\s*{re.escape(city)}\b[^,]*,\s*({re.escape(full)}|{re.escape(state)})\b"])
    return rules


def _place_options(value: str) -> List[str]:
    """Expand the state name and keep the city qualifier for autocomplete."""
    city, _, state = (value or "").partition(",")
    city, state = city.strip(), state.strip()
    if not state:
        return [city]          # a single place name such as "United States"
    full = STATE_NAMES.get(state.upper(), state)
    return list(dict.fromkeys([f"{city}, {full}", f"{city}, {state}"]))


def _pick_place(page, value: str, combo=None) -> None:
    city, _, state = (s.strip() for s in value.partition(","))
    if any(_pick_from_listbox(page, city, combo, contains=w) for w in _place_options(value)):
        return
    if state:
        full = STATE_NAMES.get(state.upper(), state)
        lb = combo.get_attribute("aria-controls") if combo is not None else None
        scope = page.locator(f"[id='{lb}']") if lb else page
        near = scope.locator("[role=option]").filter(has_text=re.compile(
            rf"^\s*{re.escape(city)}\b[^,]*,\s*({re.escape(full)}|{re.escape(state)})\b", re.I))
        if near.count():
            near.first.click()
            return
    raise RuntimeError(f"no location suggestion for {value!r}")


def _pick_from_listbox(page, label: str, combo=None, contains: str = None) -> bool:
    """After typing into a combobox, choose the option whose text matches.

    Scoped to the listbox the combobox controls (aria-controls): other widgets
    on the page - Greenhouse's phone-country picker - keep hidden [role=option]
    lists of their own that an unscoped search would click instead.
    """
    lb = combo.get_attribute("aria-controls") if combo is not None else None
    scope = page.locator(f"[id='{lb}']") if lb else page
    opts = scope.locator("[role=option]")
    try:
        opts.first.wait_for(timeout=4000)
    except Exception:
        return False
    # Searched lists (Greenhouse's schools) show a default page first and the
    # matches a moment later: keep looking until the wanted option arrives.
    deadline = time.time() + 5
    while True:
        if contains:
            # Prefer an option that starts with the wanted text ("Springfield, MA")
            # over one that merely contains it ("Springfield Hill, ...").
            starts = opts.filter(has_text=re.compile(rf"^\s*{re.escape(contains)}", re.I))
            target = starts.first if starts.count() else \
                opts.filter(has_text=re.compile(re.escape(contains), re.I)).first
        else:
            exact = opts.filter(has_text=re.compile(rf"^\s*{re.escape(label)}\s*$", re.I))
            target = exact.first if exact.count() else opts.filter(has_text=label).first
        if target.count():
            target.click()
            return True
        if time.time() > deadline:
            return False
        page.wait_for_timeout(300)


TOAST_SCRIPT = (
    "[Windows.UI.Notifications.ToastNotificationManager,Windows.UI.Notifications,ContentType=WindowsRuntime]|Out-Null;"
    "$x=[Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent(1);"
    "$n=$x.GetElementsByTagName('text');"
    "$n.Item(0).InnerText=$env:AUTOAPPLY_TOAST_TITLE;$n.Item(1).InnerText=$env:AUTOAPPLY_TOAST_MESSAGE;"
    "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('AutoApply')"
    ".Show([Windows.UI.Notifications.ToastNotification]::new($x))")


def notify(title: str, message: str) -> None:
    """A Windows toast, best effort and non-blocking."""
    import subprocess
    # Job titles and company names are scraped text: they reach PowerShell as
    # environment variables, never as script source (PowerShell also treats
    # curly quotes as string delimiters, so escaping can't be trusted).
    env = dict(os.environ, AUTOAPPLY_TOAST_TITLE=title, AUTOAPPLY_TOAST_MESSAGE=message)
    try:
        subprocess.Popen(["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", TOAST_SCRIPT],
                         env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except OSError:
        pass


# Set by the worker for compatibility; local browsers have no remote live view.
live_view: Optional[Callable] = None


def show_window(page) -> Optional[str]:
    """Open the remote session's live view, or restore local Chrome and bring
    this tab forward. Best effort; returns the live view link if there is one."""
    url = live_view(page) if live_view else None
    if url:
        import webbrowser
        webbrowser.open(url)
        return url
    try:
        cdp = page.context.new_cdp_session(page)
        win = cdp.send("Browser.getWindowForTarget")["windowId"]
        cdp.send("Browser.setWindowBounds", {"windowId": win, "bounds": {"windowState": "normal"}})
        cdp.detach()
    except Exception:
        pass
    try:
        page.bring_to_front()
    except Exception:
        pass
    return None


def _wait_until(page, minutes: float, message: str, done) -> bool:
    """Bring the window forward, notify, and poll every 2s until `done(page)`.
    False after `minutes` (0 = don't wait)."""
    if not minutes:
        return False
    url = show_window(page)
    notify("AutoApply needs you", message + (" (live view opened in your browser)" if url else ""))
    deadline = time.time() + minutes * 60
    while time.time() < deadline:
        page.wait_for_timeout(2000)
        if done(page):
            return True
    return False


def _at(where: str) -> str:
    return f" - {where}" if where else ""


_harness_checked: Dict[int, bool] = {}


def _form_errors(page, body: str) -> str:
    """The form's own list of what's wrong ("Missing entry for required field:
    Email"), so a failure names the field."""
    lines = [l.strip() for l in body.splitlines() if VALIDATION.search(l) and len(l.strip()) < 200]
    return "; ".join(dict.fromkeys(lines))[:300]


def _named_fields(errs: str, answers: List[Answer], ats: str) -> List[Answer]:
    """Answers whose label the form's error list names ("...required field: Email")."""
    low = (errs or "").lower()
    norm = lambda t: re.sub(r"\s+", " ", (t or "").strip(" *:?").lower())
    return [a for a in answers if a.field_type != "file" and norm(a.question_text)
            and len(norm(a.question_text)) <= 80 and norm(a.question_text) in low]


_cursor = {}                                # page id -> last (x, y) we moved the mouse to


def _curve_to(page, x: float, y: float) -> None:
    """Move the mouse to (x, y) along a cubic Bezier: slow start, quicker middle,
    slow arrival. The page sees a trajectory of mouse events instead of a jump."""
    x0, y0 = _cursor.get(id(page)) or (random.uniform(100, 400), random.uniform(100, 300))
    dist = ((x - x0) ** 2 + (y - y0) ** 2) ** 0.5
    bend = max(20.0, dist * 0.25)
    c1 = (x0 + (x - x0) * 0.3 + random.uniform(-bend, bend), y0 + (y - y0) * 0.1 + random.uniform(-bend, bend))
    c2 = (x0 + (x - x0) * 0.7 + random.uniform(-bend, bend), y0 + (y - y0) * 0.9 + random.uniform(-bend, bend))
    steps = max(8, min(40, int(dist / 18)))
    for i in range(1, steps + 1):
        t = i / steps
        t = t * t * (3 - 2 * t)             # ease in and out
        u = 1 - t
        px = u ** 3 * x0 + 3 * u * u * t * c1[0] + 3 * u * t * t * c2[0] + t ** 3 * x
        py = u ** 3 * y0 + 3 * u * u * t * c1[1] + 3 * u * t * t * c2[1] + t ** 3 * y
        page.mouse.move(px, py)
        page.wait_for_timeout(int(random.uniform(4, 14)))
    _cursor[id(page)] = (x, y)


def _approach(page, loc) -> None:
    """Curve the cursor to a random point inside the element. Best effort."""
    try:
        loc.scroll_into_view_if_needed()
        box = loc.bounding_box()
        if box and box["width"] > 2 and box["height"] > 2:
            _curve_to(page, box["x"] + box["width"] * random.uniform(0.25, 0.75),
                      box["y"] + box["height"] * random.uniform(0.3, 0.7))
    except Exception:
        pass                                # a missing box just means a plain click


def _read_over(page) -> None:
    """Scroll down the page in a few uneven steps and back up, as if reading it."""
    try:
        for _ in range(random.randint(3, 6)):
            page.mouse.wheel(0, random.randint(200, 520))
            page.wait_for_timeout(int(random.uniform(700, 1900)))
        page.mouse.wheel(0, -4000)
        page.wait_for_timeout(int(random.uniform(500, 1200)))
    except Exception:
        pass


def _human_type(loc, text, typing_ms: float, page=None) -> None:
    """Click into the field and type at a person's pace, with a little jitter.
    With `page`, the cursor curves to the field first."""
    loc.scroll_into_view_if_needed()
    if page is not None:
        _approach(page, loc)
    loc.click()
    loc.fill("")
    for chunk in re.findall(r".{1,12}", str(text), re.S):
        loc.press_sequentially(chunk, delay=max(20, random.gauss(typing_ms, typing_ms / 4)))


def _linger(page, btn, opened_at: float, min_seconds: float, mouse: bool = False) -> None:
    """Read back over the form until it has been open min_seconds, then move
    to the Submit button."""
    left = min_seconds * random.uniform(1.0, 1.25) - (time.monotonic() - opened_at)
    end = time.monotonic() + max(0, left)
    while time.monotonic() < end:
        page.mouse.wheel(0, random.choice((-1, 1)) * random.randint(150, 450))
        page.wait_for_timeout(int(random.uniform(900, 2200)))
    try:
        btn.scroll_into_view_if_needed()
        if mouse:
            _approach(page, btn)
        btn.hover()
    except Exception:
        pass
    wait(0.6, 1.5)


def _disabled(btn) -> bool:
    try:
        return btn.is_disabled() is True
    except Exception:
        return False


def _still_on_form(page, btn) -> bool:
    try:
        return btn.is_visible() is True
    except Exception:
        return False


def _confirmed(page, body: str = None):
    """The employer's confirmation text or a thank-you URL, else None. When
    neither matches, Harness (harness_features.confirmation) reads the page once per
    distinct page text and confirms wording the patterns don't know."""
    text = page.inner_text("body")[:20000] if body is None else body
    m = CONFIRM.search(text)
    if m:
        return m.group(0)
    if CONFIRM_URL.search(page.url):
        return page.url
    from . import system_one
    key = hash(text)
    if key in _harness_checked or not text.strip() or not system_one.enabled(None, "confirmation"):
        return None
    try:
        p = system_one.confirms_submission(text)
    except system_one.TriageError:
        return None
    _harness_checked[key] = bool(p is not None and p >= system_one.confidence())
    return f"Harness: page confirms submission ({p:.0%} sure)" if _harness_checked[key] else None


def copy_to_clipboard(text: str) -> None:
    import subprocess
    try:
        subprocess.run(["powershell", "-NoProfile", "-Command", "Set-Clipboard -Value $input"],
                       input=text, text=True, timeout=10,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        pass


def make_code_fetcher(conn) -> Callable[[str], Optional[str]]:
    """Create a code fetcher that polls Gmail for verification codes after submission."""
    def fetch_code(submitted_at: str) -> Optional[str]:
        # Wait up to 15s for the code to arrive in Gmail
        for _ in range(15):
            code = mailbox.get_verification_code(conn, submitted_at)
            if code:
                return code
            time.sleep(1)
        return None
    return fetch_code


CODE_BOXES = ("input[id^=security-input]", "input[autocomplete=one-time-code]",
              "input[name*=code i]", "input[id*=code i]", "input[aria-label*=code i]")


def enter_code(page, code: str) -> bool:
    """Type the emailed code into the form: one box, or one box per character
    (Greenhouse's security-input-0..7). False if no code box is on the page."""
    for sel in CODE_BOXES:
        boxes = page.locator(f"{sel}:visible")
        n = boxes.count()
        if not n:
            continue
        if n >= len(code):
            for i, ch in enumerate(code):
                boxes.nth(i).fill(ch)
        else:
            boxes.first.click()
            boxes.first.fill("")
            boxes.first.press_sequentially(code, delay=random.randint(40, 90))
        return True
    return False


def wait_for_code(page, minutes: float, where: str = "", code: str = None) -> bool:
    """The employer emailed a code: the person enters it and submits - it is
    a human check - with the code already read from the inbox and on the
    clipboard. True once the prompt is gone."""
    if minutes and code:
        copy_to_clipboard(code)
    lead = f"Security code {code} is on your clipboard" if code else "Security code emailed"
    return _wait_until(page, minutes, f"{lead}{_at(where)}. Paste it in the browser and submit.",
                       lambda p: not EMAIL_CODE.search(p.inner_text("body")[:20000]))


# ------------------------------------------------------------ per-ATS fill

def _fill_greenhouse(page, a: Answer):
    loc = page.locator(f"[id='{a.question_id}']")
    if a.field_type == "file":
        loc.set_input_files(a.value)
        try:
            page.get_by_text(os.path.basename(str(a.value)), exact=False).first.wait_for(timeout=15000)
        except Exception:
            raise RuntimeError("upload did not register")
        return
    if a.field_type == "location" or a.question_id == "location":
        box = page.locator("#candidate-location")
        _place_options(a.value)                     # fail before typing if no state
        _keys(box, a.value.partition(",")[0].strip())
        # Suggestions spell the state out: "Springfield, Massachusetts, United States".
        if not _pick_in_page(page, "#candidate-location", _place_rules(a.value)):
            _pick_place(page, a.value, box)
        return
    if a.field_type in ("select", "consent", "multiselect"):
        values = a.value if isinstance(a.value, list) else [a.value]
        if not loc.count():
            # Conditional fields (race after "Hispanic/Latino? No") mount late.
            try:
                loc.wait_for(timeout=4000)
            except Exception:
                if not a.required:
                    return
                raise
        if loc.first.evaluate("e => e.tagName") == "FIELDSET":
            for v in values:
                box = loc.get_by_label(v, exact=True)
                if not box.count():
                    raise RuntimeError(f"option {v!r} not offered")
                box.first.check()
            return
        for v in values:
            loc.click()                          # scrolls it into view itself
            loc.fill(v[:25])
            if _pick_in_page(page, f"[id='{a.question_id}']", [["exact", v], ["contains", v]]):
                continue
            if not _pick_from_listbox(page, v, loc):
                page.keyboard.press("Escape")
                loc.click()
                _keys(loc, v[:25])
                if not _pick_from_listbox(page, v, loc):
                    raise RuntimeError(f"option {v!r} not offered")
        return
    _type(loc, a.value)


def _ashby_choose(page, box, v: str) -> None:
    """Select a visible choice or type to reveal searchable options."""
    same = re.compile(rf"^\s*{re.escape(v).replace('/', chr(92) + '/')}\s*$", re.I)
    for opt in (box.get_by_role("button", name=v, exact=True), box.get_by_label(v, exact=True),
                box.get_by_text(v, exact=True), box.get_by_role("button", name=same),
                box.get_by_label(same), box.get_by_text(same)):
        if opt.count():
            opt.first.click()
            return
    field = box.locator("input[role=combobox], input[type=text], input:not([type])").first
    if not field.count():
        raise RuntimeError(f"option {v!r} not offered")
    field.click()
    _keys(field, v[:25])
    opts = page.locator("[role=option]:visible")
    try:
        opts.first.wait_for(timeout=4000)
    except Exception:
        raise RuntimeError(f"option {v!r} not offered")
    for pick in (opts.filter(has_text=same), opts.filter(has_text=re.compile(re.escape(v), re.I))):
        if pick.count():
            pick.first.click()
            return
    page.keyboard.press("Escape")
    raise RuntimeError(f"option {v!r} not offered")


def _fill_ashby(page, a: Answer):
    if a.field_type == "file":
        page.locator(f"[id='{a.question_id}']").set_input_files(a.value)
        return
    if a.field_type in ("select", "multiselect", "boolean", "consent"):
        box = page.locator(f"[data-field-path='{a.question_id}']")
        try:
            box.first.wait_for(timeout=8000)
        except Exception:
            pass
        values = a.value if isinstance(a.value, list) else [a.value]
        for v in values:
            _ashby_choose(page, box, v)
        return
    if a.field_type == "location":
        # The autocomplete input often has no id; only its container is keyed.
        loc = page.locator(f"[id='{a.question_id}']")
        if not loc.count():
            loc = page.locator(f"[data-field-path='{a.question_id}'] input[role=combobox]")
        _keys(loc, a.value)
        try:
            _pick_place(page, a.value)
        except RuntimeError:
            page.keyboard.press("Escape")
            _keys(loc, "United States")
            if not _pick_from_listbox(page, "United States", contains="United States"):
                raise
        return
    _type(page.locator(f"[id='{a.question_id}']"), a.value)


def _fill_lever(page, a: Answer):
    name = a.question_id.replace('"', '\\"')
    loc = page.locator(f'[name="{name}"]')
    if a.field_type == "file":
        loc.set_input_files(a.value)      # run() waits for the upload and resume parse
        return
    if a.question_id == "location":
        _keys(page.locator("#location-input"), a.value)
        drop = page.locator(".dropdown-results > div").first
        try:
            drop.wait_for(state="visible", timeout=2000)
            drop.click()
        except Exception:
            pass
        return
    if a.field_type in ("select", "multiselect", "boolean", "consent"):
        values = a.value if isinstance(a.value, list) else [a.value]
        kind = loc.first.evaluate("e => e.tagName.toLowerCase() + ':' + (e.type || '')")
        for v in values:
            if kind.startswith("select"):
                loc.select_option(label=v)
            else:
                opt = page.locator(f'[name="{name}"][value="{v.replace(chr(34), chr(92) + chr(34))}"]')
                if not opt.count():
                    raise RuntimeError(f"option {v!r} not offered")
                opt.first.check()
        return
    _type(loc.first, a.value)


STATE_NAMES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California",
    "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware", "FL": "Florida", "GA": "Georgia",
    "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa",
    "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland",
    "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi",
    "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire",
    "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York", "NC": "North Carolina",
    "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon", "PA": "Pennsylvania",
    "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota", "TN": "Tennessee",
    "TX": "Texas", "UT": "Utah", "VT": "Vermont", "VA": "Virginia", "WA": "Washington",
    "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming", "DC": "District of Columbia"}


def _rippling_option(page, value: str):
    """Click an option in the dropdown that is open now (closed menus can
    linger in the DOM, so only visible options count)."""
    opts = page.locator("[role=option]:visible")
    opts.first.wait_for(timeout=4000)
    exact = opts.filter(has_text=re.compile(rf"^\s*{re.escape(value)}\s*$"))
    if not exact.count():
        page.keyboard.type(value[:25], delay=25)
        page.wait_for_timeout(400)
        for _ in range(12):
            if exact.count():
                break
            opts.last.scroll_into_view_if_needed()
            page.mouse.wheel(0, 400)
            page.wait_for_timeout(200)
    if not exact.count():
        raise RuntimeError(f"option {value!r} not offered")
    exact.first.click()


def _fill_rippling(page, a: Answer):
    key = a.question_id
    box = page.locator(f"[data-testid='{key}']").first
    if a.field_type == "file":
        page.locator(f"[data-testid='input-{key}']").set_input_files(a.value)   # run() waits for the parse
        return
    if a.field_type == "location":
        loc = box.locator("input:not([type=hidden])").first   # no type attribute
        _keys(loc, a.value)
        _pick_place(page, a.value, loc)
        return
    if a.field_type == "date":
        y, m, d = str(a.value).split("-")
        for part, v in (("month", m), ("day", d), ("year", y)):
            _type(box.locator(f"[data-testid='input-{part}']"), v)
        return
    if a.field_type in ("select", "multiselect", "boolean"):
        values = a.value if isinstance(a.value, list) else [a.value]
        from .ats.rippling import SCALE_4
        for v in values:
            scale = page.locator(f"[data-testid='{key}-item-0']")
            if scale.count() and v in SCALE_4:
                page.locator(f"[data-testid='{key}-item-{SCALE_4.index(v)}']").click()
            elif box.locator("[role=radio]").count():
                radio = page.locator(f"[data-testid='radio-label-{key}']").filter(
                    has_text=re.compile(rf"^\s*{re.escape(v)}\s*$"))
                if not radio.count():
                    raise RuntimeError(f"option {v!r} not offered")
                radio.first.click()
            else:
                box.locator("[data-testid=select-controller]").first.click()
                _rippling_option(page, v)
                page.keyboard.press("Escape")
        return
    target = page.locator(f"[data-testid='input-{key}']")
    if not target.count():
        target = box.locator("textarea, input:not([type=hidden]):not([type=file])").first
    _type(target, a.value)


FILL = {"greenhouse": _fill_greenhouse, "ashby": _fill_ashby, "lever": _fill_lever,
        "rippling": _fill_rippling}


def _open(page, schema: FormSchema):
    page.goto(schema.apply_url, wait_until="domcontentloaded", timeout=60000)
    # Avoid networkidle/load waits; ATS analytics can keep the connection busy.
    # Subsequent locators wait for the specific controls they need.
    if schema.ats == "ashby":
        tab = page.get_by_role("tab", name="Application")
        if tab.count():
            tab.click()
    if schema.ats == "lever":
        deny = page.get_by_role("button", name=re.compile(r"^deny$", re.I))
        if deny.count():
            deny.first.click()            # cookie banner: decline non-essential


class Solver:
    """Compatibility interface for local flows; challenges require a person."""
    active = False
    solved = 0
    errored = 0

    def __init__(self, page):
        pass

    def wait(self, page, seconds: float) -> bool:
        return True


# ------------------------------------------------------------------- run

def run(page, schema: FormSchema, plan: Plan, dry_run: bool = True,
        shot_path: str = None, skip_files: bool = False, before_submit=None,
        code_wait: float = 0, where: str = "", get_code=None, conn=None,
        confirm_wait: float = 45, resubmits: int = 2, solve_wait: float = 60,
        pace: Optional[Dict] = None) -> Result:
    """Apply the configured delays for this form."""
    if not plan.complete:
        return Result("failed", "plan incomplete - required questions unanswered: " +
                      "; ".join(f.label[:50] for f in plan.missing))
    fill = FILL.get(schema.ats)
    if fill is None:
        return Result("failed", f"no executor for {schema.ats}")
    # Auto-fetch verification codes from Gmail if db connection is available
    if conn and not get_code:
        get_code = make_code_fetcher(conn)

    res = Result("failed")
    opened_at = time.monotonic()
    held_files = dry_run and not skip_files and schema.ats in SENDS_ON_ATTACH
    skip_files = skip_files or held_files
    clicked = False
    codes_tried = 0
    fixes_left = 1                         # retype the fields a rejected submit names, once
    solver = Solver(page)
    mark = [time.monotonic()]

    def phase(name: str) -> None:
        now = time.monotonic()
        res.timings[name] = round(res.timings.get(name, 0) + now - mark[0], 2)
        mark[0] = now

    def put(a: Answer) -> None:
        t = time.monotonic()
        try:
            fill(page, a)
            res.filled.append(a.question_text)
        except Exception as e:
            res.errors.append(f"{a.question_text[:60]}: {type(e).__name__}: {str(e)[:120]}")
        took = time.monotonic() - t
        if took > 3:                         # where slow phases go (field label only, never values)
            res.slow.append(f"{a.question_text[:40]} {took:.0f}s")

    try:
        _open(page, schema)
        _watch_net(page)
        phase("open")

        answers = [a for a in plan.answers if a.value not in (None, "", [])]
        files = [a for a in answers if a.field_type == "file"]
        texts = [a for a in answers if a.field_type != "file" and _text_selectors(schema.ats, a)]
        others = [a for a in answers if a.field_type != "file" and a not in texts]

        # Uploaders are ready only after the page loads and its own setup
        # requests finish (Greenhouse dropped a file attached earlier: about
        # 2s after load locally); text fields don't need to wait.
        if files and not skip_files:
            try:
                page.wait_for_load_state("load", timeout=20000)
            except Exception:
                pass
            _quiet(page, 8000, 800)
            phase("load")

        if pace and pace.get("mouse"):
            _read_over(page)                 # read the posting before touching the form

        # Files first: Ashby, Lever and Rippling re-populate fields from the resume.
        uploaded = False
        for a in files:
            if skip_files or not os.path.exists(str(a.value)):
                if not skip_files:
                    res.errors.append(f"{a.question_text}: file missing {a.value}")
                continue
            put(a)
            uploaded = True
        phase("files")
        if uploaded and schema.ats in ("lever", "ashby", "rippling"):
            _quiet(page, 8000)               # upload and resume parse finished
            phase("parse")

        # Choices before text: a choice can reveal a text box ("If yes, explain").
        for a in others:
            put(a)
            if pace:
                wait(0.8, 2.2)
        phase("choices")

        if pace:
            done, retry, absent = [], [], []
            for a in texts:
                try:
                    _human_type(page.locator(_text_selectors(schema.ats, a)[0]).first, a.value, pace["typing_ms"],
                                page if pace.get("mouse") else None)
                    done.append(a)
                except Exception:
                    retry.append(a)
                wait(0.6, 2.0)
        else:
            done, retry, absent = fill_texts(page, schema.ats, texts)
        res.filled += [a.question_text for a in done]
        for a in retry + [a for a in absent if a.required]:
            put(a)                           # typed one by one; waits for late fields
        phase("text")

        # A parse that lands late overwrites answers (the +apply email with the
        # resume's): put back only what the page no longer holds.
        if uploaded and schema.ats in ("lever", "ashby"):
            _quiet(page, 3000, 400)
            for a in recheck_texts(page, schema.ats, [a for a in texts if a.question_text in res.filled]):
                try:
                    fill(page, a)
                except Exception:
                    pass
            phase("recheck")

        required_errors = [e for e in res.errors
                           if any(e.startswith(a.question_text[:60]) and a.required
                                  for a in plan.answers)]
        if required_errors:
            res.outcome, res.detail = "failed", "could not fill required field(s): " + \
                "; ".join(required_errors)[:400]
            return res

        if schema.ats == "greenhouse":
            # Education extras the API doesn't list (discipline, dates) can be
            # required on some boards; never guess them - say which.
            empty = page.evaluate("""() => [...document.querySelectorAll(
                '.education--container [aria-required=true]')].filter(e => !e.value &&
                !e.closest('.select-shell')?.querySelector('.select__single-value')).map(e =>
                (document.getElementById(e.id + '-label') || {}).textContent || e.id)""")
            if empty:
                res.outcome, res.detail = "failed", "required education field(s) not filled: " + \
                    ", ".join(x.strip(" *") for x in empty)
                return res

        if dry_run:
            res.outcome, res.detail = "dry_run", f"filled {len(res.filled)} field(s); submit not clicked" + \
                ("; resume not attached (this site sends it on attach)" if held_files else "")
            return res

        if schema.ats == "rippling":
            # Apply stays disabled until the SMS opt-in is answered; decline texts.
            no_sms = page.locator("input[name=sms_opt_in][value=false]")
            if no_sms.count() and not page.locator("input[name=sms_opt_in]:checked").count():
                try:
                    # The input is visually hidden; click its visible label.
                    label = page.get_by_text(re.compile(r"^\s*No\s*-\s*I do not consent", re.I))
                    if label.count():
                        label.first.click()
                    else:
                        no_sms.first.evaluate("e => e.click()")
                    page.wait_for_timeout(500)
                except Exception as e:
                    res.errors.append(f"SMS opt-in: {type(e).__name__}")

        if schema.ats == "greenhouse":
            box = page.get_by_label(re.compile(r"consent.*demographic", re.I))
            try:
                if box.count() and not box.first.is_checked():
                    try:
                        box.first.check(timeout=5000)
                    except Exception:
                        box.first.evaluate("e => e.click()")
                    page.wait_for_timeout(300)
            except Exception as e:
                res.errors.append(f"demographic consent: {type(e).__name__}")

        btn = None
        for sel in SUBMIT[schema.ats]:
            loc = page.locator(sel)
            if loc.count() and loc.first.is_visible():
                btn = loc.first
                break
        if btn is None:
            res.outcome, res.detail = "failed", "submit button not found"
            return res
        if before_submit:
            reason = before_submit()
            if reason:
                res.outcome, res.detail = "cancelled", reason
                return res
        phase("checks")
        if not solver.wait(page, solve_wait):
            raise HandOff(f"captcha still solving after {solve_wait:g}s - not sent", sent=False, captcha_miss=True)
        phase("captcha")
        if pace and not dry_run:
            _linger(page, btn, opened_at, float(pace.get("min_seconds") or 0), bool(pace.get("mouse")))
            phase("pace")
        if _disabled(btn):
            page.wait_for_timeout(2000)
            if _disabled(btn):
                res.outcome = "failed"
                res.detail = "submit stayed disabled - not sent" + (
                    f": {_form_errors(page, page.inner_text('body')[:20000])}" or "")
                return res
        clicked = True                   # from here on it may have been sent
        submitted_at = time.strftime("%Y-%m-%dT%H:%M:%S")
        # Help text on the form ("Please enter your contact email address",
        # Zapier) reads like an error; only lines new after Submit count.
        try:
            before = set(str(page.locator("body").first.inner_text())[:20000].splitlines())
        except Exception:
            before = set()
        btn.click()

        # Wait for proof: confirmation text / URL, or a validation error.
        deadline = time.time() + confirm_wait
        while time.time() < deadline:
            page.wait_for_timeout(750)
            if solver.active:                               # solve triggered by the submit
                solver.wait(page, solve_wait)
                deadline = time.time() + confirm_wait
            body = page.inner_text("body")[:20000]
            confirmation = _confirmed(page, body)
            if confirmation:
                res.outcome, res.confirmation = "submitted", confirmation
                res.detail = "employer confirmation seen"
                return res
            if EMAIL_CODE.search(body):
                if codes_tried >= 2:
                    raise HandOff("the emailed security code was not accepted", hold="bot_check")
                code = get_code(submitted_at) if get_code and code_wait else None
                if not code:
                    raise HandOff("the employer's security code email didn't arrive", hold="bot_check")
                codes_tried += 1
                if not enter_code(page, code):
                    raise HandOff("couldn't find the security code box", hold="bot_check")
                wait(0.5, 1.2)
                again = next((page.locator(s).first for s in SUBMIT[schema.ats]
                              if page.locator(s).count() and page.locator(s).first.is_visible()), None)
                if again is not None:
                    again.click()
                submitted_at = time.strftime("%Y-%m-%dT%H:%M:%S")
                deadline = time.time() + confirm_wait       # code entered: wait afresh for the confirmation
                continue
            if VERIFY_FAILED.search(body):
                if resubmits <= 0:
                    res.outcome, res.detail = "failed", "site rejected its verification after submit - not sent"
                    return res
                resubmits -= 1
                page.wait_for_timeout(5000)                 # let the solver re-run
                solver.wait(page, solve_wait)
                btn.click()
                deadline = time.time() + confirm_wait
                continue
            if CAPTCHA_PENDING.search(body):
                raise HandOff("Complete the captcha in the local browser", hold="bot_check",
                              sent=False, captcha_miss=True)
            if SPAM_BLOCK.search(body):
                res.outcome, res.captcha_miss = "failed", True
                res.detail = "site flagged the submission as possible spam - not sent"
                return res
            if ALREADY_APPLIED.search(body):
                res.outcome, res.detail = "failed", "site says you already applied to this role - not sent"
                return res
            fresh = "\n".join(l for l in body.splitlines() if l not in before)
            v = VALIDATION.search(fresh)
            if v:
                errs = _form_errors(page, fresh)
                named = _named_fields(errs, answers, schema.ats) or                     [a for a in answers if _text_selectors(schema.ats, a)]
                if fixes_left and named:
                    fixes_left -= 1
                    for a in named:
                        try:
                            if _text_selectors(schema.ats, a):
                                _keys(page.locator(_text_selectors(schema.ats, a)[0]).first, a.value)
                            else:
                                fill(page, a)
                        except Exception:
                            pass
                    wait(0.5, 1.2)
                    btn.click()
                    deadline = time.time() + confirm_wait
                    continue
                res.outcome, res.detail = "failed", f"form rejected submit: {errs or v.group(0)}"
                return res
        if _still_on_form(page, btn):
            # The Submit button is still there (Sardine's kept spinning): the
            # form never went, most likely a captcha that never finished.
            res.outcome, res.captcha_miss = "failed", True
            res.detail = f"still on the form {confirm_wait:g}s after submit - not sent"
            return res
        res.outcome, res.detail = "unconfirmed", f"no confirmation within {confirm_wait:g}s - check your email"
        return res
    except HandOff as h:
        # A hand-off before submit means nothing was sent; an emailed code
        # means it may have been.
        res.outcome = "unconfirmed" if clicked and h.sent is not False else "handed_off"
        res.detail, res.hold, res.captcha_miss = str(h), h.hold, h.captcha_miss
        return res
    except Exception as e:
        res.outcome = "unconfirmed" if clicked else "failed"
        res.detail = f"{type(e).__name__}: {str(e)[:200]}"
        if clicked:
            try:
                confirmation = _confirmed(page, page.inner_text("body")[:20000])
            except Exception:
                confirmation = None
            if confirmation:
                res.outcome, res.confirmation = "submitted", confirmation
                res.detail = "employer confirmation seen"
        return res
    finally:
        phase("confirm" if clicked else "end")
        res.captchas_solved = solver.solved
        if shot_path:
            try:
                os.makedirs(os.path.dirname(shot_path), exist_ok=True)
                page.screenshot(path=shot_path, full_page=True)
                res.screenshot = shot_path
            except Exception:
                pass
