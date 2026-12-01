#!/usr/bin/env python3
"""
The background worker - AIApply's server side, on this PC.

    python worker.py              loop forever (what the Start script runs)
    python worker.py --once       one pass of every stage, then exit

Each pass: discover (every few hours) -> match -> prepare -> apply -> mailbox.
Respects the queue's status (paused stops everything), apply mode, daily
limit (resetting at the daily reset hour), and dry-run switch, all of which
the web UI edits live.

Applications run in local Chrome or Playwright Chromium with a dedicated
profile. Captchas and security challenges are handed to the user. Submissions are paced with a randomised gap.
"""
import argparse
import datetime as dt
import os
import random
import subprocess
import sys
import time
import traceback
import zlib

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from app import applier, db, discover, match, profile, runtime  # noqa: E402
from app.db import ROOT  # noqa: E402

BROWSER_PROFILE = os.path.join(db.LOCAL, ".browser-profile")
# Search interval and submission gap come from Settings > Tuning;
# AUTOAPPLY_SEARCH_HOURS still overrides the interval.


def log(msg: str):
    tag = "" if db.WORKER == "main" else f"[{db.WORKER}] "
    print(f"{time.strftime('%H:%M:%S')} {tag}{msg}", flush=True)


# Parallel apply runners (Settings > Applications > Apply runners). The main
# worker takes slice 0 and starts helpers for the others; each helper is its
# own process with a separate local browser profile and log in .run/runners/.
# Jobs on "Run in your Chrome" ATSes stay with main: one local Chrome profile.
RUNNER = (0, 1)                         # (this runner's slice, number of slices)
_helpers = {}                           # slice -> Popen
RUNNER_LOGS = os.path.join(db.HOME, ".run", "runners")


CAPTCHA_HANDBACK = "captcha missed on Browserbase"


def mine(job, prof) -> bool:
    k, n = RUNNER
    local_ats = job.get("ats") in (profile.tuning(prof, "local_browser_ats") or []) \
        or (job.get("status_reason") or "").startswith(CAPTCHA_HANDBACK)
    if n <= 1:
        return True
    if local_ats:
        return k == 0
    return zlib.crc32(job["id"].encode()) % n == k


