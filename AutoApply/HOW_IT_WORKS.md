# How AutoApply works

AutoApply runs as local Python processes controlled by a terminal or coding
harness. `autoapply.py` exposes queue review and worker commands. A web server
and dashboard are not required.

| Stage | Implementation | Behavior |
|---|---|---|
| Discover | `app/discover.py`, `app/index_search.py` | Read configured ATS boards and optional job index; filter closed or unsuitable roles. |
| Match | `app/match.py` | Apply rules, then ask the selected harness for a validated fit assessment. Optional typed triage uses the same harness. |
| Review | `autoapply.py`, `app/db.py` | Hold matches for review according to the queue's approval mode. |
| Prepare | `app/materials.py`, `app/resume_template.py` | Generate factual resumes and cover letters from supplied applicant facts. |
| Plan | `app/planner.py` | Answer from profile, EEO preferences, rules, saved answers, then the selected harness. Unknown required facts wait for the user. |
| Apply | `worker.py`, `app/executor.py`, `app/workday_flow.py` | Fill forms with local Playwright Chrome/Chromium, observe confirmation, save proof. Dry runs stop before submission. |
| Mailbox (optional) | `app/mailbox.py` | Read replies through IMAP only when credentials are configured. |

## One model harness

`AUTOAPPLY_MODEL_BACKEND=codex` (default) or `claude` selects the CLI used for
all model work. No direct provider API client or secondary model service is
used. Optional checks are enabled with `AUTOAPPLY_MODEL_CHECKS=1`, with individual
features controlled by `preferences.harness_features`, `harness_confidence`,
and `harness_rescue_min_fit`. Set `triage_model: harness` to enable early triage.
Uncertain or failed optional checks fall back to normal rules/scoring.

Each model task runs in a temporary working directory, receiving only the supplied
prompt and optional screenshot. Claude tool access and MCP connections are disabled;
Codex uses its read-only sandbox. JSON replies are schema-validated before use.
CLI login, quota, and model availability errors pause work without switching providers.
Your harness still contacts its model service; local execution does not mean offline AI.

## Local browser and handoffs

The worker opens installed Chrome, falling back to Playwright Chromium. Browser
state stays in a dedicated local profile; extra worker processes have separate
profiles to avoid profile locking. Each job gets a free tab. Tabs waiting for a
person remain open while later jobs use other tabs. Confirmations observed in
parked tabs update the job record. Captchas and verification steps need the user;
there is no cloud transport, cloud proxy, or hosted captcha solver.
Old cloud browser preferences cannot activate remote browsing. Historical cloud
session ledger rows are retained for database compatibility and retired locally
without calling the former provider.

## Queue and data

Jobs move from `pending` through review and approval to `applying`, then `applied`,
`failed`, or `unconfirmed`. A job without proof of submission is never automatically
retried as though it certainly failed. Holds identify questions, material review,
person steps, and completed rehearsals.

`profile.yaml` and `resume/template.yaml` contain applicant facts. `boards.yaml`
contains target boards. SQLite stores queue state, saved answers, and outcomes.
`materials/` and `screenshots/` contain generated private artifacts. By default
the database and browser profile live in the workspace; `.data-dir` or
`AUTOAPPLY_LOCAL` can relocate them. `AUTOAPPLY_HOME` selects another person's
workspace. None of these private runtime files belong in commits.

## Test without a live application

`python autoapply.py demo` uses fictional jobs and an in-memory queue.
`python -B -m unittest discover -s tests -q` checks mocked flows and local pages.
`python scripts/replay_pages.py` replays saved sanitized pages in local Chromium.
Tests must not contact employers, read mail, or call real models.
