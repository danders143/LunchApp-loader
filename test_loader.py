"""python -m unittest (no network needed)"""
import datetime as dt
import unittest
from unittest import mock

import checks
import evidence
import ingest
import lists
import lookup
import score
import tidy


def place(id, name, address="109 S 65th Ave", source="meta", **more):
    return {"id": id, "name": name, "address": address, "postcode": "98642", "lat": 45.8155, "lng": -122.6835, "phone": None,
            "website": None, "category": "pizza_restaurant", "source": source, "status": "open", "confidence": 0.95, **more}


def chain_list(found):
    """As if AllThePlaces had these spots for every chain."""
    checks._chain_files["x"] = found
    return mock.patch.multiple(checks, chain_files=lambda c, cc: ["x"], fetch_chain=lambda f: found)


def fsq(id, name, lat=45.8155, lng=-122.6835, closed=None, refreshed="2026-10-01", flags=""):
    return {"id": id, "names": [checks.norm(name)], "lat": lat, "lng": lng, "closed": closed, "refreshed": refreshed,
            "doubted": any(x in flags for x in evidence.FSQ_DOUBT)}


def mapped(name, lat=45.8155, lng=-122.6835, checked=None, ts="2026-03-01"):
    return {"names": [checks.norm(name)], "lat": lat, "lng": lng, "checked": checked, "ts": ts}


def seen(id, name, backers=("meta",), prev=True, **more):
    more = {"record": id, "fsq_id": None, "same_as": None, "region": "WA", "country": "US", **more}
    return {**place(id, name, **more), "prev": prev, "backers": {b: "2026-11-01" for b in backers}}


TODAY = dt.date(2026, 12, 21)


class Evidence(unittest.TestCase):
    def test_foursquare_closed_flagged_live(self):
        rows = [seen("a", "Papa Pete's Pizza", fsq_id="f1"), seen("b", "Tai Chin"), seen("c", "Low Bar"), seen("d", "Nowhere Cafe"), seen("e", "Moved Grill")]
        evidence.attach(rows, [], [fsq("f1", "Pete", closed="2025-03-02"), fsq("f2", "Tai Chin", flags='["closed"]'), fsq("f3", "Low Bar", lat=45.8163),
                                   fsq("f5", "Moved Grill", closed="2024-01-01"), fsq("f6", "Moved Grill")])
        got = {r["id"]: r["fsq"] and r["fsq"]["state"] for r in rows}
        self.assertEqual(got, {"a": "closed", "b": "doubted", "c": "live", "d": None, "e": "live"})  # e reopened under a new entry

    def test_missing_ones_from_foursquare(self):
        more = dict(kinds="['Dining and Drinking > Restaurant > Mexican Restaurant']", address=None, locality=None, region=None, postcode=None,
                    country="US", phone=None, website=None)
        rows = [seen("a", "Papa Pete's Pizza"), seen("b", "Taco House", category="mexican_restaurant", lat=46)]
        found = [{**fsq(i, n, lat=la, **m), "name": n, **more} for i, n, la, m in (
            ("f1", "Papa Pete's Pizza", 45.8155, {}), ("f2", "La Nueva", 45.9, {}), ("f3", "La Vieja", 45.95, {"refreshed": "2024-01-01"}),
            ("f4", "La Cerrada", 45.97, {"closed": "2026-01-01"}))]
        got = evidence.missing(rows, found, TODAY)
        self.assertEqual([(r["id"], r["category"]) for r in got], [("fsq-f2", "mexican_restaurant")])
        evidence.attach(got, [mapped("La Nueva", lat=45.9, checked="2026-08-01")], None)
        self.assertEqual(score.verdict(score.base(score.signals(got, TODAY)[0])), "ok")
        evidence.attach(got, [], None)
        self.assertNotEqual(score.verdict(score.base(score.signals(got, TODAY)[0])), "ok")

    def test_replaced_by_another_restaurant(self):
        rows = [seen("a", "Old Diner", ("Foursquare",), address="1 Main St"), seen("b", "New Sushi", ("meta", "foursquare", "microsoft"), address="1 Main St"),
                seen("c", "Suite Cafe", ("Foursquare",), address="1 Main St Ste 5")]
        evidence.attach(rows, [], None)
        self.assertEqual([r["replaced"] for r in rows], [True, False, False])

    def test_busy_map_servers_are_left_alone(self):
        with mock.patch.object(evidence, "_silent", 0), mock.patch.object(evidence.time, "sleep"), \
                mock.patch.object(evidence.urllib.request, "urlopen", side_effect=OSError) as ask:
            for _ in range(5):
                self.assertEqual(evidence.fetch_osm_gone((45, -123, 46, -122)), [])
        self.assertEqual(ask.call_count, 4)  # two areas, two servers each

    def test_years(self):
        self.assertAlmostEqual(evidence.years("2025-12-01", TODAY), 1.0)
        self.assertEqual(evidence.years(None, TODAY), 9.0)
        self.assertLess(evidence.years("2026", TODAY), 1)


