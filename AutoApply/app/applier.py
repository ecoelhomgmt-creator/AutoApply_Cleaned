"""
One application, end to end - the part of AIApply that runs between
"approved" and "applied".

  read form -> (closed? expired) -> materials -> plan answers ->
  (unanswered required? -> additional questions, wait) -> lock ->
  fill + submit -> record submission -> applied | failed
"""
import json
import re
import os
import time
from typing import Callable, Dict, Optional

from . import ats, db, discover, llm, materials, planner
from .planner import Plan
from .db import HOME
from .profile import fact_base, tuning

SHOTS = os.path.join(HOME, "screenshots")


def library(conn) -> Dict[str, str]:
    return {r["question_key"]: r["answer"] for r in conn.execute(
        "SELECT question_key, answer FROM answer_library")}


def record_questions(conn, job_id: str, fields) -> int:
    """Unanswerable required fields -> AIApply's additional questions."""
    added = 0
    company = (db.get_job(conn, job_id) or {}).get("company")
    for f in fields:
        # Free text is asked per employer; choices are shared across forms.
        scoped = f.type == "textarea" and company
        key = planner.question_key(f.label, company if scoped else None)
        row = conn.execute("SELECT id, job_ids, status FROM additional_questions "
                           "WHERE question_key=?", (key,)).fetchone()
        if row:
            jobs = set(json.loads(row["job_ids"] or "[]")) | {job_id}
            # The planner is still missing this required answer. An earlier
            # answer may no longer match this form's choices; expose it again.
            conn.execute("UPDATE additional_questions SET job_ids=?, status='open', answered_at=NULL, "
                         "options=?, field_type=?, description=? WHERE id=?",
                         (json.dumps(sorted(jobs)),
                          json.dumps([{"label": o.label, "value": o.value} for o in f.options]),
                          f.type, f.description, row["id"]))
        else:
            conn.execute(
                """INSERT INTO additional_questions (question_key, question_text, description,
                   field_type, options, job_ids, created_at) VALUES (?,?,?,?,?,?,?)""",
                (key, f"{company}: {f.label}" if scoped else f.label, f.description, f.type,
                 json.dumps([{"label": o.label, "value": o.value} for o in f.options]),
                 json.dumps([job_id]), db.now()))
            added += 1
    conn.commit()
    return added


def schema_for(conn, job: Dict):
    """Read the live form (also the liveness check). Cached on the job row."""
    s = ats.read(job["url"])
    conn.execute("UPDATE jobs SET form_schema=?, schema_at=?, apply_url=? WHERE id=?",
                 (json.dumps(s.to_dict()), db.now(), s.apply_url, job["id"]))
    conn.commit()
    return s


def _park_for_you(conn, job: Dict, res) -> Optional[str]:
    """A step only you can do (res.hold, set by the HandOff that stopped the
    run): the job waits in "Apply yourself" with its materials instead of
    counting as failed. A bot check ("bot_check") also keeps its form open in
    its tab and is never opened again automatically - a second submit to the
    same posting is what makes the site reject the next verification. Only
    Retry clears it."""
    if not getattr(res, "hold", "") or res.outcome not in ("handed_off", "unconfirmed", "failed"):
        return None
    if res.outcome == "unconfirmed":
        reason = f"waiting on you: {res.detail} - check email for a confirmation first"
    else:
        reason = f"waiting on you: {res.detail} - resume and cover letter are ready"
    conn.execute("UPDATE submissions SET locked=0, person_step=? WHERE job_id=?",
                 (res.detail[:300] if res.hold == "bot_check" else None, job["id"]))
    db.set_status(conn, job["id"], "approved", reason[:300], hold="you")
    db.event(conn, "handoff", f"{job['company']}: {res.detail}"[:300], job["id"])
    return "approved"


