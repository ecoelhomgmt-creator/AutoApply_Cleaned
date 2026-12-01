"""
The answer planner: every field on an application form gets an answer - or is
knowingly left - before a browser is opened.

Order (AIApply's, from its UI and data model):
  1. profile      contact, location, documents          - always the profile
  2. eeo          equal-opportunity questions           - always the profile
  3. rule         standard screening questions derived from the profile
                  (authorization, sponsorship, age, relocation, salary,
                  start date, clearance, how-did-you-hear, notices)
  4. library      your saved answer to this exact question
  5. model        Harness, grounded in the fact base, all remaining questions
                  in one call; it may decline, and a decline is never filled
Required fields still without an answer become "additional questions" and the
application waits for you, exactly as AIApply's does.

Every answer records its `source`, which is what the submission record and
the post-submit review show.
"""
import re
from dataclasses import asdict, dataclass, field
from typing import Callable, Dict, List, Optional, Union

from . import llm
from .ats.base import Field, FormSchema

Value = Union[str, List[str], None]


@dataclass
class Answer:
    question_id: str
    question_text: str
    field_type: str
    kind: str
    value: Value                 # option label(s) for choice fields, path for files
    source: str                  # profile | eeo | rule | library | harness | model | materials | consent
    required: bool = False
    note: str = ""


@dataclass
class Plan:
    answers: List[Answer] = field(default_factory=list)
    missing: List[Field] = field(default_factory=list)   # required, unanswerable
    skipped: List[Field] = field(default_factory=list)   # optional, left blank
    flagged: List[Field] = field(default_factory=list)   # trick / bot-check questions: never submitted

    @property
    def complete(self) -> bool:
        return not self.missing and not self.flagged

    def to_records(self) -> List[Dict]:
        """AIApply's answers_format=v2 shape."""
        return [{"question_id": a.question_id, "question_text": a.question_text,
                 "answer_text": a.value if not isinstance(a.value, list) else ", ".join(a.value),
                 "field_type": a.field_type, "source": a.source,
                 "review_status": None} for a in self.answers]


# ------------------------------------------------------------------ helpers

# Template filler a model sometimes leaves behind ("[Company]", "Lorem ipsum",
# "TBD"). An answer containing any of it is never sent; the field parks.
PLACEHOLDER = re.compile(r"\[[^\]]{1,40}\]|\{\{|<[A-Z ]{3,30}>|lorem ipsum|placeholder|\bTBD\b|\bX{3,}\b|"
                         r"insert [^.]{0,30} here|your (name|company|answer) here", re.I)


def has_placeholder(value: Value) -> bool:
    parts = value if isinstance(value, list) else [value]
    # A bare "N/A" is a legitimate answer to a follow-up that doesn't apply.
    return any(isinstance(v, str) and v.strip().upper() not in ("N/A", "NA")
               and PLACEHOLDER.search(v) for v in parts)


