"""
Matching: AIApply's enrichment + fit score in one model call per posting.

Produces the fields AIApply's job records carry - fit_score (0-100),
key_matches, key_gaps, job_matching_reasons - plus the enrichment its index
stores (seniority, requirements, skills, visa sponsorship, work arrangement).

Then the gate, exactly as AIApply's apply_mode works:
  hitl    every match waits for you            -> waiting_for_approval
  hybrid  fit >= auto_approve_min_fit_score    -> approved
          otherwise                            -> waiting_for_approval
  auto    every match                          -> approved
  below min_fit_score in any mode              -> rejected ("low fit")

The rejection profile (your past reasons for turning matches down) is given
to the model so similar postings score lower, as AIApply's does.
"""
import datetime as dt
import json
import re
from typing import Dict, List

from . import db, discover, geo, llm, profile as profiles
from .profile import fact_base, tuning

INSTRUCTIONS = """You assess one candidate against one job posting, as an
experienced recruiter screening resumes. Do not output a score; fill in the
rubric and a formula turns it into one.

role_match (0-4): how close the day-to-day work is to roles that got this
candidate interviews (listed under OUTCOMES). 4 = same kind of role; 3 = close
cousin; 2 = related; 1 = a stretch; 0 = a different job. Roles like the ones
that led to rejections score low.
domain_match (0-3): evaluate the industries, customers and products in the
candidate's provided history against this posting. 3 = direct industry and
customer experience; 2 = closely related work; 1 = transferable experience
with a new industry; 0 = no relevant evidence.
employer_type: bank (bank, credit union or branch network) | fintech (software
or platform company selling to financial firms, advisors, funds or plans) |
financial_firm (asset manager, RIA, insurer, broker-dealer, retirement provider)
| tech (other software) | other.
equity: true if the posting offers equity, stock or RSUs.
years_required: the minimum years of experience the posting asks for (0 if not
stated), and years_strictness: required | preferred | none.
requirements: up to 8 concrete hard requirements from the posting (licenses,
degrees, tools, specific experience). For each: required (true if must-have,
false if preferred/nice-to-have) and status against the candidate's facts:
met | partial | missing. Judge only from the facts given; do not assume.
active_license_required: true only if the job needs a securities or insurance
license active at hire (e.g. Series 7/66, life and health) and does not say it
will sponsor or allow time to obtain it.
matches_past_rejection: true if a past rejection reason clearly applies.
Pay, in US dollars per year, 0 when the posting does not say: base_max (top of
the base salary range; convert hourly at 2080 hours), total_comp_max (top of
on-target earnings or total target compensation including commission or
incentive; 0 if not stated), and variable_pay: commission | incentive (sales
or production incentive) | bonus (discretionary or annual bonus) | none |
unknown. Do not let pay change role_match or domain_match; the formula
weighs it.
Location and commute were already checked; ignore them.

key_matches / key_gaps: 2-5 short, specific phrases each, citing the facts.
reasons: 1-2 plain sentences.
Also extract from the posting: seniority (entry/mid/senior/lead/executive;
use the scope, responsibilities and experience required in the posting),
a requirements summary (one sentence), up to 8 skills, whether it offers visa
sponsorship (yes/no/unknown), and the work arrangement (remote/hybrid/onsite)."""

SCHEMA = {
    "type": "object",
    "properties": {
        "role_match": {"type": "integer", "minimum": 0, "maximum": 4},
        "domain_match": {"type": "integer", "minimum": 0, "maximum": 3},
        "years_required": {"type": "integer", "minimum": 0, "maximum": 30},
        "years_strictness": {"type": "string", "enum": ["required", "preferred", "none"]},
        "requirements": {"type": "array", "maxItems": 8, "items": {
            "type": "object",
            "properties": {"text": {"type": "string"}, "required": {"type": "boolean"},
                           "status": {"type": "string", "enum": ["met", "partial", "missing"]}},
            "required": ["text", "required", "status"], "additionalProperties": False}},
        "active_license_required": {"type": "boolean"},
        "matches_past_rejection": {"type": "boolean"},
        "base_max": {"type": "integer", "minimum": 0},
        "total_comp_max": {"type": "integer", "minimum": 0},
        "variable_pay": {"type": "string", "enum": ["commission", "incentive", "bonus", "none", "unknown"]},
        "key_matches": {"type": "array", "items": {"type": "string"}},
        "key_gaps": {"type": "array", "items": {"type": "string"}},
        "reasons": {"type": "string"},
        "seniority": {"type": "string", "enum": ["entry", "mid", "senior", "lead", "executive"]},
        "requirements_summary": {"type": "string"},
        "skills": {"type": "array", "items": {"type": "string"}},
        "visa_sponsorship": {"type": "string", "enum": ["yes", "no", "unknown"]},
        "work_arrangement": {"type": "string", "enum": ["remote", "hybrid", "onsite", "unknown"]},
        "employer_type": {"type": "string", "enum": ["bank", "fintech", "financial_firm", "tech", "other"]},
        "equity": {"type": "boolean"},
    },
    "required": ["role_match", "domain_match", "years_required", "years_strictness",
                 "requirements", "active_license_required", "matches_past_rejection",
                 "base_max", "total_comp_max", "variable_pay", "key_matches", "key_gaps", "reasons", "seniority",
                 "requirements_summary", "skills", "visa_sponsorship", "work_arrangement",
                 "employer_type", "equity"],
    "additionalProperties": False}


