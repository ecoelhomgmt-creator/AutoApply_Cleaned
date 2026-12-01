#!/usr/bin/env python3
"""
Headless commands for inspecting and updating the local job queue.

    python scripts/agent_actions.py status
    python scripts/agent_actions.py jobs [status] [limit]
    python scripts/agent_actions.py job <id>
    python scripts/agent_actions.py pause | resume
    python scripts/agent_actions.py search        # search on the next pass
    python scripts/agent_actions.py rescore       # rescore the waiting pool
    python scripts/agent_actions.py approve <id>
    python scripts/agent_actions.py reject <id> <reason>
    python scripts/agent_actions.py questions
    python scripts/agent_actions.py answer <question id> <answer>
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import db, runtime  # noqa: E402


def status(c):
    q = db.queue(c)
    counts = dict(c.execute("SELECT status, COUNT(*) FROM jobs GROUP BY status").fetchall())
    w = runtime.snapshot(c)
    return {"queue": q["status"], "reason": q.get("status_reason"), "apply_mode": q["apply_mode"],
            "dry_run": bool(q["dry_run"]), "applied_today": db.applied_today(c),
            "daily_limit": q["daily_job_limit"], "worker": w.get("state"), "stage": w.get("stage"),
            "detail": w.get("detail"), "counts": counts,
            "scored_waiting_for_room": c.execute(
                "SELECT COUNT(*) FROM jobs WHERE status='pending' AND hold=?", (db.ROOM,)).fetchone()[0]}


def jobs(c, st="waiting_for_approval", limit="15"):
    rows = c.execute("SELECT id, company, title, location, fit_score, status_reason FROM jobs "
                     "WHERE status=? ORDER BY fit_score DESC LIMIT ?", (st, int(limit))).fetchall()
    return [dict(r) for r in rows]


def job(c, jid):
    j = db.get_job(c, jid)
    if not j:
        raise SystemExit(f"no job {jid}")
    keep = ("id", "company", "title", "location", "status", "status_reason", "fit_score",
            "key_matches", "key_gaps", "matching_reasons", "apply_url")
    out = {k: j.get(k) for k in keep}
    out["description"] = (j.get("description") or "")[:3000]
    return out


def pause(c):
    db.update_queue(c, status="paused", paused_at=db.now())
    return "paused"


def resume(c):
    db.update_queue(c, status="active", paused_at=None, run_requested_at=db.now())  # wake the worker now
    return "resumed"


def search(c):
    db.update_queue(c, searched_at=None, run_requested_at=db.now())
    return "search queued for the next pass"


def rescore(c):
    n = c.execute("UPDATE jobs SET status='pending', status_reason='rescore requested from CLI' "
                  "WHERE status='waiting_for_approval'").rowcount
    c.commit()
    db.update_queue(c, run_requested_at=db.now())
    return f"{n} job(s) will be rescored on the next pass"


def approve(c, jid):
    j = db.get_job(c, jid)
    if not db.set_status_if(c, jid, "approved", "approved from CLI", by="you",
                            expected=("waiting_for_approval", "rejected", "failed", "pending")):
        raise SystemExit("can't approve this job in its current status")
    db.event(c, "approved", f"Approved from CLI: {j['title']} at {j['company']}", jid)
    return "approved"


def reject(c, jid, *reason):
    label = " ".join(reason).strip()[:80]
    if not label:
        raise SystemExit("give a reason")
    j = db.get_job(c, jid)
    if not db.set_status_if(c, jid, "rejected", f"you: {label}",
                            expected=("pending", "waiting_for_approval", "approved", "failed", "expired")):
        raise SystemExit("can't reject this job in its current status")
    c.execute("INSERT INTO rejections (job_id, type, label, detail, created_at) VALUES (?,?,?,?,?)",
              (jid, "other", label, "", db.now()))
    c.commit()
    db.event(c, "rejected", f"Rejected from CLI: {j['title']} at {j['company']}: {label}", jid)
    return "rejected"


def questions(c):
    return [{"id": r["id"], "question": r["question_text"], "type": r["field_type"], "jobs": r["job_ids"]}
            for r in c.execute("SELECT * FROM additional_questions WHERE status='open' ORDER BY id DESC")]


def answer(c, qid, *text):
    q = db.row(c.execute("SELECT * FROM additional_questions WHERE id=?", (int(qid),)).fetchone())
    reply = " ".join(text).strip()
    if not q or not reply:
        raise SystemExit("unknown question or blank answer")
    c.execute("""INSERT INTO answer_library (question_key, question_text, answer, field_type, source, updated_at)
                 VALUES (?,?,?,?,?,?) ON CONFLICT(question_key) DO UPDATE SET answer=excluded.answer,
                 source=excluded.source, updated_at=excluded.updated_at""",
              (q["question_key"], q["question_text"], reply, q["field_type"], "you", db.now()))
    c.execute("UPDATE additional_questions SET status='answered', answered_at=? WHERE id=?", (db.now(), q["id"]))
    for jid in q.get("job_ids") or []:   # back in line; re-planned on the next pass
        c.execute("UPDATE jobs SET status_reason='questions answered - ready to retry', hold=NULL "
                  "WHERE id=? AND status='approved' AND hold='questions'", (jid,))
    c.commit()
    return "answered"


ACTIONS = {f.__name__: f for f in (status, jobs, job, pause, resume, search, rescore, approve, reject,
                                   questions, answer)}

if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] not in ACTIONS:
        raise SystemExit(__doc__)
    conn = db.connect()
    print(json.dumps(ACTIONS[sys.argv[1]](conn, *sys.argv[2:]), indent=1, default=str))
