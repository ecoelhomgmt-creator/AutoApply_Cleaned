"""
Discovery: AIApply's "jqm run" - find postings, keep the plausible ones, and
record the funnel (hits_initial -> hits_evaluated -> jobs_added).

Two sources, set by AUTOAPPLY_SOURCES (default "index,boards"):

  index   the way AIApply finds jobs: one search per desired title against a
          large pre-built index of postings (index_search.py). Hits on an
          ATS we can't fill are refused, like AIApply's `ats_not_supported`;
          the rest have their live form read before they are queued.
  boards  the public board APIs of the companies in boards.yaml - a short
          list of employers you want covered whatever the index says.

A cheap, free pre-filter (title words, location, work type, exclusions) runs
before anything reaches the model, so only plausible postings cost a match
call.

A board posting that was listed and no longer is gets marked `expired`, the
same status AIApply uses - but only after it is missing from a complete
fetch of that board, so a network blip never expires anything. Index
postings are re-read right before applying instead.
"""
import json
import os
import re
import time
from typing import Dict, List, Tuple

import requests
import yaml

from . import db
from .db import HOME

BOARDS = os.path.join(HOME, "boards.yaml")
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AutoApply/1.0"}


def _strip(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html or "")).strip()


def fetch_board(b: Dict) -> List[Dict]:
    """All postings on one board, normalised. Raises on HTTP failure so the
    caller knows the fetch was incomplete."""
    ats, slug, company = b["ats"], b["slug"], b["company"]
    out = []
    if ats == "greenhouse":
        r = requests.get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs",
                         params={"content": "true"}, headers=UA, timeout=30)
        r.raise_for_status()
        import html as h
        for j in r.json().get("jobs", []):
            out.append({"id": f"greenhouse:{j['id']}", "ats": ats, "company": company,
                        "title": j.get("title", ""), "url": j.get("absolute_url", ""),
                        "location": (j.get("location") or {}).get("name", ""),
                        "description": _strip(h.unescape(j.get("content", ""))),
                        "posted_at": (j.get("first_published") or j.get("updated_at") or "")[:10]})
    elif ats == "lever":
        r = requests.get(f"https://api.lever.co/v0/postings/{slug}", params={"mode": "json"},
                         headers=UA, timeout=30)
        r.raise_for_status()
        for j in r.json():
            cat = j.get("categories") or {}
            out.append({"id": f"lever:{j['id']}", "ats": ats, "company": company,
                        "title": j.get("text", ""), "url": j.get("hostedUrl", ""),
                        "location": cat.get("location", "") or ", ".join(cat.get("allLocations") or []),
                        "description": _strip(j.get("descriptionPlain") or j.get("description", "")) + " " +
                        " ".join(_strip(l.get("content", "")) for l in j.get("lists") or []) + _lever_pay(j),
                        "posted_at": time.strftime("%Y-%m-%d", time.gmtime((j.get("createdAt") or 0) / 1000))})
    elif ats == "ashby":
        r = requests.get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}",
                         params={"includeCompensation": "true"}, headers=UA, timeout=30)
        r.raise_for_status()
        for j in r.json().get("jobs", []):
            if j.get("isListed") is False:
                continue
            loc = j.get("location", "")
            if j.get("isRemote") and "remote" not in loc.lower():
                loc = (loc + " (Remote)").strip()
            out.append({"id": f"ashby:{j['id']}", "ats": ats, "company": company,
                        "title": j.get("title", ""), "url": j.get("jobUrl", ""),
                        "location": loc, "description": _strip(j.get("descriptionPlain") or j.get("descriptionHtml", ""))
                        + _ashby_pay(j),
                        "posted_at": (j.get("publishedAt") or "")[:10]})
    return out


def _lever_pay(j: Dict) -> str:
    """Lever and Ashby keep posted pay outside the description; append it so
    the salary filter and salary asks see it."""
    r = j.get("salaryRange") or {}
    if r.get("min") and r.get("max") and (r.get("interval") or "").startswith("per-year"):
        return f" Compensation: ${r['min']:,.0f} - ${r['max']:,.0f} per year."
    return ""


