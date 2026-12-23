"""Fits the score to official lists, and measures how good it is, country by country.

  python calibrate.py --fit      fits new weights, tests them on countries left out, prints both (writes weights.json)
  python calibrate.py --report   measures today's weights and sends the numbers to the server (monthly)
  python calibrate.py --lists    what becomes of the places an official list has, or says closed (writes nothing)

Only totals are printed or sent, never places.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import json
import multiprocessing
import os
import sys
import time

import numpy as np

import evidence
import lists
import score
import tidy

# name -> (country, list, box). Spread over kinds of cities; a box is about a city center and its suburbs.
CITIES = {
    "Clark County": ("US", "clark", (45.55, -122.75, 45.88, -122.30)), "New York": ("US", "nyc", (40.66, -74.03, 40.78, -73.92)),
    "Chicago": ("US", "chicago", (41.80, -87.80, 42.00, -87.60)), "San Francisco": ("US", "san_francisco", (37.70, -122.52, 37.81, -122.38)),
    "Austin": ("US", "austin", (30.20, -97.85, 30.42, -97.65)), "Boston": ("US", "boston", (42.30, -71.15, 42.38, -71.02)),
    "Los Angeles": ("US", "los_angeles", (34.00, -118.40, 34.12, -118.20)), "Buffalo": ("US", "new_york_state", (43.05, -77.75, 43.22, -77.45)),
    "Montréal": ("CA", "montreal", (45.45, -73.68, 45.58, -73.52)), "Toronto": ("CA", "toronto", (43.62, -79.50, 43.75, -79.30)),
    "Vancouver": ("CA", "vancouver", (49.20, -123.23, 49.30, -123.02)), "Calgary": ("CA", "calgary", (50.95, -114.20, 51.12, -113.95)),
    "London": ("GB", "united_kingdom", (51.47, -0.20, 51.55, -0.04)), "Manchester": ("GB", "united_kingdom", (53.43, -2.32, 53.52, -2.15)),
    "Glasgow": ("GB", "united_kingdom", (55.83, -4.35, 55.90, -4.18)), "Paris": ("FR", "france", (48.83, 2.28, 48.89, 2.40)),
    "Lyon": ("FR", "france", (45.72, 4.79, 45.80, 4.92)), "Madrid": ("ES", "madrid", (40.38, -3.74, 40.48, -3.64)),
    "Hong Kong": ("HK", "hong_kong", (22.27, 114.14, 22.34, 114.22)), "Melbourne": ("AU", "victoria", (-37.86, 144.92, -37.78, 145.02)),
}
# The liquor licenses of Victoria and the sample of names in France and Spain miss many open places: `ceiling` allows for it.


def load(con, fsq_on: bool, today: dt.date, only: list[str] | None = None) -> dict[str, dict]:
    """Reads the cities one after another, and compares them on all processors."""
    names = only or list(CITIES)
    whole = [n for n in names if CITIES[n][1] == "united_kingdom"]  # one file for all three
    with concurrent.futures.ThreadPoolExecutor(6) as pool, \
            concurrent.futures.ProcessPoolExecutor(os.cpu_count(), multiprocessing.get_context("spawn")) as crew:
        asked = {n: pool.submit(lists.fetch, CITIES[n][1], CITIES[n][2]) for n in names if n not in whole}
        jobs = {}
        for name in names:
            box = CITIES[name][2]
            try:
                found = asked[name].result() if name in asked else lists.fetch("united_kingdom", box)
                found = tuple([p for p in part if near_box(p, box)] for part in found)
                jobs[name] = crew.submit(compare, evidence.rows_in(con, box), evidence.fetch_osm(con, box),
                                         evidence.fetch_fsq(con, box) if fsq_on else None, found, today, CITIES[name][1] in lists.SLOW)
                print(f"  read {name}", flush=True)
            except Exception as e:
                print(f"{name}: left out ({type(e).__name__}: {str(e)[:120]})", file=sys.stderr)
        out = {}
        for name, job in jobs.items():
            c, words = job.result()
            out[name] = {"country": CITIES[name][0], **c}
            print(f"{name}: {words}", flush=True)
    return out


def compare(rows, osm, fsq, found, today, slow=False) -> tuple[dict, str]:
    evidence.attach(rows, osm, fsq)
    tidy.mark_doubles(rows)
    rows = [r for r in rows if not r["same_as"]]
    is_open, gone = evidence.points(found[0]), evidence.points(found[1])
    hit = [is_open.find(r["n"], r["lat"], r["lng"]) for r in rows]
    c = {"x": score.signals(rows, today), "y": np.array([h is not None for h in hit], float), "key": [id(h) if h else None for h in hit],
         "gone": np.array([h is None and gone.find(r["n"], r["lat"], r["lng"]) is not None for r, h in zip(rows, hit)])}
    c["fate"] = fate(rows, c["x"], osm, fsq, found, is_open, today, slow)
    return c, (f"{len(rows)} places, {int(c['y'].sum())} on the list, {int(c['gone'].sum())} listed as closed"
               + (gaps(rows, fsq, osm, is_open, today) if fsq else ""))


def fate(rows, x, osm, fsq, found, is_open, today, slow) -> dict:
    """Totals only: the verdicts after the list had its say, by what the list says; which entries nobody else has;
    and how often the list still has a place that Foursquare dated as closed (how slow the list is)."""
    base = [score.base(v) for v in x]
    words = score.judge_list(rows, base, found, None)
    out: dict = {"open": {}, "closed": {}, "missing": {}, "no word": {}}
    for z, w in zip(base, words):
        kind = out[w[0] if w else "no word"]
        k = score.verdict(z + (w[1] if w else 0))
        kind[k] = kind.get(k, 0) + 1
    last = [None if slow or not w or not w[3] else w[0] for w in words]
    after = [score.settle(z + (w[1] if w else 0), v, k) for z, w, v, k in zip(base, words, x, last)]
    out["open, settled"], out["closed, settled"] = {}, {}
    for z, w in zip(after, words):
        if w and w[0] in ("open", "closed"):
            kind, k = out[w[0] + ", settled"], score.verdict(z)
            kind[k] = kind.get(k, 0) + 1
    # Restaurants Overture doesn't have: how many come in from Foursquare's file, before and after.
    more = evidence.missing(rows, fsq or [], today)
    evidence.attach(rows + more, osm, fsq)
    every = rows + more
    town = score.signals(every, today)
    zs = [score.base(v) for v in town]
    said = score.judge_list(every, zs, found, None)
    added = [(z + (w[1] if w else 0), v, None if slow or not w or not w[3] else w[0]) for z, v, w in list(zip(zs, town, said))[len(rows):]]
    out["added before, after"] = [sum(score.chance(z) >= score.ADD for z, _, _ in added),
                                  sum(score.chance(score.settle(z, v, k, True)) >= score.ADD for z, v, k in added)]
    age = lambda r: evidence.years(r["fsq"]["date"], today)
    shut = [(r, w) for r, w in zip(rows, words) if r["fsq"] and r["fsq"]["state"] == "closed"]
    for name, lo, hi in (("closed <1 y ago", 0, 1), ("closed 1-3 y ago", 1, 3), ("closed >3 y ago", 3, 99)):
        some = [w for r, w in shut if lo <= age(r) < hi]
        out[name] = [len(some), sum(bool(w) and w[0] == "open" for w in some)]
    # Both ways, exact names only: how much of the matching is luck.
    exact = {n for e in is_open.grid.values() for q in e for n in q["names"]}
    low = [r for r, z, w in zip(rows, base, words) if w and w[0] == "open" and score.chance(z) < 0.15]
    out["on the list, under 15% without it"] = [len(low), sum(r["n"] in exact for r in low), sum(r["osm"] is not None for r in low),
                                                sum(bool(r["fsq"]) and r["fsq"]["state"] == "live" for r in low), sum(bool(r["replaced"]) for r in low)]
    ours, map_, four = evidence.points([(r["name"], r["lat"], r["lng"]) for r in rows]), evidence.Near(osm), evidence.Near([f for f in fsq or [] if not f["closed"]])
    seen, gap = set(), []
    for q in (q for e in is_open.grid.values() for q in e):
        n, spot = q["names"][0], (q["names"][0], round(q["lat"], 3), round(q["lng"], 3))
        if spot not in seen:
            seen.add(spot)
            if not ours.find(n, q["lat"], q["lng"], 250):
                gap.append((n, q))
    out["list entries"], out["we lack"] = len(seen), len(gap)
    out["of those OpenStreetMap has"] = sum(map_.find(n, q["lat"], q["lng"], 200) is not None for n, q in gap)
    out["of those Foursquare has"] = sum(four.find(n, q["lat"], q["lng"], 200) is not None for n, q in gap)
    return out


def gaps(rows, fsq, osm, is_open, today) -> str:
    """Restaurants only Foursquare's file has: how many would be added, and how many of those the official list has."""
    more = evidence.missing(rows, fsq, today)
    evidence.attach(more, osm, None)
    town = score.signals(rows + more, today)[len(rows):]
    sure = [r for r, x in zip(more, town) if score.chance(score.base(x)) >= score.ADD]
    on = lambda rs: sum(is_open.find(r["n"], r["lat"], r["lng"]) is not None for r in rs)
    return f"; {len(more)} only in Foursquare's file ({on(more)} on the list), {len(sure)} of them sure ({on(sure)} on the list)"


