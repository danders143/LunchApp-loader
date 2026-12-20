"""Looks restaurants up in other free, open sources to see whether they are still there.

  osm   OpenStreetMap (ODbL): mapped as open, or re-tagged as disused/removed.
  olcc  Oregon liquor licenses (data.oregon.gov, public): active, or ran out.
  clark Clark County WA's public list of food businesses (Clark County Public Health).
  chain The chains' own lists of restaurants, as collected by AllThePlaces (CC0).
  old   Not a source: a Foursquare entry nobody has touched for a year.

Results only fade a place in the app, nothing is removed. Google and Apple are not used: their
terms don't allow keeping their data. The app's server does the
same matching for one place at a time (`report` function). Keep the two in step.
"""
from __future__ import annotations

import collections
import concurrent.futures
import datetime as dt
import difflib
import json
import math
import re
import time
import urllib.parse
import urllib.request

UA = {"User-Agent": "LunchApp-closure-check/1.0"}
OVERPASS = ["https://overpass-api.de/api/interpreter", "https://overpass.private.coffee/api/interpreter"]
EATS = "restaurant|cafe|fast_food|pub|bar|biergarten|ice_cream|food_court"
SHOPS = "bakery|deli|coffee|tea|pastry|confectionery"
GONE = "disused|abandoned|was|closed|demolished|razed|removed"
# Who lists a place decides how sure we are. Against Oregon's liquor licenses, 20-57% of what only these
# list had closed, and 4% of what Meta lists (measured Dec 2026).
WEAK = {"Foursquare", "Microsoft", "BrightQuery"}


def is_weak(r: dict) -> bool:
    """Whether a place needs somebody else to confirm it. In Clark County WA, 87% of Meta's surer entries
    marked open could be found elsewhere, but 17% of its other ones, and about 20% of Foursquare's and
    BrightQuery's even when marked open (Dec 2026)."""
    if r["source"] == "AllThePlaces":  # a chain's own list
        return False
    return r["source"] in WEAK or r["status"] != "open" or (r["confidence"] or 0) < 0.85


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
    for n, url in enumerate(OVERPASS * 2):
        if n >= len(OVERPASS):
            time.sleep(20)  # both were busy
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


# ---- Clark County, Washington ----------------------------------------------------------------

CLARK = (45.50, -122.80, 46.07, -122.24)  # south, west, north, east


def overlaps(a: tuple, b: tuple) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def fetch_clark() -> list:
    """(normalized name, lat, lng) of everyone with a permit to serve food."""
    url = ("https://gis.clark.wa.gov/arcgisfed2/rest/services/MapCatalog/PublicHealth/MapServer/0/query?"
           + urllib.parse.urlencode({"where": "1=1", "outFields": "FACILITY_NAME", "outSR": "4326", "f": "json"}))
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60) as r:
        found = json.load(r)["features"]
    out = [(norm(f["attributes"]["FACILITY_NAME"]), f["geometry"]["y"], f["geometry"]["x"]) for f in found if f.get("geometry")]
    if len(out) < 1000:  # about 1,900 in Dec 2026
        raise RuntimeError("the county's list looks incomplete")
    return out


def check_list(rows: list[dict], listed: list) -> list[dict]:
    near = Near(listed)
    return [{"id": r["id"], "result": "open", "note": None} for r in rows if near.has(norm(r["name"]), r["lat"], r["lng"])]


# ---- Chains' own lists -----------------------------------------------------------------------

