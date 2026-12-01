#!/usr/bin/env python3
"""Optional localhost JSON API for integrations."""
import json
import os
import re
import subprocess
import sys
from contextvars import ContextVar
from typing import Any, Dict, List, Optional

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fastapi import Depends, FastAPI, HTTPException, Query, Request  # noqa: E402
from fastapi.responses import FileResponse, JSONResponse  # noqa: E402
from pydantic import BaseModel, ConfigDict  # noqa: E402
from starlette.concurrency import run_in_threadpool  # noqa: E402

from app import accounts, ats, db, discover, geo, planner, profile, runtime  # noqa: E402
from app.db import ROOT  # noqa: E402

_request_connection = ContextVar("request_connection")


async def request_connection():
    # A sync endpoint runs in the thread pool. Context variables propagate to
    # that thread, while each request retains its own transaction and cleanup.
    connection = await run_in_threadpool(db.connect)
    token = _request_connection.set(connection)
    try:
        yield
    finally:
        _request_connection.reset(token)
        connection.close()


class _ConnectionProxy:
    def __getattr__(self, name):
        return getattr(_request_connection.get(), name)


app = FastAPI(title="AutoApply", docs_url=None, redoc_url=None,
              dependencies=[Depends(request_connection)])
conn = _ConnectionProxy()
LOCAL_HOSTS = ("127.0.0.1", "localhost")
LOCAL_ORIGIN = re.compile(r"^http://(127\.0\.0\.1|localhost)(:\d+)?$")


@app.middleware("http")
async def local_page_only(request: Request, call_next):
    """Restrict the API to local clients. A Host check stops DNS
    rebinding; every write must carry X-AutoApply, which a cross-site page
    can't send without a CORS preflight this server never grants."""
    host = (request.headers.get("host") or "").rsplit(":", 1)[0].strip("[]")
    if host not in LOCAL_HOSTS:
        return JSONResponse({"detail": "Unknown host"}, status_code=403)
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("origin") or ""
        if request.headers.get("x-autoapply") != "1" or (origin and not LOCAL_ORIGIN.match(origin)):
            return JSONResponse({"detail": "Local API writes require X-AutoApply: 1"}, status_code=403)
    return await call_next(request)


def _job_or_404(job_id: str):
    j = db.get_job(conn, job_id)
    if not j:
        raise HTTPException(404, "no such job")
    return j


def _valid_email(value: str) -> bool:
    return bool(re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value))


# ----------------------------------------------------------------- queue

class RequestModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class QueuePatch(RequestModel):
    apply_mode: Optional[str] = None
    auto_approve_min_fit_score: Optional[int] = None
    min_fit_score: Optional[int] = None
    daily_job_limit: Optional[int] = None
    max_waiting_pool_size: Optional[int] = None
    daily_reset_hour: Optional[int] = None
    dry_run: Optional[bool] = None
    paused: Optional[bool] = None


class SearchPreferencesPatch(RequestModel):
    desired_titles: Optional[List[str]] = None
    work_type: Optional[List[str]] = None
    commute_origin_zip: Optional[str] = None
    search_radius_miles: Optional[int] = None
    salary_min: Optional[int] = None
    experience_level: Optional[str] = None
    start_date: Optional[str] = None
    excluded_companies: Optional[List[str]] = None
    interviewing_companies: Optional[List[str]] = None
    # Settings > Tuning
    posted_within_days: Optional[int] = None
    fresh_posting_hours: Optional[int] = None
    index_pages_per_title: Optional[int] = None
    search_every_hours: Optional[float] = None
    sources: Optional[List[str]] = None
    title_match: Optional[str] = None
    unknown_salary: Optional[str] = None
    unlocatable_office: Optional[str] = None
    include_optional_cover_letter: Optional[bool] = None
    score_when_pool_full: Optional[bool] = None
    cover_letter_max_words: Optional[int] = None
    submit_gap_min_seconds: Optional[int] = None
    submit_gap_max_seconds: Optional[int] = None
    code_wait_minutes: Optional[int] = None
    db_backups_keep: Optional[int] = None
    browser: Optional[str] = None
    save_page_snapshots: Optional[bool] = None
    dry_run_browser: Optional[str] = None
    captcha_solve_wait_seconds: Optional[int] = None
    confirm_wait_seconds: Optional[int] = None
    max_applications_per_company: Optional[int] = None
    max_applications_per_hour: Optional[int] = None
    apply_runners: Optional[int] = None
    human_pace_ats: Optional[List[str]] = None
    human_typing_ms: Optional[int] = None
    human_min_form_seconds: Optional[int] = None
    human_mouse: Optional[bool] = None
    check_materials: Optional[str] = None
    allow_account_creation: Optional[bool] = None
    accept_notices: Optional[bool] = None
    account_email: Optional[str] = None
    resume_mode: Optional[str] = None
    excluded_title_terms: Optional[List[str]] = None
    heard_about: Optional[List[str]] = None
    local_browser_ats: Optional[List[str]] = None
    watch_main_inbox: Optional[bool] = None
    min_ote: Optional[int] = None
    salary_target: Optional[int] = None
    salary_bonus_above: Optional[int] = None
    salary_ask: Optional[int] = None
    territory_roles_in_radius: Optional[bool] = None
    focus_note: Optional[str] = None
    auto_approve_min_domain: Optional[int] = None
    writing_voice: Optional[str] = None
    years_experience: Optional[float] = None
    min_base_with_commission: Optional[int] = None
    score_weights: Optional[Dict[str, float]] = None
    salary_ask_mode: Optional[str] = None
    triage_model: Optional[str] = None
    match_model: Optional[str] = None
    writing_model: Optional[str] = None
    answer_model: Optional[str] = None
    triage_reject_confidence: Optional[float] = None
    triage_min_role_fit: Optional[float] = None
    harness_features: Optional[Dict[str, bool]] = None
    harness_confidence: Optional[float] = None
    harness_rescue_min_fit: Optional[float] = None
    comp_weights: Optional[Dict[str, float]] = None


