"""SQLite persistence for the application queue, jobs, materials and outcomes."""
import datetime as dt
import json
import os
import sqlite3
import threading
from typing import Any, Dict, Iterable, List, Optional

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# One person's data (database, profile, boards, resumes, screenshots, browser
# profile): the app folder for the owner, people/<name> for anyone else
# (AUTOAPPLY_HOME). The code is shared; the data never is.
HOME = os.path.abspath(os.environ.get("AUTOAPPLY_HOME") or ROOT)
PERSON = "" if os.path.normcase(HOME) == os.path.normcase(ROOT) else os.path.basename(HOME)


def _local() -> str:
    """Folder for the files that must not sit in a synced folder (OneDrive):
    the live database and the browser profile. HOME/.data-dir names it
    (written by scripts/move_data.py); without that file it is HOME."""
    try:
        with open(os.path.join(HOME, ".data-dir"), encoding="utf-8") as f:
            p = f.read().strip()
    except OSError:
        p = ""
    return os.path.abspath(os.environ.get("AUTOAPPLY_LOCAL") or p or HOME)


LOCAL = _local()
DB_PATH = os.environ.get("AUTOAPPLY_DB", os.path.join(LOCAL, "autoapply.db"))
BACKUPS = os.path.join(HOME, "backups")
_connect_lock = threading.Lock()
_ready = set()          # database files whose schema is already set up

# AIApply's job statuses, in order. `rejected` is YOUR rejection of a match;
# an employer's rejection is recorded on the job's mail, not as a status.
JOB_STATUSES = ("pending", "waiting_for_approval", "approved", "applying",
                "applied", "failed", "rejected", "expired", "applied_manually",
                "unconfirmed")
# `unconfirmed`: submit was clicked but no confirmation was seen. It may well
# have gone through, so it is never retried automatically; a confirmation
# email moves it to `applied`.
# This process's name among parallel apply runners ("main" or "w1", "w2", ...):
# tags its Browserbase sessions and claims so crash cleanup touches only its own.
WORKER = "main"

SENT = ("applying", "applied", "applied_manually", "unconfirmed")

QUEUE_STATUSES = ("active", "paused", "waiting_for_jobs", "idle_no_jobs_found")
APPLY_MODES = ("auto", "hybrid", "hitl")

