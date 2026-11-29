import json, os, re, shutil, subprocess, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HTML = open(os.path.join(ROOT, "static", "index.html"), encoding="utf-8").read()

def run(expr):
    """Evaluate a JS expression with the page's own kind filter (node), return it as JSON."""
    code = re.search(r"// <kind-filter>\n(.*?)// </kind-filter>", HTML, re.S).group(1)
    js = code + "\nprocess.stdout.write(JSON.stringify(" + expr + "));"
    out = subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)

SANIFAIR_WC = {"kind": "wc", "premium": "SANIFAIR"}
TOWN_WC = {"kind": "wc"}
SANIFAIR_RASTSTAETTE = {"kind": "raststaette", "premium": "SANIFAIR"}

def shown(chips, poi):
    return run("shownBy(new Set(%s),%s)" % (json.dumps(chips), json.dumps(poi)))

# ===== Acceptance criteria =====

@unittest.skipUnless(shutil.which("node"), "node is needed to run the page's own code")
class PremiumChip(unittest.TestCase):
    """The Premium-WC chip is a subset of WC: SANIFAIR/Serways toilets away from the motorway."""

    def test_only_premium_on_shows_only_the_premium_wcs(self):
        self.assertTrue(shown(["premium"], SANIFAIR_WC))
        self.assertFalse(shown(["premium"], TOWN_WC))

    def test_wc_on_shows_every_wc(self):
        self.assertTrue(shown(["wc"], SANIFAIR_WC))
        self.assertTrue(shown(["wc"], TOWN_WC))

    def test_a_rastplatz_corrected_to_premium_shows_under_premium(self):
        # Ruraue: no SANIFAIR, but a well-kept toilet (corrections.json); the Rastplatz chip is off at start
        self.assertTrue(shown(["premium"], {"kind": "rastplatz", "premium": "gepflegt"}))
        self.assertFalse(shown(["premium"], {"kind": "rastplatz"}))

    def test_a_sanifair_raststaette_stays_under_raststaette(self):
        self.assertFalse(shown(["premium"], SANIFAIR_RASTSTAETTE))
        self.assertTrue(shown(["raststaette"], SANIFAIR_RASTSTAETTE))

class PremiumChipInPage(unittest.TestCase):
    def test_raststaette_and_premium_wc_are_on_at_start(self):
        on = re.search(r"const DEFAULT_ON=\[([^\]]*)\]", HTML)
        self.assertIsNotNone(on, "DEFAULT_ON is no longer a list of chips")
        self.assertEqual(re.findall(r"'(\w+)'", on.group(1)), ["raststaette", "premium"])

    def test_the_page_has_the_chip(self):
        self.assertIn("premium:['wc','Premium-WC']", HTML)

if __name__ == "__main__":
    unittest.main()
