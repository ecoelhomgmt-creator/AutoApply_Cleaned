"""
Workday, driven page by page - AIApply's applier for an ATS whose form only
exists inside a signed-in wizard.

    posting/apply -> Autofill with Resume | Apply Manually
    -> (sign in | create account -> verification mail) when Workday asks
    -> My Information -> My Experience -> Application Questions
    -> Voluntary Disclosures -> Self Identify -> Review -> Submit
    -> "congratulations" page = proof

Each wizard page is read live (every field is a [data-automation-id=
"formField-<name>"] container), answered by the same planner as every other
ATS, filled, and advanced with the footer's Next button. Anything the planner
can't ground stops the run with the questions for you; an unknown screen
hands the job to you. Nothing is submitted in dry run: the
run stops on the Review page.

Element ids come from Workday's candidate-experience bundle.
"""
import datetime as dt
import os
import re
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional
from urllib.parse import urlsplit

from . import accounts, executor, mailbox
from .ats.base import Field, FormSchema, Option
from .executor import CONFIRM, STATE_NAMES, HandOff, Solver
from .planner import Answer, Plan, _profile_value
from .llm import LLMUnavailable


def A(aid: str) -> str:
    return f'[data-automation-id="{aid}"]'


FORM_PAGES = ("applyFlowMyInfoPage", "applyFlowMyExpPage", "applyFlowPrimaryQuestionsPage",
              "applyFlowSecondaryQuestionsPage", "applyFlowSupplementaryQuestionsPage",
              "applyFlowVoluntaryDisclosuresPage", "applyFlowSelfIdentifyPage",
              "applyFlowMyAvailabilityPage")
PAGE_NAMES = {"applyFlowMyInfoPage": "My Information", "applyFlowMyExpPage": "My Experience",
              "applyFlowPrimaryQuestionsPage": "Application Questions",
              "applyFlowSecondaryQuestionsPage": "Application Questions",
              "applyFlowSupplementaryQuestionsPage": "Application Questions",
              "applyFlowVoluntaryDisclosuresPage": "Voluntary Disclosures",
              "applyFlowSelfIdentifyPage": "Self Identify",
              "applyFlowMyAvailabilityPage": "My Availability",
              "applyFlowReviewPage": "Review", "applyFlowAutoFillPage": "Autofill with Resume"}
CONFIRM_IDS = ("congratulationsWithLoginPrompt", "congratulationsWithoutLoginPrompt")
KINDS = {"legalName--firstName": "first_name", "legalName--lastName": "last_name",
         "emailAddress": "email", "phoneNumber": "phone", "addressLine1": "location",
         "city": "location", "postalCode": "location", "countryRegion": "location",
         "country": "location", "linkedinQuestion": "linkedin"}
TERMS = re.compile(r"termsAndConditions|acceptTerms|agreement|consent", re.I)
VERIFY_TEXT = re.compile(r"verify your (email|account)|check your (email|inbox)|activation (link|email)|"
                         r"we('ve| have)? sent (you )?an? (email|link|code)", re.I)


class NeedsAnswers(Exception):
    def __init__(self, missing: List[Field]):
        super().__init__(f"{len(missing)} question(s) need you")
        self.missing = missing


@dataclass
class Result:
    outcome: str                  # submitted | unconfirmed | dry_run | failed | handed_off | needs_answers
    detail: str = ""
    confirmation: str = ""
    screenshot: str = ""
    answers: List[Answer] = field(default_factory=list)
    missing: List[Field] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    pages: List[str] = field(default_factory=list)
    account_host: str = ""
    hold: str = ""                # "" | you: the job waits for you (executor.HandOff)


@dataclass
class Context:
    conn: object
    profile: Dict
    plan_page: Callable[[FormSchema], Plan]
    resume_path: str
    dry_run: bool = True
    allow_accounts: bool = True        # create Workday accounts
    accept_notices: bool = True        # accept legal notices and application terms
    account_email: str = ""            # email for new accounts (blank = the application email)
    shot_path: str = ""
    wait_mail: Callable = mailbox.wait_for_verification
    before_submit: Optional[Callable] = None
    where: str = ""
    solve_wait: float = 60                 # legacy compatibility; local challenges require a person
    progress: Optional[Callable[[str], None]] = None  # redacted, live run diagnostics
    snapshot_dir: str = ""                 # save each new screen here for offline replay (scripts/replay_pages.py)
    redact: List[str] = field(default_factory=list)   # your details, blanked out of saved screens


def workday_profile(p: Dict) -> Dict:
    """The profile as Workday's lists spell it: full state name, the country's
    long name, digits-only phone."""
    q = {**p, "address": dict(p.get("address") or {}), "contact": dict(p.get("contact") or {})}
    st = q["address"].get("state") or ""
    q["address"]["state"] = STATE_NAMES.get(st.upper(), st)
    if (q["address"].get("country") or "").lower() in ("united states", "us", "usa"):
        q["address"]["country"] = "United States of America"
    q["contact"]["phone"] = re.sub(r"\D", "", q["contact"].get("phone") or "")[-10:]
    li = (q["contact"].get("linkedin") or "").strip()
    if li and not re.match(r"https?://", li, re.I):
        q["contact"]["linkedin"] = "https://www." + re.sub(r"^www\.", "", li)   # Workday rejects a bare linkedin.com/in/...
    return q


# ------------------------------------------------------------ page reading

_READ_JS = r"""
(root) => {
  const scope = document.querySelector(root) || document;
  const vis = e => !!(e && (e.offsetWidth || e.offsetHeight || e.getClientRects().length));
  const out = [];
  scope.querySelectorAll('[data-automation-id^="formField-"]').forEach(c => {
    if (!vis(c) || c.querySelector('[data-automation-id^="formField-"]')) return;
    if (!c.dataset.aa) c.dataset.aa = 'aa' + (window.__aaN = (window.__aaN || 0) + 1);
    const aid = c.getAttribute('data-automation-id').slice(10);
    const labEl = c.querySelector('legend, label');
    let label = ((labEl && labEl.innerText) || (c.innerText || '').split('\n')[0] || aid).trim();
    const dd = c.querySelector('button[aria-haspopup="listbox"]');
    const required = /\*\s*$/.test(label) || !!c.querySelector('[aria-required="true"], [required]') ||
                     /\bRequired\b/.test((dd && dd.getAttribute('aria-label')) || '');
    label = label.replace(/\s*\*\s*$/, '').trim();
    const sec = c.closest('[data-automation-id^="workExperience-"], [data-automation-id^="education-"], ' +
                          '[data-automation-id^="language-"], [data-automation-id^="certification-"], ' +
                          '[aria-labelledby$="-panel"]');
    let section = '';
    if (sec) {
      const h = sec.querySelector('h3, h4, h5');
      const filled = [...sec.querySelectorAll('input[type=text]')].map(i => i.value).filter(Boolean).slice(0, 2);
      section = ((h && h.innerText) || sec.getAttribute('data-automation-id')).trim() +
                (filled.length ? ' (' + filled.join(', ') + ')' : '');
    }
    const file = c.querySelector('input[type=file]');
    const radios = [...c.querySelectorAll('input[type=radio]')];
    const checks = [...c.querySelectorAll('input[type=checkbox]')];
    const ms = c.querySelector('[data-automation-id="multiselectInputContainer"]');
    const dateIns = [...c.querySelectorAll('[data-automation-id^="dateSection"] input, input[data-automation-id^="dateSection"]')];
    const ta = c.querySelector('textarea');
    const inp = c.querySelector('input[type=text], input[type=email], input[type=tel], input[type=number], input:not([type])');
    const lab = i => ((c.querySelector('label[for="' + i.id + '"]') || {}).innerText || i.value || '').trim();
    let f = {token: c.dataset.aa, aid, label, required, section, options: [], value: '',
             section_id: sec ? (sec.getAttribute('data-automation-id') || sec.getAttribute('aria-labelledby')) : ''};
    if (file) { f.type = 'file'; f.value = c.querySelector('[data-automation-id="file-upload-successful"], [data-automation-id="file-upload-item"]') ? 'x' : ''; }
    else if (dd) { f.type = 'select'; const t = dd.innerText.trim(); f.value = /^select one$/i.test(t) ? '' : t; }
    else if (ms) { f.type = 'select'; f.prompt = true; const s = c.querySelector('[data-automation-id="selectedItem"]'); f.value = s ? s.innerText.trim() : ''; }
    else if (radios.length) { f.type = 'select'; f.options = radios.map(lab); f.value = radios.some(r => r.checked) ? 'x' : ''; }
    else if (dateIns.length) { f.type = 'date'; f.parts = dateIns.map(i => i.getAttribute('data-automation-id') || ''); f.value = dateIns.every(i => i.value) ? 'x' : ''; }
    else if (checks.length > 1) { f.type = 'multiselect'; f.options = checks.map(lab); f.value = checks.some(x => x.checked) ? 'x' : ''; }
    else if (checks.length === 1) { f.type = 'boolean'; f.value = checks[0].checked ? 'x' : ''; f.options = [lab(checks[0])].filter(Boolean); }
    else if (ta) { f.type = 'textarea'; f.value = ta.value; }
    else if (inp) { f.type = 'text'; f.value = inp.value; }
    else return;
    out.push(f);
  });
  return out;
}
"""