def rejection_profile(conn, limit: int = 30) -> List[str]:
    return [f"{r['type']}: {r['label']}" + (f" ({r['detail']})" if r["detail"] else "")
            for r in conn.execute(
                "SELECT type, label, detail FROM rejections ORDER BY id DESC LIMIT ?", (limit,))]


def outcome_examples(conn, profile: Dict = None, limit: int = 15) -> Dict[str, List[str]]:
    """Roles that led to interviews or rejections, read from the mailbox, so
    the scorer calibrates on real results. Excluded companies (recruiting
    spam such as commission-only insurance) are left out."""
    skip = {c.lower() for c in ((profile or {}).get("preferences") or {}).get("excluded_companies") or []}
    out = {}
    for category, key in (("interview", "interviews"), ("rejection", "rejections")):
        rows = conn.execute(
            """SELECT j.company, j.title, MAX(e.received_at) AS last FROM emails e
               JOIN jobs j ON j.id = e.job_id WHERE e.category = ?
               GROUP BY j.company, j.title ORDER BY last DESC LIMIT ?""", (category, limit))
        out[key] = [f"{r['title']} at {r['company']}" for r in rows
                    if (r["company"] or "").lower() not in skip and not (r["title"] or "(").startswith("(")]
    return out


def combine(r: Dict, profile: Dict) -> int:
    """The fit score from the model's rubric. Weights are editable under
    Settings > Advanced > Scoring (defaults in profile.TUNING_DEFAULTS)."""
    w = {**profiles.TUNING_DEFAULTS["score_weights"], **(tuning(profile, "score_weights") or {})}
    score = w["base"] + r["role_match"] * w["per_role_point"] + r["domain_match"] * w["per_domain_point"]
    reqs = r["requirements"]
    lost = sum(w["required_missing"] for q in reqs if q["required"] and q["status"] == "missing")
    lost += sum(w["required_partial"] for q in reqs if q["required"] and q["status"] == "partial")
    lost += sum(w["preferred_missing"] for q in reqs if not q["required"] and q["status"] == "missing")
    score -= min(lost, w["requirements_cap"])
    years = float(tuning(profile, "years_experience") or 0)
    gap = r["years_required"] - years if years else 0
    if gap > 0 and r["years_strictness"] != "none":
        per = w["per_year_short_required"] if r["years_strictness"] == "required" else w["per_year_short_preferred"]
        score -= min(gap * per, w["years_cap"])
    if r["active_license_required"]:
        score -= w["active_license"]
    score -= {"senior": w["senior"], "lead": w["lead"], "executive": w["lead"]}.get(r["seniority"], 0)
    if r["matches_past_rejection"]:
        score -= w["past_rejection"]
    # Pay: commission/incentive roles are fine on a lower base (Settings > Job
    # search > Minimum base with commission); base-only roles need the salary
    # minimum. Strong total pay (>= the OTE minimum) earns points.
    base, total = r.get("base_max") or 0, r.get("total_comp_max") or 0
    commission = r.get("variable_pay") in ("commission", "incentive")
    floor = float((profile.get("preferences") or {}).get("salary_min") or 0)
    need = float(tuning(profile, "min_base_with_commission") or 0) if commission else floor
    if (base and base < need) or (not base and total and total < floor):
        score -= w["pay_below_floor"]
    # Target band: above the minimum but under the target costs a little;
    # over Settings > Search > "Bonus above" (or the OTE minimum) earns points.
    pay = max(base, total)
    target = float(tuning(profile, "salary_target") or 0)
    if target and pay and floor <= pay < target:
        score -= w.get("pay_below_target", 0)
    strong = float(tuning(profile, "min_ote") or 0)
    bonus = float(tuning(profile, "salary_bonus_above") or 0)
    # Pay, remote, commute and equity separate good matches; they never
    # rescue a job whose role or domain doesn't fit.
    real = (r["role_match"] >= w.get("bonus_min_role", 0)
            and r["domain_match"] >= w.get("bonus_min_domain", 0))
    if real and ((strong and pay >= strong) or (bonus and base >= bonus)):
        score += w["strong_pay"]
    if real and r.get("work_arrangement") == "remote":
        score += w.get("remote", 0)
    elif real and r.get("local"):
        score += w.get("local", 0)
    if real and r.get("fresh"):
        score += w.get("fresh", 0)
    if real and (r.get("equity") or r.get("variable_pay") == "bonus"):
        score += w.get("equity_or_bonus", 0)
    if r.get("employer_type") == "bank":
        score -= w.get("bank_employer", 0)
    return int(max(0, min(100, round(score))))