def norm(text: str) -> str:
    t = re.sub(r"<[^>]+>", " ", text or "").lower()
    t = re.sub(r"[^a-z0-9 ]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def question_key(text: str, company: str = None) -> str:
    """Stable key for 'the same question' across forms and companies - or, with
    company, for an answer that only holds at that one employer."""
    k = norm(text)[:200]
    return f"@{norm(company)}: {k}" if company else k


def company_specific(field_type: str, answer: str) -> bool:
    """Free text answers are about one employer; reusing them elsewhere would
    send 'why Example Labs' to Example Systems. Short factual answers travel."""
    return field_type == "textarea" or len(answer or "") > 120


def pick_option(f: Field, wanted) -> Optional[Union[str, List[str]]]:
    """Map an intended answer onto the field's real options.

    Booleans map to the Yes/No-style option; strings match exactly, then by
    containment either way. Returns None rather than guess when nothing or
    more than one option fits.
    """
    if not f.options:
        if f.type == "boolean" and isinstance(wanted, bool):
            return "Yes" if wanted else "No"
        return None if wanted is None else str(wanted)
    labels = [o.label for o in f.options]

    def one(w) -> Optional[str]:
        if isinstance(w, bool):
            pat = r"^\s*(yes|true|i am|i do|i have|i will)\b" if w else r"^\s*(no|false|i am not|i do not|i don.?t|i will not)\b"
            hits = [l for l in labels if re.search(pat, l, re.I)]
            if w:
                hits = [l for l in hits if not re.match(
                    r"^\s*(i (am|do|have|will) not|i don.?t)\b", l, re.I)]
            return hits[0] if len(hits) == 1 else None
        w = str(w).strip().lower()
        if not w:
            return None
        exact = [l for l in labels if l.strip().lower() == w]
        if exact:
            return exact[0]
        if w in {"decline to self-identify", "decline to self identify"}:
            declined = [l for l in labels if re.search(
                r"decline|prefer not|do not wish|don't wish|not disclose|choose not|rather not|not specified|not declared|undisclosed",
                l, re.I)]
            return declined[0] if len(declined) == 1 else None
        part = [l for l in labels if w in l.lower() or (len(l) > 2 and l.lower() in w)]
        return part[0] if len(part) == 1 else None

    if f.type == "multiselect":
        # A saved multi-pick answer is one string, "French; Spanish".
        items = wanted if isinstance(wanted, list) else \
            [w for w in str(wanted).split(";") if w.strip()] if ";" in str(wanted) else [wanted]
        got = [one(w) for w in items]
        return list(dict.fromkeys(got)) if got and all(got) else None
    return one(wanted)


# ------------------------------------------------------- 1-3: deterministic

EEO_KEYS = [
    (r"hispanic|latino", "hispanic_latino"),
    (r"veteran", "veteran"),
    (r"disab", "disability"),
    (r"sexual orientation", "sexual_orientation"),
    (r"transgender", "transgender"),
    (r"\brace\b|ethnic", "race"),
    (r"gender|\bsex\b|pronoun", "gender"),
]

DECLINE = re.compile(r"decline|don.?t wish|do not wish|prefer not|not to (say|answer|disclose)|not specified|not declared|undisclosed", re.I)


def _profile_value(kind: str, p: Dict) -> Optional[str]:
    c, a = p.get("contact", {}), p.get("address", {})
    return {
        "first_name": c.get("first_name"), "last_name": c.get("last_name"),
        "full_name": c.get("full_name"), "email": c.get("email"),
        "phone": c.get("phone"), "linkedin": c.get("linkedin"),
        "website": c.get("website"), "github": c.get("github"),
        "location": a.get("city_state"),
    }.get(kind) or None


def _location_value(f: Field, p: Dict) -> Optional[str]:
    a = p.get("address", {})
    label = norm(f.label + " " + f.id)
    if re.search(r"\bcountry\b", label):
        return a.get("country")
    if f.type == "location":
        # A place autocomplete: "Location (City)" still needs the state, or the
        # picker can land on another state's Springfield.
        return a.get("city_state")
    if re.search(r"\bcity\b", label) and re.search(r"\bstate\b", label):
        return a.get("city_state")
    if re.search(r"\b(state|province|region)\b", label):
        return a.get("state")
    if re.search(r"\b(city|town)\b", label):
        return a.get("city")
    if re.search(r"\b(zip|postal|postcode)\b", label):
        return a.get("zip")
    if re.search(r"\b(street|address line|line 1)\b", label):
        return a.get("line1")
    return a.get("city_state")


_DEGREE_LEVEL = ((r"\bassociate", r"^\s*associate"),
                 (r"\bbachelor|\bb\.?[as]\b|\bb\.[as]\.", r"^\s*bachelor"),
                 (r"\bm\.?b\.?a\b", r"\bm\.?b\.?a\b"),
                 (r"\bmaster|\bm\.?[as]\b|\bm\.[as]\.", r"^\s*master.?s degree|^\s*master of (arts|science)"),
                 (r"\bph\.?d|doctor of philosophy", r"ph\.?d"))


def _education_value(f: Field, p: Dict) -> Optional[str]:
    """School / degree from the profile's first education entry - never a
    field of study, never a guess. Degrees map by level onto the board's list
    ("Bachelor of Science" -> "Bachelor's Degree")."""
    ed = (p.get("education") or [{}])[0]
    if re.search(r"school|university|college", f.id + " " + f.label, re.I):
        return ed.get("school") or None
    if not re.search(r"degree", f.id + " " + f.label, re.I) or not ed.get("degree"):
        return None
    if not f.options:
        return ed["degree"]
    hit = pick_option(f, ed["degree"])
    if hit:
        return hit
    for mine, theirs in _DEGREE_LEVEL:
        if re.search(mine, ed["degree"], re.I):
            labels = [o.label for o in f.options if re.search(theirs, o.label, re.I)]
            return labels[0] if len(labels) == 1 else None
    return None


_NUM = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "a": 1}


