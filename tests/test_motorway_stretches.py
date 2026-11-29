import os, sys, unittest
from unittest import mock
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["PIPI_NO_LOCAL"] = "1"  # the stops are stubbed; the local data file would answer first
import app

def step(ref, lon0, lon1, lat=50.0):
    """A west-to-east OSRM step on `ref` from lon0 to lon1, one point per 0.01 degree (~700 m)."""
    n = round((lon1 - lon0) / 0.01)
    return {"ref": ref, "distance": n * 715, "duration": n * 25,
            "geometry": {"coordinates": [[lon0 + i * 0.01, lat] for i in range(n + 1)]}}

def route(*steps):
    cs = [c for s in steps for c in s["geometry"]["coordinates"]]
    return {"legs": [{"steps": list(steps)}], "geometry": {"coordinates": cs},
            "distance": sum(s["distance"] for s in steps), "duration": sum(s["duration"] for s in steps)}

# ===== Acceptance criteria =====

class MotorwayStretches(unittest.TestCase):
    """The map draws the Autobahn part of the route in blue with an "A 57" shield."""

    def test_each_autobahn_stretch_comes_with_its_ref(self):
        r = route(step("B 224", 8.0, 8.05), step("A 2", 8.05, 8.2), step("A 57", 8.2, 8.4), step("", 8.4, 8.45))
        got = app.motorwayStretches(r)
        self.assertEqual([s["ref"] for s in got], ["A 2", "A 57"])
        self.assertEqual(got[0]["pts"][0], [50.0, 8.05])
        self.assertAlmostEqual(got[1]["pts"][-1][1], 8.4)

    def test_the_search_along_the_route_sends_the_stretches(self):
        r = route(step("L 511", 8.0, 8.05), step("A 3", 8.05, 8.3))
        with mock.patch.object(app, "osrmRoutes", lambda *a, **kw: [r]), \
             mock.patch.object(app, "fetchAll", lambda q, w, deadline=None: ([], [], 0, 0)):
            got = app.app.test_client().post("/api/along", json={"from": [50.0, 8.0], "to": [50.0, 8.3]}).get_json()
        self.assertEqual([s["ref"] for s in got["mwy"]], ["A 3"])

# ===== Core behavior =====

class StretchEdges(unittest.TestCase):

    def test_steps_on_the_same_autobahn_are_one_stretch(self):
        # OSRM splits the road at every exit it passes ("continue" steps)
        got = app.motorwayStretches(route(step("A 1", 8.0, 8.1), step("A 1;E 37", 8.1, 8.2)))
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["ref"], "A 1")

    def test_the_autobahn_ref_wins_over_the_european_one(self):
        self.assertEqual(app.motorwayStretches(route(step("E 35;A 3", 8.0, 8.1)))[0]["ref"], "A 3")

    def test_a_route_without_autobahn_has_no_stretch(self):
        self.assertEqual(app.motorwayStretches(route(step("B 8", 8.0, 8.1))), [])

if __name__ == "__main__":
    unittest.main()
