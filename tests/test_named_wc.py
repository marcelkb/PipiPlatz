import os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app

def el(id, lat, lon, **tags):
    return {"type": "node", "id": id, "lat": lat, "lon": lon, "tags": tags}

def pois(*els):
    return app.dedupe([p for p in map(app.to_poi, els) if p])

# ===== Acceptance criteria =====

class NamedToilet(unittest.TestCase):
    """Geismühle (A 57) has no highway=services in OSM, only two SANIFAIR toilets named
    "Raststätte Geismühle West/Ost": it was listed as a WC among the town toilets."""

    def test_a_toilet_named_raststaette_is_a_raststaette(self):
        p = app.to_poi(el(1, 51.31, 6.63, amenity="toilets", name="Raststätte Geismühle West", fee="yes"))
        self.assertEqual((p["kind"], p["name"], p["sub"], p["wc"]),
                         ("raststaette", "Raststätte", "Geismühle West", True))

    def test_the_same_raststaette_mapped_as_area_and_toilet_is_one_row(self):
        out = pois(el(1, 48.0, 9.0, highway="services", name="Serways Raststätte Denkendorf Nord"),
                   el(2, 48.001, 9.001, amenity="toilets", name="Raststätte Denkendorf"))
        self.assertEqual([p["id"] for p in out], ["node1"])

    def test_the_other_direction_next_door_stays_its_own_raststaette(self):
        out = pois(el(1, 50.0, 10.0, highway="services", name="Raststätte Thüringer Wald Nord"),
                   el(2, 50.002, 10.0, amenity="toilets", name="Raststätte Thüringer Wald Süd"))
        self.assertEqual([p["kind"] for p in out], ["raststaette", "raststaette"])

# ===== Core behavior =====

class Unchanged(unittest.TestCase):

    def test_a_toilet_with_another_name_stays_a_wc(self):
        self.assertEqual(app.to_poi(el(1, 50, 8, amenity="toilets", name="WC am Markt"))["kind"], "wc")

    def test_a_same_named_area_far_away_does_not_swallow_the_toilet(self):
        out = pois(el(1, 48.0, 9.0, highway="services", name="Raststätte Denkendorf"),
                   el(2, 48.02, 9.0, amenity="toilets", name="Raststätte Denkendorf"))
        self.assertEqual(len(out), 2)

if __name__ == "__main__":
    unittest.main()