def start_helpers(prof) -> None:
    """Main only: one helper process per extra slice, unless one still runs."""
    global RUNNER
    n = int(profile.tuning(prof, "apply_runners") or 1)
    RUNNER = (0, n)
    if n <= 1:
        return
    os.makedirs(RUNNER_LOGS, exist_ok=True)
    for k in range(1, n):
        p = _helpers.get(k)
        if p is not None and p.poll() is None:
            continue
        out = open(os.path.join(RUNNER_LOGS, f"w{k}.log"), "a", encoding="utf-8")
        out.write(f"\n=== {dt.datetime.now().isoformat(timespec='seconds')} runner w{k} of {n} ===\n")
        out.flush()
        _helpers[k] = subprocess.Popen(
            [sys.executable, "-W", "ignore", os.path.abspath(__file__), "--once", "--apply-only",
             "--runner", f"{k}/{n}"], stdout=out, stderr=subprocess.STDOUT, cwd=ROOT,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        log(f"apply: started runner w{k} of {n} (log .run/runners/w{k}.log)")


def due_search(q, prof=None) -> bool:
    if not q.get("searched_at"):
        return True
    hours = float(os.environ.get("AUTOAPPLY_SEARCH_HOURS")
                  or profile.tuning(prof or {}, "search_every_hours"))
    last = dt.datetime.fromisoformat(q["searched_at"])
    return (dt.datetime.now() - last).total_seconds() > hours * 3600


class Browser:
    """Local Playwright browser with a private profile and parked handoff tabs."""

    def __init__(self):
        self.pw = self.ctx = self.remote = self.local = None
        self.session = None                 # legacy session state (always None)
        self.parked = {}                    # job id -> tab left open for you
        self.parked_at = {}                 # job id -> when its tab was left open (monotonic)
        self.conn = None                    # set by apply_stage
        self.job_id = None                  # the job a new session is opened for
        self.park_minutes = 0               # retained for older callers; no local timeout
        self.block_assets = False
        self._blocked = set()               # retained for older callers

    def _playwright(self):
        if self.pw is None:
            from playwright.sync_api import sync_playwright
            self.pw = sync_playwright().start()
        return self.pw

    def _chrome(self):
        from playwright.sync_api import Error
        chromium = self._playwright().chromium
        options = dict(headless=False, viewport={"width": 1280, "height": 900})
        try:
            return chromium.launch_persistent_context((BROWSER_PROFILE if db.WORKER == "main" else BROWSER_PROFILE + "-" + db.WORKER), channel="chrome", **options)
        except Error as error:
            # Playwright Chromium provides a portable default on fresh machines.
            # Other launch errors must remain visible rather than being retried.
            if 'not found' not in str(error).lower() and 'doesn\'t exist' not in str(error).lower():
                raise
            return chromium.launch_persistent_context((BROWSER_PROFILE if db.WORKER == "main" else BROWSER_PROFILE + "-" + db.WORKER), **options)

    def _free(self, ctx):
        held = set(map(id, self.parked.values()))
        free = [p for p in ctx.pages if not p.is_closed() and id(p) not in held]
        return free[0] if free else ctx.new_page()

    @staticmethod
    def uses_browserbase(prof, ats: str = None, local: bool = False) -> bool:
        """Compatibility for older callers: every browser is local now."""
        return False

    def page(self, prof=None, ats: str = None, local: bool = False):
        if self.ctx is not None and not self.ctx.pages:
            self._close_main()
        if self.ctx is None:
            self.ctx = self._chrome()
        return self._free(self.ctx)

    def end_job(self):
        """Reuse the local browser between jobs; release() closes idle contexts."""

    def live_view(self, page=None):
        return None

    def prune(self, conn):
        """Record tabs that reached the employer's confirmation, forget tabs you
        closed, and close tabs whose job you retried or marked applied."""
        from app import executor
        for jid, tab in list(self.parked.items()):
            job = db.get_job(conn, jid)
            done = None
            if not tab.is_closed() and job and job["status"] == "approved":
                try:
                    done = executor._confirmed(tab)
                except Exception:
                    pass                    # mid-navigation; look again next time
                if done:
                    applier.finish_parked(conn, job, done)
                    log(f"apply: {job['company']} confirmed in its tab")
            if done or tab.is_closed() or not job or job["status"] != "approved" or not applier.person_step(conn, jid):
                del self.parked[jid]
                self.parked_at.pop(jid, None)
                if not tab.is_closed():
                    tab.close()
        self.end_job()

    def release(self):
        """End of the apply stage: the browser closes unless a tab waits for you."""
        if not self.parked:
            self.close()

    def _close_main(self):
        try:
            if self.ctx is not None:
                self.ctx.close()
        except Exception:
            pass
        finally:
            self.ctx = self.remote = self.session = None
            self._blocked.clear()

    def close(self):
        self._close_main()
        try:
            if self.local is not None:
                self.local.close()
        except Exception:
            pass
        finally:
            if self.pw is not None:
                self.pw.stop()
            self.pw = self.local = None
            self.parked.clear()
            self.parked_at.clear()


_browser = Browser()


def release_orphans(conn) -> int:
    """Retire legacy session ledger entries without contacting a cloud service."""
    ids = db.bb_open_sessions(conn)
    for sid in ids:
        db.bb_closed(conn, sid)
    return len(ids)


def over_budget(conn, prof) -> bool:
    """Local browsing has no cloud minutes budget."""
    return False


def _captcha_miss(conn, jid: str, status: str) -> bool:
    """A recorded captcha failure; local runs never automatically retry it."""
    if status not in ("failed", "approved"):
        return False
    r = conn.execute("SELECT outcome, captcha_miss FROM submissions WHERE job_id=?", (jid,)).fetchone()
    return bool(r) and r["outcome"] in ("handed_off", "failed") and bool(r["captcha_miss"])


def apply_stage(conn, prof, log=log, report=lambda *a, **k: None, browser: Browser = None,
                only: str = None, dry_run: bool = None) -> int:
    """Apply to approved jobs. `only`: just this job id. `dry_run`: True forces
    a rehearsal for this stage whatever the queue says (False never forces a
    real run)."""
    q = db.queue(conn)
    if q["status"] == "paused":
        return 0
    left = q["daily_job_limit"] - db.applied_today(conn)
    if left <= 0:
        log(f"apply: daily limit reached ({q['daily_job_limit']})")
        return 0
    rehearse = lambda q: bool(q["dry_run"]) or dry_run is True
    if db.WORKER == "main" and only is None:
        start_helpers(prof)
    ready = [j for j in db.jobs_by_status(conn, "approved", limit=200)
             if not db.held(j, rehearse(q)) and (only is None or j["id"] == only)
             and (only is not None or mine(j, prof))]
    if not ready:
        return 0
    from app import llm
    reason = llm.unavailable_reason()
    if reason:
        db.update_queue(conn, status_reason=f"Application preparation paused: {reason}")
        log(f"apply: {reason}")
        return 0
    browser = browser or _browser
    browser.conn = conn
    browser.park_minutes = 0
    browser.prune(conn)
    from app import executor
    executor.live_view = browser.live_view
    done = 0
    try:
        for job_entry in ready:
            job = job_entry
            q = db.queue(conn)          # pause / limit / dry-run can change mid-run
            if q["status"] == "paused" or db.applied_today(conn) >= q["daily_job_limit"]:
                break
            hourly = int(profile.tuning(prof, "max_applications_per_hour") or 0)
            if not rehearse(q) and hourly and db.applied_since(conn, 60) >= hourly:
                log(f"apply: hourly limit reached ({hourly})")
                break
            current = db.get_job(conn, job["id"])
            if not current or current["status"] != "approved" or db.held(current, rehearse(q)):
                continue
            job = current
            local = True
            report("applying", f"Preparing and filling {job['title']} at {job['company']}", job['id'])
            browser.job_id = job["id"]
            # Opened on first use: tailoring and answers come first, not a blank page.
            later = applier.OpenLater(lambda ats=job.get("ats"), local=local: browser.page(prof, ats, local=local))
            held = applier.person_step(conn, job["id"])
            status = applier.apply_job(conn, job, prof, later, dry_run=rehearse(q))
            page = later.page
            if not held and page is not None and applier.person_step(conn, job["id"]):
                browser.parked[job["id"]] = page        # keep its form open for you
                browser.parked_at[job["id"]] = time.monotonic()
                log(f"apply: {job['company']} left open in its tab for you")
            browser.end_job()
            log(f"apply: {job['company']} / {job['title'][:40]} -> {status}")
            if status == "model_unavailable":
                break
            if status in ("applied", "unconfirmed"):
                done += 1
                gap = sorted((int(profile.tuning(prof, "submit_gap_min_seconds")),
                              int(profile.tuning(prof, "submit_gap_max_seconds"))))
                deadline = time.monotonic() + random.randint(*gap)
                report("pacing", "Waiting between applications")
                # Use the wait: the next job's materials, so its browser opens at once.
                upcoming = ready[ready.index(job_entry) + 1:] if job_entry in ready else []
                if upcoming:
                    applier.prepare_ahead(conn, upcoming[0], prof)
                while time.monotonic() < deadline:
                    if db.queue(conn)["status"] == "paused":
                        break
                    time.sleep(min(1, max(0, deadline - time.monotonic())))
    finally:
        browser.release()
    return done


def one_pass(conn, report=lambda *a, **k: None, apply_only: bool = False, only: str = None,
             dry_run: bool = None):
    q = db.queue(conn)
    if q["status"] == "paused":
        report("paused", "Queue paused; no pipeline stages will run")
        log("paused")
        return
    prof = profile.load()
    if db.WORKER == "main" and not only:
        try:
            saved = db.backup(conn, int(profile.tuning(prof, "db_backups_keep") or 0))
            if saved:
                log(f"backup: {saved}")
        except Exception as e:
            log(f"backup failed: {type(e).__name__}: {e}")
    if apply_only:                      # skip search and scoring; apply what's approved
        report("preparing", "Checking approved roles and application requirements")
        apply_stage(conn, prof, report=report, only=only, dry_run=dry_run)
        return
    if due_search(q, prof):
        report("searching", "Searching the job index and configured company boards")
        conn.execute("UPDATE queue SET status='waiting_for_jobs', updated_at=? "
                     "WHERE id=1 AND status!='paused'", (db.now(),))
        conn.commit()
        if db.queue(conn)["status"] == "paused":
            return
        f = discover.run(conn, prof, log=log)
        where = []
        if "index_error" in f:
            where.append(f"index unavailable ({f['index_error'][:60]})")
        elif "index" in discover.sources(prof):
            where.append(f"the job index ({f['index_found']} matches for your titles, "
                         f"{f['index_unsupported']} on job sites we can't fill yet)")
        if f["boards"] or f["boards_failed"]:
            where.append(f"{f['boards']} company boards")
        db.event(conn, "search", f"Searched {' and '.join(where)}: {f['hits_initial']} postings, "
                 f"{f['passed_filter']} plausible, {f['jobs_added']} new")
        status = "active" if f["jobs_added"] or db.jobs_by_status(
            conn, "pending", "waiting_for_approval", "approved", limit=1) else "idle_no_jobs_found"
        conn.execute("UPDATE queue SET status=?, updated_at=? WHERE id=1 AND status!='paused'",
                     (status, db.now()))
        conn.commit()
    if db.queue(conn)["status"] == "paused":
        return
    report("scoring", "Scoring pending roles against your profile")
    t = match.run(conn, prof, log=log)
    if t["scored"] or t["errors"]:
        log(f"match: {t}")
    if db.queue(conn)["status"] == "paused":
        return
    reason = t.get("blocked_reason")
    if reason != db.queue(conn).get("status_reason"):
        db.update_queue(conn, status_reason=reason)
    if not reason:
        report("preparing", "Checking approved roles and application requirements")
        apply_stage(conn, prof, report=report)
    if db.queue(conn)["status"] == "paused":
        return
    try:
        from app import mailbox
        report("mailbox", "Checking employer replies and confirmations")
        mailbox.run(conn, log=log)
    except ImportError:
        pass
    except Exception as e:
        log(f"mailbox: {type(e).__name__}: {e}")
        return f"Mailbox unavailable: {type(e).__name__}: {str(e)[:240]}"


def wait_for_next_pass(conn, seconds: int):
    """Sleep until the next pass, waking early when "Run now" is clicked."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if db.queue(conn).get("run_requested_at"):
            log("run requested from the app")
            return
        if _browser.parked:             # record a tab you finished; close Chrome when none wait
            _browser.prune(conn)
            _browser.release()
        time.sleep(min(2, max(0, deadline - time.monotonic())))


class _Quiet:
    def start(self):
        return self

    def update(self, *a, **k):
        pass

    def close(self):
        pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--apply-only", action="store_true", help="skip search and scoring")
    ap.add_argument("--job", help="apply to this approved job id only (implies --once --apply-only)")
    ap.add_argument("--dry-run", action="store_true", help="rehearse this run whatever the queue says")
    ap.add_argument("--every", type=int, default=600, help="seconds between passes")
    ap.add_argument("--runner", help=argparse.SUPPRESS)     # "k/n": a helper started by main
    a = ap.parse_args()
    global RUNNER
    if a.runner:
        k, n = (int(x) for x in a.runner.split("/"))
        RUNNER, db.WORKER = (k, n), f"w{k}"
        a.once = a.apply_only = True
    if a.job:
        a.once = a.apply_only = True
    if a.every < 1:
        ap.error("--every must be at least 1 second")
    conn = db.connect()
    # Helpers don't own the app's worker status; main reports for all.
    reporter = runtime.Reporter(db.DB_PATH) if db.WORKER == "main" else _Quiet()
    try:
        reporter.start()
        n = db.recover_interrupted(conn)
        if n:
            log(f"recovered {n} interrupted application(s)")
        n = release_orphans(conn)
        if n:
            log(f"retired {n} legacy cloud session ledger entries")
        while True:
            try:
                db.update_queue(conn, run_requested_at=None)
                warning = one_pass(conn, report=reporter.update, apply_only=a.apply_only, only=a.job,
                                   dry_run=True if a.dry_run else None)
                q = db.queue(conn)
                reason = q.get("status_reason") or warning
                stage = "paused" if q["status"] == "paused" else "blocked" if reason else "idle"
                reporter.update(stage, reason or ("Queue paused" if stage == "paused" else "Pass complete"),
                                finished=True, next_pass_at=(dt.datetime.now(dt.timezone.utc) +
                                dt.timedelta(seconds=a.every)).isoformat(timespec="seconds"))
            except Exception as e:
                log(f"pass failed: {type(e).__name__}: {e}")
                reporter.update("error", f"{type(e).__name__}: {str(e)[:300]}")
                traceback.print_exc()
            if a.once:
                if _browser.parked:
                    log("waiting for you to finish the tab(s) left open")
                while _browser.parked:
                    time.sleep(5)
                    _browser.prune(conn)
                return
            wait_for_next_pass(conn, a.every)
    finally:
        _browser.close()
        reporter.close()
        conn.close()


if __name__ == "__main__":
    main()
