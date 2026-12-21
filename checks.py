"""Looks restaurants up in other free, open sources to see whether they are still there.

  osm   OpenStreetMap (ODbL): mapped as open, or re-tagged as disused/removed.
  olcc  Oregon liquor licenses (data.oregon.gov, public): active, or ran out.
  clark, nyc, chicago  Public lists of who serves food there (LISTS).
  chain The chains' own lists of restaurants, as collected by AllThePlaces (CC0).
  fsq   Foursquare's Open Source Places (Apache 2.0): the date a place was marked closed, and what people flagged.
  old   Not a source: a Foursquare entry nobody has touched for a year.

A place that surely closed leaves the app, a doubtful one only shows faded. Google and Apple are not used: their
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
import unicodedata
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
    BrightQuery's even when marked open (Dec 2026).

    Outside the US, Overture hardly ever says "open". There, Meta's entries from 0.95 up do as well as its
    open ones do here (71% found in OpenStreetMap in Toronto and 61% in Auckland, 72% in Portland), and those below
    don't (8-31%)."""
    if r["source"] == "AllThePlaces":  # a chain's own list
        return False
    if (r.get("country") or "US") != "US":
        return r["source"] in WEAK or (r["confidence"] or 0) < 0.95
    return r["source"] in WEAK or r["status"] != "open" or (r["confidence"] or 0) < 0.85


FILLER = {"the", "restaurant", "cafe", "and", "bar", "grill", "llc", "inc"}


def norm(s: str | None) -> str:
    """Lower case, no accents or punctuation. Letters of every script stay."""
    s = unicodedata.normalize("NFKC", re.sub("[\u0300-\u036f]", "", unicodedata.normalize("NFKD", s or "")))
    s = re.sub(r"[^\w ]|_", "", s.lower().replace("&", " and "))
    return " ".join(w for w in s.split() if w not in FILLER)


# Chinese, Japanese, Korean and Thai: a few letters already make a whole name, often with the branch after it.
DENSE = re.compile("[\u0e00-\u0e7f\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")


def same_name(a: str, b: str) -> bool:
    """Both already through norm()."""
    if not a or not b:
        return False
    if a == b:
        return True
    if min(len(a), len(b)) > 4 and (a in b or b in a):
        return True
    if DENSE.search(a) and DENSE.search(b):
        a, b = sorted((a.replace(" ", ""), b.replace(" ", "")), key=len)
        if b.startswith(a) and len(a) > 1 or len(a) > 2 and a in b:
            return True
    return difflib.SequenceMatcher(None, a, b).ratio() > 0.82


# ---- OpenStreetMap ---------------------------------------------------------------------------

def fetch_osm(south: float, west: float, north: float, east: float) -> tuple[list, list]:
    """(open, closed) food places as (normalized name, lat, lng), in a box and 300 m around it. In quarters
    when the box is big: one answer for a whole city region takes too long."""
    if north - south > 0.5 or east - west > 0.5:
        la, lo = (south + north) / 2, (west + east) / 2
        parts = [fetch_osm(*b) for b in ((south, west, la, lo), (south, lo, la, east), (la, west, north, lo), (la, lo, north, east))]
        return [x for p in parts for x in p[0]], [x for p in parts for x in p[1]]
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
    return check_list(rows, is_open, gone, "OpenStreetMap lists it as closed.")


# ---- Cities and counties that publish who serves food ------------------------------------------

def overlaps(a: tuple, b: tuple) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def _points(found, name: str, lat: str = "latitude", lng: str = "longitude") -> list:
    return [(norm(x.get(name)), float(x[lat]), float(x[lng])) for x in found if x.get(name) and float(x.get(lat) or 0)]


def fetch_clark() -> tuple[list, list]:
    """Everyone with a permit to serve food."""
    url = ("https://gis.clark.wa.gov/arcgisfed2/rest/services/MapCatalog/PublicHealth/MapServer/0/query?"
           + urllib.parse.urlencode({"where": "1=1", "outFields": "FACILITY_NAME", "outSR": "4326", "f": "json"}))
    return [(norm(f["attributes"]["FACILITY_NAME"]), f["geometry"]["y"], f["geometry"]["x"])
            for f in _atp(url, 60)["features"] if f.get("geometry")], []