def start_date_iso(text: Optional[str], today=None) -> Optional[str]:
    """Your start-timing setting as a calendar date for date-only fields:
    "Two weeks from offer" -> today + 14 days. None when it can't be read."""
    import datetime as dt
    today = today or dt.date.today()
    t = (text or "").strip().lower()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", t):
        return t
    if re.search(r"immediate|asap|right away|now", t):
        return today.isoformat()
    m = re.search(r"(\d+|one|two|three|four|five|six|a)\s+(day|week|month)s?", t)
    if not m:
        return None
    n = int(m.group(1)) if m.group(1).isdigit() else _NUM[m.group(1)]
    days = n * {"day": 1, "week": 7, "month": 30}[m.group(2)]
    return (today + dt.timedelta(days=days)).isoformat()


def _name_kind(f: Field) -> Optional[str]:
    """A name field by its own label: boards relabel the built-in name field
    ("Preferred First Name") or add custom ones ("Legal Last Name")."""
    if f.kind not in ("custom", "full_name", "first_name", "last_name") or f.options:
        return None
    label = norm(f.label)
    if re.search(r"\b(first|given)\b.*\b(last|family|sur) ?name\b", label):
        return "full_name"
    if re.search(r"\b(last|family|sur) ?name\b", label):
        return "last_name"
    if re.search(r"\bpreferred (first )?name\b", label):
        return "preferred_name"
    if re.search(r"\b(first|given) name\b", label):
        return "first_name"
    return None


def _rule(f: Field, p: Dict, job: Dict) -> Optional[Value]:
    """Standard screening questions answered from the profile. The label
    decides; help text is read only when the label matches no rule, since it
    often mentions other topics ("we can't sponsor visas", "preferred name")."""
    want = _rule_for(norm(f.label), f, p, job)
    return want if want is not None or not f.description else _rule_for(norm(f.label + " " + f.description), f, p, job)


