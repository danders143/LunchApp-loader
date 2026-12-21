"""python -m unittest (no network needed)"""
import datetime as dt
import unittest
from unittest import mock

import checks
import ingest
import tidy


def place(id, name, address="109 S 65th Ave", source="meta", **more):
    return {"id": id, "name": name, "address": address, "postcode": "98642", "lat": 45.8155, "lng": -122.6835, "phone": None,
            "website": None, "category": "pizza_restaurant", "source": source, "status": "open", "confidence": 0.95, **more}


def chain_list(found):
    """As if AllThePlaces had these spots for every chain."""
    checks._chain_files["x"] = found
    return mock.patch.multiple(checks, chain_files=lambda c, cc: ["x"], fetch_chain=lambda f: found)


def fsq(id, name, lat=45.8155, lng=-122.6835, closed=None, refreshed="2026-10-01", flags=""):
    return {"id": id, "name": name, "lat": lat, "lng": lng, "closed": closed, "refreshed": refreshed, "flags": flags}


class Foursquare(unittest.TestCase):
    today = dt.date(2026, 12, 21)

    def test_closed_flagged_open_and_gone(self):
        rows = [place("a", "Papa Pete's Pizza", source="Foursquare", record="f1"),
                place("b", "Tai Chin", source="Foursquare", record="f2"),
                place("c", "Low Bar", source="Microsoft"),
                place("d", "Gone Grill", source="Foursquare", record="f9"),
                place("e", "Nowhere Cafe", source="meta"),
                place("g", "Fresh Thai", source="Foursquare", record="f4"),
                place("h", "Burgerville", source="Foursquare", record="f5")]
        found = {f["id"]: f for f in checks.check_fsq(rows, [
            fsq("f1", "Papa Pete's Pizza", closed="2025-03-02"),
            fsq("f2", "Tai Chin", flags='["closed"]'),
            fsq("f3", "Low Bar", lat=45.8165),
            fsq("f4", "Fresh Thai"), fsq("f5", "Burgerville")], self.today)}
        self.assertEqual(found["a"]["result"], "closed")
        self.assertIn("March 2025", found["a"]["note"])
        self.assertEqual(found["b"]["result"], "lapsed")
        self.assertEqual(found["c"]["result"], "open")  # 111 m away, same name
        self.assertEqual(found["d"]["result"], "lapsed")  # its own Foursquare entry is gone
        self.assertNotIn("e", found)  # Foursquare doesn't know it: says nothing
        self.assertNotIn("g", found)  # Foursquare listing itself confirms nothing

    def test_reopened_under_a_new_entry_is_not_closed(self):
        rows = [place("a", "Papa Pete's Pizza", source="meta")]
        found = checks.check_fsq(rows, [fsq("f1", "Papa Pete's Pizza", closed="2024-01-01"), fsq("f2", "Papa Pete's Pizza")], self.today)
        self.assertEqual(found, [{"id": "a", "result": "open", "note": None}])

    def test_stale_entry_confirms_nothing_and_far_ones_dont_count(self):
        rows = [place("a", "Low Bar", source="meta"), place("b", "Tai Chin", source="meta")]
        found = checks.check_fsq(rows, [fsq("f1", "Low Bar", refreshed="2024-05-01"), fsq("f2", "Tai Chin", lat=45.83, closed="2025-01-01")], self.today)
        self.assertEqual(found, [])

    def test_gone_needs_ids_that_work(self):
        rows = [place(str(i), f"Place {i}", source="Foursquare", record=f"x{i}") for i in range(5)]
        self.assertEqual(checks.check_fsq(rows, [fsq("other", "Something Else")], self.today), [])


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
        rows = [{**place(str(i), f"P{i}", confidence=i / 10), "weak": i < 5, "same_as": None} for i in range(10)]
        rows.append({**place("d", "P9"), "weak": False, "same_as": "9"})
        with mock.patch.object(ingest, "MOST", 3):
            self.assertEqual({r["id"] for r in ingest.leave_out(rows, {"0"})}, {"0", "9", "8"})

    def test_chain_lists(self):
        shops = [place(str(i), "Papa Murphy's | Take 'N' Bake Pizza", lat=45 + i / 10) for i in range(6)]
        gone = place("gone", "Papa Murphy's Pizza", lat=46.5, source="Microsoft")
        found = [(s["lat"], s["lng"]) for s in shops]
        with chain_list(found):
            r = {x["id"]: x["result"] for x in checks.check_chains([*shops, gone])}
        self.assertEqual(r, {**{str(i): "open" for i in range(6)}, "gone": "closed"})
        with chain_list(found[:3]):  # a list with holes says nothing
            self.assertEqual(checks.check_chains([*shops, gone]), [])

    def test_old_entries(self):
        old = place("a", "A", source="Foursquare", updated="2025-04-23")
        new = place("b", "B", source="Foursquare", updated="2026-11-13")
        r = checks.check_old([old, new, {**old, "id": "c"}], {"c"}, dt.date(2026, 12, 19))
        self.assertEqual([(x["id"], x["note"]) for x in r], [("a", "Nothing has confirmed it since April 2025.")])

    def test_names_in_other_scripts(self):
        for a, b, same in [("スターバックス コーヒー 渋谷店", "スターバックスコーヒー", True), ("松屋", "松屋 新宿店", True), ("Café Ñandú", "Cafe Nandu", True),
                           ("ﾏｸﾄﾞﾅﾙﾄﾞ", "マクドナルド", True), ("吉野家", "松屋", False), ("寿司", "寿司", True), ("麥當勞", "星巴克", False)]:
            self.assertEqual(checks.same_name(checks.norm(a), checks.norm(b)), same, (a, b))
        self.assertTrue(checks.starts(checks.norm("マクドナルド新宿店"), checks.norm("マクドナルド")))
        self.assertFalse(checks.starts(checks.norm("Subwayish"), "subway"))

    def test_chain_files_by_country(self):
        with mock.patch.dict(checks._run, {"files": {"subway", "subway_jp", "subway_us", "burger_king_be_lu", "subway_surfers_us"}}, clear=True):
            self.assertEqual(set(checks.chain_files("subway", {"JP"})), {"subway", "subway_jp"})
            self.assertEqual(checks.chain_files("burger_king", {"LU"}), ["burger_king_be_lu"])


if __name__ == "__main__":
    unittest.main()
