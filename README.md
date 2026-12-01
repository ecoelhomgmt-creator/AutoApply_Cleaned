# AutoApply

A local job application workspace driven from Codex CLI or Claude Code.
It discovers jobs, scores fit, prepares factual resumes and cover letters,
fills employer forms in local Chrome/Chromium, and tracks outcomes in SQLite.
No dashboard, cloud browser, TypeSafe/Jev account, or direct model API key is required.

The program and browser run on your machine. Job discovery and employer forms
require internet access. Model prompts (including supplied applicant facts and,
for vision tasks, screenshots) go through your selected harness to its model
service under that harness's account, limits, and billing. This is not offline inference.

## Background

The original version of AutoApply ran its browser sessions on Browserbase and
used Jev's API as a fast "first brain" for classifying and sorting before the
main model did the heavier work. This version replaces both with a fully local
setup, so people who don't have those services can still use the tool: the
browser is local Chrome/Chromium through Playwright, and the first-pass checks
run through the same Codex CLI or Claude Code harness as everything else
(`app/system_one.py`). Some names left over from the original, such as the
`browserbase_sessions` table, are kept only so older databases keep working.

## What to expect

This is not a plug-and-play tool. Getting it running on your own machine will
most likely take some configuration and fiddling. It also gets better with use:
give it about a week of adding your own personal information, answering the
questions it holds for you, and building up a database of the companies you
have applied to. Early runs will stop to ask more often and fit less well.
It is about giving it time.

## Setup

Requires Python 3.10+, Git, and either an authenticated Codex CLI or Claude Code.
Use a current CLI version supporting structured output. From the repository root:

```sh
python autoapply.py setup
```

This creates `.venv`, installs dependencies and Playwright Chromium, and creates
ignored local configuration from fictional samples. It does not start a worker,
contact employers, or make model calls. For Linux browser system dependencies,
use `.venv/bin/python -m playwright install --with-deps chromium` if needed.

Edit `profile.yaml`, `resume/template.yaml`, and `boards.yaml` with your own
facts and target company boards. Keep these files private. Select one harness
in `.env`:

| Harness | Setting | Login |
|---|---|---|
| Codex CLI | `AUTOAPPLY_MODEL_BACKEND=codex` | Authenticate `codex` with your account |
| Claude Code | `AUTOAPPLY_MODEL_BACKEND=claude` | Authenticate `claude` with your account |

The selection applies to scoring, writing, answer planning, triage, and optional
checks. There is no automatic fallback to a second harness or direct API.
Optional model and executable overrides are listed in `.env.example`.
Process environment variables override `.env`. Leave model overrides blank to
use the chosen CLI's default; clear old model overrides when switching providers.

## Use from your harness

Open this folder in Codex or Claude Code and ask it to configure and run AutoApply.
The same commands also work in a terminal:

```sh
python autoapply.py demo
python autoapply.py check
python autoapply.py run
python autoapply.py status
python autoapply.py jobs
python autoapply.py questions
```

`demo` is offline and uses fictional records. `run` processes one pass;
`run --watch` continues until interrupted. New queues start in dry-run mode.
Local browser automation uses Playwright with a private Chrome profile and falls
back to installed Playwright Chromium. No browser MCP extension is required in
either harness. Additional worker processes use separate local profiles.

Review and manage applications without a dashboard:

```sh
python autoapply.py job JOB_ID
python autoapply.py approve JOB_ID
python autoapply.py checked JOB_ID
python autoapply.py answer QUESTION_ID "Your factual answer"
python autoapply.py retry JOB_ID
```

`python autoapply.py mode live` enables real submission; `mode dry-run` restores
rehearsals. Review your configuration and materials before enabling submissions.
Captcha and security challenges need your attention in the local browser;
there is no paid captcha solving or cloud-browser retry. Employer forms change,
so verify each ATS flow before unattended use.

## Optional integrations

Company board discovery uses `boards.yaml`. To use the optional job index,
add `index` to `preferences.sources` (`JDL_API_KEY` is optional).
Read-only Gmail integration requires explicit local credentials (`GMAIL_USER`
and `GMAIL_APP_PASSWORD`). Leave these blank to avoid mailbox access.
All application records, credentials, resumes, screenshots, and browser profiles
stay in ignored local files; keep them out of commits.

## Verification

With dependencies and Playwright Chromium installed:

```sh
python -B -m unittest discover -s tests -q
python -B scripts/check_public.py
```

Tests use fictional inputs and mocked model calls; they must not launch live
applications, access mail, or make paid model requests. The privacy check scans
publishable source without requiring Git. `--all-files` additionally checks ignored
local files and caches. Start a new Git history when publishing a sanitized copy.

## Project map

| Path | Responsibility |
|---|---|
| `autoapply.py` | Setup, demo, pipeline, review, and queue CLI |
| `worker.py` | Discovery, scoring, preparation, local application loop |
| `app/llm.py` | Selected CLI harness and structured reply validation |
| `app/system_one.py` | Optional typed checks through that same harness |
| `app/ats/`, `app/executor.py`, `app/workday_flow.py` | ATS schemas and local form filling |
| `server.py` | Local API functions shared by the CLI; no server needed |
| `scripts/`, `tests/` | Setup, privacy checks, replay, and regression tests |
| `data/` | Offline U.S. postal-code centroids for commute estimates ([attribution](data/README.md)) |
| `docs/` | Interview preparation template; personal notes stay ignored |
| `*.example.yaml`, `.env.example` | Fictional configuration templates |
| `.github/` | CI workflow and pull request template |

See [HOW_IT_WORKS.md](HOW_IT_WORKS.md) for the pipeline and storage behavior.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for the development setup, the checks to
run before a pull request, and the privacy rules for commits and tests.

## License

Released under the [MIT License](LICENSE). The bundled postal-code data in
`data/US.zip` comes from GeoNames under CC BY 4.0; see
[data/README.md](data/README.md).