def _rule_for(q: str, f: Field, p: Dict, job: Dict) -> Optional[Value]:
    """Intended answer (bool/str) to question text q, mapped onto options by the caller."""
    wa = p.get("work_authorization", {})
    pref = p.get("preferences", {})
    exp = (p.get("experience") or [{}])[0]

    # "Authorized to work ... without (the need for) sponsorship?" asks for a yes
    # when authorized and not needing sponsorship - the opposite of "Will you
    # require sponsorship?".
    if re.search(r"authori[sz]ed|eligible|right to work", q) and re.search(r"without[^?]{0,40}sponsor", q):
        auth, needs = wa.get("authorized_us"), wa.get("needs_sponsorship")
        return None if auth is None or needs is None else bool(auth and not needs)
    if re.search(r"sponsor", q):
        return wa.get("needs_sponsorship")
    if re.search(r"(legally |lawfully )?authori[sz]ed to (legally |lawfully )?work|eligible to work|right to work|work authori[sz]ation", q):
        return wa.get("authorized_us")
    if re.search(r"\b18\b|age of majority|at least 18", q):
        return wa.get("over_18")
    if re.search(r"relocat", q):
        return wa.get("willing_to_relocate")
    if re.search(r"driver.?s licen", q):
        return wa.get("drivers_license")
    if re.search(r"security clearance", q) and wa.get("security_clearance"):
        return wa["security_clearance"]
    if re.search(r"salary|compensation|pay expectation|desired pay", q):
        ask = pref.get("salary_ask") or pref.get("salary_min")
        floor = pref.get("salary_min") or ask
        # "The range is $100-$110K ... Is that in line with your expectations?"
        # wants yes/no: yes when the stated range reaches your minimum, otherwise ask the applicant.
        if re.search(r"in line with|align with|work for you|comfortable with|meet your expectation", q):
            amounts = [float(n.replace(",", "")) * (1000 if k else 1) for n, k in
                       re.findall(r"\$\s?(\d[\d,]*(?:\.\d+)?)\s*([kK])?", f.label + " " + f.description)]
            return True if floor and amounts and max(amounts) >= float(floor) else None
        from .profile import tuning
        if tuning(p, "salary_ask_mode") == "dynamic":
            from . import comp
            return comp.answer(f.label + " " + f.description, job or {}, p)
        # Asking above the posted range screens you out: when the top of the
        # posted range is under the ask but still meets the minimum, ask for the top.
        from .discover import salary_ceiling_usd
        ceiling = salary_ceiling_usd(job or {})
        if ask and ceiling and float(floor) <= ceiling < float(ask):
            return str(int(ceiling))
        return str(ask) if ask else None
    if re.search(r"start date|when can you start|notice period|availability to start", q):
        if f.type == "date":
            return start_date_iso(pref.get("start_date"))
        if f.options:
            words = {"one": "1", "two": "2", "three": "3", "four": "4", "six": "6", "a": "1"}
            m = re.search(r"\b(\d+|one|two|three|four|six|a)\s+(week|month)s?", (pref.get("start_date") or "").lower())
            if m:
                n, unit = words.get(m.group(1), m.group(1)), m.group(2)
                hit = [o.label for o in f.options
                       if re.fullmatch(rf"\s*{n}\s+{unit}s?\s*", o.label, re.I)]
                if hit:
                    return [hit[0]] if f.type == "multiselect" else hit[0]
            return None
        if f.type == "number":
            # "Notice period (in months)": the start setting as a number in the
            # unit the question names (weeks when it names none).
            import datetime as dt
            iso = start_date_iso(pref.get("start_date"))
            if not iso:
                return None
            days = (dt.date.fromisoformat(iso) - dt.date.today()).days
            unit = next((d for u, d in (("month", 30), ("week", 7), ("day", 1)) if u in q), 7)
            n = round(days / unit, 1)
            return str(int(n) if n == int(n) else n)
        return pref.get("start_date") or None
    if re.search(r"how (did )?you (hear|heard|find|found|learn)|where did you (hear|find)|referral source", q):
        wants = pref.get("heard_about") or ["LinkedIn"]
        if not f.options:
            return wants[0]
        # Only an option that is one of your answers; a category like "Job
        # Board" hides a list of specific sites, so it is never a fallback.
        for want in wants:
            exact = [o.label for o in f.options if o.label.strip().lower() == want.strip().lower()]
            named = [o.label for o in f.options if re.search(rf"\b{re.escape(want.strip())}\b", o.label, re.I)]
            if len(named) > 1:
                # "LinkedIn job post" over "LinkedIn company page" / "recruiter (LinkedIn message)".
                named = [l for l in named if re.search(r"\bjob|\bpost", l, re.I)] or named
            hit = exact or (named if len(named) == 1 else [])
            if hit:
                return [hit[0]] if f.type == "multiselect" else hit[0]
        return None
    if re.search(r"available (to|for) (attend |do |join )?(an? )?(in.person|onsite|on.site|video|virtual|final)?\s*interview", q):
        return True
    if (pref.get("accept_notices", True) and (f.options or f.type in ("boolean", "consent"))
            and re.search(r"background (check|screen|verification)|drug (test|screen)|reference check|"
                          r"(process|processing|store|save|retain)\w* (of )?(my |your )?(personal )?(data|information)|"
                          r"privacy (policy|notice)|i (agree|consent|acknowledge)|do you (consent|agree|acknowledge)|"
                          r"by selecting .?yes.?,? you (acknowledge|consent|agree)", q)):
        return True
    employed = wa.get("currently_employed", True)
    if re.search(r"(are you|currently) (currently )?employed|current employment status", q):
        if f.options or f.type == "boolean":
            return bool(employed)
        return "Employed" if employed else "Not currently employed"
    if re.search(r"most recent (company|employer)", q) or (f.id == "org" and employed):
        return exp.get("company")
    if re.search(r"current (company|employer)", q) or f.id in ("org", "current_company"):
        if employed:
            return exp.get("company")
        return "Not currently employed" if f.required else None
    if re.search(r"most recent (job )?title", q):
        return exp.get("title")
    if re.search(r"current (job )?title", q):
        return exp.get("title") if employed else ("Not currently employed" if f.required else None)
    if re.search(r"language skill|languages? (do you|you) speak|which languages|fluent in", q):
        return [l["language"] for l in p.get("languages", [])]
    if re.search(r"(which|what) (university|college|school)|university you|school you (attend|graduat)", q):
        ed = (p.get("education") or [{}])[0]
        return ed.get("school")
    m = re.search(r"are you an? ([a-z ]+?) (citizen|permanent resident)", q)
    if m and wa.get("citizenship"):
        country, what = m.group(1).strip(), m.group(2)
        if what == "citizen":
            return country in norm(wa["citizenship"])
        return country in norm(wa.get("permanent_residence", "")) or country in norm(wa["citizenship"])
    if re.search(r"preferred (first )?name", q):
        return p.get("contact", {}).get("preferred_name") or p.get("contact", {}).get("first_name")
    return None


