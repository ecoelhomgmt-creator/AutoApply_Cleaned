"""Loads profile.yaml. Everything that answers "who are you" comes from here."""
import copy
import os
import tempfile
import threading
from typing import Any, Callable, Dict, Optional

import yaml

from .db import HOME

PATH = os.environ.get("AUTOAPPLY_PROFILE", os.path.join(HOME, "profile.yaml"))
_save_lock = threading.Lock()

# Tuning knobs, editable under Settings > Tuning. Defaults live only here;
# profile.yaml stores whatever the user has changed.
TUNING_DEFAULTS: Dict[str, Any] = {
    "posted_within_days": 30,            # only postings this fresh
    "fresh_posting_hours": 48,           # postings this new get the "fresh" score bonus (0 = off)
    "index_pages_per_title": 2,          # x50 index results per target role
    "search_every_hours": 4,
    "sources": ["index", "boards"],
    "title_match": "distinctive",        # all_words | distinctive | any_word | off
    "unknown_salary": "review",          # review | allow (auto-approve anyway)
    "unlocatable_office": "reject",      # reject | keep (let scoring decide)
    "include_optional_cover_letter": True,
    "cover_letter_max_words": 250,
    "submit_gap_min_seconds": 90,
    "submit_gap_max_seconds": 300,
    "max_applications_per_company": 2,   # per 30 days; 0 = no cap
    "max_applications_per_hour": 0,      # submissions in any 60 minutes; 0 = no cap
    "human_pace_ats": ["ashby"],         # fill like a person on these ATSes (they score speed as spam)
    "human_typing_ms": 110,              # average milliseconds per keystroke there
    "human_min_form_seconds": 90,        # least time on the form before Submit there
    "human_mouse": True,                 # curved cursor paths to fields and Submit, and a read-through scroll, on those sites
    "apply_runners": 1,
    "check_materials": "off",            # hold before submit until you OK them: off | tailored (resume changed for the job) | always
    "code_wait_minutes": 10,             # emailed security code: wait this long for the email, then type it in (0 = hand off)
    "browser": "local",
    "save_page_snapshots": True,         # save each Workday screen (your details blanked) to evals/pages/ for offline replay
    "dry_run_browser": "local",
    "local_browser_ats": ["ashby"],
    "captcha_solve_wait_seconds": 60,
    "confirm_wait_seconds": 45,          # after submit: wait this long for the employer's confirmation
    "allow_account_creation": False,     # Workday: create accounts (opt in)
    "accept_notices": True,              # accept legal notices and application terms
    "heard_about": ["LinkedIn"],         # "how did you hear about us": first of these the form offers
    "account_email": "",                 # email for job-site accounts (blank = the application email)
    "resume_mode": "uploaded",           # uploaded: as-is | template: adapt when needed | template_always: adapt every job | tailored: rebuild from history
    "resume_file": "",                   # path to your resume PDF (relative to the app folder)
    "excluded_title_terms": [],          # postings whose title contains any of these are skipped
    "watch_main_inbox": True,            # also read mail to you@ (no +tag) that matches an application
    "min_ote": 0,                        # sales roles pass the salary floor when OTE >= this (0 = off)
    "salary_target": 0,                  # pay between the minimum and this scores lower (0 = off)
    "salary_bonus_above": 0,             # pay above this scores higher (0 = off)
    "writing_voice": "",                 # your writing style guide for cover letters and free-text answers
    "salary_ask": 0,                     # answer to salary-expectation questions (0 = the minimum)
    "match_model": "",                   # selected harness model for scoring (blank = selected harness default)
    "writing_model": "",                 # selected harness model for resumes and cover letters (blank = selected harness default)
    "answer_model": "",                  # selected harness model for application questions (blank = the writing model)
    "triage_model": "off",               # off | harness: fast System 1 check before full scoring (app/system_one.py)
    "triage_min_role_fit": 1.4,          # triage rejects when selected harness's role fit (0-4) is below this; 0 = off
    "triage_reject_confidence": 0.9,     # yes/no checks (coding, license, seniority) reject only when this sure
    "harness_features": {                    # other selected harness (System 1) uses; each falls back to the old behavior when unsure
        "work_arrangement": True, "closed_posting": True, "duplicates": True, "search_rescue": True,
        "planted_guard": True, "form_choices": True, "library_reuse": True, "confirmation": True,
        "click_fallback": True, "email": True, "resume_check": True, "salary_scope": True,
        "mock_grading": True, "form_picker": True, "navigator": True},
    "harness_confidence": 0.8,               # how sure selected harness must be before acting on one of those answers
    "harness_rescue_min_fit": 2.5,           # search_rescue: keep a title-mismatched posting when selected harness's fit (0-4) is this high
    "salary_ask_mode": "dynamic",        # dynamic: sized to each job's scope and your fit (app/comp.py) | fixed: always salary_ask
    "comp_weights": {                    # dynamic salary asks: points move the ask within the posted range (0-100)
        "start": 50, "max_position": 90, "senior": 15, "lead": 25, "entry": 15,
        "travel": 10, "travel_pct": 25, "quota": 5, "manages_people": 10,
        "strong_fit": 15, "strong_fit_score": 75, "weak_fit": 15, "weak_fit_score": 45,
        "per_year_short": 8, "per_year_over": 4, "years_cap": 24,
        "no_range_spread": 40, "ote_ratio": 140, "round_to": 5000, "harness_scope": 8},
    "territory_roles_in_radius": True,   # remote roles tied to one city/state ("Title - Reno", "Remote, CA") must be within the radius
    "focus_note": "",                    # what's getting interviews; told to the scorer
    "db_backups_keep": 7,                # daily database copies kept in backups/ (0 = off)
    "score_when_pool_full": True,        # keep scoring when the review pool is full; scored jobs wait for room
    "auto_approve_min_domain": 3,        # hybrid auto-approve also needs domain_match (0-3) at least this
    "min_base_with_commission": 0,       # commission/incentive roles pass with a base this high (0 = off)
    "years_experience": 0,               # your years of relevant experience (0 = no years penalty)
    "score_weights": {                   # fit score = base + role/domain points - gaps (match.combine)
        "base": 30, "per_role_point": 9, "per_domain_point": 8,
        "required_missing": 10, "required_partial": 2, "preferred_missing": 3, "requirements_cap": 35,
        "per_year_short_required": 6, "per_year_short_preferred": 3, "years_cap": 24,
        "active_license": 25, "senior": 10, "lead": 20, "past_rejection": 15,
        "pay_below_floor": 25, "pay_below_target": 10, "strong_pay": 8,
        "remote": 10, "local": 5, "fresh": 8, "equity_or_bonus": 3, "bank_employer": 15,
        "bonus_min_role": 3, "bonus_min_domain": 2},
}
# Changing one of these re-runs the search on the next pass.
SEARCH_KEYS = {"desired_titles", "work_type", "commute_origin_zip", "search_radius_miles",
               "salary_min", "excluded_companies", "interviewing_companies", "posted_within_days",
               "index_pages_per_title", "sources", "title_match", "unknown_salary",
               "unlocatable_office", "excluded_title_terms", "resume_mode", "resume_file", "min_ote",
               "min_base_with_commission",
               "territory_roles_in_radius"}