def _ashby_pay(j: Dict) -> str:
    summary = (j.get("compensation") or {}).get("compensationTierSummary")
    return f" Compensation: {summary}." if summary else ""


def dedup_key(company: str, title: str) -> str:
    t = re.sub(r"\s*[-–|(,]\s*(remote|hybrid|onsite|us|usa)\b.*$", "", (title or "").lower())
    return f"{(company or '').lower()}|{re.sub(r'[^a-z0-9]+', ' ', t).strip()}"


# ------------------------------------------------------------- pre-filter

_STOP = {"and", "of", "the", "a", "an", "senior", "sr", "junior", "jr", "i", "ii", "iii", "lead"}
# Role nouns say what level a job is, not what it is: "manager" alone would
# admit every manager posting. Titles must share a distinctive word.
_GENERIC = {"manager", "specialist", "consultant", "associate", "director", "analyst",
            "representative", "coordinator", "executive", "officer", "partner", "head",
            "principal", "staff", "team", "management", "operations", "engineer"}


_FOREIGN = re.compile(
    r"\b(emea|apac|europe|eu|uk|united kingdom|england|ireland|canada|mexico|latam|brazil|argentina|"
    r"colombia|chile|india|singapore|australia|new zealand|philippines|japan|china|korea|"
    r"germany|france|spain|portugal|italy|netherlands|belgium|poland|romania|ukraine|"
    r"sweden|norway|denmark|finland|switzerland|austria|czech|hungary|greece|turkey|israel|"
    r"uae|dubai|saudi|egypt|nigeria|kenya|south africa|vietnam|thailand|malaysia|indonesia|"
    r"pakistan|serbia|bulgaria|croatia|estonia|lithuania|latvia|costa rica|middle east|mena|"
    r"london|dublin|toronto|vancouver|montreal|berlin|paris|amsterdam|sydney|bangalore|"
    r"bengaluru|hyderabad|manila|tokyo|hong kong)\b")
_US = re.compile(r"\b(us|usa|u\.s\.|united states|north america|americas)\b")


_MONEY = r"\$\s?(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s*([kK])?"
_RANGE = re.compile(_MONEY + r"\s*(?:-|–|—|to)\s*(?:USD\s*)?" + _MONEY + r"(?=(?P<tail>[^.\n<]{0,40}))")


def salary_from_text(text: str):
    """Highest annual ceiling among dollar ranges written in a posting.

    Only ranges count ("$60,000 - $80,000", "$150K–$200K"), so lone figures
    like "$2B in assets" are ignored; hourly ranges are skipped.
    """
    best = None
    for m in _RANGE.finditer(re.sub(r"<[^>]+>", " ", text or "")):
        if re.search(r"/\s*h(ou)?r|per hour|hourly", m.group("tail"), re.I):
            continue
        high = float(m.group(3).replace(",", "")) * (1000 if m.group(4) else 1)
        if 20_000 <= high <= 1_000_000:
            best = max(best or 0, high)
    return best


_OTE = re.compile(r"\b(OTE|on[- ]target[- ]earnings|total target (?:cash|compensation))\b"
                  r"(?P<win>[^.\n]{0,160})", re.I)


def ote_from_text(text: str):
    """Highest on-target-earnings figure a posting states, e.g. "(OTE) for this
    role is $140,000" or "OTE $120K - $150K". None when it states none."""
    best = None
    for m in _OTE.finditer(re.sub(r"<[^>]+>", " ", text or "")):
        for amount, k in re.findall(_MONEY, m.group("win")):
            value = float(amount.replace(",", "")) * (1000 if k else 1)
            if 20_000 <= value <= 1_000_000:
                best = max(best or 0, value)
    return best