def near_box(p, box) -> bool:
    return box[0] - 0.01 < p[1] < box[2] + 0.01 and box[1] - 0.01 < p[2] < box[3] + 0.01


def sig(z):
    return 1 / (1 + np.exp(-np.clip(z, -30, 30)))


def fit(sets: list[tuple[np.ndarray, np.ndarray]], names: list[str], steps: int = 900, most: int = 6000) -> np.ndarray:
    """Logistic regression where a list only has a share of what is open (its ceiling, fitted for each city too)."""
    rng = np.random.default_rng(1)
    pick = [rng.permutation(len(y))[:most] for _, y in sets]
    X, y = np.vstack([x[i] for (x, _), i in zip(sets, pick)]), np.concatenate([y[i] for (_, y), i in zip(sets, pick)])
    g = np.concatenate([np.full(len(i), n) for n, i in enumerate(pick)])
    w = np.concatenate([np.full(len(i), len(i) ** -0.5) for i in pick])
    w /= w.sum()
    d, n = X.shape[1], len(sets)
    th = np.zeros(d + 1 + n)
    th[d + 1:] = 1.7
    m, v = np.zeros_like(th), np.zeros_like(th)
    for t in range(1, steps + 1):
        p, k = sig(X @ th[:d] + th[d]), sig(th[d + 1:])[g]
        q = np.clip(0.01 + (k - 0.01) * p, 1e-6, 1 - 1e-6)
        dq = (q - y) / (q * (1 - q)) * w
        gz = dq * (k - 0.01) * p * (1 - p)
        grad = np.concatenate([X.T @ gz + 2e-4 * th[:d], [gz.sum()], np.bincount(g, dq * p * k * (1 - k), n) + 1e-3 * (th[d + 1:] - 1.7)])
        m, v = 0.9 * m + 0.1 * grad, 0.999 * v + 0.001 * grad * grad
        th -= (0.04 if t < steps * 0.6 else 0.01) * (m / (1 - 0.9 ** t)) / (np.sqrt(v / (1 - 0.999 ** t)) + 1e-9)
    return th


