"""Official lists of who serves food, from governments that let anyone reuse them, commercially too.

Each one is only compared with: what is kept is "this list has it" or "this list says it closed", never the list.
How much a list says is measured where it is used (score.py): one that has nearly every known restaurant around
says a lot about a place it lacks, one with only the places that sell alcohol says little.

Left out on purpose, because no license clearly allows it: Florida, Texas, New Orleans, Philadelphia, Denmark,
Washington State's liquor list.
"""
from __future__ import annotations

import csv
import datetime as dt
import http.client
import io
import json
import math
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile

UA = {"User-Agent": "LunchApp-closure-check/1.0"}
Box = tuple  # south, west, north, east
Points = list  # (name, lat, lng)


def _get(url: str, timeout: int = 90) -> bytes:
    for attempt in range(3):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code < 500 or attempt == 2:
                raise
        except (OSError, http.client.HTTPException):  # cut off on the way
            if attempt == 2:
                raise
        time.sleep(5 * (attempt + 1))
    raise RuntimeError("unreachable")


def _json(url: str, timeout: int = 90):
    return json.loads(_get(url, timeout))


def _csv(url: str, sep: str = ",", timeout: int = 150, encoding: str = "utf-8-sig") -> csv.DictReader:
    return csv.DictReader(io.StringIO(_get(url, timeout).decode(encoding, "replace")), delimiter=sep)


def _socrata(host: str, table: str, where: str, select: str, most: int = 200_000) -> list[dict]:
    out: list[dict] = []
    while len(out) < most:
        q = {"$select": select, "$where": where, "$limit": 50000, "$offset": len(out), "$order": ":id"}
        page = _json(f"https://{host}/resource/{table}.json?" + urllib.parse.urlencode(q), 120)
        out += page
        if len(page) < 50000:
            break
    return out


def _arcgis(layer: str, where: str, fields: str, page: int) -> list[dict]:
    out: list[dict] = []
    while True:
        q = {"where": where, "outFields": fields, "outSR": "4326", "f": "json", "returnGeometry": "true",
             "resultOffset": len(out), "resultRecordCount": page}
        got = _json(f"{layer}/query?" + urllib.parse.urlencode(q))["features"]
        out += got
        if len(got) < page:
            return out


def _pts(rows, names, lat, lng) -> Points:
    """names: one field or several (sign, company...): each becomes an entry of its own."""
    names = (names,) if isinstance(names, str) else names
    out = []
    for r in rows:
        try:
            a, b = float(lat(r) if callable(lat) else r[lat]), float(lng(r) if callable(lng) else r[lng])
        except (TypeError, ValueError, KeyError, IndexError):
            continue
        if a and b:
            out += [(n, a, b) for n in {(r.get(k) or "").strip() for k in names} if n and n != "[ND]"]
    return list(dict.fromkeys(out))


def _geo(field: str):
    return (lambda r: r[field]["coordinates"][1]), (lambda r: r[field]["coordinates"][0])


def _pair(field: str):
    return (lambda r: r[field].split(",")[0]), (lambda r: r[field].split(",")[1])


def _since(years: float) -> str:
    return (dt.date.today() - dt.timedelta(days=int(365 * years))).isoformat()


# ---- United States ---------------------------------------------------------------------------

def clark(_: Box):
    """Everyone in Clark County WA with a permit to serve food."""
    f = _arcgis("https://gis.clark.wa.gov/arcgisfed2/rest/services/MapCatalog/PublicHealth/MapServer/0", "1=1", "FACILITY_NAME", 1000)
    return [(x["attributes"]["FACILITY_NAME"], x["geometry"]["y"], x["geometry"]["x"]) for x in f
            if x.get("geometry") and x["attributes"]["FACILITY_NAME"]], []


def nyc(_: Box):
    """The health department's inspections. It drops restaurants that closed."""
    q = {"$select": "camis,dba,latitude,longitude", "$group": "camis,dba,latitude,longitude", "$limit": 60000}
    return _pts(_json("https://data.cityofnewyork.us/resource/43nn-pn8j.json?" + urllib.parse.urlencode(q)), "dba", "latitude", "longitude"), []


