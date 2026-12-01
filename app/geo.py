"""Offline U.S. postal centroid lookup for the editable commute radius.

GeoNames US postal data (CC BY 4.0): https://www.geonames.org/export/zip/
Distance is great-circle distance between ZIP centroids, so it is an
approximation of travel distance rather than a driving route.
"""
import csv
import functools
import io
import math
import os
import re
from zipfile import ZipFile

from .db import ROOT
from .executor import STATE_NAMES

DATA = os.path.join(ROOT, "data", "US.zip")
STATE_CODES = {name.lower(): code for code, name in STATE_NAMES.items()}


@functools.lru_cache(maxsize=1)
def _places():
    by_zip, by_place = {}, {}
    with ZipFile(DATA) as archive:
        with archive.open("US.txt") as raw:
            for row in csv.reader(io.TextIOWrapper(raw, encoding="utf-8"), delimiter="\t"):
                if len(row) < 11 or not row[9] or not row[10]:
                    continue
                point = (float(row[9]), float(row[10]))
                by_zip[row[1]] = point
                by_place.setdefault((row[2].casefold(), row[4].upper()), []).append(point)
    return by_zip, by_place


def valid_zip(zip_code: str) -> bool:
    return str(zip_code or "").strip() in _places()[0]


def _miles(a, b):
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    dlat, dlon = lat2 - lat1, lon2 - lon1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 3958.7613 * 2 * math.asin(min(1, math.sqrt(h)))


@functools.lru_cache(maxsize=1)
def _by_city_state():
    """City name -> (state, points) of its biggest namesake (most ZIPs), and
    state -> all its points. "Reno" alone means Reno, NV, not a hamlet."""
    by_city, by_state = {}, {}
    for (city, state), points in _places()[1].items():
        if len(points) > len(by_city.get(city, ("", []))[1]):
            by_city[city] = (state, points)
        by_state.setdefault(state, []).extend(points)
    return by_city, by_state


_NYC = {"bronx", "brooklyn", "queens", "manhattan", "staten island", "nyc", "new york city"}
_NOT_PLACE = re.compile(r"\b(remote|hybrid|on[- ]?site|united states|usa|u\.s\.a?\.?|us|anywhere|"
                        r"nationwide|greater|area|region|metro|eastern|western|northern|southern)\b", re.I)
_MIN_ZIPS_BARE_CITY = 5   # a city named without a state must be a real city


def resolve(text: str):
    """The U.S. places a location string or title suffix names, as
    [(state, points)]. Understands "City, ST", "City ST", bare state names or
    codes, NYC boroughs, and well-known cities without a state ("Reno")."""
    by_zip, by_place = _places()
    by_city, by_state = _by_city_state()
    state_pattern = "|".join(re.escape(n) for n in sorted(STATE_CODES, key=len, reverse=True))
    found = []
    for fragment in re.split(r"[;|/()&]|\sor\s|\sand\s", text or ""):
        rest = fragment
        for m in re.finditer(rf"([^,]+),\s*([A-Z]{{2}}|{state_pattern})\b", fragment, re.I):
            city = _NOT_PLACE.sub("", m[1]).strip(" -:,")
            state = m[2].upper() if len(m[2]) == 2 else STATE_CODES.get(m[2].lower())
            if by_place.get((city.casefold(), state)):
                found.append((state, by_place[(city.casefold(), state)]))
                rest = rest.replace(m[0], ",")
        for seg in rest.split(","):
            seg = _NOT_PLACE.sub("", seg).strip(" -:–")
            if not seg:
                continue
            m = re.fullmatch(r"(.+?)\s+([A-Z]{2})", seg)
            if seg.lower() in STATE_CODES:
                state = STATE_CODES[seg.lower()]
                found.append((state, by_state[state]))
            elif re.fullmatch(r"[A-Z]{2}", seg) and seg in by_state:
                found.append((seg, by_state[seg]))
            elif m and by_place.get((m[1].casefold(), m[2])):
                found.append((m[2], by_place[(m[1].casefold(), m[2])]))
            elif seg.lower() in _NYC:
                found.append(("NY", by_place.get(("new york", "NY"), [])))
            elif len(by_city.get(seg.casefold(), ("", []))[1]) >= _MIN_ZIPS_BARE_CITY:
                found.append(by_city[seg.casefold()])
    return [(s, p) for s, p in found if p]


def miles_to(origin_zip: str, places):
    origin = _places()[0].get(str(origin_zip or "").strip())
    if origin is None or not places:
        return None
    return min(_miles(origin, point) for _, points in places for point in points)


def nearest_miles(origin_zip: str, location: str):
    """Return nearest matched U.S. city/ZIP distance, or None if unlocatable."""
    by_zip, by_place = _places()
    origin = by_zip.get(str(origin_zip or "").strip())
    if origin is None:
        return None
    text = location or ""
    points = [by_zip[z] for z in re.findall(r"\b\d{5}\b", text) if z in by_zip]
    state_pattern = "|".join(re.escape(n) for n in sorted(STATE_CODES, key=len, reverse=True))
    # Each comma or separator starts a new place segment; this also handles
    # listings with several offices, e.g. "New York, NY; Boston, MA".
    for fragment in re.split(r"[;|/()]", text):
        for match in re.finditer(rf"([^,]+),\s*([A-Z]{{2}}|{state_pattern})\b", fragment, re.I):
            city = re.sub(r"^(?:remote|hybrid|on[- ]?site|greater)\s*[-:]?\s*", "", match[1].strip(), flags=re.I)
            state = match[2].upper() if len(match[2]) == 2 else STATE_CODES.get(match[2].lower())
            points.extend(by_place.get((city.casefold(), state), []))
    return min((_miles(origin, point) for point in points), default=None)
