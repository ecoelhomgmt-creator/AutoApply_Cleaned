"""Check source files for private artifacts and credential patterns.

Print paths and finding categories only; never print secret values.
Use --all-files to include ignored files before sharing a folder or archive.
Without Git metadata, the entire folder is checked automatically.
This is a guardrail, not a guarantee that arbitrary PII can be detected.
"""
import argparse
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
PRIVATE_PARTS = {'.run', '.browser-profile', 'backups', 'people', 'materials',
                 'screenshots', 'output', '.aws', '.claude', '.codex', '.agents',
                 '__pycache__', '.venv', 'venv', 'node_modules', '_recycle'}
PRIVATE_NAMES = {'profile.yaml', 'boards.yaml', 'applied_history.yaml', '.data-dir', 'config.yaml', 'template.yaml'}
PATTERNS = {
    'private key': re.compile(r'-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----'),
    'provider token': re.compile(r'\b(?:sk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{30,}|AKIA[A-Z0-9]{16}|bb_live_[A-Za-z0-9_-]{12,})\b'),
    'JWT': re.compile(r'\beyJ[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{15,}\b'),
    'machine user path': re.compile(r'(?i)[A-Z]:[\\/]+Users[\\/]+(?!Public\b|Default\b)[^\\/\s"\']+'),
    'Unix user path': re.compile(r'/(?:Users|home)/[A-Za-z0-9_.-]+/'),
    'personal mailbox': re.compile(r'(?i)\b[A-Z0-9._%+-]+@(?:gmail|googlemail|outlook|hotmail|live|yahoo|icloud|protonmail|proton|aol)\.(?:com|me)\b'),
    'personal social profile': re.compile(r'(?i)(?:https?://)?(?:www\.)?linkedin\.com/in/[A-Za-z0-9_%][A-Za-z0-9_%.-]*'),
    'credential assignment': re.compile(r'''(?im)^[ \t]*(?:export[ \t]+)?["']?(?:[\w-]*(?:API_KEY|APP_PASSWORD|SECRET_KEY|ACCESS_TOKEN|SMTP_PASS))["']?[ \t]*[:=][ \t]*["']?([A-Za-z0-9_+/=-]{16,})'''),
}


def findings(name, text):
    name = name.replace('\\', '/')
    p = Path(name)
    issues = []
    if (PRIVATE_PARTS.intersection(p.parts) or p.name in PRIVATE_NAMES
            or any(part.startswith('.browser-profile') for part in p.parts)):
        issues.append('private runtime file')
    if p.name.startswith('.env') and p.name != '.env.example':
        issues.append('local environment file')
    if p.suffix.lower() in {'.db', '.sqlite', '.sqlite3', '.pdf', '.docx', '.pptx', '.png', '.jpeg', '.jpg', '.pem', '.key', '.pyc', '.pyo', '.log', '.bak', '.eml', '.mbox'}:
        issues.append('private or opaque artifact')
    if p.name.startswith(('credentials', 'token')) and p.suffix.lower() == '.json':
        issues.append('credential file')
    if name.startswith('docs/interview-prep/') and p.name not in {'README.md', 'template.md'}:
        issues.append('private interview notes')
    if name.startswith(('evals/pages/', 'evals/cache/', 'evals/results/')):
        issues.append('captured private run data')
    if p.suffix.lower() == '.zip' and name != 'data/US.zip':
        issues.append('unreviewed archive')
    for category, pattern in PATTERNS.items():
        if pattern.search(text):
            issues.append(category)
    return issues


def folder_files(root):
    # Never follow links outside the copy being reviewed; report them instead.
    for directory, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = [d for d in dirs if d != '.git']
        for name in dirs[:]:
            path = Path(directory, name)
            if path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction()):
                dirs.remove(name)
                yield path.relative_to(root).as_posix()
        for name in files:
            if name != '.git':
                yield Path(directory, name).relative_to(root).as_posix()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--all-files', action='store_true', help='also inspect ignored files before sharing the folder')
    args = parser.parse_args(argv)
    try:
        result = subprocess.run(['git', 'rev-parse', '--show-toplevel'], cwd=ROOT,
                                capture_output=True, text=True)
        has_git = result.returncode == 0 and Path(result.stdout.strip()).resolve() == ROOT
    except FileNotFoundError:
        has_git = False
    cached = set()
    if has_git:
        cached = set(filter(None, subprocess.check_output(['git', 'ls-files', '-z'], cwd=ROOT).decode().split('\0')))
    if args.all_files or not has_git:
        names = set(folder_files(ROOT)) | cached
        scope = 'folder and indexed' if has_git else 'folder'
    else:
        names = subprocess.check_output(['git', 'ls-files', '--cached', '--others', '--exclude-standard', '-z'], cwd=ROOT).decode().split('\0')
        scope = 'publishable'
    failed = False
    count = 0
    for name in sorted(set(filter(None, names))):
        p = ROOT / name
        if p.is_symlink() or (hasattr(p, 'is_junction') and p.is_junction()):
            failed = True
            count += 1
            print(name + ': unreviewed filesystem link')
            continue
        # Indexed files are read from the index, so staged secrets cannot hide
        # behind a sanitized working copy. Scan the working copy as well.
        texts = []
        if name in cached:
            indexed = subprocess.run(['git', 'show', ':' + name], cwd=ROOT, capture_output=True)
            if indexed.returncode == 0:
                texts.append(indexed.stdout.decode('utf-8', errors='replace'))
        if p.is_file():
            texts.append(p.read_bytes().decode('utf-8', errors='replace'))
        if name == 'data/US.zip':
            texts = ['']  # Known GeoNames postal dataset, attributed in data/README.md.
        issues = sorted({issue for t in texts for issue in findings(name, t)})
        count += 1
        if issues:
            failed = True
            print(name + ': ' + ', '.join(issues))
    print(f'Checked {count} {scope} files: ' + ('FAIL' if failed else 'PASS'))
    return int(failed)


if __name__ == '__main__':
    sys.exit(main())