def chicago(_: Box):
    """Each business's last food inspection: open, or "Out of Business"."""
    rows = _socrata("data.cityofchicago.org", "4ijn-s7e5", f"inspection_date > '{_since(3)}' and latitude is not null",
                    "license_,dba_name,aka_name,latitude,longitude,results,inspection_date")
    last: dict = {}
    for x in sorted(rows, key=lambda x: x["inspection_date"]):
        last[(x.get("license_"), x.get("dba_name"))] = x
    has = lambda *r: _pts([x for x in last.values() if x.get("results") in r], ("dba_name", "aka_name"), "latitude", "longitude")
    return has("Pass", "Pass w/ Conditions", "Fail"), has("Out of Business")


def los_angeles(_: Box):
    """LA County's active restaurants. A new layer every quarter, so the newest is looked up."""
    q = {"q": 'owner:"CMarquez@ph.lacounty.gov_lacounty" AND restaurant AND type:"Feature Service"', "f": "json",
         "sortField": "modified", "sortOrder": "desc"}
    found = [x["url"] for x in _json("https://www.arcgis.com/sharing/rest/search?" + urllib.parse.urlencode(q))["results"]
             if "Inventory" in x["title"] or "Inventory" in (x.get("url") or "")]
    f = _arcgis(found[0].rstrip("/") + "/0", "PE_DESCRIPTION LIKE 'RESTAURANT%'", "FACILITY_NAME,LATITUDE,LONGITUDE", 1000)
    return _pts([x["attributes"] for x in f], "FACILITY_NAME", "LATITUDE", "LONGITUDE"), []


def new_york_state(_: Box):
    """Food inspections outside New York City."""
    rows = _socrata("health.data.ny.gov", "cnih-y5dw", "description like 'Food Service Establishment%'", "facility,location1")
    return _pts(rows, "facility", lambda r: r["location1"]["latitude"], lambda r: r["location1"]["longitude"]), []


def san_francisco(_: Box):
    """Registered food businesses, with the date a location ended."""
    rows = _socrata("data.sf.gov", "g8m3-pdis", "starts_with(self_reported_naics_code,'722') or starts_with(lic,'H')",
                    "dba_name,location,location_end_date")
    today = dt.date.today().isoformat()
    over = lambda r: (r.get("location_end_date") or "9999") < today
    return _pts([r for r in rows if not over(r)], "dba_name", *_geo("location")), _pts([r for r in rows if over(r)], "dba_name", *_geo("location"))


def colorado(_: Box):
    """Liquor licenses that haven't run out."""
    rows = _socrata("data.colorado.gov", "ier5-5ms2", f"expiration > '{dt.date.today().isoformat()}' and location is not null",
                    "doing_business_as,license_type,location")
    return _pts([r for r in rows if re.match(r"hotel|tavern|beer & wine|brew", r.get("license_type", ""), re.I)],
                "doing_business_as", *_geo("location")), []


def austin(_: Box):
    q = {"$select": "restaurant_name,lat,lng,max(inspection_date) as last", "$group": "restaurant_name,lat,lng", "$limit": 50000,
         "$having": f"max(inspection_date) > '{_since(1.7)}'"}
    return _pts(_json("https://data.austintexas.gov/resource/ecmv-9xxi.json?" + urllib.parse.urlencode(q)), "restaurant_name", "lat", "lng"), []


def boston(_: Box):
    rows = _json("https://data.boston.gov/api/3/action/datastore_search?limit=32000&resource_id=f1e13724-284d-478c-b8bc-ef042aa5b70b")["result"]["records"]
    return _pts([r for r in rows if r.get("licstatus") == "Active"], ("businessname", "dbaname"), "latitude", "longitude"), []


def delaware(_: Box):
    """Closed places carry "(Closed)" in the name."""
    rows = _socrata("data.delaware.gov", "384s-wygj", "geocoded_column is not null", "restname,geocoded_column")
    shut = [r for r in rows if "(closed" in r["restname"].lower()]
    for r in shut:
        r["restname"] = re.sub(r"\(closed.*", "", r["restname"], flags=re.I)
    at = (lambda r: r["geocoded_column"]["latitude"]), (lambda r: r["geocoded_column"]["longitude"])
    ids = {id(r) for r in shut}
    return _pts([r for r in rows if id(r) not in ids], "restname", *at), _pts(shut, "restname", *at)


# ---- Canada ----------------------------------------------------------------------------------

