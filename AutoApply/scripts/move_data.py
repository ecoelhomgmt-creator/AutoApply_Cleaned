r"""Move the live database and the browser profile out of the synced folder.

    python scripts/move_data.py                 # to %LOCALAPPDATA%\AutoApply
    python scripts/move_data.py --to D:\somewhere

Stop AutoApply first. The database is copied with SQLite's backup (safe with
its -wal file), checked, and only then is HOME/.data-dir written; the old
files go to _recycle/data-move-<date>/, so undoing it is: delete .data-dir and
move them back.
"""
import argparse
import datetime as dt
import json
import os
import shutil
import sqlite3
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import db  # noqa: E402


def running() -> list:
    """Pids from .run/*.pid that are still alive."""
    alive = []
    run = os.path.join(db.HOME, ".run")
    for name in ("server.pid", "worker.pid"):
        try:
            pid = json.load(open(os.path.join(run, name), encoding="utf-8-sig"))["processId"]
        except (OSError, ValueError, KeyError):
            continue
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                             capture_output=True, text=True).stdout
        if f'"{pid}"' in out and "python" in out.lower():
            alive.append(f"{name[:-4]} (pid {pid})")
    return alive


def counts(path: str) -> dict:
    c = sqlite3.connect(path)
    try:
        ok = c.execute("PRAGMA integrity_check").fetchone()[0]
        if ok != "ok":
            raise SystemExit(f"integrity check failed for {path}: {ok}")
        tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        return {t: c.execute(f"SELECT COUNT(*) FROM [{t}]").fetchone()[0] for t in tables}
    finally:
        c.close()


def move(target: str) -> dict:
    target = os.path.abspath(target)
    if os.path.normcase(target) == os.path.normcase(db.LOCAL):
        raise SystemExit(f"data is already in {target}")
    alive = running()
    if alive:
        raise SystemExit("stop AutoApply first: " + ", ".join(alive))
    old_db, new_db = db.DB_PATH, os.path.join(target, "autoapply.db")
    old_profile, new_profile = os.path.join(db.LOCAL, ".browser-profile"), os.path.join(target, ".browser-profile")
    if os.path.exists(new_db) or os.path.exists(new_profile):
        raise SystemExit(f"{target} already holds AutoApply data")
    os.makedirs(target, exist_ok=True)
    src, out = sqlite3.connect(old_db), sqlite3.connect(new_db)
    try:
        src.backup(out)
    finally:
        out.close()
        src.close()
    before, after = counts(old_db), counts(new_db)
    if before != after:
        os.remove(new_db)
        raise SystemExit("copy does not match the original; nothing changed")
    c = sqlite3.connect(new_db)
    c.execute("PRAGMA journal_mode=WAL")
    c.close()
    if os.path.isdir(old_profile):
        shutil.move(old_profile, new_profile)
    with open(os.path.join(db.HOME, ".data-dir"), "w", encoding="utf-8") as f:
        f.write(target)
    parked = os.path.join(db.HOME, "_recycle", "data-move-" + dt.date.today().isoformat())
    os.makedirs(parked, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(old_db + suffix):
            shutil.move(old_db + suffix, os.path.join(parked, os.path.basename(old_db) + suffix))
    return {"database": new_db, "browser_profile": new_profile if os.path.isdir(new_profile) else None,
            "old_files": parked, "jobs": after.get("jobs")}


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    default = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "AutoApply", db.PERSON)
    ap.add_argument("--to", default=default.rstrip(r"\/"))
    print(json.dumps(move(ap.parse_args().to), indent=1))
