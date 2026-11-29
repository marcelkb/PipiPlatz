import os, re, shutil, subprocess, tempfile, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHROME = next((p for p in (os.environ.get("CHROME"), shutil.which("chrome"), shutil.which("google-chrome"),
                           "C:/Program Files/Google/Chrome/Application/chrome.exe") if p and os.path.exists(p)), None)

# Runs in the real page (headless Chrome, fetch mocked): one route searched, then a new one asked for.
PROBE = r"""
<script>
window.addEventListener('load',()=>setTimeout(async()=>{
  const res=[];
  const line=(lon)=>[[51,lon],[50.9,lon],[50.8,lon]];
  const answer={'/api/along':{route:line(7),total:22000,duration:900,pois:[],mwy:[],via_along:[],tl:[[0,0],[22000,900]]},
                '/api/routes':{routes:[{route:line(9),total:22000,duration:900,roads:[]},{route:line(9.1),total:23000,duration:960,roads:[]}]}};
  window.fetch=url=>{const a=answer[url.split('?')[0]];
    return a?Promise.resolve({status:200,json:()=>Promise.resolve(JSON.parse(JSON.stringify(a)))}):Promise.reject(new TypeError('offline'))};
  const paths=()=>document.querySelectorAll('.leaflet-overlay-pane path').length;
  dest={lat:50.8,lon:7,name:'Ziel A'};
  await alongSearch({},alongSeq,true);
  res.push('searched='+paths());
  dest={lat:50.8,lon:9,name:'Ziel B'};
  await loadRoutes([51,9],'new');
  res.push('choice='+paths());
  document.title='RESULT|'+res.join(';');
},1500));
</script></body>"""

def runPage():
    html = open(os.path.join(ROOT, "static", "index.html"), encoding="utf-8").read()
    with tempfile.TemporaryDirectory() as tmp:
        page = os.path.join(tmp, "probe.html")
        with open(page, "w", encoding="utf-8") as f:
            f.write(html.replace("</body>", PROBE))
        out = subprocess.run([CHROME, "--headless=new", "--disable-gpu", "--user-data-dir=" + os.path.join(tmp, "prof"),
                              "--window-size=420,800", "--virtual-time-budget=30000", "--dump-dom",
                              "file:///" + page.replace("\\", "/")],
                             capture_output=True, text=True, encoding="utf-8", timeout=120).stdout
    m = re.search(r"<title>RESULT\|([^<]*)", out)
    return m.group(1) if m else None

# ===== Acceptance criteria =====

@unittest.skipUnless(CHROME, "Chrome is needed to run the page")
class NewRouteReplacesOld(unittest.TestCase):
    """A new route search drew its route options on top of the route searched before."""

    @classmethod
    def setUpClass(cls):
        cls.result = runPage()
        if cls.result is None:
            raise unittest.SkipTest("the page did not finish (Leaflet from unpkg needs the network)")

    def test_the_searched_route_is_on_the_map(self):
        self.assertIn("searched=2", self.result)  # dark edge + yellow line

    def test_the_route_choice_shows_only_the_new_routes(self):
        self.assertIn("choice=3", self.result)  # grey option, chosen option with its yellow line

if __name__ == "__main__":
    unittest.main()
