"""
Rippling Recruiting (ats.rippling.com). The apply page is a Next.js app whose
server-rendered __NEXT_DATA__ carries the whole application definition under
jobPost.activeJobApplication: `basicQuestions` (name, email, phone, location,
resume, ...) and `additionalQuestions` (the employer's custom forms). We read
that instead of guessing at the page. A closed posting has no jobPost.

The page renders every field inside a container whose data-testid is the
field key the executor fills by:
  basic       input-<oid> / [data-testid=<oid>]
  custom      customQuestions.<form id>.<question uniqueKey>
  EEO         eeoc.gender | eeoc.race | eeoc.hispanicOrLatino | eeoc.veteranStatus
  SMS consent sms_opt_in (radio; optional, left unanswered)

The form is guarded by Cloudflare Turnstile ("managed"): normally invisible to
a real browser. A visible challenge is handed to you; nothing here solves one.
"""
import json
import re

import requests

from .base import Closed, Field, FormSchema, Option, Unsupported

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")

_BASIC = {"first_name": ("first_name", "text"), "last_name": ("last_name", "text"),
          "email": ("email", "email"), "phone_number": ("phone", "phone"),
          "location": ("location", "location"), "linkedin_link": ("linkedin", "url"),
          "website_link": ("website", "url"), "resume": ("resume", "file"),
          "cover_letter": ("cover_letter", "file"), "current_company": ("custom", "text")}

# Rippling's fixed EEO questionnaire (same on every board).
EEOC = [
    ("eeoc.gender", "Gender", ["Male", "Female", "Non-binary", "Choose not to disclose"]),
    ("eeoc.race", "Race", ["American Indian or Alaskan Native", "Asian", "Black or African American",
                           "Middle Eastern or North African", "White",
                           "Native Hawaiian or other Pacific Islander", "Two or more races",
                           "Choose not to disclose"]),
    ("eeoc.hispanicOrLatino", "Hispanic or Latino", ["Yes", "No", "Choose not to disclose"]),
    ("eeoc.veteranStatus", "Veteran status", [
        "I am not a protected veteran",
        "I identify as one or more of the classifications of a protected veteran",
        "Choose not to disclose"]),
]

SCALE_4 = ["Strong No", "No", "Yes", "Strong Yes"]


def parse_url(url: str):
    m = re.search(r"ats\.rippling\.com/(?:[a-z]{2}-[A-Za-z0-9]+/)?([^/?#]+)/jobs/([0-9a-f-]{36})", url)
    if not m:
        raise Unsupported(f"not a Rippling job URL: {url}")
    return m.group(1), m.group(2)


def _text(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html or "")).strip()


def _custom(form_id: str, q: dict) -> Field:
    key = f"customQuestions.{form_id}.{q['uniqueKey']}"
    qt, choices = q.get("questionType", ""), q.get("strChoices") or []
    if qt == "YES_NO_SCALE_4":
        ftype, opts = "select", SCALE_4
    elif qt in ("KNOCKOUT", "SINGLE_SELECT_DROPDOWN", "SINGLE_SELECT_RADIO"):
        ftype, opts = "select", choices
    elif qt in ("MULTI_SELECT", "MULTI_SELECT_DROPDOWN", "MULTI_SELECT_CHECKBOX"):
        ftype, opts = "multiselect", choices
    elif qt in ("LONG_ANSWER", "PARAGRAPH"):
        ftype, opts = "textarea", []
    elif qt == "DATE":
        ftype, opts = "date", []
    elif qt in ("SHORT_ANSWER", "NUMBER"):
        ftype, opts = ("number" if qt == "NUMBER" else "text"), []
    else:
        # Unknown control: keep it so a required one parks the job for you
        # instead of being skipped on the live form.
        ftype, opts = "unsupported", choices
    title = (q.get("title") or "").strip()
    kind = "eeo" if re.search(r"\b(gender|race|ethnic|veteran|disab|hispanic|latino)", title, re.I) else "custom"
    return Field(id=key, label=title, type=ftype, required=bool(q.get("isRequired")),
                 options=[Option(o, o) for o in opts], kind=kind, section="questions",
                 description=_text(q.get("description")),
                 max_length=q.get("maxChars"))


def fetch(url: str, timeout: int = 20) -> FormSchema:
    slug, job_id = parse_url(url)
    apply_url = f"https://ats.rippling.com/{slug}/jobs/{job_id}/apply"
    r = requests.get(apply_url, headers={"User-Agent": UA}, timeout=timeout)
    if r.status_code == 404:
        raise Closed(f"rippling {slug}/{job_id} not found")
    r.raise_for_status()
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', r.text, re.S)
    if not m:
        raise Unsupported("Rippling page had no application data")
    data = (json.loads(m.group(1)).get("props") or {}).get("pageProps", {}).get("apiData") or {}
    post = data.get("jobPost")
    if not post:
        raise Closed(f"rippling {slug}/{job_id} is closed")
    app = post.get("activeJobApplication") or {}
    if not app:
        raise Closed(f"rippling {slug}/{job_id} is not accepting applications")

    fields = []
    for b in app.get("basicQuestions") or []:
        oid = b.get("oid", "")
        if oid == "pronouns":
            continue                      # optional, never volunteered
        kind, ftype = _BASIC.get(oid, ("custom", "text"))
        label = (b.get("title") or oid).strip()
        if oid == "location":
            # The picker wants "City, ST" to find the right place.
            label = "Location (city, state)"
        fields.append(Field(id=oid, label=label, type=ftype, required=bool(b.get("required")),
                            kind=kind, section="application"))
    for form in app.get("additionalQuestions") or []:
        for q in (form.get("form") or {}).get("questions") or []:
            fields.append(_custom(form.get("id", ""), q))
    if post.get("eeocQuestionnaireEnabled") and post.get("eeocQuestionnaireEnabledForJobPost", True):
        for key, label, opts in EEOC:
            fields.append(Field(id=key, label=label, type="select", required=False,
                                options=[Option(o, o) for o in opts], kind="eeo", section="eeo"))
    desc = post.get("description") or {}
    description = "".join(desc.get(k) or "" for k in ("company", "role")) if isinstance(desc, dict) else str(desc)
    locations = post.get("workLocations") or data.get("workLocations") or []
    return FormSchema(
        ats="rippling", url=url, apply_url=apply_url, live=True,
        title=post.get("name", ""), company=post.get("companyName") or slug,
        location="; ".join(locations), description_html=description, fields=fields,
        captcha="turnstile",
        meta={"slug": slug, "job_id": job_id, "pay": post.get("payRangeDetails") or [],
              "employment_type": post.get("employmentType")})