def salary_ceiling_usd(job: Dict):
    """Known upper end of a posted annual pay range, or None when unknown."""
    enriched = job.get("enriched") or {}
    if isinstance(enriched, str):
        try:
            enriched = json.loads(enriched)
        except ValueError:
            enriched = {}
    value = job.get("salary_max_k") or enriched.get("salary_max_k")
    if value in (None, "", 0):
        return salary_from_text(job.get("description") or "")
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value * (1000 if value < 1000 else 1)


_VARIABLE = re.compile(r"\b(commission|incentive|on[- ]target|OTE|variable (?:pay|comp))\b", re.I)


_OFFICE_IN_TEXT = re.compile(
    r"\blocation\s*:\s*(hybrid|on[- ]?site|in[- ]office)\s*[,\-]?\s*([a-z][a-z .]{1,30}?)(?=\s+about\b|\s*[.;|\n]|\s{2,}|$)"
    r"|\b(hybrid|in[- ]office|on[- ]?site) in (?:our |the )?([a-z][a-z .]{1,30}?) office",
    re.I)


def prefilter(job: Dict, profile: Dict) -> Tuple[bool, str]:
    """Free, deterministic screen before the model sees anything."""
    pref = profile.get("preferences", {})
    salary_floor = pref.get("salary_min")
    salary_ceiling = salary_ceiling_usd(job)
    if salary_floor and salary_ceiling and salary_ceiling < float(salary_floor):
        # Sales roles: a lower base is fine when on-target earnings clear the
        # OTE minimum (Settings > Job search).
        from .profile import tuning as _t
        text = job.get("description") or ""
        ote, ote_min = ote_from_text(text), _t(profile, "min_ote")
        # Commission or incentive pay on top: a lower base is fine down to
        # Settings > Job search > Minimum base with commission.
        base_min = float(_t(profile, "min_base_with_commission") or 0)
        variable = base_min and salary_ceiling >= base_min and _VARIABLE.search(text)
        if not (ote and ote_min and ote >= float(ote_min)) and not variable:
            return False, f"posted salary ceiling ${salary_ceiling:,.0f} below minimum ${float(salary_floor):,.0f}"
    title = job["title"].lower()
    if any(c.lower() == (job["company"] or "").lower() for c in pref.get("excluded_companies") or []):
        return False, "excluded company"
    # Companies already interviewing: also matches longer legal names that
    # start with the entry ("TD" -> "TD Bank"); they stay in scoring examples.
    company = (job["company"] or "").lower().strip()
    if any(c.strip() and re.match(re.escape(c.strip().lower()) + r"\b", company)
           for c in pref.get("interviewing_companies") or []):
        return False, "already interviewing"
    from .profile import tuning
    # "Assistant/Associate Vice President" (AVP) is a mid-level rank at banks
    # and investment firms, not the executive "vice president" an exclusion means.
    ranked = re.sub(r"\b(?:assistant|associate)\s+vice\s+president\b", "avp", title)
    # Terms match from the start of a word: "erp" blocks "ERP Consultant" but
    # not "Enterprise"; "trust administrat" still covers "administrator".
    blocked = next((t for t in tuning(profile, "excluded_title_terms") or []
                    if t.strip() and re.search(r"\b" + re.escape(t.strip().lower()), ranked)), None)
    if blocked:
        return False, f"title contains excluded term '{blocked.strip()}'"
    match_mode = tuning(profile, "title_match")
    if match_mode == "all_words":
        # Every word of at least one desired title, in any order ("Senior
        # Technical Consultant, Mid-Market" matches "Technical Consultant";
        # "Technical Program Manager" does not). Plurals are folded.
        def stems(text):
            return {w.rstrip("s") for w in re.findall(r"[a-z]+", text.lower()) if w not in _STOP}
        have = stems(title)
        wanted = [stems(t) for t in pref.get("desired_titles") or []]
        if wanted and not any(w and w <= have for w in wanted):
            return False, "title does not match any desired title"
    elif match_mode != "off":
        # "distinctive" skips role nouns like "manager"; "any_word" accepts them.
        skip = _STOP | (_GENERIC if match_mode == "distinctive" else set())
        words = set()
        for t in pref.get("desired_titles") or []:
            words |= {w for w in re.findall(r"[a-z]+", t.lower()) if w not in skip and len(w) > 3}
        hits = [w for w in words if re.search(rf"\b{w}", title)]
        if words and not hits:
            return False, "title does not match any desired title"

    if not pref.get("commute_origin_zip") and not pref.get("work_type"):
        return True, "no location restrictions configured"

    loc = (job.get("location") or "").lower()
    # Remote said in the office name or the title, not the location field:
    # "New York-Home Office", "Sales Consultant (Remote, USA)". A title naming
    # the whole country is a national role, not a territory around the office.
    said = job["title"].lower()
    if not re.search(r"\b(remote|anywhere|distributed)\b", loc) and (
            re.search(r"\bhome[ -]?(office|based)\b|work from home", loc) or re.search(r"\(\s*remote\b", said)):
        if re.search(r"\(\s*remote\W+(usa|us|united states)\b", said):
            job, loc = {**job, "location": "Remote, United States"}, "remote, united states"
        else:
            loc = f"{loc} (remote)".strip()
    modes = [m.lower() for m in pref.get("work_type") or []]
    enriched = job.get("enriched") or {}
    if isinstance(enriched, str):
        try:
            enriched = json.loads(enriched)
        except ValueError:
            enriched = {}
    arrangement = enriched.get("work_arrangement")
    workplace = str((arrangement if arrangement and arrangement.lower() != "unknown" else None)
                    or job.get("remote_type") or enriched.get("remote_type") or "").strip().lower().replace("-", "_").replace(" ", "_")
    # Boards tag some hybrid roles "Remote"; the posting text ("Location: Hybrid,
    # NYC", "hybrid in our New York City office") is what holds.
    office = _OFFICE_IN_TEXT.search(job.get("description") or "")
    if office and (workplace in {"fully_remote", "remote"} or re.search(r"\b(remote|anywhere)\b", loc)):
        mode, place = (office.group(1) or office.group(3)).lower(), (office.group(2) or office.group(4)).strip()
        workplace, loc = ("hybrid" if mode == "hybrid" else "on_site"), place.lower()
        job = {**job, "location": place}
    hybrid = workplace == "hybrid" or bool(re.search(r"\bhybrid\b", loc))
    onsite = workplace in {"on_site", "onsite", "on_site_only"} or bool(re.search(r"\bon[ _-]?site\b", loc))
    if not workplace and not hybrid and not re.search(r"\b(remote|anywhere|distributed)\b", loc):
        onsite = True  # an unlabeled office location must obey the on-site setting
    remote = not hybrid and not onsite and (workplace in {"fully_remote", "remote"} or
        bool(re.search(r"\b(remote|anywhere|distributed)\b", loc)))
    if remote:
        if "remote" not in modes:
            return False, "remote work excluded"
        # Workday sites often lead with a country code: "IN - Haryana - Remote".
        code = re.match(r"\s*([A-Z]{2})\s*-\s", job.get("location") or "")
        if code and code[1] != "US":
            return False, f"remote outside the US ({job['location']})"
        if _FOREIGN.search(loc) and not _US.search(loc):
            return False, f"remote outside the US ({job['location']})"
        if _FOREIGN.search(title) and not _US.search(title):
            return False, f"remote role for another region ({job['title']})"
        # A remote role tied to a place is a territory, not work-from-anywhere:
        # "Partner Account Manager - Reno", or a location naming one state
        # ("Remote, California", "Oklahoma City, OK, Remote"). It must be
        # within the radius. Several states ("Remote, Atlanta, GA, Orlando,
        # FL") are hubs of a national remote role and pass.
        origin = pref.get("commute_origin_zip") or profile.get("address", {}).get("zip")
        radius = pref.get("search_radius_miles")
        if tuning(profile, "territory_roles_in_radius") and origin and radius is not None:
            from . import geo
            suffix = re.split(r"\s[-–—]\s*|[-–—]\s+", re.sub(r"\([^)]*\)", "", job["title"]).strip())
            places = geo.resolve(suffix[-1]) if len(suffix) > 1 else []
            # "New York City (Remote)" is how Ashby labels a remote role with a
            # home office; "Remote in Boston, MA" or "Remote, California" ties it.
            home_office = re.fullmatch(r"[^,()]+(?:,\s*[A-Z]{2})?\s*\(Remote(?: US)?\)", (job.get("location") or "").strip())
            if not places and not home_office:
                places = geo.resolve(job.get("location") or "")
                if len({s for s, _ in places}) != 1:
                    places = []
            miles = geo.miles_to(origin, places)
            if miles is not None and miles > float(radius):
                return False, f"remote role tied to {places[0][0]}, {miles:.0f} miles away (limit {radius})"
        return True, "remote"
    if hybrid and "hybrid" not in modes:
        return False, "hybrid work excluded"
    if onsite and "onsite" not in modes:
        return False, "on-site work excluded"
    from . import geo
    origin = pref.get("commute_origin_zip") or profile.get("address", {}).get("zip")
    radius = pref.get("search_radius_miles")
    if not origin or radius is None:
        return False, "commute origin and radius must be set in Settings"
    distance = geo.nearest_miles(origin, job.get("location") or "")
    if distance is None:
        if tuning(profile, "unlocatable_office") == "keep":
            return True, f"distance unknown for {job.get('location') or 'unknown'}; kept by setting"
        return False, f"could not determine distance to {job.get('location') or 'unknown'}"
    if distance <= float(radius):
        return True, f"{distance:.0f} miles from {origin} (limit {radius})"
    return False, f"{distance:.0f} miles from {origin} exceeds {radius}-mile limit"


