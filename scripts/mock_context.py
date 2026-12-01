"""Context for a mock interview: the job, its emails, what was submitted, and prep files.

    python scripts/mock_context.py               # companies with interview emails
    python scripts/mock_context.py "sample"      # everything for one company
"""
import json
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PREP = ROOT / "docs" / "interview-prep"
DESCRIPTION_CHARS = 6000


def slug(text):
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")


def interviews(db):
    rows = db.execute(
        "SELECT j.company, j.title, MAX(e.received_at), COUNT(*) FROM emails e"
        " JOIN jobs j ON j.id = e.job_id WHERE e.category = 'interview'"
        " GROUP BY j.id ORDER BY MAX(e.received_at) DESC").fetchall()
    rejected = {r[0] for r in db.execute(
        "SELECT DISTINCT job_id FROM emails WHERE category = 'rejection'")}
    print("Companies with interview emails (latest first):")
    for company, title, last, n in rows:
        job = db.execute("SELECT id FROM jobs WHERE company = ? AND title = ?",
                         (company, title)).fetchone()
        flag = " [rejection email]" if job and job[0] in rejected else ""
        folder = PREP / "mocks" / slug(company)
        mocks = " [mock folder]" if folder.exists() else ""
        print(f"- {company} | {title} | last {last[:10]} | {n} emails{flag}{mocks}")


def company(db, name):
    jobs = db.execute(
        "SELECT id, company, title, location, status, applied_at, url, description,"
        " key_matches, key_gaps, fit_score FROM jobs WHERE company LIKE ?"
        " ORDER BY applied_at DESC", (f"%{name}%",)).fetchall()
    if not jobs:
        print(f"No jobs match {name!r}.")
    for (jid, co, title, loc, status, applied, url, desc,
         matches, gaps, fit) in jobs:
        print(f"## {co} | {title}\n")
        print(f"id {jid} · {status} · applied {(applied or '')[:10]} · "
              f"fit {fit} · {loc}\n{url}\n")
        if matches:
            print("Key matches:", "; ".join(json.loads(matches)))
        if gaps:
            print("Key gaps:", "; ".join(json.loads(gaps)))
        emails = db.execute(
            "SELECT received_at, category, from_name, subject, snippet FROM emails"
            " WHERE job_id = ? ORDER BY received_at", (jid,)).fetchall()
        if emails:
            print("\nEmails:")
            for at, cat, sender, subject, snippet in emails:
                subject = " ".join((subject or "").split())
                print(f"- {at[:16]} {cat} | {sender} | {subject}")
                if snippet:
                    print(f"  {' '.join(snippet.split())[:300]}")
        sub = db.execute(
            "SELECT cover_letter, answers FROM submissions WHERE job_id = ?",
            (jid,)).fetchone()
        if sub and sub[0]:
            print(f"\nCover letter sent:\n{sub[0]}")
        if sub and sub[1]:
            print("\nForm answers sent:")
            for a in json.loads(sub[1]):
                print(f"- {a.get('question_text')}: {a.get('answer_text')}")
        if desc:
            print(f"\nPosting:\n{desc[:DESCRIPTION_CHARS]}")
        print()

    key = slug(name)
    files = sorted(p for p in PREP.rglob("*.md") if key in slug(str(p.relative_to(PREP))))
    pdfs = sorted(p for p in (ROOT / "output").rglob("*.pdf")
                  if key.replace("-", "") in slug(p.name).replace("-", ""))
    print("Prep files:")
    for p in files + pdfs:
        print(f"- {p.relative_to(ROOT).as_posix()}")


def main():
    sys.path.insert(0, str(ROOT))
    from app.db import DB_PATH
    db = sqlite3.connect(DB_PATH)
    if len(sys.argv) > 1:
        company(db, " ".join(sys.argv[1:]))
    else:
        interviews(db)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