def fetch_nyc() -> tuple[list, list]:
    """Restaurants in the health department's inspection results. It drops the ones that closed."""
    q = {"$select": "camis,dba,latitude,longitude", "$group": "camis,dba,latitude,longitude", "$limit": 60000}
    return _points(_atp("https://data.cityofnewyork.us/resource/43nn-pn8j.json?" + urllib.parse.urlencode(q), 90), "dba"), []


def fetch_chicago(today: dt.date | None = None) -> tuple[list, list]:
    """Each business's last food inspection: open, or "Out of Business"."""
    since = ((today or dt.date.today()) - dt.timedelta(days=3 * 365)).isoformat()
    q = {"$select": "license_,dba_name,latitude,longitude,results,inspection_date", "$order": "inspection_date", "$limit": 100000,
         "$where": f"inspection_date > '{since}' and latitude is not null"}
    last = {(x.get("license_"), x["dba_name"]): x for x in
            _atp("https://data.cityofchicago.org/resource/4ijn-s7e5.json?" + urllib.parse.urlencode(q), 120)}
    gone = [x for x in last.values() if x.get("results") == "Out of Business"]
    sure = [x for x in last.values() if x.get("results") in ("Pass", "Pass w/ Conditions", "Fail")]
    return _points(sure, "dba_name"), _points(gone, "dba_name")


# name -> (south, west, north, east), how to get (open, closed), fewest entries a whole list has, who says so
LISTS = {
    "clark": ((45.50, -122.80, 46.07, -122.24), fetch_clark, 1000, None),
    "nyc": ((40.49, -74.27, 40.92, -73.68), fetch_nyc, 15000, None),
    "chicago": ((41.64, -87.95, 42.03, -87.52), fetch_chicago, 8000, "Chicago's food inspectors found it out of business."),
}
_lists: dict[str, tuple[list, list]] = {}


def fetch_list(name: str) -> tuple[list, list]:
    if name not in _lists:
        _, fetch, least, _ = LISTS[name]
        is_open, gone = fetch()
        if len(is_open) < least:
            raise RuntimeError("the list looks incomplete")
        _lists[name] = is_open, gone
    return _lists[name]


def check_list(rows: list[dict], is_open: list, gone: list = (), note: str | None = None) -> list[dict]:
    o, g, out = Near(is_open), Near(gone), []
    for r in rows:
        n = norm(r["name"])
        if o.has(n, r["lat"], r["lng"]):
            out.append({"id": r["id"], "result": "open", "note": None})
        elif g.has(n, r["lat"], r["lng"]):
            out.append({"id": r["id"], "result": "closed", "note": note})
    return out


# ---- Chains' own lists -----------------------------------------------------------------------

ATP = "https://data.alltheplaces.xyz/runs/latest.json"
# How the name starts, after norm() -> AllThePlaces' file, without the country ("starbucks" is starbucks_us, starbucks_jp...).
CHAINS = {
    "starbucks": "starbucks", "subway": "subway", "mcdonalds": "mcdonalds", "dominos": "dominos_pizza",
    "burger king": "burger_king", "taco bell": "taco_bell", "wendys": "wendys", "papa murphys": "papa_murphys",
    "pizza hut": "pizza_hut", "kfc": "kfc", "chipotle": "chipotle", "panda express": "panda_express",
    "papa johns": "papa_johns", "little caesars": "little_caesars", "jimmy johns": "jimmy_johns", "arbys": "arbys",
    "popeyes": "popeyes", "five guys": "five_guys", "panera": "panera_bread", "dairy queen": "dairy_queen",
    "mod pizza": "mod_pizza", "qdoba": "qdoba", "baskin robbins": "baskin_robbins", "chickfila": "chick_fil_a",
    "wingstop": "wingstop", "crumbl": "crumbl_cookies", "red robin": "red_robin", "applebees": "applebees",
    "ihop": "ihop", "dennys": "dennys", "olive garden": "olive_garden", "jamba": "jamba_juice", "dutch bros": "dutch_bros",
    "sonic drivein": "sonic_drivein", "einstein bros": "einstein_bros",
    # Canada
    "barburrito": "barburrito", "fat bastard burrito": "fat_bastard_burrito", "mary browns": "mary_browns", "mr sub": "mr_sub",
    "mucho burrito": "mucho_burrito", "pita pit": "pita_pit", "quesada": "quesada", "second cup": "second_cup",
    "thai express": "thai_express", "country style": "country_style", "booster juice": "booster_juice",
    # Japan
    "マクドナルド": "mcdonalds", "スターバックス": "starbucks", "ケンタッキー": "kfc", "モスバーガー": "mos_burger",
    "mos burger": "mos_burger", "デニーズ": "dennys", "ドミノピザ": "dominos_pizza", "サブウェイ": "subway",
    "松屋": "matsuya", "ドトール": "doutor", "doutor": "doutor", "coco壱番屋": "coco_ichibanya",
    "カレーハウス coco壱番屋": "coco_ichibanya", "丸亀製麺": "marugame", "スシロー": "sushiro", "くら寿司": "kura_sushi",
    "無添くら寿司": "kura_sushi", "かっぱ寿司": "kappa_sushi", "リンガーハット": "ringer_hut", "ロイヤルホスト": "royal_host",
    "ミスタードーナツ": "mister_donut", "mister donut": "mister_donut", "ほっともっと": "hotto_motto", "プロント": "pronto",
    "フレッシュネスバーガー": "freshness_burger", "サーティワン": "baskin_robbins",
    # Elsewhere in Asia and Oceania
    "麥當勞": "mcdonalds", "星巴克": "starbucks", "肯德基": "kfc", "必勝客": "pizza_hut", "漢堡王": "burger_king",
    "達美樂": "dominos_pizza", "路易莎": "louisa_coffee", "louisa": "louisa_coffee", "摩斯漢堡": "mos_burger",
    "大快活": "fairwood", "nandos": "nandos", "swensens": "swensens", "grilld": "grilld", "donut king": "donut_king",
    "gloria jeans": "gloria_jeans", "el jannah": "el_jannah", "bakers delight": "bakers_delight", "chatime": "chatime",
}
CHAINS = {norm(k): v for k, v in CHAINS.items()}
_run: dict = {}
_chain_files: dict[str, list] = {}