# -------------------------------------------------------------------- run

def native_id(s) -> str:
    """Our job id for a read form: "{ats}:{the ATS's own posting id}" - the same
    id the board poller uses, so one posting found both ways is one job."""
    native = {"greenhouse": s.meta.get("job_id"), "ashby": s.meta.get("posting_id"),
              "lever": s.meta.get("posting_id"),
              "workday": f"{s.meta.get('tenant')}/{s.meta.get('job_id')}",
              "rippling": s.meta.get("job_id"),
              "oracle": f"{s.meta.get('host', '').split('.')[0]}/{s.meta.get('job_id')}"}.get(s.ats)
    return f"{s.ats}:{native}"


def sources(profile: Dict = None) -> List[str]:
    """Settings > Tuning picks the sources; AUTOAPPLY_SOURCES overrides (tests)."""
    env = os.environ.get("AUTOAPPLY_SOURCES")
    if env:
        return [x.strip() for x in env.split(",") if x.strip()]
    from .profile import tuning
    return list(tuning(profile or {}, "sources"))


def run(conn, profile: Dict, log=print) -> Dict[str, int]:
    """Search every source, add new plausible postings as `pending`, expire the
    vanished. Returns the funnel counts."""
    funnel = {"boards": 0, "boards_failed": 0, "hits_initial": 0, "passed_filter": 0,
              "jobs_added": 0, "expired": 0, "index_found": 0, "index_unsupported": 0,
              "index_closed": 0, "index_calls": 0, "index_added": 0,
              "board_added": 0}
    src = sources(profile)
    if "index" in src:
        try:
            run_index(conn, profile, funnel, log)
        except Exception as e:           # the boards still run if the index is down
            funnel["index_error"] = f"{type(e).__name__}: {str(e)[:150]}"
            log(f"index search failed: {funnel['index_error']}")
    if "boards" in src:
        run_boards(conn, profile, funnel, log)
    recheck_open(conn, funnel, log)
    db.update_queue(conn, searched_at=db.now())
    conn.execute("INSERT INTO search_runs (finished_at, funnel) VALUES (?, ?)",
                 (db.now(), json.dumps(funnel)))
    conn.commit()
    log(f"discovery: {funnel}")
    return funnel