class Score(unittest.TestCase):
    def town(self, on_map=1.0):
        """30 well-known places and two that only Foursquare has."""
        rows = [seen(str(i), f"Known Place {chr(65 + i)}{chr(97 + i)}x", ("meta", "foursquare", "microsoft"), lat=45 + i / 100) for i in range(26)]
        rows += [seen("ghost", "Ghost Diner", ("foursquare",), source="Foursquare", status=None, confidence=0.77, prev=False, lat=46),
                 seen("real", "Real Diner", ("foursquare",), source="Foursquare", status=None, confidence=0.77, prev=False, lat=46.1)]
        osm = [mapped(r["name"], lat=r["lat"]) for r in rows[: int(26 * on_map)]] + [mapped("Real Diner", lat=46.1, checked="2026-09-01")]
        evidence.attach(rows, osm, None)
        return {r["id"]: score.base(x) for r, x in zip(rows, score.signals(rows, TODAY))}

    def test_backed_beats_alone_and_a_fresh_map_helps(self):
        z = self.town()
        self.assertGreater(z["0"], z["real"])
        self.assertGreater(z["real"], z["ghost"] + 1)
        self.assertEqual(score.verdict(z["0"]), "ok")
        self.assertNotEqual(score.verdict(z["ghost"]), "ok")

    def test_missing_from_a_thin_map_says_little(self):
        self.assertGreater(self.town(on_map=0.2)["ghost"], self.town(on_map=1.0)["ghost"])

    def test_official_list_counts_by_how_whole_it_is(self):
        rows = [seen(str(i), f"Known Place {chr(65 + i)}{chr(97 + i)}x", lat=45 + i / 100) for i in range(26)] + [seen("x", "Unlisted Cafe", lat=46)]
        evidence.attach(rows, [], None)
        z = [4.0] * 26 + [0.0]
        whole = [(r["name"], r["lat"], r["lng"]) for r in rows[:26]]
        self.assertEqual(score.judge_list(rows, z, (whole, []), None)[26][0], "missing")
        self.assertLess(score.judge_list(rows, z, (whole, []), None)[26][1], -1.2)
        self.assertIsNone(score.judge_list(rows, z, (whole[:4], []), None)[26])  # a list of a few says nothing about the rest
        shut = score.judge_list(rows, z, (whole, [("Unlisted Cafe", 46, -122.6835)]), "The city says so.")[26]
        self.assertEqual((shut[0], shut[2]), ("closed", "The city says so."))

    def test_an_official_list_has_the_last_word(self):
        x = dict.fromkeys(("fsq_closed", "fsq_doubted", "replaced", "osm_checked"), 0.0)
        says = lambda z, word, **more: score.verdict(score.settle(z, {**x, **{k: 1.0 for k in more if k in x}}, word, **{k: v for k, v in more.items() if k not in x}))
        self.assertEqual(says(-3.0, "open"), "ok")
        self.assertEqual(says(2.0, "closed"), "hidden")
        self.assertEqual(says(-0.5, None), "faded")
        self.assertEqual(score.settle(3.0, x, "open"), 3.0)
        self.assertGreaterEqual(score.chance(score.settle(-1.0, x, "open", added=True)), score.ADD)
        # Something else says it closed, or somebody went and saw it open.
        for k in ("fsq_closed", "fsq_doubted", "replaced", "doubted"):
            self.assertEqual(says(-1.0, "open", **{k: True}), "faded", k)
        self.assertEqual(says(0.0, "closed", osm_checked=True), "faded")

    def test_the_last_word_is_for_exact_names(self):
        rows = [seen("a", "Luna Pizza"), seen("b", "Luna Pizza Kitchen", lat=45.9)]
        evidence.attach(rows, [], None)
        got = score.judge_list(rows, [0.0, 0.0], ([("Luna Pizza", r["lat"], r["lng"]) for r in rows], []), None)
        self.assertEqual([(w[0], w[3]) for w in got], [("open", True), ("open", False)])

    def test_weigh_settles_but_not_by_a_slow_list(self):
        rows = [seen("a", "Lone Diner", ("foursquare",), source="Foursquare", status=None, confidence=0.4, prev=False)]
        evidence.attach(rows, [], None)
        found = ([("Lone Diner", rows[0]["lat"], rows[0]["lng"])], [])
        none = mock.patch.multiple(checks, check_chains=lambda r: [])
        for slow, want in ((set(), "ok"), ({"clark"}, "faded")):
            with none, mock.patch.object(lists, "fetch", lambda n, a: found), mock.patch.object(lists, "SLOW", slow), \
                    mock.patch.object(score, "base", lambda x: -3.0), mock.patch("builtins.print"):
                ingest.weigh(rows, (45.81, -122.69, 45.82, -122.68), None, TODAY)
            self.assertEqual(score.verdict(rows[0]["score"]), want)

    def test_a_current_oregon_license_settles_it(self):
        for result, want in (("open", "ok"), ("lapsed", "closed")):
            rows = [seen("a", "Lone Diner", ("foursquare",), source="Foursquare", region="US-OR", prev=False)]
            evidence.attach(rows, [], None)
            with mock.patch.multiple(checks, check_chains=lambda r: [], check_olcc=lambda r, l: [{"id": "a", "result": result, "note": None}]), \
                    mock.patch.object(score, "base", lambda x: -3.0), mock.patch("builtins.print"):
                ingest.weigh(rows, (44.0, -123.1, 44.1, -123.0), [{}], TODAY)
            self.assertEqual(score.verdict(rows[0]["score"]), want)

    def test_a_list_ends_at_its_border(self):
        a = [seen(f"a{i}", f"Known Place {chr(65 + i)}{chr(97 + i)}x", lat=45 + i / 1000) for i in range(26)]
        b = [seen(f"b{i}", f"Other Spot {chr(65 + i)}{chr(97 + i)}q", lat=46 + i / 1000) for i in range(26)]
        rows = a + b + [seen("in", "Unlisted Cafe", lat=45.01), seen("out", "Unlisted Diner", lat=46.01)]
        evidence.attach(rows, [], None)
        got = score.judge_list(rows, [4.0] * 52 + [0.0, 0.0], ([(r["name"], r["lat"], r["lng"]) for r in a], []), None)
        self.assertEqual(got[52][0], "missing")
        self.assertIsNone(got[53])

    def test_reason(self):
        r = seen("a", "A Place"); r["fsq"] = {"state": "closed", "date": "2025-03-02"}
        x = {"fsq_closed": 1.0, "fsq_doubted": 0.0, "alone": 0.0}
        self.assertEqual(score.reason(r, x, [], TODAY), "Foursquare marked it closed in March 2025.")
        self.assertEqual(score.reason(r, x, ["Its license ran out."], TODAY), "Its license ran out.")