def is_fresh(posted_at: str, hours: float) -> bool:
    """Posted within the last `hours`. Boards give a date only, so a posting
    counts from the start of its day."""
    if not hours or not posted_at:
        return False
    try:
        day = dt.date.fromisoformat(posted_at[:10])
    except ValueError:
        return False
    return (dt.date.today() - day).days * 24 <= hours


def score(job: Dict, profile: Dict, rejections: List[str], outcomes: Dict = None) -> Dict:
    prefs = profile.get("preferences", {})
    outcomes = outcomes or {}
    prompt = (
        f"CANDIDATE PREFERENCES: titles {prefs.get('desired_titles')}, level "
        f"{prefs.get('experience_level')}, years of experience "
        f"{tuning(profile, 'years_experience') or 'see resume'}, needs sponsorship: "
        f"{profile.get('work_authorization', {}).get('needs_sponsorship')}\n"
        f"OUTCOMES - got interviews: {outcomes.get('interviews') or 'none recorded'}; "
        f"rejected after applying: {outcomes.get('rejections') or 'none recorded'}\n"
        f"PAST REJECTION REASONS (the candidate's own): {rejections or 'none yet'}\n"
        f"CANDIDATE NOTES: {prefs.get('focus_note') or 'none given'}\n\n"
        f"JOB: {job['title']} at {job['company']} - {job.get('location', '')}\n"
        f"POSTING:\n{(job.get('description') or '')[:14000]}")
    r = llm.json_call(INSTRUCTIONS, prompt, SCHEMA, facts=fact_base(profile),
                      effort="low", max_tokens=4000, purpose="match")
    radius = prefs.get("search_radius_miles")
    miles = geo.nearest_miles(prefs.get("commute_origin_zip"), job.get("location", ""))
    r["local"] = miles is not None and radius is not None and miles <= radius
    r["fresh"] = is_fresh(job.get("posted_at"), tuning(profile, "fresh_posting_hours"))
    r["fit_score"] = combine(r, profile)
    return r


def harness_screen(job: Dict, profile: Dict, log=print):
    """Harness checks on the posting text before scoring (harness_features): a closed
    posting, or a "Remote" listing whose text says hybrid or on-site and then
    fails your location settings. A reason to drop it, else None."""
    from . import system_one
    sure = system_one.confidence(profile) if system_one.checks_on() else 1
    try:
        if system_one.enabled(profile, "closed_posting"):
            p = system_one.posting_closed(job.get("description") or "")
            if p is not None and p >= sure:
                return f"Harness: posting closed ({p:.0%} sure)"
        listed_remote = re.search(r"\bremote\b", f"{job.get('location') or ''} {job.get('remote_type') or ''}", re.I)
        if listed_remote and system_one.enabled(profile, "work_arrangement"):
            arrangement, conf = system_one.work_arrangement(job)
            if arrangement in ("hybrid", "onsite") and conf >= sure:
                enriched = job.get("enriched") or {}
                if isinstance(enriched, str):
                    enriched = json.loads(enriched or "{}")
                place = re.sub(r"\(?\bremote\b\)?", "", job.get("location") or "", flags=re.I).strip(" ,-;")
                ok, why = discover.prefilter({**job, "location": place or "unknown",
                                              "enriched": {**enriched, "work_arrangement": arrangement}}, profile)
                if not ok:
                    return f"Harness: listed remote, posting says {arrangement} ({conf:.0%} sure); {why}"
    except system_one.TriageError as e:
        log(f"match: Harness check skipped for {job.get('company')}: {e}")
    return None