def montreal(_: Box):
    """Food businesses with their state. "Changement d'exploitant" only means a new operator."""
    kinds = re.compile(r"restaurant|casse-cro|bar salon|brasserie|p[âa]tisserie|boulangerie|caf", re.I)
    rows = [r for r in _csv("https://donnees.montreal.ca/dataset/c1d65779-d3cb-44e8-af0a-b9f2c5f7766d/resource/"
                            "28a4957d-732e-48f9-8adb-0624867d9bb0/download/businesses.csv") if kinds.search(r.get("type") or "")]
    return (_pts([r for r in rows if r["statut"] == "Ouvert"], "name", "latitude", "longitude"),
            _pts([r for r in rows if r["statut"] == "Fermé"], "name", "latitude", "longitude"))


def toronto(_: Box):
    rows = _csv("https://ckan0.cf.opendata.inter.prod-toronto.ca/dataset/b6b4f3fb-2e2c-47e7-931d-b87d22806948/resource/"
                "af0f5b8a-4b73-4a50-8781-65e949792b40/download/dinesafe.csv")
    last: dict = {}
    for r in rows:
        if (r.get("inspectionDate") or "") >= last.get(r["estId"], {}).get("inspectionDate", _since(2)):
            last[r["estId"]] = r
    return _pts(last.values(), "estName", "latitude", "longitude"), []


def vancouver(_: Box):
    q = {"where": "businesstype in ('Restaurant','Limited Service Food Establishment','Liquor Establishment')", "delimiter": ";"}
    last: dict = {}
    for r in _csv("https://opendata.vancouver.ca/api/explore/v2.1/catalog/datasets/business-licences/exports/csv?" + urllib.parse.urlencode(q), ";"):
        if r.get("geo_point_2d"):
            k = (r.get("businesstradename") or r.get("businessname"), r.get("house"), r.get("street"))
            if (r.get("folderyear") or "") >= last.get(k, {}).get("folderyear", ""):
                last[k] = r
    has = lambda s: _pts([r for r in last.values() if r["status"] == s], ("businesstradename", "businessname"), *_pair("geo_point_2d"))
    return has("Issued"), has("Gone Out of Business")


def calgary(_: Box):
    rows = _socrata("data.calgary.ca", "vdjc-pybd", "(licencetypes like '%FOOD SERVICE%' or licencetypes like '%ALCOHOL%') and point is not null",
                    "tradename,point")
    return _pts(rows, "tradename", *_geo("point")), []


def edmonton(_: Box):
    rows = _socrata("data.edmonton.ca", "qhi4-bdpu", "business_licence_category like '%Restaurant or Food Service%'", "business_name,latitude,longitude")
    return _pts(rows, "business_name", "latitude", "longitude"), []


# ---- Europe ----------------------------------------------------------------------------------

UK_KINDS = {"1", "7843", "7844", "7841"}  # restaurants and cafes, pubs, takeaways, other catering


def united_kingdom(box: Box):
    """Food hygiene ratings of the whole country, in one file."""
    if "uk" not in _files:
        rows = _csv("https://safhrsprodstorage.blob.core.windows.net/opendatafileblobstorage/FHRS_All_en-GB.csv", timeout=300)
        _files["uk"] = _pts((r for r in rows if r.get("BusinessTypeID") in UK_KINDS), "BusinessName", "Latitude", "Longitude")
    s, w, n, e = box
    return [p for p in _files["uk"] if s <= p[1] <= n and w <= p[2] <= e], []


def france(box: Box):
    """The company register: shops with a name on the sign, open or closed, and who was inspected in the last year."""
    s, w, n, e = box
    q = {"where": f'activiteprincipaleetablissement in ("56.10A","56.10C","56.30Z") and in_bbox(geolocetablissement,{s},{w},{n},{e}) '
                  f'and (etatadministratifetablissement="Actif" or datefermetureetablissement>date\'{_since(4)}\')',
         "select": "enseigne1etablissement,denominationusuelleetablissement,denominationunitelegale,geolocetablissement,etatadministratifetablissement"}
    rows = list(_csv("https://public.opendatasoft.com/api/explore/v2.1/catalog/datasets/economicref-france-sirene-v3/exports/csv?"
                     + urllib.parse.urlencode(q), ";", 200))
    names = ("enseigne1etablissement", "denominationusuelleetablissement", "denominationunitelegale")
    opened = _pts([r for r in rows if r["etatadministratifetablissement"] == "Actif"], names, *_pair("geolocetablissement"))
    shut = _pts([r for r in rows if r["etatadministratifetablissement"] != "Actif"], names[:2], *_pair("geolocetablissement"))
    q = {"where": f'app_libelle_activite_etablissement="Restaurants" and in_bbox(geores,{s},{w},{n},{e})', "select": "enseigne,app_libelle_etablissement,geores"}
    seen = _csv("https://dgal.opendatasoft.com/api/explore/v2.1/catalog/datasets/export_alimconfiance/exports/csv?" + urllib.parse.urlencode(q), ";")
    return opened + _pts(seen, ("enseigne", "app_libelle_etablissement"), *_pair("geores")), shut