_MARK_LISTBOXES = "() => document.querySelectorAll('[role=listbox]').forEach(e => e.setAttribute('data-aa-old', '1'))"

# Language levels as the profile says them -> Workday's words, best first.
LEVELS = {"native": ("native", "native or bilingual", "fluent", "expert", "advanced", "proficient"),
          "fluent": ("fluent", "native or bilingual", "expert", "advanced", "proficient"),
          "professional": ("full professional", "professional working", "professional", "advanced",
                           "proficient", "fluent"),
          "conversational": ("conversational", "intermediate", "limited working", "elementary")}
LEVEL_FIELDS = re.compile(r"^(comprehension|proficiency( level)?|reading|speaking|writing|overall)$", re.I)


def _norm_company(name: str) -> str:
    return re.sub(r"\(.*?\)|[^a-z0-9 ]", "", (name or "").lower()).strip()


def _title_for(company: str, profile: Dict) -> Optional[str]:
    """The job title you held at `company`: the profile's history first, then
    the resume (a title line sits right above its "Company, Place" line)."""
    want = _norm_company(company)
    if not want:
        return None
    for e in profile.get("experience") or []:
        have = _norm_company(e.get("company"))
        if have and (have.startswith(want) or want.startswith(have)) and e.get("title"):
            return e["title"]
    from .profile import resume_text
    lines = [l.strip() for l in (resume_text(profile) or "").splitlines()]
    for i, line in enumerate(lines[1:], 1):
        if _norm_company(line).startswith(want) and lines[i - 1] and not lines[i - 1].startswith(("\u2022", "-", "\ufffd")):
            return lines[i - 1]
    return None


def _section_rule(f: Dict, sec: Dict[str, str], profile: Dict) -> Optional[str]:
    """Answers that depend on the rest of the field's section."""
    label = f["label"].strip().lower()
    if label == "job title" and sec.get("company"):
        return _title_for(sec["company"], profile)
    if LEVEL_FIELDS.match(label) and sec.get("language") and f.get("options"):
        level = next((str(l.get("level", "")).lower() for l in profile.get("languages") or []
                      if str(l.get("language", "")).lower() == sec["language"].lower()), None)
        if not level:
            return None
        opts = {o.lower(): o for o in f["options"]}
        return next((opts[w] for w in LEVELS.get(level, ()) if w in opts), None)
    return None


def _sections(fields: List[Dict]) -> Dict[str, Dict[str, str]]:
    """{section: {"company": ..., "language": ...}} from the fields already filled."""
    out: Dict[str, Dict[str, str]] = {}
    for f in fields:
        key = f["label"].strip().lower()
        if f.get("section_id") and key in ("company", "language") and f["value"] and f["value"] != "x":
            out.setdefault(f["section_id"], {})[key] = f["value"]
    return out


def _options(page, c, prompt: bool) -> List[str]:
    """Open a Workday dropdown / prompt just long enough to read its choices."""
    try:
        if prompt:
            c.locator(A("multiselectInputContainer")).first.click()
            sel = f'{A("promptOption")}, {A("promptLeafNode")}'
        else:
            # Only the list this dropdown opens: the page also has role=option
            # chips (Skills, Field of Study) that are not its choices.
            page.evaluate(_MARK_LISTBOXES)
            c.locator('button[aria-haspopup="listbox"]').first.click()
            sel = '[role="listbox"]:not([data-aa-old]) [role="option"]'
        page.locator(sel).first.wait_for(timeout=5000)
        texts = [t.strip() for t in page.locator(sel).all_inner_texts() if t.strip()]
    except Exception:
        texts = []
    if prompt:
        _close_prompt(page)
    else:
        page.keyboard.press("Escape")
    return list(dict.fromkeys(texts))


def read_page(page, page_id: str) -> List[Dict]:
    fields = page.evaluate(_READ_JS, A(page_id))
    for f in fields:
        if f["type"] == "select" and not f["options"]:
            f["options"] = _options(page, page.locator(f'[data-aa="{f["token"]}"]'), f.get("prompt"))
    return fields


def blank_required(page, page_id: str) -> List[str]:
    """Labels of required fields still empty, read without opening dropdowns."""
    try:
        return [f["label"][:60] for f in page.evaluate(_READ_JS, A(page_id))
                if f["required"] and not f["value"]]
    except Exception:
        return []


def to_field(f: Dict, page_id: str, allow_terms: bool) -> Field:
    label = f["label"]
    if f["section"]:
        label = f"{f['section']} - {label}"
    kind = KINDS.get(f["aid"], "custom")
    ftype = f["type"]
    if ftype == "file":
        kind = "cover_letter" if re.search(r"cover", label, re.I) else "resume"
    section = ""
    if page_id in ("applyFlowVoluntaryDisclosuresPage", "applyFlowSelfIdentifyPage") \
            and not TERMS.search(f["aid"]) and ftype != "date" and kind == "custom":
        section, kind = "eeo", "eeo"
        if page_id == "applyFlowSelfIdentifyPage" and not re.search(r"disab", label, re.I):
            label = f"Disability status - {label}"
    options = [Option(o, o) for o in f["options"]]
    if TERMS.search(f["aid"]) and ftype == "boolean":
        ftype, section, kind = "consent", "", "custom"
        options = [Option("I agree", "I agree")] if allow_terms else []
    if page_id == "applyFlowSelfIdentifyPage" and f["aid"] == "name":
        kind = "full_name"
    return Field(id=f["token"], label=label, type=ftype, required=bool(f["required"]),
                 options=options, kind=kind, section=section)


def _workday_rule(f: Dict, profile: Dict) -> Optional[str]:
    """Workday-only questions with one right answer from the profile."""
    label, aid = f["label"].lower(), f["aid"]
    opts = f["options"]

    def pick(*wants):
        for w in wants:
            hit = [o for o in opts if w in o.lower()]
            if hit:
                return hit[0]
        return None
    if re.search(r"phone.?(device|type)", aid + label):
        return pick("mobile", "cell")
    if re.search(r"countryphonecode|country phone code", aid.lower() + label):
        return pick("united states of america", "united states")
    if aid in ("country", "countryRegion") or label.strip(" *") == "country":
        country = (workday_profile(profile).get("address") or {}).get("country") or "United States of America"
        return pick(country.lower(), "united states") or country
    if f.get("prompt") and (aid == "source" or re.search(r"how (did )?you (hear|find|learn)|referral source", label)):
        # Workday nests sites under categories; the filler searches for it.
        return ((profile.get("preferences") or {}).get("heard_about") or ["LinkedIn"])[0]
    if aid == "candidateIsPreviousWorker" or "previously worked for" in label:
        return pick("no")
    if "dateSignedOn" in aid or re.search(r"^date$|today.?s date|date signed", label):
        return dt.date.today().strftime("%m/%d/%Y")
    return None


def _listbox_pick(page, value: str) -> None:
    """The option in the list just opened: exact, then containing the answer,
    then the closest spelling (85%+). Names what was offered on a miss."""
    import difflib
    box = page.locator('[role="listbox"]:not([data-aa-old])')
    opts = box.get_by_role("option")
    try:
        opts.first.wait_for(state="visible", timeout=5000)
    except Exception:
        box = page.locator('[role="listbox"]:has([role="option"]:visible)').last
        opts = box.get_by_role("option")
    texts = [t.strip() for t in opts.all_inner_texts()]
    low = value.lower().strip()
    pick = next((t for t in texts if t.lower() == low), None)         or next((t for t in texts if low in t.lower()), None)
    if pick is None and texts:
        best = max(texts, key=lambda t: difflib.SequenceMatcher(None, t.lower(), low).ratio())
        if difflib.SequenceMatcher(None, best.lower(), low).ratio() >= 0.85:
            pick = best
    if pick is None:
        page.keyboard.press("Escape")
        raise ValueError(f"no '{value}' option; offered: {texts[:15]}")
    box.get_by_role("option", name=pick, exact=True).first.click(timeout=5000)


# ------------------------------------------------------------- page filling

