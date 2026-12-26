"""Cleans up Overture's places before they are saved: wrong spots, doubles, and bars that serve food.

Nothing is deleted. A double keeps its row and points at the one that stays (`same_as`).
"""
from __future__ import annotations

import collections
import difflib
import functools
import math
import re
import unicodedata
import urllib.parse

from checks import CORNER, GAS, GROCERY, Near, is_weak, norm, same_name

# ---- Which places serve food ------------------------------------------------------------------

# Bars, breweries and lounges often are restaurants too ("Fuel Bistro & Wine" is a wine bar), so they
# are all loaded and the app's food types tell them apart. These only count if the name says food:
NEEDS_FOOD_NAME = {"winery", "wine_tasting_room", "distillery", "cidery", "hookah_bar", "cigar_bar", "airport_lounge"}
FOOD_WORDS = (r"\b(restaurants?|restaurante|ristorante|bistro|grill|kitchen|eatery|diner|caf[eé]|pizza|pizzeria|taqueria|tacos?"
              r"|cantina|trattoria|steakhouse|bbq|barbecue|sushi|teriyaki|ramen|noodles?|pho|deli(?:catessen)?|burgers?|bakery|pub|tavern"
              r"|sandwich(?:es)?)\b")
FOOD_NAME = re.compile(FOOD_WORDS, re.I)
NOT_FOOD_NAME = re.compile(
    r"\b(equipment|supply|supplies|cabinets?|remodel\w*|designs?|catering|cater\w*|insurance|foundation|wholesale"
    r"|distribut\w*|pet|dog|play|grooming|repair|installation|consult\w*|appliances?|showroom|tours?)\b", re.I)


def serves_food(name: str, category: str | None) -> bool:
    if category in NEEDS_FOOD_NAME:
        return bool(FOOD_NAME.search(name))
    if category in (None, "food_and_drink"):  # no real category: only the name can tell
        return bool(FOOD_NAME.search(name)) and not NOT_FOOD_NAME.search(name)
    return True


KINDS = [("coffee_shop", r"coffee|espresso|roasters"), ("pizza_restaurant", r"pizza|pizzeria"), ("bakery", r"bakery|donuts?"),
         ("sushi_restaurant", r"sushi"), ("mexican_restaurant", r"tacos?|taqueria|cantina|mexican"), ("delicatessen", r"deli(?:catessen)?"), ("sandwich_shop", r"sandwich(?:es)?"),
         ("burger_restaurant", r"burgers?"), ("cafe", r"caf[eé]"), ("pub", r"pub|tavern|brew\w*|tap ?house"),
         ("noodle_shop", r"ramen|noodles?|pho"), ("barbecue_restaurant", r"bbq|barbecue")]


def kind(name: str, labels: str, known: set) -> str:
    """Overture's word for a Foursquare category ("Dining and Drinking > Restaurant > Mexican Restaurant")."""
    for last in re.findall(r"([^>\[\],']+?)\s*(?=[\],']|$)", labels):
        word = re.sub(r"[^a-z]+", "_", plain(last)).strip("_")
        word = {"pizzeria": "pizza_restaurant", "burger_joint": "burger_restaurant", "bbq_joint": "barbecue_restaurant"}.get(word, word)
        if word in known and word != "restaurant":
            return word
    return next((k for k, words in KINDS if re.search(rf"\b({words})\b", name, re.I)), "restaurant")


# Shops whose name says they also make food are places to eat ("Woodland Corner Store and Deli" is a convenience store in Overture).
SHOPS_WITH_FOOD = {"convenience_store", "gas_station", "fueling_station", "truck_gas_station", "grocery_store", "market", "supermarket",
                   "food_and_beverage_store", "specialty_foods_store", "health_food_store", "butcher_shop", "liquor_store"}


def called(name: str) -> str:
    """The kind of food place a name speaks of."""
    return next((k for k, words in KINDS if re.search(rf"\b({words})\b", name, re.I)), "restaurant")


def misfiled(places: list[dict], listed: list) -> list[dict]:
    """Places to eat under another trade: the name says food, and it is a shop, or a list of restaurants has it at that spot."""
    near, out = Near(listed), []
    for p in places:
        if FOOD_NAME.search(p["name"]) and not NOT_FOOD_NAME.search(p["name"]) and (
                p["category"] in SHOPS_WITH_FOOD or near.has(norm(p["name"]), p["lat"], p["lng"])):
            out.append({**p, "category": called(p["name"]), "basic_category": None})
    return out


# Tills, pumps and counters that carry a grocery store's name or kind, and corner shops.
NOT_GROCERY = re.compile(r"\b(fuel|gas|pharmacy|money|atm|bank|liquor|smoke|tobacco|vape|vitamins?|supplements?|convenience|min(?:i|it|ute)[ -]?mart|wines?|butane|brokerage|pantry|liquidators"
                         r"|7-?eleven|floral|distribut\w*|wholesale|warehouse|headquarters|office|hoa|catering|delivery)\b", re.I)