def recheck_open(conn, funnel: Dict, log=print) -> None:
    """Expire open jobs whose posting was taken down. Fully listed boards
    expire on their own above; index finds and searched career sites
    (Workday, Oracle) are only seen once, so each is read again."""
    import datetime as dt
    from . import ats
    fresh = (dt.datetime.now() - dt.timedelta(hours=1)).isoformat(timespec="seconds")
    rows = conn.execute(
        "SELECT id, url, source FROM jobs WHERE status IN ('pending','waiting_for_approval','approved')"
        " AND discovered_at < ?", (fresh,)).fetchall()
    for r in rows:
        kind = (r["source"] or "").split(":")[0]
        if kind != "index" and kind not in SEARCHED_BOARDS:
            continue
        try:
            ats.read(r["url"])
        except ats.Closed as e:
            if db.set_status_if(conn, r["id"], "expired", f"posting closed: {str(e)[:120]}",
                                expected=("pending", "waiting_for_approval", "approved")):
                funnel["expired"] += 1
        except Exception as e:           # unreachable is not closed; try again next search
            log(f"recheck: could not read {r['url']}: {type(e).__name__}: {str(e)[:80]}")
    conn.commit()


def _insert(conn, p: Dict, source: str, why: str, enriched: Dict = None, schema=None) -> None:
    conn.execute(
        """INSERT INTO jobs (id, ats, url, apply_url, company, title, location, description,
           posted_at, source, dedup_key, discovered_at, enriched, form_schema, schema_at,
           status, status_reason, status_updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'pending', ?, ?)""",
        (p["id"], p["ats"], p["url"], p.get("apply_url"), p["company"], p["title"], p["location"],
         (p.get("description") or "")[:30000], p.get("posted_at") or "", source,
         dedup_key(p["company"], p["title"]), db.now(),
         json.dumps(enriched) if enriched else None,
         json.dumps(schema.to_dict()) if schema else None, db.now() if schema else None,
         f"found: {why}", db.now()))
    db.event(conn, "found", f"Found {p['title']} at {p['company']}", p["id"])


