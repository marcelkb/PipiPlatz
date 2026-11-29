import os, sys, unittest
from unittest import mock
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

class RestChainToilet(unittest.TestCase):
    """SANIFAIR / Serways run the toilets of the Autobahn Raststätten (381 of 446 in Germany lie within
    400 m of a motorway); the rest are station and city toilets, paid and kept apart from plain WCs."""

    def toilet(self, at_motorway, **tags):
        with mock.patch.object(app, "localOnMotorway", lambda lat, lon, within: at_motorway):
            return app.to_poi(el(1, 50.0, 8.0, amenity="toilets", **tags))

    def test_a_sanifair_toilet_at_the_motorway_is_a_raststaette(self):
        p = self.toilet(True, brand="SANIFAIR", operator="SANIFAIR GmbH", fee="yes")
        self.assertEqual((p["kind"], p["name"], p["sub"]), ("raststaette", "Raststätte", ""))

    def test_a_serways_toilet_at_the_motorway_is_a_raststaette(self):
        self.assertEqual(self.toilet(True, operator="Serways")["kind"], "raststaette")

    def test_a_sanifair_toilet_in_town_is_a_wc_of_its_own_name(self):
        p = self.toilet(False, operator="SANIFAIR GmbH", name="Hauptbahnhof", fee="yes")
        self.assertEqual((p["kind"], p["name"], p["sub"]), ("wc", "SANIFAIR-WC", "Hauptbahnhof"))

    def test_both_carry_the_premium_note(self):
        self.assertEqual(self.toilet(False, operator="SANIFAIR GmbH")["premium"], "SANIFAIR")
        self.assertEqual(self.toilet(True, operator="Serways")["premium"], "Serways")
        self.assertNotIn("premium", app.to_poi(el(1, 50, 8, amenity="toilets", name="WC am Markt")))

    def test_without_local_motorway_data_it_stays_a_sanifair_wc(self):
        self.assertEqual(self.toilet(None, brand="SANIFAIR")["name"], "SANIFAIR-WC")

    def test_the_toilet_inside_a_mapped_raststaette_is_one_row(self):
        with mock.patch.object(app, "localOnMotorway", lambda lat, lon, within: True), \
             mock.patch.object(app, "crossesMotorway", lambda a, b: False):
            out = pois(el(1, 48.0, 9.0, highway="services", name="Fürholzen (West)"),
                       el(2, 48.001, 9.0, amenity="toilets", brand="SANIFAIR"))
        self.assertEqual([p["id"] for p in out], ["node1"])

    def test_a_raststaette_only_across_the_motorway_does_not_swallow_the_toilet(self):
        # the area of this side is not mapped: folding it into the mirror would hide this side
        with mock.patch.object(app, "localOnMotorway", lambda lat, lon, within: True), \
             mock.patch.object(app, "crossesMotorway", lambda a, b: True):
            out = pois(el(1, 48.0, 9.0, highway="services", name="Fernthal West"),
                       el(2, 48.001, 9.0, amenity="toilets", brand="SANIFAIR"))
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