def tuning(p: Dict[str, Any], key: str) -> Any:
    """A tuning value from the profile's preferences, or its default."""
    value = (p.get("preferences") or {}).get(key)
    return TUNING_DEFAULTS[key] if value is None else value


_cache: Dict[str, Any] = {}        # path -> (file stamp, parsed profile)
_cache_lock = threading.Lock()


def load(path: str = None) -> Dict[str, Any]:
    """The profile with defaults filled in. Parsed once per file version:
    selected harness checks and model calls read settings many times per application. Each
    caller gets its own copy, so changes stay local until saved."""
    resolved = os.path.abspath(path or PATH)
    try:
        st = os.stat(resolved)
        stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        stamp = None
    with _cache_lock:
        hit = _cache.get(resolved)
        if stamp is not None and hit and hit[0] == stamp:
            return copy.deepcopy(hit[1])
    p = _parse(resolved)
    if stamp is not None:
        with _cache_lock:
            _cache[resolved] = (stamp, copy.deepcopy(p))
    return p


def _parse(path: str) -> Dict[str, Any]:
    with open(path, encoding="utf-8") as f:
        p = yaml.safe_load(f) or {}
    c = p.setdefault("contact", {})
    c["full_name"] = " ".join(x for x in (c.get("first_name"), c.get("last_name")) if x)
    a = p.setdefault("address", {})
    a["city_state"] = ", ".join(x for x in (a.get("city"), a.get("state")) if x)
    prefs = p.setdefault("preferences", {})
    for k, v in TUNING_DEFAULTS.items():
        if prefs.get(k) is None:
            prefs[k] = list(v) if isinstance(v, list) else dict(v) if isinstance(v, dict) else v
    return p