def _duplicate(conn, company: str, title: str, location: str = "", profile: Dict = None) -> bool:
    """Same role, another city or another source - one application per role.
    Exact title match first; then Harness (harness_features.duplicates) compares the
    new title with the company's other postings."""
    if conn.execute("SELECT 1 FROM jobs WHERE dedup_key=? AND status NOT IN ('expired')",
                    (dedup_key(company, title),)).fetchone():
        return True
    from . import system_one
    if profile is None or not system_one.enabled(profile, "duplicates"):
        return False
    rows = conn.execute("SELECT id, title, location FROM jobs WHERE lower(company)=lower(?) "
                        "AND status NOT IN ('expired') ORDER BY discovered_at DESC LIMIT 15", (company,)).fetchall()
    if not rows:
        return False
    try:
        same, conf = system_one.same_role(title, location, [(r["id"], r["title"], r["location"] or "") for r in rows])
    except system_one.TriageError:
        return False
    return bool(same) and conf >= system_one.confidence(profile)


def _screen(p: Dict, profile: Dict) -> Tuple[bool, str]:
    """prefilter, plus search_rescue: a posting that fails only on its title is
    kept when Harness rates its title and opening lines a close fit."""
    ok, why = prefilter(p, profile)
    if ok or not why.startswith("title does not match"):
        return ok, why
    from . import system_one
    if not system_one.enabled(profile, "search_rescue"):
        return ok, why
    loose = {**profile, "preferences": {**(profile.get("preferences") or {}), "title_match": "off"}}
    if not prefilter(p, loose)[0]:
        return ok, why
    try:
        fit = system_one.relevance(p.get("title") or "", (p.get("description") or "")[:1500], profile)
    except system_one.TriageError:
        return ok, why
    from .profile import tuning
    need = float(tuning(profile, "harness_rescue_min_fit"))
    if fit is not None and fit >= need:
        return True, f"title kept by Harness (fit {fit:.1f}/4)"
    return ok, why