class Lists(unittest.TestCase):
    def test_madrid_coordinates(self):
        lat, lng = lists._utm30(440554.59, 4475338.53)
        self.assertAlmostEqual(lat, 40.4266, places=2)
        self.assertAlmostEqual(lng, -3.7009, places=2)

    def test_points_skip_what_has_no_spot(self):
        rows = [{"n": "A", "m": "B", "la": "1", "lo": "2"}, {"n": "C", "la": "", "lo": "2"}, {"n": "[ND]", "la": "1", "lo": "2"}]
        self.assertEqual(sorted(lists._pts(rows, ("n", "m"), "la", "lo")), [("A", 1.0, 2.0), ("B", 1.0, 2.0)])


class Tidy(unittest.TestCase):
    def test_bars_that_serve_food(self):
        self.assertTrue(tidy.serves_food("Fuel Bistro & Wine", "wine_bar"))
        self.assertTrue(tidy.serves_food("Low Bar", "bar"))
        self.assertFalse(tidy.serves_food("Lane Cellars", "winery"))
        self.assertTrue(tidy.serves_food("Maryhill Winery Tasting Room & Bistro", "winery"))
        self.assertTrue(tidy.serves_food("Tai Chin Restaurant", None))
        self.assertFalse(tidy.serves_food("Curtis Restaurant Equipment", None))

    def test_names(self):
        self.assertEqual(tidy.real_name("Pizza Takeout & Delivery", "Papa Murphy's", "AllThePlaces"), "Papa Murphy's")
        self.assertEqual(tidy.real_name("Tigard 3", "Bobablastic", "AllThePlaces"), "Bobablastic")
        self.assertEqual(tidy.real_name("Crumbl - Camas", "Crumbl", "AllThePlaces"), "Crumbl - Camas")
        self.assertEqual(tidy.real_name("Foodlandia", "Thai Thai", "meta"), "Foodlandia")
        self.assertEqual(tidy.real_name("J & Suh Corporation Dba Peachwave Frozen Yogurt", None, "BrightQuery"), "Peachwave Frozen Yogurt")
        self.assertEqual(tidy.real_name("Joy Poke Llc", None, "BrightQuery"), "Joy Poke")

    def test_addresses(self):
        a = tidy.address_key("1214 SW Scotton Way Ste 117", "98604-1234")
        self.assertEqual(a, tidy.address_key("1214 Southwest Scotton Way", "98604"))
        self.assertEqual(tidy.address_key("5801 N. Pioneer Canyon Drive", "98642"), ("5801", "n pioneer canyon dr", "98642"))
        self.assertIsNone(tidy.address_key("Columbia River Highway", "97056"))
        self.assertEqual((tidy.unit("7000 Ne Airport Way # C2166"), tidy.unit("109 S 65th Ave")), ("c2166", None))

    def test_moves_only_far_unconfirmed_places(self):
        points = tidy.address_points([("5801", "North PIONEER CANYON Drive", "98642", 45.818019, -122.6886)])
        far = place("a", "In-N-Out Burger", "5801 N. Pioneer Canyon Drive", lat=45.81882, lng=-122.71167)
        near = place("b", "Next door", "5801 N Pioneer Canyon Dr", lat=45.8182, lng=-122.6889)
        seen = place("c", "Seen there", "5801 N Pioneer Canyon Dr", lat=45.81882, lng=-122.71167)
        self.assertEqual(tidy.fix_spots([far, near, seen], points, {"c"}), 1)
        self.assertEqual((far["lat"], far["lng"]), (45.818019, -122.6886))

    def doubles(self, *places):
        tidy.mark_doubles(list(places))
        return {p["id"]: p["same_as"] for p in places}

    def test_doubles(self):
        self.assertEqual(self.doubles(place("f", "Papa Pete's Pizza", source="Foursquare"), place("m", "Papa Pete's Pizza")), {"f": "m", "m": None})
        self.assertEqual(self.doubles(place("m", "Papa Pete's Pizza"), place("w", "Fuel Bistro & Wine", "109 S 65th Ave Ste 108")), {"m": None, "w": None})
        # the same name at its own address across the street, and in another suite
        self.assertEqual(self.doubles(place("a", "Starbucks"), place("b", "Starbucks", "110 S 65th Ave")), {"a": None, "b": None})
        self.assertEqual(self.doubles(place("a", "Starbucks", "109 S 65th Ave #1"), place("b", "Starbucks", "109 S 65th Ave #2")), {"a": None, "b": None})
        # a cart is not the yard it stands in
        self.assertEqual(self.doubles(place("a", "Tita's Kitchen - Portland Mercado", source="BrightQuery"), place("b", "Portland Mercado")), {"a": None, "b": None})