def signature(path: str = None):
    """Detect an atomic profile replacement without reading applicant facts."""
    try:
        stat = os.stat(path or PATH)
        return stat.st_mtime_ns, stat.st_size
    except FileNotFoundError:
        return None


def _replace_section(source: str, name: str, values: Dict[str, Any]) -> str:
    # Use the YAML key positions: an unindented comment inside a section is
    # legal YAML and must not be mistaken for the end of that section.
    document = yaml.compose(source)
    if not isinstance(document, yaml.MappingNode):
        raise ValueError("profile.yaml must contain an object")
    sections = document.value
    matches = [i for i, (key, _) in enumerate(sections) if key.value == name]
    if len(matches) != 1:
        raise ValueError(f"profile.yaml must have exactly one {name} block")
    index = matches[0]
    lines = source.splitlines(keepends=True)
    start = sections[index][0].start_mark.line
    end = sections[index + 1][0].start_mark.line if index + 1 < len(sections) else len(lines)
    # Keep comments and spacing that introduce the following section.
    while end > start + 1 and (not lines[end - 1].strip() or lines[end - 1].lstrip().startswith("#")):
        end -= 1
    block = yaml.safe_dump({name: values}, sort_keys=False,
                           allow_unicode=True, width=1000).rstrip() + "\n"
    return "".join(lines[:start]) + block + "".join(lines[end:])


def _write_atomic(target: str, source: str) -> None:
    folder = os.path.dirname(os.path.abspath(target))
    tmp = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=folder,
                                         prefix=".profile-", suffix=".tmp", delete=False) as f:
            tmp = f.name
            f.write(source)
        os.replace(tmp, target)
    finally:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)


def save_preferences(changes: Dict[str, Any], path: str = None,
                     validate: Optional[Callable[[Dict[str, Any]], None]] = None) -> Dict[str, Any]:
    """Save only the editable search block, preserving the rest of profile.yaml."""
    target = path or PATH
    with _save_lock:
        with open(target, encoding="utf-8") as f:
            original = f.read()
        current = load(target)["preferences"]
        current.update(changes)
        if validate:
            validate(current)
        _write_atomic(target, _replace_section(original, "preferences", current))
        return load(target)["preferences"]


def save_applicant(sections: Dict[str, Dict[str, Any]], path: str = None) -> Dict[str, Any]:
    """Save editable applicant facts while preserving experience and other sections."""
    allowed = {"contact", "address", "work_authorization", "eeo"}
    if set(sections) - allowed:
        raise ValueError("unknown applicant section")
    target = path or PATH
    with _save_lock:
        with open(target, encoding="utf-8") as f:
            source = f.read()
        current = load(target)
        for name, values in sections.items():
            if not isinstance(values, dict):
                raise ValueError(f"{name} must be an object")
            existing = current.get(name, {}).copy()
            existing.pop("full_name", None)
            existing.pop("city_state", None)
            if set(values) - set(existing):
                raise ValueError(f"unknown {name} field")
            existing.update(values)
            source = _replace_section(source, name, existing)
        _write_atomic(target, source)
        updated = load(target)
        return {name: updated[name] for name in sections}


def resume_path(p: Dict[str, Any]) -> Optional[str]:
    """The uploaded resume PDF, if one is set and exists."""
    rel = tuning(p, "resume_file")
    if not rel:
        return None
    path = rel if os.path.isabs(rel) else os.path.join(HOME, rel)
    return path if os.path.exists(path) else None


_resume_cache: Dict[str, Any] = {}


def resume_text(p: Dict[str, Any]) -> str:
    path = resume_path(p)
    if not path:
        return ""
    key = (path, os.stat(path).st_mtime_ns)
    if _resume_cache.get("key") != key:
        import pymupdf
        with pymupdf.open(path) as doc:
            text = "\n".join(page.get_text() for page in doc)
        _resume_cache.update(key=key, text=text.strip())
    return _resume_cache["text"]