def gate(q: Dict, fit: int, domain: int = 3, min_domain: int = 0) -> tuple:
    """(status, reason) for a freshly scored job under the queue's settings."""
    if fit < q["min_fit_score"]:
        return "rejected", f"low fit ({fit} < {q['min_fit_score']})"
    mode = q["apply_mode"]
    if mode == "auto":
        return "approved", f"auto mode, fit {fit}"
    if mode == "hybrid" and fit >= q["auto_approve_min_fit_score"]:
        if domain < min_domain:
            return "waiting_for_approval", f"fit {fit}, domain {domain}/3 below auto-approve {min_domain}"
        return "approved", f"fit {fit} >= auto-approve {q['auto_approve_min_fit_score']}"
    return "waiting_for_approval", f"fit {fit}, needs your review"


def _waiting(conn) -> int:
    return conn.execute("SELECT COUNT(*) FROM jobs WHERE status='waiting_for_approval'").fetchone()[0]


def promote(conn) -> int:
    """Move scored jobs that were waiting for room into the review pool, best fit first."""
    q = db.queue(conn)
    if q["status"] == "paused":
        return 0
    moved = 0
    for job in rows_waiting_for_room(conn):
        fit = job["fit_score"] or 0
        if fit < q["min_fit_score"]:
            db.set_status_if(conn, job["id"], "rejected", f"low fit ({fit} < {q['min_fit_score']})",
                             expected=("pending",))
            continue
        if q["apply_mode"] == "auto":
            moved += db.set_status_if(conn, job["id"], "approved", f"auto mode, fit {fit}",
                                      expected=("pending",))
            continue
        if _waiting(conn) >= q["max_waiting_pool_size"]:
            break
        moved += db.set_status_if(conn, job["id"], "waiting_for_approval",
                                  f"fit {fit}, needs your review", expected=("pending",))
    return moved


def rows_waiting_for_room(conn) -> List[Dict]:
    return db.rows(conn.execute(
        "SELECT * FROM jobs WHERE status='pending' AND hold=? "
        "ORDER BY fit_score DESC, discovered_at DESC", (db.ROOM,)))


