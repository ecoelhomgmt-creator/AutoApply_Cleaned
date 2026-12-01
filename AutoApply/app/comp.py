"""
Salary asks sized to the job: how much the role asks of you (scope) and how
well your experience lines up (fit). Answers salary questions on forms when
Settings > Advanced > Salary asks is set to "Sized to each job".

Everything is a position in the posted range, 0 (bottom) to 100 (top):
start at `start`, move up for scope (seniority, travel, quota, managing
people) and strong fit or extra years, down for an entry-level role, a weak
fit or a years stretch. Capped at `max_position`, never below your minimum.
With no posted range, your "Salary to ask for" moves by `no_range_spread`
percent across the same scale. Commission roles also get a total (OTE) ask:
the posted OTE range at the same position, else base x `ote_ratio`.
Weights live in profile.TUNING_DEFAULTS["comp_weights"].
"""
import json
import re
from typing import Dict, List, Optional, Tuple

from . import discover, profile as profiles
from .profile import tuning

_TRAVEL = re.compile(r"travel[^.%]{0,60}?(\d{2})\s*%|(\d{2})\s*%[^.]{0,30}travel", re.I)
_QUOTA = re.compile(r"\b(quota|quota-carrying)\b", re.I)
_PEOPLE = re.compile(r"direct reports|people manag|manage (?:a|the) team|lead (?:a|the) team of|build and lead a team", re.I)
_YEARS = re.compile(r"(\d{1,2})\+?\s*(?:-|–|to)?\s*(?:\d{1,2}\s*)?\+?\s*years", re.I)


def _enriched(job: Dict) -> Dict:
    e = job.get("enriched") or {}
    if isinstance(e, str):
        try:
            e = json.loads(e)
        except ValueError:
            e = {}
    return e


def _k(v) -> Optional[float]:
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v * 1000 if 0 < v < 1000 else v or None


def posted_ranges(job: Dict) -> Tuple[Optional[Tuple[float, float]], Optional[Tuple[float, float]]]:
    """(base range, OTE range) a posting states, each (low, high) or None.
    With several location tiers, the highest one."""
    e = _enriched(job)
    text = re.sub(r"<[^>]+>", " ", job.get("description") or "")
    ranges, ote = [], None
    for m in discover._RANGE.finditer(text):
        if re.search(r"/\s*h(ou)?r|per hour|hourly", m.group("tail"), re.I):
            continue
        low = float(m.group(1).replace(",", "")) * (1000 if m.group(2) else 1)
        high = float(m.group(3).replace(",", "")) * (1000 if m.group(4) else 1)
        if not 20_000 <= low <= high <= 1_000_000:
            continue
        before = text[max(0, m.start() - 160):m.start()]
        # Ashby writes commission ranges as "$158K – $263K • Offers Commission": that's OTE.
        if (re.search(r"\b(OTE|on[- ]target|total target)\b", before + m.group("tail"), re.I)
                or re.search(r"offers commission", m.group("tail"), re.I)):
            ote = max(ote or (0, 0), (low, high), key=lambda r: r[1])
        else:
            ranges.append((low, high))
    base = max(ranges, key=lambda r: r[1]) if ranges else None
    lo = _k(job.get("salary_min_k") or e.get("salary_min_k"))
    hi = _k(job.get("salary_max_k") or e.get("salary_max_k"))
    if not base and hi:
        base = (lo or hi, hi)
    return base, ote


def years_required(job: Dict) -> Optional[int]:
    e = _enriched(job)
    if isinstance(e.get("years_required"), (int, float)) and e["years_required"] > 0:
        return int(e["years_required"])
    m = _YEARS.search(job.get("description") or "")
    return int(m.group(1)) if m and 0 < int(m.group(1)) < 20 else None


