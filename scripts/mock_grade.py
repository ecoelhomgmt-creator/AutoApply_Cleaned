"""Score mock-interview answers with selected harness on a fixed rubric (specific example,
result, answers the question, concise), 0-1 each.

    python scripts/mock_grade.py --question "Tell me about..." --answer "At Example Systems I..."
    python scripts/mock_grade.py --file answers.json     # [{"question": ..., "answer": ...}, ...]
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import system_one  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--question")
    ap.add_argument("--answer")
    ap.add_argument("--file")
    args = ap.parse_args()
    if args.file:
        with open(args.file, encoding="utf-8") as f:
            pairs = json.load(f)
    elif args.question and args.answer:
        pairs = [{"question": args.question, "answer": args.answer}]
    else:
        sys.exit("Give --question and --answer, or --file")
    out = []
    for p in pairs:
        try:
            scores = system_one.grade_answer(p["question"], p["answer"])
        except system_one.TriageError as e:
            sys.exit(f"selected harness unavailable: {e}")
        vals = [v for v in scores.values() if v is not None]
        out.append({"question": p["question"][:120], **scores,
                    "average": round(sum(vals) / len(vals), 2) if vals else None})
    print(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()