def _flag_trick(conn, job: Dict, flagged) -> str:
    """A trick / bot-check question: held for you, never submitted."""
    what = "; ".join(f.label[:120] for f in flagged)
    db.set_status_if(conn, job["id"], "approved", f"waiting on you: trick question flagged, not sent: {what}"[:300],
                     expected=("approved", "applying"), hold="you")
    db.event(conn, "handoff", f"{job['company']}: trick question flagged, not sent: {what}"[:300], job["id"])
    return "approved"


def person_step(conn, jid: str) -> Optional[str]:
    r = conn.execute("SELECT person_step FROM submissions WHERE job_id=?", (jid,)).fetchone()
    return r["person_step"] if r else None


def finish_parked(conn, job: Dict, confirmation: str) -> None:
    """You finished the parked tab and the employer confirmed."""
    conn.execute("UPDATE submissions SET person_step=NULL, outcome='submitted', confirmation_text=?, "
                 "submitted_at=? WHERE job_id=?", (confirmation[:500], db.now(), job["id"]))
    conn.commit()
    db.set_status(conn, job["id"], "applied", confirmation[:200])
    db.event(conn, "applied", f"Applied to {job['title']} at {job['company']} (you cleared the check)", job["id"])


def ensure_materials(conn, job: Dict, profile: Dict) -> Dict:
    sub = db.row(conn.execute("SELECT * FROM submissions WHERE job_id=?",
                              (job["id"],)).fetchone())
    if sub and sub.get("resume_path") and os.path.exists(sub["resume_path"]):
        return {"resume_path": sub["resume_path"], "cover_letter": sub["cover_letter"],
                "cover_letter_path": sub["cover_letter_path"]}
    db.event(conn, "preparing", f"Tailoring resume and cover letter for {job['company']}", job["id"])
    m = materials.prepare(job, profile)
    conn.execute(
        """INSERT INTO submissions (job_id, resume_path, cover_letter, cover_letter_path, prepared_at)
           VALUES (?,?,?,?,?) ON CONFLICT(job_id) DO UPDATE SET resume_path=excluded.resume_path,
           cover_letter=excluded.cover_letter, cover_letter_path=excluded.cover_letter_path,
           prepared_at=excluded.prepared_at""",
        (job["id"], m["resume_path"], m["cover_letter"], m["cover_letter_path"], db.now()))
    conn.commit()
    return m


def prepare_ahead(conn, job: Dict, profile: Dict) -> bool:
    """Tailor a queued job's resume and cover letter now (the gap between
    submissions) so its turn starts straight at the form. False when it was
    not prepared: no longer approved, held, already done, or the model is out."""
    current = db.get_job(conn, job["id"])
    if not current or current["status"] != "approved" or current.get("hold") or llm.unavailable_reason():
        return False
    try:
        ensure_materials(conn, current, profile)
        return True
    except Exception:
        return False                    # its own turn retries and reports it


def _pace(profile: Dict, ats_name: str) -> Optional[Dict]:
    """Settings > Applications > Fill at a person's pace on these sites."""
    if ats_name not in (tuning(profile, "human_pace_ats") or []):
        return None
    return {"typing_ms": float(tuning(profile, "human_typing_ms")),
            "min_seconds": float(tuning(profile, "human_min_form_seconds")),
            "mouse": bool(tuning(profile, "human_mouse"))}


def _inbox_code(minutes: float, company: str = "") -> Callable[[str], Optional[str]]:
    """Greenhouse's emailed security code for this company, read from the
    inbox and typed into the form. Waits up to `minutes` for the email."""
    def fetch(since: str) -> Optional[str]:
        from . import mailbox
        try:
            return mailbox.wait_for_greenhouse_code(since, timeout_s=int(minutes * 60), company=company)
        except Exception:
            return None         # no mailbox access: the job parks
    return fetch