def position(job: Dict, p: Dict) -> Tuple[float, List[str]]:
    """Where in the range to ask (0-100), and why."""
    w = {**profiles.TUNING_DEFAULTS["comp_weights"], **(tuning(p, "comp_weights") or {})}
    text, title = job.get("description") or "", job.get("title") or ""
    seniority = (_enriched(job).get("seniority") or "").lower()
    if not seniority or seniority == "unknown":
        seniority = ("lead" if re.search(r"\b(lead|head|principal)\b", title, re.I)
                     else "mid" if re.search(r"\bsenior associate\b", title, re.I)
                     else "senior" if re.search(r"\b(senior|sr\.?|strategic|enterprise|founding)\b", title, re.I)
                     else "entry" if re.search(r"\b(junior|jr\.?|associate|entry|i)\b$|\bassociate\b", title, re.I)
                     else "mid")
    pos, why = float(w["start"]), [f"start {w['start']}"]

    def move(points, reason):
        nonlocal pos
        if points:
            pos += points
            why.append(f"{'+' if points > 0 else ''}{points:g} {reason}")

    move({"senior": w["senior"], "lead": w["lead"], "executive": w["lead"],
          "entry": -w["entry"]}.get(seniority, 0), f"{seniority} role")
    t = _TRAVEL.search(text)
    if t and int(t.group(1) or t.group(2)) >= w["travel_pct"]:
        move(w["travel"], f"{t.group(1) or t.group(2)}% travel")
    if _QUOTA.search(text):
        move(w["quota"], "carries a quota")
    if _PEOPLE.search(text):
        move(w["manages_people"], "manages people")
    from . import system_one
    if system_one.enabled(p, "salary_scope"):
        try:
            level, conf = system_one.scope(job)
        except system_one.TriageError:
            level, conf = None, 0
        if level is not None and conf >= system_one.confidence(p):
            move(round((level - 1) * w["harness_scope"], 1), f"Harness scope {level:.1f}/3")
    fit = job.get("fit_score")
    if fit is not None and fit >= w["strong_fit_score"]:
        move(w["strong_fit"], f"strong fit ({fit})")
    elif fit is not None and fit < w["weak_fit_score"]:
        move(-w["weak_fit"], f"weak fit ({fit})")
    need, have = years_required(job), float(tuning(p, "years_experience") or 0)
    if need and have:
        if have < need:
            move(-min((need - have) * w["per_year_short"], w["years_cap"]), f"asks {need} years, you have {have:g}")
        elif have > need:
            move(min((have - need) * w["per_year_over"], w["years_cap"]), f"asks {need} years, you have {have:g}")
    return max(0.0, min(pos, float(w["max_position"]))), why


def ask(job: Dict, p: Dict) -> Dict:
    """{"base", "total", "variable", "position", "why"}; amounts are whole
    dollars or None. Base never goes below your minimum (or, for commission
    roles, the minimum base with commission)."""
    w = {**profiles.TUNING_DEFAULTS["comp_weights"], **(tuning(p, "comp_weights") or {})}
    prefs = p.get("preferences") or {}
    pos, why = position(job, p)
    base_range, ote_range = posted_ranges(job)
    text = job.get("description") or ""
    commission = bool(ote_range or discover._VARIABLE.search(text) or _QUOTA.search(text))
    floor = float((tuning(p, "min_base_with_commission") if commission else 0) or prefs.get("salary_min") or 0)
    own = float(tuning(p, "salary_ask") or prefs.get("salary_min") or 0)

    def at(r):
        return r[0] + (r[1] - r[0]) * pos / 100

    if base_range:
        base = at(base_range)
        why.append(f"posted base ${base_range[0]:,.0f}-${base_range[1]:,.0f}")
    elif ote_range:
        base = at(ote_range) * 100 / w["ote_ratio"]
        why.append(f"posted OTE only; base = OTE / {w['ote_ratio'] / 100:g}")
    elif own:
        base = own * (1 + (pos - w["start"]) / 100 * w["no_range_spread"] / 100)
        why.append(f"no posted range; your ask ${own:,.0f} moved {(base / own - 1) * 100:+.0f}%")
    else:
        base = None
    step = w["round_to"] or 1
    rnd = lambda v: int(round(v / step) * step) if v else None    # noqa: E731
    base = rnd(base)
    # Rounding never lifts the ask past the posted top; your minimum wins over both.
    if base is not None and base_range and base > base_range[1]:
        base = int(base_range[1])
    if base is not None and floor and base < floor:
        base = int(floor)
        why.append(f"raised to your minimum ${floor:,.0f}")
    total = rnd(at(ote_range) if ote_range else base * w["ote_ratio"] / 100 if commission and base else None)
    if total and base and total < base:
        total = base
    return {"base": base, "total": total, "variable": (total - base) if total and base else None,
            "position": round(pos), "why": why}


def answer(question: str, job: Dict, p: Dict) -> Optional[str]:
    """The number to type for one salary question: total for OTE/total-comp
    questions, the variable part for bonus/commission ones, else base."""
    a = ask(job, p)
    q = question.lower()
    if re.search(r"\b(ote|on[- ]target|total (comp|compensation|cash|target|pay)|including (bonus|commission))", q):
        value = a["total"] or a["base"]
    elif re.search(r"\b(bonus|commission|variable)\b", q) and not re.search(r"\bbase\b", q):
        value = a["variable"]
    else:
        value = a["base"]
    return str(value) if value else None