def groceries(places: list[dict], supermarkets: list) -> list[dict]:
    """Grocery stores, all under one name. `supermarkets`: OpenStreetMap's, for the ones Overture has under something wider."""
    near = Near(supermarkets)
    return [{**p, "category": GROCERY, "basic_category": None} for p in places
            if not NOT_GROCERY.search(p["name"]) and (p["what"] == "grocery" or near.has(norm(p["name"]), p["lat"], p["lng"]))]


# Drugstores, dollar stores, tills and tanks that Overture has as a convenience store or gas station.
NOT_STOP = re.compile(r"\b(pharmacy|drugs?(?:tore)?|walgreens|rite ?aid|cvs|dollar|atm|bitcoin|coinme|money|bank|smoke|tobacco|vape|cigar\w*|cannabis|liquor|paddle"
                      r"|propane|heating|lubricants?|distribut\w*|wholesale|headquarters|corporate|office|repair|towing|tires?|car ?wash|laundr\w*|storage"
                      r"|vending|redbox|charg\w+|parking|marina|airport|aviation|construction|equipment)\b", re.I)


def stops(places: list[dict]) -> list[dict]:
    """Gas stations and convenience stores. The pumps and the shop behind them are one stop: the better known one stays."""
    out: list[dict] = []
    grid = collections.defaultdict(list)
    for p in sorted(places, key=lambda p: (-len(p["backers"]), -(p["confidence"] or 0), p["id"])):
        if NOT_STOP.search(p["name"]):
            continue
        p = {**p, "category": CORNER if p["category"] == CORNER else GAS, "basic_category": None}
        a, b, k = int(p["lat"] * 1000), int(p["lng"] * 700), address_key(p["address"], p["postcode"])
        same = next((q for i in (-1, 0, 1) for j in (-1, 0, 1) for q in grid[(a + i, b + j)]
                     if (m := meters((p["lat"], p["lng"]), (q["lat"], q["lng"]))) < 40
                     or m < 120 and k and k == address_key(q["address"], q["postcode"])), None)
        if same is None:
            grid[(a, b)].append(p)
            out.append(p)
        elif p["category"] == GAS:
            same["category"] = GAS
    return out


# ---- Names ------------------------------------------------------------------------------------

LEGAL = re.compile(r"[\s,]+(l\.?l\.?c|inc|corp|ltd|co inc)\.?$", re.I)


def real_name(name: str, brand: str | None, source: str | None) -> str:
    """The name on the sign. Chain lists often give the branch ("Tigard 3") and the chain only as the
    brand; company registers give "J & Suh Corporation Dba Peachwave Frozen Yogurt"."""
    name = " ".join(name.split())
    if source == "AllThePlaces" and brand and not same_words(brand, name):
        return brand
    if m := re.search(r"\bdba\b[\s:]+(.{3,})$", name, re.I):
        name = m[1]
    return LEGAL.sub("", name) or name


def same_words(a: str, b: str) -> bool:
    a, b = (re.sub(r"[^a-z0-9]", "", plain(x)) for x in (a, b))
    return a[:5] in b or b in a


# ---- Addresses --------------------------------------------------------------------------------

WORDS = {
    "north": "n", "south": "s", "east": "e", "west": "w", "northeast": "ne", "northwest": "nw", "southeast": "se",
    "southwest": "sw", "street": "st", "avenue": "ave", "av": "ave", "road": "rd", "boulevard": "blvd", "drive": "dr",
    "lane": "ln", "court": "ct", "place": "pl", "highway": "hwy", "parkway": "pkwy", "terrace": "ter", "circle": "cir",
    "square": "sq", "trail": "trl", "center": "ctr", "centre": "ctr", "mount": "mt", "saint": "st", "fort": "ft",
    "junior": "jr", "crescent": "cres", "loop": "lp", "first": "1st", "second": "2nd", "third": "3rd", "fourth": "4th",
    "fifth": "5th", "sixth": "6th", "seventh": "7th", "eighth": "8th", "ninth": "9th", "tenth": "10th",
}
UNIT = re.compile(r"(?:\b(?:suite|ste|unit|apt|bldg|building|space|spc|room|rm|floor|fl|shop)\b\.?\s*#?\s*|#\s*)([a-z0-9-]+)\b.*$")


def plain(s: str) -> str:
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()


@functools.lru_cache(200_000)
def address_key(address: str | None, postcode: str | None) -> tuple[str, str, str] | None:
    """(house number, street, postcode), written one way: '1214 SW Scotton Way Ste 117' -> ('1214', 'sw scotton way', …)"""
    m = re.match(r"\s*(\d+[a-z]?)\s+(.+)", plain((address or "").split(",")[0]))
    zip_ = re.split(r"[-\s]", (postcode or "").strip().lower())[0] if re.match(r"\d{5}", postcode or "") else (postcode or "").strip().lower()
    if not m or not zip_:
        return None
    words = re.sub(r"[^a-z0-9 ]", " ", UNIT.sub("", m[2])).split()
    street = " ".join(WORDS.get(w, w) for w in words)
    return (m[1], street, zip_) if street else None


