"""Collects what is known about each place, everywhere in the world and for free:

  backers  Overture's bridge files: every company whose data stands behind a place, not just the one shown.
  before   Overture's previous release: was the place there already.
  osm      OpenStreetMap (ODbL, only compared with): is it mapped, and when did somebody last look.
           Read from OpenStreetMap US's weekly file; Overpass only for places tagged as gone.
  fsq      Foursquare's Open Source Places (Apache 2.0): closing dates, flags, last refresh.

score.py turns this into one number.
"""
from __future__ import annotations

import collections
import concurrent.futures
import datetime as dt
import functools
import json
import math
import re
import time
import urllib.parse
import urllib.request

import checks
import tidy

BUCKET = "s3://overturemaps-us-west-2"
OSM_FILE = "https://data.openstreetmap.us/layercake/pois.parquet"
FSQ_CATALOG = "https://catalog.h3-hub.foursquare.com/iceberg"
FSQ_DOUBT = ("closed", "doesnt_exist", "delete")
PROVIDERS = ["meta", "foursquare", "microsoft", "brightquery", "alltheplaces", "dac", "uberall", "pinmeto"]
# Overture's name for a place's main source -> its bridge file
OWN = {"meta": "meta", "Foursquare": "foursquare", "Microsoft": "microsoft", "BrightQuery": "brightquery",
       "AllThePlaces": "alltheplaces", "DAC": "dac", "Uberall": "uberall", "PinMeTo": "pinmeto"}

COLUMNS = {
    "id": "id", "name": "names.primary", "category": "taxonomy.primary", "basic_category": "basic_category",
    "confidence": "confidence", "address": "addresses[1].freeform", "locality": "addresses[1].locality",
    "region": "addresses[1].region", "postcode": "addresses[1].postcode", "country": "addresses[1].country",
    "phone": "phones[1]", "website": "websites[1]", "brand": "brand.names.primary", "lat": "ST_Y(geometry)",
    "lng": "ST_X(geometry)", "source": "sources[1].dataset", "record": "sources[1].record_id",
    "updated": "left(sources[1].update_time, 10)", "status": "operating_status",
}
# Everything that serves food: restaurants, casual eateries (delis, bakeries, food trucks, cafes...), coffee and
# juice spots, and bars and breweries, which are often restaurants too. tidy.serves_food() leaves out the rest.
FOOD = "(taxonomy.hierarchy[1] = 'food_and_drink' OR taxonomy.primary = 'pizza_delivery_service') AND coalesce(confidence, 0) >= 0.4"
# Restaurants that Overture has under another trade ("Tomo Sushi" as a legal service): only with a food word.
OTHER = f"NOT coalesce(({FOOD}), false) AND coalesce(confidence, 0) >= 0.6 AND regexp_matches(lower(names.primary), '{tidy.FOOD_WORDS}')"
# Grocery stores, for lunch from the shelf or the deli counter. Overture has many of them under something wider (Trader
# Joe's is a "specialty foods store" or just "shopping"): those only when OpenStreetMap has them as a supermarket.
GROCERY = "list_contains(taxonomy.hierarchy, 'grocery_store') AND coalesce(confidence, 0) >= 0.6"
MAYBE_GROCERY = """taxonomy.primary IN ('shopping', 'food_and_beverage_store', 'specialty_foods_store', 'health_food_store', 'market',
  'supermarket', 'discount_store', 'department_store', 'superstore', 'warehouse_club_store', 'wholesale_grocer') AND coalesce(confidence, 0) >= 0.6"""
STOP = "taxonomy.primary IN ('gas_station', 'fueling_station', 'truck_gas_station', 'convenience_store') AND coalesce(confidence, 0) >= 0.6"
WHAT = (f"CASE WHEN {FOOD} THEN 'food' WHEN {GROCERY} THEN 'grocery' WHEN {STOP} THEN 'stop' WHEN {MAYBE_GROCERY} THEN 'maybe grocery' "
        "ELSE 'other' END")
OPEN = "coalesce(operating_status, 'open') = 'open' AND names.primary IS NOT NULL"


def within(box: tuple, margin: float = 0.001) -> str:
    """One box at a time: with several in one query, DuckDB can't skip the rest of the world."""
    s, w, n, e = box
    return f"bbox.xmin BETWEEN {w - margin} AND {e + margin} AND bbox.ymin BETWEEN {s - margin} AND {n + margin}"


def dicts(cur) -> list[dict]:
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row)) for row in cur.fetchall()]


AROUND = 0.25  # also read this far around the boxes: a place can sit miles from its own address (ingest.relocate)