TUNING_RANGES = {"posted_within_days": (1, 90, "Posted within (days)"),
                 "fresh_posting_hours": (0, 168, "Fresh posting window (hours)"),
                 "index_pages_per_title": (1, 5, "Index pages per role"),
                 "search_every_hours": (1, 48, "Search every (hours)"),
                 "cover_letter_max_words": (100, 400, "Cover letter length (words)"),
                 "submit_gap_min_seconds": (30, 3600, "Shortest gap between submissions"),
                 "submit_gap_max_seconds": (30, 3600, "Longest gap between submissions"),
                 "max_applications_per_company": (0, 20, "Applications per company (30 days)"),
                 "max_applications_per_hour": (0, 100, "Applications per hour"),
                 "apply_runners": (1, 8, "Applications in parallel"),
                 "human_typing_ms": (20, 400, "Typing speed at a person's pace (ms per key)"),
                 "human_min_form_seconds": (0, 600, "Least time on the form at a person's pace (seconds)"),
                 "code_wait_minutes": (0, 60, "Wait for an emailed security code (minutes)"),
                 "db_backups_keep": (0, 60, "Daily database backups kept"),
                 "captcha_solve_wait_seconds": (10, 180, "Wait for Browserbase captcha solve (seconds)"),
                 "confirm_wait_seconds": (15, 300, "Wait for confirmation after submit (seconds)"),
                 "min_ote": (0, 1000000, "Minimum OTE for sales roles"),
                 "salary_target": (0, 1000000, "Target salary"),
                 "salary_bonus_above": (0, 1000000, "Bonus above"),
                 "salary_ask": (0, 1000000, "Salary to ask for"),
                 "years_experience": (0, 50, "Years of experience"),
                 "auto_approve_min_domain": (0, 3, "Auto-approve minimum domain match"),
                 "min_base_with_commission": (0, 1000000, "Minimum base with commission"),
                 "triage_reject_confidence": (0.5, 1, "Triage rejects when this sure"),
                 "triage_min_role_fit": (0, 4, "Triage minimum role fit"),
                 "harness_confidence": (0.5, 1, "Harness acts when this sure"),
                 "harness_rescue_min_fit": (0, 4, "Harness keeps mismatched titles at fit")}
TUNING_CHOICES = {"title_match": ("all_words", "distinctive", "any_word", "off"),
                  "unknown_salary": ("review", "allow"),
                  "unlocatable_office": ("reject", "keep"),
                  "resume_mode": ("uploaded", "template", "template_always", "tailored"),
                  "check_materials": ("off", "tailored", "always"),
                  "browser": ("local",),
                  "salary_ask_mode": ("dynamic", "fixed"),
                  "triage_model": ("off", "harness"),
                  "dry_run_browser": ("local", "default")}
# Salary-ask weights are 0-100 points except these.
COMP_RANGES = {"ote_ratio": (100, 400), "round_to": (0, 25000)}
TUNING_TOGGLES = ("include_optional_cover_letter", "allow_account_creation", "watch_main_inbox",
                  "territory_roles_in_radius", "accept_notices", "save_page_snapshots", "human_mouse",
                  "score_when_pool_full")
TUNING_TEXTS = {"writing_voice": (20000, "Writing style"),
                "account_email": (200, "Account email"),
                "focus_note": (1500, "Focus note"),
                "match_model": (60, "Scoring model"),
                "writing_model": (60, "Writing model"),
                "answer_model": (60, "Answer model")}
TUNING_LISTS = {"desired_titles": 20, "excluded_companies": 50, "interviewing_companies": 50,
                "excluded_title_terms": 50, "heard_about": 20, "local_browser_ats": 10,
                "human_pace_ats": 10}


