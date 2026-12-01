# AutoApply

Read README.md and HOW_IT_WORKS.md first.
Keep applicant records, credentials, and generated artifacts out of commits.
Use fictional data in tests. Run the privacy check and relevant tests before publishing.
Do not launch live applications, mail access, or paid model calls as part of tests.

## Local harness workflow

Use `python autoapply.py` commands; a dashboard or web server is not required.
Read `README.md` for setup and queue review commands. Select exactly one local
CLI in `.env`: `AUTOAPPLY_MODEL_BACKEND=codex` or `claude`. Use the current
harness when configuring a new workspace; do not overwrite an existing choice.
All model tasks, including optional checks, use that selection. The browser must
remain local Chrome/Chromium through Playwright; do not add remote browser or
secondary model services. Leave dry-run enabled until the user requests live
submissions. Hand captchas and security challenges to the user in the local tab.
