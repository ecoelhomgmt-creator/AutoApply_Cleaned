"""
Oracle Recruiting Cloud (Oracle HCM "Candidate Experience"). Postings live at
https://{host}/hcmUI/CandidateExperience/{lang}/sites/{site}/job/{id}; the
public REST API behind the career site gives search results and the full
posting (description, qualifications, street-level work locations).

Applications go through a multi-step candidate account flow that AutoApply
does not fill yet: the reader returns no fields and marks the job a hand-off
(`meta.handoff`), so the applier prepares materials and leaves the submit to you.
"""
import re
from typing import Dict, List
from urllib.parse import quote

import requests

from .base import Closed, FormSchema, Unsupported

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AutoApply/1.0", "Accept": "application/json"}
API = "https://{host}/hcmRestApi/resources/latest"


def parse_url(url: str):
    m = re.search(r"https?://([^/]+\.oraclecloud\.com)/hcmUI/CandidateExperience/[^/]+/sites/([^/]+)/"
                  r"(?:job|requisitions/preview)/(\d+)", url)
    if not m:
        raise Unsupported(f"not an Oracle Recruiting job URL: {url}")
    return m.group(1), m.group(2), m.group(3)


def posting_url(host: str, site: str, job_id: str) -> str:
    return f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{job_id}"


def _places(d: Dict) -> str:
    """'Denver, CO; Boulder, CO' from the street-level locations."""
    out = []
    for loc in (d.get("workLocation") or []) + (d.get("otherWorkLocations") or []):
        city, state = loc.get("TownOrCity"), loc.get("Region2") or loc.get("Region1")
        if city and state:
            out.append(f"{city}, {state}")
    return "; ".join(dict.fromkeys(out)) or d.get("PrimaryLocation") or ""


def search(host: str, site: str, keyword: str, limit: int = 25) -> List[Dict]:
    # The finder's ; , = must reach Oracle unencoded, so the URL is built by hand.
    finder = f"findReqs;siteNumber={site},keyword={quote(keyword)},limit={limit},sortBy=RELEVANCY"
    url = (API.format(host=host) + "/recruitingCEJobRequisitions?onlyData=true"
           "&expand=requisitionList.secondaryLocations&finder=" + finder)
    r = requests.get(url, headers=UA, timeout=30)
    r.raise_for_status()
    items = r.json().get("items") or [{}]
    return [{"id": str(j["Id"]), "title": j.get("Title", ""), "location": j.get("PrimaryLocation", ""),
             "url": posting_url(host, site, str(j["Id"]))}
            for j in items[0].get("requisitionList") or []]


def fetch(url: str, timeout: int = 20) -> FormSchema:
    host, site, job_id = parse_url(url)
    r = requests.get(API.format(host=host) + "/recruitingCEJobRequisitionDetails?expand=all&onlyData=true"
                     f"&finder=ById;Id=%22{job_id}%22,siteNumber={site}", headers=UA, timeout=timeout)
    if r.status_code == 404:
        raise Closed(f"oracle {host}/{job_id} is gone")
    r.raise_for_status()
    items = r.json().get("items") or []
    if not items or not items[0].get("Title"):
        raise Closed(f"oracle {host}/{job_id} is no longer posted")
    d = items[0]
    description = "".join(d.get(k) or "" for k in ("ExternalDescriptionStr", "ExternalResponsibilitiesStr",
                                                   "ExternalQualificationsStr", "CorporateDescriptionStr"))
    workplace = (d.get("WorkplaceType") or "").strip()
    location = _places(d)
    if workplace and workplace.lower() not in location.lower():
        location = f"{location} ({workplace})"
    return FormSchema(
        ats="oracle", url=url, apply_url=posting_url(host, site, job_id) + "/apply/email", live=True,
        title=d.get("Title", ""), company="", location=location, description_html=description,
        fields=[], account_required=True,
        meta={"host": host, "site": site, "job_id": job_id, "handoff": True,
              "posted": d.get("ExternalPostedStartDate")})