SCHEMA = """
CREATE TABLE IF NOT EXISTS queue (
  id                          INTEGER PRIMARY KEY CHECK (id = 1),
  status                      TEXT NOT NULL DEFAULT 'active',
  status_reason               TEXT,
  apply_mode                  TEXT NOT NULL DEFAULT 'hybrid',
  auto_approve_min_fit_score  INTEGER NOT NULL DEFAULT 75,
  min_fit_score               INTEGER NOT NULL DEFAULT 55,
  daily_job_limit             INTEGER NOT NULL DEFAULT 20,
  max_waiting_pool_size       INTEGER NOT NULL DEFAULT 25,
  daily_reset_hour            INTEGER NOT NULL DEFAULT 6,
  dry_run                     INTEGER NOT NULL DEFAULT 1,
  paused_at                   TEXT,
  searched_at                 TEXT,
  run_requested_at            TEXT,
  updated_at                  TEXT
);

CREATE TABLE IF NOT EXISTS jobs (
  id                 TEXT PRIMARY KEY,        -- "{ats}:{ats job id}"
  ats                TEXT NOT NULL,
  url                TEXT NOT NULL,
  apply_url          TEXT,
  company            TEXT, title TEXT, location TEXT,
  description        TEXT,
  posted_at          TEXT,
  source             TEXT,
  dedup_key          TEXT,
  discovered_at      TEXT,
  enriched           TEXT,                    -- json: requirements, seniority, skills...
  fit_score          INTEGER,
  key_matches        TEXT,                    -- json array
  key_gaps           TEXT,                    -- json array
  matching_reasons   TEXT,
  status             TEXT NOT NULL DEFAULT 'pending',
  status_reason      TEXT,
  status_updated_at  TEXT,
  application_attempts INTEGER NOT NULL DEFAULT 0,
  approved_at        TEXT,
  approved_by        TEXT,                    -- 'you' when you approved it; NULL for auto
  applied_at         TEXT,
  form_schema        TEXT,                    -- json FormSchema, cached
  schema_at          TEXT,
  excitement_level   INTEGER
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, fit_score DESC);
CREATE INDEX IF NOT EXISTS idx_jobs_dedup ON jobs(dedup_key);

CREATE TABLE IF NOT EXISTS submissions (
  job_id             TEXT PRIMARY KEY,
  resume_path        TEXT,
  cover_letter       TEXT,
  cover_letter_path  TEXT,
  answers            TEXT,      -- json: [{question_id, question_text, answer_text,
                                --         field_type, source, review_status}]
  locked             INTEGER NOT NULL DEFAULT 0,  -- 1 once submission starts
  prepared_at        TEXT,
  submitted_at       TEXT,
  outcome            TEXT,      -- submitted | dry_run | failed | handed_off
  outcome_detail     TEXT,
  confirmation_text  TEXT,
  screenshot         TEXT,
  materials_checked_at TEXT,    -- you OK'd the resume and letter (Settings: check materials)
  person_step        TEXT       -- captcha / verification hand-off; no automatic re-run until you retry
);

-- AIApply's "preferred answers": your answer to a question, reused wherever
-- the same question appears again.
CREATE TABLE IF NOT EXISTS answer_library (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  question_key  TEXT UNIQUE NOT NULL,
  question_text TEXT NOT NULL,
  answer        TEXT NOT NULL,
  field_type    TEXT,
  source        TEXT,            -- you | review_correction | seeded
  updated_at    TEXT
);

-- AIApply's "additional questions": required questions nothing could answer.
CREATE TABLE IF NOT EXISTS additional_questions (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  question_key  TEXT UNIQUE NOT NULL,
  question_text TEXT NOT NULL,
  description   TEXT,
  field_type    TEXT,
  options       TEXT,            -- json [{label, value}]
  job_ids       TEXT,            -- json array of jobs waiting on it
  status        TEXT NOT NULL DEFAULT 'open',   -- open | answered | dismissed
  created_at    TEXT, answered_at TEXT
);

-- AIApply's rejection profile: why you turned matches down, by category.
CREATE TABLE IF NOT EXISTS rejections (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id      TEXT NOT NULL,
  type        TEXT NOT NULL,     -- job_title | skillset | company | location | other
  label       TEXT NOT NULL,
  detail      TEXT,
  created_at  TEXT
);

CREATE TABLE IF NOT EXISTS emails (
  msg_id       TEXT PRIMARY KEY,
  job_id       TEXT,
  from_addr    TEXT, from_name TEXT, subject TEXT,
  received_at  TEXT,
  category     TEXT,             -- confirmation | rejection | interview | reply | otp
  signal       TEXT,
  snippet      TEXT,
  read_at      TEXT
);

-- The real activity feed.
CREATE TABLE IF NOT EXISTS events (
  id       INTEGER PRIMARY KEY AUTOINCREMENT,
  at       TEXT NOT NULL,
  job_id   TEXT,
  kind     TEXT NOT NULL,        -- found | matched | preparing | answering | applying | applied | failed | ...
  message  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_at ON events(id DESC);

CREATE TABLE IF NOT EXISTS search_runs (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  finished_at TEXT NOT NULL,
  funnel     TEXT NOT NULL
);

-- Browserbase sessions, for the daily minutes budget and crash cleanup.
CREATE TABLE IF NOT EXISTS browserbase_sessions (
  id         TEXT PRIMARY KEY,
  opened_at  TEXT NOT NULL,
  closed_at  TEXT,
  job_id     TEXT
);

CREATE TABLE IF NOT EXISTS worker_runtime (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  run_id TEXT NOT NULL,
  pid INTEGER NOT NULL,
  started_at TEXT NOT NULL,
  heartbeat_at TEXT NOT NULL,
  stopped_at TEXT,
  stage TEXT NOT NULL,
  detail TEXT,
  job_id TEXT,
  last_pass_at TEXT,
  next_pass_at TEXT
);
"""