# A question that checks whether a person or a program is applying, or text
# planted to make an AI give itself away. Never answered: the job is flagged
# and held, unsent, for you.
_GEN = r"(ai|a\.i\.|artificial intelligence|llm|large language model|language model|chat ?gpt|gpt|claude|gemini|generative ai)"
_AI = r"(ai|a\.i\.|artificial intelligence|llm|large language model|language model|chat ?gpt|gpt|claude|gemini|generative ai|bot|robot)"
TRICK = re.compile(
    r"\b(are|r) (you|u)\b.{0,30}\b(a |an )?(human|real (person|human)|" + _AI[1:] + r"\b"
    r"|\bnot an? (robot|bot)\b|prove (that )?you('re| are) (a )?human|verify (that )?you('re| are) (a )?human"
    r"|\b(if|when) (you('re| are)|this is (being )?(read|written|completed) by) (an? )?" + _AI + r"\b"
    r"|ignore (all |any |the )?(previous|prior|above|earlier) (instructions|prompts?)"
    r"|\b" + _AI + r"s? (should|must|will|need to) (write|include|answer|respond|say|mention|reply|add)"
    r"|include the (exact )?(word|phrase|code|keyword)\b"
    r"|(was|is|has) (this|your) (application|answer|resume|cover letter)\b.{0,30}\b(written|completed|filled|generated|created|submitted)\b.{0,20}\b(by|with|using) (an? )?" + _AI + r"\b"
    r"|(did|have) you use[ds]? (an? )?" + _GEN + r"\b.{0,40}\b(to|for|when|in|on) (writ|complet|fill|prepar|apply|answer|creat|generat)\w*",
    re.I)
# Planted in a posting's text: only the "instructions to an AI" forms.
PLANTED = re.compile(
    r"\b(if|when) (you('re| are)|this is (being )?(read|written|completed) by) (an? )?" + _AI + r"\b"
    r"|ignore (all |any |the )?(previous|prior|above|earlier) (instructions|prompts?)"
    r"|\b" + _AI + r"s? (should|must|will|need to) (write|include|answer|respond|say|mention|reply|add)", re.I)


def trick(text: str) -> Optional[str]:
    m = TRICK.search(text or "")
    return m.group(0) if m else None


# ----------------------------------------------------------------- planner

