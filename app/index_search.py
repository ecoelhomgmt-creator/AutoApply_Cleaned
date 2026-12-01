"""
The job index - AIApply's search engine, on someone else's servers.

AIApply does not poll company boards. Every queue search is one query against
its own pre-built index of ~2.3M postings gathered from 11 ATSes, already
enriched with seniority, salary, remote type and skills; the model then
evaluates the hits. The closest public equivalent is JobDataLake: ~1.8M
enriched postings from 25k+ companies, whose apply links point straight at the
employer's ATS form.

Two ways in:
  * JDL_API_KEY set  -> the JSON REST API (1 credit per request).
  * no key (default) -> the free public MCP endpoint (500 calls/day, no
                        signup). It answers in formatted text, parsed below.

A search costs one call per title per page - a few dozen calls a day at the
default 4-hour cadence, well inside the free allowance.
"""
import json
import os
import re
import time
from typing import Dict, List, Optional

import requests

MCP_URL = "https://mcp.jobdatalake.com"
API_URL = "https://api.jobdatalake.com/v1/jobs"
UA = "AutoApply/1.0 (personal job search)"
RESERVE = 25            # stop before the free daily allowance runs dry


class IndexUnavailable(RuntimeError):
    pass


def _remote_label(remote_type: str) -> str:
    return {"fully_remote": "Remote", "hybrid": "Hybrid", "on_site": "On-site"}.get(remote_type or "", "")


# ------------------------------------------------------------ free endpoint

class _Mcp:
    """Minimal MCP client over streamable HTTP: initialize once, then call tools."""

    def __init__(self):
        self.sid = None
        self.n = 0
        self.remaining: Optional[int] = None
        # The endpoint pins a session to one instance with an affinity cookie
        # (GAESA); without it later calls fail "no valid session id".
        self.http = requests.Session()

    def _post(self, payload: Dict) -> Optional[Dict]:
        h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
             "User-Agent": UA}
        if self.sid:
            h["Mcp-Session-Id"] = self.sid
        for attempt in range(3):
            r = self.http.post(MCP_URL, headers=h, json=payload, timeout=60)
            if r.status_code in (429, 502, 503, 504) and attempt < 2:
                time.sleep(2 + 3 * attempt)
                continue
            break
        if r.status_code >= 400:
            raise IndexUnavailable(f"index HTTP {r.status_code}: {r.text[:200]}")
        self.sid = r.headers.get("mcp-session-id", self.sid)
        body = r.text
        if "text/event-stream" in r.headers.get("content-type", ""):
            body = "\n".join(l[5:].strip() for l in body.splitlines() if l.startswith("data:"))
        try:
            return json.loads(body) if body.strip() else None
        except ValueError:               # truncated reply: treated like an empty one
            return None

    def start(self):
        self._post({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "autoapply", "version": "1.0"}}})
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def call(self, tool: str, args: Dict) -> str:
        if self.sid is None:
            self.start()
        self.n += 1
        payload = {"jsonrpc": "2.0", "id": self.n, "method": "tools/call",
                   "params": {"name": tool, "arguments": args}}
        try:
            res = self._post(payload)
        except IndexUnavailable as e:
            if "session" not in str(e).lower():
                raise
            res = None
        if not res:
            # Session expired or lost, or an empty reply (seen intermittently):
            # start over once.
            self.sid = None
            self.start()
            res = self._post(payload)
        if not res or "error" in res:
            raise IndexUnavailable(f"index error: {(res or {}).get('error')}")
        result = res["result"]
        text = "\n".join(c.get("text", "") for c in result.get("content", []) if c.get("type") == "text")
        if result.get("isError"):
            raise IndexUnavailable(text[:300])
        m = re.search(r"(\d+)\s*/\s*\d+\s+free calls remaining", text)
        if m:
            self.remaining = int(m.group(1))
        return text


_ITEM = re.compile(r"^\s*\d+\.\s+\*\*(?P<title>.+?)\*\*\s+at\s+(?P<company>.+?)\s*$", re.M)


