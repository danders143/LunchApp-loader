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
import collections
import concurrent.futures
import datetime as dt
import json
import math
import os
import re
import sys
import time
import urllib.parse
import urllib.request

import duckdb

import checks
import evidence
import lists
import lookup
import score
import tidy

S3_BUCKET = "overturemaps-us-west-2"
BATCH = 400

def releases() -> tuple[str, str | None]:
    """The newest Overture release and the one before it. Overture keeps two online."""
    url = f"https://{S3_BUCKET}.s3.amazonaws.com/?list-type=2&prefix=release/&delimiter=/"
    with urllib.request.urlopen(url, timeout=30) as r:
        xml = r.read().decode()
    found = sorted(re.findall(r"<Prefix>release/([0-9]{4}-[0-9]{2}-[0-9]{2}\.[0-9]+)/</Prefix>", xml))
    if not found:
        raise RuntimeError("no Overture releases found")
    return found[-1], found[-2] if len(found) > 1 else None


def connect() -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    con.execute("INSTALL spatial; LOAD spatial; INSTALL httpfs; LOAD httpfs;")
    con.execute("SET s3_region = 'us-west-2'; SET enable_progress_bar = false; SET http_retries = 5;")
    return con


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


def address_points(con: duckdb.DuckDBPyConnection, release: str, area: tuple, rows: list[dict]) -> dict:
    """Where the places' addresses are, from Overture's address map (about 40 countries)."""
    keys = {(k[0], k[2]) for r in rows if (k := tidy.address_key(r["address"], r["postcode"]))}
    if not keys:
        return {}
    south, west, north, east = area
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
    points = optional("addresses", lambda: address_points(con, release, box(cells), rows)) or {}
    print(f"  {tidy.fix_spots(rows, points, confirmed)} moved to their address, {tidy.mark_doubles(rows)} doubles")
    return confirmed


FAR = 0.35  # degrees around an area where its places' addresses may be


def relocate(con: duckdb.DuckDBPyConnection, release: str, area: tuple) -> int:
    """Puts places back at their own address before anything looks at the map around them. Foursquare had a food truck of
    Woodland, Washington 18 miles away, so nothing confirmed it and its own town never showed it. Not for places that
    OpenStreetMap has where they are."""
    s, w, n, e = area
    wide = (s - FAR, w - FAR, n + FAR, e + FAR)
    near = (s - evidence.AROUND, w - evidence.AROUND, n + evidence.AROUND, e + evidence.AROUND)
    rows = [r for r in evidence.rows_in(con, near, "all") if r["address"] and r["postcode"]]
    points = address_points(con, release, wide, rows)
    off = [r for r in rows if (at := points.get(tidy.address_key(r["address"], r["postcode"]))) and 2000 < tidy.meters((r["lat"], r["lng"]), at) < 80_000]
    if not off:
        return 0
    seen = evidence.Near(evidence.fetch_osm(con, near))
    moved = [(*points[tidy.address_key(r["address"], r["postcode"])], r["id"]) for r in off if not seen.find(checks.norm(r["name"]), r["lat"], r["lng"])]
    if moved:
        con.executemany("UPDATE src SET lat = ?, lng = ? WHERE id = ?", [(round(a, 6), round(b, 6), i) for a, b, i in moved])
    return len(moved)


# Central Tokyo has 114,000 food places in one square, and the free database holds about 700,000 in all.
MOST = 10000
GROCERS, MARKETS = checks.GROCERS.split("|"), checks.SUPERMARKETS.split("|")