def _hold_for_check(conn, job: Dict, profile: Dict, mats: Dict) -> Optional[str]:
    """Settings > check materials: a prepared application waits for your OK
    before anything is sent. "tailored" holds only when the resume was
    rewritten for this job; "always" holds every one."""
    mode = tuning(profile, "check_materials")
    if mode not in ("tailored", "always"):
        return None
    tailored = os.path.abspath(mats.get("resume_path") or "").startswith(os.path.abspath(materials.OUT_DIR))
    if mode == "tailored" and not tailored:
        return None
    sub = conn.execute("SELECT materials_checked_at, prepared_at FROM submissions WHERE job_id=?",
                       (job["id"],)).fetchone()
    if sub and sub["materials_checked_at"] and sub["materials_checked_at"] >= (sub["prepared_at"] or ""):
        return None
    if db.set_status_if(conn, job["id"], "approved", db.CHECK_MATERIALS, expected=("approved",), hold="check"):
        db.event(conn, "handoff", f"{job['company']}: materials ready for your check", job["id"])
    return "approved"


def _submission_guard(conn, jid: str, hourly_cap: int = 0) -> Optional[str]:
    """Re-read live controls immediately before clicking a real submit."""
    q, job = db.queue(conn), db.get_job(conn, jid)
    if not job or job["status"] != "applying":
        return "application state changed; submit stopped"
    if q["status"] == "paused":
        return "queue paused; submit stopped"
    if q["dry_run"]:
        return "rehearsal mode enabled; submit stopped"
    if db.applied_today(conn) >= q["daily_job_limit"]:
        return "daily limit reached; submit stopped"
    # This job is already counted as in flight.
    if hourly_cap and db.applied_since(conn, 60, include_inflight=True) > hourly_cap:
        return "hourly limit reached; submit stopped"
    return None


def record(conn, job: Dict, res, answers: list = None) -> str:
    """Store a browser run's result (executor.Result or workday_flow.Result)
    and move the job on. The one place an application's outcome sets its
    status. Returns that status."""
    jid = job["id"]
    if getattr(res, "captchas_solved", 0):
        db.event(conn, "captcha", f"{job['company']}: Browser reported {res.captchas_solved} captcha(s)", jid)
    timings = getattr(res, "timings", None)
    if timings:
        # Where a run's seconds went: open, files, parse, choices, text, recheck, checks, captcha, confirm.
        slow = getattr(res, "slow", None) or []
        db.event(conn, "timing", (f"{job['company']}: {sum(timings.values()):.0f}s - "
                 + ", ".join(f"{k} {v:.1f}s" for k, v in timings.items())
                 + (f"; slow fields: {', '.join(slow[:8])}" if slow else ""))[:600], jid)
    detail = res.detail + ("" if not res.errors else " | " + "; ".join(res.errors)[:600])
    conn.execute(
        """UPDATE submissions SET outcome=?, outcome_detail=?, confirmation_text=?, screenshot=?,
           submitted_at=?, captcha_miss=?""" + (", answers=?" if answers is not None else "") + " WHERE job_id=?",
        (res.outcome, detail, res.confirmation, res.screenshot, db.now(), int(bool(getattr(res, "captcha_miss", False))),
         *([json.dumps(answers)] if answers is not None else []), jid))
    conn.commit()
    parked = _park_for_you(conn, job, res)
    if parked:
        return parked
    if res.outcome == "submitted":
        db.set_status(conn, jid, "applied", (res.confirmation or res.detail)[:200])
        db.event(conn, "applied", f"Applied to {job['title']} at {job['company']}", jid)
        return "applied"
    if res.outcome == "unconfirmed":
        db.set_status(conn, jid, "unconfirmed", res.detail[:300])
        db.event(conn, "unconfirmed", f"{job['company']}: submitted but no confirmation seen; "
                 "waiting for their email", jid)
        return "unconfirmed"
    # Nothing was sent: the job is free to run again.
    conn.execute("UPDATE submissions SET locked=0 WHERE job_id=?", (jid,))
    if res.outcome == "cancelled":
        return _cancelled(conn, jid, res.detail)
    if res.outcome == "needs_answers":
        n = record_questions(conn, jid, res.missing)
        reason = f"waiting on {len(res.missing)} question(s) only you can answer"
        db.set_status(conn, jid, "approved", reason, hold="questions")
        db.event(conn, "questions", f"{job['company']}: {reason}" + (f" ({n} new)" if n else ""), jid)
        return "approved"
    if res.outcome == "dry_run":
        db.set_status(conn, jid, "approved", f"dry run ok: {res.detail}", hold="rehearsed")
        db.event(conn, "dry_run", f"Rehearsed {job['company']}: {res.detail}", jid)
        return "approved"
    db.set_status(conn, jid, "failed", f"{res.outcome}: {res.detail}"[:500])
    db.event(conn, "failed", f"{job['company']}: {res.detail}"[:300], jid)
    return "failed"