def _fill(page, f: Dict, value) -> None:
    c = page.locator(f'[data-aa="{f["token"]}"]')
    _center(c.first)
    t = f["type"]
    if t == "file":
        c.locator("input[type=file]").set_input_files(str(value))
        page.locator(A("file-upload-successful")).first.wait_for(timeout=30000)
    elif t in ("text", "textarea"):
        box = c.locator("textarea" if t == "textarea" else "input").first
        box.fill(str(value))
        box.press("Tab")
    elif t == "select" and f.get("prompt"):
        exact = re.compile(rf"^\s*{re.escape(str(value))}\s*$", re.I)
        c.locator(A("multiselectInputContainer")).first.click()
        opts = page.locator(f'{A("promptOption")}, {A("promptLeafNode")}').filter(has_text=exact)
        if not opts.count():
            # Not on the first level (LinkedIn under "Social Media"): search for it.
            box = c.locator(f'input{A("searchBox")}, input').first
            box.fill(str(value))
            box.press("Enter")
            opts = page.locator(f'{A("promptOption")}, {A("promptLeafNode")}').filter(has_text=exact)
            try:
                opts.first.wait_for(state="visible", timeout=2000)
            except Exception:
                pass
        if not opts.count():
            near = page.locator(f'{A("promptOption")}, {A("promptLeafNode")}').filter(
                has_text=re.compile(re.escape(str(value)), re.I))
            post = near.filter(has_text=re.compile(r"job|post", re.I))
            opts = post if post.count() else near
        if not opts.count():
            import difflib
            every = page.locator(f'{A("promptOption")}, {A("promptLeafNode")}')
            texts = [t.strip() for t in every.all_inner_texts()]
            best = max(texts, key=lambda t: difflib.SequenceMatcher(None, t.lower(), str(value).lower()).ratio(),
                       default="")
            if best and difflib.SequenceMatcher(None, best.lower(), str(value).lower()).ratio() >= 0.85:
                opts = every.filter(has_text=re.compile(rf"^\s*{re.escape(best)}\s*$"))
        if not opts.count():
            offered = [t.strip() for t in page.locator(
                f'{A("promptOption")}, {A("promptLeafNode")}').all_inner_texts() if t.strip()][:15]
            page.keyboard.press("Escape")
            raise ValueError(f"no '{value}' choice; offered: {offered}")
        opts.first.click()
        if not c.locator(A("selectedItem")).count():
            # A category opened a sub-list: only the leaf that is the answer,
            # never whichever happens to come first.
            leaves = page.locator(A("promptLeafNode")).filter(has_text=exact)
            if not leaves.count():
                page.keyboard.press("Escape")
                raise ValueError(f"'{value}' opened a sub-list with no '{value}' choice")
            leaves.first.click()
        _close_prompt(page)
    elif t == "select" and c.locator('button[aria-haspopup="listbox"]').count():
        if page.locator('[role="listbox"]:has([role="option"]:visible)').count():
            page.keyboard.press("Escape")
            page.wait_for_timeout(300)
        page.evaluate(_MARK_LISTBOXES)
        btn = c.locator('button[aria-haspopup="listbox"]').first
        btn.click()
        try:
            _listbox_pick(page, str(value))
        except ValueError:
            page.keyboard.press("Escape")
            btn.focus()
            page.keyboard.press("Enter")
            page.wait_for_timeout(400)
            page.keyboard.type(str(value)[:15], delay=60)
            page.keyboard.press("Enter")
            page.wait_for_timeout(400)
            if str(value).lower() not in (btn.get_attribute("aria-label") or btn.inner_text() or "").lower():
                raise
        page.wait_for_timeout(300)
    elif t == "select":                                    # radio group
        radio = c.get_by_label(str(value), exact=True).first
        if not radio.count():
            raise ValueError(f"'{value}' choice not on the page yet")
        try:
            radio.check(timeout=5000)
        except Exception:
            # Workday hides the input under a styled label: click the label.
            label = c.locator("label").filter(
                has_text=re.compile(rf"^\s*{re.escape(str(value))}\s*$", re.I)).first
            try:
                label.click(timeout=5000)
            except Exception:
                radio.evaluate("e => e.click()", timeout=5000)
            if not radio.is_checked():
                raise ValueError(f"radio '{value}' would not select")
    elif t == "multiselect":
        for v in (value if isinstance(value, list) else [value]):
            c.get_by_label(str(v), exact=True).first.check()
    elif t in ("boolean", "consent"):
        if str(value).lower() not in ("no", "false", ""):
            c.locator("input[type=checkbox]").first.check()
    elif t == "date":
        nums = re.findall(r"\d+", str(value))
        if len(nums) == 1 and len(nums[0]) == 4:
            nums = ["01", nums[0]] if any("Month" in p for p in f.get("parts") or []) else nums
        by_part = {}
        for p in f.get("parts") or []:
            key = "Month" if "Month" in p else "Day" if "Day" in p else "Year"
            by_part[p] = key
        order = {"Month": 0, "Day": 1, "Year": 2} if len(nums) == 3 else {"Month": 0, "Year": 1}
        for p, key in by_part.items():
            if key in order and order[key] < len(nums):
                _date_part(c, p, nums[order[key]])


_DATES = re.compile(r"^(\d{1,2})/(\d{4})\s*[-–]\s*(?:(\d{1,2})/(\d{4})|present|current)$", re.I)
_MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug",
                                         "sep", "oct", "nov", "dec"), 1)}


def _month_year(text: str):
    """"Jun 2025" / "06/2025" / "2016" -> ("06", "2025"); "Present" -> None."""
    m = re.search(r"([A-Za-z]{3})[a-z]*\.?\s+(\d{4})", text or "")
    if m and m.group(1).lower() in _MONTHS:
        return f"{_MONTHS[m.group(1).lower()]:02d}", m.group(2)
    m = re.search(r"(\d{1,2})/(\d{4})", text or "")
    if m:
        return f"{int(m.group(1)):02d}", m.group(2)
    m = re.search(r"\b(\d{4})\b", text or "")
    return ("01", m.group(1)) if m else None


def resume_jobs(profile: Dict) -> List[Dict]:
    """Your jobs as the resume the employer receives lists them: a title line,
    a "Company, Place" line, a "MM/YYYY - MM/YYYY" line, then bullets. Falls
    back to the profile's history when the resume can't be read that way."""
    from .profile import resume_text
    lines = [l.strip() for l in (resume_text(profile) or "").splitlines()]
    jobs: List[Dict] = []
    for i, line in enumerate(lines):
        m = _DATES.match(line)
        if not m or i < 2:
            continue
        where = lines[i - 1]
        company, _, location = where.partition(", ") if ", " in where else (where, "", "")
        jobs.append({"title": lines[i - 2], "company": company.strip(), "location": location.strip(),
                     "start": (f"{int(m.group(1)):02d}", m.group(2)),
                     "end": (f"{int(m.group(3)):02d}", m.group(4)) if m.group(3) else None,
                     "bullets": []})
    if jobs:
        # Bullets run from a job's dates to the next job's title line.
        starts = [i for i, l in enumerate(lines) if _DATES.match(l)] + [len(lines) + 2]
        for job, (a, b) in zip(jobs, zip(starts, starts[1:])):
            body, stop = [], b - 2
            for l in lines[a + 1:stop]:
                if re.match(r"^[A-Z][A-Z &/]{3,}$", l):          # next heading (EDUCATION)
                    break
                if l[:1] in ("•", "�", "-", "*"):
                    body.append(l[1:].strip())
                elif body and l:
                    body[-1] += " " + l
            job["bullets"] = body
        return jobs
    out = []
    for e in profile.get("experience") or []:
        out.append({"title": e.get("title", ""), "company": e.get("company", ""),
                    "location": e.get("location", ""), "start": _month_year(e.get("start")),
                    "end": None if re.search(r"present|current", str(e.get("end")), re.I) else _month_year(e.get("end")),
                    "bullets": list(e.get("bullets") or [])})
    return out


def _panels(page, section: str):
    """The entries already in a My Experience section ("Work-Experience")."""
    return page.locator(f'[aria-labelledby^="{section}-"][aria-labelledby$="-panel"]')


def _add_entry(page, section: str):
    """Click the section's Add / Add Another; returns the new entry's panel."""
    n = _panels(page, section).count()
    add = page.locator(f'[aria-labelledby="{section}-section"] {A("add-button")}').first
    _center(add)
    add.click()
    panel = page.locator(f'[aria-labelledby="{section}-{n + 1}-panel"]')
    panel.first.wait_for(timeout=10000)
    return panel.first


def _date_part(field, part: str, val: str) -> None:
    """Type one part of a Workday date. The real input is a zero-size box
    under its "MM" / "YYYY" label, which takes the click; click the label."""
    shown = field.locator(A(part.replace("-input", "-display"))).first
    box = field.locator(f'{A(part)}, {A(part)} input').first
    target = shown if shown.count() else box
    if not target.count():
        return
    _center(target)
    target.click()
    box.page.keyboard.type(val, delay=40)


