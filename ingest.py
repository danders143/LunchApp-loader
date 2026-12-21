#!/usr/bin/env python3
"""Pull food places from the latest Overture Maps release with DuckDB and sync
them into Supabase, one fixed map square (0.25 degrees) at a time.

Runs in GitHub Actions (see .github/workflows/ingest.yml):
  * monthly on the 25th for every square (picks up the newest Overture release)
  * on demand for new squares when a user sets a pin somewhere new

Squares are the same for everyone and nothing here says where a pin is. Still, the log only shows counts.

Writes go through the `ingest` Supabase Edge Function, authenticated with the
workflow's GitHub OIDC token, so no database password is stored anywhere.

Manual run (e.g. from a Mac when Actions is unavailable):
  INGEST_FUNCTION_URL=https://<ref>.supabase.co/functions/v1/ingest INGEST_KEY=<key> \
    python ingest.py --mode pending
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

import duckdb

import checks
import tidy

S3_BUCKET = "overturemaps-us-west-2"
BATCH = 400

# Everything that serves food: restaurants, casual eateries (delis, bakeries, food trucks, cafes...),
# coffee and juice spots, and bars and breweries, which are often restaurants too. tidy.serves_food()
# then leaves out the few that aren't, like a distillery without a kitchen.
FOOD_FILTER = """
  (taxonomy.hierarchy[1] = 'food_and_drink' OR taxonomy.primary = 'pizza_delivery_service')
  AND coalesce(operating_status, 'open') = 'open'
  AND coalesce(confidence, 0) >= 0.4
  AND names.primary IS NOT NULL
"""


# Restaurants that Overture has under another trade ("Tomo Sushi" as a legal service).
OTHER_FILTER = """
  coalesce(taxonomy.hierarchy[1], '') <> 'food_and_drink' AND coalesce(taxonomy.primary, '') <> 'pizza_delivery_service'
  AND coalesce(operating_status, 'open') = 'open'
  AND coalesce(confidence, 0) >= 0.6
  AND names.primary IS NOT NULL