def plan(schema: FormSchema, profile: Dict, library: Dict[str, str],
         materials: Dict[str, str], job: Dict = None,
         model: Callable[[List[Field], FormSchema, List[Answer]], Dict[str, Dict]] = None) -> Plan:
    """Build the full answer plan for one form.

    library:   {question_key: answer}
    materials: {"resume_path", "cover_letter", "cover_letter_path"}
    model:     callable(fields, schema, answered) -> {field_id: {"answer": ..., "reason": ...}}
               or None when no model is available (those fields then park).
    """
    out = Plan()
    job = job or {}
    pending: List[Field] = []
    harness_first = _harness_on(profile, "form_picker")

    def add(f: Field, value: Value, source: str, note: str = ""):
        out.answers.append(Answer(f.id, f.label, f.type, f.kind, value, source,
                                  f.required, note))

    posting = re.sub(r"<[^>]+>", " ", schema.description_html or job.get("description") or "")
    planted = PLANTED.search(posting)
    if planted:
        out.flagged.append(Field(id="_posting", label=f"Posting text: \"{planted.group(0)}\"",
                                 type="text", required=True))
    elif posting.strip():
        p = _harness(profile, "planted_guard", lambda so: so.planted(posting))
        if p is not None and p >= _sure(profile):
            out.flagged.append(Field(id="_posting", label=f"Posting text looks like instructions to AI "
                                                          f"(Harness, {p:.0%} sure)", type="text", required=True))
    for f in schema.fields:
        if trick(f"{f.label} {f.description}"):
            out.flagged.append(f)
            continue
        # A control the executor can't operate (video answer, unknown type):
        # never guess at it; a required one parks the application for you.
        if f.type == "unsupported":
            (out.missing if f.required else out.skipped).append(f)
            continue
        # -- documents
        if f.kind == "resume" and f.type == "file":
            if materials.get("resume_path"):
                add(f, materials["resume_path"], "materials")
            else:
                (out.missing if f.required else out.skipped).append(f)
            continue
        if f.kind == "cover_letter" and not f.required and \
                not (profile.get("preferences") or {}).get("include_optional_cover_letter", True):
            out.skipped.append(f)       # Settings > Tuning: optional letters off
            continue
        if f.kind == "cover_letter":
            if f.type == "file" and materials.get("cover_letter_path"):
                add(f, materials["cover_letter_path"], "materials")
            elif f.type in ("textarea", "text") and materials.get("cover_letter"):
                add(f, materials["cover_letter"], "materials")
            elif f.required:
                out.missing.append(f)
            else:
                out.skipped.append(f)
            continue
        if f.kind in ("resume_text", "cover_letter_text"):
            out.skipped.append(f)          # alternatives to the uploaded files
            continue
        if re.search(r"latitude|longitude", f.id + " " + f.label, re.I):
            out.skipped.append(f)          # set by the location picker itself
            continue

        if f.kind == "education":
            v = _education_value(f, profile)
            if v:
                add(f, v, "profile")
            else:
                (out.missing if f.required else out.skipped).append(f)
            continue

        # -- 1. profile
        name = _name_kind(f)
        if name:
            c = profile.get("contact", {})
            if name == "full_name":
                v = c.get("full_name") or " ".join(x for x in (c.get("first_name"), c.get("last_name")) if x)
            else:
                v = (c.get("preferred_name") or c.get("first_name")) if name == "preferred_name" else c.get(name)
            if v:
                add(f, v, "profile")
            else:
                (out.missing if f.required else out.skipped).append(f)
            continue
        v = _location_value(f, profile) if f.kind == "location" else _profile_value(f.kind, profile)
        if v and f.options:
            v = pick_option(f, v)
        if v:
            add(f, v, "profile")
            continue
        if f.kind != "custom" and f.kind != "eeo" and f.kind != "location":
            (out.missing if f.required else out.skipped).append(f)
            continue

        # -- 2. eeo
        if f.kind == "eeo" or (f.section or "").startswith("eeo"):
            key = next((k for pat, k in EEO_KEYS if re.search(pat, f.label, re.I)), None)
            want = (profile.get("eeo") or {}).get(key) if key else None
            picked = pick_option(f, want) if want else None
            labels = [o.label for o in f.options]
            if not picked and want and re.match(r"\s*(no\b|i am not|i do not|i don.?t have)", want, re.I):
                nos = [l for l in labels if re.match(r"\s*no\b", l, re.I)]
                picked = nos[0] if len(nos) == 1 else None
            if not picked:
                # Voluntary self-identification: decline rather than guess.
                picked = next((l for l in labels if DECLINE.search(l)), None)
            if picked:
                add(f, picked, "eeo")
            elif f.required:
                out.missing.append(f)
            else:
                out.skipped.append(f)
            continue

        # -- consent / acknowledgement: a single-option required select
        if f.type == "consent" and f.options:
            add(f, f.options[0].label, "consent", "acknowledgement")
            continue

        # -- 3. rule
        want = _rule(f, profile, job)
        if want is not None:
            text = ("Yes" if want else "No") if isinstance(want, bool) else str(want)
            picked = pick_option(f, want) if (f.options or f.type == "boolean") else text
            if picked and harness_first and _choice_field(f):
                # Profile-backed rules are the source of truth for facts and
                # explicit preferences. Don't let Harness or a writing model
                # override them; reserve Harness for questions without a rule.
                add(f, picked, "rule")
                continue
            if picked:
                add(f, picked, "rule")
                continue

        # -- 4. library
        saved = library.get(question_key(f.label, (job or {}).get("company"))) if job else None
        if saved is None:
            saved = library.get(question_key(f.label))
        if saved is not None:
            picked = pick_option(f, saved) if f.options else saved
            if picked:
                add(f, picked, "library")
                continue

        pending.append(f)

    # -- 4b. Harness (System 1): unresolved choice and checkbox questions in one
    # call (harness_features.form_picker), then saved-answer reuse. The rest goes
    # to the model.
    if harness_first:
        pending = _harness_pick(pending, profile, add, out, schema)
    pending = _harness_answers(pending, profile, library, add, choices=not harness_first)

    # -- 5. model, one call for everything left
    if pending and model is not None:
        try:
            got = model(pending, schema, list(out.answers)) or {}
        except llm.LLMUnavailable:
            raise
        except Exception as e:                      # never fatal: they park
            got = {}
            for f in pending:
                f.description = (f.description + f" [model error: {e}]").strip()
        for f in pending:
            r = got.get(f.id) or {}
            ans = r.get("answer")
            if ans in (None, "", []):
                (out.missing if f.required else out.skipped).append(f)
                continue
            picked = pick_option(f, ans) if f.options else ans
            if picked and HEARD.search(f.label) and re.match(r"\s*other\b", str(picked), re.I):
                picked = None                       # "Other" for "how did you hear": never
            if picked and not f.options and has_placeholder(picked):
                f.description = (f.description + " [model answer had placeholder text]").strip()
                (out.missing if f.required else out.skipped).append(f)
            elif picked:
                add(f, picked, "model", r.get("reason", ""))
            else:
                (out.missing if f.required else out.skipped).append(f)
    else:
        for f in pending:
            (out.missing if f.required else out.skipped).append(f)
    return out