def run(conn, profile: Dict, limit: int = 25, log=print) -> Dict[str, int]:
    """Score pending jobs. With the review pool full, scoring goes on (setting
    `score_when_pool_full`): auto-approvals and low fits are settled, and the
    rest wait as scored `pending` jobs until the pool has room."""
    q = db.queue(conn)
    profile_signature = profiles.signature()
    tally = {"scored": 0, "approved": 0, "waiting": 0, "low_fit": 0, "errors": 0, "held": 0}
    promote(conn)
    reason = llm.unavailable_reason()
    if reason:
        n = conn.execute("SELECT COUNT(*) FROM jobs WHERE status='pending'").fetchone()[0]
        if n:
            log(f"match: {n} job(s) waiting to be scored - {reason}")
            tally["blocked_reason"] = f"{n} job(s) waiting to be scored: {reason}"
        return tally
    rej = rejection_profile(conn)
    outcomes = outcome_examples(conn, profile)
    unscored = db.rows(conn.execute(
        "SELECT * FROM jobs WHERE status='pending' AND COALESCE(hold, '') != ? "
        "ORDER BY fit_score DESC, discovered_at DESC LIMIT ?", (db.ROOM, limit)))
    for job in unscored:
        q = db.queue(conn)
        if q["status"] == "paused":
            break
        if profiles.signature() != profile_signature:
            tally["blocked_reason"] = "Profile changed during matching; retrying with current preferences next pass"
            break
        allowed, filter_reason = discover.prefilter(job, profile)
        if not allowed:
            db.set_status(conn, job["id"], "rejected", filter_reason)
            continue
        waiting = _waiting(conn)
        if (waiting >= q["max_waiting_pool_size"] and q["apply_mode"] != "auto"
                and not tuning(profile, "score_when_pool_full")):
            log(f"match: waiting pool full ({waiting}) - review some to continue")
            break
        if tuning(profile, "triage_model") in ("codex", "harness"):
            from . import system_one
            try:
                reason = system_one.triage(job, profile, float(tuning(profile, "triage_reject_confidence")),
                                           float(tuning(profile, "triage_min_role_fit") or 0))
            except system_one.TriageError as e:
                reason = None
                log(f"match: triage skipped for {job['company']}: {e}")
            if reason:
                db.set_status(conn, job["id"], "rejected", reason)
                db.event(conn, "matched", f"{job['title']} at {job['company']}: {reason}", job["id"])
                tally["triaged"] = tally.get("triaged", 0) + 1
                continue
        harness_reason = harness_screen(job, profile, log)
        if harness_reason:
            status = "expired" if harness_reason.startswith("Harness: posting closed") else "rejected"
            db.set_status(conn, job["id"], status, harness_reason)
            db.event(conn, "matched", f"{job['title']} at {job['company']}: {harness_reason}", job["id"])
            tally["triaged"] = tally.get("triaged", 0) + 1
            continue
        try:
            r = score(job, profile, rej, outcomes)
        except llm.LLMUnavailable as e:
            tally["blocked_reason"] = f"Scoring paused: {e}"
            log(f"match: {e}")
            break
        except llm.LLMError as e:
            tally["errors"] += 1
            log(f"match: {job['company']} / {job['title']}: {e}")
            continue
        q = db.queue(conn)
        if q["status"] == "paused":
            break
        if profiles.signature() != profile_signature:
            tally["blocked_reason"] = "Profile changed during matching; retrying with current preferences next pass"
            break
        status, why = gate(q, r["fit_score"], r.get("domain_match", 3),
                           int(tuning(profile, "auto_approve_min_domain") or 0))
        salary_floor = (profile.get("preferences") or {}).get("salary_min")
        ceiling = discover.salary_ceiling_usd(job)
        if salary_floor and ceiling and ceiling < salary_floor:
            status, why = "rejected", f"posted salary ceiling ${ceiling:,.0f} below minimum ${salary_floor:,.0f}"
        elif (salary_floor and ceiling is None and status == "approved"
              and tuning(profile, "unknown_salary") == "review"):
            status, why = "waiting_for_approval", "salary not published in index; review before applying"
        # Keep what the index already knew (salary, remote type); the model's
        # reading of the posting fills in the rest.
        enriched = job.get("enriched") or {}
        if isinstance(enriched, str):
            enriched = json.loads(enriched)
        enriched.update({k: r[k] for k in ("seniority", "requirements_summary", "skills",
                                           "visa_sponsorship", "work_arrangement", "employer_type", "equity",
                                           "years_required")
                         if k in r and r[k] not in ("unknown", "", [])})
        allowed, filter_reason = discover.prefilter({**job, "enriched": enriched}, profile)
        if not allowed:
            status, why = "rejected", filter_reason
        hold = None
        if (status == "waiting_for_approval" and q["apply_mode"] != "auto"
                and _waiting(conn) >= q["max_waiting_pool_size"]):
            status, hold = "pending", db.ROOM
            why = f"fit {r['fit_score']}, scored - review is full"
        # A model call can take minutes. Apply the result only while this job
        # is still pending; a user's intervening decision must win.
        updated = conn.execute(
            """UPDATE jobs SET fit_score=?, key_matches=?, key_gaps=?, matching_reasons=?,
               enriched=?, status=?, status_reason=?, hold=?, status_updated_at=?,
               approved_at=CASE WHEN ?='approved' THEN COALESCE(approved_at, ?) ELSE approved_at END
               WHERE id=? AND status='pending'
               AND EXISTS (SELECT 1 FROM queue WHERE id=1 AND status!='paused'
                   AND apply_mode=? AND min_fit_score=? AND auto_approve_min_fit_score=?)""",
            (r["fit_score"], json.dumps(r["key_matches"]), json.dumps(r["key_gaps"]),
             r["reasons"], json.dumps(enriched), status, why, hold, db.now(), status, db.now(),
             job["id"], q["apply_mode"], q["min_fit_score"], q["auto_approve_min_fit_score"]))
        conn.commit()
        if not updated.rowcount:
            continue
        db.event(conn, "matched", f"{job['title']} at {job['company']}: fit {r['fit_score']} "
                 f"-> {'scored, review is full' if hold else status.replace('_', ' ')}", job["id"])
        tally["scored"] += 1
        tally[{"approved": "approved", "waiting_for_approval": "waiting",
               "rejected": "low_fit", "pending": "held"}[status]] += 1
    promote(conn)
    return tally