class ApplicantPatch(RequestModel):
    contact: Optional[Dict[str, Any]] = None
    address: Optional[Dict[str, Any]] = None
    work_authorization: Optional[Dict[str, Any]] = None
    eeo: Optional[Dict[str, Any]] = None


@app.get("/api/queue")
def get_queue():
    q = db.queue(conn)
    c = db.counts(conn)
    q.update(
        worker=runtime.snapshot(conn),
        workday_accounts=bool(profile.tuning(profile.load(), "allow_account_creation")),
        counts=c, applied_today=db.applied_today(conn),
        total_found_jobs=sum(c.values()),
        total_waiting_jobs_count=c.get("waiting_for_approval", 0),
        total_applied_jobs_count=c.get("applied", 0) + c.get("applied_manually", 0),
        total_rejected_jobs_count=c.get("rejected", 0),
        check_materials=conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE status='approved' AND hold='check'").fetchone()[0],
        apply_yourself=conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE status='approved' AND hold='apply_yourself'"
        ).fetchone()[0],
        open_questions=conn.execute(
            "SELECT COUNT(*) FROM additional_questions WHERE status='open'").fetchone()[0],
        unread_interviews=conn.execute(
            "SELECT COUNT(*) FROM emails WHERE category='interview' AND read_at IS NULL").fetchone()[0],
        unread_emails=conn.execute(
            "SELECT COUNT(*) FROM emails WHERE read_at IS NULL AND category!='otp'").fetchone()[0])
    return q


@app.get("/api/search-runs/latest")
def latest_search_run():
    row = conn.execute("SELECT finished_at, funnel FROM search_runs ORDER BY id DESC LIMIT 1").fetchone()
    return {"finished_at": row["finished_at"], "funnel": json.loads(row["funnel"])} if row else None


LIMITS = {"auto_approve_min_fit_score": (45, 95, "Auto-approve fit"),   # AIApply's slider
          "min_fit_score": (0, 95, "Minimum fit"),
          "daily_job_limit": (1, 100, "Daily limit"),
          "max_waiting_pool_size": (5, 100, "Waiting pool"),
          "daily_reset_hour": (0, 23, "Daily reset hour")}


@app.patch("/api/queue")
def patch_queue(p: QueuePatch):
    f = {k: v for k, v in p.model_dump().items() if v is not None and k != "paused"}
    for k, (lo, hi, name) in LIMITS.items():
        if k in f and not lo <= f[k] <= hi:
            raise HTTPException(400, f"{name} must be between {lo} and {hi}")
    if f.get("apply_mode", "hybrid") not in ("auto", "hybrid", "hitl"):
        raise HTTPException(400, "unknown apply mode")
    q = {**db.queue(conn), **f}
    if ({"min_fit_score", "auto_approve_min_fit_score"} & f.keys()
            and q["min_fit_score"] > q["auto_approve_min_fit_score"]):
        raise HTTPException(400, "Minimum fit can't be above the auto-approve fit")
    if "dry_run" in f:
        f["dry_run"] = int(f["dry_run"])
    if p.paused is True:
        f.update(status="paused", paused_at=db.now())
    elif p.paused is False:
        f.update(status="active", paused_at=None)
    try:
        db.update_queue(conn, **f)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if {"apply_mode", "auto_approve_min_fit_score"} & f.keys():
        db.regate_auto_approved(conn)
    if p.paused is not None:
        db.event(conn, "queue", "Auto Apply paused" if p.paused else "Auto Apply resumed")
    return get_queue()


@app.post("/api/run-now")
def run_now():
    """One click: wake the running worker, or start a single pass if none is running."""
    q = db.queue(conn)
    if q["status"] == "paused":
        raise HTTPException(400, "Resume the search first; a paused queue runs nothing")
    state = runtime.snapshot(conn)["state"]
    if state == "unresponsive":
        raise HTTPException(409, "The worker stopped responding. Restart AutoApply, then try again")
    db.update_queue(conn, run_requested_at=db.now())
    if state == "online":
        db.event(conn, "queue", "Run requested; the worker will start a pass now")
        return {"started": "woke_worker", "queue": get_queue()}
    os.makedirs(os.path.join(db.HOME, ".run"), exist_ok=True)
    log = open(os.path.join(db.HOME, ".run", "worker-once.log"), "a", encoding="utf-8")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    subprocess.Popen([sys.executable, os.path.join(ROOT, "worker.py"), "--once"], cwd=ROOT,
                     stdout=log, stderr=subprocess.STDOUT, creationflags=flags)
    log.close()
    db.event(conn, "queue", "Run requested; started a one-time worker pass")
    return {"started": "one_pass", "queue": get_queue()}


# ------------------------------------------------------------------ jobs