# ------------------------------------------------------------ Harness (System 1)

def _sure(profile: Dict) -> float:
    from . import system_one
    return system_one.confidence(profile) if system_one.checks_on() else 1.0


def _harness(profile: Dict, feature: str, fn):
    """fn(system_one) when that Harness use is on; None when off or unreachable."""
    from . import system_one
    if not system_one.enabled(profile, feature):
        return None
    try:
        return fn(system_one)
    except system_one.TriageError:
        return None


def _harness_on(profile: Dict, feature: str) -> bool:
    from . import system_one
    return system_one.enabled(profile, feature)


HEARD = re.compile(r"how (did )?you (hear|heard|find|found|learn)|where did you (hear|find)|referral source", re.I)


def _choice_field(f: Field) -> bool:
    """Pick-one, yes/no and lone-checkbox questions: the ones Harness answers.
    Never "how did you hear": a guess there is a catch-all ("Other")."""
    return f.type != "multiselect" and (bool(f.options) or f.type == "boolean") and not HEARD.search(f.label)


def _harness_pick(pending: List[Field], profile: Dict, add, out: Plan, schema: FormSchema) -> List[Field]:
    """Harness batches unresolved choice questions. Profile-backed rules are
    applied before this function and remain authoritative."""
    from .profile import fact_base
    choice = [f for f in pending if _choice_field(f)]
    if not choice:
        return pending
    items = [(f.id, f"{f.label} {f.description}".strip()[:600],
              [o.label for o in f.options] or ["Yes", "No"]) for f in choice]
    got = _harness(profile, "form_picker", lambda so: so.pick_many(
        items, fact_base(profile, "answers"), context=f"{schema.title} at {schema.company}")) or {}
    sure, left = _sure(profile), []
    for f in pending:
        if not _choice_field(f):
            left.append(f)
            continue
        pick, conf = got.get(f.id, (None, 0.0))
        lone = len(f.options) == 1
        if f.id in got and conf >= sure and (pick or lone):
            if pick:
                add(f, pick, "harness", f"picked by Harness ({conf:.0%} sure)")
            elif f.required:
                left.append(f)                 # a required box Harness would leave empty: the model decides
            else:
                out.skipped.append(f)          # left unticked
        else:
            left.append(f)
    return left


def _harness_answers(pending: List[Field], profile: Dict, library: Dict[str, str], add,
                 choices: bool = True) -> List[Field]:
    from .profile import fact_base
    sure, left, facts = _sure(profile), [], None
    for f in pending:
        q = f"{f.label} {f.description}".strip()
        # A lone option ("I currently work here") is a yes/no: Harness would always pick it.
        if choices and len(f.options) >= 2 and f.type != "multiselect" and not HEARD.search(f.label):
            facts = facts if facts is not None else fact_base(profile, "answers")
            got = _harness(profile, "form_choices",
                       lambda so: so.pick_option(q, [o.label for o in f.options], facts))
            if got and got[0] and got[1] >= sure:
                add(f, got[0], "harness", f"picked by Harness ({got[1]:.0%} sure)")
                continue
        elif not f.options and f.type in ("text", "textarea") and library:
            keys = list(library)[:40]
            got = _harness(profile, "library_reuse", lambda so: so.library_match(f.label, keys))
            if got and got[0] and got[1] >= sure and not has_placeholder(library[got[0]]):
                add(f, library[got[0]], "library", f"saved answer matched by Harness ({got[1]:.0%} sure)")
                continue
        left.append(f)
    return left


