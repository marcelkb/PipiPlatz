"""PipiPlatz - nearest toilet stops (Rastplatz, Raststaette, McDonald's, BK, supermarkets) in Germany.
Free data only: OpenStreetMap (Overpass), OSRM routing, Nominatim geocoding."""
import math, time, json, sqlite3, hashlib, os, re, bisect
from urllib.parse import urlparse, parse_qs, unquote, unquote_plus, urljoin
import requests
try:  # use the OS certificate store: Python's bundled CAs fail behind TLS-inspecting antivirus
    import truststore
    truststore.inject_into_ssl()
except ImportError:
    pass
from flask import Flask, abort, jsonify, request, send_from_directory
from werkzeug.exceptions import HTTPException

app = Flask(__name__, static_folder="static", static_url_path="")
UA = {"User-Agent": "PipiPlatz/1.0 (personal use)"}
OVERPASS = ["https://ovp.dresel.systems/api/interpreter",
            "https://overpass.openstreetmap.fr/api/interpreter",
            "https://overpass-api.de/api/interpreter",
            "https://overpass.private.coffee/api/interpreter",
            "https://overpass.kumi.systems/api/interpreter",
            "https://lz4.overpass-api.de/api/interpreter",
            "https://z.overpass-api.de/api/interpreter",
            "https://overpass.osm.jp/api/interpreter",
            "https://overpass.nchc.org.tw/api/interpreter"]
# Only add servers that cover the whole world: a regional one (e.g. overpass.osm.ch, Switzerland only)
# would answer 200 with an empty result for Germany and be taken as valid.
OSRM = "https://router.project-osrm.org/route/v1/driving/"
# One kept-alive connection pool for OSRM: a route search sends ~50 calls (the carriageway checks),
# and a new TLS handshake plus certificate load for each cost ~1 s CPU, several s on Render.
OSRM_HTTP = requests.Session()
NOMINATIM = "https://nominatim.openstreetmap.org/search"
PHOTON = "https://photon.komoot.io/api/"
# The two geocoders cover the same footprint as the old countrycodes list (de,at,nl,be,lu,fr,ch,cz,pl,dk).
EU_BBOX = "5.86,45.8,24.15,55.1"

LIKELY_SUPER = "Edeka|EDEKA|Rewe|REWE|Kaufland|Globus|Marktkauf|Famila|HIT|real|E center|E-Center"
BURGER = "McDonald's|Burger King"
# Sit-down chains, listed under Restaurants with a WC (brand:wikidata, counted in the Germany extract
# 2026-11-29): L'Osteria, Cafe Extrablatt, Hans im Glück, Peter Pane, Block House, ALEX, Vapiano,
# Schweinske, Cafe & Bar Celona, Cafe Del Sol, Enchilada. Coffee chains are left out: their station and
# mall branches often have no toilet of their own.
RESTAURANT_CHAINS = ("Q17323478|Q1025505|Q22569868|Q66084419|Q320430|Q18018122|Q506252|"
                     "Q110482774|Q1025499|Q17310688|Q129741684")
WC_PROVEN = "^(yes|customers)$"  # an Eisdiele is only listed with one of these toilets= values
FURNITURE = ("Ostermann|IKEA|XXXL|Höffner|Segmüller|Porta|Möbel Kraft|Rieger|Mömax|Roller|"
             "Sconto|Hardeck|Biller|Zurbrüggen|Mahler")
DIY = "^OBI( |$)|Bauhaus|Hornbach|^toom|hagebau|Hellweg|Globus Bau|Bauvit"
# A name~ regex in the Overpass query takes 15-30 s on the public servers, the same query without it
# under 1 s. So all furniture / DIY shops are fetched and the chain names are matched here.
CHAIN = {"moebel": re.compile(FURNITURE, re.I), "bau": re.compile(DIY, re.I)}

GROUPS = [
    ["nwr[highway=rest_area]{a};", "nwr[highway=services]{a};"],
    ["nwr[amenity=toilets][access!=private][access!=customers]{a};"],
    ["nwr[amenity=fuel]{a};"],  # every petrol station: the WC tag is rare, the shop is the stop
    ["nwr[amenity=parking][toilets=yes]{a};", "nwr[amenity=fuel][toilets=yes]{a};",
     "nwr[amenity=restaurant][toilets=yes]{a};", "nwr[shop=supermarket][toilets=yes]{a};"],
    ['nwr[amenity=fast_food]["brand:wikidata"~"^(Q38076|Q177054)$"]{a};'],
    ['nwr[shop=supermarket]["brand:wikidata"~"^(Q701755|Q16968817|Q685967|Q1541857)$"]{a};'],
    ["nwr[shop=furniture]{a};", "nwr[shop=doityourself]{a};"],
    ["nwr[shop=mall]{a};"],
    ["nwr[railway=station][toilets=yes]{a};",
     'nwr[railway=station]["railway:station_category"~"^[1-3]$"]{a};'],
    # charging parks: big sites (8+ points) or ones that say they have a WC; most of them get theirs
    # from a cafe / public toilet next door, see shopEvidence and chargers
    ['nwr[amenity=charging_station][access!=private][access!=customers]["capacity"~"^([89]|[1-9][0-9]+)$"]{a};',
     "nwr[amenity=charging_station][toilets=yes][access!=private][access!=customers]{a};"],
    [f'nwr[amenity=restaurant]["brand:wikidata"~"^({RESTAURANT_CHAINS})$"]{{a}};',
     f'nwr[amenity=cafe]["brand:wikidata"~"^({RESTAURANT_CHAINS})$"]{{a}};',
     f'nwr[amenity=ice_cream][toilets~"{WC_PROVEN}"]{{a}};',
     f'nwr[amenity=cafe][cuisine~"ice_cream"][toilets~"{WC_PROVEN}"]{{a}};'],
]

# WC evidence: shops get a WC mostly when a cafe / bakery with seats is next to them.
# (source selector, selectors searched around the source, radius in m)
EVIDENCE = [
    ('nwr[shop=supermarket]["brand:wikidata"~"^(Q701755|Q16968817|Q685967|Q1541857)$"]{a}',
     ["nwr[shop=bakery]", "nwr[amenity=cafe]"], 80),
]
EVID_RADIUS = {"super": 80, "moebel": 150, "bau": 150, "ladepark": 150}
EV_CELL = 0.01  # degrees: enrich's grid cell, must stay wider than the largest EVID_RADIUS
PARK_MERGE_M = 150  # m: charging stations this close are one park (Kreuz Hilden: one station per operator)

WORKERS = 5  # public Overpass servers handle only a few requests per client at once
ALONG_CUT = 35  # s a route search waits before answering with what is ready; the rest finishes in the background
OPPOSITE_M = 150  # m: a motorway stop this close but on the left is on the other carriageway
OPPOSITE_DETOUR = 4000  # m extra when OSRM has to drive past a stop and turn around: other carriageway
OPPOSITE_CHECK = 64  # stops per search that are verified with OSRM (beyond that the side test decides)
MWY_FACILITY = {"raststaette", "rastplatz", "wc", "burger", "tank"}  # only these are unusable from the other carriageway

ROUTE_CHUNK = 16  # route points (1.5 km apart) per Overpass query, ~22 km of road
BBOX_SLACK = 500  # m added to the side distance: the road bends between two sample points

def boxOf(points, pad_m):
    """(south, west, north, east) around [(lat, lon)], grown by pad_m metres."""
    lats, lons = [p[0] for p in points], [p[1] for p in points]
    dlat = pad_m / 111320
    dlon = pad_m / (111320 * math.cos(math.radians(sum(lats) / len(lats))))
    return min(lats) - dlat, min(lons) - dlon, max(lats) + dlat, max(lons) + dlon

