"""Download AutoApply and run python autoapply.py for an offline demonstration."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import subprocess
import sys
import venv

ROOT = Path(__file__).resolve().parent
ENV = ROOT / ".venv"
PYTHON = ENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def demo():
    from app import db

    print("Offline demo | fictional jobs | temporary queue")
    with closing(db.connect(":memory:")) as conn:
        for key, company, role, score in [
            ("demo:1", "Example Systems", "Implementation Specialist", 88),
            ("demo:2", "Sample Studio", "Support Associate", 72),
        ]:
            conn.execute(
                "INSERT INTO jobs(id, ats, url, company, title, fit_score, status, discovered_at) "
                "VALUES (?, 'demo', '', ?, ?, ?, 'waiting_for_approval', ?)",
                (key, company, role, score, db.now()))
            print(f"  {key}  {role} at {company}  |  sample fit {score}/100")
        conn.commit()
        db.set_status_if(conn, "demo:1", "approved", "demo review", by="you",
                         expected=("waiting_for_approval",))
        print(f"Reviewed demo:1 -> {db.get_job(conn, 'demo:1')['status']}. Dry run is on.")
    print("To configure your own workspace, run: python autoapply.py setup")


def setup():
    if not PYTHON.is_file():
        venv.create(ENV, with_pip=True)
    for args in (["-m", "pip", "install", "-r", "requirements.txt"],
                 ["-m", "playwright", "install", "chromium"],
                 ["scripts/setup.py", "--check"]):
        subprocess.run([str(PYTHON), *args], cwd=ROOT, check=True)
    print("Edit profile.yaml, resume/template.yaml and boards.yaml, then run: python autoapply.py run")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("demo", help="try the review queue offline with fictional jobs")
    sub.add_parser("setup", help="install dependencies and create local config")
    sub.add_parser("check", help="check configuration and Codex availability")
    run = sub.add_parser("run", help="process one pass using the current queue settings")
    run.add_argument("--watch", action="store_true", help="keep processing until interrupted")
    sub.add_parser("status", help="show the queue and worker status")
    jobs = sub.add_parser("jobs", help="list jobs, optionally filtered by status")
    jobs.add_argument("status", nargs="?")
    for name, help_text in [
        ("job", "inspect a job and its prepared materials"), ("approve", "approve a match"),
        ("reject", "reject a match"), ("checked", "mark prepared materials as reviewed"),
        ("retry", "release a job for another attempt"), ("mark-applied", "record a manual submission"),
    ]:
        action = sub.add_parser(name, help=help_text)
        action.add_argument("id")
        if name == "reject":
            action.add_argument("reason")
    sub.add_parser("questions", help="show unresolved application questions")
    answer = sub.add_parser("answer", help="save an answer for an unresolved question")
    answer.add_argument("id", type=int)
    answer.add_argument("text")
    mode = sub.add_parser("mode", help="choose rehearsal or real submission")
    mode.add_argument("value", choices=["dry-run", "live"])
    for name in ("pause", "resume"):
        sub.add_parser(name, help=f"{name} the queue")
    args = parser.parse_args()
    if args.command == "setup":
        setup()
        return 0
    if PYTHON.is_file() and Path(sys.prefix).resolve() != ENV.resolve():
        return subprocess.call([str(PYTHON), str(Path(__file__).resolve()), *sys.argv[1:]], cwd=ROOT)
    if args.command in (None, "demo"):
        demo()
        return 0
    if not (ROOT / "profile.yaml").is_file() and not os.environ.get("AUTOAPPLY_PROFILE"):
        parser.exit(2, "Initialize this workspace first: python autoapply.py setup\n")
    if args.command == "check":
        from scripts.setup import check
        check()
        return 0
    if args.command == "run":
        from app import discover, llm, profile
        prefs = profile.load()["preferences"]
        if "index" not in prefs.get("sources", []) and not discover.load_boards():
            parser.exit(2, "Add a company board to boards.yaml or enable index in profile.yaml.\n")
        if llm.unavailable_reason():
            parser.exit(2, llm.unavailable_reason() + "\n")
        flags = [] if args.watch else ["--once"]
        return subprocess.call([sys.executable, str(ROOT / "worker.py"), *flags], cwd=ROOT)

    from app import db
    from fastapi import HTTPException
    import server
    with closing(db.connect()) as conn:
        token = server._request_connection.set(conn)
        try:
            if args.command == "job":
                result = server.job_detail(args.id)
                result["job"].pop("account", None)
            elif args.command == "jobs":
                result = server.list_jobs(status=args.status)
            elif args.command == "reject":
                result = server.reject(args.id, server.Reject(label=args.reason))
            elif args.command == "answer":
                result = server.answer_question(args.id, server.QAnswer(answer=args.text))
            elif args.command == "mode":
                result = server.patch_queue(server.QueuePatch(dry_run=args.value == "dry-run"))
            elif args.command in ("pause", "resume"):
                result = server.patch_queue(server.QueuePatch(paused=args.command == "pause"))
            elif args.command == "questions":
                result = server.get_questions()
            elif args.command == "status":
                result = server.get_queue()
            else:
                actions = {"approve": server.approve, "checked": server.materials_ok,
                           "retry": server.retry, "mark-applied": server.mark_applied}
                result = actions[args.command](args.id)
        except HTTPException as exc:
            parser.exit(1, f"{exc.detail}\n")
        finally:
            server._request_connection.reset(token)
    print(json.dumps(result, indent=2, default=str))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except subprocess.CalledProcessError as exc:
        sys.exit(exc.returncode)