def _center(loc) -> None:
    """Scroll a control to mid-screen: Workday's sticky footer (Back / Save
    and Continue) covers whatever sits at the bottom edge and eats the click."""
    try:
        loc.evaluate("e => e.scrollIntoView({block: 'center'})")
    except Exception:
        pass


def _type_in(panel, aid: str, text: str) -> None:
    box = panel.locator(f'{A("formField-" + aid)} textarea, {A("formField-" + aid)} input').first
    if text and box.count():
        box.fill(text)
        box.press("Tab")


def _date_in(panel, aid: str, my) -> None:
    if not my:
        return
    field = panel.locator(A("formField-" + aid))
    for part, val in (("dateSectionMonth-input", my[0]), ("dateSectionYear-input", my[1])):
        _date_part(field, part, val)


def _choose_in(page, panel, aid: str, value: str) -> bool:
    btn = panel.locator(f'{A("formField-" + aid)} button[aria-haspopup="listbox"]').first
    if not btn.count():
        return False
    _center(btn)
    page.evaluate(_MARK_LISTBOXES)
    btn.click()
    opt = page.locator('[role="listbox"]:not([data-aa-old])').get_by_role("option", name=value, exact=True)
    if not opt.count():
        page.keyboard.press("Escape")
        return False
    opt.first.click()
    return True


def add_missing_entries(page, ctx: Context, res: Result) -> None:
    """My Experience came up blank (a saved draft skips the resume parse):
    add your jobs and languages from the resume and profile. Sections that
    already have entries are left as they are."""
    if not _panels(page, "Work-Experience").count():
        for job in resume_jobs(ctx.profile):
            panel = _add_entry(page, "Work-Experience")
            _type_in(panel, "jobTitle", job["title"])
            _type_in(panel, "companyName", job["company"])
            _type_in(panel, "location", job["location"])
            if not job["end"]:
                box = panel.locator(f'{A("formField-currentlyWorkHere")} input[type=checkbox]').first
                _center(box)
                box.check()
            _date_in(panel, "startDate", job["start"])
            _date_in(panel, "endDate", job["end"])
            desc = ""
            for b in job["bullets"]:                    # whole bullets only, under the 2000 limit
                if len(desc) + len(b) + 3 > 2000:
                    break
                desc += ("\n" if desc else "") + f"- {b}"
            _type_in(panel, "roleDescription", desc)
            res.answers.append(Answer(f"work:{job['company']}", "Work Experience",
                                      "text", "experience", f"{job['title']}, {job['company']}",
                                      "materials", False))
    if ctx.profile.get("education") and not _panels(page, "Education").count() and \
            page.locator(f'[aria-labelledby="Education-section"] {A("add-button")}').count():
        _add_entry(page, "Education")
    has_languages = page.locator(f'[aria-labelledby="Languages-section"] {A("add-button")}').count()
    if has_languages and not _panels(page, "Languages").count():
        for lang in ctx.profile.get("languages") or []:
            panel = _add_entry(page, "Languages")
            if not _choose_in(page, panel, "language", str(lang.get("language"))):
                panel.locator(A("panel-set-delete-button")).first.click() if \
                    panel.locator(A("panel-set-delete-button")).count() else None
                continue
            if str(lang.get("level", "")).lower() in ("native", "fluent"):
                box = panel.locator(f'{A("formField-nativeLanguage")} input[type=checkbox], '
                                    'input[type=checkbox]').first
                if box.count():
                    box.check()
            res.answers.append(Answer(f"lang:{lang.get('language')}", "Language", "select",
                                      "language", lang.get("language"), "profile", False))


def _clear_bad_linkedin(page) -> None:
    """Clear incomplete optional LinkedIn links after resume parsing."""
    try:
        boxes = page.locator('[data-automation-id*="linkedin" i] input, input[id*="linkedin" i]').all()
        boxes += page.get_by_label(re.compile("linkedin", re.I)).all()
        for box in boxes:
            val = (box.input_value() or "").strip()
            if val and box.get_attribute("aria-required") != "true":
                box.fill("")
                box.press("Tab")
    except Exception:
        pass                                    # a page without the box has nothing to clear


def _empty_review(page, profile: Dict) -> Optional[str]:
    """A Review section that is blank though your profile has it."""
    text = page.inner_text("body")[:30000]
    checks = (("work experience", "Work Experience", profile.get("experience")),
              ("education", "Education", profile.get("education")))
    for name, heading, have in checks:
        if have and re.search(rf"^\s*{heading}\s*\n\s*No Response\s*$", text, re.I | re.M):
            return name
    return None


def _close_prompt(page) -> None:
    """Close the option list before interacting with fields below it."""
    opts = page.locator(f'{A("promptOption")}, {A("promptLeafNode")}')
    for _ in range(3):
        page.keyboard.press("Escape")
        if not (opts.count() and opts.first.is_visible()):
            return
    try:
        page.locator("h2, h1").first.click(timeout=1000)  # click away
    except Exception:
        pass  # Empty/non-interactive headings should not block the wizard.


def fill_page(page, page_id: str, ctx: Context, schema: FormSchema, res: Result,
              required_only: bool = False, snap: int = 0) -> None:
    """Answer every visible field on one wizard page, re-reading after each
    pass because some answers reveal follow-up fields (country -> state)."""
    wprof = workday_profile(ctx.profile)
    try:
        page.wait_for_function(
            "() => !/(^|\\n)\\s*Loading\\s*($|\\n)/.test(document.body.innerText)", timeout=15000)
    except Exception:
        pass                                    # still loading: read what is there
    if page_id == "applyFlowMyExpPage" and not required_only:
        add_missing_entries(page, ctx, res)
        _clear_bad_linkedin(page)
    tried = set()
    for _ in range(4):
        seen = read_page(page, page_id)
        if snap:
            # Dropdown choices exist only while a list is open: keep the ones
            # just read on each field, so the saved screen has them.
            page.evaluate("""(opts) => opts.forEach(([t, o]) => {
                const c = document.querySelector(`[data-aa="${t}"]`);
                if (c) c.setAttribute('data-snap-options', JSON.stringify(o)); })""",
                          [[f["token"], f["options"]] for f in seen if f["type"] == "select" and f["options"]])
            snapshot(page, ctx, snap, page_id)
            snap = 0
        for f in seen:
            # Resume autofill sometimes types the name in capitals ("ALEX"):
            # put back the profile's spelling.
            kind = KINDS.get(f["aid"])
            want = _profile_value(kind, wprof) if kind in ("first_name", "last_name") else None
            if want and f["value"] and f["value"] != want and f["value"].lower() == want.lower():
                _fill(page, f, want)
        fields = [f for f in seen if not f["value"] and f["token"] not in tried
                  and (f["required"] or not required_only)
                  and not (not f["required"] and re.search(r"linkedin", f"{f['aid']} {f['label']}", re.I))]
        secs = _sections(seen)
        if not fields:
            return
        by_token = {f["token"]: f for f in fields}
        todo = []
        for f in fields:
            tried.add(f["token"])
            ruled = _workday_rule(f, wprof) or _section_rule(f, secs.get(f.get("section_id"), {}), wprof)
            if ruled:
                _fill(page, f, ruled)
                res.answers.append(Answer(f["token"], f["label"], f["type"], "custom", ruled,
                                          "rule", f["required"]))
            elif f["type"] == "file" and not re.search(r"cover", f["label"], re.I):
                _fill(page, f, ctx.resume_path)
                res.answers.append(Answer(f["token"], f["label"], "file", "resume",
                                          ctx.resume_path, "materials", f["required"]))
            else:
                todo.append(to_field(f, page_id, ctx.accept_notices))
        if not todo:
            continue
        page_schema = FormSchema(ats="workday", url=schema.url, apply_url=page.url, live=True,
                                 title=schema.title, company=schema.company,
                                 location=schema.location,
                                 description_html=schema.description_html, fields=todo)
        pl = ctx.plan_page(page_schema)
        if pl.flagged:
            raise HandOff("trick question flagged, not sent: " + "; ".join(f.label[:120] for f in pl.flagged),
                          hold="you")
        if pl.missing:
            raise NeedsAnswers(pl.missing)
        given = [a for a in pl.answers if a.value not in (None, "", []) and a.question_id in by_token]
        texts = [a for a in given if by_token[a.question_id]["type"] in ("text", "textarea")
                 and not isinstance(a.value, list)]
        # Choices first (one can reveal a text box), then every text answer in one call.
        for a in [a for a in given if a not in texts]:
            _put(page, by_token[a.question_id], a, res)
        done, retry, absent = executor.fill_texts(page, "workday", texts)
        res.answers += done
        for a in retry + [a for a in absent if a.required]:
            _put(page, by_token[a.question_id], a, res)       # typed one by one, then Tab