def _cancelled(conn, jid: str, reason: str) -> str:
    conn.execute("UPDATE submissions SET locked=0 WHERE job_id=?", (jid,))
    db.set_status_if(conn, jid, "approved", reason, expected=("applying",))
    return (db.get_job(conn, jid) or {}).get("status", "cancelled")


class OpenLater:
    """A browser page opened on first use, so the resume, cover letter and
    answers are ready before a (billed) browser session sits on a blank page."""

    def __init__(self, open_page):
        self._open, self.page = open_page, None

    def get(self):
        if self.page is None:
            self.page = self._open()
        return self.page


def _page(page):
    return page.get() if isinstance(page, OpenLater) else page


def _personal(profile: Dict) -> list:
    """Your details that must never be saved with a page snapshot."""
    c, a = profile.get("contact") or {}, profile.get("address") or {}
    phone = re.sub(r"\D", "", str(c.get("phone") or ""))
    out = [c.get("first_name"), c.get("last_name"), c.get("full_name"), c.get("email"), c.get("phone"),
           a.get("line1"), a.get("line2"), c.get("linkedin")]
    if len(phone) >= 10:
        out += [phone[-10:], f"({phone[-10:-7]}) {phone[-7:-4]}-{phone[-4:]}", f"{phone[-10:-7]}.{phone[-7:-4]}.{phone[-4:]}"]
    return [str(x) for x in out if x]


def workday_account_block(conn, s, profile: Dict) -> Optional[str]:
    """Why this Workday application would stop at the account step, known
    before a (billed) browser opens; None when it can go."""
    from . import accounts
    host = (s.meta or {}).get("host")
    if not host:
        return None
    acct = accounts.get(conn, host)
    if acct and acct["status"] == "needs_you":
        return f"{s.company}'s Workday account needs you: {acct.get('note') or ''}".strip()
    if not acct and not tuning(profile, "allow_account_creation"):
        return (f"{s.company} uses Workday and needs an account; "
                "account creation is off in Settings > Tuning")
    return None