"""


def latest_release() -> str:
    url = f"https://{S3_BUCKET}.s3.amazonaws.com/?list-type=2&prefix=release/&delimiter=/"
    with urllib.request.urlopen(url, timeout=30) as r:
        xml = r.read().decode()
    releases = sorted(re.findall(r"<Prefix>release/([0-9]{4}-[0-9]{2}-[0-9]{2}\.[0-9]+)/</Prefix>", xml))
    if not releases:
        raise RuntimeError("no Overture releases found")
    return releases[-1]


class Api:
    def __init__(self, function_url: str):
        self.url = function_url
        self._token: str | None = None
        self._token_at = 0.0

    def _oidc(self) -> str:
        # GitHub OIDC tokens last ~5 minutes; refresh every 4.
        if self._token and time.time() - self._token_at < 240:
            return self._token
        req_url = os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"] + "&audience=lunchapp-ingest"
        req = urllib.request.Request(
            req_url, headers={"Authorization": f"Bearer {os.environ['ACTIONS_ID_TOKEN_REQUEST_TOKEN']}"}
        )
        with urllib.request.urlopen(req, timeout=30) as r:
            self._token = json.load(r)["value"]
        self._token_at = time.time()
        return self._token

    def _auth(self) -> dict:
        # Local / manual runs use an ingest key (stored only as a hash in Supabase);
        # GitHub Actions uses its OIDC token.
        key = os.environ.get("INGEST_KEY")
        return {"x-ingest-key": key} if key else {"x-github-oidc": self._oidc()}

    def call(self, payload: dict) -> dict:
        data = json.dumps(payload).encode()
        for attempt in range(4):
            req = urllib.request.Request(
                self.url,
                data=data,
                method="POST",
                headers={"Content-Type": "application/json", **self._auth()},
            )
            try:
                with urllib.request.urlopen(req, timeout=120) as r:
                    return json.load(r)
            except urllib.error.HTTPError as e:
                body = e.read().decode()[:300]
                if e.code < 500 or attempt == 3:
                    raise RuntimeError(f"ingest {payload.get('action')} failed: {e.code} {body}") from e
            except urllib.error.URLError:
                if attempt == 3:
                    raise
            time.sleep(2 ** attempt)
        raise RuntimeError("unreachable")


SQUARE = 0.25


def south_west(cell: dict) -> tuple[float, float]:
    return cell["row"] * SQUARE, cell["col"] * SQUARE - 180


def blocks(cells: list[dict]) -> list[list[dict]]:
    """Neighboring squares together (up to 4 by 4), so each source is asked once for all of them."""
    out: dict[tuple[int, int], list[dict]] = {}
    for c in cells:
        out.setdefault((c["row"] // 4, c["col"] // 4), []).append(c)
    return list(out.values())


def box(cells: list[dict]) -> tuple[float, float, float, float]:
    """south, west, north, east"""
    sw = [south_west(c) for c in cells]
    return min(a for a, _ in sw), min(b for _, b in sw), max(a for a, _ in sw) + SQUARE, max(b for _, b in sw) + SQUARE


def extract(con: duckdb.DuckDBPyConnection, release: str, cells: list[dict], which: str = FOOD_FILTER) -> list[dict]:
    south, west, north, east = box(cells)
    ids = ", ".join(f"({c['row']}, {c['col']})" for c in cells)
    path = f"s3://{S3_BUCKET}/release/{release}/theme=places/type=place/*"
    sql = f"""
      WITH src AS (
        SELECT * FROM read_parquet('{path}', hive_partitioning = 1)
        WHERE bbox.xmin BETWEEN {west - 0.001} AND {east + 0.001}
          AND bbox.ymin BETWEEN {south - 0.001} AND {north + 0.001}
          AND {which}
      )
      SELECT
        id,
        names.primary AS name,
        taxonomy.primary AS category,
        basic_category,
        confidence,
        addresses[1].freeform AS address,
        addresses[1].locality AS locality,
        addresses[1].region AS region,
        addresses[1].postcode AS postcode,
        addresses[1].country AS country,
        phones[1] AS phone,
        websites[1] AS website,
        brand.names.primary AS brand,
        ST_Y(geometry) AS lat,
        ST_X(geometry) AS lng,
        sources[1].dataset AS source,
        sources[1].record_id AS record,
        left(sources[1].update_time, 10) AS updated,
        operating_status AS status
      FROM src
      WHERE (floor(ST_Y(geometry) / {SQUARE})::INT, floor((ST_X(geometry) + 180) / {SQUARE})::INT) IN ({ids})
    """
    cur = con.execute(sql)
    cols = [d[0] for d in cur.description]
    rows = [dict(zip(cols, row)) for row in cur.fetchall()]
    for r in rows:
        r["name"] = tidy.real_name(r["name"], r["brand"], r["source"])
    return rows if which != FOOD_FILTER else [r for r in rows if tidy.serves_food(r["name"], r["category"])]


def address_points(con: duckdb.DuckDBPyConnection, release: str, cells: list[dict], rows: list[dict]) -> dict:
    """Where the places' addresses are, from Overture's address map (about 40 countries)."""
    keys = {(k[0], k[2]) for r in rows if (k := tidy.address_key(r["address"], r["postcode"]))}
    if not keys:
        return {}
    south, west, north, east = box(cells)
    con.execute("CREATE OR REPLACE TEMP TABLE wanted AS SELECT unnest(?) AS number, unnest(?) AS zip",
                [[k[0] for k in keys], [k[1] for k in keys]])
    path = f"s3://{S3_BUCKET}/release/{release}/theme=addresses/type=address/*"
    return tidy.address_points(con.execute(f"""
      SELECT a.number, a.street, a.postcode, ST_Y(a.geometry), ST_X(a.geometry)
      FROM read_parquet('{path}', hive_partitioning = 1) a
      WHERE a.bbox.xmin BETWEEN {west} AND {east} AND a.bbox.ymin BETWEEN {south} AND {north}
        AND a.number IS NOT NULL AND a.street IS NOT NULL AND a.postcode IS NOT NULL
        AND (lower(a.number), CASE WHEN regexp_matches(a.postcode, '^[0-9]{5}') THEN left(a.postcode, 5)
                              ELSE lower(trim(a.postcode)) END) IN (SELECT (number, zip) FROM wanted)
    """).fetchall())


def clean(con: duckdb.DuckDBPyConnection, release: str, cells: list[dict], rows: list[dict], listed: list) -> set[str]:
    """Corrects wrong spots and marks doubles. Returns the places another source also has."""
    near = checks.Near(listed)
    confirmed = {r["id"] for r in rows if near.has(checks.norm(r["name"]), r["lat"], r["lng"])}
    points = optional("addresses", lambda: address_points(con, release, cells, rows)) or {}
    print(f"  {tidy.fix_spots(rows, points, confirmed)} moved to their address, {tidy.mark_doubles(rows)} doubles")
    return confirmed


# Central Tokyo has 114,000 food places in one square, and the free database holds about 700,000 in all.
MOST = 10000


def leave_out(rows: list[dict], confirmed: set[str]) -> list[dict]:
    """Keeps the surest places of a very crowded square: confirmed ones first, then by source and confidence."""
    squares: dict[tuple, list[dict]] = {}
    for r in rows:
        squares.setdefault((r["lat"] // SQUARE, (r["lng"] + 180) // SQUARE), []).append(r)
    kept = []
    for square in squares.values():
        if len(square) > MOST:
            square.sort(key=lambda r: (r["same_as"] is not None, r["id"] not in confirmed, r["weak"], -(r["confidence"] or 0)))
            print(f"  crowded square: kept {MOST} of {len(square)}")
        kept += square[:MOST]
    ids = {r["id"] for r in kept}
    return [r for r in kept if r["same_as"] is None or r["same_as"] in ids]


def optional(what: str, fetch):
    """A source that is down is left out this time."""
    try:
        return fetch()
    except Exception as e:
        print(f"  {what} unavailable: {type(e).__name__}", file=sys.stderr)
        return None


def run_checks(api: Api, cells: list[dict], rows: list[dict], licenses: list[dict] | None, osm: tuple | None,
               local: dict[str, tuple[list, list]], fsq: list[dict] | None = None) -> None:
    """Looks every place up elsewhere. A source that is down keeps its findings from last time."""
    ids = [c["id"] for c in cells]
    confirmed: set[str] = set()

    def save(source: str, find) -> None:
        found = optional(source, find)
        if found is None:
            return
        confirmed.update(f["id"] for f in found if f["result"] == "open")
        for i in range(0, max(len(found), 1), 2000):
            api.call({"action": "checks", "cells": ids, "source": source, "reset": i == 0, "rows": found[i : i + 2000]})
        n = {k: sum(f["result"] == k for f in found) for k in ("open", "closed", "lapsed")}
        print(f"  {source}: {n}")

    if osm:
        save("osm", lambda: checks.check_osm(rows, *osm))
    for name, found in local.items():
        save(name, lambda: checks.check_list(rows, *found, checks.LISTS[name][3]))
    if licenses and any((r["region"] or "").endswith("OR") for r in rows):
        save("olcc", lambda: checks.check_olcc(rows, licenses))
    save("chain", lambda: checks.check_chains(rows))
    if fsq:
        save("fsq", lambda: checks.check_fsq(rows, fsq))
    if osm:
        save("old", lambda: checks.check_old(rows, confirmed))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["all", "pending"], default="all")
    ap.add_argument("--release", default="")
    args = ap.parse_args()

    api = Api(os.environ["INGEST_FUNCTION_URL"])
    release = args.release or latest_release()
    print(f"Overture release: {release}")

    cells = api.call({"action": "cells", "mode": args.mode})["cells"]
    groups = blocks(cells)
    print(f"{len(cells)} squares to sync, in {len(groups)} blocks")

    con = duckdb.connect()
    con.execute("INSTALL spatial; LOAD spatial; INSTALL httpfs; LOAD httpfs;")
    con.execute("SET s3_region = 'us-west-2'; SET enable_progress_bar = false;")

    licenses = None
    if cells:
        try:
            licenses = checks.fetch_olcc()
        except Exception as e:
            print(f"Oregon licenses unavailable: {e}", file=sys.stderr)

    # Foursquare's open places, once for the whole run (Apache 2.0; FSQ_TOKEN is the owner's free Places Portal token).
    fsq_all = None
    if cells and os.environ.get("FSQ_TOKEN"):
        started = time.time()
        try:
            fsq_all = checks.fetch_fsq(con, os.environ["FSQ_TOKEN"], *box(cells))
        except Exception as e:  # the message, never the token
            print(f"  fsq unavailable: {type(e).__name__}: {str(e).replace(os.environ['FSQ_TOKEN'], '***')[:300]}", file=sys.stderr)
        print(f"Foursquare: {len(fsq_all or [])} places in {time.time() - started:.0f}s")

    background = concurrent.futures.ThreadPoolExecutor(1)
    failures = 0
    for n, group in enumerate(groups, 1):
        started = time.time()
        ids = [c["id"] for c in group]
        try:
            # The slowest part runs alongside the rest.
            waiting = background.submit(checks.fetch_osm, *box(group))
            rows = extract(con, release, group)
            osm = optional("osm", waiting.result)
            local = {name: found for name, (where, *_) in checks.LISTS.items() if checks.overlaps(box(group), where)
                     and (found := optional(name, lambda: checks.fetch_list(name)))}
            listed = (osm[0] if osm else []) + [x for found in local.values() for x in found[0]]
            if listed:
                rows += tidy.misfiled(extract(con, release, group, OTHER_FILTER), listed)
            confirmed = clean(con, release, group, rows, listed)
            for r in rows:
                r["weak"] = checks.is_weak(r)
            rows = leave_out(rows, confirmed)
            upserted = 0
            for i in range(0, len(rows), BATCH):
                upserted += api.call({"action": "upsert", "release": release, "rows": rows[i : i + BATCH]})["upserted"]
            south, west, north, east = box(group)
            fsq = [f for f in fsq_all if south - 0.01 <= f["lat"] <= north + 0.01 and west - 0.01 <= f["lng"] <= east + 0.01] if fsq_all else None
            run_checks(api, group, rows, licenses, osm, local, fsq)
            removed = api.call({"action": "finish", "cells": ids, "release": release})["removed"]
            print(f"block {n}: {len(group)} squares, {upserted} places, {removed} removed in {time.time() - started:.1f}s")
        except Exception as e:  # keep going with the others
            failures += 1
            print(f"block {n} FAILED: {type(e).__name__}", file=sys.stderr)
            try:
                api.call({"action": "fail", "cells": ids, "error": str(e)})
            except Exception:
                pass
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
