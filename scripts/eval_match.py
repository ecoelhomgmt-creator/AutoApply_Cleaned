"""Fit-score eval: how often the scorer agrees with the applicant's own job decisions.

  python scripts/eval_match.py build              freeze labeled jobs into evals/match_set.json
  python scripts/eval_match.py stored             grade fit scores already in the DB (no model calls)
  python scripts/eval_match.py run [--limit N] [--yes]
                                                  re-score the set with the current scorer
  python scripts/eval_match.py triage [--yes]     grade the System 1 triage (selected harness): bad jobs it
                                                  would cut vs good jobs it would wrongly cut

Labels: good = jobs the applicant approved or applied to, or that led to an interview;
bad = jobs the applicant rejected. Each case is scored with its own rejection
reason and interview outcome held out of the prompt, so the scorer can't read
the answer. Model rubrics are cached by their inputs: re-running, or changing
the score weights in Settings, only calls the model for cases whose inputs changed.
"""
import argparse
import datetime as dt
import hashlib
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app import db, llm, match, profile as profiles
from app.profile import fact_base, tuning

EVALS = os.path.join(ROOT, "evals")
SET_PATH = os.path.join(EVALS, "match_set.json")
CACHE_PATH = os.path.join(EVALS, "cache", "match_rubrics.json")
TRIAGE_CACHE = os.path.join(EVALS, "cache", "triage_answers.json")
RESULTS = os.path.join(EVALS, "results")


def labeled_cases(conn):
    """Jobs with a clear human verdict and a real posting. A job with both
    verdicts (approved, later turned down) is dropped as ambiguous."""
    good, bad = {}, {}
    for r in conn.execute(
            """SELECT id, CASE WHEN approved_by IS NOT NULL THEN 'approved'
                              ELSE 'applied' END FROM jobs
               WHERE (approved_by IS NOT NULL AND status != 'rejected')
                  OR status = 'applied_manually'"""):
        good[r[0]] = r[1]
    for r in conn.execute("SELECT DISTINCT job_id FROM emails WHERE category='interview'"):
        good[r[0]] = "interview"
    for r in conn.execute("SELECT job_id, label FROM rejections"):
        bad[r[0]] = r[1]
    for r in conn.execute(
            """SELECT id, status_reason FROM jobs
               WHERE status='rejected' AND (approved_by IS NOT NULL OR status_reason LIKE 'you:%')"""):
        bad.setdefault(r[0], (r[1] or "").removeprefix("you:").strip())
    cases = []
    for label, ids in (("good", good), ("bad", bad)):
        for jid, why in ids.items():
            # "Already interviewing there" is about his pipeline, not the job's fit;
            # the prefilter handles it before scoring.
            if jid in good and jid in bad or (label == "bad" and "already" in (why or "").lower()):
                continue
            row = conn.execute(
                """SELECT id, company, title, location, posted_at, description, fit_score
                   FROM jobs WHERE id=?""", (jid,)).fetchone()
            if row and len(row["description"] or "") >= 500:
                cases.append({**dict(row), "label": label, "why": why})
    return sorted(cases, key=lambda c: (c["label"], c["company"] or "", c["title"] or ""))


def metrics(rows, threshold, auto_threshold=None):
    """rows: [{label, score}]. Pass = score >= threshold."""
    rows = [r for r in rows if r.get("score") is not None]
    good = [r["score"] for r in rows if r["label"] == "good"]
    bad = [r["score"] for r in rows if r["label"] == "bad"]
    tp = sum(s >= threshold for s in good)
    fp = sum(s >= threshold for s in bad)
    correct = tp + sum(s < threshold for s in bad)
    # Ranking: the chance a random good job outscores a random bad one (ties count half).
    pairs = [(g > b) + 0.5 * (g == b) for g in good for b in bad]
    out = {"cases": len(rows), "good": len(good), "bad": len(bad), "threshold": threshold,
           "accuracy": round(correct / len(rows), 3) if rows else None,
           "precision": round(tp / (tp + fp), 3) if tp + fp else None,
           "recall": round(tp / len(good), 3) if good else None,
           "ranking_auc": round(sum(pairs) / len(pairs), 3) if pairs else None,
           "mean_good": round(sum(good) / len(good), 1) if good else None,
           "mean_bad": round(sum(bad) / len(bad), 1) if bad else None}
    if auto_threshold is not None:
        auto = [r for r in rows if r["score"] >= auto_threshold]
        out["auto_approve_threshold"] = auto_threshold
        out["auto_approve_precision"] = (round(sum(r["label"] == "good" for r in auto) / len(auto), 3)
                                         if auto else None)
    return out