def _apply_workday(conn, job: Dict, profile: Dict, page, s, mats: Dict, dry_run: bool) -> str:
    """Workday's form lives inside its wizard, so questions are planned page by
    page while the browser walks it (app/workday_flow.py)."""
    from . import workday_flow, workday_memory
    jid = job["id"]
    blocked = workday_account_block(conn, s, profile)
    if blocked:
        return _park_for_you(conn, job, workday_flow.Result("handed_off", blocked, hold="you"))
    hourly = int(tuning(profile, "max_applications_per_hour") or 0)
    model = planner.answer_model(fact_base(profile, "answers"), tuning(profile, "writing_voice") or "") if llm.available() else None
    lib = library(conn)
    wprof = workday_flow.workday_profile(profile)
    # Workday parses a Word resume into its fields far more reliably than a PDF.
    docx = os.path.splitext(mats["resume_path"])[0] + ".docx"

    def progress(message: str) -> None:
        # Never log answer values, field text, account data, or request paths.
        summary = f"{job['company']}: Workday {str(message)[:240]}"
        print(f"{time.strftime('%H:%M:%S')} browser: {summary}", flush=True)
        try:
            db.event(conn, "browser_step", summary[:300], jid)
        except Exception:
            pass

    ctx = workday_flow.Context(
        conn=conn, profile=profile, resume_path=docx if os.path.exists(docx) else mats["resume_path"],
        dry_run=dry_run,
        allow_accounts=bool(tuning(profile, "allow_account_creation")),
        accept_notices=bool(tuning(profile, "accept_notices")),
        account_email=(tuning(profile, "account_email") or "").strip(),
        shot_path=os.path.join(SHOTS, f"{jid.replace(':', '_').replace('/', '_')}.png"),
        before_submit=lambda: _submission_guard(conn, jid, hourly),
        where=f"{job['company']}: {job['title']}",
        solve_wait=float(tuning(profile, "captcha_solve_wait_seconds")),
        progress=progress,
        snapshot_dir=os.path.join(HOME, "evals", "pages", re.sub(r"[^\w.-]", "_", (s.meta or {}).get("host") or "workday"),
                                  re.sub(r"[^\w.-]", "_", jid)) if tuning(profile, "save_page_snapshots") else "",
        redact=_personal(profile),
        plan_page=lambda page_schema: planner.plan(page_schema, wprof, lib, mats, job=job, model=model))
    # Questions this site asked before are answered now, before the browser opens.
    host = (s.meta or {}).get("host") or ""
    try:
        pre = workday_memory.preplan(conn, host, s, ctx.plan_page) if host else {}
    except llm.LLMUnavailable:
        raise
    except Exception:
        pre = {}
    if host:
        ctx.plan_page = workday_memory.planner(conn, host, pre, ctx.plan_page)
        if pre:
            progress(f"{len(pre)} known question(s) answered before opening the browser")
    if not db.claim_application(conn, jid, dry_run=dry_run, hourly_cap=hourly,
                                company_cap=int(tuning(profile, "max_applications_per_company"))):
        return (db.get_job(conn, jid) or {}).get("status", "cancelled")
    db.event(conn, "applying", f"Applying to {job['title']} at {job['company']} (Workday)", jid)
    res = workday_flow.run(_page(page), s, ctx)
    return record(conn, job, res, answers=Plan(answers=res.answers).to_records())