def _atp(url: str, timeout: int) -> dict:
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
        return json.load(r)


def chain_files(chain: str, countries: set[str]) -> list[str]:
    """Which of the newest run's files cover the chain in these countries."""
    if not _run:
        run = _atp(ATP, 30)
        _run["at"] = run["output_url"].rsplit("/", 1)[0] + "/output/"
        _run["files"] = {x["spider"] for x in _atp(run["stats_url"], 90)["results"] if x["features"]}
    out = []
    for f in _run["files"]:
        if f == chain:
            out.append(f)
        elif f.startswith(chain + "_") and (cc := f[len(chain) + 1 :].split("_")) and all(len(c) == 2 for c in cc):
            if countries & {c.upper() for c in cc}:
                out.append(f)
    return out


def fetch_chain(file: str) -> list[tuple[float, float]]:
    """Where the chain says it has restaurants. Empty if there is no usable file."""
    if file not in _chain_files:
        try:
            _chain_files[file] = [tuple(f["geometry"]["coordinates"][1::-1]) for f in _atp(f"{_run['at']}{file}.geojson", 60)["features"]
                                  if (f.get("geometry") or {}).get("type") == "Point" and "end_date" not in f["properties"]]
        except Exception:
            _chain_files[file] = []
    return _chain_files[file]


def starts(name: str, chain: str) -> bool:
    return name == chain or name.startswith(chain if DENSE.search(chain) else chain + " ")