def read_places(con, release: str, before: str | None, boxes: list[tuple], wanted: list[str] = ()) -> None:
    """Tables `src` (this release's food places in the boxes, and the `wanted` ones whatever they are), `backers` and `before`."""
    path = f"read_parquet('{BUCKET}/release/{{}}/theme=places/type=place/*', hive_partitioning = 1)"
    fields = ", ".join(f'{v} AS "{k}"' for k, v in COLUMNS.items())
    select = f"SELECT {fields}, {WHAT} AS what, regexp_matches(lower(names.primary), '{tidy.FOOD_WORDS}') AS says_food FROM {path.format(release)}"
    con.execute(f"CREATE OR REPLACE TABLE src AS {select} LIMIT 0")
    con.execute("CREATE OR REPLACE TABLE before (id VARCHAR)")
    con.execute("CREATE OR REPLACE TABLE backers (id VARCHAR, provider VARCHAR, record VARCHAR, up VARCHAR)")

    asked = ", ".join("'" + i.replace("'", "") + "'" for i in wanted) or "''"

    def places(box: tuple) -> None:
        own = con.cursor()  # one connection, several readers
        own.execute(f"INSERT INTO src {select} WHERE {within(box, AROUND)} AND {OPEN} "
                    f"AND (({FOOD}) OR ({OTHER}) OR ({GROCERY}) OR ({MAYBE_GROCERY}) OR ({STOP}) OR id IN ({asked}))")
        if before:
            own.execute(f"INSERT INTO before SELECT id FROM {path.format(before)} WHERE {within(box, AROUND)} AND confidence >= 0.4")

    started = time.time()
    with concurrent.futures.ThreadPoolExecutor(6) as pool:
        list(pool.map(places, boxes))
    # A place on the line between two boxes came twice, and the rest of the release before isn't needed.
    con.execute("CREATE OR REPLACE TABLE src AS SELECT * FROM src QUALIFY row_number() OVER (PARTITION BY id) = 1")
    con.execute("CREATE OR REPLACE TABLE before AS SELECT DISTINCT id FROM before WHERE id IN (SELECT id FROM src)")
    print(f"  {con.execute('SELECT count(*) FROM src').fetchone()[0]} places read in {time.time() - started:.0f}s", flush=True)

    def read(p: str) -> None:
        started = time.time()
        own = con.cursor()
        own.execute(f"""INSERT INTO backers SELECT id, '{p}', max_by(record_id, update_time), left(max(update_time), 10)
            FROM read_parquet('{BUCKET}/bridgefiles/{release}/provider={p}/theme=places/type=place/*.parquet', hive_partitioning = 1)
            WHERE id IN (SELECT id FROM src) GROUP BY id""")
        print(f"  who {p} backs: {time.time() - started:.0f}s", flush=True)

    with concurrent.futures.ThreadPoolExecutor(5) as pool:
        list(pool.map(read, PROVIDERS))


def rows_in(con, box: tuple, what: str = "food") -> list[dict]:
    """The places in a box ("food", "misfiled", "groceries", "stops" or "all"), each with `backers` ({provider: last update}), `fsq_id` and `prev`."""
    s, w, n, e = box
    where = {"food": "s.what = 'food'", "misfiled": "s.what <> 'food' AND s.says_food",
             "groceries": "s.what IN ('grocery', 'maybe grocery')", "stops": "s.what = 'stop'", "all": "true"}[what]
    rows = dicts(con.execute(f"""
      SELECT s.*, b.id IS NOT NULL AS prev,
        k.up, k.fsq_id
      FROM src s LEFT JOIN before b USING (id)
      LEFT JOIN (SELECT id, list(provider || ' ' || coalesce(up, '')) AS up, max(record) FILTER (provider = 'foursquare') AS fsq_id
                 FROM backers GROUP BY id) k USING (id)
      WHERE {where} AND s.lat >= ? AND s.lat < ? AND s.lng >= ? AND s.lng < ?""", [s, n, w, e]))
    for r in rows:
        up = dict(x.split(" ", 1) for x in r.pop("up") or [])
        own = OWN.get(r["source"])
        if own and own not in up:
            up[own] = r["updated"] or ""
        r["backers"] = up
        r["name"] = tidy.real_name(r["name"], r["brand"], r["source"])
    return rows if what != "food" else [r for r in rows if tidy.serves_food(r["name"], r["category"])]


# ---- Finding the same restaurant elsewhere -----------------------------------------------------

@functools.lru_cache(400_000)
def norm(s: str) -> str:
    return checks.norm(s)