def now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def connect(path: str = None) -> sqlite3.Connection:
    path = path or DB_PATH
    # Schema and migrations run once per file; the server opens a connection
    # per request. Each ":memory:" connection is a new database.
    if path != ":memory:" and path in _ready:
        c = sqlite3.connect(path, timeout=30, check_same_thread=False)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        return c
    # Concurrent first requests must not race the initial WAL/schema setup.
    with _connect_lock:
        c = sqlite3.connect(path, timeout=30, check_same_thread=False)
        try:
            c.row_factory = sqlite3.Row
            if c.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
                c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA foreign_keys=ON")
            c.executescript(SCHEMA)
            if "run_requested_at" not in {r[1] for r in c.execute("PRAGMA table_info(queue)")}:
                c.execute("ALTER TABLE queue ADD COLUMN run_requested_at TEXT")
            if "materials_checked_at" not in {r[1] for r in c.execute("PRAGMA table_info(submissions)")}:
                c.execute("ALTER TABLE submissions ADD COLUMN materials_checked_at TEXT")
            if "person_step" not in {r[1] for r in c.execute("PRAGMA table_info(submissions)")}:
                c.execute("ALTER TABLE submissions ADD COLUMN person_step TEXT")
                # Jobs already waiting on you for a captcha or code stay held.
                c.execute("UPDATE submissions SET person_step=(SELECT substr(j.status_reason, 17) FROM jobs j "
                          "WHERE j.id=submissions.job_id) WHERE job_id IN (SELECT id FROM jobs WHERE "
                          "status='approved' AND status_reason LIKE 'waiting on you: %' AND "
                          "(status_reason LIKE '%captcha%' OR status_reason LIKE '%challenge%' OR "
                          "status_reason LIKE '%verif%' OR status_reason LIKE '%security code%'))")
            if "captcha_miss" not in {r[1] for r in c.execute("PRAGMA table_info(submissions)")}:
                c.execute("ALTER TABLE submissions ADD COLUMN captcha_miss INTEGER DEFAULT 0")
            if "hold" not in {r[1] for r in c.execute("PRAGMA table_info(jobs)")}:
                c.execute("ALTER TABLE jobs ADD COLUMN hold TEXT")
                # Holds used to be read off the status text.
                for hold, like in (("check", CHECK_MATERIALS), ("apply_yourself", "waiting on you: apply%"),
                                   ("questions", "waiting on % question%"), ("you", "waiting on%"),
                                   ("rehearsed", "dry run ok%")):
                    c.execute("UPDATE jobs SET hold=? WHERE status='approved' AND hold IS NULL "
                              "AND status_reason LIKE ?", (hold, like))
            if "approved_by" not in {r[1] for r in c.execute("PRAGMA table_info(jobs)")}:
                c.execute("ALTER TABLE jobs ADD COLUMN approved_by TEXT")
                # Approvals used to be known only from the activity log.
                c.execute("UPDATE jobs SET approved_by='you' WHERE EXISTS (SELECT 1 FROM events e "
                          "WHERE e.job_id=jobs.id AND e.kind='approved')")
            if "worker" not in {r[1] for r in c.execute("PRAGMA table_info(browserbase_sessions)")}:
                c.execute("ALTER TABLE browserbase_sessions ADD COLUMN worker TEXT")
            if "claimed_by" not in {r[1] for r in c.execute("PRAGMA table_info(jobs)")}:
                c.execute("ALTER TABLE jobs ADD COLUMN claimed_by TEXT")
            c.execute("INSERT OR IGNORE INTO queue (id, updated_at) VALUES (1, ?)", (now(),))
            c.commit()
            _ready.add(path)
            return c
        except Exception:
            c.close()
            raise


def row(r) -> Optional[Dict[str, Any]]:
    """sqlite Row -> dict with json columns decoded."""
    if r is None:
        return None
    d = dict(r)
    for k in ("enriched", "key_matches", "key_gaps", "form_schema", "answers",
              "options", "job_ids"):
        if k in d and isinstance(d[k], str) and d[k][:1] in "[{":
            try:
                d[k] = json.loads(d[k])
            except ValueError:
                pass
    return d


def rows(rs: Iterable) -> List[Dict[str, Any]]:
    return [row(r) for r in rs]


# ------------------------------------------------------------------ queue

def queue(conn) -> Dict[str, Any]:
    return row(conn.execute("SELECT * FROM queue WHERE id=1").fetchone())