def sorts(s, y) -> float:
    """Chance that an open place gets a higher score than one the list lacks (1 is perfect, 0.5 a coin)."""
    order = np.argsort(s, kind="stable")
    rank = np.empty(len(s))
    rank[order] = np.arange(1, len(s) + 1)
    n = y.sum()
    return float((rank[y == 1].sum() - n * (n + 1) / 2) / max(1, n * (len(y) - n)))


CUTS = (0.04, 0.06, 0.08, 0.10, 0.12, 0.15, 0.20, 0.30)


def measure(c: dict, s: np.ndarray, cuts=CUTS) -> dict:
    best: dict = {}
    for k, v in zip(c["key"], s):
        if k:
            best[k] = max(best.get(k, 0), v)
    top = np.array(list(best.values()))
    sure = c["y"][s > 0.95]
    return {"places": len(s), "sorts": round(sorts(s, c["y"]), 3), "ceiling": round(float(sure.mean()), 3) if len(sure) > 30 else None,
            "hides": {q: round(float((s < q).mean()), 3) for q in cuts}, "loses": {q: round(float((top < q).mean()), 3) for q in cuts},
            "shown_listed": round(float(c["y"][s >= 0.6].mean()), 3), "all_listed": round(float(c["y"].mean()), 3),
            "closed_hidden": {q: round(float((s[c["gone"]] < q).mean()), 3) for q in cuts} if c["gone"].sum() > 30 else None,
            "faded": round(float(((s >= score.CUTS["hidden"]) & (s < score.CUTS["faded"])).mean()), 3)}