ATP = "https://data.alltheplaces.xyz/runs/latest.json"
CHAINS = {  # how the name starts, after norm() -> AllThePlaces' file
    "starbucks": "starbucks_us", "subway": "subway", "mcdonalds": "mcdonalds", "dominos": "dominos_pizza_us",
    "burger king": "burger_king", "taco bell": "taco_bell_us", "wendys": "wendys", "papa murphys": "papa_murphys",
    "pizza hut": "pizza_hut_us", "kfc": "kfc_us", "chipotle": "chipotle", "panda express": "panda_express",
    "papa johns": "papa_johns", "little caesars": "little_caesars_us", "jimmy johns": "jimmy_johns_us", "arbys": "arbys_us",
    "popeyes": "popeyes", "five guys": "five_guys_us", "panera": "panera_bread_us", "dairy queen": "dairy_queen",
    "mod pizza": "mod_pizza", "qdoba": "qdoba", "baskin robbins": "baskin_robbins_us", "chickfila": "chick_fil_a",
    "wingstop": "wingstop", "crumbl": "crumbl_cookies_us", "red robin": "red_robin", "applebees": "applebees",
    "ihop": "ihop", "dennys": "dennys_us", "olive garden": "olive_garden", "jamba": "jamba_juice", "dutch bros": "dutch_bros",
    "sonic drivein": "sonic_drivein_us", "einstein bros": "einstein_bros_us",
}
_chain_files: dict[str, list] = {}


def fetch_chain(file: str) -> list[tuple[float, float]]:
    """Where the chain says it has restaurants. Empty if there is no usable file."""
    if file not in _chain_files:
        try:
            if "" not in _chain_files:
                with urllib.request.urlopen(urllib.request.Request(ATP, headers=UA), timeout=30) as r:
                    _chain_files[""] = [json.load(r)["output_url"].rsplit("/", 1)[0] + "/output/"]
            with urllib.request.urlopen(urllib.request.Request(f"{_chain_files[''][0]}{file}.geojson", headers=UA), timeout=60) as r:
                found = json.load(r)["features"]
            _chain_files[file] = [tuple(f["geometry"]["coordinates"][1::-1]) for f in found
                                  if (f.get("geometry") or {}).get("type") == "Point" and "end_date" not in f["properties"]]
        except Exception:
            _chain_files[file] = []
    return _chain_files[file]


def check_chains(rows: list[dict]) -> list[dict]:
    mine = collections.defaultdict(list)
    for r in rows:
        n = norm(r["name"]) + " "
        for start, file in CHAINS.items():
            if n.startswith(start + " "):
                mine[file].append(r)
    mine = {f: v for f, v in mine.items() if sum(not is_weak(r) for r in v) >= 5}
    if mine:
        fetch_chain(next(iter(mine)))  # finds the newest run first
    with concurrent.futures.ThreadPoolExecutor(6) as pool:
        files = dict(zip(mine, pool.map(fetch_chain, mine)))
    out = []
    for file, places in mine.items():
        grid = collections.defaultdict(list)
        for la, lo in files[file]:
            grid[(int(la * 200), int(lo * 150))].append((la, lo))

        def listed(r: dict) -> bool:
            a, b = int(r["lat"] * 200), int(r["lng"] * 150)
            return any(math.hypot((la - r["lat"]) * 111_320, (lo - r["lng"]) * 111_320 * math.cos(math.radians(la))) < 400
                       for i in (-1, 0, 1) for j in (-1, 0, 1) for la, lo in grid.get((a + i, b + j), ()))

        seen = {r["id"] for r in places if listed(r)}
        sure = [r for r in places if not is_weak(r)]
        if sum(r["id"] in seen for r in sure) < 0.8 * len(sure):
            continue  # the list has holes here, so missing from it means nothing
        for r in places:
            out.append({"id": r["id"], "result": "open", "note": None} if r["id"] in seen else
                       {"id": r["id"], "result": "closed", "note": "The chain's own list of restaurants doesn't have this one."})
    return out


# ---- Old entries ------------------------------------------------------------------------------

def check_old(rows: list[dict], confirmed: set[str], today: dt.date | None = None) -> list[dict]:
    """Only 4% of Foursquare's entries from a year or more ago could be found anywhere else (Dec 2026)."""
    limit = ((today or dt.date.today()) - dt.timedelta(days=350)).isoformat()
    out = []
    for r in rows:
        when = (r.get("updated") or "")[:10]
        if r["source"] == "Foursquare" and r["id"] not in confirmed and when and when < limit:
            out.append({"id": r["id"], "result": "lapsed",
                        "note": f"Nothing has confirmed it since {dt.date.fromisoformat(when):%B %Y}."})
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
