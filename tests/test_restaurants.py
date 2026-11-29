import os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
import build_pois

def poi(**tags):
    return app.to_poi({"type": "node", "id": 1, "lat": 50.0, "lon": 8.0, "tags": tags})

def selected(**tags):
    """Would a search fetch this place? The selectors of app.GROUPS, evaluated like the builder does."""
    return any(build_pois.matches(s, tags) for s in build_pois.POI_SEL)

L_OSTERIA = {"amenity": "restaurant", "name": "L'Osteria", "brand": "L'Osteria", "brand:wikidata": "Q17323478"}
EXTRABLATT = {"amenity": "cafe", "name": "Cafe Extrablatt", "brand": "Cafe Extrablatt", "brand:wikidata": "Q1025505"}

# ===== Acceptance criteria =====

class ChainRestaurants(unittest.TestCase):
    """Sit-down chains (L'Osteria, Extrablatt ...) are listed under Restaurants with a WC."""

    def test_a_chain_restaurant_is_fetched_without_a_toilet_tag(self):
        self.assertTrue(selected(**L_OSTERIA))
        self.assertTrue(selected(**EXTRABLATT))

    def test_a_chain_restaurant_is_a_restaurant_with_a_wc(self):
        p = poi(**L_OSTERIA)
        self.assertEqual((p["kind"], p["wc"]), ("other", True))

    def test_a_chain_cafe_is_a_cafe_with_a_wc(self):
        # Marcel: cafes get their own chip, apart from the restaurants
        p = poi(**EXTRABLATT)
        self.assertEqual((p["kind"], p["wc"]), ("cafe", True))

    def test_a_chain_tagged_without_toilets_is_dropped(self):
        self.assertIsNone(poi(toilets="no", **L_OSTERIA))
        self.assertIsNone(poi(toilets="no", **EXTRABLATT))

    def test_the_page_has_a_cafe_chip(self):
        with open(os.path.join(os.path.dirname(app.__file__), "static", "index.html"), encoding="utf-8") as f:
            html = f.read()
        self.assertIn("cafe:['cafe','Café']", html)
        self.assertIn('<symbol id="i-cafe"', html)

class IceCreamShops(unittest.TestCase):
    """An Eisdiele is listed, under Café, only when OSM says it has a toilet."""

    def test_an_ice_cream_shop_with_a_toilet_is_a_cafe_with_a_wc(self):
        for tags in ({"amenity": "ice_cream", "name": "Eiscafé Venezia", "toilets": "yes"},
                     {"amenity": "cafe", "cuisine": "ice_cream", "name": "Eiscafé Dolomiti", "toilets": "yes"},
                     {"amenity": "ice_cream", "name": "Eis Bella", "toilets": "customers"}):
            with self.subTest(tags=tags):
                self.assertTrue(selected(**tags))
                p = poi(**tags)
                self.assertEqual((p["kind"], p["wc"]), ("cafe", True))

    def test_a_toilet_only_for_customers_is_marked_so(self):
        # the list and the map popup say "WC nur für Gäste"
        self.assertIs(poi(amenity="ice_cream", name="Eis Bella", toilets="customers")["guests"], True)
        self.assertNotIn("guests", poi(amenity="ice_cream", name="Eis Bella", toilets="yes"))

    def test_the_page_shows_the_customers_only_note(self):
        with open(os.path.join(os.path.dirname(app.__file__), "static", "index.html"), encoding="utf-8") as f:
            html = f.read()
        self.assertGreaterEqual(html.count("WC nur für Gäste"), 2)  # list row and popup

    def test_an_ice_cream_shop_without_a_toilet_tag_is_not_fetched(self):
        self.assertFalse(selected(amenity="ice_cream", name="Eis Bella"))
        self.assertFalse(selected(amenity="ice_cream", name="Eis Bella", toilets="no"))
        self.assertFalse(selected(amenity="cafe", cuisine="ice_cream", name="Eiscafé Dolomiti"))

# ===== Core behavior =====

class OtherCafes(unittest.TestCase):

    def test_a_coffee_chain_is_not_fetched(self):
        # station and mall branches often have no toilet of their own
        self.assertFalse(selected(amenity="cafe", name="Starbucks", **{"brand:wikidata": "Q37158"}))

    def test_an_unnamed_ice_cream_shop_is_called_eisdiele(self):
        self.assertEqual(poi(amenity="ice_cream", toilets="yes")["name"], "Eisdiele")

    def test_the_builder_keeps_the_tags_the_rules_need(self):
        self.assertIn("brand:wikidata", build_pois.KEEP)
        self.assertIn("cuisine", build_pois.KEEP)
        self.assertIn(("amenity", "ice_cream"), build_pois.PREFILTER)

if __name__ == "__main__":
    unittest.main()
