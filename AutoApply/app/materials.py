"""
Per-job materials: a tailored resume (PDF) and a tailored cover letter (text
+ PDF) - AIApply's "tailoring your resume / customising your cover letter".

The model selects and rephrases from the fact base only. It cannot add an
employer, a date, a number or a tool that is not already there; the result
is checked against the fact base before anything is rendered, and a resume
that fails the check is not used.
"""
import os
import re
from typing import Dict, List

from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import LETTER
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import inch
from reportlab.platypus import ListFlowable, ListItem, Paragraph, SimpleDocTemplate, Spacer

from . import llm
from .db import HOME
from .profile import fact_base

OUT_DIR = os.path.join(HOME, "materials")

GUARDRAILS = """HARD RULES:
- Use ONLY facts in the candidate fact base. Never invent metrics, employers,
  dates, titles, certifications, tools, or degrees. Never inflate scope.
- Keep every number exactly as written in the fact base.
- Education is degree + school + year only. Never add a field of study.
- Plain words. No em-dashes. No filler ("passionate", "results-driven",
  "proven track record", "dynamic", "synergy", "leverage").
- If the job asks for something the facts do not cover, leave it out.
  Do not imply adjacent experience."""

TAILOR_INSTRUCTIONS = """You tailor a candidate's resume and write a cover letter
for one job.

Resume: rewrite the summary (2-3 sentences) toward this job, and for each
experience entry choose the 3-5 bullets most relevant to the job, lightly
rephrased to use the job's vocabulary where the facts genuinely match. Every
bullet starts with a past-tense verb. Order skills by relevance to the job.

Cover letter: 3 short paragraphs, under {max_words} words, addressed "Dear Hiring
Team,". Why this role, two concrete matches from the facts, a plain close.
Signed with the candidate's name.

""" + GUARDRAILS

SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "experience": {"type": "array", "items": {
            "type": "object",
            "properties": {"company": {"type": "string"}, "title": {"type": "string"},
                           "bullets": {"type": "array", "items": {"type": "string"}}},
            "required": ["company", "title", "bullets"], "additionalProperties": False}},
        "skills": {"type": "array", "items": {"type": "string"}},
        "cover_letter": {"type": "string"},
    },
    "required": ["summary", "experience", "skills", "cover_letter"],
    "additionalProperties": False}


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")[:40]


LETTER_INSTRUCTIONS = """You write a cover letter for one job from the candidate's
resume. 3 short paragraphs, under {max_words} words, addressed "Dear Hiring Team,".
Why this role, two concrete matches from the resume, a plain close. Signed with
the candidate's name.

""" + GUARDRAILS.replace("fact base", "resume")

LETTER_SCHEMA = {"type": "object", "properties": {"cover_letter": {"type": "string"}},
                 "required": ["cover_letter"], "additionalProperties": False}


def check(tailored: Dict, profile: Dict, source: str = "master") -> list:
    """Problems that mean the output cannot be used. Numbers and employers
    must all exist in the fact base; no em-dashes."""
    facts = fact_base(profile, source)
    problems = []
    experience = tailored.get("experience") or []
    text = " ".join([tailored.get("summary", ""), tailored.get("cover_letter", "")] +
                    [b for e in experience for b in e["bullets"]])
    # Whole numbers only ("9" must not pass because "99%" exists); thousands
    # separators dropped on both sides so "15,000" matches "15,000".
    known_numbers = {n.strip(".") for n in re.findall(r"\d[\d.]*", re.sub(r"(?<=\d),(?=\d)", "", facts))}
    for num in set(re.findall(r"\$?\d[\d,.]*\s?(?:%|[bBmMkK]\b|billion|million)?", text)):
        core = re.sub(r"[^\d.]", "", num).strip(".")
        if core and core not in known_numbers:
            problems.append(f"number not in fact base: {num.strip()}")
    known = {e["company"].lower() for e in profile.get("experience", [])}
    for e in experience:
        if e["company"].lower() not in known:
            problems.append(f"unknown employer: {e['company']}")
    if "—" in text:
        problems.append("contains an em-dash")
    from .planner import PLACEHOLDER
    hit = PLACEHOLDER.search(text)
    if hit:
        problems.append(f"placeholder text: {hit.group(0)}")
    problems += _harness_unsupported([b for e in experience for b in e["bullets"]], facts, profile)
    return problems


