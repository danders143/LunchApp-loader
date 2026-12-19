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
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

import duckdb

import checks

S3_BUCKET = "overturemaps-us-west-2"
BATCH = 400

# Everything that serves food: restaurants, casual eateries (delis, bakeries,
# food trucks, cafes...), coffee/juice spots, and the bars that are really pubs.
FOOD_FILTER = """
  taxonomy.hierarchy[1] = 'food_and_drink'
  AND (
    taxonomy.hierarchy[2] IN ('restaurant', 'casual_eatery', 'non_alcoholic_beverage_venue')
    OR taxonomy.primary IN ('pub', 'irish_pub', 'gastropub', 'brewpub', 'sports_bar',
                            'bar_and_grill_restaurant', 'beer_garden', 'tapas_bar')
  )
  AND coalesce(operating_status, 'open') = 'open'
  AND coalesce(confidence, 0) >= 0.4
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


def extract(con: duckdb.DuckDBPyConnection, release: str, cells: list[dict]) -> list[dict]:
    south, west, north, east = box(cells)
    ids = ", ".join(f"({c['row']}, {c['col']})" for c in cells)
    path = f"s3://{S3_BUCKET}/release/{release}/theme=places/type=place/*"
    sql = f"""
      WITH src AS (
        SELECT * FROM read_parquet('{path}', hive_partitioning = 1)
        WHERE bbox.xmin BETWEEN {west - 0.001} AND {east + 0.001}
          AND bbox.ymin BETWEEN {south - 0.001} AND {north + 0.001}
          AND {FOOD_FILTER}
      )
      SELECT
        id,
        names.primary AS name,
        taxonomy.primary AS category,
        basic_category,
        taxonomy.hierarchy AS hierarchy,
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
        sources[1].dataset AS source
      FROM src
      WHERE (floor(ST_Y(geometry) / {SQUARE})::INT, floor((ST_X(geometry) + 180) / {SQUARE})::INT) IN ({ids})
    """
    cur = con.execute(sql)
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row)) for row in cur.fetchall()]


def run_checks(api: Api, cells: list[dict], rows: list[dict], licenses: list[dict] | None) -> None:
    """Looks every place up elsewhere. A source that is down keeps its findings from last time."""
    ids = [c["id"] for c in cells]

    def save(source: str, found: list[dict]) -> None:
        for i in range(0, max(len(found), 1), 2000):
            api.call({"action": "checks", "cells": ids, "source": source, "reset": i == 0, "rows": found[i : i + 2000]})
        n = {k: sum(f["result"] == k for f in found) for k in ("open", "closed", "lapsed")}
        print(f"  {source}: {n}")

    try:
        save("osm", checks.check_osm(rows, *checks.fetch_osm(*box(cells))))
    except Exception as e:
        print(f"  osm skipped: {type(e).__name__}", file=sys.stderr)
    if licenses and any((r["region"] or "").endswith("OR") for r in rows):
        try:
            save("olcc", checks.check_olcc(rows, licenses))
        except Exception as e:
            print(f"  olcc skipped: {type(e).__name__}", file=sys.stderr)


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

    failures = 0
    for n, group in enumerate(groups, 1):
        started = time.time()
        ids = [c["id"] for c in group]
        try:
            rows = extract(con, release, group)
            upserted = 0
            for i in range(0, len(rows), BATCH):
                upserted += api.call({"action": "upsert", "release": release, "rows": rows[i : i + BATCH]})["upserted"]
            run_checks(api, group, rows, licenses)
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