def _put(page, f: Dict, a: Answer, res: Result) -> None:
    try:
        _fill(page, f, a.value)
        res.answers.append(a)
    except Exception as e:
        res.errors.append(f"{a.question_text[:60]}: {type(e).__name__}: {str(e)[:100]}")


# ----------------------------------------------------------------- accounts

def _visible(page, sel: str) -> bool:
    loc = page.locator(sel)
    try:
        return loc.count() > 0 and loc.first.is_visible()
    except Exception:
        return False


def _press(page, aid: str, timeout: int = 30000) -> str:
    """Workday lays an invisible click_filter over its submit buttons."""
    btn = page.locator(A(aid)).first
    overlay = btn.locator(f'xpath=..//*[@data-automation-id="click_filter"]')
    has_overlay = overlay.count() > 0
    try:
        (overlay.first if has_overlay else btn).click(timeout=min(timeout, 10000))
    except Exception:
        (overlay.first if has_overlay else btn).evaluate("e => e.click()")
        return "script"
    return "click_filter" if has_overlay else "button"


def _errors(page) -> List[str]:
    try:
        return [t.strip() for t in page.locator(f'{A("errorMessage")}, [role="alert"]').all_inner_texts()
                if t.strip() and not re.search(r"success", t, re.I)]
    except Exception:
        return []


def _account(page, schema: FormSchema, ctx: Context, res: Result) -> None:
    """Save the new account before signup so retries can reuse its password."""
    host = schema.meta["host"]
    res.account_host = host
    acct = accounts.get(ctx.conn, host)
    if acct and acct["status"] == "needs_you":
        raise HandOff(f"{schema.company}'s Workday account needs you: {acct.get('note') or ''}", hold="you")
    if acct and acct["status"] == "verified":
        _sign_in_or_verify(page, schema, ctx, acct)
        return
    if not acct and not ctx.allow_accounts:
        raise HandOff(f"{schema.company} uses Workday and needs an account; "
                      "account creation is off in Settings > Tuning", hold="you")
    half_made = acct is not None
    _say(ctx, "signing up again (earlier sign-up not confirmed)" if half_made else "creating account")
    email = (acct or {}).get("email") or ctx.account_email or ctx.profile["contact"]["email"]
    acct = accounts.create(ctx.conn, host, "workday", schema.company, email)
    since = _now()
    if not _open_sign_up(page):
        _say(ctx, "create-account form did not appear")
        if half_made:                   # the last sign-up may have gone through
            _sign_in_or_verify(page, schema, ctx, acct, retried_sign_up=True)
            return
        raise HandOff("Workday's create-account form did not appear")
    _shot(page, ctx, "1-before-sign-up")
    _fill_sign_up(page, email, acct["password"])
    _shot(page, ctx, "2-after-sign-up")
    err = _errors(page)
    _say(ctx, f"sign-up sent; errors: {err[:2] or 'none'}; create form still up: "
              f"{_visible(page, A('createAccountSubmitButton'))}")
    if err and _visible(page, A("createAccountSubmitButton")):
        note = err[0][:200]
        if re.search(r"already|exists|in use", note, re.I):
            if half_made:               # made on the last run; its password is ours
                _sign_in_or_verify(page, schema, ctx, acct, retried_sign_up=True)
                return
            if _reset_password(page, schema, ctx, acct):
                return
            note = (f"An account for {email} already exists here and the password reset "
                    "didn't go through. Reset it on the site, then save it in Settings > Accounts.")
        accounts.update(ctx.conn, host, status="needs_you", note=note)
        raise HandOff(f"Couldn't create the Workday account at {schema.company}: {note}", hold="you")
    if _visible(page, A("createAccountSubmitButton")):
        _say(ctx, "sign-up form still up; page says: "
                  + re.sub(r"\s+", " ", page.locator(A("signInContent")).first.inner_text()
                           if page.locator(A("signInContent")).count() else "")[:240])
        if half_made:
            _sign_in_or_verify(page, schema, ctx, acct, retried_sign_up=True)
            return
    try:
        _verify_by_mail(page, schema, ctx, host, acct.get("created_at") if half_made else since, email)
    except HandOff:
        if half_made and _reset_password(page, schema, ctx, acct):
            return
        raise
    _say(ctx, "activation link followed")
    accounts.update(ctx.conn, host, status="verified", note="", last_used_at=_now())


def _shot(page, ctx: Context, name: str) -> None:
    """A picture of the account screen next to the saved screens, for the
    steps a log line can't explain. Password boxes are masked by the page."""
    if not ctx.snapshot_dir:
        return
    try:
        os.makedirs(ctx.snapshot_dir, exist_ok=True)
        page.screenshot(path=os.path.join(ctx.snapshot_dir, f"account-{name}.png"), full_page=True)
    except Exception:
        pass


def _say(ctx: Context, msg: str) -> None:
    """A line in the runner's log (never values typed into the form)."""
    if ctx.progress:
        try:
            ctx.progress(f"account: {msg}")
        except Exception:
            pass


def _tap(page, aid: str) -> None:
    """Activate the Workday button after waiting for an overlay."""
    try:
        _press(page, aid, timeout=8000)
    except Exception:
        page.locator(A(aid)).first.evaluate("e => e.click()")
    settle(page, 2500, quiet_ms=200)


def _open_sign_up(page) -> bool:
    """Get to the create-account form: some tenants open on a sign-in chooser
    (Apple / Google / "Sign in with email"), then a sign-in form whose
    "Create Account" link leads to it. Each step waits for the next screen."""
    for _ in range(3):
        if _visible(page, A("createAccountSubmitButton")):
            return True
        for aid in ("createAccountLink", "SignInWithEmailButton"):
            if _visible(page, A(aid)):
                _tap(page, aid)
                break
        else:
            settle(page, 2000)
    return _visible(page, A("createAccountSubmitButton"))


def _verify_by_mail(page, schema: FormSchema, ctx: Context, host: str, since: str, email: str) -> None:
    mail = ctx.wait_mail(host, since, email)
    if not mail:
        accounts.update(ctx.conn, host, status="needs_you",
                        note="The verification email didn't arrive within 5 minutes.")
        raise HandOff(f"Waiting on {schema.company}'s Workday verification email", hold="you")
    if "link" in mail:
        page.goto(mail["link"], wait_until="domcontentloaded", timeout=60000)
        settle(page, 3000)
        page.goto(schema.meta["posting_url"] + "/apply", wait_until="domcontentloaded",
                  timeout=60000)
    else:
        box = page.get_by_label(re.compile("code", re.I)).first
        box.fill(mail["code"])
        box.press("Enter")
        settle(page, 3000)


def _sign_in_or_verify(page, schema: FormSchema, ctx: Context, acct: Dict, retried_sign_up: bool = False) -> None:
    """Sign in. A refusal on an account we made is usually one whose activation
    email was never opened (Workday says "wrong email or password" either way):
    follow the link from the inbox and sign in again. If no email came, the
    sign-up never took, so sign up again with the saved password."""
    host = schema.meta["host"]
    since = _now()
    _say(ctx, "signing in")
    try:
        _sign_in(page, acct)
    finally:
        _shot(page, ctx, "3-after-sign-in")
    err = _errors(page)
    _say(ctx, f"signed in; errors: {err[:2] or 'none'}")
    if err and (VERIFY_TEXT.search(" ".join(err)) or acct.get("status") != "verified"):
        _say(ctx, "looking for the activation email")
        try:
            _verify_by_mail(page, schema, ctx, host, acct.get("created_at") or since, acct["email"])
            _say(ctx, "activation link followed; signing in again")
            settle(page, 3000)
            if _visible(page, A("email")) or _visible(page, A("SignInWithEmailButton")) or                     _visible(page, A("signInLink")):
                _sign_in(page, acct)
            err = _errors(page)
        except HandOff:
            pass                        # no email: fall through to signing up again
    if err and re.search(r"wrong email|incorrect|password", " ".join(err), re.I)             and not retried_sign_up and _open_sign_up(page):
        _say(ctx, "signing up again with the saved password")
        _fill_sign_up(page, acct["email"], acct["password"])
        err = _errors(page) if _visible(page, A("createAccountSubmitButton")) else []
        if not err:
            try:
                _verify_by_mail(page, schema, ctx, host, since, acct["email"])
            except HandOff:
                if _reset_password(page, schema, ctx, acct):
                    return
                raise
    if err and (_visible(page, A("password")) or _visible(page, A("createAccountSubmitButton"))):
        if re.search(r"wrong email|incorrect|password|already|exists", " ".join(err), re.I) \
                and _reset_password(page, schema, ctx, acct):
            return
        accounts.update(ctx.conn, host, status="needs_you", note=f"Sign-in failed: {err[0][:150]}")
        raise HandOff(f"Workday sign-in failed at {schema.company}: {err[0][:150]}", hold="you")
    accounts.update(ctx.conn, host, status="verified", note="", last_used_at=_now())


