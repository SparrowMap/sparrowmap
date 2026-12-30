"""Build wall/wall_cams.json: which PUBLIC traffic camera belongs to which city and county, for the /wall pages.

    D:/LLM/.venv/Scripts/python.exe tools/wall_cams.py --geo E:/tmp_boxes/geo

Runs at home, not on the box. It takes the cameras the map already shows (public /api/nodes, kind
public_cam, online), pairs each with its agency's image address exactly as the poller does
(public_cams.join_source), and files it under the city and the county it stands in.

--geo is a folder with the official boundary files (not in the repo, they are big):
  county/ place/   US Census cartographic boundaries, 500k (public domain)
                   https://www2.census.gov/geo/tiger/GENZ2024/shp/cb_2024_us_{county,place}_500k.zip
  gn/cities5000.txt, admin1.txt   GeoNames (CC BY 4.0, credited in the page footer), for outside the US
                   and for US towns that have no camera of their own

It also writes wall/areas.json.gz: simplified outlines of every US county, and of the US cities and towns that have a
page or 5,000 people. The hub uses them to file APPROVED sightings (already public on the map) under their town.

The camera file holds NO coordinates (this repo is public) and no address that carries a key: a query string is only
allowed when every parameter in it is on PLAIN_PARAMS. hub.py serves pictures only for cameras in this file.
Run it again when an agency renumbers its cameras (the wall tiles of that state go dark together).
"""
import argparse, collections, concurrent.futures as cf, gzip, html, json, math, re, sys, time, unicodedata
import urllib.parse, urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tools")]
import public_cams as pc                                                        # noqa: E402

OUT = ROOT / "wall" / "wall_cams.json"
NODES = "https://map.sparrowmap.com/api/nodes"
PLAIN_PARAMS = {"icdId", "districtCode", "src"}       # looked at by hand: camera ids, not keys
NEAR_KM, NEAR_MIN, NEAR_MAX, CITY_KM = 15.0, 12, 24, 15.0
AGENCY = {
    "al": "ALDOT (Alabama)", "atx": "City of Austin", "az": "Arizona DOT", "co": "Colorado DOT",
    "ee": "Estonian Transport Administration", "es_dgt": "DGT (Spain)", "es_mad": "City of Madrid",
    "fi": "Fintraffic (Finland)", "fl": "Florida DOT", "fr_lyon": "Grand Lyon", "ia": "Iowa DOT",
    "id": "Idaho Transportation Department", "il": "Travel Midwest (Illinois)", "in": "INDOT (Indiana)",
    "kcs": "KC Scout", "ks": "Kansas DOT", "kytc": "Kentucky Transportation Cabinet", "mi": "Michigan DOT",
    "mn": "Minnesota DOT", "mnt": "Manatee County", "mo": "Missouri DOT", "nc": "NCDOT (North Carolina)",
    "ne": "Nebraska DOT", "ne_511": "New England 511", "nl": "Newfoundland and Labrador", "nm": "New Mexico DOT",
    "no": "Statens vegvesen (Norway)", "ny": "New York State DOT", "nyc": "NYC DOT", "oh": "Ohio DOT (OHGO)",
    "on": "Ontario 511", "or": "Oregon DOT", "sd": "South Dakota DOT", "sea": "City of Seattle",
    "sg": "LTA (Singapore)", "tor": "City of Toronto", "tx": "TxDOT (Texas)", "ut": "UDOT (Utah)",
    "wsd": "City of Seattle"}
ABROAD = {"ee", "es_dgt", "es_mad", "fi", "fr_lyon", "nl", "no", "on", "sg", "tor"}
COUNTRY = {"FI": "Finland", "EE": "Estonia", "ES": "Spain", "FR": "France", "NO": "Norway", "SG": "Singapore",
           "AX": "Åland"}
HOME = {"ee": "EE", "es_dgt": "ES", "es_mad": "ES", "fi": "FI AX", "fr_lyon": "FR", "nl": "CA", "no": "NO", "on": "CA",
        "sg": "SG", "tor": "CA"}                                 # a camera by the border is never filed abroad
CASTLE = {"ut": "www.udottraffic.utah.gov", "id": "511.idaho.gov", "nc": "www.drivenc.gov", "az": "www.az511.gov",
          "ne_511": "www.newengland511.org", "on": "511on.ca"}
# Their picture servers refuse or ignore our server in Finland (checked from the box 2026-12-30: 403 or no answer) but
# answer from the US. wall.py leaves these out unless config.json says "wall_all_sources": true.
US_ONLY = {"al", "in", "kytc", "ut"}
DIRS = {"N": "north", "S": "south", "E": "east", "W": "west"}


