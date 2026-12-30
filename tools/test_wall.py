"""The city walls: a point lands in the right city, only approved sightings show, and a camera page never leaks more than the map.

    python tools/test_wall.py            # no network, scratch database
"""
import io, json, os, sys, tempfile, time
from pathlib import Path

tmp = tempfile.mkdtemp(prefix="walltest")
os.environ["SPARROW_DATA"] = tmp
os.environ["SPARROW_CONFIG"] = tmp + "/config.json"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import db, hub, wall  # noqa: E402

bad = 0


def check(name, ok):
    global bad
    bad += not ok
    print("  ok   " if ok else "  FAIL ", name)


def middle(key):
    """(lat, lon) in the middle of a place's outline: worked out, so no position is written in this file."""
    (x1, y1, x2, y2), _, _ = next(s for v in d["grid"].values() for s in v if s[1] == key)
    return (y1 + y2) / 2e4, (x1 + x2) / 2e4


d = wall.load()
TOLEDO = middle("ohio/toledo")
check("the middle of Toledo is in Toledo and Lucas County", {"ohio/toledo", "ohio/lucas-county"} <= set(wall.areas_of(*TOLEDO, d)))
inner = wall.areas_of(*middle("ohio/bexley"), d)
check("a town surrounded by Columbus is not Columbus", "ohio/bexley" in inner and "ohio/columbus" not in inner)
check("a point in the sea is nowhere", not wall.areas_of(0, 0, d))
check("no border camera filed abroad", not {"russia", "sweden"} & {k.split("/")[0] for k in d["places"]})
off = {i for i, c in enumerate(d["cams"]) if c[2] in d["us_only"]}
check("cameras our server cannot reach are left out", off and not any(off & set(p["c"] + p["near"]) for p in d["places"].values()))

c = db.connect()
must = {r[1]: 0 if "INT" in r[2] or "REAL" in r[2] else "" for r in c.execute("pragma table_info(sightings)") if r[3] and r[4] is None and not r[5]}
rows = {1: dict(tier="public", snap="a.jpg"), 2: dict(tier="private", snap="b.jpg"), 3: dict(tier="public", snap=None), 4: dict(tier="public", snap="d.jpg")}
for i, r in rows.items():
    r = {**must, "id": i, "ts": time.time() - i, "node_id": "n_volunteer", "lat": TOLEDO[0], "lon": TOLEDO[1], "vclass": "police", **r}
    c.execute(f"INSERT INTO sightings ({','.join(r)}) VALUES ({','.join('?' * len(r))})", list(r.values()))
c.commit()
by = wall.seen(d, db.approved_places)
check("only approved rows with a photo", by.get("ohio/toledo") == [1, 4])
c.execute("UPDATE sightings SET tier = 'private' WHERE id = 4")
c.commit()
got = hub._wall_sightings([1, 2, 3, 4])
check("a row taken off the map is gone at once, even from an old list", [r["id"] for r in got] == [1])
page = wall.page("/wall/ohio/toledo", d, by, {}, wall.SITE, hub._wall_sightings).decode()
check("a volunteer's camera id never reaches the page", "n_volunteer" not in page and got[0]["cam"] is None and "node_id" not in got[0])
check("page has its own preview card and title", "/wallcard/ohio/toledo.jpg" in page and "<title>Toledo, Ohio" in page)
data = json.loads(page.split("var D = ")[1].split(";\n")[0].split(", $ =")[0])
check("cameras carry name and agency, never an address", data["cams"] and all(len(x) == 5 and "http" not in json.dumps(x) for x in data["cams"]))
check("an unknown place is refused", wall.page("/wall/ohio/<script>", d, by, {}, wall.SITE, hub._wall_sightings) is None)
check("a camera not on the list is never fetched", wall.picture("http://evil.example/x", d) is None)
from PIL import Image  # noqa: E402
card, view = Image.new("RGB", (640, 480), "white"), Image.effect_noise((640, 480), 60).convert("RGB")
def jpg(im):
    o = io.BytesIO(); im.save(o, "JPEG"); return o.getvalue()
try:
    wall._shrink(jpg(card), 480, 72); flat = False
except ValueError:
    flat = True
check("an 'image unavailable' card is not a view, a real picture is", flat and wall._shrink(jpg(view), 480, 72)[:2] == b"\xff\xd8")
sys.exit(bool(bad))
