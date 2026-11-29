import os, sys, unittest
from unittest import mock
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app

RURAUE_WEST = {"type": "way", "id": 342686293, "center": {"lat": 50.9307, "lon": 6.3383},
               "tags": {"highway": "rest_area", "name": "Rastplatz Ruraue West", "toilets": "yes"}}

# ===== Acceptance criteria =====

class Corrections(unittest.TestCase):
    """Marcel's own corrections (corrections.json) win over OSM: a well-kept toilet that is no SANIFAIR."""

    def test_ruraue_is_a_premium_wc(self):
        p = app.to_poi(RURAUE_WEST)
        self.assertEqual((p["kind"], p["premium"]), ("rastplatz", "gepflegt"))

    def test_both_sides_of_ruraue_are_in_the_file(self):
        self.assertEqual(app.CORRECTIONS["way342686293"]["premium"], "gepflegt")
        self.assertEqual(app.CORRECTIONS["way342686292"]["premium"], "gepflegt")

# ===== Core behavior =====

class CorrectionEdges(unittest.TestCase):

    def test_the_reason_stays_in_the_file(self):
        self.assertNotIn("why", app.to_poi(RURAUE_WEST))

    def test_a_place_without_correction_is_unchanged(self):
        with mock.patch.object(app, "CORRECTIONS", {}):
            self.assertNotIn("premium", app.to_poi(RURAUE_WEST))

if __name__ == "__main__":
    unittest.main()