def _utm30(x: float, y: float) -> tuple[float, float]:
    """ETRS89 / UTM 30N to latitude and longitude (to about a meter)."""
    a, f, k0 = 6378137.0, 1 / 298.257222101, 0.9996
    e2 = f * (2 - f)
    e1, ep = (1 - math.sqrt(1 - e2)) / (1 + math.sqrt(1 - e2)), e2 / (1 - e2)
    mu = y / k0 / (a * (1 - e2 / 4 - 3 * e2 ** 2 / 64 - 5 * e2 ** 3 / 256))
    p = mu + (1.5 * e1 - 27 * e1 ** 3 / 32) * math.sin(2 * mu) + (21 * e1 ** 2 / 16 - 55 * e1 ** 4 / 32) * math.sin(4 * mu) + 151 * e1 ** 3 / 96 * math.sin(6 * mu)
    n = a / math.sqrt(1 - e2 * math.sin(p) ** 2)
    r = a * (1 - e2) / (1 - e2 * math.sin(p) ** 2) ** 1.5
    t, c, d = math.tan(p) ** 2, ep * math.cos(p) ** 2, (x - 500000) / (n * k0)
    lat = p - n * math.tan(p) / r * (d ** 2 / 2 - (5 + 3 * t + 10 * c - 4 * c ** 2 - 9 * ep) * d ** 4 / 24)
    lng = (d - (1 + 2 * t + c) * d ** 3 / 6) / math.cos(p)
    return math.degrees(lat), math.degrees(lng) - 3


def madrid(_: Box):
    """The city's own survey of shops: open, or closed."""
    opened, shut = [], []
    for r in _csv("https://datos.madrid.es/dataset/200085-0-censo-locales/resource/200085-5-censo-locales/download", ";", 200):
        if (r.get("id_division") or "").strip() != "56" or "COMEDOR" in (r.get("desc_epigrafe") or ""):
            continue
        try:
            x, y = (float(r[k].replace(",", ".")) for k in ("coordenada_x_local", "coordenada_y_local"))
        except (ValueError, KeyError, AttributeError):
            continue
        name, state = (r.get("rotulo") or "").strip(), (r.get("desc_situacion_local") or "").strip()
        if x and y and name:
            (opened if state == "Abierto" else shut if state in ("Cerrado", "Baja") else []).append((name, *_utm30(x, y)))
    return opened, shut


# ---- Asia and Oceania ------------------------------------------------------------------------

def hong_kong(_: Box):
    f = _arcgis("https://portal.csdi.gov.hk/server/rest/services/common/fehd_rcd_1630036390312_58893/FeatureServer/0", "1=1",
                "NSEARCH03_EN,NSEARCH03_TC,LATITUDE,LONGITUDE", 3000)
    return _pts([x["attributes"] for x in f], ("NSEARCH03_EN", "NSEARCH03_TC"), "LATITUDE", "LONGITUDE"), []


def victoria(_: Box):
    """Liquor licenses in Victoria, Australia: a spreadsheet, newest first."""
    files = [r for r in _json("https://discover.data.vic.gov.au/api/3/action/package_show?id=victorian-liquor-licences-by-location")["result"]["resources"]
             if (r.get("format") or "").upper() == "XLSX"]
    newest = max(files, key=lambda r: r.get("release_date") or r.get("last_modified") or r.get("created") or "")
    out, head = [], None
    for row in _sheet(_get(newest["url"], 150)):
        if head is None:
            head = row if "Latitude" in row.values() else None
            if head:
                at = {v: k for k, v in head.items()}
            continue
        if re.match(r"restaurant|general|on-premises|byo|late night", row.get(at["Licence Category"], ""), re.I):
            out.append({k: row.get(c) for k, c in at.items()})
    return _pts(out, "Trading As", "Latitude", "Longitude"), []


