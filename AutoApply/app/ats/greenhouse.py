"""
Greenhouse. The public Job Board API returns the complete application form
when asked with ?questions=true - standard fields, custom questions with their
options, location questions, and the EEO block - and a 404 once the posting
closes, which doubles as the liveness check.

URLs seen in the wild:
  boards.greenhouse.io/{board}/jobs/{id}
  job-boards.greenhouse.io/{board}/jobs/{id}
  https://company.com/careers/...?gh_jid={id}   (embedded; board token unknown)
"""
import re
from typing import Optional, Tuple

import requests

from .base import Closed, Field, FormSchema, Option, Unsupported

API = "https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{id}"

_TYPE = {
    "input_text": "text",
    "textarea": "textarea",
    "input_file": "file",
    "multi_value_single_select": "select",
    "multi_value_multi_select": "multiselect",
    "input_hidden": None,          # never ours to fill
}

_SYSTEM = {"first_name": "first_name", "last_name": "last_name",
           "email": "email", "phone": "phone", "resume": "resume",
           "cover_letter": "cover_letter"}


def parse_url(url: str) -> Tuple[Optional[str], Optional[str]]:
    """(board_token, job_id). Board is None for embedded careers pages."""
    m = re.search(r"greenhouse\.io/(?:embed/job_app\?for=)?([\w-]+)/jobs/(\d+)", url)
    if m:
        return m.group(1), m.group(2)
    m = re.search(r"[?&]gh_jid=(\d+)", url)
    if m:
        b = re.search(r"[?&]for=([\w-]+)", url)
        return (b.group(1) if b else None), m.group(1)
    return None, None


def _kind(name: str, label: str) -> str:
    if name in _SYSTEM:
        return _SYSTEM[name]
    # Greenhouse offers "paste instead" textareas beside the resume and cover
    # letter uploads. They are alternatives to the file, never both.
    if name == "resume_text":
        return "resume_text"
    if name == "cover_letter_text":
        return "cover_letter_text"
    l = label.lower()
    if "linkedin" in l:
        return "linkedin"
    if "github" in l:
        return "github"
    if re.search(r"\b(website|portfolio)\b", l):
        return "website"
    return "custom"


_BOARDS = {}      # careers-page host -> board token, found once per run

EMBED = "https://boards.greenhouse.io/embed/job_app?token={id}"


def board_from_embed(job_id: str, timeout: int = 15) -> Tuple[Optional[str], bool]:
    """(board, gone). Greenhouse's embed form, asked with the job id alone,
    redirects to ...?for={board}&token={id}; a 404 means no live posting."""
    try:
        r = requests.get(EMBED.format(id=job_id), timeout=timeout,
                         headers={"User-Agent": "Mozilla/5.0"}, allow_redirects=True)
    except requests.RequestException:
        return None, False
    if r.status_code == 404:
        return None, True
    m = re.search(r"[?&]for=([\w-]+)", r.url or "") or re.search(r"[?&]for=([\w-]+)", r.text or "")
    return (m.group(1) if m else None), False


def find_board(url: str, job_id: str, timeout: int = 15) -> Optional[str]:
    """Board token for an embedded careers page (company.com/...?gh_jid=N).
    Asks Greenhouse's embed redirect first, then names derived from the
    domain and the embed script on the page itself; a guess counts only when
    the API knows this job on it."""
    host = re.sub(r"^https?://", "", url).split("/")[0].lower()
    board, gone = board_from_embed(job_id, timeout)
    if board:
        _BOARDS[host] = board
        return board
    if host in _BOARDS:
        return _BOARDS[host]
    if gone:
        raise Closed(f"greenhouse job {job_id} has no live posting")
    labels = [l for l in host.split(".") if l not in ("www", "careers", "jobs", "corporate", "about",
                                                      "com", "io", "ai", "co", "net", "org", "us")]
    guesses = []
    for l in labels:
        guesses += [l, l.replace("-", ""), l + "inc"]
    try:
        page = requests.get(url, timeout=timeout, headers={"User-Agent": "Mozilla/5.0"}).text
        guesses += re.findall(r"greenhouse\.io/(?:embed/job_board(?:/js)?\?for=|embed/job_app\?for=)([\w-]+)", page)
        guesses += re.findall(r"boards(?:-api)?\.greenhouse\.io/(?:v1/boards/)?([\w-]+)", page)
    except requests.RequestException:
        pass
    seen = set()
    for g in guesses:
        if not g or g in seen or g in ("embed", "v1"):
            continue
        seen.add(g)
        r = requests.get(API.format(board=g, id=job_id), timeout=timeout)
        if r.status_code == 200:
            _BOARDS[host] = g
            return g
    return None


EDU_API = "https://boards.greenhouse.io/v1/boards/{board}/education/{what}"