def apply_job(conn, job: Dict, profile: Dict, page, dry_run: bool = True) -> str:
    """Returns the job's resulting status. Never raises."""
    jid = job["id"]
    try:
        # Callers may hold a snapshot from before a UI rejection or another
        # worker's submission. Never act on that snapshot's status.
        current = db.get_job(conn, jid)
        if not current:
            return "missing"
        if current["status"] != "approved" or db.queue(conn)["status"] == "paused":
            return current["status"]
        job = current
        step = person_step(conn, jid)
        if step:
            # Something put it back in line (an answered question, a re-approval);
            # it stays with you until you press Retry.
            if job.get("hold") != "you":
                db.set_status(conn, jid, "approved", f"waiting on you: {step} - press Retry to run it again"[:300],
                              hold="you")
            return "approved"
        allowed, filter_reason = (True, "") if job.get("approved_by") == "you" else discover.prefilter(job, profile)
        cap = int(tuning(profile, "max_applications_per_company"))
        if allowed and cap and db.company_recent(conn, job["company"], 30, exclude=jid) >= cap:
            allowed, filter_reason = False, f"already {cap} application(s) to {job['company']} in 30 days"
        if not allowed:
            db.set_status_if(conn, jid, "rejected", filter_reason, expected=("approved",))
            db.event(conn, "rejected", f"{job['title']} at {job['company']}: {filter_reason}", jid)
            return "rejected"
        try:
            s = schema_for(conn, job)
        except ats.Closed as e:
            db.set_status_if(conn, jid, "expired", str(e), expected=("approved",))
            db.event(conn, "expired", f"{job['title']} at {job['company']} closed", jid)
            return "expired"
        except ats.Unsupported as e:
            db.set_status_if(conn, jid, "failed", f"ats_not_supported: {e}", expected=("approved",))
            return "failed"

        reason = llm.unavailable_reason()
        if reason:
            raise llm.LLMUnavailable(reason)

        mats = ensure_materials(conn, job, profile)
        held = None if s.meta.get("handoff") else _hold_for_check(conn, job, profile, mats)
        if held:
            return held
        if s.meta.get("handoff"):
            # A system AutoApply can't fill yet (Oracle Recruiting): materials
            # are ready; the submit is yours. "waiting on" keeps it out of the
            # apply loop until you mark it applied.
            reason = "waiting on you: apply on the employer site - resume and cover letter are ready"
            db.set_status_if(conn, job["id"], "approved", reason, expected=("approved",), hold="apply_yourself")
            db.event(conn, "handoff", f"{job['company']}: materials ready, apply on their site", job["id"])
            return "approved"
        if s.ats == "workday":
            return _apply_workday(conn, job, profile, page, s, mats, dry_run)

        db.event(conn, "answering", f"Answering application questions for {job['company']}", jid)
        model = planner.answer_model(fact_base(profile, "answers"), tuning(profile, "writing_voice") or "") if llm.available() else None
        pl = planner.plan(s, profile, library(conn), mats, job=job, model=model)
        if pl.flagged:
            return _flag_trick(conn, job, pl.flagged)
        if not pl.complete:
            n = record_questions(conn, jid, pl.missing)
            reason = f"waiting on {len(pl.missing)} question(s) only you can answer"
            db.set_status_if(conn, jid, "approved", reason, expected=("approved",), hold="questions")
            db.event(conn, "questions", f"{job['company']}: {reason}"
                     + (f" ({n} new)" if n else ""), jid)
            return "approved"

        hourly = int(tuning(profile, "max_applications_per_hour") or 0)
        if not db.claim_application(conn, jid, dry_run=dry_run, company_cap=cap, hourly_cap=hourly):
            return (db.get_job(conn, jid) or {}).get("status", "cancelled")
        conn.execute("UPDATE submissions SET answers=? WHERE job_id=?", (json.dumps(pl.to_records()), jid))
        conn.commit()
        db.event(conn, "applying", f"Applying to {job['title']} at {job['company']}", jid)

        from . import executor
        shot = os.path.join(SHOTS, f"{jid.replace(':', '_').replace('/', '_')}.png")
        res = executor.run(_page(page), s, pl, dry_run=dry_run, shot_path=shot,
                           before_submit=lambda: _submission_guard(conn, jid, hourly),
                           code_wait=float(tuning(profile, "code_wait_minutes") or 0),
                           where=f"{job['company']}: {job['title']}",
                           get_code=_inbox_code(float(tuning(profile, "code_wait_minutes") or 0), job["company"]),
                           confirm_wait=float(tuning(profile, "confirm_wait_seconds")),
                           solve_wait=float(tuning(profile, "captcha_solve_wait_seconds")),
                           pace=_pace(profile, s.ats))
        return record(conn, job, res)
    except llm.LLMUnavailable as e:
        conn.execute("UPDATE submissions SET locked=0 WHERE job_id=?", (jid,))
        db.set_status_if(conn, jid, "approved", f"model waiting: {e}", expected=("approved", "applying"))
        db.update_queue(conn, status_reason=f"Application preparation paused: {e}")
        db.event(conn, "model_waiting", f"{job['company']}: {e}", jid)
        return "model_unavailable"
    except Exception as e:
        if (db.get_job(conn, jid) or {}).get("status") == "applying" and not dry_run:
            db.set_status(conn, jid, "unconfirmed", f"{type(e).__name__} during submit; check your email")
            return "unconfirmed"
        conn.execute("UPDATE submissions SET locked=0 WHERE job_id=?", (jid,))
        db.set_status_if(conn, jid, "failed", f"{type(e).__name__}: {str(e)[:300]}",
                         expected=("approved", "applying"))
        db.event(conn, "failed", f"{job['company']}: {type(e).__name__}: {str(e)[:200]}", jid)
        return "failed"
