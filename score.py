"""How likely is it that a place is still there? One number from all the evidence, everywhere by the same rule.

Each signal adds or takes away (log odds). The weights in weights.json are not opinions: calibrate.py fits them so that
the score agrees with official lists of 20 cities in 7 countries, and tests them on countries they weren't fitted on.

A source that lacks a place counts by how complete it is around there: `known` (surely open places) are looked up
first, and only if it has nearly all of those does missing from it mean much. So a thin map of a town takes
nothing away, and an official list of a whole city says a lot.
"""
from __future__ import annotations

import collections
import datetime as dt
import json
import math
import os

from checks import APART
from evidence import OWN, norm, points, years

with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "weights.json")) as _f:
    WEIGHTS: dict[str, float] = json.load(_f)["weights"]

LISTED_BY_ACCIDENT = 0.05  # a closed place that an official list still has, or that shares a name with another


def share(found: int, of: int, usual: float, weight: int = 12) -> float:
    """found / of, leaning on the usual value when there is little to count."""
    return (found + usual * weight) / (of + weight)


def known(rows: list[dict]) -> list[dict]:
    """The places that are surely open before asking the source in question."""
    rows = [r for r in rows if r["category"] not in APART]  # the sources and weights are about restaurants
    sure = [r for r in rows if r["prev"] and len(r["backers"]) >= 3 and "meta" in r["backers"]]
    return sure if len(sure) >= 20 else [r for r in rows if r["prev"] and len(r["backers"]) >= 2]


class Around:
    """How complete a source is near a spot: its share of the known places in the tiles around (each 0.05 degrees,
    3 to 5 km), leaning on the share everywhere when there are few. A county's list ends at the county line."""

    def __init__(self, sure: list[dict], has: list[bool], usual: float):
        self.n, self.k = collections.Counter(), collections.Counter()
        for r, h in zip(sure, has):
            self.n[self.tile(r)] += 1
            self.k[self.tile(r)] += h
        self.all = share(sum(has), len(has), usual)

    @staticmethod
    def tile(r: dict) -> tuple[int, int]:
        return math.floor(r["lat"] * 20), math.floor(r["lng"] * 20)

    def of(self, r: dict) -> float:
        a, b = self.tile(r)
        near = [(a + i, b + j) for i in (-1, 0, 1) for j in (-1, 0, 1)]
        return min(0.93, share(sum(self.k[t] for t in near), sum(self.n[t] for t in near), self.all))


def signals(rows: list[dict], today: dt.date) -> list[dict[str, float]]:
    """What speaks for and against each place (see evidence.attach). Everything here exists worldwide."""
    sure = known(rows)
    osm_has = Around(sure, [r["osm"] is not None for r in sure], 0.6)
    meta = [r for r in rows if r["source"] == "meta"]
    # Overture only says "open" in some countries. Where it does, not saying it is a bad sign.
    says_open = sum(r["status"] == "open" for r in meta) > 0.2 * max(1, len(meta))
    out = []
    for r in rows:
        own, by, osm, fsq = OWN.get(r["source"]), r["backers"], r["osm"], r["fsq"]
        others = {p for p in by if p != own}
        c = min(0.995, max(0.05, r["confidence"] or 0.4))
        conf = math.log(c / (1 - c))
        x = {
            "from_foursquare": own == "foursquare", "from_microsoft": own == "microsoft", "from_brightquery": own == "brightquery",
            "from_chain_list": own == "alltheplaces", "from_owner_tools": own in ("dac", "uberall", "pinmeto"),
            "also_foursquare": "foursquare" in others, "also_microsoft": "microsoft" in others,
            "also_brightquery": "brightquery" in others, "also_chain_list": "alltheplaces" in others, "also_meta": "meta" in others,
            "new": not r["prev"],
            "meta_confidence": conf if own == "meta" else 0.0, "meta_not_open": says_open and own == "meta" and r["status"] != "open",
            "foursquare_age": min(3.0, years(by["foursquare"], today)) if "foursquare" in by else 0.0,
            "microsoft_old": "microsoft" in by and years(by["microsoft"], today) > 1.5,
            "osm": osm is not None, "not_in_osm": math.log(1 - osm_has.of(r)) if osm is None else 0.0,
            "osm_checked": osm is not None and years(osm["checked"], today) < 2, "osm_edited": osm is not None and years(osm["ts"], today) < 2,
            "osm_old": osm is not None and years(osm["ts"], today) > 5,
            "alone": len(by) <= 1 and osm is None, "replaced": bool(r["replaced"]),
            "fsq_closed": bool(fsq) and fsq["state"] == "closed", "fsq_doubted": bool(fsq) and fsq["state"] == "doubted",
            "fsq_other_live": bool(fsq) and fsq["state"] == "live" and own != "foursquare" and "foursquare" not in by,
        }
        out.append({k: float(v) for k, v in x.items()})
    return out


