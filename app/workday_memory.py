"""
Workday questions remembered per site. A company's Workday asks the same
questions on every application, but they only show up page by page while a
(billed) browser walks the wizard, and each page waited on the writing model.
Questions seen are stored here with how many applications showed them; on
the next application to that site, the ones every past application showed
are answered before the browser opens. Follow-ups that only some showed
("If yes, explain") stay live, so no model call is spent on a question this
application may never show. The wizard asks the model only about those and
questions it has never seen.
"""
import json
import re
from dataclasses import asdict, replace
from typing import Callable, Dict, List

from . import db
from .ats.base import Field, FormSchema, Option
from .planner import Answer, Plan

SCHEMA = """
CREATE TABLE IF NOT EXISTS workday_questions (
  host     TEXT NOT NULL,
  key      TEXT NOT NULL,
  field    TEXT NOT NULL,           -- the Field as JSON (id = key)
  seen_at  TEXT NOT NULL,
  seen     INTEGER NOT NULL DEFAULT 1,   -- applications that showed it
  PRIMARY KEY (host, key)
);
CREATE TABLE IF NOT EXISTS workday_sites (
  host          TEXT PRIMARY KEY,
  applications  INTEGER NOT NULL DEFAULT 0   -- applications that reached a question
);
"""


def key(f: Field) -> str:
    """Same question = same label, type and choices; Workday's field ids change per visit."""
    label = re.sub(r"\s+", " ", f.label).strip().lower()
    opts = "|".join(sorted(o.label.strip().lower() for o in f.options))
    return f"{f.type}::{label}::{opts}"


def _ensure(conn) -> None:
    conn.executescript(SCHEMA)
    if "seen" not in {r[1] for r in conn.execute("PRAGMA table_info(workday_questions)")}:
        conn.execute("ALTER TABLE workday_questions ADD COLUMN seen INTEGER NOT NULL DEFAULT 1")


def started(conn, host: str) -> None:
    """One more application reached this site's questions."""
    _ensure(conn)
    conn.execute("INSERT INTO workday_sites (host, applications) VALUES (?, 1) "
                 "ON CONFLICT(host) DO UPDATE SET applications=applications+1", (host,))
    conn.commit()


def remember(conn, host: str, fields: List[Field], counted: set = None) -> None:
    """Store questions shown; `counted` (keys already counted for this
    application) keeps a page planned twice from counting twice."""
    _ensure(conn)
    counted = set() if counted is None else counted
    for f in fields:
        if f.type == "file":
            continue
        k = key(f)
        new = k not in counted
        counted.add(k)
        conn.execute("INSERT INTO workday_questions (host, key, field, seen_at, seen) VALUES (?,?,?,?,1) "
                     "ON CONFLICT(host, key) DO UPDATE SET seen_at=excluded.seen_at, seen=seen+?",
                     (host, k, json.dumps(asdict(replace(f, id=k))), db.now(), int(new)))
    conn.commit()


def known(conn, host: str, always: bool = False) -> List[Field]:
    """Questions this site has shown; `always`: only those every application showed."""
    _ensure(conn)
    out = []
    sql = "SELECT field FROM workday_questions WHERE host=?"
    if always:
        sql += (" AND seen >= COALESCE((SELECT applications FROM workday_sites WHERE host=?),"
                " (SELECT MAX(seen) FROM workday_questions WHERE host=?))")
    for (raw,) in conn.execute(sql + " ORDER BY seen_at", (host, host, host) if always else (host,)):
        d = json.loads(raw)
        d["options"] = [Option(**o) for o in d.get("options") or []]
        out.append(Field(**d))
    return out


def preplan(conn, host: str, schema: FormSchema, plan_page: Callable[[FormSchema], Plan]) -> Dict[str, Answer]:
    """Answers for the questions every past application to this site showed,
    keyed by question key; questions it can't answer are left for the live
    run to raise."""
    fields = known(conn, host, always=True)
    if not fields:
        return {}
    ahead = FormSchema(ats="workday", url=schema.url, apply_url=schema.apply_url, live=True,
                       title=schema.title, company=schema.company, location=schema.location,
                       description_html=schema.description_html, fields=fields)
    pl = plan_page(ahead)
    bad = {f.id for f in pl.flagged}
    return {a.question_id: a for a in pl.answers if a.question_id not in bad and a.value not in (None, "", [])}


def planner(conn, host: str, pre: Dict[str, Answer],
            plan_page: Callable[[FormSchema], Plan]) -> Callable[[FormSchema], Plan]:
    """plan_page for the live wizard: pre-planned answers first, the model only
    for questions not answered ahead; every question seen is remembered."""
    counted: set = set()
    begun = [False]

    def plan(page_schema: FormSchema) -> Plan:
        if not begun[0] and page_schema.fields:
            started(conn, host)
            begun[0] = True
        remember(conn, host, page_schema.fields, counted)
        ready, rest = [], []
        for f in page_schema.fields:
            a = pre.get(key(f))
            if a is not None:
                ready.append(replace(a, question_id=f.id, question_text=f.label))
            else:
                rest.append(f)
        live = plan_page(replace(page_schema, fields=rest)) if rest else Plan()
        return replace(live, answers=ready + live.answers)
    return plan