def show(name: str, m: dict) -> None:
    print(f"  {name:14} sorts {m['sorts']:.3f}  confirmed: all {m['all_listed']:.0%}, shown {m['shown_listed']:.0%} (best possible {m['ceiling'] or 0:.0%})  "
          + "  ".join(f"<{q:g}: hides {m['hides'][q]:.0%} loses {m['loses'][q]:.1%}" + (f" of closed {m['closed_hidden'][q]:.0%}" if m["closed_hidden"] else "")
                      for q in m["hides"]), flush=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fit", action="store_true")
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--lists", action="store_true")
    ap.add_argument("--only", default="")
    args = ap.parse_args()
    import ingest
    today = dt.date.today()
    con = ingest.connect()
    release, before = ingest.releases()
    only = [x for x in args.only.split(",") if x] or None
    t = time.time()
    evidence.read_places(con, release, before, [CITIES[n][2] for n in only or CITIES])
    print(f"Overture {release} and {before}: {con.execute('select count(*) from src').fetchone()[0]} places in {time.time() - t:.0f}s", flush=True)
    token = os.environ.get("FSQ_TOKEN")
    if token:
        evidence.open_fsq(con, token)
    data = load(con, bool(token), today, only)
    if args.lists:
        for k, c in data.items():
            print(k, json.dumps(c["fate"]), flush=True)
        return 0
    names = list(next(iter(data.values()))["x"][0])
    M = {k: np.array([[x[n] for n in names] for x in c["x"]]) for k, c in data.items()}
    if args.fit:
        d = len(names)
        everyone = fit([(M[k], data[k]["y"]) for k in data], names)
        print("weights " + json.dumps({n: round(float(v), 3) for n, v in [*zip(names, everyone), ("start", everyone[d])]}))
        print("ceilings " + json.dumps({k: round(float(sig(v)), 2) for k, v in zip(data, everyone[d + 1:])}))
        got = []
        for cc in sorted({c["country"] for c in data.values()}):
            th = fit([(M[k], data[k]["y"]) for k in data if data[k]["country"] != cc], names)
            print(f"{cc}, scored with weights from the other countries:")
            for k in [k for k in data if data[k]["country"] == cc]:
                m = measure(data[k], sig(M[k] @ th[:d] + th[d]))
                got.append(m)
                show(k, m)
        print("mean", {"sorts": round(float(np.mean([m["sorts"] for m in got])), 4),
                       **{f"<{q}": [round(float(np.mean([m["hides"][q] for m in got])), 3), round(float(np.mean([m["loses"][q] for m in got])), 3)] for q in CUTS}})
        with open("weights.json", "w") as f:
            json.dump({"fitted": today.isoformat(), "release": release, "cities": len(data),
                       "weights": {n: round(float(v), 3) for n, v in [*zip(names, everyone), ("start", everyone[d])]}}, f, indent=1)
    if args.report:
        found = []
        for k, c in data.items():
            s = np.array([score.chance(score.base(x)) for x in c["x"]])
            m = measure(c, s, (score_cut("closed"), score_cut("hidden")))
            show(k, m)
            found.append({"city": k, "country": c["country"], **{x: m[x] for x in ("places", "sorts", "ceiling", "shown_listed", "all_listed", "faded")},
                          "hidden": m["hides"][score_cut("hidden")], "lost": m["loses"][score_cut("hidden")],
                          "closed_caught": m["closed_hidden"] and m["closed_hidden"][score_cut("hidden")]})
        if os.environ.get("INGEST_FUNCTION_URL"):
            ingest.Api(os.environ["INGEST_FUNCTION_URL"]).call({"action": "accuracy", "release": release, "rows": found})
    return 0


def score_cut(name: str) -> float:
    return score.CUTS[name]


if __name__ == "__main__":
    sys.exit(main())