def _click_named(page, aids, name) -> bool:
    """Click the first visible button by automation id, else by its name."""
    for aid in aids:
        if _visible(page, A(aid)):
            _tap(page, aid)
            return True
    btn = page.get_by_role("button", name=name)
    if btn.count() == 0:
        btn = page.get_by_role("link", name=name)
    if btn.count() == 0 or not btn.first.is_visible():
        return False
    try:
        btn.first.click(timeout=8000)
    except Exception:
        btn.first.evaluate("e => e.click()")
    settle(page, 2500, quiet_ms=200)
    return True


def _reset_password(page, schema: FormSchema, ctx: Context, acct: Dict) -> bool:
    """Forgot password -> reset link from the inbox -> a new generated password,
    saved before it is sent, then sign in. False when any step doesn't show."""
    if not ctx.allow_accounts or not acct or getattr(ctx, "reset_done", False):
        return False
    ctx.reset_done = True               # once per run: a refused new password hands off
    host = schema.meta["host"]
    _say(ctx, "resetting the password")
    try:
        if not _visible(page, A("forgotPasswordLink")):
            for aid in ("signInLink", "SignInWithEmailButton"):
                if _visible(page, A(aid)):
                    _tap(page, aid)
                    break
        since = _now()
        if not _click_named(page, ["forgotPasswordLink"], re.compile(r"forgot", re.I)):
            _say(ctx, "no forgot-password link")
            return False
        page.locator(A("email") + ":visible").first.fill(acct["email"], timeout=10000)
        if not _click_named(page, ["resetPasswordSubmitButton", "forgotPasswordSubmitButton"],
                            re.compile(r"reset|submit|send|continue", re.I)):
            _say(ctx, "no reset button")
            return False
        _shot(page, ctx, "4-reset-requested")
        mail = ctx.wait_mail(host, since, acct["email"], link_pattern=mailbox.RESET_LINK)
        if not mail or "link" not in mail:
            _say(ctx, "no reset email")
            return False
        page.goto(mail["link"], wait_until="domcontentloaded", timeout=60000)
        settle(page, 3000)
        boxes = page.locator('input[type="password"]:visible')
        boxes.first.wait_for(state="visible", timeout=15000)
        new = accounts.generate_password()
        accounts.update(ctx.conn, host, password=new, status="created",
                        note="password reset sent", last_used_at=_now())
        for i in range(boxes.count()):
            boxes.nth(i).fill(new)
        if not _click_named(page, ["resetPasswordSubmitButton", "changePasswordSubmitButton"],
                            re.compile(r"reset|submit|save|change|update|continue", re.I)):
            page.keyboard.press("Enter")
            settle(page, 3000)
        _shot(page, ctx, "5-after-reset")
        accounts.update(ctx.conn, host, status="verified", note="password reset", last_used_at=_now())
        _say(ctx, "password reset; signing in from the posting")
        page.goto(schema.meta["posting_url"] + "/apply", wait_until="domcontentloaded", timeout=60000)
        settle(page, 3000)
        return True
    except HandOff:
        raise
    except Exception as exc:
        _say(ctx, f"reset failed: {str(exc)[:120]}")
        return False


def _fill_sign_up(page, email: str, password: str) -> None:
    page.locator(A("email") + ":visible").first.fill(email)
    page.locator(A("password") + ":visible").first.fill(password)
    if _visible(page, A("verifyPassword")):
        page.locator(A("verifyPassword")).first.fill(password)
    if _visible(page, A("createAccountCheckbox")):
        box = page.locator(A("createAccountCheckbox")).first
        try:
            box.check(timeout=8000)
        except Exception:
            box.evaluate("e => { if (!e.checked) e.click(); }")
    _press(page, "createAccountSubmitButton")
    settle(page, 4000)
    _gone(page, "createAccountSubmitButton")


def _gone(page, aid: str, ms: int = 15000) -> None:
    """Wait for the visible Workday screen to change."""
    try:
        page.locator(A(aid) + ":visible").first.wait_for(state="hidden", timeout=ms)
    except Exception:
        pass                            # still there: an error, read by the caller


def _sign_in(page, acct: Dict) -> None:
    if not _visible(page, A("signInSubmitButton")):
        for aid in ("SignInWithEmailButton", "signInLink"):
            if _visible(page, A(aid)):
                _tap(page, aid)
                break
    # Wait for the actual visible sign-in fields, not a fixed sleep. Workday
    # can render a hidden email input before the interactive form appears.
    email = page.locator(A("email") + ":visible").first
    password = page.locator(A("password") + ":visible").first
    email.wait_for(state="visible", timeout=10000)
    email.fill(acct["email"], timeout=5000)
    if not _visible(page, A("password")) and _visible(page, A("signInSubmitButton")):
        # Some Workday tenants split sign-in into email, then password.
        _press(page, "signInSubmitButton", timeout=5000)
        settle(page, 1500, quiet_ms=150)
    password.wait_for(state="visible", timeout=10000)
    password.fill(acct["password"], timeout=5000)
    _press(page, "signInSubmitButton")
    settle(page, 4000)
    _gone(page, "signInSubmitButton")


def _now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


# --------------------------------------------------------------------- run

def _state(page, notice_gone: bool = False) -> str:
    for cid in CONFIRM_IDS:
        if _visible(page, A(cid)):
            return "confirmed"
    if not notice_gone and _visible(page, A("legalNoticeAcceptButton")):
        return "legal_notice"
    # Some tenants' sign-in/create-account pages lack the usual automation ids;
    # a visible password box still means Workday wants an account.
    if any(_visible(page, A(x)) for x in ("createAccountSubmitButton", "signInSubmitButton",
                                         "SignInWithEmailButton")) or \
            _visible(page, f'input{A("password")}') or _visible(page, 'input[type="password"]'):
        return "auth"
    for pid in FORM_PAGES + ("applyFlowReviewPage", "applyFlowAutoFillPage"):
        if _visible(page, A(pid)):
            return pid
    if _visible(page, A("applyManually")) or _visible(page, A("autofillWithResume")):
        return "choose"
    if _visible(page, A("adventureButton")):
        return "posting"
    if _visible(page, A("applyFlowLoadingPage")):
        return "loading"
    if re.search(r"something went wrong", page.inner_text("body")[:3000], re.I):
        return "site_error"
    return "unknown"


# The page as it looks, without scripts, typed values or anything hidden:
# hidden elements are marked inline, since the stylesheets don't come along.
_SNAPSHOT_JS = r"""() => {
  const all = [...document.querySelectorAll('body *')];
  const hidden = all.filter(e => !(e.offsetWidth || e.offsetHeight || e.getClientRects().length));
  hidden.forEach(e => e.setAttribute('data-snap-hidden', '1'));
  const doc = document.documentElement.cloneNode(true);
  hidden.forEach(e => e.removeAttribute('data-snap-hidden'));
  doc.querySelectorAll('script, noscript, iframe, link, style, svg, img').forEach(e => e.remove());
  doc.querySelectorAll('[data-snap-hidden]').forEach(e => {
    e.removeAttribute('data-snap-hidden'); e.setAttribute('style', 'display:none'); });
  doc.querySelectorAll('input').forEach(e => { if (!['radio', 'checkbox'].includes(e.type)) e.setAttribute('value', ''); });
  doc.querySelectorAll('textarea').forEach(e => { e.textContent = ''; });
  doc.querySelectorAll('[data-aa]').forEach(e => e.removeAttribute('data-aa'));
  return '<!doctype html>' + doc.outerHTML;
}"""


def snapshot(page, ctx: "Context", n: int, state: str) -> None:
    """Save this screen for offline replay. Never fails the run."""
    if not ctx.snapshot_dir:
        return
    try:
        html = page.evaluate(_SNAPSHOT_JS)
        for secret in sorted({s for s in ctx.redact if s and len(s) >= 3}, key=len, reverse=True):
            html = re.sub(re.escape(secret), "[redacted]", html, flags=re.I)
        os.makedirs(ctx.snapshot_dir, exist_ok=True)
        with open(os.path.join(ctx.snapshot_dir, f"{n:02d}-{state}.html"), "w", encoding="utf-8") as f:
            f.write(html)
    except Exception:
        pass