def base(x: dict[str, float]) -> float:
    return WEIGHTS["start"] + sum(WEIGHTS.get(k, 0.0) * v for k, v in x.items() if v)


def chance(z: float) -> float:
    return 1 / (1 + math.exp(-max(-30.0, min(30.0, z))))


# The chance below which a place is removed, hidden, and shown faded. In the cities of calibrate.py, hiding under 10%
# takes away 28% of all entries and 3% of the open places (Dec 2026); under 20% it would be 46% and 9%. 15% since Dec 22 2026.
# The server has its own copy: private.listing_cuts.
CUTS = {"closed": 0.04, "hidden": 0.15, "faded": 0.60}
ASKED = 2.0  # somebody told us it was missing, and a free source has it (`lookup.py`). One report "It's open" counts 3.2.
ADD = 0.75  # a restaurant that Overture doesn't have comes in from here


# An official list that keeps up has the last word on a place it names exactly (`settle`): at least LISTED, at most SHUT.
LISTED, LISTED_NEW, SHUT = 0.62, 1.10, -1.80  # 65%: active; 75%: enough to come in; 14%: hidden


def verdict(z: float) -> str:
    """The server decides the same way (`refresh_listing`), after adding what people reported."""
    p = chance(z)
    return next((name for name, cut in CUTS.items() if p < cut), "ok")


# ---- Sources that only exist in some places ----------------------------------------------------

def judge_list(rows: list[dict], z: list[float], found: tuple[list, list], note: str | None) -> list[tuple[str, float, str | None, bool] | None]:
    """An official list's word on each place: (open/closed/missing, what it adds to the score, why, under exactly this name).
    How much depends on the share of surely open places around that the list has."""
    is_open, gone = points(found[0]), points(found[1])
    hits = [is_open.all(r["n"], r["lat"], r["lng"]) for r in rows]
    has = [bool(h) for h in hits]
    exact = lambda r, h: any(r["n"] in q["names"] for q in h)
    sure = [(r, h) for r, h, v in zip(rows, has, z) if v > 2.5 and r["category"] not in APART]
    whole = Around([r for r, _ in sure], [h for _, h in sure], 0.3)
    out: list = []
    for r, h in zip(rows, hits):
        part = whole.of(r)
        no = math.log((1 - part) / (1 - LISTED_BY_ACCIDENT))
        if h:
            out.append(("open", math.log(max(part, 0.3) / LISTED_BY_ACCIDENT), None, exact(r, h)))
        elif found[1] and (shut := gone.all(r["n"], r["lat"], r["lng"])):
            out.append(("closed", no - 2.0, note, exact(r, shut)))
        elif r["category"] in APART:  # a list of restaurants needn't have it
            out.append(None)
        else:  # most known places around are on it, or it says nothing
            out.append(("missing", no, None, False) if part > 0.4 else None)
    return out


def settle(z: float, x: dict[str, float], word: str | None, added: bool = False, doubted: bool = False) -> float:
    """The last word of official lists that keep up with closures. `word`: "open" or "closed", under exactly this name.
    Not where something else says it closed: a list can have a place for months after its last day."""
    if word == "open" and not (doubted or x["fsq_closed"] or x["fsq_doubted"] or x["replaced"]):
        return max(z, LISTED_NEW if added else LISTED)
    if word == "closed" and not x["osm_checked"]:  # where somebody went and saw it open, it stays in sight, faded
        return min(z, SHUT)
    return z


# From checks.py: what these say is already a verdict. Fitted by hand on Oregon's licenses and the chains' lists.
SAYS = {("chain", "open"): 2.0, ("chain", "closed"): -2.2, ("olcc", "open"): 2.8, ("olcc", "lapsed"): -2.0, ("olcc", "closed"): -2.5,
        ("osm_gone", "closed"): -2.0}


def reason(r: dict, x: dict[str, float], notes: list[str], today: dt.date) -> str | None:
    """Why a place is doubtful, in a sentence people can check. None: only a less reliable source lists it."""
    if notes:
        return notes[0]
    if x["fsq_closed"]:
        d = r["fsq"]["date"]
        try:
            return f"Foursquare marked it closed in {dt.date.fromisoformat(d):%B %Y}."
        except ValueError:
            return None
    if x["fsq_doubted"]:
        return "Someone told Foursquare it has closed or isn't there."
    last = max(r["backers"].values(), default="")
    if last and years(last, today) > 1 and x["alone"]:
        try:
            return f"Nothing has confirmed it since {dt.date.fromisoformat(last[:10]):%B %Y}."
        except ValueError:
            return None
    return None