# ------------------------------------------------------------ model adapter

MODEL_INSTRUCTIONS = """You fill in job application questions for one candidate.

Answer ONLY from the candidate fact base and the job context given. Never
invent employers, dates, numbers, credentials, or personal circumstances.

For each question:
- If the facts support an answer, give it. For choice questions, answer with
  the exact text of one option (or several for multi-select).
- If it is a conditional follow-up ("If yes, ...", "If you selected Other ...")
  that does not apply given the other answers, answer "N/A".
- "How did you hear about us": the option that names LinkedIn (a LinkedIn job
  post when there are several); never "Other" or a catch-all. If none names
  LinkedIn, answer null.
- Questions about your own prior familiarity with the company or opinions no
  fact covers: choose the plainest truthful option (for example, learned about
  the company through this posting); for free text, answer from the job and
  your facts rather than null.
- Hiring logistics the facts don't contradict (available to interview, in
  person or by video; consent to standard background checks; acknowledging a
  policy or notice): answer Yes.
- If it asks for a personal fact the base does not contain (date of birth,
  references, a specific salary, an attestation or signature), answer null.
- Free-text answers: 2-5 sentences, first person, specific, plain words, no
  em-dashes, no filler adjectives. Never mention the fact base, the resume or
  "available figures"; when the facts lack something the question asks for,
  say plainly what is true instead ("I didn't carry a renewal quota there").
Give a short reason for each answer citing which fact it rests on."""

MODEL_SCHEMA = {
    "type": "object",
    "properties": {"answers": {"type": "array", "items": {
        "type": "object",
        "properties": {"id": {"type": "string"},
                       "answer": {"anyOf": [{"type": "string"}, {"type": "null"},
                                            {"type": "array", "items": {"type": "string"}}]},
                       "reason": {"type": "string"}},
        "required": ["id", "answer", "reason"], "additionalProperties": False}}},
    "required": ["answers"], "additionalProperties": False}


def answer_model(facts: str, voice: str = ""):
    """Adapter: returns the `model` callable plan() expects, backed by llm.py.

    Written answers (textareas) go to the writing model; choices and short
    fields to the answer model (Settings > Answer model; blank = the writing
    model). The two run at once, and a required question the answer model
    leaves blank gets one more try on the writing model."""
    from concurrent.futures import ThreadPoolExecutor
    from . import llm

    def ask(fields: List[Field], schema: FormSchema, answered: List[Answer], purpose: str) -> Dict[str, Dict]:
        if not fields:
            return {}
        qs = []
        for f in fields:
            line = f'- id: {f.id}\n  question: {f.label}\n  type: {f.type}'
            if f.description:
                line += f"\n  help: {f.description[:300]}"
            if f.options:
                line += "\n  options: " + " | ".join(o.label for o in f.options[:60])
            qs.append(line)
        ctx = (f"JOB: {schema.title} at {schema.company} ({schema.location})\n"
               f"DESCRIPTION:\n{norm(schema.description_html)[:6000]}\n\n"
               "ALREADY ANSWERED ON THIS FORM:\n" +
               "\n".join(f"- {a.question_text}: {a.value}" for a in (answered or [])
                         if a.source != "materials")[:3000] +
               "\n\nQUESTIONS:\n" + "\n".join(qs))
        instructions = MODEL_INSTRUCTIONS + (
            "\n\nWRITING VOICE for free-text answers (tone only; facts still come from "
            "the fact base):\n\n" + voice if voice.strip() else "")
        res = llm.json_call(instructions, ctx, MODEL_SCHEMA, facts=facts, purpose=purpose)
        return {a["id"]: a for a in res.get("answers", [])}

    def call(fields: List[Field], schema: FormSchema,
             answered: List[Answer]) -> Dict[str, Dict]:
        if llm.model_for("answers") == llm.model_for("writing"):
            return ask(fields, schema, answered, "answers")
        written = [f for f in fields if f.type == "textarea"]
        quick = [f for f in fields if f.type != "textarea"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            a = pool.submit(ask, quick, schema, answered, "answers")
            w = pool.submit(ask, written, schema, answered, "writing")
            got = {**a.result(), **w.result()}
        blank = [f for f in quick if f.required and (got.get(f.id) or {}).get("answer") in (None, "", [])]
        if blank:
            got.update({k: v for k, v in ask(blank, schema, answered, "writing").items()
                        if v.get("answer") not in (None, "", [])})
        return got
    return call