@app.get("/api/jobs")
def list_jobs(status: Optional[str] = None, search: str = "", limit: int = 50,
              offset: int = 0, sort_by: str = "fit"):
    if not 1 <= limit <= 500 or offset < 0:
        raise HTTPException(400, "Limit must be 1Ã¢â‚¬â€œ500 and offset must be nonnegative")
    where, args = [], []
    if status:
        sts = status.split(",")
        where.append(f"status IN ({','.join('?' * len(sts))})")
        args += sts
    if search:
        where.append(r"(company LIKE ? ESCAPE '\' OR title LIKE ? ESCAPE '\')")
        args += ["%" + re.sub(r"([\\%_])", r"\\\1", search) + "%"] * 2
    order = {"fit": "fit_score DESC", "new": "discovered_at DESC",
             "updated": "status_updated_at DESC"}.get(sort_by, "fit_score DESC")
    filt = " WHERE " + " AND ".join(where) if where else ""
    sql = ("SELECT id, ats, url, company, title, location, enriched, fit_score, key_matches, key_gaps, "
           "status, status_reason, status_updated_at, discovered_at, applied_at, posted_at "
           f"FROM jobs{filt} ORDER BY {order} LIMIT ? OFFSET ?")
    total = conn.execute(f"SELECT COUNT(*) FROM jobs{filt}", args).fetchone()[0]
    return {"jobs": db.rows(conn.execute(sql, args + [limit, offset])), "total": total}


@app.get("/api/jobs/{job_id:path}/detail")
def job_detail(job_id: str):
    j = _job_or_404(job_id)
    host = ((j.get("form_schema") or {}).get("meta") or {}).get("host") \
        if isinstance(j.get("form_schema"), dict) else None
    j.pop("form_schema", None)
    j["account"] = accounts.get(conn, host) if host else None
    sub = db.row(conn.execute("SELECT * FROM submissions WHERE job_id=?", (job_id,)).fetchone())
    mail = db.rows(conn.execute("SELECT * FROM emails WHERE job_id=? ORDER BY received_at DESC",
                                (job_id,)))
    events = db.rows(conn.execute("SELECT * FROM events WHERE job_id=? ORDER BY id DESC LIMIT 30",
                                  (job_id,)))
    return {"job": j, "submission": sub, "emails": mail, "events": events}


class AccountPatch(RequestModel):
    email: Optional[str] = None
    password: Optional[str] = None


@app.get("/api/accounts")
def list_accounts():
    return accounts.all(conn)


@app.patch("/api/accounts/{host}")
def patch_account(host: str, a: AccountPatch):
    if not accounts.get(conn, host):
        raise HTTPException(404, "no such account")
    f = a.model_dump(exclude_unset=True)
    if not f or any(v is None or not v.strip() for v in f.values()):
        raise HTTPException(400, "Supply a nonempty email or password")
    if "email" in f:
        f["email"] = f["email"].strip()
        if not _valid_email(f["email"]):
            raise HTTPException(400, "Enter a valid account email")
    # Passwords are exact credentials: whitespace must never be stripped.
    # Only an actual password reset clears a blocked account's status.
    if "password" in f:
        f.update(status="verified", note="")
    return accounts.update(conn, host, **f)


@app.delete("/api/accounts/{host}")
def delete_account(host: str):
    accounts.delete(conn, host)
    return {"ok": True}


class Reject(RequestModel):
    type: str = "other"            # job_title | skillset | company | location | other
    label: str
    detail: str = ""


@app.post("/api/jobs/{job_id:path}/approve")
def approve(job_id: str):
    j = _job_or_404(job_id)
    if not db.set_status_if(conn, job_id, "approved", "approved by you", by="you",
                            expected=("waiting_for_approval", "rejected", "failed", "pending")):
        raise HTTPException(409, "This job can no longer be approved; refresh its details")
    db.event(conn, "approved", f"You approved {j['title']} at {j['company']}", job_id)
    return {"ok": True}


@app.post("/api/jobs/{job_id:path}/reject")
def reject(job_id: str, r: Reject):
    j = _job_or_404(job_id)
    label = r.label.strip()
    if not label or len(label) > 80:
        raise HTTPException(400, "Give a rejection reason of 1Ã¢â‚¬â€œ80 characters")
    if r.type not in ("job_title", "skillset", "company", "location", "other"):
        raise HTTPException(400, "Unknown rejection type")
    if not db.set_status_if(conn, job_id, "rejected", f"you: {label}",
                            expected=("pending", "waiting_for_approval", "approved", "failed", "expired")):
        raise HTTPException(409, "This job can no longer be rejected; refresh its details")
    conn.execute("INSERT INTO rejections (job_id, type, label, detail, created_at) VALUES (?,?,?,?,?)",
                 (job_id, r.type, label, r.detail[:300], db.now()))
    conn.commit()
    db.event(conn, "rejected", f"You rejected {j['title']} at {j['company']}: {r.label}", job_id)
    return {"ok": True}


