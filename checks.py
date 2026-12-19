"""Looks restaurants up in other free, open sources to see whether they are still there.

  osm   OpenStreetMap (ODbL): mapped as open, or re-tagged as disused/removed.
  olcc  Oregon liquor licenses (data.oregon.gov, public): active, or ran out.

Results only fade a place in the app, nothing is removed. Google and Apple are not used: their
terms don't allow keeping their data. The app's server does the
same matching for one place at a time (`report` function). Keep the two in step.
"""
from __future__ import annotations

import collections
import datetime as dt
import difflib
import json
import math
import re
import urllib.parse
import urllib.request

UA = {"User-Agent": "LunchApp-closure-check/1.0"}
OVERPASS = ["https://overpass-api.de/api/interpreter", "https://overpass.private.coffee/api/interpreter"]
EATS = "restaurant|cafe|fast_food|pub|bar|biergarten|ice_cream|food_court"
SHOPS = "bakery|deli|coffee|tea|pastry|confectionery"
GONE = "disused|abandoned|was|closed|demolished|razed|removed"
FILLER = {"the", "restaurant", "cafe", "and", "bar", "grill", "llc", "inc"}


def norm(s: str | None) -> str:
    s = re.sub(r"[^a-z0-9 ]", "", (s or "").lower().replace("&", " and "))
    return " ".join(w for w in s.split() if w not in FILLER)


def same_name(a: str, b: str) -> bool:
    """Both already through norm()."""
    if not a or not b:
        return False
    if a == b:
        return True
    if min(len(a), len(b)) > 4 and (a in b or b in a):
        return True
    return difflib.SequenceMatcher(None, a, b).ratio() > 0.82


# ---- OpenStreetMap ---------------------------------------------------------------------------

def fetch_osm(south: float, west: float, north: float, east: float) -> tuple[list, list]:
    """(open, closed) food places as (normalized name, lat, lng), in a box and 300 m around it."""
    here = f"({south - 0.003},{west - 0.003},{north + 0.003},{east + 0.003})"
    q = f"""[out:json][timeout:60];
      (nwr{here}[amenity~"^({EATS})$"][name];
       nwr{here}[shop~"^({SHOPS})$"][name];
       nwr{here}[~"^({GONE}):(amenity|shop)$"~"{EATS}|{SHOPS}"];);
      out tags center;"""
    last: Exception | None = None
    for url in OVERPASS:
        try:
            req = urllib.request.Request(url, data=urllib.parse.urlencode({"data": q}).encode(), headers=UA)
            with urllib.request.urlopen(req, timeout=75) as r:
                return split_osm(json.load(r)["elements"])
        except Exception as e:  # busy server: try the other one
            last = e
    raise RuntimeError(f"OpenStreetMap unavailable: {last}")


def split_osm(elements: list[dict]) -> tuple[list, list]:
    is_open, gone = [], []
    for e in elements:
        t, c = e.get("tags", {}), e.get("center", e)
        if "lat" not in c:
            continue
        if t.get("amenity") or t.get("shop"):
            is_open.append((norm(t.get("name")), c["lat"], c["lon"]))
            continue
        for k in ["name", "old_name", *(f"{p}:name" for p in GONE.split("|"))]:
            if t.get(k):
                gone.append((norm(t[k]), c["lat"], c["lon"]))
    return is_open, gone


class Near:
    """Finds a name within 160 m."""

    def __init__(self, items: list):
        self.grid = collections.defaultdict(list)
        for n, la, lo in items:
            if n:
                self.grid[(int(la * 500), int(lo * 400))].append((n, la, lo))

    def has(self, name: str, lat: float, lng: float) -> bool:
        a, b = int(lat * 500), int(lng * 400)
        for i in (-1, 0, 1):
            for j in (-1, 0, 1):
                for n, la, lo in self.grid.get((a + i, b + j), ()):
                    m = math.hypot((la - lat) * 111_320, (lo - lng) * 111_320 * math.cos(math.radians(lat)))
                    if m < 160 and same_name(n, name):
                        return True
        return False


def check_osm(rows: list[dict], is_open: list, gone: list) -> list[dict]:
    o, g, out = Near(is_open), Near(gone), []
    for r in rows:
        n = norm(r["name"])
        if o.has(n, r["lat"], r["lng"]):
            out.append({"id": r["id"], "result": "open", "note": None})
        elif g.has(n, r["lat"], r["lng"]):
            out.append({"id": r["id"], "result": "closed", "note": "OpenStreetMap lists it as closed."})
    return out


# ---- Oregon liquor licenses ------------------------------------------------------------------

def fetch_olcc() -> list[dict]:
    q = {
        "$limit": 50000,
        "$select": "trade_name,license_expired,license_expires,physical_address",
        "$where": "license_expires > '2019-01-01' and license_type like '%ON-PREMISES%'",
    }
    url = "https://data.oregon.gov/resource/srxe-qkm2.json?" + urllib.parse.urlencode(q)
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60) as r:
        return json.load(r)


def street(addr: str | None) -> tuple[str, str] | None:
    """House number and the first real word of the street: ('1401', '164th')."""
    m = re.match(r"\s*(\d+)\s+(.*)", (addr or "").lower())
    if not m:
        return None
    w = re.search(r"\b(\d+(?:st|nd|rd|th)|[a-z]{4,})\b", m[2])
    return (m[1], w[1]) if w else None


def judge_license(name: str, licenses: list[dict], today: dt.date) -> tuple[str, str | None] | None:
    """licenses: the ones at the same address. Returns (result, note), or None if nothing matches."""
    n = norm(name)
    mine = [x for x in licenses if same_name(norm(x["trade_name"]), n)]
    if not mine:
        return None
    # A renewed license can carry a new name ("RED ROBIN TUALATIN #534"): the same first word counts.
    first = n.split()[0]
    if any(x["license_expired"] == "No" and norm(x["trade_name"]).split()[:1] == [first] for x in licenses + mine) or any(
        x["license_expired"] == "No" for x in mine
    ):
        return "open", None
    ended = dt.date.fromisoformat(max(x["license_expires"] for x in mine)[:10])
    if (today - ended).days < 60:  # renewals can take a while
        return None
    return "lapsed", f"Its Oregon liquor license ran out in {ended:%B %Y}."


def check_olcc(rows: list[dict], licenses: list[dict], today: dt.date | None = None) -> list[dict]:
    today = today or dt.date.today()
    at = collections.defaultdict(list)
    for x in licenses:
        if s := street(x.get("physical_address")):
            at[s].append(x)
    out = []
    for r in rows:
        if not (r.get("region") or "").endswith("OR"):
            continue
        s = street(r.get("address"))
        zip5, city = (r.get("postcode") or "")[:5], (r.get("locality") or "").upper()
        here = [
            x for x in at.get(s, ())
            if (zip5 and zip5 in x["physical_address"]) or (city and f" {city} OR" in " ".join(x["physical_address"].split()))
        ]
        if j := judge_license(r["name"], here, today):
            out.append({"id": r["id"], "result": j[0], "note": j[1]})
    return out