def bboxOf(points, pad_m):
    """Overpass bounding box '(south,west,north,east)' around [(lat, lon)], grown by pad_m metres."""
    return "(%.5f,%.5f,%.5f,%.5f)" % boxOf(points, pad_m)

# Local copy of the OSM data for Germany (build_pois.py from Geofabrik's extract, updated by hand): a
# search whose box lies wholly inside Germany is answered from it, everything else still goes live.
LOCAL_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "pois.jsonl")
LOCAL_CELL = 0.1  # degrees per grid cell of the in-memory index and of the coverage map
LOCAL_PAD = max(EVID_RADIUS.values())  # m: a stop at the box edge can have its cafe just outside
_local = None  # (covered cells, grid) once loaded, False when there is no file

def isEvidence(t):
    """Tags evidenceOf() can use: the WC neighbours of shops and charging parks."""
    return t.get("amenity") in ("cafe", "restaurant", "fast_food", "toilets") or t.get("shop") == "bakery"

def loadLocal():
    """data/pois.jsonl -> (covered cells, {cell: [(lat, lon, line)]}). Lines are parsed again only on
    a hit, which keeps the rows at a few dozen MB instead of a dict per row."""
    try:
        with open(LOCAL_FILE.replace(".jsonl", ".meta.json"), encoding="utf-8") as f:
            cover = frozenset(map(tuple, json.load(f)["cells"]))
        grid = {}
        with open(LOCAL_FILE, encoding="utf-8") as f:
            for line in f:
                r = json.loads(line)
                cell = (math.floor(r["lat"] / LOCAL_CELL), math.floor(r["lon"] / LOCAL_CELL))
                grid.setdefault(cell, []).append((r["lat"], r["lon"], line))
    except (OSError, ValueError, KeyError):
        app.logger.warning("📦 no local POI data, every search goes to Overpass")
        return False
    return cover, grid

def localData():
    global _local
    if os.environ.get("PIPI_NO_LOCAL"):  # the Overpass tests switch it off
        return None
    if _local is None:
        _local = loadLocal()
    return _local or None

def localBox(s, w, n, e):
    """(stops, WC evidence) inside the box in Overpass element form, or None when there is no local
    data or the box reaches into a cell that is not wholly inside Germany. Evidence comes from the
    box grown by LOCAL_PAD."""
    d = localData()
    if not d:
        return None
    cover, grid = d
    if any((i, j) not in cover for i in range(math.floor(s / LOCAL_CELL), math.floor(n / LOCAL_CELL) + 1)
           for j in range(math.floor(w / LOCAL_CELL), math.floor(e / LOCAL_CELL) + 1)):
        return None
    plat = LOCAL_PAD / 111320
    plon = LOCAL_PAD / (111320 * math.cos(math.radians((s + n) / 2)))
    es, ew, en, ee = s - plat, w - plon, n + plat, e + plon
    els, evid = [], []
    for i in range(math.floor(es / LOCAL_CELL), math.floor(en / LOCAL_CELL) + 1):
        for j in range(math.floor(ew / LOCAL_CELL), math.floor(ee / LOCAL_CELL) + 1):
            for lat, lon, line in grid.get((i, j), ()):
                if not (es <= lat <= en and ew <= lon <= ee):
                    continue
                r = json.loads(line)
                inside = s <= lat <= n and w <= lon <= e
                if r.get("ev") or isEvidence(r["tags"]):  # a McDonald's is a stop and a store's eatery
                    evid.append(r)
                if inside and not r.get("ev"):
                    els.append(r)
    return els, evid

MWY_FILE = os.path.join(os.path.dirname(LOCAL_FILE), "motorways.jsonl")
_mwy = None  # {cell: array of segments (lat1, lon1, lat2, lon2, ...)} once loaded, False without file

def loadMotorways():
    """data/motorways.jsonl -> every Autobahn / ramp segment, filed under each cell it touches.
    Flat float arrays: ~10 bytes per coordinate instead of a Python float object each."""
    from array import array
    grid = {}
    try:
        with open(MWY_FILE, encoding="utf-8") as f:
            for line in f:
                pts = json.loads(line)["pts"]
                for (a, b), (c, d) in zip(pts, pts[1:]):
                    for i in range(math.floor(min(a, c) / LOCAL_CELL), math.floor(max(a, c) / LOCAL_CELL) + 1):
                        for j in range(math.floor(min(b, d) / LOCAL_CELL), math.floor(max(b, d) / LOCAL_CELL) + 1):
                            grid.setdefault((i, j), array("d")).extend((a, b, c, d))
    except (OSError, ValueError, KeyError):
        app.logger.warning("🛣️ no local motorway data, the Autobahn check goes to Overpass")
        return False
    return grid

def crossesMotorway(a, b):
    """Does the straight line a -> b ((lat, lon) each, a few hundred metres) cross an Autobahn or ramp
    line? False without local data. A toilet and its Raststätte are on the same side of the road."""
    global _mwy
    if not localData():
        return False
    if _mwy is None:
        _mwy = loadMotorways()
    if not _mwy:
        return False
    side = lambda p, q, r: (r[0] - p[0]) * (q[1] - p[1]) - (q[0] - p[0]) * (r[1] - p[1])
    for i in range(math.floor(min(a[0], b[0]) / LOCAL_CELL), math.floor(max(a[0], b[0]) / LOCAL_CELL) + 1):
        for j in range(math.floor(min(a[1], b[1]) / LOCAL_CELL), math.floor(max(a[1], b[1]) / LOCAL_CELL) + 1):
            seg = _mwy.get((i, j), ())
            for k in range(0, len(seg), 4):
                c, d = (seg[k], seg[k + 1]), (seg[k + 2], seg[k + 3])
                if side(a, b, c) * side(a, b, d) < 0 and side(c, d, a) * side(c, d, b) < 0:
                    return True
    return False

def localOnMotorway(lat, lon, within):
    """Is a motorway or ramp within `within` m? None when the local data does not cover the place."""
    global _mwy
    d = localData()
    if not d or (math.floor(lat / LOCAL_CELL), math.floor(lon / LOCAL_CELL)) not in d[0]:
        return None
    if _mwy is None:
        _mwy = loadMotorways()
    if not _mwy:
        return None
    kx, ky = 111320 * math.cos(math.radians(lat)), 111320
    s, w, n, e = boxOf([(lat, lon)], within)
    for i in range(math.floor(s / LOCAL_CELL), math.floor(n / LOCAL_CELL) + 1):
        for j in range(math.floor(w / LOCAL_CELL), math.floor(e / LOCAL_CELL) + 1):
            seg = _mwy.get((i, j), ())
            for k in range(0, len(seg), 4):
                ax, ay = (seg[k + 1] - lon) * kx, (seg[k] - lat) * ky  # the point is the origin
                dx, dy = (seg[k + 3] - lon) * kx - ax, (seg[k + 2] - lat) * ky - ay
                L2 = dx * dx + dy * dy
                t = max(0.0, min(1.0, -(ax * dx + ay * dy) / L2)) if L2 else 0.0
                if math.hypot(ax + t * dx, ay + t * dy) <= within:
                    return True
    return False

def localAround(lat, lon, radius):
    """localBox for a circle, like Overpass `around:`; None when it is not covered."""
    hit = localBox(*boxOf([(lat, lon)], radius))
    if hit is None:
        return None
    els, evid = hit
    return [x for x in els if hav((lat, lon), (x["lat"], x["lon"])) <= radius], evid

def allQueries(a, limit, merge=False):
    """[(is_evidence, query)] for one search area `a` (an Overpass area filter like '(around:...)').
    merge=True puts all POI groups into one query: fewer requests for long route searches."""
    qs = []
    groups = [[x for g in GROUPS for x in g]] if merge else GROUPS
    for g in groups:
        body = "".join(x.replace("{a}", a) for x in g)
        qs.append((False, f"[out:json][timeout:25];({body});out center tags {limit};"))
    for src, targets, r in EVIDENCE:
        sets = "".join(f"{t}(around.s:{r});" for t in targets)
        qs.append((True, f"[out:json][timeout:25];{src.replace('{a}', a)}->.s;({sets});out center tags {limit};"))
    return qs