def _harness_unsupported(bullets: List[str], facts: str, profile: Dict) -> List[str]:
    """Second fact-check (harness_features.resume_check): bullets Harness is sure the
    facts don't support. Bullets copied from the facts are skipped."""
    from . import system_one
    new = [b for b in bullets if b and b not in facts]
    if not new or not system_one.enabled(profile, "resume_check"):
        return []
    try:
        support = system_one.unsupported(new, facts)
    except system_one.TriageError:
        return []
    floor = 1 - system_one.confidence(profile)
    return [f"Harness: not supported by your facts ({p:.0%}): {b[:80]}"
            for b, p in support.items() if p is not None and p <= floor]


def with_voice(instructions: str, profile: Dict) -> str:
    """Your writing style guide (Settings > Applications > Writing style) for
    the cover letter and free text. Facts still come only from the fact base."""
    from .profile import tuning
    voice = (tuning(profile, "writing_voice") or "").strip()
    if not voice:
        return instructions
    return (instructions + "\n\nWRITING VOICE - write the cover letter and any free text "
            "in this voice. Its greeting, sign-off and structure replace the defaults above. "
            "Its examples show tone only: every number, credential and claim must still "
            "come from the fact base (licenses that lapsed are described as lapsed).\n\n" + voice)


def tailor(job: Dict, profile: Dict) -> Dict:
    prompt = _job_prompt(job)
    from .profile import tuning
    instructions = with_voice(TAILOR_INSTRUCTIONS.replace(
        "{max_words}", str(int(tuning(profile, "cover_letter_max_words")))), profile)
    out = llm.json_call(instructions, prompt, SCHEMA, facts=fact_base(profile, "master"),
                        effort="medium", max_tokens=12000, purpose="writing")
    return _clean_letter(out, profile)


def write_letter(job: Dict, profile: Dict) -> Dict:
    """Cover letter only, grounded in the uploaded resume."""
    from .profile import tuning
    instructions = with_voice(LETTER_INSTRUCTIONS.replace(
        "{max_words}", str(int(tuning(profile, "cover_letter_max_words")))), profile)
    out = llm.json_call(instructions, _job_prompt(job), LETTER_SCHEMA,
                        facts=fact_base(profile, "resume"), effort="medium",
                        max_tokens=4000, purpose="writing")
    return _clean_letter(out, profile)


def _job_prompt(job: Dict) -> str:
    return (f"JOB: {job.get('title')} at {job.get('company')} ({job.get('location', '')})\n\n"
            f"DESCRIPTION:\n{re.sub(r'<[^>]+>', ' ', job.get('description') or '')[:12000]}")


def _clean_letter(out: Dict, profile: Dict) -> Dict:
    out["cover_letter"] = out["cover_letter"].replace(" — ", ", ").replace("—", ", ")
    name = profile["contact"]["full_name"]
    out["cover_letter"] = re.sub(r"\[(?:candidate|your) name\]", name,
                                  out["cover_letter"], flags=re.I)
    return out


# --------------------------------------------------------------- rendering

_BASE = dict(fontName="Helvetica", fontSize=10, leading=13, alignment=TA_LEFT)
S = {
    "name": ParagraphStyle("name", **{**_BASE, "fontName": "Helvetica-Bold", "fontSize": 16, "leading": 19}),
    "contact": ParagraphStyle("contact", **{**_BASE, "fontSize": 9.5}),
    "h": ParagraphStyle("h", **{**_BASE, "fontName": "Helvetica-Bold", "fontSize": 11, "spaceBefore": 9, "spaceAfter": 3}),
    "role": ParagraphStyle("role", **{**_BASE, "fontName": "Helvetica-Bold"}),
    "body": ParagraphStyle("body", **_BASE),
    "letter": ParagraphStyle("letter", **{**_BASE, "fontSize": 11, "leading": 15, "spaceAfter": 10}),
}