def leave_out(rows: list[dict]) -> list[dict]:
    """Keeps the surest places of a very crowded square."""
    squares: dict[tuple, list[dict]] = {}
    for r in rows:
        squares.setdefault((r["lat"] // SQUARE, (r["lng"] + 180) // SQUARE), []).append(r)
    kept = []
    for square in squares.values():
        if len(square) > MOST:
            square.sort(key=lambda r: (r["same_as"] is not None, -r["score"]))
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


def weigh(rows: list[dict], area: tuple, licenses: list[dict] | None, today: dt.date) -> None:
    """Sets each place's `score` (log odds that it's open) and `note` (why it's doubtful). See score.py."""
    signals = score.signals(rows, today)
    for r, x in zip(rows, signals):
        r["score"], r["said"], r["doubted"], r["official"] = score.base(x) + (score.ASKED if r.get("asked") else 0), [], False, None

    def add(source: str, found: list[dict] | None) -> None:
        by = {f["id"]: f for f in found or []}
        for r in rows:
            if f := by.get(r["id"]):
                r["score"] += score.SAYS.get((source, f["result"]), 0.0)
                r["doubted"] |= f["result"] != "open"
                # A license of this year, for this name at this address. One that ran out may only mean no more alcohol.
                if source == "olcc" and f["result"] == "open":
                    r["official"] = "open"
                if f["result"] != "open" and f["note"]:
                    r["said"].append(f["note"])

    add("chain", optional("chain", lambda: checks.check_chains(rows)))
    if licenses and any((r["region"] or "").endswith("OR") for r in rows):
        add("olcc", optional("olcc", lambda: checks.check_olcc([r for r in rows if r["category"] not in checks.APART], licenses)))
    add("osm_gone", [{"id": r["id"], "result": "closed", "note": "OpenStreetMap lists it as closed."} for r in rows if r["osm_gone"]])
    for name, (where, _, _, note) in lists.LISTS.items():
        if lists.overlaps(area, where) and (found := optional(name, lambda: lists.fetch(name, area))):
            words = score.judge_list(rows, [r["score"] for r in rows], found, note)
            print(f"  {name}: {dict(collections.Counter(w[0] if w else 'no word' for w in words))}")
            for r, w in zip(rows, words):
                if w:
                    r["score"] += w[1]
                    if w[2]:
                        r["said"].append(w[2])
                    if w[3] and name not in lists.SLOW and r["official"] != "open":  # two lists: the one that has it open counts
                        r["official"] = w[0]
    settled = collections.Counter()
    for r, x in zip(rows, signals):
        z = score.settle(r["score"], x, r["official"], bool(r.get("added")), r["doubted"])
        if score.verdict(z) != score.verdict(r["score"]):
            settled[f"{score.verdict(r['score'])} to {score.verdict(z)}"] += 1
        r["score"] = z
    if settled:
        print(f"  settled by an official list: {dict(settled)}")
    for r, x in zip(rows, signals):
        r["note"] = score.reason(r, x, r["said"], today)
        r["score"] = round(max(-9.0, min(9.0, r["score"])), 2)
    # Two entries of one restaurant: the one that stays is as sure as the surer one.
    main_ = {r["id"]: r for r in rows}
    for r in rows:
        if m := main_.get(r["same_as"]):
            m["score"] = max(m["score"], r["score"])


KEEP = ("id", "name", "category", "basic_category", "confidence", "address", "locality", "region", "postcode", "country", "phone",
        "website", "brand", "lat", "lng", "source", "same_as", "weak", "score", "note", "prev")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["all", "pending", "missing"], default="all")
    ap.add_argument("--dry", action="store_true", help="score everything, write nothing, print what would show")
    args = ap.parse_args()

    api = Api(os.environ["INGEST_FUNCTION_URL"])
    release, before = releases()
    print(f"Overture releases: {release}, before it {before}")

    con, today = connect(), dt.date.today()
    fsq_on = False
    if token := os.environ.get("FSQ_TOKEN"):
        try:
            evidence.open_fsq(con, token)
            fsq_on = True
        except Exception as e:  # the message, never the token
            print(f"  Foursquare unavailable: {type(e).__name__}: {str(e).replace(token, '***')[:300]}", file=sys.stderr)
    # What people told us is missing: found ones become `wanted`, and their squares wait to be loaded again.
    if not args.dry:
        lookup.answer(con, api, args.mode, release, today, fsq_on)

    cells = api.call({"action": "cells", "mode": "all" if args.mode == "all" else "pending"})["cells"]
    wanted = api.call({"action": "wanted"})["wanted"]
    groups = blocks(cells)
    print(f"{len(cells)} squares to sync, in {len(groups)} blocks")
    if not cells:
        return 0

    started = time.time()
    evidence.read_places(con, release, before, [box(g) for g in groups], [w["id"] for w in wanted])
    print(f"Read {con.execute('SELECT count(*) FROM src').fetchone()[0]} places and who backs them in {time.time() - started:.0f}s")
    licenses = optional("Oregon licenses", checks.fetch_olcc)
    moved = [optional("addresses", lambda: relocate(con, release, box(g))) or 0 for g in groups]
    print(f"{sum(moved)} places put back at their own address, miles away")

    background = concurrent.futures.ThreadPoolExecutor(1)
    failures, seen = 0, collections.Counter()
    for n, group in enumerate(groups, 1):
        started = time.time()
        ids, area = [c["id"] for c in group], box(group)
        squares = {(c["row"], c["col"]) for c in group}
        mine = lambda r: (math.floor(r["lat"] / SQUARE), math.floor((r["lng"] + 180) / SQUARE)) in squares
        try:
            waiting = background.submit(evidence.fetch_osm_gone, area)  # the slowest part runs alongside
            rows = [r for r in evidence.rows_in(con, area) if mine(r)]
            osm = evidence.fetch_osm(con, area)
            fsq = optional("Foursquare", lambda: evidence.fetch_fsq(con, area)) if fsq_on else None
            listed = [(x, o["lat"], o["lng"]) for o in osm if o["shop"] not in GROCERS for x in o["names"]]
            markets = [(x, o["lat"], o["lng"]) for o in osm if o["shop"] in MARKETS for x in o["names"]]
            rows += tidy.misfiled([r for r in evidence.rows_in(con, area, "misfiled") if mine(r)], listed)
            have = {r["id"] for r in rows}
            grocers = tidy.groceries([r for r in evidence.rows_in(con, area, "groceries") if mine(r) and r["id"] not in have], markets)
            rows += grocers
            have |= {r["id"] for r in rows}
            rows += tidy.stops([r for r in evidence.rows_in(con, area, "stops") if mine(r) and r["id"] not in have])
            rows += lookup.wanted_rows(wanted, rows, [r for r in evidence.rows_in(con, area, "all") if mine(r)] if wanted else [], mine)
            if fsq:
                rows += [r for r in evidence.missing(rows, fsq, today) if mine(r)]
            clean(con, release, group, rows, listed + markets)
            evidence.attach(rows, osm, fsq, waiting.result())
            for r in rows:
                r["weak"] = checks.is_weak(r)
            weigh(rows, area, licenses, today)
            # What Overture doesn't have comes in only if it's sure by itself.
            new = sum(bool(r.get("added")) for r in rows)
            rows = [r for r in rows if not r.get("added") or score.chance(r["score"]) >= score.ADD and not r["same_as"]]
            kept = {r["id"] for r in rows}
            for r in rows:
                if r["same_as"] not in kept:
                    r["same_as"] = None
            rows = leave_out(rows)
            shops = collections.Counter(score.verdict(r["score"]) for r in rows if r["category"] in checks.APART and not r["same_as"])
            print(f"  shops and gas stations: {dict(shops)}")
            print(f"  {sum(bool(r.get('added')) for r in rows)} of {new} restaurants added that only Foursquare's file has")
            tally = collections.Counter(score.verdict(r["score"]) for r in rows if not r["same_as"])
            seen += tally
            upserted = 0
            if not args.dry:
                for i in range(0, len(rows), BATCH):
                    batch = [{k: r[k] for k in KEEP} for r in rows[i : i + BATCH]]
                    upserted += api.call({"action": "upsert", "release": release, "rows": batch})["upserted"]
                api.call({"action": "finish", "cells": ids, "release": release})
            print(f"block {n}: {len(group)} squares, {len(rows)} entries, {upserted} saved, {dict(tally)} in {time.time() - started:.0f}s", flush=True)
        except Exception as e:  # keep going with the others
            failures += 1
            print(f"block {n} FAILED: {type(e).__name__}: {str(e)[:200] if args.dry else ''}", file=sys.stderr)
            if not args.dry:
                try:
                    api.call({"action": "fail", "cells": ids, "error": str(e)})
                except Exception:
                    pass
    print(f"In all: {dict(seen)}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