def misses(rows, threshold):
    return [r for r in rows if r.get("score") is not None
            and (r["score"] >= threshold) != (r["label"] == "good")]


def held_out_context(conn, profile, case):
    """The scorer's usual context, minus anything recorded about this case."""
    rej = [f"{r['type']}: {r['label']}" + (f" ({r['detail']})" if r["detail"] else "")
           for r in conn.execute(
               "SELECT type, label, detail FROM rejections WHERE job_id != ? ORDER BY id DESC LIMIT 30",
               (case["id"],))]
    own = f"{case['title']} at {case['company']}"
    outcomes = {k: [o for o in v if o != own]
                for k, v in match.outcome_examples(conn, profile).items()}
    return rej, outcomes


def cache_key(case, profile, rej, outcomes):
    # Score weights are left out on purpose: they're applied after the model
    # call, so tuning them re-grades cached rubrics without new calls.
    prefs = {k: v for k, v in (profile.get("preferences") or {}).items() if k != "score_weights"}
    blob = json.dumps([match.INSTRUCTIONS, match.SCHEMA, llm.backend(), llm.model_for("match"),
                       fact_base(profile), prefs, tuning(profile, "years_experience"),
                       profile.get("work_authorization"), rej, outcomes,
                       case["title"], case["company"], case["location"], case["description"]],
                      sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def _write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, ensure_ascii=False)


def load_set():
    cases = _read_json(SET_PATH, None)
    if cases is None:
        sys.exit("No eval set yet: run `python scripts/eval_match.py build` first.")
    return cases


def report(rows, q, title):
    m = metrics(rows, q["min_fit_score"], q["auto_approve_min_fit_score"])
    print(f"\n{title}")
    print(f"  cases {m['cases']} ({m['good']} good / {m['bad']} bad), pass = fit >= {m['threshold']}")
    print(f"  accuracy {m['accuracy']}  precision {m['precision']}  recall {m['recall']}  "
          f"ranking AUC {m['ranking_auc']}")
    print(f"  mean fit: good {m['mean_good']}, bad {m['mean_bad']}")
    print(f"  auto-approve (fit >= {m['auto_approve_threshold']}) precision {m['auto_approve_precision']}")
    wrong = misses(rows, q["min_fit_score"])
    if wrong:
        print("  misses:")
        for r in wrong:
            print(f"    {r['label']:4} fit {r['score']:3}  {r['title']} at {r['company']}  ({r['why']})")
    return m, wrong


def cmd_build(conn):
    cases = labeled_cases(conn)
    _write_json(SET_PATH, cases)
    good = sum(c["label"] == "good" for c in cases)
    print(f"Froze {len(cases)} cases ({good} good / {len(cases) - good} bad) into {SET_PATH}")


def cmd_stored(conn):
    rows = [{**c, "score": c["fit_score"]} for c in load_set()]
    report(rows, db.queue(conn), "Stored fit scores (from past scoring runs, mixed scorer versions)")


