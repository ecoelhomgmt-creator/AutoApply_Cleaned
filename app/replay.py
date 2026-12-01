"""
Offline replay of saved Workday screens (evals/pages/, saved during real runs
when Settings > Save Workday screens is on). Each screen loads into a local
headless Chromium - no Browserbase, no employer site, no model - and goes
through the same reading and answering code as a live run: which screen the
flow thinks it is on, which fields it reads, which ones profile rules and the
answer library fill, and which would need the model or you. Run it after a
change to app/workday_flow.py or app/planner.py instead of a live run.
"""
import glob
import json
import os
from typing import Dict, List

from . import workday_flow as wf
from . import planner
from .ats.base import FormSchema


def screens(root: str) -> List[str]:
    """Saved screens under root (a file, a job folder, a site folder or evals/pages)."""
    if os.path.isfile(root):
        return [root]
    return sorted(glob.glob(os.path.join(root, "**", "*.html"), recursive=True))


def check(page, html: str, profile: Dict, library: Dict[str, str]) -> Dict:
    """One screen: {"state", "expected", "fields", "answered", "model", "missing", "problems"}."""
    page.set_content(html, wait_until="domcontentloaded")
    state = wf._state(page)
    out = {"state": state, "fields": 0, "answered": {}, "model": [], "missing": [], "problems": []}
    if state == "unknown":
        out["problems"].append("screen not recognised")
    if state not in wf.FORM_PAGES:
        return out
    wprof = wf.workday_profile(profile)
    seen = page.evaluate(wf._READ_JS, wf.A(state))
    for f in seen:
        if f["type"] == "select" and not f["options"]:
            saved = page.get_attribute(f'[data-aa="{f["token"]}"]', "data-snap-options")
            f["options"] = json.loads(saved) if saved else []
    out["fields"] = len(seen)
    if not seen:
        out["problems"].append("form screen but no fields read")
    secs = wf._sections(seen)
    todo = []
    for f in seen:
        if f["type"] == "file":
            out["answered"][f["label"]] = "materials"
            continue
        if wf._workday_rule(f, wprof) or wf._section_rule(f, secs.get(f.get("section_id"), {}), wprof):
            out["answered"][f["label"]] = "rule"
        else:
            todo.append(wf.to_field(f, state, True))
    if todo:
        pl = planner.plan(FormSchema(ats="workday", url="", apply_url="", live=True, fields=todo),
                          wprof, library, {"resume_path": "resume.pdf", "cover_letter": "",
                                           "cover_letter_path": ""}, model=None)
        by_id = {f.id: f for f in todo}
        for a in pl.answers:
            out["answered"][by_id[a.question_id].label if a.question_id in by_id else a.question_text] = a.source
        # With no model, its questions come back missing or skipped.
        for f in pl.missing + pl.skipped:
            out["model"].append(f.label)
        out["missing"] = [f.label for f in pl.missing]
        out["problems"] += [f"flagged: {f.label}" for f in pl.flagged]
    return out


def run(root: str, profile: Dict, library: Dict[str, str]) -> List[Dict]:
    from playwright.sync_api import sync_playwright
    results = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        try:
            for path in screens(root):
                with open(path, encoding="utf-8") as f:
                    html = f.read()
                try:
                    r = check(page, html, profile, library)
                except Exception as e:
                    r = {"state": "error", "problems": [f"{type(e).__name__}: {str(e)[:200]}"]}
                # File names start NN-<state>: the state the live run saw.
                saved = os.path.splitext(os.path.basename(path))[0].split("-", 1)[-1]
                r["expected"] = saved
                if r["state"] != saved:
                    r.setdefault("problems", []).append(f"read as {r['state']}, live run saw {saved}")
                r["path"] = path
                results.append(r)
        finally:
            browser.close()
    return results
