"""
Workday. Every employer runs its own site: {tenant}.wd{N}.myworkdayjobs.com/
[{locale}/]{site}/job/{...}/{posting}. The public "CXS" JSON API behind the
career site gives the posting's title, description, location and whether it
still takes applications - our liveness check.

The application itself is a multi-page wizard (My Information, My Experience,
Application Questions, Voluntary Disclosures, Self Identify, Review) that only
exists in the browser, so the reader returns no fields: app/workday_flow.py
reads and answers each page live. Element ids were taken from Workday's own
candidate-experience bundle (data-automation-id).
"""
import re
from urllib.parse import urlparse

import requests

from .base import Closed, FormSchema, Unsupported

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
_LOCALE = re.compile(r"^[a-z]{2}-[A-Z]{2}$")


def parse_url(url: str):
    """-> (host, tenant, site, posting_path) where posting_path is the part
    after /job/ (it may hold a location segment)."""
    u = urlparse(url)
    host = u.netloc.lower()
    if not host.endswith("myworkdayjobs.com"):
        raise Unsupported(f"not a Workday career site URL: {url}")
    parts = [p for p in u.path.split("/") if p]
    if parts and _LOCALE.match(parts[0]):
        parts = parts[1:]
    if "job" not in parts or parts.index("job") == 0:
        raise Unsupported(f"not a Workday job URL: {url}")
    i = parts.index("job")
    site = parts[i - 1]
    path = "/".join(p for p in parts[i + 1:] if p not in ("apply", "applyManually",
                                                          "autofillWithResume",
                                                          "useMyLastApplication"))
    if not path:
        raise Unsupported(f"no posting in Workday URL: {url}")
    return host, host.split(".")[0], site, path


def fetch(url: str, timeout: int = 20) -> FormSchema:
    host, tenant, site, path = parse_url(url)
    api = f"https://{host}/wday/cxs/{tenant}/{site}/job/{path}"
    r = requests.get(api, headers={"User-Agent": UA, "Accept": "application/json"}, timeout=timeout)
    if r.status_code in (404, 410):
        raise Closed(f"workday {host}/{path} is gone")
    if r.status_code == 403 and '"S22"' in r.text:
        # Workday answers "permission denied" (S22) for postings taken down;
        # live postings on the same site read fine.
        raise Closed(f"workday {host}/{path} is no longer public")
    r.raise_for_status()
    d = r.json()
    info = d.get("jobPostingInfo") or {}
    if not info or info.get("canApply") is False or info.get("posted") is False:
        raise Closed(f"workday {host}/{path} is not accepting applications")
    posting = f"https://{host}/{site}/job/{path}"
    # hiringOrganization is the legal entity ("Parametric Technology (UK)
    # Limited"); the index's brand name is preferred, the tenant is the fallback.
    legal = (d.get("hiringOrganization") or {}).get("name") or ""
    company = tenant.replace("-", " ").title()
    return FormSchema(
        ats="workday", url=url, apply_url=posting + "/apply", live=True,
        title=info.get("title") or "", company=company,
        location=info.get("location") or "",
        description_html=info.get("jobDescription") or "",
        fields=[], account_required=True,
        meta={"legal_entity": legal, "host": host, "tenant": tenant, "site": site, "posting": path,
              "posting_url": posting, "job_id": info.get("jobReqId") or info.get("id"),
              "resume_parsing": bool(info.get("includeResumeParsing")),
              "questionnaire": bool(info.get("questionnaireId"))})
