"""Replay saved Workday screens offline (app/replay.py).

  python scripts/replay_pages.py                    # every saved screen
  python scripts/replay_pages.py evals/pages/example.wd5.myworkdayjobs.com
  python scripts/replay_pages.py --model-checks ...          # also let selected harness answer (uses your selected harness login)

By default no employer site or model is contacted. Exit code 1 when a
screen is misread or a form screen yields no fields.
"""
import argparse
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("path", nargs="?", default=os.path.join(ROOT, "evals", "pages"))
    ap.add_argument("--model-checks", action="store_true", help="allow selected harness answers (network call)")
    a = ap.parse_args()
    os.environ["AUTOAPPLY_MODEL_CHECKS"] = "1" if a.model_checks else "0"
    from app import applier, db, profile, replay
    conn = db.connect()
    try:
        results = replay.run(a.path, profile.load(), applier.library(conn))
    finally:
        conn.close()
    if not results:
        print(f"no saved screens under {a.path}")
        return 0
    bad = 0
    for r in results:
        rel = os.path.relpath(r["path"], ROOT)
        print(f"{rel}: {r['state']}, {r.get('fields', 0)} field(s), "
              f"{len(r.get('answered') or {})} answered without the model")
        for label in r.get("model") or []:
            print(f"    needs model or you: {label[:90]}")
        for p in r.get("problems") or []:
            print(f"    PROBLEM: {p}")
        bad += bool(r.get("problems"))
    print(f"{len(results)} screen(s), {bad} with problems")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