@app.post("/api/jobs/{job_id:path}/mark-applied")
def mark_applied(job_id: str):
    j = _job_or_404(job_id)
    if not db.set_status_if(conn, job_id, "applied_manually", "marked applied by you",
                            expected=("pending", "waiting_for_approval", "approved", "failed", "expired", "rejected")):
        raise HTTPException(409, "This job is being submitted or already sent; refresh its details")
    db.event(conn, "applied", f"You applied to {j['title']} at {j['company']} yourself", job_id)
    return {"ok": True}


@app.post("/api/jobs/{job_id:path}/retry")
def retry(job_id: str):
    job = _job_or_404(job_id)
    held = conn.execute("SELECT 1 FROM submissions WHERE job_id=? AND person_step IS NOT NULL",
                        (job_id,)).fetchone()
    # Parked on a person step (captcha, Workday terms or account): Retry sends it again.
    held = held or bool(job.get("hold"))
    if not db.set_status_if(conn, job_id, "approved", "retry requested",
                            expected=("failed", "expired", "approved") if held else ("failed", "expired")):
        raise HTTPException(409, "only failed, expired, or parked jobs can be retried")
    conn.execute("UPDATE submissions SET person_step=NULL WHERE job_id=?", (job_id,))
    conn.commit()
    return {"ok": True}


class CoverLetter(RequestModel):
    text: str


@app.put("/api/jobs/{job_id:path}/cover-letter")
def edit_cover_letter(job_id: str, c: CoverLetter):
    sub = conn.execute("SELECT locked, cover_letter_path FROM submissions WHERE job_id=?",
                       (job_id,)).fetchone()
    if not sub:
        raise HTTPException(404, "materials not prepared yet")
    if sub["locked"]:
        raise HTTPException(409, "This application is being submitted - it can't be edited right now.")
    from app import materials
    materials.render_letter(c.text, profile.load(), sub["cover_letter_path"])
    conn.execute("UPDATE submissions SET cover_letter=? WHERE job_id=?", (c.text, job_id))
    conn.commit()
    return {"ok": True}


@app.post("/api/jobs/{job_id:path}/materials/ok")
def materials_ok(job_id: str):
    """You checked the resume and cover letter: the job may now be sent."""
    j = _job_or_404(job_id)
    if j["status"] != "approved" or not conn.execute(
            "SELECT 1 FROM submissions WHERE job_id=? AND resume_path IS NOT NULL", (job_id,)).fetchone():
        raise HTTPException(409, "No prepared materials waiting for a check")
    conn.execute("UPDATE submissions SET materials_checked_at=? WHERE job_id=?", (db.now(), job_id))
    conn.execute("UPDATE jobs SET approved_by='you' WHERE id=?", (job_id,))
    conn.execute("UPDATE jobs SET status_reason='materials checked - ready to send', hold=NULL "
                 "WHERE id=? AND status='approved' AND hold='check'", (job_id,))
    conn.commit()
    db.event(conn, "approved", f"You checked the materials for {j['company']}", job_id)
    return {"ok": True}


@app.post("/api/jobs/{job_id:path}/tailor")
def build_tailored_resume(job_id: str):
    """Resume builder for one job: a tailored resume from the full history,
    replacing the uploaded resume for this application only."""
    job = _job_or_404(job_id)
    sub = conn.execute("SELECT locked FROM submissions WHERE job_id=?", (job_id,)).fetchone()
    if sub and sub["locked"]:
        raise HTTPException(409, "This application is being submitted - it can't be changed right now.")
    from app import llm, materials
    reason = llm.unavailable_reason()
    if reason:
        raise HTTPException(503, reason)
    try:
        m = materials.prepare(job, profile.load(), mode="tailored")
    except ValueError as e:
        raise HTTPException(422, str(e))
    conn.execute(
        """INSERT INTO submissions (job_id, resume_path, cover_letter, cover_letter_path, prepared_at)
           VALUES (?,?,?,?,?) ON CONFLICT(job_id) DO UPDATE SET resume_path=excluded.resume_path,
           cover_letter=excluded.cover_letter, cover_letter_path=excluded.cover_letter_path,
           prepared_at=excluded.prepared_at""",
        (job_id, m["resume_path"], m["cover_letter"], m["cover_letter_path"], db.now()))
    conn.commit()
    db.event(conn, "preparing", f"Built a tailored resume for {job['company']}", job_id)
    return {"resume_path": m["resume_path"]}


RESUME_DIR = os.path.join(db.HOME, "resume")


@app.put("/api/profile/resume")
async def upload_resume(request: Request):
    """Raw PDF body; X-Filename names it. Becomes the resume sent with applications."""
    body = await request.body()
    if not body.startswith(b"%PDF") or len(body) > 10 * 1024 * 1024:
        raise HTTPException(400, "Upload a PDF under 10 MB")
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", request.headers.get("x-filename") or "resume.pdf")
    if not name.lower().endswith(".pdf"):
        name += ".pdf"
    os.makedirs(RESUME_DIR, exist_ok=True)
    with open(os.path.join(RESUME_DIR, name), "wb") as f:
        f.write(body)
    try:
        saved = profile.save_preferences({"resume_file": f"resume/{name}"})
    except (OSError, ValueError) as exc:
        raise HTTPException(500, f"Could not save preferences: {exc}")
    db.update_queue(conn, searched_at=None)
    db.event(conn, "search_preferences", f"Resume replaced with {name}; new search queued")
    return saved