class Checks(unittest.TestCase):
    def test_who_needs_confirming(self):
        self.assertFalse(checks.is_weak(place("a", "A")))
        for weaker in ({"source": "Foursquare"}, {"status": None}, {"confidence": 0.8}):
            self.assertTrue(checks.is_weak(place("a", "A", **weaker)), weaker)

    def test_who_needs_confirming_abroad(self):
        self.assertFalse(checks.is_weak(place("a", "A", country="JP", status=None, confidence=0.96)))
        self.assertTrue(checks.is_weak(place("a", "A", country="JP", status=None, confidence=0.9)))
        self.assertTrue(checks.is_weak(place("a", "A", country="JP", source="Foursquare", confidence=0.99)))

    def test_crowded_squares_keep_the_surest(self):
        rows = [{**place(str(i), f"P{i}"), "score": i / 10, "same_as": None} for i in range(10)]
        rows.append({**place("d", "P9"), "score": 5.0, "same_as": "9"})
        with mock.patch.object(ingest, "MOST", 3):
            self.assertEqual({r["id"] for r in ingest.leave_out(rows)}, {"9", "8", "7"})

    def test_chain_lists(self):
        shops = [place(str(i), "Papa Murphy's | Take 'N' Bake Pizza", lat=45 + i / 10) for i in range(6)]
        gone = place("gone", "Papa Murphy's Pizza", lat=46.5, source="Microsoft")
        found = [(s["lat"], s["lng"]) for s in shops]
        with chain_list(found):
            r = {x["id"]: x["result"] for x in checks.check_chains([*shops, gone])}
        self.assertEqual(r, {**{str(i): "open" for i in range(6)}, "gone": "closed"})
        with chain_list(found[:3]):  # a list with holes says nothing
            self.assertEqual(checks.check_chains([*shops, gone]), [])

    def test_names_in_other_scripts(self):
        for a, b, same in [("スターバックス コーヒー 渋谷店", "スターバックスコーヒー", True), ("松屋", "松屋 新宿店", True), ("Café Ñandú", "Cafe Nandu", True),
                           ("ﾏｸﾄﾞﾅﾙﾄﾞ", "マクドナルド", True), ("吉野家", "松屋", False), ("寿司", "寿司", True), ("麥當勞", "星巴克", False)]:
            self.assertEqual(checks.same_name(checks.norm(a), checks.norm(b)), same, (a, b))
        self.assertTrue(checks.starts(checks.norm("マクドナルド新宿店"), checks.norm("マクドナルド")))
        self.assertFalse(checks.starts(checks.norm("Subwayish"), "subway"))

    def test_an_unfinished_chain_run_is_skipped(self):
        runs = [{"run_id": d, "output_url": f"https://x/{d}/output.zip", "stats_url": d} for d in ("2026-12-05", "2026-12-19", "2026-12-12")]
        whole = {"results": [{"spider": f"s{i}", "features": 1} for i in range(1200)]}

        def get(url, timeout):
            if url == checks.ATP:
                return runs
            if url == "2026-12-19":
                raise ValueError("empty")
            return whole
        with mock.patch.object(checks, "_atp", get):
            self.assertEqual(checks.newest_run()["at"], "https://x/2026-12-12/output/")

    def test_chain_files_by_country(self):
        with mock.patch.dict(checks._run, {"files": {"subway", "subway_jp", "subway_us", "burger_king_be_lu", "subway_surfers_us"}}, clear=True):
            self.assertEqual(set(checks.chain_files("subway", {"JP"})), {"subway", "subway_jp"})
            self.assertEqual(checks.chain_files("burger_king", {"LU"}), ["burger_king_be_lu"])


