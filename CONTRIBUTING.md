# Contributing

Thanks for helping improve AutoApply. Read [README.md](README.md) and
[HOW_IT_WORKS.md](HOW_IT_WORKS.md) first; they describe the pipeline and where
each piece lives.

## Development setup

```sh
python autoapply.py setup   # creates .venv, installs dependencies and Chromium
python autoapply.py demo    # offline smoke test with fictional records
```

## Before you open a pull request

Run the same checks CI runs:

```sh
python -B scripts/check_public.py
python -B -m unittest discover -s tests -q
python autoapply.py demo
```

## Ground rules

- **No personal data in commits.** Applicant records, credentials, resumes,
  screenshots, captured pages, and browser profiles stay in ignored local
  files. `scripts/check_public.py` is a guardrail, not a guarantee, so review
  your diff as well.
- **Fictional data in tests.** Use invented names, employers, and contact
  details, and mock model calls.
- **Tests stay offline.** They must not launch live applications, read mail,
  or make paid model requests.
- **One model harness, local browser.** Model work goes through the selected
  Codex CLI or Claude Code harness, and browser automation stays in local
  Chrome/Chromium through Playwright. Do not add remote browsers, hosted
  captcha solvers, or secondary model services.
- **Dry run is the default.** New queues must start in dry-run mode, and a
  job without proof of submission must never be treated as certainly failed.

## Adding an ATS

ATS adapters live in `app/ats/` and share the interface in `app/ats/base.py`.
Add a test module under `tests/` that exercises the adapter against a local,
sanitized page or fixture rather than a live employer site.