@app.get("/api/profile/resume")
def get_resume():
    path = profile.resume_path(profile.load())
    if not path:
        raise HTTPException(404, "No resume uploaded")
    return FileResponse(path, media_type="application/pdf")


class AddJob(RequestModel):
    url: str


@app.post("/api/jobs")
def add_job(a: AddJob):
    try:
        s = ats.read(a.url)
    except ats.Unsupported:
        raise HTTPException(400, "ats_not_supported")
    except ats.Closed:
        raise HTTPException(400, "this posting is closed")
    jid = discover.native_id(s)
    if db.get_job(conn, jid):
        raise HTTPException(409, "job_already_in_queue")
    conn.execute(
        """INSERT INTO jobs (id, ats, url, apply_url, company, title, location, description,
           source, dedup_key, discovered_at, status, status_reason, status_updated_at)
           VALUES (?,?,?,?,?,?,?,?, 'manual', ?, ?, 'pending', 'added by you', ?)""",
        (jid, s.ats, a.url, s.apply_url, s.company, s.title, s.location,
         discover._strip(s.description_html)[:30000],
         discover.dedup_key(s.company, s.title), db.now(), db.now()))
    conn.commit()
    db.event(conn, "found", f"You added {s.title} at {s.company}", jid)
    return {"ok": True, "id": jid}


# --------------------------------------------- answers: review + library

class Review(RequestModel):
    question_id: str
    review_status: str               # correct | incorrect
    correction: str = ""


@app.post("/api/jobs/{job_id:path}/answers/review")
def review_answers(job_id: str, reviews: List[Review]):
    sub = conn.execute("SELECT answers FROM submissions WHERE job_id=?", (job_id,)).fetchone()
    if not sub or not sub["answers"]:
        raise HTTPException(404, "no submitted answers")
    answers = json.loads(sub["answers"])
    by = {r.question_id: r for r in reviews}
    learned = 0
    for a in answers:
        r = by.get(a["question_id"])
        if not r:
            continue
        a["review_status"] = r.review_status
        if r.review_status == "incorrect" and r.correction.strip():
            fix = r.correction.strip()
            a["corrected_to"] = fix
            # An essay ("Why this company?") is about one employer - learn it
            # for that company only, or it goes out verbatim to the next one.
            company = (db.get_job(conn, job_id) or {}).get("company")
            scoped = planner.company_specific(a.get("field_type"), fix) and company
            _save_library(a["question_text"], fix, a.get("field_type"), "review_correction",
                          key=planner.question_key(a["question_text"], company if scoped else None))
            learned += 1
    conn.execute("UPDATE submissions SET answers=? WHERE job_id=?", (json.dumps(answers), job_id))
    conn.commit()
    return {"reviewed": len(by), "learned": learned}


def _save_library(question: str, answer: str, field_type: str = None, source: str = "you",
                  key: str = None):
    conn.execute(
        """INSERT INTO answer_library (question_key, question_text, answer, field_type, source, updated_at)
           VALUES (?,?,?,?,?,?) ON CONFLICT(question_key) DO UPDATE SET answer=excluded.answer,
           source=excluded.source, updated_at=excluded.updated_at""",
        (key or planner.question_key(question), question, answer, field_type, source, db.now()))
    conn.commit()


class LibraryEntry(RequestModel):
    question_text: str
    answer: str


@app.get("/api/answers")
def get_library():
    return db.rows(conn.execute("SELECT * FROM answer_library ORDER BY updated_at DESC"))


@app.post("/api/answers")
def add_library(e: LibraryEntry):
    if not e.question_text.strip() or not e.answer.strip():
        raise HTTPException(400, "Question and answer cannot be blank")
    _save_library(e.question_text.strip(), e.answer.strip())
    return {"ok": True}


@app.delete("/api/answers/{entry_id}")
def delete_library(entry_id: int):
    conn.execute("DELETE FROM answer_library WHERE id=?", (entry_id,))
    conn.commit()
    return {"ok": True}


# ------------------------------------------------- additional questions

@app.get("/api/questions")
def get_questions(status: str = "open"):
    questions = db.rows(conn.execute(
        "SELECT * FROM additional_questions WHERE status=? ORDER BY created_at", (status,)))
    for question in questions:
        ids = question.get("job_ids") or []
        if not isinstance(ids, list):
            ids = []
        if not ids:
            question["jobs"] = []
            continue
        rows = conn.execute(
            f"SELECT id, company, title FROM jobs WHERE id IN ({','.join('?' for _ in ids)})", ids)
        question["jobs"] = db.rows(rows)
    return questions