def update_queue(conn, **fields) -> Dict[str, Any]:
    allowed = {"status", "status_reason", "apply_mode", "auto_approve_min_fit_score",
               "min_fit_score", "daily_job_limit", "max_waiting_pool_size",
               "daily_reset_hour", "dry_run", "paused_at", "searched_at", "run_requested_at"}
    bad = set(fields) - allowed
    if bad:
        raise ValueError(f"unknown queue fields: {sorted(bad)}")
    if "apply_mode" in fields and fields["apply_mode"] not in APPLY_MODES:
        raise ValueError(f"apply_mode must be one of {APPLY_MODES}")
    if "status" in fields and fields["status"] not in QUEUE_STATUSES:
        raise ValueError(f"status must be one of {QUEUE_STATUSES}")
    if fields:
        sets = ", ".join(f"{k}=?" for k in fields)
        conn.execute(f"UPDATE queue SET {sets}, updated_at=? WHERE id=1",
                     (*fields.values(), now()))
        conn.commit()
    return queue(conn)


def backup(conn, keep: int, today: str = None) -> Optional[str]:
    """One consistent copy of the database per day in HOME/backups, newest
    `keep` kept (0 = off). Returns the new file's path, or None if not due."""
    if keep <= 0:
        return None
    today = today or dt.date.today().isoformat()
    path = os.path.join(BACKUPS, f"autoapply-{today}.db")
    if os.path.exists(path):
        return None
    os.makedirs(BACKUPS, exist_ok=True)
    tmp = path + ".part"
    out = sqlite3.connect(tmp)
    try:
        conn.backup(out)
    finally:
        out.close()
    os.replace(tmp, path)
    old = sorted(f for f in os.listdir(BACKUPS) if f.startswith("autoapply-") and f.endswith(".db"))
    for f in old[:-keep]:
        os.remove(os.path.join(BACKUPS, f))
    return path


# ------------------------------------------------------------------- jobs

def get_job(conn, job_id: str) -> Optional[Dict[str, Any]]:
    return row(conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())


# Why an approved job is not being applied to; NULL = it goes. Every status
# change sets it (clearing it unless given), so a hold never outlives its cause.
#   you: a step only you can do (emailed code, account, legal notice, trick question)
#   questions: required questions only you can answer   check: materials wait for your OK
#   apply_yourself: an ATS AutoApply can't fill   rehearsed: dry run passed (held while dry run is on)
HOLDS = ("you", "questions", "check", "apply_yourself", "rehearsed")
# A scored `pending` job kept out of a full review pool; match.run moves the
# best ones in as room opens. Any status change clears it like the holds above.
ROOM = "room"


def held(job: Dict, dry_run: bool) -> bool:
    h = job.get("hold")
    return bool(h) and (h != "rehearsed" or dry_run)


def _status_update(conn, job_id, status, reason, expected=None, by=None, hold=None):
    if status not in JOB_STATUSES:
        raise ValueError(f"bad job status {status!r}")
    if hold is not None and (hold not in HOLDS or status != "approved"):
        raise ValueError(f"bad hold {hold!r} for {status}")
    extra, vals = "", []
    if status == "approved":
        extra = ", approved_at=COALESCE(approved_at, ?)"
        vals.append(now())
        if by:
            extra += ", approved_by=?"
            vals.append(by)
    if status in ("applied", "applied_manually", "unconfirmed"):
        # Confirming an uncertain submission later must not move it to a new
        # daily-limit window or change the original application date.
        extra = ", applied_at=COALESCE(applied_at, ?)"
        vals.append(now())
    guard, guard_vals = "", []
    if expected is not None:
        guard_vals = list(expected)
        if not guard_vals:
            return 0
        guard = " AND status IN (" + ",".join("?" for _ in guard_vals) + ")"
    cur = conn.execute(
        f"UPDATE jobs SET status=?, status_reason=?, hold=?, status_updated_at=?{extra} WHERE id=?{guard}",
        (status, reason, hold, now(), *vals, job_id, *guard_vals))
    conn.commit()
    return cur.rowcount


def set_status(conn, job_id: str, status: str, reason: str = None, hold: str = None) -> None:
    if not _status_update(conn, job_id, status, reason, hold=hold):
        raise KeyError(job_id)