def check_chains(rows: list[dict]) -> list[dict]:
    mine = collections.defaultdict(list)
    for r in rows:
        n = norm(r["name"])
        for start, chain in CHAINS.items():
            if starts(n, start):
                mine[chain].append(r)
                break
    mine = {c: v for c, v in mine.items() if sum(not is_weak(r) for r in v) >= 5}
    files = {c: chain_files(c, {r.get("country") or "US" for r in v}) for c, v in mine.items()}
    with concurrent.futures.ThreadPoolExecutor(6) as pool:
        list(pool.map(fetch_chain, {f for v in files.values() for f in v}))
    out = []
    for chain, places in mine.items():
        grid = collections.defaultdict(list)
        for f in files[chain]:
            for la, lo in _chain_files[f]:
                grid[(int(la * 200), int(lo * 150))].append((la, lo))
        dense = DENSE.search("".join(r["name"] for r in places)) is not None

        def listed(r: dict) -> bool:
            a, b = int(r["lat"] * 200), int(r["lng"] * 150)
            return any(math.hypot((la - r["lat"]) * 111_320, (lo - r["lng"]) * 111_320 * math.cos(math.radians(la))) < (150 if dense else 400)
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


# ---- Foursquare Open Source Places ------------------------------------------------------------

FSQ_CATALOG = "https://catalog.h3-hub.foursquare.com/iceberg"
# Flags people raise in Foursquare's Placemaker tools that it hasn't settled yet.
FSQ_DOUBT = ("closed", "doesnt_exist", "delete")


def fetch_fsq(con, token: str, south: float, west: float, north: float, east: float) -> list[dict]:
    """Every Foursquare place in the box (all kinds: names are matched against ours). Needs FSQ_TOKEN."""
    con.execute("INSTALL iceberg; LOAD iceberg;")
    quoted = token.strip().replace("'", "''")
    con.execute(f"CREATE OR REPLACE SECRET fsq_secret (TYPE ICEBERG, TOKEN '{quoted}')")
    con.execute(f"ATTACH IF NOT EXISTS 'places' AS fsq (TYPE iceberg, SECRET fsq_secret, ENDPOINT '{FSQ_CATALOG}')")
    cur = con.execute(
        """SELECT fsq_place_id, name, latitude, longitude, date_closed, date_refreshed, CAST(unresolved_flags AS VARCHAR)
           FROM fsq.datasets.places_os
           WHERE latitude BETWEEN ? AND ? AND longitude BETWEEN ? AND ?""",
        [south, north, west, east],
    )
    return [{"id": i, "name": n, "lat": la, "lng": lo, "closed": (c or "")[:10] or None, "refreshed": (r or "")[:10] or None,
             "flags": f or ""} for i, n, la, lo, c, r, f in cur.fetchall() if la is not None and lo is not None]


def _fsq_doubted(f: dict) -> bool:
    return any(x in f["flags"] for x in FSQ_DOUBT)


def check_fsq(rows: list[dict], fsq: list[dict], today: dt.date | None = None) -> list[dict]:
    """closed: Foursquare marked it closed (and has no open entry of the same name there).
    lapsed: someone flagged it closed or not there, or a place that came from Foursquare is gone from its list.
    open:   a place from another source that Foursquare also has, refreshed within a year and not flagged."""
    today = today or dt.date.today()
    year_ago = (today - dt.timedelta(days=365)).isoformat()
    by_id = {f["id"]: f for f in fsq}
    grid: dict[tuple[int, int], list[dict]] = collections.defaultdict(list)
    for f in fsq:
        f["n"] = norm(f["name"])
        grid[(int(f["lat"] * 400), int(f["lng"] * 300))].append(f)

    def nearby(r: dict) -> list[dict]:
        n, dense = norm(r["name"]), DENSE.search(r["name"] or "") is not None
        a, b = int(r["lat"] * 400), int(r["lng"] * 300)
        return [f for i in (-1, 0, 1) for j in (-1, 0, 1) for f in grid.get((a + i, b + j), ())
                if same_name(f["n"], n)
                and math.hypot((f["lat"] - r["lat"]) * 111_320, (f["lng"] - r["lng"]) * 111_320 * math.cos(math.radians(f["lat"])))
                < (120 if dense else 250)]

    # Overture keeps Foursquare's own id for the places it took from it. "Gone from its list" only means
    # something when those ids are found for most of them (so a change of id format can't fault them all).
    mine = [r for r in rows if r["source"] == "Foursquare" and r.get("record")]
    ids_work = bool(mine) and sum(r["record"] in by_id for r in mine) >= 0.8 * len(mine)

    out = []
    for r in rows:
        own = by_id.get(r.get("record")) if r["source"] == "Foursquare" else None
        found = ([own] if own else []) + [f for f in nearby(r) if f is not own]
        if not found:
            if r["source"] == "Foursquare" and ids_work:
                out.append({"id": r["id"], "result": "lapsed", "note": "Foursquare no longer lists it."})
            continue
        live = [f for f in found if not f["closed"] and not _fsq_doubted(f)]
        if not live:
            dates = sorted(f["closed"] for f in found if f["closed"])
            if dates:
                when = dt.date.fromisoformat(dates[-1])
                out.append({"id": r["id"], "result": "closed", "note": f"Foursquare marked it closed in {when:%B %Y}."})
            else:
                out.append({"id": r["id"], "result": "lapsed", "note": "Someone told Foursquare it has closed or isn't there."})
        elif r["source"] != "Foursquare" and any((f["refreshed"] or "") >= year_ago for f in live):
            out.append({"id": r["id"], "result": "open", "note": None})
    return out