class QAnswer(RequestModel):
    answer: str


@app.post("/api/questions/{qid}/answer")
def answer_question(qid: int, a: QAnswer):
    q = db.row(conn.execute("SELECT * FROM additional_questions WHERE id=?", (qid,)).fetchone())
    if not q:
        raise HTTPException(404)
    answer = a.answer.strip()
    if not answer:
        raise HTTPException(400, "Answer cannot be blank")
    opts = [o["label"] for o in (q.get("options") or [])]
    multiple_valid = q.get("field_type") == "multiselect" and all(
        x.strip() in opts for x in answer.split(","))
    if opts and answer not in opts and not multiple_valid:
        raise HTTPException(400, f"answer must be one of: {opts}")
    _save_library(q["question_text"], answer, q["field_type"], "you", key=q["question_key"])
    conn.execute("UPDATE additional_questions SET status='answered', answered_at=? WHERE id=?",
                 (db.now(), qid))
    # Jobs that were waiting on questions go back in line; the worker re-plans
    # them and parks them again only if something else is still missing.
    for jid in q.get("job_ids") or []:
        conn.execute("UPDATE jobs SET status_reason='questions answered - ready to retry', hold=NULL "
                     "WHERE id=? AND status='approved' AND hold='questions'", (jid,))
    conn.commit()
    return {"ok": True}


@app.post("/api/questions/{qid}/dismiss")
def dismiss_question(qid: int):
    conn.execute("UPDATE additional_questions SET status='dismissed' WHERE id=?", (qid,))
    conn.commit()
    return {"ok": True}


# ---------------------------------------------------- feed, mail, files

@app.get("/api/events")
def events(after: int = 0, limit: int = 60):
    return db.recent_events(conn, after, limit)


@app.get("/api/emails")
def emails(category: Optional[str] = None, limit: int = 100):
    q, args = "SELECT e.*, j.company, j.title FROM emails e LEFT JOIN jobs j ON j.id=e.job_id", []
    if category:
        q += " WHERE e.category=?"
        args.append(category)
    return db.rows(conn.execute(q + " ORDER BY received_at DESC LIMIT ?", args + [limit]))


@app.post("/api/emails/read")
def mark_read():
    conn.execute("UPDATE emails SET read_at=? WHERE read_at IS NULL", (db.now(),))
    conn.commit()
    return {"ok": True}


@app.get("/api/profile")
def get_profile():
    p = profile.load()
    return {k: p.get(k) for k in ("contact", "address", "work_authorization", "preferences",
                                  "eeo", "licenses", "languages", "education")}


@app.patch("/api/profile/applicant")
def patch_applicant(p: ApplicantPatch):
    changes = p.model_dump(exclude_unset=True, exclude_none=True)
    if not changes:
        raise HTTPException(400, "No applicant changes supplied")
    current = profile.load()
    boolean_fields = {"authorized_us", "needs_sponsorship", "over_18",
                      "willing_to_relocate", "drivers_license"}
    for section, fields in changes.items():
        editable = set(current.get(section, {})) - {"full_name", "city_state"}
        if not isinstance(fields, dict) or set(fields) - editable:
            raise HTTPException(400, f"Unknown {section} field")
        for key, value in fields.items():
            if key in boolean_fields:
                if not isinstance(value, bool):
                    raise HTTPException(400, f"{key} must be yes or no")
            elif not isinstance(value, str) or len(value) > 500:
                raise HTTPException(400, f"{key} must be text under 500 characters")
            else:
                fields[key] = value.strip()
    if "address" in changes and "zip" in changes["address"]:
        if not geo.valid_zip(changes["address"]["zip"]):
            raise HTTPException(400, "Enter a valid U.S. address ZIP code")
    if "contact" in changes and "email" in changes["contact"]:
        if not _valid_email(changes["contact"]["email"]):
            raise HTTPException(400, "Enter a valid application email")
    try:
        saved = profile.save_applicant(changes)
    except (OSError, ValueError) as exc:
        raise HTTPException(500, f"Could not save applicant profile: {exc}")
    db.event(conn, "applicant_profile", "Applicant profile updated")
    return saved