def cmd_run(conn, limit, yes):
    profile = profiles.load()
    cases = load_set()[:limit] if limit else load_set()
    cache = _read_json(CACHE_PATH, {})
    keyed = []
    for c in cases:
        rej, outcomes = held_out_context(conn, profile, c)
        keyed.append((c, rej, outcomes, cache_key(c, profile, rej, outcomes)))
    todo = [k for k in keyed if k[3] not in cache]
    print(f"{len(cases)} cases, {len(cases) - len(todo)} cached, {len(todo)} need a model call "
          f"(selected harness / {llm.model_for('match') or 'CLI default'}).")
    if todo and not yes:
        print("Add --yes to spend those calls on your model usage.")
        return
    if todo and (reason := llm.unavailable_reason()):
        sys.exit(f"Model unavailable: {reason}")
    for i, (c, rej, outcomes, key) in enumerate(todo, 1):
        try:
            cache[key] = match.score(c, profile, rej, outcomes)
        except llm.LLMUnavailable as e:
            print(f"Stopped: {e}")
            break
        except llm.LLMError as e:
            print(f"  skip {c['company']} / {c['title']}: {e}")
            continue
        _write_json(CACHE_PATH, cache)
        print(f"  [{i}/{len(todo)}] {c['company']} / {c['title']}: fit {cache[key]['fit_score']}")
    rows = [{**c, "score": match.combine(cache[key], profile) if key in cache else None}
            for c, _, _, key in keyed]
    m, wrong = report(rows, db.queue(conn), "Current scorer (held-out context)")
    stamp = dt.datetime.now().strftime("%Y-%m-%d_%H%M")
    _write_json(os.path.join(RESULTS, f"match_{stamp}.json"), {
        "at": db.now(), "backend": llm.backend(), "model": llm.model_for("match"), "metrics": m,
        "cases": [{k: r[k] for k in ("id", "company", "title", "label", "why", "score")} for r in rows]})


def triage_report(rows, min_fits=(1.0, 1.2, 1.3, 1.4, 1.5, 1.6, 1.8), confidence=0.9):
    """rows: [{label, answers}]. Per role-fit cutoff (yes/no checks at
    `confidence`): bad jobs cut, good jobs wrongly cut."""
    from app import system_one
    out = []
    for f in min_fits:
        cut = [r for r in rows if system_one.verdict(r["answers"], confidence, f)]
        out.append({"min_role_fit": f, "bad_cut": sum(r["label"] == "bad" for r in cut),
                    "good_cut": sum(r["label"] == "good" for r in cut),
                    "good_cut_jobs": [f"{r['title']} at {r['company']}" for r in cut if r["label"] == "good"]})
    return out


def cmd_triage(yes):
    from app import system_one
    profile = profiles.load()
    cases = load_set()
    cache = _read_json(TRIAGE_CACHE, {})
    keyed = [(c, hashlib.sha256(json.dumps([system_one.questions(), system_one.state(c, profile)],
                                           sort_keys=True).encode("utf-8")).hexdigest()) for c in cases]
    todo = [k for k in keyed if k[1] not in cache]
    print(f"{len(cases)} cases, {len(todo)} need a selected harness call (uses the selected harness account).")
    if todo and not yes:
        print("Add --yes to make those calls.")
        return
    for c, key in todo:
        try:
            cache[key] = system_one.ask(c, profile)
        except system_one.TriageError as e:
            sys.exit(f"Stopped: {e}")
        _write_json(TRIAGE_CACHE, cache)
    rows = [{**c, "answers": cache[key]} for c, key in keyed if key in cache]
    good, bad = sum(r["label"] == "good" for r in rows), sum(r["label"] == "bad" for r in rows)
    print(f"\nSystem 1 triage on {len(rows)} cases ({good} good / {bad} bad)")
    scores = [((r["answers"].get("role_fit") or {}).get("score"), r["label"]) for r in rows]
    m = metrics([{"label": lab, "score": sc} for sc, lab in scores], 2)
    print(f"  selected harness role fit alone: ranking AUC {m['ranking_auc']}, mean good {m['mean_good']}, mean bad {m['mean_bad']}")
    report = triage_report(rows)
    for r in report:
        print(f"  reject below role fit {r['min_role_fit']:.1f}: cuts {r['bad_cut']}/{bad} bad, "
              f"wrongly cuts {r['good_cut']}/{good} good" +
              (f"  ({'; '.join(r['good_cut_jobs'])})" if r["good_cut_jobs"] else ""))
    stamp = dt.datetime.now().strftime("%Y-%m-%d_%H%M")
    _write_json(os.path.join(RESULTS, f"triage_{stamp}.json"), {"at": db.now(), "report": report})


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["build", "stored", "run", "triage"])
    ap.add_argument("--limit", type=int, help="only the first N cases")
    ap.add_argument("--yes", action="store_true", help="allow model calls for uncached cases")
    args = ap.parse_args()
    conn = db.connect()
    {"build": lambda: cmd_build(conn), "stored": lambda: cmd_stored(conn),
     "run": lambda: cmd_run(conn, args.limit, args.yes), "triage": lambda: cmd_triage(args.yes)}[args.command]()


if __name__ == "__main__":
    main()