def _education_options(board: str, what: str, timeout: int = 20):
    try:
        r = requests.get(EDU_API.format(board=board, what=what), params={"page": 1}, timeout=timeout)
        r.raise_for_status()
        return [Option(i["text"], str(i["id"])) for i in r.json().get("items") or []]
    except (requests.RequestException, ValueError, KeyError):
        return []


def fetch(url: str, board: str = None, timeout: int = 20) -> FormSchema:
    b, job_id = parse_url(url)
    board = board or b
    if not job_id:
        raise Unsupported(f"not a Greenhouse job URL: {url}")
    if not board:
        board = find_board(url, job_id)
    if not board:
        raise Unsupported("embedded Greenhouse page whose board could not be found")
    r = requests.get(API.format(board=board, id=job_id),
                     params={"questions": "true"}, timeout=timeout)
    if r.status_code == 404:
        raise Closed(f"greenhouse {board}/{job_id} is closed")
    r.raise_for_status()
    d = r.json()

    fields = []
    for q in d.get("questions") or []:
        for f in q.get("fields") or []:
            t = _TYPE.get(f.get("type"), "text")
            if t is None:
                continue
            opts = [Option(str(v.get("label")), str(v.get("value")))
                    for v in f.get("values") or []]
            if t == "select" and len(opts) == 1:
                t = "consent"          # one-option required select = acknowledge
            fields.append(Field(
                id=f["name"], label=(q.get("label") or "").strip(), type=t,
                required=bool(q.get("required")), options=opts,
                kind=_kind(f["name"], q.get("label") or ""),
                section="application",
                description=re.sub(r"<[^>]+>", " ", q.get("description") or "").strip()))

    for q in d.get("location_questions") or []:
        for f in q.get("fields") or []:
            fields.append(Field(id=f["name"], label=q.get("label") or "Location",
                                type="location", required=bool(q.get("required")),
                                kind="location", section="location"))

    # EEO arrives as "compliance" blocks; each question is a select of fixed values.
    for block in d.get("compliance") or []:
        for q in block.get("questions") or []:
            for f in q.get("fields") or []:
                fields.append(Field(
                    id=f["name"], label=(q.get("label") or "").strip(), type="select",
                    required=bool(q.get("required")),
                    options=[Option(str(v.get("label")), str(v.get("value")))
                             for v in f.get("values") or []],
                    kind="eeo", section=f"eeo:{block.get('type')}"))

    # Employer-defined demographics ("F&G Demographics"): selects keyed by the
    # question id, often required, with a decline option.
    for q in (d.get("demographic_questions") or {}).get("questions") or []:
        fields.append(Field(
            id=str(q["id"]), label=(q.get("label") or "").strip(), type="select",
            required=bool(q.get("required")),
            options=[Option(str(o.get("label")), str(o.get("id"))) for o in q.get("answer_options") or []],
            kind="eeo", section="eeo:demographic"))

    # "education_required" / "education_optional": the hosted form adds a
    # School and a Degree type-ahead the questions list leaves out. Schools are
    # searched as you type; degrees are a short list the board publishes.
    if d.get("education") in ("education_required", "education_optional"):
        req = d["education"] == "education_required"
        fields.append(Field(id="school--0", label="School", type="select", required=req,
                            kind="education", section="education"))
        fields.append(Field(id="degree--0", label="Degree", type="select", required=req,
                            options=_education_options(board, "degrees", timeout),
                            kind="education", section="education"))

    # The hosted form adds a country picker beside the phone number that the
    # API does not list; skipped when a form has none.
    if any(f.id == "phone" for f in fields):
        fields.append(Field(id="country", label="Country", type="select", required=False,
                            kind="location", section="location"))

    # Greenhouse's form asks "Are you Hispanic/Latino?" first and only shows the
    # race question when the answer is No - the API lists race alone.
    for i, f in enumerate(fields):
        if f.id == "race" and not any(x.id == "hispanic_ethnicity" for x in fields):
            fields.insert(i, Field(
                id="hispanic_ethnicity", label="Are you Hispanic/Latino?", type="select",
                required=False, kind="eeo", section=f.section,
                options=[Option("Yes", "Yes"), Option("No", "No"),
                         Option("Decline To Self Identify", "Decline To Self Identify")]))
            f.description = "shown only when Hispanic/Latino is answered No"
            break

    apply_url = d.get("absolute_url") or url
    if "greenhouse.io" not in apply_url:
        # Embedded boards point back at the company's page, where the form sits
        # in an iframe - and the hosted page redirects there too. The iframe's
        # own source serves the same form standalone.
        apply_url = f"https://job-boards.greenhouse.io/embed/job_app?for={board}&token={job_id}"
    return FormSchema(
        ats="greenhouse", url=url, apply_url=apply_url, live=True,
        title=d.get("title", ""), company=d.get("company_name", "") or board,
        location=(d.get("location") or {}).get("name", ""),
        description_html=d.get("content", ""), fields=fields,
        meta={"board": board, "job_id": job_id,
              "demographic": bool(d.get("demographic_questions"))})