def _esc(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def render_resume(tailored: Dict, profile: Dict, path: str) -> str:
    c, a = profile["contact"], profile["address"]
    by_company = {e["company"]: e for e in profile.get("experience", [])}
    story = [Paragraph(_esc(c["full_name"]), S["name"]),
             Paragraph(_esc(" | ".join(x for x in (a.get("city_state"), c.get("phone"),
                                                    c.get("email"), c.get("linkedin")) if x)),
                       S["contact"]),
             Paragraph("SUMMARY", S["h"]), Paragraph(_esc(tailored["summary"]), S["body"]),
             Paragraph("EXPERIENCE", S["h"])]
    for e in tailored["experience"]:
        src = by_company.get(e["company"], {})
        story.append(Paragraph(
            f"{_esc(e['title'])}, {_esc(e['company'])}"
            f"<font name='Helvetica' size='9.5'>  |  {_esc(src.get('start', ''))} - {_esc(src.get('end', ''))}"
            f"{'  |  ' + _esc(src['location']) if src.get('location') else ''}</font>", S["role"]))
        story.append(ListFlowable([ListItem(Paragraph(_esc(b), S["body"]), leftIndent=12)
                                   for b in e["bullets"]], bulletType="bullet", start="•",
                                  leftIndent=12))
        story.append(Spacer(1, 4))
    story += [Paragraph("SKILLS", S["h"]), Paragraph(_esc(", ".join(tailored["skills"])), S["body"])]
    if profile.get("licenses"):
        story += [Paragraph("LICENSES", S["h"]), Paragraph(_esc(", ".join(profile["licenses"])), S["body"])]
    story.append(Paragraph("EDUCATION", S["h"]))
    for ed in profile.get("education", []):
        story.append(Paragraph(_esc(f"{ed['degree']}, {ed['school']}  |  {ed['year']}"), S["body"]))
    if profile.get("languages"):
        story += [Paragraph("LANGUAGES", S["h"]), Paragraph(_esc(", ".join(
            f"{l['language']} ({l['level']})" for l in profile["languages"])), S["body"])]
    SimpleDocTemplate(path, pagesize=LETTER, leftMargin=0.7 * inch, rightMargin=0.7 * inch,
                      topMargin=0.6 * inch, bottomMargin=0.6 * inch,
                      title=f"{c['full_name']} - Resume", author=c["full_name"]).build(story)
    return path


def render_letter(text: str, profile: Dict, path: str) -> str:
    c = profile["contact"]
    story = [Paragraph(_esc(c["full_name"]), S["name"]),
             Paragraph(_esc(" | ".join(x for x in (c.get("phone"), c.get("email")) if x)), S["contact"]),
             Spacer(1, 18)]
    story += [Paragraph(_esc(p).replace("\n", "<br/>"), S["letter"])
              for p in re.split(r"\n\s*\n", text.strip())]
    SimpleDocTemplate(path, pagesize=LETTER, leftMargin=inch, rightMargin=inch,
                      topMargin=inch, bottomMargin=inch,
                      title=f"{c['full_name']} - Cover Letter", author=c["full_name"]).build(story)
    return path


TEMPLATE_INSTRUCTIONS = """You adapt the candidate's own resume (TEMPLATE, the
version that already gets interviews) for one job, and write a cover letter.

First decide: would edits materially improve this candidate's odds for THIS
posting? If the template already leads with what the job asks for, set
tailor=false and return the template's text unchanged. Only tailor when the
job wants something the template undersells, buries, or leaves out.

When tailoring, translate - don't just reorder. Read the job description's
responsibilities and requirements, then show how the candidate's real work maps
onto them, written in the job's own terms. A reader who only knows this job
should see a candidate who already does it.
- headline: up to 5 short focus areas separated by "  |  ", named the way the
  job names them (e.g. "Implementation", "Client Onboarding", "Partner
  Enablement") wherever the facts back it.
- summary: 3-4 sentences, under 80 words, opening with the job's core function
  and the candidate's matching experience in those words.
- skills: 3-4 labelled lines (label + text); labels and terms taken from the
  job description, most relevant first, each backed by the facts.
- experience: one entry per template role, same order (titles, employers and
  dates are fixed and not yours to change). Rewrite each bullet so the action
  and outcome use the job's vocabulary where the candidate's facts support it.
  Lead each role with
  the bullets that answer the job's top requirements. You may add one bullet
  from FULL HISTORY when it covers a stated requirement, at most one per role.
- Tailor heavily. List the job's top 6-8 responsibilities and requirements,
  then make each one visible on the page in the job's exact phrases (its
  nouns, verbs and titles for the work), mapped to a real fact. Every bullet
  should echo at least one of them. Never drop experience: every fact and
  number in the template stays on the page, reworded toward the job and
  ordered by relevance (merge two bullets rather than lose one). A template
  bullet copied with light edits is a failure.
- Languages listed in the applicant fact base go in the headline, summary or cover letter
  only when the job asks for bilingual or language skills; otherwise they stay
  in the Languages line alone.
- Every rewritten bullet must describe the same real work, with the same
  numbers. Translation changes the words, never the facts.
- Keep the total length about the template's so it stays one page.
- Keep the template's strongest verified results in the summary or the first
  two bullets of the corresponding role. Never add metrics absent from the fact base.

Cover letter: 3 short paragraphs, under {max_words} words, "Dear Hiring Team,",
why this role, two concrete matches written in the job's terms, a plain close,
signed with the name.

""" + GUARDRAILS.replace(
    """- If the job asks for something the facts do not cover, leave it out.
  Do not imply adjacent experience.""",
    """- Showing transferable experience in the job's language is expected; claiming
  a tool, title, license, industry or responsibility the facts do not support
  is not. If a requirement has no real counterpart in the facts, leave it out.""")

TEMPLATE_SCHEMA = {
    "type": "object",
    "properties": {
        "tailor": {"type": "boolean"},
        "reason": {"type": "string"},
        "headline": {"type": "string"},
        "summary": {"type": "string"},
        "skills": {"type": "array", "items": {
            "type": "object", "properties": {"label": {"type": "string"}, "text": {"type": "string"}},
            "required": ["label", "text"], "additionalProperties": False}},
        "experience": {"type": "array", "items": {
            "type": "object", "properties": {"bullets": {"type": "array", "items": {"type": "string"}}},
            "required": ["bullets"], "additionalProperties": False}},
        "cover_letter": {"type": "string"},
    },
    "required": ["tailor", "reason", "headline", "summary", "skills", "experience", "cover_letter"],
    "additionalProperties": False}



ALWAYS_TAILOR = """Always tailor: set tailor=true and rewrite the template heavily for
this posting, even when it is already a close fit. Lead with what the job asks for."""


def tailor_template(job: Dict, profile: Dict, template: Dict, always: bool = False) -> Dict:
    """One model call: whether to adapt the template for this job (always, when
    `always`), the adapted text if so, and the cover letter."""
    import json as _json
    from .profile import tuning
    instructions = TEMPLATE_INSTRUCTIONS.replace(
        "{max_words}", str(int(tuning(profile, "cover_letter_max_words"))))
    if always:
        start, end = instructions.index("First decide:"), instructions.index("When tailoring,")
        instructions = instructions[:start] + ALWAYS_TAILOR + "\n\n" + instructions[end:]
    instructions = with_voice(instructions, profile)
    view = {k: template[k] for k in ("headline", "summary", "skills")}
    view["experience"] = [{"role": f"{e['title']} | {e['company']} | {e['dates']}", "bullets": e["bullets"]}
                          for e in template["experience"]]
    prompt = "TEMPLATE:\n" + _json.dumps(view, indent=1) + "\n\n" + _job_prompt(job)
    out = llm.json_call(instructions, prompt, TEMPLATE_SCHEMA, facts=fact_base(profile, "both"),
                        effort="high", max_tokens=12000, purpose="writing")
    return _clean_letter(out, profile)


def apply_template(template: Dict, edits: Dict) -> Dict:
    """The template with the model's edits; fixed fields stay as they are."""
    import copy
    d = copy.deepcopy(template)
    d["headline"], d["summary"] = edits["headline"].strip() or d["headline"], edits["summary"].strip()
    if edits["skills"]:
        d["skills"] = [{"label": s["label"].strip().rstrip(":"), "text": s["text"].strip()}
                       for s in edits["skills"][:4]]
    for i, role in enumerate(d["experience"]):
        if i < len(edits["experience"]) and edits["experience"][i]["bullets"]:
            limit = len(role["bullets"]) + 1        # every template fact, plus one from history
            role["bullets"] = [b.strip() for b in edits["experience"][i]["bullets"][:limit] if b.strip()]
    return d


def check_template(edits: Dict, profile: Dict, template: Dict) -> list:
    """Numbers must exist in the resume or the full history; no em-dashes;
    one entry per template role."""
    text = {"summary": edits["summary"], "cover_letter": edits["cover_letter"],
            "experience": [{"company": "", "bullets": e["bullets"]} for e in edits["experience"]]}
    text["summary"] += " " + edits["headline"] + " " + " ".join(s["text"] for s in edits["skills"])
    problems = [p for p in check(text, profile, "both") if not p.startswith("unknown employer")]
    if edits["tailor"] and len(edits["experience"]) != len(template["experience"]):
        problems.append("experience entries do not match the template's roles")
    return problems


def prepare(job: Dict, profile: Dict, tailored: Dict = None, mode: str = None) -> Dict:
    """Resume + cover letter for one job. Returns the materials dict the planner
    and the submission record use. Raises ValueError if the check fails.

    mode "uploaded": your resume PDF as-is, letter written from it.
    mode "template": your resume, adapted in its own layout only when the job
                     calls for it (otherwise the PDF as-is); letter in the same call.
    mode "template_always": the same, adapted for every job.
    mode "tailored": the resume builder, from the full history in profile.yaml."""
    from .profile import resume_path, tuning
    mode = mode or ("tailored" if tailored else tuning(profile, "resume_mode"))
    uploaded = resume_path(profile)
    if mode in ("uploaded", "template", "template_always") and not uploaded:
        raise ValueError("no resume uploaded; add one in Preferences or switch to the resume builder")
    folder = os.path.join(OUT_DIR, f"{_slug(job.get('company'))}_{_slug(job.get('title'))}")
    os.makedirs(folder, exist_ok=True)
    who = _slug(profile["contact"]["full_name"])
    if mode in ("template", "template_always"):
        from . import resume_template
        template = resume_template.load()
        edits = tailor_template(job, profile, template, always=mode == "template_always")
        problems = check_template(edits, profile, template)
        if problems:
            raise ValueError("tailored resume failed the fact check: " + "; ".join(problems[:5]))
        letter = render_letter(edits["cover_letter"], profile, os.path.join(folder, f"{who}-cover-letter.pdf"))
        resume, source = uploaded, "uploaded"
        if edits["tailor"]:
            try:
                resume = resume_template.render(apply_template(template, edits),
                                                os.path.join(folder, f"{who}-resume.pdf"))
                source = "template"
            except ValueError:
                resume = uploaded          # would not fit one page: send the original
        return {"resume_path": resume, "cover_letter": edits["cover_letter"], "cover_letter_path": letter,
                "resume_source": source, "tailor_reason": edits["reason"]}
    if mode == "uploaded":
        letter = write_letter(job, profile)
        problems = check(letter, profile, "resume")
        if problems:
            raise ValueError("cover letter failed the fact check: " + "; ".join(problems[:5]))
        path = render_letter(letter["cover_letter"], profile,
                             os.path.join(folder, f"{who}-cover-letter.pdf"))
        return {"resume_path": uploaded, "cover_letter": letter["cover_letter"],
                "cover_letter_path": path, "resume_source": "uploaded"}
    tailored = tailored or tailor(job, profile)
    problems = check(tailored, profile)
    if problems:
        raise ValueError("tailoring failed the fact check: " + "; ".join(problems[:5]))
    resume = render_resume(tailored, profile, os.path.join(folder, f"{who}-resume.pdf"))
    letter = render_letter(tailored["cover_letter"], profile,
                           os.path.join(folder, f"{who}-cover-letter.pdf"))
    return {"resume_path": resume, "cover_letter": tailored["cover_letter"],
            "cover_letter_path": letter, "tailored": tailored, "resume_source": "tailored"}