def fact_base(p: Dict[str, Any], source: str = None) -> str:
    """The facts scoring, answers and writing may draw from.

    source "resume": the uploaded resume, exactly what the employer receives.
    source "master": the full experience history in profile.yaml (the resume
    builder's material). source "answers": application questions - the resume
    plus the full history (all true) and where you live and will commute.
    Default: the resume when resume_mode is "uploaded" and one is set, else
    the master history."""
    if source == "answers":
        base = fact_base(p)
        both = base if base.startswith("CANDIDATE:") else fact_base(p, "both")
        return both + _location_fact(p)
    if source is None:
        source = ("resume" if tuning(p, "resume_mode") in ("uploaded", "template", "template_always") and resume_text(p)
                  else "master")
    if source == "resume":
        return ("CANDIDATE RESUME (the exact resume the employer receives):\n" + resume_text(p)
                + _authorization_fact(p))
    if source == "both":
        # Tailoring from the resume template may also draw on the full history.
        return fact_base(p, "resume") + "\n\nFULL HISTORY (also true; may be used):\n" + fact_base(p, "master")
    out = [f"CANDIDATE: {p.get('contact', {}).get('full_name', '')}",
           f"SUMMARY: {p.get('summary', '').strip()}", "", "EXPERIENCE:"]
    for e in p.get("experience", []):
        out.append(f"- {e['title']}, {e['company']} ({e['start']}-{e['end']}, {e.get('location', '')})")
        out += [f"    * {b}" for b in e.get("bullets", [])]
    if p.get("technical"):
        out += ["", "TECHNICAL:"] + [f"- {t}" for t in p["technical"]]
    if p.get("skills"):
        out += ["", "SKILLS:"] + [f"- {k}: {', '.join(v)}" for k, v in p["skills"].items()]
    if p.get("licenses"):
        out += ["", "LICENSES: " + ", ".join(p["licenses"])]
    if p.get("languages"):
        out += ["LANGUAGES: " + ", ".join(f"{l['language']} ({l['level']})" for l in p["languages"])]
    if p.get("education"):
        out += ["EDUCATION: " + "; ".join(f"{e['degree']}, {e['school']} {e['year']}"
                                          for e in p["education"])]
    return "\n".join(out) + _authorization_fact(p)


# Large metros, for "are you based near our X office" questions.
_METROS = ("New York, NY", "Boston, MA", "Providence, RI", "Hartford, CT", "Philadelphia, PA",
           "Washington, DC", "Chicago, IL", "Atlanta, GA", "Miami, FL", "Dallas, TX", "Austin, TX",
           "Denver, CO", "Seattle, WA", "San Francisco, CA", "Los Angeles, CA")


def _location_fact(p: Dict[str, Any]) -> str:
    """Where you live, how far you'll commute and which big offices that reaches."""
    a, prefs = p.get("address") or {}, p.get("preferences") or {}
    where = ", ".join(x for x in (a.get("city"), a.get("state")) if x)
    if not where:
        return ""
    zip_code, radius = str(prefs.get("commute_origin_zip") or a.get("zip") or ""), prefs.get("search_radius_miles")
    line = f"\nLOCATION: lives in {where}" + (f" {zip_code}" if zip_code else "") + "."
    if radius:
        line += f" Will commute up to {radius} miles for hybrid or on-site work."
        try:
            from . import geo
            near = [(m, geo.nearest_miles(zip_code, m)) for m in _METROS]
            near = [f"{m.split(',')[0]} ({d:.0f} mi)" for m, d in sorted(near, key=lambda x: x[1] or 1e9)
                    if d is not None and d <= radius]
            if near:
                line += " Within commuting distance of: " + ", ".join(near) + "."
        except Exception:
            pass
    reloc = (p.get("work_authorization") or {}).get("willing_to_relocate")
    if reloc is not None:
        line += " Willing to relocate: " + ("yes." if reloc else "no.")
    return line


def _authorization_fact(p: Dict[str, Any]) -> str:
    """Work authorization as a fact line, so choice questions worded like
    "authorized ... due to my nationality" can be answered from the facts."""
    wa = p.get("work_authorization") or {}
    bits = []
    if wa.get("citizenship"):
        bits.append(f"citizen of {wa['citizenship']}")
    if wa.get("authorized_us") is not None:
        bits.append(("authorized" if wa["authorized_us"] else "not authorized") + " to work in the US")
    if wa.get("needs_sponsorship") is not None:
        bits.append(("needs" if wa["needs_sponsorship"] else "does not need") + " visa sponsorship, now or later")
    return ("\nWORK AUTHORIZATION: " + "; ".join(bits)) if bits else ""