class Groceries(unittest.TestCase):
    def test_which_ones(self):
        def shop(name, what, category): return place(name, name, what=what, category=category)
        got = tidy.groceries([shop("Trader Joe's", "maybe grocery", "specialty_foods_store"), shop("Olive Oils & Vinegars", "maybe grocery", "specialty_foods_store"),
                              shop("Corner Foods", "grocery", "grocery_store"), shop("Safeway Pharmacy", "grocery", "grocery_store"),
                              shop("365 Convenience Store", "grocery", "grocery_store")], [("trader joes", 45.8155, -122.6835)])
        self.assertEqual([(r["name"], r["category"]) for r in got], [("Trader Joe's", checks.GROCERY), ("Corner Foods", checks.GROCERY)])

    def test_they_leave_restaurants_alone(self):
        cafe = seen("a", "Coffee Bar", backers=("meta",), category="coffee_shop")
        market = seen("b", "Safeway", backers=("meta", "foursquare", "microsoft"), category=checks.GROCERY)
        evidence.attach([cafe, market], [], None)
        self.assertFalse(cafe["replaced"], "inside the supermarket, not instead of it")
        self.assertNotIn(market, score.known([market] * 30))
        # A list of restaurants says nothing about a grocery store it lacks.
        sure = [seen(str(i), f"Grill {i}", lat=45.8 + i / 1000) for i in range(40)]
        evidence.attach(sure, [], None)
        words = score.judge_list(sure + [market], [3.0] * 41, ([(f"Grill {i}", 45.8 + i / 1000, -122.6835) for i in range(40)], []), None)
        self.assertEqual((words[0][0], words[-1]), ("open", None))