def fetchAll(queries, workers, deadline=None):
    """Run queries in parallel -> (poi elements, evidence elements, failed, pending).
    With `deadline`, gives up waiting after that many seconds and returns what is ready; the rest
    keeps running in the background and its answers land in the cache, so the next call gets them
    without sending a second request."""
    from concurrent.futures import ThreadPoolExecutor, wait
    def one(k, q):
        try:
            return overpass(q[1])
        except RuntimeError:
            return None
        finally:
            INFLIGHT.discard(k)
    keys = [overpassKey(q[1]) for q in queries]
    ex = ThreadPoolExecutor(workers)
    fs = {}
    for k, q in zip(keys, queries):
        if k not in fs and k not in INFLIGHT:  # never two copies of one query at the same time
            INFLIGHT.add(k)
            fs[k] = ex.submit(one, k, q)
    wait(fs.values(), timeout=deadline)
    ex.shutdown(wait=False)  # the rest keeps running and fills the cache
    got = {k: f.result() for k, f in fs.items() if f.done()}
    res = [got.get(k, BUSY) for k in keys]
    pending = sum(r is BUSY for r in res)
    if not pending and all(r is None for r in res):
        raise RuntimeError("Alle Overpass-Server nicht erreichbar")
    ok = lambda r: r is not None and r is not BUSY
    pois = [e for (ev, _q), r in zip(queries, res) if ok(r) and not ev for e in r]
    evid = [e for (ev, _q), r in zip(queries, res) if ok(r) and ev for e in r]
    return pois, evid, sum(r is None for r in res), pending

def run_groups(area, limit=300):
    return fetchAll(allQueries(f"({area})", limit), WORKERS)

def shopEvidence(pois, limit=25):
    """Cafes / restaurants within 150 m of each furniture / DIY chain store and charging park, plus
    bakeries and public toilets for the parks: one small query, cached."""
    open_ = [p for p in pois if p["wc"] is not True]
    stores = [p for p in open_ if p["kind"] in ("moebel", "bau")][:limit]
    parks = [p for p in open_ if p["kind"] == "ladepark"][:limit * 2]
    if not stores and not parks:
        return []
    r = EVID_RADIUS["moebel"]
    body = "".join(f'nwr[amenity~"^(cafe|restaurant|fast_food)$"](around:{r},{p["lat"]:.5f},{p["lon"]:.5f});'
                   for p in stores + parks)
    body += "".join(f'nwr[amenity=toilets][access!=private][access!=customers](around:{r},{p["lat"]:.5f},{p["lon"]:.5f});'
                    f'nwr[shop=bakery](around:{r},{p["lat"]:.5f},{p["lon"]:.5f});' for p in parks)
    try:
        return overpass(f"[out:json][timeout:25];({body});out center tags 300;")
    except RuntimeError:
        return []

def evidenceOf(e):
    """cafe / bakery / restaurant element -> (lat, lon, label, strong, eatery) or None.
    strong = has seats, so likely a WC. eatery = restaurant / fast food, which only counts for big stores;
    "wc" = a public toilet, which only counts for charging parks."""
    t = e.get("tags", {})
    lat = e.get("lat") or e.get("center", {}).get("lat")
    lon = e.get("lon") or e.get("center", {}).get("lon")
    if lat is None: return None
    if t.get("amenity") == "toilets":
        return lat, lon, "Öffentliches WC", True, "wc"
    if t.get("amenity") == "cafe":
        return lat, lon, "Café", True, False
    if t.get("amenity") in ("restaurant", "fast_food"):
        return lat, lon, "Restaurant", True, True
    if t.get("shop") == "bakery":
        if t.get("indoor_seating") == "yes":
            return lat, lon, "Bäcker mit Sitzplätzen", True, False
        return lat, lon, "Bäcker", False, False
    return None