class Near:
    """Entries with `names` (normalized), `lat`, `lng`: finds the nearest one with the same name."""

    def __init__(self, items):
        self.grid = collections.defaultdict(list)
        for x in items:
            self.grid[(int(x["lat"] * 400), int(x["lng"] * 300))].append(x)

    def all(self, name: str, lat: float, lng: float, within: float = 160) -> list[dict]:
        a, b, out = int(lat * 400), int(lng * 300), []
        for i in (-1, 0, 1):
            for j in (-1, 0, 1):
                for x in self.grid.get((a + i, b + j), ()):
                    m = math.hypot((x["lat"] - lat) * 111_320, (x["lng"] - lng) * 111_320 * math.cos(math.radians(lat)))
                    if m < within and any(checks.same_name(y, name) for y in x["names"]):
                        out.append((m, x))
        return [x for _, x in sorted(out, key=lambda t: t[0])]

    def find(self, name: str, lat: float, lng: float, within: float = 160) -> dict | None:
        found = self.all(name, lat, lng, within)
        return found[0] if found else None


def points(found) -> Near:
    """From a list of (name, lat, lng)."""
    return Near({"names": [n], "lat": la, "lng": lo} for x, la, lo in found if (n := norm(x)))


# ---- OpenStreetMap ---------------------------------------------------------------------------

def fetch_osm(con, box: tuple) -> list[dict]:
    rows = dicts(con.execute(f"""
      SELECT name[1] AS name, shop, alt_name, brand, names, check_date, check_dates, CAST(timestamp AS VARCHAR) AS ts,
             (bbox.xmin + bbox.xmax) / 2 AS lng, (bbox.ymin + bbox.ymax) / 2 AS lat
      FROM read_parquet('{OSM_FILE}') WHERE {within(box, 0.003)} AND name IS NOT NULL
        AND (amenity IN ('{checks.EATS.replace("|", "','")}') OR shop IN ('{f"{checks.SHOPS}|{checks.GROCERS}".replace("|", "','")}'))"""))
    for r in rows:
        said = {r["name"], r["brand"], *(r.pop("alt_name") or []), *(z for v in (r.pop("names") or {}).values() for z in v or [])}
        r["names"] = [n for x in said if x and (n := norm(x))]
        r["checked"] = max([x for x in [r.pop("check_date"), *(r.pop("check_dates") or {}).values()] if x and re.match(r"20\d\d", x)], default=None)
    return rows


_silent = 0  # how many areas in a row got no answer


def fetch_osm_gone(box: tuple) -> list[tuple]:
    """Places volunteers tagged as closed ("disused:amenity"). A bonus: the score does without when the public servers
    are too busy, and after two areas without an answer the rest of the run doesn't ask."""
    global _silent
    if _silent >= 2:
        return []
    s, w, n, e = box
    q = f"""[out:json][timeout:25];nwr({s},{w},{n},{e})[~"^({checks.GONE}):(amenity|shop)$"~"{checks.EATS}|{checks.SHOPS}|{checks.SUPERMARKETS}"];out tags center;"""
    for url in checks.OVERPASS:
        try:
            req = urllib.request.Request(url, data=urllib.parse.urlencode({"data": q}).encode(), headers=checks.UA)
            with urllib.request.urlopen(req, timeout=30) as r:
                found = checks.split_osm(json.load(r)["elements"])[1]
            _silent = 0
            return found
        except Exception:
            time.sleep(1)
    _silent += 1
    print("  OpenStreetMap's closed tags: no answer", flush=True)
    return []


# ---- Foursquare ------------------------------------------------------------------------------

def open_fsq(con, token: str) -> None:
    con.execute("INSTALL iceberg; LOAD iceberg;")
    con.execute("CREATE OR REPLACE SECRET fsq_secret (TYPE ICEBERG, TOKEN '{}')".format(token.strip().replace("'", "''")))
    con.execute(f"ATTACH IF NOT EXISTS 'places' AS fsq (TYPE iceberg, SECRET fsq_secret, ENDPOINT '{FSQ_CATALOG}')")


def fetch_fsq(con, box: tuple) -> list[dict]:
    """Foursquare's food places in the box, and its own entries behind ours whatever their kind."""
    s, w, n, e = box
    rows = dicts(con.execute("""
      SELECT fsq_place_id AS id, name, latitude AS lat, longitude AS lng, left(CAST(date_closed AS VARCHAR), 10) AS closed,
             left(CAST(date_refreshed AS VARCHAR), 10) AS refreshed, left(CAST(date_created AS VARCHAR), 10) AS created,
             coalesce(CAST(unresolved_flags AS VARCHAR), '') AS flags, CAST(fsq_category_labels AS VARCHAR) AS kinds,
             address, locality, region, postcode, country, tel AS phone, website
      FROM fsq.datasets.places_os WHERE latitude BETWEEN ? AND ? AND longitude BETWEEN ? AND ? AND name IS NOT NULL
        AND (regexp_matches(CAST(fsq_category_labels AS VARCHAR), 'Dining and Drinking|Food|Nightlife')
             OR fsq_place_id IN (SELECT record FROM backers WHERE provider = 'foursquare'))""",
                             [s - 0.003, n + 0.003, w - 0.003, e + 0.003]))
    for f in rows:
        f["names"] = [norm(f["name"])]
        f["doubted"] = any(x in f["flags"] for x in FSQ_DOUBT)
    return rows