class Stops(unittest.TestCase):
    def test_shops_that_make_food_are_places_to_eat(self):
        rows = [place("a", "Woodland Corner Store and Deli", category="convenience_store"), place("b", "Plaid Pantry", category="convenience_store"),
                place("c", "Kitchen Concepts NW", category="contractor"), place("d", "Hoffman Market", category="grocery_store")]
        self.assertEqual([(r["id"], r["category"]) for r in tidy.misfiled(rows, [])], [("a", "delicatessen")])

    def test_the_pumps_and_their_shop_are_one_stop(self):
        rows = [seen("shop", "ExtraMile", ("meta",), category="convenience_store"), seen("pumps", "Chevron", ("meta", "microsoft"), category="fueling_station"),
                seen("other", "7-Eleven", category="convenience_store", lat=45.82, address="1 Elm St"), seen("drugs", "Rite Aid", category="convenience_store", lat=45.83),
                seen("far", "Shell", category="gas_station", lat=45.8163)]  # 90 m away under the same address
        got = tidy.stops(rows)
        self.assertEqual(sorted((r["name"], r["category"]) for r in got), [("7-Eleven", checks.CORNER), ("Chevron", checks.GAS)])

    def test_a_list_of_restaurants_says_nothing_about_a_gas_station(self):
        gas = seen("g", "Shell", category=checks.GAS)
        evidence.attach([gas], [], None)
        self.assertEqual(score.judge_list([gas], [0.0], ([("Pho Van", 45.8155, -122.6835)], []), None), [None])