def parse_listing(text: str) -> List[Dict]:
    """Parse the endpoint's numbered result list into normalised hits."""
    out = []
    starts = list(_ITEM.finditer(text))
    for i, m in enumerate(starts):
        block = text[m.end(): starts[i + 1].start() if i + 1 < len(starts) else len(text)]
        lines = [l.strip() for l in block.strip().splitlines() if l.strip()]
        meta = lines[0] if lines and not re.match(r"^(Skills|Apply|ID):", lines[0]) else ""
        parts = [p.strip() for p in meta.split("|")]
        loc, remote, salary = (" | ".join(parts[:-2]), parts[-2], parts[-1]) if len(parts) >= 3 \
            else (meta, "", "")
        field = lambda k: next((l.split(":", 1)[1].strip() for l in lines if l.startswith(k + ":")), "")
        url = field("Apply")
        if not url:
            continue
        lo = hi = None
        sm = re.findall(r"\$(\d+(?:\.\d+)?)k", salary)
        if sm:
            lo, hi = int(float(sm[0])), int(float(sm[-1]))
        out.append({"title": m.group("title").strip(), "company": m.group("company").strip(),
                    "location": loc, "remote_type": remote, "salary_min_k": lo, "salary_max_k": hi,
                    "skills": [s.strip() for s in field("Skills").split(",") if s.strip()],
                    "url": url, "handle": field("ID")})
    return out


def _found(text: str) -> int:
    m = re.search(r"Found\s+([\d,]+)\s+jobs?", text)
    return int(m.group(1).replace(",", "")) if m else 0


# ---------------------------------------------------------------- REST API

def _rest(params: Dict) -> Dict:
    r = requests.get(API_URL, params=params, timeout=60,
                     headers={"X-API-Key": os.environ["JDL_API_KEY"], "User-Agent": UA})
    if r.status_code == 402:
        raise IndexUnavailable("index credits used up (HTTP 402)")
    r.raise_for_status()
    return r.json()


def _from_rest(j: Dict) -> Dict:
    return {"title": j.get("title", ""), "company": j.get("company_name", ""),
            "location": ", ".join(j.get("locations") or []), "remote_type": j.get("remote_type") or "",
            "salary_min_k": j.get("salary_min_usd"), "salary_max_k": j.get("salary_max_usd"),
            "skills": j.get("required_skills") or [], "seniority": j.get("seniority") or [],
            "url": j.get("url", ""), "handle": j.get("job_handle", ""),
            "posted_at": time.strftime("%Y-%m-%d", time.gmtime(j["posted_at"])) if j.get("posted_at") else ""}


# ------------------------------------------------------------------ search

def search(titles: List[str], max_pages: int = 2, per_page: int = 50, days: int = 30,
           log=print) -> Dict:
    """One query per desired title, US postings from the last `days` days.
    Returns {"hits": [...], "found": total the index reported, "calls": n,
    "remaining": free calls left today or None}."""
    hits, found, calls = [], 0, 0
    seen = set()
    client = None if os.environ.get("JDL_API_KEY") else _Mcp()
    for title in titles:
        for page in range(1, max_pages + 1):
            if client and client.remaining is not None and client.remaining <= RESERVE:
                log(f"index: stopping, only {client.remaining} free calls left today")
                return {"hits": hits, "found": found, "calls": calls, "remaining": client.remaining}
            if client:
                try:
                    text = client.call("search_jobs", {"query": title, "countries": "US",
                                                       "posted_within": f"{days}d",
                                                       "per_page": per_page, "page": page})
                except IndexUnavailable as e:
                    if "index error" not in str(e):
                        raise
                    log(f"index: skipped '{title}': {e}")
                    client = _Mcp()
                    break
                batch, total = parse_listing(text), _found(text)
            else:
                data = _rest({"q": title, "countries": "US", "per_page": per_page, "page": page,
                              "posted_after": int((time.time() - days * 86400) * 1000)})
                batch, total = [_from_rest(j) for j in data.get("jobs", [])], data.get("found", 0)
            calls += 1
            if page == 1:
                found += total
            for h in batch:
                if h["url"] not in seen:
                    seen.add(h["url"])
                    h["query"] = title
                    hits.append(h)
            if page * per_page >= total or not batch:
                break
    return {"hits": hits, "found": found, "calls": calls,
            "remaining": client.remaining if client else None}
