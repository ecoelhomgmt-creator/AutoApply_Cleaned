"""Create local config without overwriting existing files or contacting services."""
import argparse
import os
from pathlib import Path
import shutil
import sys

ROOT = Path(__file__).resolve().parents[1]


def initialize(root=ROOT):
    pairs = [('profile.example.yaml', 'profile.yaml'),
             ('boards.example.yaml', 'boards.yaml'),
             ('applied_history.example.yaml', 'applied_history.yaml'),
             ('resume/template.example.yaml', 'resume/template.yaml'),
             ('.env.example', '.env')]
    created = []
    for example, local in pairs:
        target = root / local
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            # Exclusive creation prevents overwriting a concurrently created config.
            content = (root / example).read_text(encoding='utf-8')
            try:
                with target.open('x', encoding='utf-8') as stream:
                    stream.write(content)
            except FileExistsError:
                continue
            created.append(local)
    return created


def check():
    sys.path.insert(0, str(ROOT))
    from app import db, llm, profile, resume_template
    applicant = profile.load()
    resume_template.load()
    with db.connect(':memory:') as connection:
        queue = db.queue(connection)
        assert queue['dry_run'] == 1, 'New databases must start in dry-run mode'
    print('Configuration and database schema: OK')
    print('Browser: ' + str(profile.tuning(applicant, 'browser')))
    print('Model harness: ' + llm.backend())
    print('Model availability: ' + (llm.unavailable_reason() or 'executable/key configured; no live request made'))
    print('No worker was started and no external service was contacted.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='validate local configuration without network calls')
    args = parser.parse_args()
    for name in initialize():
        print('Created ' + name)
    if args.check:
        check()
    else:
        print('Edit profile.yaml and .env, then run python scripts/setup.py --check.')