class Lookup(unittest.TestCase):
    ASK = {"id": "1", "name": "El Patron", "address": None, "lat": 45.905, "lng": -122.745}

    def found(self, id, name, **more):
        return {"id": id, "name": name, "top": "food_and_drink", "category": "restaurant", "confidence": 0.8, "address": None, "lat": 45.9, "lng": -122.74, **more}

    def test_the_one_that_was_meant(self):
        far = self.found("far", "Tacos El Patron", address="17300 SW Baseline Rd", lat=45.51)
        here = self.found("here", "El Patron Mexican Food", address="620 Goerig St", lat=46.13)  # in the wrong place
        near = self.found("near", "El Patron Mexican Food", address="9 Main St")
        self.assertEqual(lookup.best(self.ASK, [far, near])["id"], "near")
        self.assertEqual(lookup.best({**self.ASK, "address": "620 Goerig Street"}, [far, near, here])["id"], "here")
        self.assertIsNone(lookup.best(self.ASK, [self.found("x", "La Casa"), self.found("y", "El Patron Tires", top="services", category="tire_shop")]))
        self.assertIsNone(lookup.best({**self.ASK, "name": "Joe"}, [self.found("j", "Trader Joe's"), self.found("k", "Joe Smith Law", top="services")]))

    def test_what_people_asked_for_comes_along(self):
        here, everything = seen("a", "Taco House"), [seen("b", "Corner Store", category="hardware_store", confidence=0.3)]
        rows = [here]
        got = lookup.wanted_rows([{"id": "a", "name": "Taco House", "lat": 45.8, "lng": -122.6, "category": None},
                                  {"id": "b", "name": "Corner Store", "lat": 45.8, "lng": -122.6, "category": "restaurant"},
                                  {"id": "usr-1", "name": "Pop's Deli", "lat": 45.8, "lng": -122.6, "category": "delicatessen", "address": "1 Elm St", "postcode": "98642"},
                                  {"id": "usr-2", "name": "Elsewhere", "lat": 10, "lng": 10, "category": "cafe"}], rows, everything, lambda r: r["lat"] > 40)
        self.assertTrue(here["asked"])
        self.assertEqual([(r["id"], r["category"]) for r in got], [("b", "restaurant"), ("usr-1", "delicatessen")])
        # OpenStreetMap has it and somebody missed it: that shows without a doubt.
        evidence.attach(got, [mapped("Pop's Deli", lat=45.8, lng=-122.6)], None)
        plain = score.base(score.signals(got, TODAY)[1])
        self.assertEqual(score.verdict(plain + score.ASKED), "ok")
        self.assertTrue(all(k in got[1] for k in ("id", "name", "phone", "website", "brand", "source", "prev", "confidence")))

    def test_a_place_goes_back_to_its_own_address(self):
        lost, right = place("lost", "El Patron", "620 Goerig St", lat=46.13, lng=-122.93), place("right", "Cafe", "1 Elm St", lat=45.9, lng=-122.7)
        on_map = place("on map", "Moved Grill", "2 Elm St", lat=46.1, lng=-122.9)
        at = {tidy.address_key(r["address"], r["postcode"]): (45.902, -122.745) for r in (lost, on_map)} | {tidy.address_key("1 Elm St", "98642"): (45.9, -122.7)}
        con = mock.Mock()
        with mock.patch.multiple(evidence, rows_in=lambda *a: [lost, right, on_map], fetch_osm=lambda *a: [mapped("Moved Grill", 46.1, -122.9)]), \
                mock.patch.object(ingest, "address_points", lambda *a: at):
            self.assertEqual(ingest.relocate(con, "r", (45.75, -123, 46, -122.5)), 1)
        self.assertEqual(con.executemany.call_args[0][1], [(45.902, -122.745, "lost")])


if __name__ == "__main__":
    unittest.main()