def missing(rows: list[dict], fsq: list[dict], today: dt.date) -> list[dict]:
    """Restaurants only Foursquare's own file has, refreshed within a year, in the shape of ours. About one in four is
    really there, so ingest.py keeps only those that score as sure by themselves (OpenStreetMap or an official list
    has them too)."""
    ours = Near({"names": [norm(r["name"])], "lat": r["lat"], "lng": r["lng"]} for r in rows)
    known_kinds = {r["category"] for r in rows}
    own = {r["fsq_id"] for r in rows}
    out, taken = [], set()
    for f in fsq:
        if f["closed"] or f["doubted"] or f["id"] in own or years(f["refreshed"], today) > 1 or "Dining and Drinking" not in (f["kinds"] or ""):
            continue
        spot = (f["names"][0], round(f["lat"], 3), round(f["lng"], 3))
        if not f["names"][0] or spot in taken or ours.find(f["names"][0], f["lat"], f["lng"], 250):
            continue
        kind = tidy.kind(f["name"], f["kinds"], known_kinds)
        if not tidy.serves_food(f["name"], kind):
            continue
        taken.add(spot)
        out.append({"id": f"fsq-{f['id']}", "name": tidy.real_name(f["name"], None, "Foursquare"), "category": kind, "basic_category": None,
                    "confidence": 0.77, "brand": None, "source": "Foursquare", "record": f["id"], "updated": f["refreshed"], "status": None,
                    "what": "food", "prev": False, "fsq_id": f["id"], "backers": {"foursquare": f["refreshed"] or ""}, "added": True,
                    **{k: f[k] for k in ("address", "locality", "region", "postcode", "country", "phone", "website", "lat", "lng")}})
    return out


# ---- Putting it together ----------------------------------------------------------------------

def attach(rows: list[dict], osm: list[dict], fsq: list[dict] | None, gone: list[tuple] = ()) -> None:
    """Adds to each place: `osm` and `osm_gone`, `fsq` (closed, doubted or live, with dates) and `replaced`."""
    on_map, off_map = Near(osm), Near({"names": [n], "lat": la, "lng": lo} for n, la, lo in gone if n)
    by_id = {f["id"]: f for f in fsq or []}
    around = Near(fsq or [])
    at = collections.defaultdict(list)
    for r in rows:
        r["n"] = norm(r["name"])
        r["osm"] = on_map.find(r["n"], r["lat"], r["lng"])
        r["osm_gone"] = r["osm"] is None and bool(gone) and off_map.find(r["n"], r["lat"], r["lng"]) is not None
        r["fsq"] = None
        if fsq:
            own = by_id.get(r["fsq_id"])
            found = ([own] if own else []) + [f for f in around.all(r["n"], r["lat"], r["lng"], 120) if f is not own]
            # Reopened or moved under a new entry of the same name: the live one counts.
            live = [f for f in found if not f["closed"] and not f["doubted"]]
            if live:
                r["fsq"] = {"state": "live", "date": max(f["refreshed"] or "" for f in live), "other": any(f is not own for f in live)}
            elif dates := [f["closed"] for f in found if f["closed"]]:
                r["fsq"] = {"state": "closed", "date": max(dates)}
            elif found:
                r["fsq"] = {"state": "doubted", "date": None}
        r["_k"], r["_u"] = tidy.address_key(r["address"], r["postcode"]), tidy.unit(r["address"])
        if r["_k"]:
            at[r["_k"]].append(r)
    for r in rows:
        r["replaced"] = len(r["backers"]) < 3 and any(
            q is not r and q["_u"] == r["_u"] and q["prev"] and (len(q["backers"]) >= 3 or len(q["backers"]) == 2 and q["osm"])
            and not checks.same_name(q["n"], r["n"])
            and (q["category"] in checks.APART) == (r["category"] in checks.APART)  # a coffee bar inside a supermarket
            for q in at.get(r["_k"], ()))


def years(date: str | None, today: dt.date) -> float:
    """How long ago, 9 when unknown. Dates may stop at the month or year."""
    m = re.match(r"(\d{4})(?:-(\d{2}))?", date or "")
    return 9.0 if not m else max(0.0, min(9.0, today.year + today.month / 12 - int(m[1]) - (int(m[2]) if m[2] else 6) / 12))