def settle(page, cap_ms: int, quiet_ms: int = 400) -> None:
    """Wait until the page stops changing for quiet_ms, at most cap_ms: the
    fixed pauses this replaced were mostly idle once the page had rendered."""
    try:
        page.evaluate("""([cap, quiet]) => new Promise(done => {
            let t; const end = setTimeout(fin, cap);
            const mo = new MutationObserver(() => { clearTimeout(t); t = setTimeout(fin, quiet); });
            function fin() { mo.disconnect(); clearTimeout(t); clearTimeout(end); done(); }
            mo.observe(document, {subtree: true, childList: true, attributes: true, characterData: true});
            t = setTimeout(fin, quiet);
        })""", [cap_ms, quiet_ms])
    except Exception:                    # navigated mid-wait, or no page yet
        page.wait_for_timeout(cap_ms)


def _wait_advance(page, states, before: str, seconds: float):
    """Wait for a screen other than `before` ('error' when an alert shows).
    Next can navigate; the wait then dies with "execution context was
    destroyed" in under a second, so wait again on the new page."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            return page.wait_for_function("""([ids, before]) => {
            const visible = e => !!(e && (e.offsetWidth || e.offsetHeight || e.getClientRects().length));
            const error = [...document.querySelectorAll('[data-automation-id="errorMessage"], [role="alert"]')]
                .some(e => visible(e) && (e.innerText || '').trim() && !/success/i.test(e.innerText));
            if (error) return 'error';
            return ids.find(id => id !== before &&
                visible(document.querySelector(`[data-automation-id="${id}"]`))) || false;
        }""", arg=[states, before],
                timeout=max(1000, int((deadline - time.monotonic()) * 1000))).json_value()
        except Exception as e:
            if time.monotonic() >= deadline or not re.search(r"context|navigat|detached", str(e), re.I):
                raise
            page.wait_for_timeout(500)


def _next(page, progress: Optional[Callable[[str], None]] = None, why: str = "") -> None:
    """Click the footer's Next and wait for a different screen. `why` (blank
    required fields, fill errors) goes into the handoff if it does not move."""
    before = _state(page)
    states = [*FORM_PAGES, "applyFlowReviewPage", "applyFlowAutoFillPage", "applyFlowLoadingPage", *CONFIRM_IDS]
    traffic = []
    started = time.monotonic()

    def note(message: str) -> None:
        if progress:
            try:
                progress(message)
            except Exception:
                pass

    def on_request(req):
        if req.resource_type in ("xhr", "fetch"):
            traffic.append(f"{req.method} {urlsplit(req.url).hostname or 'unknown'}")

    def on_response(resp):
        if resp.request.resource_type in ("xhr", "fetch") and resp.status >= 400:
            traffic.append(f"HTTP {resp.status} {urlsplit(resp.url).hostname or 'unknown'}")

    page.on("request", on_request)
    page.on("response", on_response)
    try:
        try:
            # Workday tenants may put a click_filter over the actual footer button.
            click_target = _press(page, "pageFooterNextButton", timeout=10000)
            click_method = f"footer {click_target}"
        except Exception:
            # The button's automation id changed or is hidden: Harness picks it by
            # its text (harness_features.navigator), else finds it on a screenshot.
            if click_by_choice(
                    page,
                    "Go to the next page of this job application (Next, Continue, "
                    "Save and Continue, or Submit on the review page)",
                    allow_submit=True):
                click_method = "Harness control fallback"
            elif click_by_sight(page, "the Next, Continue or Save and Continue button"):
                click_method = "Harness screenshot fallback"
            else:
                raise
        note(f"Next clicked on {PAGE_NAMES.get(before, before)} via {click_method}; "
             "waiting for the page transition")
        try:
            next_state = _wait_advance(page, states, before, 20)
        except Exception as e:
            if traffic or not re.search(r"timeout", str(e), re.I):
                raise
            note(f"Next did nothing on {PAGE_NAMES.get(before, before)} (no request); pressing it again in the page")
            page.evaluate("""() => {
                if (document.activeElement && document.activeElement.blur) document.activeElement.blur();
                const b = [...document.querySelectorAll('[data-automation-id="pageFooterNextButton"]')]
                    .find(e => e.offsetWidth || e.offsetHeight);
                if (b) { b.scrollIntoView({block: 'center'}); b.click(); }
            }""")
            next_state = _wait_advance(page, states, before, 15)
    except Exception as e:
        try:
            diag = page.evaluate("""(before) => {
                const visible = e => !!(e && (e.offsetWidth || e.offsetHeight || e.getClientRects().length));
                const b = [...document.querySelectorAll('[data-automation-id="pageFooterNextButton"]')]
                    .find(visible);
                const fields = [...document.querySelectorAll('[aria-invalid="true"], :invalid')]
                    .filter(visible).map(e => e.closest('[data-automation-id^="formField-"]'))
                    .filter(Boolean).map(e => e.getAttribute('data-automation-id'));
                const filters = b?.parentElement?.querySelectorAll('[data-automation-id="click_filter"]').length || 0;
                return {buttonVisible: !!b, buttonDisabled: !!b?.disabled, clickFilters: filters,
                    invalidFields: [...new Set(fields)].slice(0, 12),
                    visibleAlerts: [...document.querySelectorAll('[data-automation-id="errorMessage"], [role="alert"]')]
                        .filter(e => visible(e) && (e.innerText || '').trim()).length,
                    state: before};
            }""", before)
        except Exception:
            diag = {"state": before}
        traffic_note = "; ".join(traffic[-8:]) or "no XHR/fetch observed"
        detail = (f"Workday did not advance from {PAGE_NAMES.get(before, before)} after Next"
                  + (f"; {why}" if why else "") + f"; {type(e).__name__}: {str(e)[:120]}"
                  + f" (diagnostic: {diag}; network: {traffic_note})")
        note(detail)
        raise HandOff(detail) from e
    finally:
        page.remove_listener("request", on_request)
        page.remove_listener("response", on_response)
    if next_state == "error":
        alerts = "; ".join(_errors(page))[:200]
        detail = (f"Workday blocked Next on {PAGE_NAMES.get(before, before)}: {alerts or 'validation alert'}"
                  + (f"; {why}" if why else ""))
        note(detail)
        raise HandOff(detail)
    note(f"Advanced from {PAGE_NAMES.get(before, before)} to "
         f"{PAGE_NAMES.get(next_state, next_state)} in {time.monotonic() - started:.1f}s; "
         f"{len(traffic)} XHR/fetch request(s) observed")


# Never clicked by Harness: leaving, deleting or undoing an application.
_UNSAFE = re.compile(r"withdraw|delete|remove|sign ?out|log ?out|cancel|discard|\bback\b|previous", re.I)


def _controls(page) -> List[Dict]:
    """Visible buttons and links with their text, in page order."""
    return page.evaluate("""() => [...document.querySelectorAll(
        'button, a[href], [role=button], input[type=submit], input[type=button]')]
        .filter(e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0 && !e.disabled; })
        .map((e, i) => { e.setAttribute('data-harness-pick', String(i));
                         return {i, text: (e.innerText || e.value || e.getAttribute('aria-label') || '').trim()}; })
        .filter(c => c.text).slice(0, 60)""")


def click_by_choice(page, goal: str, allow_submit: bool = False) -> bool:
    """Click the visible control Harness picks by its text to move `goal` forward.
    False when Harness is off, unsure, unreachable or picks nothing safe."""
    from . import system_one
    if not system_one.enabled(None, "navigator"):
        return False
    try:
        controls = [c for c in _controls(page) if not _UNSAFE.search(c["text"])
                    and (allow_submit or not re.search(r"submit", c["text"], re.I))]
        if not controls:
            return False
        idx, conf = system_one.next_control(goal, [c["text"] for c in controls],
                                            page.inner_text("body")[:3000])
    except system_one.TriageError:
        return False
    except Exception:
        return False
    if idx is None or conf < system_one.confidence():
        return False
    page.locator(f'[data-harness-pick="{controls[idx]["i"]}"]').first.click(timeout=10000)
    return True


def click_by_sight(page, target: str) -> bool:
    """Click `target` where Harness locates it on a screenshot. False when Harness is
    off, unsure or unreachable."""
    from . import system_one
    if not system_one.enabled(None, "click_fallback"):
        return False
    try:
        box, conf = system_one.locate(page.screenshot(), target)
    except system_one.TriageError:
        return False
    size = page.viewport_size or {"width": 1280, "height": 900}
    if not box or conf < system_one.confidence():
        return False
    page.mouse.click((box["left"] + box["right"]) / 2 * size["width"],
                     (box["top"] + box["bottom"]) / 2 * size["height"])
    return True


UNKNOWN_LOOKS = 8              # looks at one unrecognised screen (3s apart) before handing off


def run(page, schema: FormSchema, ctx: Context) -> Result:
    res = Result("failed")
    clicked_submit = notice_gone = False
    seen: Dict[str, int] = {}
    last_state = None
    streak = 0                  # looks at the current screen in a row
    renav = 0                   # times the apply link was reopened after leaving the application
    solver = Solver(page)

    def note(message: str) -> None:
        if ctx.progress:
            try:
                ctx.progress(message)
            except Exception:
                pass

    try:
        note("opening Workday application")
        page.goto(schema.meta["posting_url"] + "/apply", wait_until="domcontentloaded", timeout=60000)
        settle(page, 3000)
        for _ in range(40):
            if not solver.wait(page, ctx.solve_wait):
                raise HandOff(f"captcha still solving after {ctx.solve_wait:g}s")
            state = _state(page, notice_gone)
            seen[state] = seen.get(state, 0) + 1
            streak = streak + 1 if state == last_state else 1
            if state != last_state:
                note(f"screen: {PAGE_NAMES.get(state, state)}")
                last_state = state
                if state not in FORM_PAGES:            # form screens are saved once their fields are read
                    snapshot(page, ctx, sum(seen.values()), state)
            if seen[state] > 4 and state not in ("loading", "unknown"):
                errs = _errors(page)
                raise HandOff(f"stuck on {PAGE_NAMES.get(state, state)}"
                              + (f": {'; '.join(errs)[:300]}" if errs else ""))
            if state == "confirmed":
                res.outcome, res.detail = "submitted", "Workday confirmation page seen"
                res.confirmation = page.inner_text("body")[:300].strip()
                return res
            if state == "site_error":
                # Workday's own "Something went wrong - refresh the page".
                if seen[state] > 3:
                    raise HandOff("Workday kept showing 'Something went wrong'")
                settle(page, 3000)
                page.reload(wait_until="domcontentloaded", timeout=60000)
                settle(page, 4000)
                continue
            if state == "loading":
                if seen[state] > 10:
                    raise HandOff("Workday kept loading; check the page yourself")
                settle(page, 2000)
                continue
            if state == "posting":
                page.locator(A("adventureButton")).first.click()
            elif state == "choose":
                pick = "autofillWithResume" if schema.meta.get("resume_parsing") and \
                    _visible(page, A("autofillWithResume")) else "applyManually"
                page.locator(A(pick)).first.click()
            elif state == "legal_notice":
                if not ctx.accept_notices:
                    raise HandOff("the site's legal notice needs your acceptance", hold="you")
                try:
                    _press(page, "legalNoticeAcceptButton", timeout=5000)
                except Exception:
                    notice_gone = True
                    continue
            elif state == "auth":
                _account(page, schema, ctx, res)
            elif state == "applyFlowAutoFillPage":
                res.pages.append("Autofill with Resume")
                page.locator(f'{A("file-upload-input-ref")}, input[type=file]').first.set_input_files(
                    ctx.resume_path)
                page.locator(A("file-upload-successful")).first.wait_for(timeout=45000)
                nxt = page.locator(A("pageFooterNextButton")).first
                for attempt in range(2):
                    for _ in range(45):
                        if not nxt.count() or nxt.is_enabled():
                            break
                        page.wait_for_timeout(1000)
                    if attempt or not nxt.count() or nxt.is_enabled():
                        break
                    note("Next still disabled after the resume read; uploading it again")
                    page.locator(f'{A("file-upload-input-ref")}, input[type=file]').first.set_input_files(
                        ctx.resume_path)
                    page.wait_for_timeout(1500)
                alerts = [t for t in _errors(page) if t]
                note("resume upload completed; advancing" + (f" (page says: {alerts[0][:120]})" if alerts else ""))
                _next(page, note)
            elif state in FORM_PAGES:
                res.pages.append(PAGE_NAMES[state])
                answers_before, errors_before = len(res.answers), len(res.errors)
                fill_page(page, state, ctx, schema, res, snap=sum(seen.values()) if seen[state] == 1 else 0)
                blank = blank_required(page, state)
                if blank:
                    # A fill that errored or a field revealed late: one more pass.
                    fill_page(page, state, ctx, schema, res, required_only=True)
                    blank = blank_required(page, state)
                errs = res.errors[errors_before:]
                why = "; ".join(([f"required still blank: {', '.join(blank[:6])}"] if blank else [])
                                + ([f"fill errors: {' | '.join(errs[:3])}"] if errs else []))
                note(f"{PAGE_NAMES.get(state, state)} fill pass recorded "
                     f"{len(res.answers) - answers_before} answer(s); advancing"
                     + (f" ({len(blank)} required blank)" if blank else ""))
                _next(page, note, why)
            elif state == "applyFlowReviewPage":
                res.pages.append("Review")
                empty = _empty_review(page, ctx.profile)
                if empty:
                    raise HandOff(f"Review shows no {empty} - not sent")
                if ctx.dry_run:
                    res.outcome = "dry_run"
                    res.detail = (f"reached Review after {', '.join(dict.fromkeys(res.pages))}; "
                                  "submit not clicked")
                    return res
                if ctx.before_submit:
                    reason = ctx.before_submit()
                    if reason:
                        res.outcome, res.detail = "cancelled", reason
                        return res
                clicked_submit = True
                try:
                    _next(page, note)            # the footer button reads "Submit" here
                except HandOff as h:
                    note(f"after Submit: {str(h)[:120]}; checking for the confirmation")
                snapshot(page, ctx, sum(seen.values()) + 1, "after_submit")
                deadline = time.time() + 45
                while time.time() < deadline:
                    if _state(page) == "confirmed" or CONFIRM.search(page.inner_text("body")[:20000]):
                        res.outcome, res.detail = "submitted", "Workday confirmation page seen"
                        res.confirmation = page.inner_text("body")[:300].strip()
                        return res
                    if _errors(page):
                        res.outcome = "failed"
                        res.detail = "Workday rejected submit: " + "; ".join(_errors(page))[:300]
                        return res
                    page.wait_for_timeout(1500)
                res.outcome, res.detail = "unconfirmed", "no confirmation within 45s - check your email"
                return res
            elif streak <= UNKNOWN_LOOKS:
                # Still rendering (skeleton placeholders, or the bare header and
                # footer Workday shows after "Apply Manually"), or a screen the
                # flow doesn't know: from the third look in a row, Harness picks the
                # way forward. Counted per stretch, not per run: the load before
                # the legal notice used to spend the budget (8 hand-offs 10-28).
                shell = not _visible(page, A("applyFlowPage"))
                if streak == 3 and renav < 2 and "apply" not in page.url.lower().split("?")[0]:
                    renav += 1
                    note("left the application (on the careers home); reopening the apply link")
                    page.goto(schema.meta["posting_url"] + "/apply", wait_until="domcontentloaded", timeout=60000)
                    settle(page, 3000)
                    continue
                if streak == 5 and shell:
                    # Still only the header and footer: a reload draws the step.
                    page.reload(wait_until="domcontentloaded", timeout=60000)
                    settle(page, 4000)
                    page.wait_for_timeout(2000)
                    continue
                # Harness only steers inside the application. On the bare header
                # and footer its picks were the site's own links ("Sign In",
                # "Search for Jobs"; another employer landed on its home page).
                if shell or not (streak >= 3 and click_by_choice(
                        page, "Continue this job application (start it, apply, or go to the next step)")):
                    settle(page, 3000)
                    # settle returns once the network is quiet, at once on a
                    # blank page: wait the full 3s so 8 looks span ~25s.
                    page.wait_for_timeout(3000)
                continue
            else:
                heading = (page.locator("h1, h2").first.inner_text() if page.locator("h1, h2").count()
                           else page.url)
                raise HandOff(f"unexpected Workday screen: {heading[:120]}")
            settle(page, 1500, quiet_ms=150)
        raise HandOff("Workday wizard did not finish in 40 steps")
    except LLMUnavailable:
        # Preparation is retriable after login/usage recovers. Let the applier
        # restore approval and display its model-waiting banner.
        raise
    except NeedsAnswers as e:
        res.outcome, res.missing = "needs_answers", e.missing
        res.detail = f"{len(e.missing)} question(s) need you on {res.pages[-1] if res.pages else 'Workday'}"
        return res
    except HandOff as h:
        res.outcome, res.detail = ("unconfirmed" if clicked_submit else "handed_off"), str(h)
        res.hold = h.hold
        note(f"handoff on {PAGE_NAMES.get(last_state, last_state or 'Workday')}; see job detail")
        return res
    except Exception as e:
        res.outcome = "unconfirmed" if clicked_submit else "failed"
        res.detail = f"{type(e).__name__}: {str(e)[:200]}"
        note(f"{res.outcome} on {PAGE_NAMES.get(last_state, last_state or 'Workday')}: {type(e).__name__}")
        return res
    finally:
        if ctx.shot_path:
            try:
                page.screenshot(path=ctx.shot_path, full_page=True)
                res.screenshot = ctx.shot_path
            except Exception:
                pass