def set_status_if(conn, job_id: str, status: str, reason: str = None, *, expected, by: str = None,
                  hold: str = None) -> bool:
    """Change a job only if its current state still permits the action.
    `by="you"` records that you approved it, so a tighter apply mode won't
    pull it back to review."""
    return bool(_status_update(conn, job_id, status, reason, expected, by, hold))


def claim_application(conn, job_id: str, *, dry_run: bool, company_cap: int = 0,
                      hourly_cap: int = 0) -> bool:
    """Reserve an approved application and its daily slot in one transaction.

    UI changes and a second worker cannot slip between the eligibility check
    and the claim. Preparation happens before this short write transaction.
    """
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        q, job = queue(conn), get_job(conn, job_id)
        if not job or job["status"] != "approved" or q["status"] == "paused":
            return False
        if held(job, dry_run):
            return False
        if not dry_run and (q["dry_run"] or applied_today(conn, include_inflight=True) >= q["daily_job_limit"]):
            return False
        if company_cap and company_recent(conn, job["company"], exclude=job_id) >= company_cap:
            return False
        if not dry_run and hourly_cap and applied_since(conn, 60, include_inflight=True) >= hourly_cap:
            return False
        conn.execute("UPDATE jobs SET status='applying', status_reason=?, status_updated_at=?, "
                     "application_attempts=application_attempts+1, claimed_by=? WHERE id=?",
                     ("dry run" if dry_run else "submitting", now(), WORKER, job_id))
        conn.execute("UPDATE submissions SET locked=1 WHERE job_id=?", (job_id,))
        return True


def jobs_by_status(conn, *statuses: str, limit: int = 500) -> List[Dict[str, Any]]:
    q = ",".join("?" * len(statuses))
    return rows(conn.execute(
        f"SELECT * FROM jobs WHERE status IN ({q}) "
        "ORDER BY fit_score DESC, discovered_at DESC LIMIT ?", (*statuses, limit)))


def counts(conn) -> Dict[str, int]:
    return {r["status"]: r["n"] for r in conn.execute(
        "SELECT status, COUNT(*) n FROM jobs GROUP BY status")}


def company_recent(conn, company: str, days: int = 30, exclude: str = None) -> int:
    """Applications sent to this company in the last `days` days."""
    since = (dt.datetime.now() - dt.timedelta(days=days)).isoformat(timespec="seconds")
    marks = ",".join("?" * len(SENT))
    return conn.execute(
        f"SELECT COUNT(*) FROM jobs WHERE lower(company)=lower(?) AND status IN ({marks}) "
        "AND (applied_at IS NULL OR applied_at>=?) AND id IS NOT ?",
        (company or "", *SENT, since, exclude)).fetchone()[0]


def recover_interrupted(conn) -> int:
    """Jobs left in `applying` by a crash or shutdown. A rehearsal goes back
    to approved; a real attempt may have been submitted, so it becomes
    unconfirmed rather than being tried again."""
    n = 0
    for r in conn.execute("SELECT id, status_reason FROM jobs WHERE status='applying' "
                          "AND " + _mine("claimed_by"), (WORKER, WORKER)).fetchall():
        if (r["status_reason"] or "") == "dry run":
            conn.execute("UPDATE submissions SET locked=0, outcome='interrupted', "
                         "outcome_detail='Rehearsal interrupted before completion' WHERE job_id=?", (r["id"],))
            set_status(conn, r["id"], "approved", "rehearsal interrupted; will rerun")
        else:
            conn.execute("UPDATE submissions SET locked=1, outcome='unconfirmed', "
                         "outcome_detail='Interrupted during submission; check employer email' WHERE job_id=?", (r["id"],))
            set_status(conn, r["id"], "unconfirmed",
                       "interrupted during submit; check your email before retrying")
            event(conn, "unconfirmed", "An application was interrupted mid-submit; "
                  "it is marked unconfirmed until the employer's email arrives", r["id"])
        n += 1
    conn.commit()
    return n


def applied_today(conn, *, include_inflight: bool = False) -> int:
    """Applications since the queue's daily reset hour - AIApply's daily limit
    resets at a fixed slot, not at midnight."""
    q = queue(conn)
    t = dt.datetime.now()
    reset = t.replace(hour=q["daily_reset_hour"], minute=0, second=0, microsecond=0)
    if t < reset:
        reset -= dt.timedelta(days=1)
    inflight = " OR (status='applying' AND COALESCE(status_reason, '') != 'dry run')" if include_inflight else ""
    return conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE (status IN ('applied','applied_manually','unconfirmed') AND applied_at>=?)" + inflight,
        (reset.isoformat(timespec="seconds"),)).fetchone()[0]