@functools.lru_cache(100_000)
def unit(address: str | None) -> str | None:
    m = UNIT.search(plain(address or ""))
    return m[1].strip("-") if m else None


def meters(a: tuple[float, float], b: tuple[float, float]) -> float:
    return math.hypot((a[0] - b[0]) * 111_320, (a[1] - b[1]) * 111_320 * math.cos(math.radians(a[0])))


# ---- Wrong spots ------------------------------------------------------------------------------

def address_points(rows: list[tuple]) -> dict:
    """rows: (number, street, postcode, lat, lng). Keeps addresses that mean one spot only."""
    at = collections.defaultdict(list)
    for number, street, postcode, lat, lng in rows:
        if k := address_key(f"{number} {street}", postcode):
            at[k].append((lat, lng))
    out = {}
    for k, pts in at.items():
        mid = (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))
        if max(meters(mid, p) for p in pts) < 250:
            out[k] = mid
    return out


def fix_spots(places: list[dict], points: dict, confirmed: set[str] = frozenset()) -> int:
    """Moves places that sit far from their own address. `confirmed`: seen on the map where they are."""
    n = 0
    for p in places:
        spot = points.get(address_key(p["address"], p["postcode"]))
        if spot and p["id"] not in confirmed and 500 < meters((p["lat"], p["lng"]), spot) < 60_000:
            p["lat"], p["lng"] = round(spot[0], 6), round(spot[1], 6)
            n += 1
    return n


# ---- Doubles ----------------------------------------------------------------------------------

def phone(p: dict) -> str:
    return re.sub(r"\D", "", p["phone"] or "")[-10:]


def site(p: dict) -> str:
    return re.sub(r"^www\.", "", urllib.parse.urlsplit(p["website"] or "").netloc.lower())


@functools.lru_cache(100_000)
def short(name: str) -> str:
    return norm(name)


@functools.lru_cache(200_000)
def alike(a: str, b: str) -> bool:
    return same_name(a, b)


@functools.lru_cache(200_000)
def close_name(a: str, b: str) -> bool:
    """"Flying Pie" and "Flying Pie Pizzeria", but not a food cart and the yard it stands in
    ("Tita's Kitchen - Portland Mercado")."""
    a, b = sorted((a, b), key=len)
    return len(a) > 4 and (b + " ").startswith(a + " ") or difflib.SequenceMatcher(None, a, b).ratio() > 0.82


def is_double(a: dict, b: dict) -> bool:
    """Whether two entries are the same restaurant. They are near each other or share an address."""
    na, nb = short(a["name"]), short(b["name"])
    ka, kb = address_key(a["address"], a["postcode"]), address_key(b["address"], b["postcode"])
    ua, ub = unit(a["address"]), unit(b["address"])
    same_phone = len(phone(a)) >= 8 and phone(a) == phone(b)
    if not na or not nb:
        return False
    if ka and ka == kb:
        if ua and ub and ua != ub and not same_phone:
            return False  # two shops in one building
        if na == nb or (same_phone and alike(na, nb)) or (close_name(na, nb) and (is_weak(a) or is_weak(b))):
            return True
        # A chain's own list, named after the branch.
        return "AllThePlaces" in (a["source"], b["source"]) and bool(site(a)) and site(a) == site(b)
    if na == nb or (same_phone and alike(na, nb)):
        if ka and kb:  # two of a chain across the street from each other stay two
            return same_phone and ka[0] == kb[0]
        return same_phone or meters((a["lat"], a["lng"]), (b["lat"], b["lng"])) < 60
    return False


def rank(p: dict) -> tuple:
    """The entry that stays: a better source, then the surer and the more complete one."""
    return (not is_weak(p), p["category"] == GROCERY, p["source"] != "AllThePlaces", p["category"] not in (None, "restaurant", "food_and_drink", "bar"),
            bool(p["phone"]) + bool(p["website"]) + bool(unit(p["address"])), p["confidence"] or 0, p["id"])


def mark_doubles(places: list[dict]) -> int:
    """Sets same_as on all but the best entry of each restaurant."""
    near, at = collections.defaultdict(list), collections.defaultdict(list)
    for p in places:
        p["same_as"] = None
        near[(int(p["lat"] * 250), int(p["lng"] * 250))].append(p)  # about 450 by 300 m
        if k := address_key(p["address"], p["postcode"]):
            at[k].append(p)
    n = 0
    for p in sorted(places, key=rank, reverse=True):
        if p["same_as"]:
            continue
        i, j = int(p["lat"] * 250), int(p["lng"] * 250)
        others = [q for di in (-1, 0, 1) for dj in (-1, 0, 1) for q in near.get((i + di, j + dj), ())]
        for q in others + at.get(address_key(p["address"], p["postcode"]), []):
            if q is not p and not q["same_as"] and rank(q) < rank(p) and is_double(p, q):
                q["same_as"] = p["id"]
                n += 1
    return n
