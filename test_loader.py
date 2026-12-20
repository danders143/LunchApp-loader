"""python -m unittest (no network needed)"""
import datetime as dt
import unittest
from unittest import mock

import checks
import tidy


def place(id, name, address="109 S 65th Ave", source="meta", **more):
    return {"id": id, "name": name, "address": address, "postcode": "98642", "lat": 45.8155, "lng": -122.6835, "phone": None,
            "website": None, "category": "pizza_restaurant", "source": source, "status": "open", "confidence": 0.95, **more}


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

    def test_chain_lists(self):
        shops = [place(str(i), "Papa Murphy's | Take 'N' Bake Pizza", lat=45 + i / 10) for i in range(6)]
        gone = place("gone", "Papa Murphy's Pizza", lat=46.5, source="Microsoft")
        found = [(s["lat"], s["lng"]) for s in shops]
        with mock.patch.object(checks, "fetch_chain", lambda f: found):
            r = {x["id"]: x["result"] for x in checks.check_chains([*shops, gone])}
        self.assertEqual(r, {**{str(i): "open" for i in range(6)}, "gone": "closed"})
        with mock.patch.object(checks, "fetch_chain", lambda f: found[:3]):  # a list with holes says nothing
            self.assertEqual(checks.check_chains([*shops, gone]), [])

    def test_old_entries(self):
        old = place("a", "A", source="Foursquare", updated="2025-04-23")
        new = place("b", "B", source="Foursquare", updated="2026-11-13")
        r = checks.check_old([old, new, {**old, "id": "c"}], {"c"}, dt.date(2026, 12, 19))
        self.assertEqual([(x["id"], x["note"]) for x in r], [("a", "Nothing has confirmed it since April 2025.")])


if __name__ == "__main__":
    unittest.main()
