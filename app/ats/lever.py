"""
Lever. The application form is server-rendered at {posting}/apply, so the
HTML itself is the schema: standard fields have fixed names (name, email,
phone, org, urls[LinkedIn], resume ...) and each custom question block is a
"card" whose definition ships as JSON in a hidden baseTemplate input.

Lever forms carry hCaptcha. It usually passes silently in a real browser; when
it does show a challenge, the executor hands the application to you.
"""
import html
import json
import re

import requests

from .base import Closed, Field, FormSchema, Option, Unsupported

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

_STANDARD = [
    # (name, label, type, kind, required)
    ("resume", "Resume/CV", "file", "resume", True),
    ("name", "Full name", "text", "full_name", True),
    ("email", "Email", "email", "email", True),
    ("phone", "Phone", "phone", "phone", False),
    ("location", "Current location", "location", "location", False),
    ("org", "Current company", "text", "custom", False),
    ("urls[LinkedIn]", "LinkedIn URL", "url", "linkedin", False),
    ("urls[GitHub]", "GitHub URL", "url", "github", False),
    ("urls[Portfolio]", "Portfolio URL", "url", "website", False),
    ("urls[Other]", "Other website", "url", "website", False),
    ("comments", "Additional information", "textarea", "cover_letter", False),
]

_CARD_TYPE = {"text": "text", "textarea": "textarea", "multiple-choice": "select",
              "multiple-select": "multiselect", "dropdown": "select",
              "file-upload": "file", "date": "date"}


def parse_url(url: str):
    m = re.search(r"jobs\.lever\.co/([^/?#]+)/([0-9a-f-]{36})", url)
    if not m:
        raise Unsupported(f"not a Lever job URL: {url}")
    return m.group(1), m.group(2)


def _posting(site: str, posting: str, timeout: int) -> dict:
    """Title, location and full description from Lever's public postings API.

    The /apply page carries the form but not the job text; without this,
    scoring and tailoring would see a blank posting. Best effort.
    """
    try:
        r = requests.get(f"https://api.lever.co/v0/postings/{site}/{posting}",
                         headers={"User-Agent": UA}, timeout=timeout)
        r.raise_for_status()
        d = r.json()
    except (requests.RequestException, ValueError):
        return {}
    cats = d.get("categories") or {}
    location = cats.get("location") or ""
    if d.get("workplaceType") in ("remote", "hybrid") and d["workplaceType"] not in location.lower():
        location = f"{location} ({d['workplaceType'].title()})".strip()
    parts = [d.get("description") or ""]
    for block in d.get("lists") or []:
        parts.append(f"<h3>{block.get('text', '')}</h3><ul>{block.get('content', '')}</ul>")
    parts.append(d.get("additional") or "")
    return {"title": d.get("text") or "", "location": location,
            "description_html": "\n".join(x for x in parts if x)}


def fetch(url: str, timeout: int = 20) -> FormSchema:
    site, posting = parse_url(url)
    base = f"https://jobs.lever.co/{site}/{posting}"
    r = requests.get(base + "/apply", headers={"User-Agent": UA}, timeout=timeout)
    if r.status_code == 404 or "/apply" not in r.url and r.url.rstrip("/").endswith(site):
        raise Closed(f"lever {site}/{posting} is closed")
    r.raise_for_status()
    s = r.text
    present = set(re.findall(r'name="([^"]+)"', s))

    fields = []
    for name, label, t, kind, req in _STANDARD:
        if name in present:
            # Lever marks required standard inputs with the `required` attribute.
            m = re.search(rf'<(?:input|textarea)[^>]*name="{re.escape(name)}"[^>]*>', s)
            required = req or bool(m and re.search(r"\brequired\b", m.group(0)))
            fields.append(Field(id=name, label=label, type=t, required=required,
                                kind=kind, section="standard"))

    cards = []
    for tag in re.findall(r"<input[^>]*\[baseTemplate\][^>]*>", s):
        cid = re.search(r'name="cards\[([^\]]+)\]\[baseTemplate\]"', tag)
        val = re.search(r'value="([^"]*)"', tag)
        if cid and val:
            cards.append((cid.group(1), val.group(1)))
    for card_id, tpl in cards:
        try:
            card = json.loads(html.unescape(tpl))
        except ValueError:
            continue
        for i, f in enumerate(card.get("fields") or []):
            t = _CARD_TYPE.get(f.get("type"), "text")
            fields.append(Field(
                id=f"cards[{card_id}][field{i}]", label=(f.get("text") or "").strip(),
                type=t, required=bool(f.get("required")),
                options=[Option(o.get("text", ""), o.get("text", ""))
                         for o in f.get("options") or []],
                section=card.get("text") or "questions",
                description=f.get("description") or ""))

    # EEO survey, when the posting includes it, uses fixed eeo[...] names.
    for name in sorted(n for n in present if n.startswith("eeo[")):
        opts = re.findall(rf'name="{re.escape(name)}"[^>]*value="([^"]+)"', s)
        sel = re.search(rf'<select[^>]*name="{re.escape(name)}".*?</select>', s, re.S)
        if sel:
            opts = [o for o in re.findall(r'<option[^>]*value="([^"]*)"', sel.group(0)) if o]
        fields.append(Field(id=name, label=name[4:-1], type="select", kind="eeo",
                            options=[Option(o, o) for o in opts], section="eeo"))

    title = re.search(r"<h2>(.*?)</h2>", s)
    info = _posting(site, posting, timeout)
    return FormSchema(
        ats="lever", url=url, apply_url=base + "/apply", live=True,
        title=info.get("title") or (html.unescape(title.group(1)) if title else ""),
        company=site, location=info.get("location", ""),
        description_html=info.get("description_html", ""),
        fields=fields, captcha="hcaptcha" if "h-captcha" in s else "",
        meta={"site": site, "posting_id": posting})
