"""Load applied_history.yaml into the database so AutoApply never applies to a
role you already applied to elsewhere, and counts those applications toward
the per-company limit. Safe to rerun: rows are keyed by company + title.

A job already found by AutoApply for the same company and title is marked
applied (by you) instead of getting a separate history row.
"""
import hashlib
import os
import sys

import yaml

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import db, discover  # noqa: E402

HISTORY = os.path.join(db.HOME, "applied_history.yaml")


def run(conn, path: str = HISTORY) -> dict:
    with open(path, encoding="utf-8") as f:
        rows = (yaml.safe_load(f) or {}).get("applications") or []
    tally = {"history": 0, "matched": 0, "skipped": 0}
    for r in rows:
        company, title = str(r["company"]).strip(), str(r.get("title") or "").strip()
        date = str(r.get("date") or "")
        note = f"applied {date} via {r.get('via', 'outside AutoApply')}"
        key = discover.dedup_key(company, title) if title else None
        live = conn.execute(
            "SELECT id, status FROM jobs WHERE dedup_key=? AND ats != 'history'", (key,)).fetchall() if key else []
        for j in live:
            if j["status"] in ("pending", "waiting_for_approval", "approved", "rejected", "expired", "failed"):
                conn.execute("UPDATE jobs SET status='applied_manually', status_reason=?, applied_at=?, "
                             "status_updated_at=? WHERE id=?", (note, date, db.now(), j["id"]))
                db.event(conn, "applied_manually", f"Already applied: {title} at {company} ({note})", j["id"])
                tally["matched"] += 1
        if live:
            continue
        hid = "history:" + hashlib.sha1(f"{company.lower()}|{title.lower()}".encode()).hexdigest()[:16]
        if conn.execute("SELECT 1 FROM jobs WHERE id=?", (hid,)).fetchone():
            tally["skipped"] += 1
            continue
        conn.execute(
            """INSERT INTO jobs (id, ats, url, company, title, location, source, dedup_key,
               discovered_at, status, status_reason, status_updated_at, applied_at)
               VALUES (?, 'history', '', ?, ?, '', 'applied_history.yaml', ?, ?, 'applied_manually', ?, ?, ?)""",
            (hid, company, title or "(role not recorded)", key or f"{company.lower()}|{hid}",
             db.now(), note, db.now(), date))
        tally["history"] += 1
    conn.commit()
    return tally


if __name__ == "__main__":
    print(run(db.connect()))
