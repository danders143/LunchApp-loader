"""Same-name matching, and two sources that give a verdict of their own:

  olcc  Oregon liquor licenses (data.oregon.gov, public): active, or ran out.
  chain The chains' own lists of restaurants, as collected by AllThePlaces (CC0).

What everything else says is in evidence.py and lists.py, and what it is worth in score.py. Google and Apple are not
used: their terms don't allow keeping their data. The app's server looks one place up when somebody reports it
(`report` function): keep the name matching there in step with this one.
"""
from __future__ import annotations

import collections
import concurrent.futures
import datetime as dt
import difflib
import functools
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
GROCERY = "grocery_store"  # what the app calls every one of them, so one tap filters them all
GAS, CORNER = "gas_station", "convenience_store"  # "Gas and convenience" in the app, off until somebody turns it on
APART = {GROCERY, GAS, CORNER}  # not restaurants: what is measured and known about restaurants doesn't go for them
SUPERMARKETS = "supermarket|grocery"
GROCERS = f"{SUPERMARKETS}|greengrocer|convenience|health_food|frozen_food|wholesale"  # what volunteers call a grocery store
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


@functools.lru_cache(500_000)
def letters(s: str) -> int:
    """Which letters a name has, as bits."""
    m = 0
    for c in s:
        m |= 1 << (ord(c) & 63)
    return m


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
    if 2 * min(len(a), len(b)) <= 0.82 * (len(a) + len(b)):
        return False  # too different in length to get there
    if bin(letters(a) ^ letters(b)).count("1") > 0.18 * (len(a) + len(b)):
        return False  # each letter only one of them has is a miss, and there may be this many
    m = difflib.SequenceMatcher(None, a, b)
    return m.quick_ratio() > 0.82 and m.ratio() > 0.82  # quick_ratio is never below ratio


# ---- OpenStreetMap ---------------------------------------------------------------------------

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


# ---- Chains' own lists -----------------------------------------------------------------------

ATP = "https://data.alltheplaces.xyz/runs/history.json"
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


def newest_run() -> dict:
    """The newest run that is whole. In December 2026 the "latest" one had an empty list of its files."""
    runs = sorted(_atp(ATP, 60), key=lambda r: r["run_id"], reverse=True)
    for run in runs[:5]:
        try:
            files = {x["spider"] for x in _atp(run["stats_url"], 90)["results"] if x["features"]}
        except (OSError, ValueError, KeyError):
            continue
        if len(files) > 1000:
            return {"at": run["output_url"].rsplit("/", 1)[0] + "/output/", "files": files}
    raise RuntimeError("no usable run of AllThePlaces")


def chain_files(chain: str, countries: set[str]) -> list[str]:
    """Which of the newest run's files cover the chain in these countries."""
    if not _run:
        _run.update(newest_run())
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