def _sheet(data: bytes):
    """Rows of a workbook's first sheet, as {column letters: text}."""
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        shared = []
        if "xl/sharedStrings.xml" in z.namelist():
            shared = ["".join(t.text or "" for t in si.iter(ns + "t")) for si in ET.fromstring(z.read("xl/sharedStrings.xml"))]
        sheet = sorted(n for n in z.namelist() if n.startswith("xl/worksheets/sheet"))[0]
        with z.open(sheet) as f:
            for _, el in ET.iterparse(f):
                if el.tag == ns + "row":
                    row = {}
                    for c in el:
                        v = c.find(ns + "v")
                        text = "".join(t.text or "" for t in c.iter(ns + "t")) if c.get("t") == "inlineStr" else (v.text if v is not None else "")
                        row[re.sub(r"\d", "", c.get("r", ""))] = shared[int(text)] if c.get("t") == "s" and text else (text or "")
                    yield row
                    el.clear()


REGISTER = "An official register lists it as closed."  # the app translates these sentences (closedNote in lang.dart)

# name -> (box, fetch, fewest open entries a whole list has (None: depends on the box), "it closed" in words)
LISTS: dict[str, tuple] = {
    "clark": ((45.50, -122.80, 46.07, -122.24), clark, 1000, None),
    "nyc": ((40.49, -74.27, 40.92, -73.68), nyc, 15000, None),
    "chicago": ((41.64, -87.95, 42.03, -87.52), chicago, 8000, "Chicago's food inspectors found it out of business."),
    "los_angeles": ((33.30, -118.95, 34.83, -117.64), los_angeles, 15000, None),
    "new_york_state": ((40.92, -79.77, 45.02, -71.85), new_york_state, 8000, None),
    "san_francisco": ((37.70, -122.52, 37.84, -122.35), san_francisco, 3000, REGISTER),
    "colorado": ((36.99, -109.06, 41.00, -102.04), colorado, 4000, None),
    "austin": ((30.09, -98.05, 30.52, -97.55), austin, 2500, None),
    "boston": ((42.25, -71.17, 42.39, -71.00), boston, 1500, None),
    "delaware": ((38.45, -75.79, 39.84, -75.05), delaware, 1500, REGISTER),
    "montreal": ((45.40, -73.95, 45.67, -73.49), montreal, 4000, REGISTER),
    "toronto": ((43.60, -79.61, 43.83, -79.15), toronto, 8000, None),
    "vancouver": ((49.19, -123.27, 49.32, -123.02), vancouver, 2000, REGISTER),
    "calgary": ((50.84, -114.32, 51.21, -113.86), calgary, 3000, None),
    "edmonton": ((53.39, -113.71, 53.71, -113.27), edmonton, 1200, None),
    "united_kingdom": ((49.80, -8.20, 60.90, 1.80), united_kingdom, None, None),
    "france": ((41.30, -5.20, 51.10, 9.60), france, None, REGISTER),
    "madrid": ((40.31, -3.89, 40.56, -3.52), madrid, 10000, REGISTER),
    "hong_kong": ((22.15, 113.83, 22.57, 114.41), hong_kong, 10000, None),
    "victoria": ((-39.20, 140.90, -33.90, 150.10), victoria, 6000, None),
}
# These still have 11 to 23% of the places Foursquare saw close one to three years ago; the others 1 to 5% (the UK up to 9%
# in some cities; `calibrate.py --lists`, Dec 2026). They add to the score like the others, without the last word.
SLOW = {"france", "madrid"}
_files: dict = {}


def overlaps(a: Box, b: Box) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def fetch(name: str, box: Box) -> tuple[Points, Points]:
    """(open, closed). Whole lists are read once; the UK's and France's only around the box."""
    _, get, least, _ = LISTS[name]
    if least is None:
        return get(box)
    if name not in _files:
        found = get(box)
        if len(found[0]) < least:
            raise RuntimeError(f"the list looks incomplete ({len(found[0])})")
        _files[name] = found
    return _files[name]
