"""Somebody told us a place is missing ("Missing a place?" in the app). Looks for it in the free sources, whatever they file it
under and however unsure they are, so that nobody has to add it by hand.

What is found becomes `wanted`: from then on every refresh takes it along, with a little more trust (score.ASKED), and the
score still decides whether it shows. OpenStreetMap can only say that a place is there (its license): then the name is
the person's own and the spot comes from Overture's address map. The log only shows counts.
"""
from __future__ import annotations

import collections
import datetime as dt
import difflib
import math
import re

import checks
import evidence
import tidy

REACH = 0.4  # degrees of latitude around the (rounded) pin the report came from
EATERY = "food_and_drink"


def alike(asked: str, name: str) -> bool:
    """Both already through norm(). Stricter than checks.same_name: here people type, and nothing else narrows it down."""
    if not asked or not name:
        return False
    if asked == name or difflib.SequenceMatcher(None, asked, name).ratio() > 0.85:
        return True
    a, b = sorted((asked, name), key=len)
    return len(a) >= 6 and f" {a} " in f" {b} "


def street(address: str | None) -> tuple[str, str] | None:
    """('620', 'goerig st'), without a postcode: people don't type it."""
    k = tidy.address_key((address or "").strip(), "x")
    return k[:2] if k else None


def around(ask: dict) -> tuple[float, float, float, float]:
    wide = min(2.0, REACH / max(0.2, math.cos(math.radians(ask["lat"]))))
    return ask["lat"] - REACH, ask["lng"] - wide, ask["lat"] + REACH, ask["lng"] + wide


def best(ask: dict, found: list[dict]) -> dict | None:
    """The one that was most likely meant: at the street that was given, food, known for sure, near."""
    name, at = checks.norm(ask["name"]), street(ask.get("address"))
    fits = []
    for p in found:
        n = checks.norm(p["name"])
        if not alike(name, n):
            continue
        food = p.get("top") == EATERY or p.get("category") in tidy.SHOPS_WITH_FOOD or bool(tidy.FOOD_NAME.search(p["name"]))
        if not food and n != name:
            continue  # another trade needs the very same name
        there = at is not None and street(p.get("address")) == at
        if at and street(p.get("address")) and not there and n != name:
            continue
        far = tidy.meters((ask["lat"], ask["lng"]), (p["lat"], p["lng"]))
        fits.append(((there, n == name, food, round(p.get("confidence") or 0, 1), -far), p))
    return max(fits, key=lambda f: f[0])[1] if fits else None


def in_overture(con, release: str, ask: dict) -> list[dict]:
    s, w, n, e = around(ask)
    words = sorted(checks.norm(ask["name"]).split(), key=len)
    if not words:
        return []
    return evidence.dicts(con.execute(f"""
      SELECT id, names.primary AS name, taxonomy.primary AS category, taxonomy.hierarchy[1] AS top, confidence, addresses[1].freeform AS address,
             ST_Y(geometry) AS lat, ST_X(geometry) AS lng
      FROM read_parquet('{evidence.BUCKET}/release/{release}/theme=places/type=place/*', hive_partitioning = 1)
      WHERE bbox.xmin BETWEEN {w} AND {e} AND bbox.ymin BETWEEN {s} AND {n} AND {evidence.OPEN} AND coalesce(confidence, 0) >= 0.2
        AND regexp_replace(strip_accents(lower(names.primary)), '[^\\w ]', '', 'g') LIKE '%' || ? || '%'""", [tidy.plain(words[-1]) or words[-1]]))


def on_the_map(con, release: str, ask: dict) -> dict | None:
    """OpenStreetMap has it, and the address that was given is really there."""
    at, name = street(ask.get("address")), checks.norm(ask["name"])
    if not at:
        return None
    s, w, n, e = around(ask)
    spots = [o for o in evidence.fetch_osm(con, (s, w, n, e)) if any(name == x or alike(name, x) for x in o["names"])]
    if not spots:
        return None
    rows = con.execute(f"""
      SELECT number, street, postcode, ST_Y(geometry), ST_X(geometry)
      FROM read_parquet('{evidence.BUCKET}/release/{release}/theme=addresses/type=address/*', hive_partitioning = 1)
      WHERE bbox.xmin BETWEEN {w} AND {e} AND bbox.ymin BETWEEN {s} AND {n} AND lower(number) = ?""", [at[0]]).fetchall()
    for number, road, postcode, lat, lng in rows:
        if street(f"{number} {road}") == at and any(tidy.meters((lat, lng), (o["lat"], o["lng"])) < 250 for o in spots):
            return {"id": f"usr-{ask['id']}", "name": " ".join(ask["name"].split())[:80], "category": tidy.called(ask["name"]),
                    "address": f"{number} {road}".title(), "postcode": postcode, "lat": round(lat, 6), "lng": round(lng, 6)}
    return None


def look(con, release: str, ask: dict, today: dt.date, fsq_on: bool) -> dict | None:
    if p := best(ask, in_overture(con, release, ask)):
        return {"id": p["id"], "name": p["name"], "category": None if p["top"] == EATERY else tidy.called(p["name"]), "lat": p["lat"], "lng": p["lng"]}
    if fsq_on:
        live = [{**f, "top": EATERY if "Dining and Drinking" in (f["kinds"] or "") else None} for f in evidence.fetch_fsq(con, around(ask))
                if not f["closed"] and not f["doubted"] and evidence.years(f["refreshed"], today) <= 3]
        if f := best(ask, live):
            return {"id": f"fsq-{f['id']}", "name": f["name"], "category": tidy.kind(f["name"], f["kinds"] or "", {k for k, _ in tidy.KINDS}),
                    **{k: f[k] for k in ("address", "locality", "region", "postcode", "country", "phone", "website", "lat", "lng")}}
    return on_the_map(con, release, ask)


def answer(con, api, mode: str, release: str, today: dt.date, fsq_on: bool) -> None:
    asks = api.call({"action": "missing", "mode": mode})["asks"]
    told = collections.Counter()
    for ask in asks:
        try:
            place = look(con, release, ask, today, fsq_on)
        except Exception as e:
            print(f"  one report couldn't be looked up: {type(e).__name__}", flush=True)
            continue  # it waits for the next run
        told["found" if place else "not found"] += 1
        api.call({"action": "answered", "id": ask["id"], "place": place})
    if asks:
        print(f"Reported as missing: {dict(told)}", flush=True)


def wanted_rows(wanted: list[dict], rows: list[dict], everything: list[dict], mine) -> list[dict]:
    """Marks the reported places among `rows`, and returns those that the usual rules leave out."""
    have, there = {r["id"]: r for r in rows}, {r["id"]: r for r in everything}
    out = []
    for w in wanted:
        if r := have.get(w["id"]):
            r["asked"] = True
        elif r := there.get(w["id"]):
            out.append({**r, "category": w["category"] or tidy.called(r["name"]), "basic_category": None, "asked": True})
        elif re.match(r"fsq-|usr-", w["id"]) and mine(w):
            fsq = w["id"][4:] if w["id"].startswith("fsq-") else None
            out.append({**{k: w.get(k) for k in ("address", "locality", "region", "postcode", "country", "phone", "website")},
                        "id": w["id"], "name": w["name"], "category": w["category"] or tidy.called(w["name"]), "lat": w["lat"], "lng": w["lng"],
                        "basic_category": None, "confidence": 0.77, "brand": None, "source": "Foursquare" if fsq else "People", "record": fsq,
                        "updated": None, "status": None, "what": "food", "prev": False, "fsq_id": fsq,
                        "backers": {"foursquare": ""} if fsq else {}, "asked": True})
    return out