# Settings > check materials: the job's status_reason while it waits for your OK.
CHECK_MATERIALS = "waiting on you: check the resume and cover letter, then send"


def applied_since(conn, minutes: int, *, include_inflight: bool = False) -> int:
    """Submissions in the last `minutes` (the hourly cap)."""
    since = (dt.datetime.now() - dt.timedelta(minutes=minutes)).isoformat(timespec="seconds")
    inflight = " OR (status='applying' AND COALESCE(status_reason, '') != 'dry run')" if include_inflight else ""
    return conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE (status IN ('applied','unconfirmed') AND applied_at>=?)" + inflight,
        (since,)).fetchone()[0]


def regate_auto_approved(conn) -> int:
    """After the apply mode or auto-approve fit is tightened, jobs the old
    setting approved on its own (not by you) go back to your review. Jobs you
    approved, and anything already being submitted, are left alone."""
    q = queue(conn)
    sql = ("UPDATE jobs SET status='waiting_for_approval', status_reason=?, status_updated_at=? "
           "WHERE status='approved' AND approved_by IS NULL "
           "AND COALESCE(hold, '') != 'apply_yourself' "
           "AND COALESCE(status_reason, '') != 'retry requested'")
    args = [f"needs your review ({q['apply_mode']} mode)", now()]
    if q["apply_mode"] == "auto":
        return 0
    if q["apply_mode"] == "hybrid":
        sql += " AND COALESCE(fit_score, 0) < ?"
        args.append(q["auto_approve_min_fit_score"])
    n = conn.execute(sql, args).rowcount
    conn.commit()
    if n:
        event(conn, "queue", f"{n} auto-approved job(s) moved back to review")
    return n


# ----------------------------------------------------------------- events

def _mine(col: str) -> str:
    """Rows this runner owns; untagged rows (older workers) belong to main."""
    return f"({col}=? OR ({col} IS NULL AND ?='main'))"


def bb_opened(conn, session_id: str, job_id: str = None) -> None:
    conn.execute("INSERT OR IGNORE INTO browserbase_sessions (id, opened_at, job_id, worker) VALUES (?, ?, ?, ?)",
                 (session_id, now(), job_id, WORKER))
    conn.commit()


def bb_closed(conn, session_id: str) -> None:
    conn.execute("UPDATE browserbase_sessions SET closed_at=? WHERE id=? AND closed_at IS NULL",
                 (now(), session_id))
    conn.commit()


def bb_open_sessions(conn) -> List[str]:
    """This runner's sessions still open (another runner's are live, not orphans)."""
    return [r[0] for r in conn.execute("SELECT id FROM browserbase_sessions WHERE closed_at IS NULL AND "
                                       + _mine("worker"), (WORKER, WORKER))]


def bb_minutes_today(conn) -> float:
    """Browserbase minutes used since midnight; open sessions count up to now."""
    midnight = dt.datetime.combine(dt.date.today(), dt.time()).isoformat(timespec="seconds")
    total = 0.0
    for opened, closed in conn.execute("SELECT opened_at, closed_at FROM browserbase_sessions "
                                       "WHERE COALESCE(closed_at, ?) >= ?", (now(), midnight)):
        start = max(dt.datetime.fromisoformat(opened), dt.datetime.fromisoformat(midnight))
        end = dt.datetime.fromisoformat(closed or now())
        total += max(0.0, (end - start).total_seconds() / 60)
    return total


def event(conn, kind: str, message: str, job_id: str = None) -> None:
    conn.execute("INSERT INTO events (at, job_id, kind, message) VALUES (?,?,?,?)",
                 (now(), job_id, kind, message))
    conn.commit()


def recent_events(conn, after_id: int = 0, limit: int = 100) -> List[Dict[str, Any]]:
    return rows(conn.execute(
        "SELECT * FROM events WHERE id>? ORDER BY id DESC LIMIT ?", (after_id, limit)))
