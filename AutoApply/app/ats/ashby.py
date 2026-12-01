"""
Ashby. Job pages are a React app that loads the posting - application form
included - from Ashby's GraphQL endpoint (operation ApiJobPosting). We make
the same request the page makes. A posting that is gone comes back null.

Every Ashby form carries an invisible reCAPTCHA (`recaptchaAction` on the
posting): it scores the browser at submit time and shows nothing to a normal
visitor. It is noted here so the executor knows to submit from a real
browser, not treated as a block.
"""
import re

import requests

from .base import Closed, Field, FormSchema, Option, Unsupported

ENDPOINT = "https://jobs.ashbyhq.com/api/non-user-graphql?op=ApiJobPosting"

QUERY = """
query ApiJobPosting($organizationHostedJobsPageName: String!, $jobPostingId: String!) {
  jobPosting(organizationHostedJobsPageName: $organizationHostedJobsPageName,
             jobPostingId: $jobPostingId) {
    id title locationName workplaceType employmentType descriptionHtml
    recaptchaAction isListed
    applicationForm {
      id
      sections {
        title
        fieldEntries {
          ... on FormFieldEntry {
            id isRequired descriptionHtml
            field
          }
        }
      }
    }
  }
}"""

_TYPE = {
    "String": "text", "LongText": "textarea", "Email": "email",
    "Phone": "phone", "File": "file", "ValueSelect": "select",
    "MultiValueSelect": "multiselect", "Boolean": "boolean", "Date": "date",
    "Number": "number", "Location": "location", "SocialLink": "url",
    "Score": "select",
}

_SYSTEM = {"_systemfield_name": "full_name", "_systemfield_email": "email",
           "_systemfield_phone": "phone", "_systemfield_resume": "resume",
           "_systemfield_location": "location",
           "_systemfield_cover_letter": "cover_letter"}


def parse_url(url: str):
    m = re.search(r"jobs\.ashbyhq\.com/([^/?#]+)/([0-9a-f-]{36})", url)
    if not m:
        raise Unsupported(f"not an Ashby job URL: {url}")
    return m.group(1), m.group(2)


def _kind(path: str, title: str) -> str:
    if path in _SYSTEM:
        return _SYSTEM[path]
    t = (title or "").lower()
    if "linkedin" in t:
        return "linkedin"
    if "github" in t:
        return "github"
    if re.fullmatch(r"(?:phone|phone number|mobile phone|mobile number)", t):
        return "phone"
    if re.fullmatch(r"(?:location(?: \(city, state\))?|current location|city(?:, state)?|country)", t):
        return "location"
    if re.search(r"\b(website|portfolio)\b", t):
        return "website"
    if re.search(r"\b(gender|race|ethnic|veteran|disab|hispanic|latino)", t):
        return "eeo"
    return "custom"


def fetch(url: str, timeout: int = 20) -> FormSchema:
    org, posting = parse_url(url)
    r = requests.post(ENDPOINT, timeout=timeout, json={
        "operationName": "ApiJobPosting", "query": QUERY,
        "variables": {"organizationHostedJobsPageName": org,
                      "jobPostingId": posting}})
    r.raise_for_status()
    body = r.json()
    jp = (body.get("data") or {}).get("jobPosting")
    if not jp:
        raise Closed(f"ashby {org}/{posting} is closed or unlisted")

    fields = []
    for sec in (jp.get("applicationForm") or {}).get("sections") or []:
        for fe in sec.get("fieldEntries") or []:
            f = fe.get("field") or {}
            path = f.get("path") or f.get("id") or ""
            t = _TYPE.get(f.get("type"), "text")
            opts = [Option(str(v.get("label")), str(v.get("value")))
                    for v in f.get("selectableValues") or []]
            fields.append(Field(
                id=path, label=(f.get("title") or "").strip(), type=t,
                required=bool(fe.get("isRequired")), options=opts,
                kind=_kind(path, f.get("title")),
                section=sec.get("title") or "application",
                description=re.sub(r"<[^>]+>", " ", fe.get("descriptionHtml") or "").strip()))

    return FormSchema(
        ats="ashby", url=url, apply_url=f"https://jobs.ashbyhq.com/{org}/{posting}/application",
        live=True, title=jp.get("title", ""), company=org,
        location=jp.get("locationName", ""), description_html=jp.get("descriptionHtml", ""),
        fields=fields, captcha="recaptcha_invisible" if jp.get("recaptchaAction") else "",
        meta={"org": org, "posting_id": posting,
              "form_id": (jp.get("applicationForm") or {}).get("id"),
              "workplace": jp.get("workplaceType")})