def run_index(conn, profile: Dict, funnel: Dict, log=print) -> None:
    from . import ats, index_search
    from .profile import tuning
    titles = (profile.get("preferences") or {}).get("desired_titles") or []
    res = index_search.search(titles, max_pages=int(tuning(profile, "index_pages_per_title")),
                              days=int(tuning(profile, "posted_within_days")), log=log)
    funnel["index_found"] = res["found"]
    funnel["index_calls"] = res["calls"]
    if res["remaining"] is not None:
        funnel["index_calls_left_today"] = res["remaining"]
    funnel["hits_initial"] += len(res["hits"])
    for h in res["hits"]:
        kind = ats.detect(h["url"])
        if kind not in ats.SUPPORTED:
            funnel["index_unsupported"] += 1
            continue
        if conn.execute("SELECT 1 FROM jobs WHERE url=? OR apply_url=?", (h["url"], h["url"])).fetchone():
            continue
        remote = index_search._remote_label(h.get("remote_type"))
        loc = h["location"] + (f" ({remote})" if remote == "Remote" and "remote" not in h["location"].lower() else "")
        ok, why = _screen({"title": h["title"], "company": h["company"], "location": loc,
                           "remote_type": h.get("remote_type"),
                           "salary_max_k": h.get("salary_max_k")}, profile)
        if not ok or _duplicate(conn, h["company"], h["title"], loc, profile):
            continue
        try:
            s = ats.read(h["url"])
        except ats.Closed:
            funnel["index_closed"] += 1
            continue
        except Exception as e:
            log(f"index: could not read {h['url']}: {type(e).__name__}: {str(e)[:80]}")
            continue
        jid = native_id(s)
        if db.get_job(conn, jid):
            continue
        funnel["passed_filter"] += 1
        enriched = {k: h[k] for k in ("remote_type", "salary_min_k", "salary_max_k", "skills", "seniority")
                    if h.get(k)}
        enriched["work_arrangement"] = remote or None
        _insert(conn, {"id": jid, "ats": s.ats, "url": h["url"], "apply_url": s.apply_url,
                       "company": h["company"] or s.company, "title": h["title"] or s.title,
                       "location": loc or s.location, "description": _strip(s.description_html),
                       "posted_at": h.get("posted_at")},
                source="index:jobdatalake", why=f"index search '{h['query']}', {why}",
                enriched=enriched, schema=s)
        funnel["jobs_added"] += 1
        funnel["index_added"] += 1
    conn.commit()


def search_workday_board(b: Dict, titles: List[str], per_title: int = 20) -> List[Dict]:
    """A Workday career site searched for each desired title through its public
    CXS API (big employers list thousands of postings, so it is never listed in
    full). Returns lightweight hits: title, location text, posting URL."""
    host, site = b["host"], b["site"]
    tenant = host.split(".")[0]
    api = f"https://{host}/wday/cxs/{tenant}/{site}/jobs"
    hdr = {**UA, "Accept": "application/json", "Content-Type": "application/json"}
    hits, seen = [], set()
    for t in titles:
        r = requests.post(api, headers=hdr, timeout=30,
                          json={"appliedFacets": {}, "limit": per_title, "offset": 0, "searchText": t})
        r.raise_for_status()
        for j in r.json().get("jobPostings") or []:
            path = j.get("externalPath") or ""
            if not path or path in seen:
                continue
            seen.add(path)
            hits.append({"title": j.get("title", ""), "company": b["company"],
                         "location": j.get("locationsText", ""),
                         "url": f"https://{host}/en-US/{site}{path}"})
    return hits