def slug(s: str) -> str:
    s = unicodedata.normalize("NFKD", s.replace("ø", "o").replace("Ø", "O").replace("æ", "ae").replace("ł", "l"))
    return re.sub(r"[^a-z0-9]+", "-", s.encode("ascii", "ignore").decode().lower().replace("'", "")).strip("-")


def km(a, b) -> float:
    return math.hypot((a[0] - b[0]) * 111.32, (a[1] - b[1]) * 111.32 * math.cos(math.radians((a[0] + b[0]) / 2)))


class Near:
    """Nearest points on a 0.25 degree grid."""
    def __init__(self, rows):                       # rows: (lat, lon, payload)
        self.g = collections.defaultdict(list)
        for r in rows:
            self.g[int(r[0] * 4 // 1), int(r[1] * 4 // 1)].append(r)

    def within(self, p, d):
        a, b, n = int(p[0] * 4 // 1), int(p[1] * 4 // 1), int(d / 111.32 * 4) + 1
        w = int(n / max(.2, math.cos(math.radians(p[0])))) + 1
        hit = ((km(p, r), r[2]) for i in range(a - n, a + n + 1) for j in range(b - w, b + w + 1)
               for r in self.g.get((i, j), ()))
        return sorted((h for h in hit if h[0] <= d), key=lambda h: h[0])


def _post(url, body, ctype):
    r = urllib.request.Request(url, data=body, headers={
        "User-Agent": pc.UA_SURVEY, "Content-Type": ctype, "Accept-Encoding": "gzip"})
    with urllib.request.urlopen(r, timeout=60) as x:
        raw = x.read()
        return json.loads(gzip.decompress(raw) if x.headers.get("Content-Encoding") == "gzip" else raw)


def better_names(src) -> dict:
    """{image url: name} from the agency's own catalogue, for the sources whose map feed has no camera names."""
    out = {}
    try:
        if src in CASTLE:
            start = 0
            while start < 20000:
                rows = _post(f"https://{CASTLE[src]}/List/GetData/Cameras",
                             f"start={start}&length=100&draw=1&query=&lang=en".encode(),
                             "application/x-www-form-urlencoded").get("data") or []
                new = 0
                for r in rows:
                    for im in r.get("images") or []:
                        u = f"https://{CASTLE[src]}/map/Cctv/{im.get('id')}"
                        new += u not in out
                        d = (im.get("description") or "").strip()
                        n = (r.get("location") or r.get("roadway") or "").strip()
                        m = re.match(r"CCTV\d*-([IUSNC]+)-?(\d+)-([\d.]+)([A-Z]?)(?:_(.+))?$", n)
                        if src == "nc" and m:
                            n = f"{m[1]}-{m[2]} mile {m[3]}" + (f" at {m[5].replace('_', ' ').title()}" if m[5] else "")
                        out[u] = n + (f", {d}" if d and d != "N/A" and src != "nc" and d.lower() not in n.lower() else "")
                if not new:
                    break
                start += len(rows)
        elif src == "il":
            d = _post("https://travelmidwest.com/lmiga/cameraMap.json", b"{}", "application/json")
            for f in d.get("features") or []:
                p = f.get("properties") or {}
                for i, u in enumerate(p.get("remUrls") or []):
                    way = (p.get("dirs") or [])[i:i + 1]
                    out[u] = (p.get("locDesc") or "") + (f", looking {DIRS[way[0]]}" if way and way[0] in DIRS else "")
        elif src == "fi":
            road = {f["properties"]["id"]: f["properties"]["name"] for f in
                    pc._get_json("https://tie.digitraffic.fi/api/weathercam/v1/stations")["features"]}
            for c in pc.raw_index("fi"):
                r = road.get(c["ref"][:6], "")
                m = re.match(r"[a-z]+(\d+)_(.+)", r)
                out[c["url"]] = (f"Road {m[1]} {m[2].replace('_', ' ')}" if m else r.replace("_", " ")) + ", " + c["name"]
    except Exception as e:
        print(f"  names for {src}: {type(e).__name__}: {str(e)[:100]}")
    return out


def clean(name: str) -> str:
    n = html.unescape(html.unescape(html.unescape(name or "")))
    n = re.sub(r"^\S+\.jpg\s+", "", n).replace("_", " ")                       # Seattle: file name first
    n = re.sub(r"^CCTV\d+\s+|^\d{1,2}-\d{3}-\d{3}\S*\s+(cam-\d+\s+)?|^(TLHUB|DMTN)\S*\s+|^[A-Z]{2} - ", "", n)
    n = re.sub(r"^(.*\b(I-\d+|US-?\d+|SR-?\d+)\b.*) \2$", r"\1", n)          # Florida: the road again at the end
    n = re.sub(r",\s*\d{3,5}$", "", n)                                          # Ohio: trailing camera number
    return re.sub(r"\s+", " ", n).strip(" -,:")[:80]


GENERIC = re.compile(r"^((\w\w|ne 511|illinois|north carolina|south dakota) camera|camera|various|surface|\d*|"
                     r"(camera |\d+ )?(looking )?(north|south|east|west)?( zoom)?|tienpinta|maisema \d*)$", re.I)


def shapes(path, cols):
    import pyogrio, shapely
    _m, _f, geom, data = pyogrio.raw.read(str(next(Path(path).glob("*.shp"))), columns=cols)
    order = {c: i for i, c in enumerate(_m["fields"])}
    return shapely.from_wkb(geom), [tuple(data[order[c]][k] for c in cols) for k in range(len(geom))]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--geo", required=True)
    ap.add_argument("--nodes", default=NODES, help="node list: address or a saved file")
    ap.add_argument("--out", default=str(OUT))
    a = ap.parse_args()
    import shapely
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    geo = Path(a.geo)
    raw = (urllib.request.urlopen(urllib.request.Request(a.nodes, headers={"User-Agent": pc.UA_SURVEY}), timeout=120).read()
           if a.nodes.startswith("http") else Path(a.nodes).read_bytes())
    nodes = [n for n in json.loads(raw) if n.get("kind") == "public_cam" and n.get("online") and n.get("lat") is not None]
    creds = collections.defaultdict(list)
    per = collections.Counter()
    for n in nodes:
        creds[n["name"]].append({"node_id": n["id"], "token": "", "lat": n["lat"], "lon": n["lon"]})
        per[(pc.ref_of(n["name"]) or "none:").split(":")[0]] += 1

    def one(src):
        if src not in pc.SOURCES and src not in pc.ARCGIS:
            return src, [], {}, "no source"
        if src in pc.ROTATING:
            return src, [], {}, "address changes with every picture"
        try:
            got = pc.join_source(src, pc.dedupe_index(pc.raw_index(src)), creds)[0]
            if not got and src == "ne_511":                    # their list is empty from here; the ref IS the picture id
                got = [dict(node_id=r["node_id"], lat=r["lat"], lon=r["lon"], name=n.split(" - ", 1)[-1].split(" [")[0],
                            url=f"https://{CASTLE[src]}/map/Cctv/{pc.ref_of(n).split(':')[1]}")
                       for n, rs in creds.items() if "[ne_511:" in n for r in rs]
            return src, got, better_names(src) if src in CASTLE or src in ("il", "fi") else {}, ""
        except Exception as e:
            return src, [], {}, f"{type(e).__name__}: {str(e)[:80]}"
    cams, keyed = [], 0
    with cf.ThreadPoolExecutor(8) as ex:
        for src, got, names, why in ex.map(one, sorted(per)):
            ok = 0
            for c in got:
                q = urllib.parse.urlparse(c["url"])
                if q.username or set(urllib.parse.parse_qs(q.query, keep_blank_values=True)) - PLAIN_PARAMS:
                    keyed += 1
                    continue
                cams.append(dict(id=c["node_id"], p=(c["lat"], c["lon"]), src=src, url=c["url"].replace("@", "%40"),
                                 name=clean(names.get(c["url"]) or c["name"])))
                ok += 1
            print(f"  {src:8} on the map {per[src]:5}  on the wall {ok:5}  {why}", flush=True)
    cams.sort(key=lambda c: (c["name"].lower(), c["id"]))

    pts = shapely.points([c["p"][1] for c in cams], [c["p"][0] for c in cams])
    where, areas = {}, {}
    for kind, cols in (("county", ["NAMELSAD", "STATE_NAME"]), ("place", ["NAME", "STATE_NAME"])):
        g, rows = shapes(geo / kind, cols)
        tree = shapely.STRtree(g)
        areas[kind] = g, rows
        for i, j in zip(*tree.query(pts, predicate="within")):
            where.setdefault((int(i), kind), rows[j])
        if kind == "county":                                   # bridges and shorelines just outside the drawn line
            for i, c in enumerate(cams):
                if (i, kind) not in where and c["src"] not in ABROAD:
                    j = tree.nearest(pts[i])
                    if g[j].distance(pts[i]) < .05:
                        where[i, kind] = rows[j]
    states = {r[1] for r in rows}

    adm = {r[0]: r[1] for r in (x.split("\t") for x in (geo / "admin1.txt").read_text(encoding="utf-8").splitlines())}
    gn, us = [], []
    for x in (geo / "gn" / "cities5000.txt").read_text(encoding="utf-8").splitlines():
        r = x.split("\t")
        if r[7] == "PPLX":                                      # a part of a city, not a city
            continue
        t = dict(name=r[1], cc=r[8], reg=adm.get(f"{r[8]}.{r[10]}", ""), pop=int(r[14] or 0), p=(float(r[4]), float(r[5])))
        (us if r[8] == "US" else gn).append((t["p"][0], t["p"][1], t))
    world = Near(gn)

    places = {}
    def put(state, name, kind, i=None, tag=""):
        key = f"{slug(state)}/{slug(name)}{tag}"
        pl = places.setdefault(key, dict(n=name, s=state, k=kind, c=[]))
        if i is not None:
            pl["c"].append(i)
        return pl
    lost = 0
    for i, c in enumerate(cams):
        cty, plc = where.get((i, "county")), where.get((i, "place"))
        if cty:
            put(cty[1], cty[0], "county", i)
            if plc:
                put(plc[1], plc[0], "city", i)
            c["town"] = plc[0] if plc else cty[0]
            continue
        home = HOME.get(c["src"], "").split()
        hit = next((h for d in (CITY_KM, 60, 250) if (h := [x for x in world.within(c["p"], d) if x[1]["cc"] in home])), [])
        if not hit:
            lost += 1
            continue
        d, t = hit[0]
        state = t["reg"] if t["cc"] == "CA" else COUNTRY.get(t["cc"], t["cc"])
        c["town"] = t["name"]
        if d <= CITY_KM:
            put(state, t["name"], "city", i)
        if t["cc"] != "CA" and t["reg"] and t["reg"] != state:
            put(state, t["reg"], "region", i, "-region")
    for i, c in enumerate(cams):                               # a name that says nothing gets its town
        if GENERIC.match(c["name"]):
            n = "" if re.search(r"camera$|^\d*$", c["name"], re.I) else c["name"]
            n = re.sub(r"^(\d+ )?(north|south|east|west)$", lambda m: "Looking " + m[2].lower(), n, flags=re.I)
            c["name"] = f"{n or 'Camera'} near {c.get('town', '')}".strip()

    # The closest cameras around a small town: ones outside its limits, always labelled as nearby on the page.
    grid = Near([(c["p"][0], c["p"][1], i) for i, c in enumerate(cams) if c.get("town")])
    def nearby(pl, p):
        have = set(pl["c"])
        return [i for _, i in grid.within(p, NEAR_KM) if i not in have][:NEAR_MAX]
    for pl in places.values():
        if pl["k"] == "city" and len(pl["c"]) < NEAR_MIN:
            pp = [cams[i]["p"] for i in pl["c"]]
            pl["near"] = nearby(pl, (sum(x[0] for x in pp) / len(pp), sum(x[1] for x in pp) / len(pp)))
    added = 0
    for la, lo, t in us:                                       # US towns with no camera inside, but some close by
        key = f"{slug(t['reg'])}/{slug(t['name'])}"
        if key in places or t["reg"] not in states:
            if key in places:
                places[key].setdefault("pop", t["pop"])
            continue
        near = nearby({"c": []}, (la, lo))
        if len(near) >= 4:
            put(t["reg"], t["name"], "city").update(near=near, pop=t["pop"])
            added += 1
    big = {f"{slug(t['reg'])}/{slug(t['name'])}" for _, _, t in us}
    shp = []
    for kind, (g, rows) in areas.items():
        for poly, r in zip(shapely.simplify(g, .003 if kind == "county" else .001), rows):
            key = f"{slug(r[1])}/{slug(r[0])}"
            if kind == "place" and key not in places and key not in big:
                continue
            rings = [[round(v * 1e4) for xy in ring.coords for v in xy]
                     for part in shapely.get_parts(poly) if not part.is_empty
                     for ring in (part.exterior, *part.interiors)]
            shp.append([key, r[0], r[1], "county" if kind == "county" else "city", rings])
    af = Path(a.out).with_name("areas.json.gz")
    af.write_bytes(gzip.compress(json.dumps(shp, ensure_ascii=False, separators=(",", ":")).encode(), 9, mtime=0))
    print(f"{len(shp)} outlines, {af.stat().st_size / 1e6:.1f} MB")
    srcs = sorted({c["src"] for c in cams})
    out = dict(note="built by tools/wall_cams.py: public traffic cameras by city and county, for /wall",
               built=time.strftime("%Y-%m-%d"), agencies=[AGENCY.get(s, s) for s in srcs],
               us_only=[i for i, s in enumerate(srcs) if s in US_ONLY],
               cams=[[c["id"], c["name"], srcs.index(c["src"]), c["url"]] for c in cams],
               places=dict(sorted(places.items())))
    Path(a.out).write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")).replace('],["n_', '],\n["n_')
                           .replace(']},"', ']},\n"'), encoding="utf-8")
    k = collections.Counter(p["k"] for p in places.values() if p["c"])
    print(f"{len(cams)} of {len(nodes)} online map cameras on the wall; left out {keyed} with a keyed address, "
          f"{lost} with no town within 250 km\n{dict(k)}; {added} towns with nearby cameras only; "
          f"{Path(a.out).stat().st_size / 1e6:.1f} MB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