def enrich(pois, evid):
    """Set wc / hint on shops without a confirmed WC from cafes and bakeries next to them."""
    # a grid of 0.01 degree cells (>= 550 m, wider than any EVID_RADIUS): each stop only measures the
    # cafes of its own and the 8 neighbouring cells. A route has ~500 stops and thousands of cafes, and
    # measuring every pair cost a second of CPU, ten on Render's share of a core.
    grid = {}
    for n, x in enumerate(x for x in map(evidenceOf, evid) if x):
        grid.setdefault((int(x[0] // EV_CELL), int(x[1] // EV_CELL)), []).append((n, x))
    for p in pois:
        r = EVID_RADIUS.get(p["kind"])
        if not r or p["wc"] is True: continue
        park = p["kind"] == "ladepark"
        big = p["kind"] in ("moebel", "bau") or park
        i, j = int(p["lat"] // EV_CELL), int(p["lon"] // EV_CELL)
        ev = [x for _, x in sorted(y for di in (-1, 0, 1) for dj in (-1, 0, 1) for y in grid.get((i + di, j + dj), ()))]
        # a bakery only counts for supermarkets and parks: shopEvidence never asks for one next to a
        # furniture / DIY store, the local data has them all, and both must decide alike
        near = [x for x in ev if hav((p["lat"], p["lon"]), (x[0], x[1])) <= r and (big or not x[4])
                and (park or x[4] != "wc") and not (p["kind"] in ("moebel", "bau") and x[2].startswith("Bäcker"))]
        # the nearest one names the hint: list order depends on which query (or file) it came from
        strong = sorted((x for x in near if x[3]), key=lambda x: hav((p["lat"], p["lon"]), (x[0], x[1])))
        if strong:
            p["wc"], p["hint"] = "likely", f"{strong[0][2]} {'nebenan' if park else 'beim Markt'}"
        elif p["kind"] == "moebel":
            p["wc"], p["hint"] = "likely", "großes Möbelhaus"
        elif near:
            p["wc"], p["hint"] = None, "nur Bäcker-Theke beim Markt"
        else:
            p["wc"], p["hint"] = None, "kein Café/Bäcker erfasst"

def chargers(pois):
    """Charging parks only with a WC (tagged, or a cafe / public toilet next door), one row per park.
    Runs after enrich: the WC evidence for the parks only arrives there."""
    out, parks = [], []
    for p in pois:
        if p["kind"] != "ladepark":
            out.append(p); continue
        if p["wc"] not in (True, "likely"):
            continue
        park = next((q for q in parks if hav((q["lat"], q["lon"]), (p["lat"], p["lon"])) <= PARK_MERGE_M), None)
        if park is None:
            parks.append(p); out.append(p)
            continue
        park["_ops"] += [o for o in p["_ops"] if o not in park["_ops"]]
        park["_cap"] += p["_cap"]
        if p["wc"] is True and park["wc"] is not True:
            park["wc"], park["hint"] = True, ""
    for p in parks:
        ops, cap = [o for o in p.pop("_ops") if o != p["name"]], p.pop("_cap")  # the title already says it
        p["sub"] = " · ".join(x for x in (", ".join(ops), f"{cap} Ladepunkte" if cap else "") if x)
    return out

def classify(t):
    brand = t.get("brand") or t.get("name") or ""
    wc = t.get("toilets") == "yes" or t.get("amenity") == "toilets"
    if t.get("highway") == "services":
        return "raststaette", "Raststätte", t.get("toilets") != "no"
    if t.get("highway") == "rest_area":
        return "rastplatz", "Rastplatz", t.get("toilets") != "no"
    if t.get("amenity") == "toilets" and NAMED_SERVICES.match(t.get("name", "")):
        return "raststaette", "Raststätte", True  # its name says so (Geismühle has no services area in OSM)
    if t.get("amenity") == "toilets":
        return "wc", t.get("name") or "Öffentliches WC", True
    if "McDonald" in brand or "Burger King" in brand:
        # Restaurants have a customer WC; only pop-up / takeaway-only stores usually don't
        txt = " ".join(t.get(k, "") for k in ("name", "description", "note"))
        if t.get("takeaway") == "only" or re.search(r"pop.?up|nur drive|drive.?only", txt, re.I):
            return "burger", brand, wc or None
        return "burger", brand, True
    if t.get("railway") == "station":
        # confirmed WC, else only big DB stations (category 1-3) are assumed to have one
        return "bahnhof", t.get("name") or "Bahnhof", True if t.get("toilets") == "yes" else "likely"
    if t.get("shop") == "mall":
        return "mall", t.get("name") or "Einkaufszentrum", True
    if t.get("shop") == "furniture":
        return "moebel", t.get("name") or "Möbelhaus", wc or None
    if t.get("shop") == "doityourself":
        return "bau", t.get("name") or "Baumarkt", wc or None
    if t.get("shop") == "supermarket":
        return "super", brand or "Supermarkt", wc or None
    if t.get("amenity") == "fuel":
        return "tank", brand or "Tankstelle", True
    if t.get("amenity") == "parking":
        return "rastplatz", t.get("name") or "Parkplatz mit WC", True
    if t.get("amenity") == "charging_station":
        return "ladepark", t.get("name") or t.get("brand") or t.get("operator") or "Ladepark", True if wc else None
    if re.fullmatch(RESTAURANT_CHAINS, t.get("brand:wikidata", "")):
        # a sit-down chain has guest toilets; Extrablatt is a cafe in OSM and goes under Café
        return "cafe" if t.get("amenity") == "cafe" else "other", brand, True
    if t.get("amenity") == "ice_cream" or "ice_cream" in t.get("cuisine", ""):
        return "cafe", t.get("name") or "Eisdiele", bool(re.match(WC_PROVEN, t.get("toilets", "")))
    return "other", brand or "Restaurant", wc

DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cache.db")
TTL = 7 * 86400
SNAP = 0.02  # degrees, ~2 km north-south

def _db():
    c = sqlite3.connect(DB)
    c.execute("create table if not exists c(k text primary key, t real, v text)")
    return c

INFLIGHT = set()  # cache keys of queries that are running right now (foreground or background)
BUSY = object()  # fetchAll marker: this query has not answered yet
DEAD = {}  # cache key -> time of the last failed attempt, so a poll does not start the same query again
DEAD_FOR = 120

def overpassKey(query):
    return hashlib.sha1(query.encode()).hexdigest()

def overpass(query):
    k = overpassKey(query)
    with _db() as c:
        row = c.execute("select t,v from c where k=?", (k,)).fetchone()
    if row and time.time() - row[0] < TTL:
        return json.loads(row[1])
    if time.time() - DEAD.get(k, 0) < DEAD_FOR:
        if row:
            return json.loads(row[1])
        raise RuntimeError("Overpass: vor Kurzem fehlgeschlagen")
    try:
        data = overpass_live(query)
    except RuntimeError:
        DEAD[k] = time.time()
        if row:
            return json.loads(row[1])
        raise
    DEAD.pop(k, None)
    with _db() as c:
        c.execute("insert or replace into c values(?,?,?)", (k, time.time(), json.dumps(data)))
    return data

BAD = {}  # url -> time of last failure; recently failed hosts are tried last
BAD_FOR = 300
HEDGE = 10  # seconds before the next server is tried in parallel with a slow one

def hostOrder():
    now = time.time()
    return sorted(OVERPASS, key=lambda u: now - BAD.get(u, 0) < BAD_FOR)

def tryHost(url, query):
    """One Overpass request -> elements, or raises RuntimeError and marks the host as bad."""
    try:
        r = requests.post(url, data={"data": query}, headers=UA, timeout=(5, 30))
        if not r.ok:
            raise RuntimeError(r.status_code)
        j = r.json()
        remark = j.get("remark", "")
        if "error" in remark or "timed out" in remark or "out of memory" in remark:
            raise RuntimeError(remark)
        BAD.pop(url, None)
        return j.get("elements", [])
    except (requests.RequestException, ValueError, RuntimeError) as e:
        BAD[url] = time.time()
        raise RuntimeError(e)

def overpass_live(query):
    """Hedged: the next server starts after HEDGE s (or at once on failure); first valid answer wins."""
    from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
    last = None
    for attempt in range(2):
        hosts = hostOrder()
        ex = ThreadPoolExecutor(len(hosts))
        pending, i = set(), 0
        try:
            while True:
                if i < len(hosts):
                    pending.add(ex.submit(tryHost, hosts[i], query))
                    i += 1
                done, pending = wait(pending, timeout=HEDGE if i < len(hosts) else None,
                                     return_when=FIRST_COMPLETED)
                for f in done:
                    try:
                        return f.result()
                    except RuntimeError as e:
                        last = e
                if i >= len(hosts) and not pending:
                    break
        finally:
            ex.shutdown(wait=False)
        time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"Overpass failed: {last}")

def hav(a, b):
    R = 6371000
    p1, p2 = math.radians(a[0]), math.radians(b[0])
    dl = math.radians(b[1] - a[1]); dp = p2 - p1
    h = math.sin(dp/2)**2 + math.cos(p1)*math.cos(p2)*math.sin(dl/2)**2
    return 2*R*math.asin(math.sqrt(h))

# Marcel's own corrections, keyed by OSM id ("way342686293"): the fields win over what OSM says.
# "why" only explains the entry in the file.
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "corrections.json"), encoding="utf-8") as f:
    CORRECTIONS = json.load(f)

def corrected(p):
    fix = {k: v for k, v in CORRECTIONS.get(p["id"], {}).items() if k != "why"}
    return {**p, **fix}

def to_poi(e):
    t = e.get("tags", {})
    lat = e.get("lat") or e.get("center", {}).get("lat")
    lon = e.get("lon") or e.get("center", {}).get("lon")
    if lat is None: return None
    kind, name, wc = classify(t)
    if kind in CHAIN and t.get("toilets") != "yes" and not CHAIN[kind].search(t.get("name", "")):
        return None  # only the big chains, or shops that say they have a WC
    if t.get("toilets") == "no" and kind in ("burger", "super", "moebel", "bau", "mall", "bahnhof", "tank", "ladepark", "other", "cafe"):
        return None  # OSM says explicitly: no WC
    own = t.get("name", "")  # a rest area is titled "Rastplatz"; its own name goes in small letters below
    extra = {}
    chain = restChain(t) if kind == "wc" or t.get("amenity") == "toilets" else None
    if chain:
        extra["premium"] = chain  # the list notes it: paid, but kept clean
        if kind == "wc" and localOnMotorway(lat, lon, REST_CHAIN_M):
            kind, name = "raststaette", "Raststätte"  # SANIFAIR / Serways at the Autobahn: the Raststätte's WC
        elif kind == "wc":
            name = f"{chain}-WC"  # station or city: apart from the plain public toilets
    if kind == "raststaette" and t.get("amenity") == "toilets":
        own = "" if REST_CHAIN.fullmatch(own.strip()) else NAMED_SERVICES.sub("", own)
        extra["_toilet"] = True  # dedupe() folds it into the mapped Raststätte it belongs to
    if kind == "ladepark":  # chargers() merges a park's stations and writes operators + points into sub
        cap = t.get("capacity", "")
        extra = {"_ops": [t.get("brand") or t.get("operator") or name], "_cap": int(cap) if cap.isdigit() else 0}
    if t.get("toilets") == "customers":
        extra["guests"] = True  # the page says "WC nur für Gäste"
    return corrected({**extra, "id": f'{e["type"]}{e["id"]}', "lat": lat, "lon": lon, "kind": kind,
            "name": name, "sub": own if own and own != name else "", "wc": wc, "hours": t.get("opening_hours", ""),
            "fee": t.get("toilets:fee") or t.get("fee") or ""})

TWIN_M = 30  # m: the same kind and name this close is one place mapped twice (two "Raiffeisen" fuel nodes)
TWIN_KEEP = ("raststaette", "rastplatz")  # never merged by name: the mirrored one is the other carriageway

def dedupe(pois):
    seen, named, out = set(), {}, []
    for p in pois:
        k = (p["kind"], round(p["lat"], 4), round(p["lon"], 4))
        if k in seen:
            continue
        twins = named.setdefault((p["kind"], p["name"]), [])
        if p["kind"] not in TWIN_KEEP and any(hav((q["lat"], q["lon"]), (p["lat"], p["lon"])) <= TWIN_M for q in twins):
            continue
        seen.add(k); twins.append(p); out.append(p)
    areas = [p for p in out if p["kind"] == "raststaette" and not p.get("_toilet")]
    return [p for p in out if not (p.pop("_toilet", False) and hasArea(p, areas))]

NAMED_SERVICES = re.compile(r"^(Rastst[aä]tte|Rasthof)\s+", re.I)
REST_CHAIN = re.compile(r"sanifair|serways", re.I)
# m: 381 of the 446 SANIFAIR / Serways toilets lie this close to a motorway, the rest more than 1 km away
REST_CHAIN_M = 400
TOILET_AREA_M = 400  # m: a toilet this close to its Raststätte (same name, or same side of the road) is inside it

def restChain(t):
    """"SANIFAIR" or "Serways" when the toilet is theirs (brand, operator or name), else None."""
    m = REST_CHAIN.search(" ".join(t.get(k, "") for k in ("brand", "operator", "name")))
    return None if not m else "SANIFAIR" if m.group(0).lower() == "sanifair" else "Serways"
AREA_WORDS = {"raststätte", "raststaette", "rasthof", "autohof", "serways", "tank", "rast"}

def areaWords(p):
    return set(re.findall(r"\w+", (p["sub"] or p["name"]).lower())) - AREA_WORDS

def hasArea(toilet, areas):
    """The toilet's Raststätte is mapped as well, nearby: by name words (one set within the other) when
    the toilet has a name, else the area on the same side of the motorway. "Thüringer Wald Süd" is not
    "Thüringer Wald Nord", and an area only across the road is the mirror: both keep their own row."""
    own = areaWords(toilet)
    at = (toilet["lat"], toilet["lon"])
    for a in areas:
        if hav((a["lat"], a["lon"]), at) > TOILET_AREA_M:
            continue
        words = areaWords(a)
        if own and words and (own <= words or words <= own):
            return True
        if not own and not crossesMotorway(at, (a["lat"], a["lon"])):
            return True
    return False

@app.errorhandler(HTTPException)
def httpErr(e):
    """404, 405, a missing query parameter (400) ...: the client's mistake keeps its own status."""
    return jsonify(error=(e.description or e.name)[:200]), e.code

@app.errorhandler(Exception)
def err(e):
    """Anything else: the detail goes to the log, the client gets no paths or upstream bodies."""
    app.logger.exception("unhandled error on %s %s", request.method, request.path)
    return jsonify(error="Interner Fehler – bitte nochmal versuchen"), 502

@app.get("/")
def index():
    return send_from_directory("static", "index.html")

NEARBY_M = 3000  # m: the "in der Nähe" radius
NEARBY_MWY_M = 10000  # m: on an Autobahn the next stop is far away, so look wider
NEARBY_MWY_LIMIT = 1000  # Overpass elements per query on the Autobahn (300 elsewhere)
MWY_RANK = {"raststaette": 0, "rastplatz": 0, "wc": 1, "burger": 1, "ladepark": 1}  # kept first when the list is cut; everything else rank 2
MWY_CHECK_M = 30 # m: a position this close to a motorway way counts as "on the Autobahn"
MWY_CHECK_WAIT = 6  # s: no answer by then = not on the Autobahn, the search must not hang on it

def onMotorway(lat, lon):
    """True when (lat, lon) is on a motorway or its ramp. Inside Germany from the local lines (~1 ms),
    elsewhere live: any failure or a slow Overpass says False."""
    local = localOnMotorway(lat, lon, MWY_CHECK_M)
    if local is not None:
        return local
    from concurrent.futures import ThreadPoolExecutor
    q = (f'[out:json][timeout:10];way(around:{MWY_CHECK_M},{lat:.4f},{lon:.4f})'
         f'[highway~"^(motorway|motorway_link)$"];out ids 1;')
    ex = ThreadPoolExecutor(1)
    try:
        return bool(ex.submit(overpass, q).result(timeout=MWY_CHECK_WAIT))
    except Exception:  # RuntimeError (all servers failed) or the timeout
        return False
    finally:
        ex.shutdown(wait=False)

@app.get("/api/nearby")
def nearby():
    lat, lon = float(request.args["lat"]), float(request.args["lon"])
    mway = onMotorway(lat, lon)
    radius = NEARBY_MWY_M if mway else NEARBY_M
    limit = NEARBY_MWY_LIMIT if mway else 300  # Overpass cuts an answer at `limit` in no particular order
    pois = []
    # Query around a ~2 km grid point instead of the exact position, so repeat searches in the
    # same area hit the Overpass cache. The radius grows by the snap offset, nothing is lost.
    glat, glon = round(lat / SNAP) * SNAP, round(lon / SNAP) * SNAP
    pad = math.ceil(hav((lat, lon), (glat, glon)) / 100) * 100
    while radius <= 24000:  # widen until we have some results
        local = localAround(glat, glon, radius + pad)
        if local is not None:  # the local file already holds the evidence shopEvidence would fetch
            (els, evid), failed = local, 0
        else:
            els, evid, failed, _pending = run_groups(f"around:{radius + pad},{glat:.2f},{glon:.2f}", limit)
        pois = dedupe([p for p in map(to_poi, els) if p])
        enrich(pois, evid + (shopEvidence(pois) if local is None else []))
        pois = chargers(pois)
        if len(pois) >= 8: break
        radius *= 2
    for p in pois:
        p["dist"] = round(hav((lat, lon), (p["lat"], p["lon"])))
    pois.sort(key=lambda p: p["dist"])
    if mway:  # the cut to 80 must not drop a Raststätte for a Burger King: facilities first, then WCs
        pois = sorted(pois, key=lambda p: MWY_RANK.get(p["kind"], 2))[:80]  # stable: distance order inside a rank
        pois.sort(key=lambda p: p["dist"])
    return jsonify(pois=pois[:80], radius=radius, partial=failed)

def geoList(q, limit):
    # Nominatim answers a datacentre IP with its block page instead of JSON (a Render deploy gets
    # nothing but 502s), and it has no fuzzy match for a partial name like "muen" either - Photon
    # (a different host, different operator) covers both, so it is the fallback for a block page
    # and for an empty answer alike.
    r = requests.get(NOMINATIM, params={"q": q, "format": "json",
                     "countrycodes": "de,at,nl,be,lu,fr,ch,cz,pl,dk", "limit": limit},
                     headers=UA, timeout=20)
    status = r.status_code
    try:
        hits = [{"name": x["display_name"], "lat": float(x["lat"]), "lon": float(x["lon"])} for x in r.json()]
        if hits:
            return hits
    except (ValueError, KeyError, TypeError):
        pass  # not JSON: a block page
    p = requests.get(PHOTON, params={"q": q, "lang": "de", "limit": limit, "bbox": EU_BBOX},
                     headers=UA, timeout=20)
    try:
        feats = p.json()["features"]
    except (ValueError, KeyError, TypeError):
        raise ValueError(f"Ortssuche nicht erreichbar (Nominatim HTTP {status}, "
                         f"Photon HTTP {p.status_code})")
    out = []
    for f in feats:
        pr = f.get("properties", {})
        street = " ".join(s for s in (pr.get("street"), pr.get("housenumber")) if s)
        parts = [pr.get("name"), street, pr.get("city"), pr.get("state"), pr.get("country")]
        name, seen = [], set()
        for part in parts:  # drop gaps and repeats; Photon often repeats name in city
            if part and part not in seen:
                name.append(part)
                seen.add(part)
        if not name:
            continue
        c = f["geometry"]["coordinates"]
        out.append({"name": ", ".join(name), "lat": float(c[1]), "lon": float(c[0])})
    return out[:limit]

@app.get("/api/geocode")
def geocode():
    return jsonify(geoList(request.args["q"], 5))

GMAPS_HOSTS = ("google.com", "google.de", "goo.gl", "g.co")  # only these are ever fetched
COORD = re.compile(r"^(-?\d{1,3}(?:\.\d+)?),\s*(-?\d{1,3}(?:\.\d+)?)$")

def hostOk(url):
    u = urlparse(url)
    h = (u.hostname or "").lower()
    return u.scheme == "https" and any(h == x or h.endswith("." + x) for x in GMAPS_HOSTS)

def gmapsResolve(url):
    """Follow a short Google Maps link (maps.app.goo.gl/...) to the full /maps/dir/ URL.
    Refuses every host that is not Google, also in redirects (no fetching of arbitrary URLs)."""
    seen = set()
    for _ in range(6):
        if not hostOk(url):
            raise ValueError("Das ist kein Google-Maps-Link")
        u = urlparse(url)
        if (u.hostname or "").startswith("consent."):  # consent wall: the real URL is in ?continue=
            nxt = parse_qs(u.query).get("continue", [""])[0]
            if not nxt: raise ValueError("Google verlangt eine Zustimmung, bitte den langen Link einfügen")
            url = nxt
            continue
        # a link that already carries the route needs no request; fetching it only adds a consent round trip
        qs = parse_qs(u.query, keep_blank_values=True)
        if "/maps/dir" in u.path or qs.get("api") == ["1"] or qs.get("saddr") or qs.get("daddr"):
            return url
        if url in seen:  # bounced back (consent page above): nothing new to follow
            return url
        seen.add(url)
        r = requests.get(url, headers=UA, timeout=10, allow_redirects=False)
        loc = r.headers.get("Location")
        if not (300 <= r.status_code < 400 and loc):
            return url
        url = urljoin(url, loc)
    raise ValueError("Zu viele Weiterleitungen")

def stopOf(text):
    text = text.strip()
    m = COORD.match(text)
    return {"name": text, "lat": float(m[1]) if m else None, "lon": float(m[2]) if m else None}

def gmapsStops(url):
    """Full Google Maps directions URL -> [{name, lat, lon}] (lat / lon None when only a name is known)."""
    u = urlparse(url)
    q = parse_qs(u.query)
    if q.get("api") == ["1"] and q.get("destination"):
        raw = q.get("origin", []) + (q.get("waypoints", [""])[0].split("|") if q.get("waypoints") else []) + q["destination"]
    elif "/dir/" in u.path:
        raw = []
        for seg in u.path.split("/dir/", 1)[1].split("/"):
            if seg.startswith("@") or seg.startswith("data="): break
            if seg.strip(): raw.append(unquote_plus(seg))
    elif q.get("saddr") or q.get("daddr"):
        # the form Google's "share route" copies on the phone: /maps?saddr=51.5,6.9&daddr=Address&dirflg=d
        # (parse_qs already decoded %xx and +), several stops may be chained with " to "
        raw = q.get("saddr", []) + [x for d in q.get("daddr", []) for x in d.split(" to ")]
    else:
        raw = []
    stops = [stopOf(x) for x in raw if x.strip()]
    if len(stops) < 2:
        raise ValueError("Kein Google-Maps-Routenlink: Start und Ziel fehlen")
    if len(stops) > MAX_VIA + 2:  # each unnamed stop costs a geocoder request; /api/along takes no more anyway
        raise ValueError(f"Zu viele Stopps im Link (höchstens {MAX_VIA + 2}, mit Start und Ziel)")
    # a route link also carries exact coordinates per stop; use them only if they match one to one
    pairs = re.findall(r"!2m2!1d(-?\d+\.?\d*)!2d(-?\d+\.?\d*)", unquote(url))
    if len(pairs) == len(stops):
        for st, (lon, lat) in zip(stops, pairs):
            if st["lat"] is None: st["lat"], st["lon"] = float(lat), float(lon)
    return stops

@app.post("/api/gmaps")
def gmaps():
    """Google Maps route link -> ordered stops with coordinates (start, via..., destination)."""
    try:
        url = ((request.get_json(silent=True) or {}).get("url") or "").strip()
        stops = gmapsStops(gmapsResolve(url))
        for st in stops:
            if st["lat"] is None:
                hits = geoList(st["name"], 1)
                if not hits: raise ValueError(f"Ort nicht gefunden: {st['name']}")
                st["lat"], st["lon"] = hits[0]["lat"], hits[0]["lon"]
    except ValueError as e:
        return jsonify(error=str(e)), 400
    except requests.RequestException:
        return jsonify(error="Google oder der Ortsdienst war nicht erreichbar – bitte nochmal versuchen"), 502
    return jsonify(points=stops)

def resample(coords, step=1500):
    """coords: [(lat,lon)] -> points every ~step metres plus cumulative distance."""
    out, cum, acc, total = [coords[0]], [0.0], 0.0, 0.0
    for a, b in zip(coords, coords[1:]):
        d = hav(a, b); acc += d; total += d
        if acc >= step:
            out.append(b); cum.append(total); acc = 0
    return out, cum, total

def osrmRoutes(stops, alternatives=False, steps=False):
    """OSRM driving routes through the stops [[lat, lon], ...]; the first one is the fastest."""
    coords = ";".join(f"{x[1]},{x[0]}" for x in stops)
    alt = "&alternatives=3" if alternatives else ""
    st = "&steps=true" if steps else ("&steps=false" if alternatives else "")
    r = OSRM_HTTP.get(f"{OSRM}{coords}?overview=full&geometries=geojson{alt}{st}", headers=UA, timeout=30).json()
    return r.get("routes") or []

MWY = re.compile(r"^A\s*\d")  # Autobahn refs ("A 3", "A 555"); B/L/K roads are not divided like that

def segList(route):
    """Every segment of the route with its position and whether it is a motorway.
    [(a, b, start_m, length_m, motorway)] - built from the OSRM steps, so the road is known."""
    out, cum = [], 0.0
    for leg in route.get("legs", []):
        for st in leg.get("steps", []):
            mway = any(MWY.match(r.strip()) for r in (st.get("ref") or "").split(";") if r.strip())
            cs = [(c[1], c[0]) for c in (st.get("geometry") or {}).get("coordinates", [])]
            for a, b in zip(cs, cs[1:]):
                d = hav(a, b)
                if d < 1:
                    continue
                out.append((a, b, cum, d, mway)); cum += d
    return out, cum

def timeline(route):
    """[(metres along, seconds driven)] at every step end, over the same pieces as segList,
    so a stop's `along` reads straight off it."""
    out, m, s = [(0.0, 0.0)], 0.0, 0.0
    for leg in route.get("legs", []):
        for st in leg.get("steps", []):
            cs = [(c[1], c[0]) for c in (st.get("geometry") or {}).get("coordinates", [])]
            m += sum(d for d in (hav(a, b) for a, b in zip(cs, cs[1:])) if d >= 1)
            s += st.get("duration", 0)
            out.append((m, s))
    return out

def etaAt(tl, m):
    """Seconds driven to reach `m` metres along the route, interpolated inside the step."""
    i = bisect.bisect_left([x[0] for x in tl], m)
    if i <= 0: return tl[0][1]
    if i >= len(tl): return tl[-1][1]
    (m0, s0), (m1, s1) = tl[i - 1], tl[i]
    return s0 + (s1 - s0) * (m - m0) / (m1 - m0) if m1 > m0 else s1

def nearestSeg(segs, pt, lo=0, hi=None):
    """Closest piece of the route to pt: (distance m, metres along the route, left of driving?, motorway)."""
    la = math.radians(pt[0]); kx = 111320 * math.cos(la); ky = 111320
    px, py = pt[1] * kx, pt[0] * ky
    best = (1e18, 0.0, False, False)
    for a, b, st, L, mway in segs[lo:hi]:
        ax, ay = a[1] * kx, a[0] * ky
        dx, dy = b[1] * kx - ax, b[0] * ky - ay
        t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
        d = math.hypot(px - ax - t * dx, py - ay - t * dy)
        if d < best[0]:
            best = (d, st + t * L, dx * (py - ay) - dy * (px - ax) > 0, mway)
    return best

SIDES_FILE = os.path.join(os.path.dirname(LOCAL_FILE), "sides.jsonl")
_sides = None  # {stop id: ([lat, lon], [[A lat, A lon, B lat, B lon, A->B m, detour], ...])}, False without file
SIDE_ON_ROUTE_M = 15  # m: A and B must lie on the route itself; the other carriageway is 20+ m away
SIDE_LENGTH_SLACK = 150  # m: the route from A to B must be as long as the carriageway was (no exit and back)
# m: a stored detour this close to OPPOSITE_DETOUR is a stop reached over an exit, where the exact
# start and end points decide; there the route's own points (OSRM live) answer. ~6% of the stored ones.
SIDE_UNSURE_M = 1500

def loadSides():
    out = {}
    try:
        with open(SIDES_FILE, encoding="utf-8") as f:
            for line in f:
                r = json.loads(line)
                out[r["id"]] = (r["at"], r["dirs"])
    except (OSError, ValueError, KeyError):
        app.logger.warning("🛣️ no stored Autobahn sides, every side check goes to OSRM")
        return False
    return out

def storedDirs(p):
    """The directions build_sides.py measured for stop p: [[A lat, A lon, B lat, B lon, direct, detour]],
    or None when it is not stored or the stop moved since the build."""
    global _sides
    if os.environ.get("PIPI_NO_LOCAL"):
        return None
    if _sides is None:
        _sides = loadSides()
    hit = _sides and _sides.get(p["id"])
    if not hit or hit[0] != [round(p["lat"], 5), round(p["lon"], 5)]:
        return None
    return hit[1]

def unreachableBothWays(p):
    """OSRM found no way into this rest area from either direction. A mirrored one on the other
    carriageway is on the way for the opposite direction, so this is a gap in the road data
    (Geismühle West: open, but OSM tags its ramp as a construction site since May 2026)."""
    dirs = [d for d in storedDirs(p) or [] if d]
    return len(dirs) >= 2 and all(d[5] > OPPOSITE_DETOUR for d in dirs)

def storedDetour(segs, starts, p):
    """The accessDetour that build_sides.py measured for stop p, when this route drives the stretch it
    was measured on (from A 1.5 km before the stop to B 1.5 km after it); None means ask OSRM."""
    dirs = storedDirs(p)
    if not dirs or not segs:
        return None
    lo = bisect.bisect_left(starts, p["along"] - 4000)
    hi = bisect.bisect_right(starts, p["along"] + 4000)
    for alat, alon, blat, blon, direct, detour in dirs:
        da, ma, _, _ = nearestSeg(segs, (alat, alon), lo, hi)
        db, mb, _, _ = nearestSeg(segs, (blat, blon), lo, hi)
        if (da <= SIDE_ON_ROUTE_M and db <= SIDE_ON_ROUTE_M and ma < p["along"] < mb
                and abs(mb - ma - direct) <= SIDE_LENGTH_SLACK):
            return detour if abs(detour - OPPOSITE_DETOUR) >= SIDE_UNSURE_M else None
    return None

def accessDetour(coords, pt, back=1500):
    """Extra metres OSRM needs to drive through `pt` compared with driving straight on.
    A stop on your own carriageway costs a few hundred, one across the median several kilometres."""
    i = min(range(len(coords)), key=lambda k: hav(coords[k], pt))
    ia, ib, acc = i, i, 0.0
    while ia > 0 and acc < back:
        acc += hav(coords[ia], coords[ia-1]); ia -= 1
    acc = 0.0
    while ib < len(coords) - 1 and acc < back:
        acc += hav(coords[ib], coords[ib+1]); ib += 1
    if ib - ia < 2:
        return None
    direct = sum(hav(coords[k], coords[k+1]) for k in range(ia, ib))
    rs = osrmRoutes([coords[ia], pt, coords[ib]])
    if not rs:
        return None
    return rs[0]["distance"] - direct

def mainRoads(route, n=3):
    """The roads (A 3, B 42 ...) a route spends most of its distance on, longest first."""
    dist = {}
    for leg in route.get("legs", []):
        for st in leg.get("steps", []):
            ref = (st.get("ref") or "").split(";")[0].strip()
            if ref: dist[ref] = dist.get(ref, 0) + st.get("distance", 0)
    return sorted(dist, key=dist.get, reverse=True)[:n]

def motorwayRef(step):
    """The Autobahn ref of an OSRM step ("A 1;E 37" -> "A 1"), "" off the Autobahn."""
    return next((r.strip() for r in (step.get("ref") or "").split(";") if MWY.match(r.strip())), "")

def motorwayStretches(route, thin=1):
    """The Autobahn parts of a route for the map: [{ref, pts: [[lat, lon], ...]}], steps on the same
    Autobahn joined into one stretch. `thin` keeps every n-th point (plus each stretch's last one)."""
    out = []
    for leg in route.get("legs", []):
        prev = ""
        for st in leg.get("steps", []):
            ref = motorwayRef(st)
            pts = [[c[1], c[0]] for c in (st.get("geometry") or {}).get("coordinates", [])]
            if ref and ref == prev:
                out[-1]["pts"] += pts[1:]
            elif ref and pts:
                out.append({"ref": ref, "pts": pts})
            prev = ref
    for s in out:
        s["pts"] = s["pts"][:-1:thin] + s["pts"][-1:]
    return out

MAX_VIA = 25  # the share link refuses more as well; a Google route rarely has more than ~10
RADIUS_RANGE = (500, 8000)  # m: the form offers 1000 - 8000
AHEAD_RANGE = (1, 300)  # km: the form offers 50 - 300
MAX_ALT = 3  # OSRM returns at most this many alternatives

def badRequest(what):
    abort(400, f"Ungültige Anfrage: {what}")

def num(v, what):
    """A finite number from a JSON value; bool, None, text and NaN/inf are the client's mistake."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        badRequest(what)
    try:
        v = float(v)
    except OverflowError:
        badRequest(what)
    if not math.isfinite(v):
        badRequest(what)
    return v

def point(v, what):
    if not isinstance(v, (list, tuple)) or len(v) != 2:
        badRequest(what)
    lat, lon = num(v[0], what), num(v[1], what)
    if abs(lat) > 90 or abs(lon) > 180:
        badRequest(what)
    return [lat, lon]

def routeBody():
    """Validated JSON body of /api/routes and /api/along -> (json, [start, via..., destination]).
    A wrong shape is a 400 before anything is fetched; a number that is only too big is clamped by
    the callers, so one request cannot make the server ask a continent of Overpass or OSRM."""
    j = request.get_json(silent=True)
    if not isinstance(j, dict):
        badRequest("JSON-Objekt erwartet")
    via = j.get("via") or []
    if not isinstance(via, list) or len(via) > MAX_VIA:
        badRequest(f"via (höchstens {MAX_VIA} Zwischenstopps)")
    if "from" not in j or "to" not in j:
        badRequest("from und to fehlen")
    stops = [point(j["from"], "from")] + [point(v, "via") for v in via] + [point(j["to"], "to")]
    return j, stops

def clamped(j, key, default, lo, hi, cast=float):
    v = j.get(key, default)
    if v is None and key == "alt":
        v = default
    return cast(min(hi, max(lo, num(v, key))))

@app.post("/api/routes")
def routes():
    """Route options between start and destination (through via), to choose one before searching."""
    _j, stops = routeBody()
    rs = osrmRoutes(stops, alternatives=True, steps=True)
    if not rs:
        return jsonify(error="Keine Route gefunden"), 400
    return jsonify(routes=[{"total": round(r["distance"]), "duration": round(r["duration"]),
                            "roads": mainRoads(r),
                            "route": [(c[1], c[0]) for c in r["geometry"]["coordinates"][::max(1, len(r["geometry"]["coordinates"]) // 1500)]]}
                           for r in rs])

@app.post("/api/along")
def along():
    j, stops = routeBody()
    radius = clamped(j, "radius", 2000, *RADIUS_RANGE, cast=int)
    ahead_km = clamped(j, "ahead_km", 150, *AHEAD_RANGE)
    via = stops[1:-1]  # stops between start and destination, e.g. from a Google Maps route
    alt = clamped(j, "alt", 0, 0, MAX_ALT, cast=int)  # index of the route option picked in /api/routes
    rs = osrmRoutes(stops, alternatives=alt > 0, steps=True)
    if not rs:
        return jsonify(error="Keine Route gefunden"), 400
    route = rs[min(alt, len(rs) - 1)]
    coords = [(c[1], c[0]) for c in route["geometry"]["coordinates"]]
    pts, cum, total = resample(coords)
    via_along = [round(cum[min(range(len(pts)), key=lambda i: hav(pts[i], tuple(v)))]) for v in via]
    keep = [i for i, c in enumerate(cum) if c <= ahead_km * 1000] or [0]
    spts, scum = [pts[i] for i in keep], [cum[i] for i in keep]
    # Overpass: one bounding box per stretch of the route. An `around:` polyline is checked point by
    # point and timed out on every server in dense areas (the first 70 km of a long route came
    # back empty); a box is cheap, and the true distance is measured below.
    jobs, els, evid = [], [], []
    for s in range(0, len(spts), ROUTE_CHUNK - 1):
        chunk = spts[s:s + ROUTE_CHUNK]
        if len(chunk) < 2: chunk = chunk * 2
        hit = localBox(*boxOf(chunk, radius + BBOX_SLACK))
        if hit is None:  # outside the local data (abroad, or no file): ask Overpass
            jobs += allQueries(bboxOf(chunk, radius + BBOX_SLACK), 1500, merge=True)
        else:
            els += hit[0]; evid += hit[1]
    failed = pending = 0
    nLocal = len(els)  # the live elements are appended after these
    if jobs:
        try:
            live, live_ev, failed, pending = fetchAll(jobs, WORKERS, deadline=ALONG_CUT)
            els += live; evid += live_ev
        except RuntimeError:
            if not els:
                return jsonify(error="Overpass-Server nicht erreichbar, bitte später erneut"), 502
            failed = len(jobs)  # the covered part of the route still answers
    pois = dedupe([p for p in map(to_poi, els) if p])
    segs, _ = segList(route)
    starts = [s[2] for s in segs]
    for p in pois:
        best = min(range(len(spts)), key=lambda i: hav(spts[i], (p["lat"], p["lon"])))
        if segs:  # the road itself, not the 1.5 km grid: true distance, side and road type
            lo = bisect.bisect_left(starts, scum[best] - 1600)
            hi = bisect.bisect_right(starts, scum[best] + 1600)
            d, along, left, mway = nearestSeg(segs, (p["lat"], p["lon"]), lo, hi)
            if d > 1e17:  # nothing in that window (step and overview distances drift): use the whole line
                d, along, left, mway = nearestSeg(segs, (p["lat"], p["lon"]))
            p["off"], p["along"], p["_mway"] = round(d), round(along), mway
            if left and mway and d <= OPPOSITE_M:
                p["opp"] = True  # across the median: only the other carriageway gets there
        else:
            p["off"] = round(hav(spts[best], (p["lat"], p["lon"])))
            p["along"] = round(scum[best])
    # the boxes are wider than the side distance: only what is really within it stays
    pois = [p for p in pois if p["off"] <= radius]
    # while the rest is still running, do not wait for this second query as well
    # (and stops from the local data have their evidence already: ask only for the live part)
    localIds = {f'{e["type"]}{e["id"]}' for e in els[:nLocal]}
    enrich(pois, evid if pending or not jobs else evid + shopEvidence([p for p in pois if p["id"] not in localIds]))
    pois = chargers(pois)
    # The side test cannot see a stop that lies across an interchange: there the road line curves
    # and the cross product says the wrong thing. OSRM knows: driving through such a stop means
    # leaving at the next exit and coming back. Rest areas come first: they are the mirrored pairs,
    # while petrol stations and burgers are often in the town at the exit, and the WC nodes mostly
    # town toilets: they would push the rest areas out of the list.
    rank = {"raststaette": 0, "rastplatz": 0, "burger": 1, "tank": 1}
    cand = sorted([p for p in pois if p["kind"] in MWY_FACILITY and p["off"] <= 1200 and p.get("_mway")],
                  key=lambda p: (rank.get(p["kind"], 2), p["off"]))[:OPPOSITE_CHECK]
    def setSide(p, d):
        if d > OPPOSITE_DETOUR:
            p["opp"] = True
        else:
            p.pop("opp", None)  # on the way after all: a detour over the exit, not the wrong lane
    live = []
    for p in cand:  # build_sides.py asked OSRM already where the route drives the stretch it measured
        if p["kind"] in TWIN_KEEP and unreachableBothWays(p):
            p.pop("opp", None)  # the other carriageway is reachable from one side: this is OSM, not the road
            p["hint"] = "Zufahrt unklar"
            continue
        d = storedDetour(segs, starts, p)
        if d is None:
            live.append(p)
        else:
            setSide(p, d)
    if live:
        from concurrent.futures import ThreadPoolExecutor, wait
        ex = ThreadPoolExecutor(WORKERS)
        fut = {ex.submit(accessDetour, coords, (p["lat"], p["lon"])): p for p in live}
        try:
            wait(fut, timeout=10)
            for f, p in fut.items():
                if not f.done():
                    continue
                try:
                    d = f.result()
                except Exception:  # one failed check leaves that stop as the side test judged it
                    continue
                if d is not None:
                    setSide(p, d)
        finally:
            ex.shutdown(wait=False)
    tl = timeline(route) if segs else [(0.0, 0.0), (total, route["duration"])]
    for p in pois:
        p.pop("_mway", None)
        p["eta"] = round(etaAt(tl, p["along"]))  # driving time from the start, by the speeds OSRM plans with
    pois.sort(key=lambda p: p["along"])
    thin = max(1, len(coords)//1500)
    return jsonify(route=coords[::thin], total=round(total), mwy=motorwayStretches(route, thin),
                   duration=round(route["duration"]), pois=pois, partial=failed, pending=pending,
                   via_along=via_along, tl=[[round(m), round(s)] for m, s in tl])

if __name__ == "__main__":
    import os
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)