SEARCHED_BOARDS = ("workday", "oracle")


def search_oracle_board(b: Dict, titles: List[str], per_title: int = 25) -> List[Dict]:
    from .ats import oracle
    hits, seen = [], set()
    for t in titles:
        for h in oracle.search(b["host"], b["site"], t, limit=per_title):
            if h["id"] not in seen:
                seen.add(h["id"])
                hits.append({**h, "company": b["company"]})
    return hits


def run_workday_boards(conn, profile: Dict, boards: List[Dict], funnel: Dict, log=print) -> None:
    """Career sites searched per desired title (Workday, Oracle Recruiting)."""
    from . import ats
    titles = (profile.get("preferences") or {}).get("desired_titles") or []
    for b in boards:
        try:
            hits = (search_oracle_board if b["ats"] == "oracle" else search_workday_board)(b, titles)
        except Exception as e:
            funnel["boards_failed"] += 1
            log(f"board {b['company']} ({b['ats']}/{b['host']}) failed: {str(e)[:80]}")
            continue
        funnel["boards"] += 1
        funnel["hits_initial"] += len(hits)
        for h in hits:
            # Title screen first (free); the listing's location text is often
            # "3 Locations", so location is judged on the posting itself.
            ok, why = prefilter({**h, "location": "Remote"}, profile)
            if not ok and "remote" not in why:
                continue
            if _duplicate(conn, h["company"], h["title"], h.get("location") or "", profile):
                continue
            try:
                s = ats.read(h["url"])
            except Exception:
                continue
            p = {"id": native_id(s), "ats": s.ats, "company": b["company"], "title": s.title,
                 "url": h["url"], "apply_url": s.apply_url, "location": s.location,
                 "description": _strip(s.description_html)}
            if conn.execute("SELECT 1 FROM jobs WHERE id=?", (p["id"],)).fetchone():
                continue
            ok, why = prefilter(p, profile)
            if not ok:
                continue
            funnel["passed_filter"] += 1
            _insert(conn, p, source=f"{b['ats']}:{b['host']}", why=why, schema=s)
            funnel["jobs_added"] += 1
            funnel["board_added"] += 1
        conn.commit()


def run_boards(conn, profile: Dict, funnel: Dict, log=print) -> None:
    boards = (yaml.safe_load(open(BOARDS, encoding="utf-8")) or {}).get("boards", [])
    run_workday_boards(conn, profile, [b for b in boards if b.get("ats") in SEARCHED_BOARDS], funnel, log)
    for b in [b for b in boards if b.get("ats") not in SEARCHED_BOARDS]:
        try:
            postings = fetch_board(b)
        except Exception as e:
            funnel["boards_failed"] += 1
            log(f"board {b['company']} ({b['ats']}/{b['slug']}) failed: {str(e)[:80]}")
            continue
        funnel["boards"] += 1
        funnel["hits_initial"] += len(postings)
        seen = {p["id"] for p in postings}

        for p in postings:
            if conn.execute("SELECT 1 FROM jobs WHERE id=?", (p["id"],)).fetchone():
                continue
            ok, why = _screen(p, profile)
            if not ok:
                continue
            funnel["passed_filter"] += 1
            if _duplicate(conn, p["company"], p["title"], p.get("location") or "", profile):
                continue
            _insert(conn, p, source=f"{b['ats']}:{b['slug']}", why=why)
            funnel["jobs_added"] += 1
            funnel["board_added"] += 1

        # Expire what this complete fetch no longer lists.
        prefix = f"{b['ats']}:"
        live = conn.execute(
            "SELECT id FROM jobs WHERE source=? AND status IN ('pending','waiting_for_approval','approved')",
            (f"{b['ats']}:{b['slug']}",)).fetchall()
        for r in live:
            if r["id"].startswith(prefix) and r["id"] not in seen:
                db.set_status(conn, r["id"], "expired", "no longer listed on the board")
                funnel["expired"] += 1
        conn.commit()