@app.patch("/api/profile/preferences")
def patch_search_preferences(p: SearchPreferencesPatch):
    changes = p.model_dump(exclude_unset=True)
    for field, maximum in TUNING_LISTS.items():
        if field not in changes:
            continue
        value = changes[field]
        if not isinstance(value, list) or len(value) > maximum:
            raise HTTPException(400, f"{field} accepts up to {maximum} entries")
        cleaned = list(dict.fromkeys(x.strip() for x in value if isinstance(x, str) and x.strip()))
        if field == "desired_titles" and not cleaned:
            raise HTTPException(400, f"{field} needs at least one entry")
        if any(len(x) > 100 for x in cleaned):
            raise HTTPException(400, f"{field} entries must be at most 100 characters")
        changes[field] = cleaned
    if "work_type" in changes:
        modes = changes["work_type"]
        if not isinstance(modes, list) or not modes or set(modes) - {"remote", "hybrid", "onsite"}:
            raise HTTPException(400, "Choose remote, hybrid, or onsite")
        changes["work_type"] = list(dict.fromkeys(modes))
    if "search_radius_miles" in changes and (changes["search_radius_miles"] is None or not 0 <= changes["search_radius_miles"] <= 250):
        raise HTTPException(400, "Search radius must be between 0 and 250 miles")
    if "commute_origin_zip" in changes:
        origin = (changes["commute_origin_zip"] or "").strip()
        if not geo.valid_zip(origin):
            raise HTTPException(400, "Enter a valid U.S. ZIP code for the commute origin")
        changes["commute_origin_zip"] = origin
    if "salary_min" in changes and changes["salary_min"] is not None and not 0 <= changes["salary_min"] <= 1000000:
        raise HTTPException(400, "Minimum salary must be between 0 and $1,000,000")
    if "experience_level" in changes and changes["experience_level"] not in ("entry", "mid", "senior", "lead"):
        raise HTTPException(400, "Unknown experience level")
    if "start_date" in changes and (not changes["start_date"] or len(changes["start_date"]) > 100):
        raise HTTPException(400, "Start date must be a short description")
    for k, (lo, hi, name) in TUNING_RANGES.items():
        if k in changes and (changes[k] is None or not lo <= changes[k] <= hi):
            raise HTTPException(400, f"{name} must be between {lo} and {hi}")
    for k, allowed in TUNING_CHOICES.items():
        if k in changes and changes[k] not in allowed:
            raise HTTPException(400, f"{k} must be one of {', '.join(allowed)}")
    for field in TUNING_TOGGLES:
        if field in changes and changes[field] is None:
            raise HTTPException(400, f"Choose yes or no for {field}")
    for k, (maximum, name) in TUNING_TEXTS.items():
        if k in changes:
            changes[k] = (changes[k] or "").strip()
            if len(changes[k]) > maximum:
                raise HTTPException(400, f"{name} must be at most {maximum} characters")
    for k in ("match_model", "writing_model", "answer_model"):
        if changes.get(k) and not re.fullmatch(r"[\w.:/-]+", changes[k]):
            raise HTTPException(400, "Model names use letters, digits, dots, dashes and colons only")
    if "score_weights" in changes:
        weights, known = changes["score_weights"] or {}, profile.TUNING_DEFAULTS["score_weights"]
        if set(weights) - set(known) or any(v is None or not 0 <= v <= 100 for v in weights.values()):
            raise HTTPException(400, "Scoring weights must be known keys between 0 and 100")
        changes["score_weights"] = {**known, **profile.load()["preferences"].get("score_weights", {}), **weights}
    if "harness_features" in changes:
        flags, known = changes["harness_features"] or {}, profile.TUNING_DEFAULTS["harness_features"]
        if set(flags) - set(known) or any(not isinstance(v, bool) for v in flags.values()):
            raise HTTPException(400, "Harness features must be known names set to on or off")
        changes["harness_features"] = {**known, **profile.load()["preferences"].get("harness_features", {}), **flags}
    if "comp_weights" in changes:
        weights, known = changes["comp_weights"] or {}, profile.TUNING_DEFAULTS["comp_weights"]
        if set(weights) - set(known) or any(
                v is None or not COMP_RANGES.get(k, (0, 100))[0] <= v <= COMP_RANGES.get(k, (0, 100))[1]
                for k, v in weights.items()):
            raise HTTPException(400, "Salary-ask weights must be known keys in range "
                                     "(points 0-100, OTE ratio 100-400, rounding 0-25000)")
        changes["comp_weights"] = {**known, **profile.load()["preferences"].get("comp_weights", {}), **weights}
    if "sources" in changes:
        src = changes["sources"] or []
        if not src or set(src) - {"index", "boards"}:
            raise HTTPException(400, "Choose at least one source: index or boards")
        changes["sources"] = list(dict.fromkeys(src))
    current = profile.load()["preferences"]

    def validate_gaps(merged):
        if merged["submit_gap_min_seconds"] > merged["submit_gap_max_seconds"]:
            raise HTTPException(400, "Shortest gap can't be longer than the longest gap")

    try:
        saved = profile.save_preferences(changes, validate=validate_gaps)
    except (OSError, ValueError) as exc:
        raise HTTPException(500, f"Could not save preferences: {exc}")
    # The worker reloads profile.yaml each pass. When a search setting changed,
    # make the next pass search instead of waiting for the search interval.
    if any(k in profile.SEARCH_KEYS and current.get(k) != v for k, v in changes.items()):
        db.update_queue(conn, searched_at=None)
        db.event(conn, "search_preferences", "Search settings updated; new search queued")
    else:
        db.event(conn, "search_preferences", "Settings updated")
    return saved


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("PORT", 8765)), log_level="warning")
