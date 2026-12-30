"""The /wall pages: every city's and county's PUBLIC traffic cameras as a grid of live stills.

Each page also shows that area's APPROVED sightings, from volunteer cameras and traffic cameras alike: exactly the rows
the public map shows (db.approved_places = public tier with a photo, then hub._public_rows), nothing pending or refused.

Data: wall/wall_cams.json + wall/areas.json.gz, built at home by tools/wall_cams.py. Three things are served:
  /wall and /wall/<state>/<place>      public/wall.html with this place's title, preview tags and camera list
  /wallcam/<node id>.jpg[?big=1]       one camera's current still, shrunk
  /wallcard/<state>/<place>.jpg        the link preview picture: the place's name over its own cameras

NOT an open proxy: a picture is fetched only for a camera in the file, by its id. One fetch per camera per TTL
however many people watch, never more than FETCHES at once, and only shrunk copies are kept, in memory, with a cap.
The visitor's address never reaches the agency. Nothing about the visitor is stored.
"""
import base64, collections, gzip, hashlib, html, io, json, re, threading, time, urllib.request
import concurrent.futures as cf
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "wall" / "wall_cams.json"
AREAS = ROOT / "wall" / "areas.json.gz"
SEEN_TTL, SHOW = 60, 60                 # how often approved sightings are filed again / how many a page shows
PAGE = ROOT / "public" / "wall.html"
TTL, STALE, DEAD = 20, 600, 60          # seconds: fresh enough / still shown if the agency hiccups / retry a dead one
FETCHES, MAX_RAW = 24, 8_000_000
SMALL, BIG = 480, 1600
SITE = "https://map.sparrowmap.com"

_lock = threading.Lock()
_slots = threading.BoundedSemaphore(FETCHES)
_db: dict = {}
_seen: dict = {}                                                 # {"t": time, "by": place -> [sighting ids, newest first]}
_seen_lock = threading.Lock()
_pics: "collections.OrderedDict" = collections.OrderedDict()     # (id, big) -> (time, jpeg)
_cards: "collections.OrderedDict" = collections.OrderedDict()    # path -> (time, jpeg)
_dead: dict = {}                                                 # id -> time it last failed
_busy: dict = {}                                                 # id -> lock, one fetch per camera
_same: "collections.OrderedDict" = collections.OrderedDict()     # picture hash -> camera ids that sent it


def load(all_sources: bool = False) -> dict:
    """The camera file, re-read when it changes. Cameras our server cannot reach are taken out here, once."""
    try:
        stamp = (DATA.stat().st_mtime, AREAS.stat().st_mtime, all_sources)
    except OSError:
        return {"places": {}, "cams": [], "agencies": [], "id": {}, "at": {}, "grid": {}, "stamp": None}
    if _db.get("stamp") == stamp:
        return _db["d"]
    with _lock:
        if _db.get("stamp") == stamp:
            return _db["d"]
        d = json.loads(DATA.read_text(encoding="utf-8"))
        off = set() if all_sources else set(d.get("us_only") or [])
        ok = [c[2] not in off for c in d["cams"]]
        places = {}
        for key, p in d["places"].items():
            near = [i for i in p.get("near") or [] if ok[i]]
            places[key] = {**p, "c": [i for i in p["c"] if ok[i]], "near": near if p["c"] or len(near) >= 4 else []}
        grid = collections.defaultdict(list)                     # 0.1 degree squares -> outlines that touch them
        for key, name, state, kind, rings in json.loads(gzip.decompress(AREAS.read_bytes())):
            places.setdefault(key, dict(n=name, s=state, k=kind, c=[], near=[]))
            xs, ys = [x for r in rings for x in r[::2]], [y for r in rings for y in r[1::2]]
            box = (min(xs), min(ys), max(xs), max(ys))
            for gx in range(box[0] // 1000, box[2] // 1000 + 1):
                for gy in range(box[1] // 1000, box[3] // 1000 + 1):
                    grid[gx, gy].append((box, key, rings))
        us = {slot[1].split("/")[0] for v in grid.values() for slot in v}
        d.update(places=places, grid=dict(grid), us=us, stamp=stamp)
        d["id"] = {c[0]: c for c, good in zip(d["cams"], ok) if good}
        at = collections.defaultdict(list)
        for key, p in places.items():
            for i in p["c"]:
                at[i].append(key)
        d["at"] = {d["cams"][i][0]: v for i, v in at.items()}    # camera id -> its places
        for key, p in places.items():                            # county <-> cities, by the cameras they share
            n = collections.Counter(k for i in p["c"] for k in at[i]
                                    if k != key and (places[k]["k"] == "city") != (p["k"] == "city"))
            p["links"] = [k for k, _ in n.most_common(12)]
        _seen.clear()
        _db.update(stamp=stamp, d=d)
        return d


def areas_of(lat: float, lon: float, d: dict) -> list:
    """The city and county pages a point belongs to (even-odd rule over the outlines)."""
    x, y, out = lon * 1e4, lat * 1e4, []
    for box, key, rings in d["grid"].get((int(x // 1000), int(y // 1000)), ()):
        if not (box[0] <= x <= box[2] and box[1] <= y <= box[3]):
            continue
        inside = False
        for r in rings:
            x1, y1 = r[-2], r[-1]
            for k in range(0, len(r), 2):
                x2, y2 = r[k], r[k + 1]
                if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
                    inside = not inside
                x1, y1 = x2, y2
        if inside:
            out.append(key)
    return out


def seen(d: dict, approved) -> dict:
    """place -> approved sighting ids, newest first. approved() gives (id, lat, lon, node_id) rows from the database,
    asked again every SEEN_TTL so a sighting that is taken off the map leaves the wall too."""
    old = _seen.get("by")
    if old is not None and time.time() - _seen["t"] < SEEN_TTL:
        return old
    if not _seen_lock.acquire(blocking=old is None):             # somebody is on it: the last answer will do
        return old
    try:
        if _seen.get("by") is not None and time.time() - _seen["t"] < SEEN_TTL:
            return _seen["by"]
        spots, by = _seen.get("spots") or {}, collections.defaultdict(list)
        for sid, la, lo, node in approved():
            keys = d["at"].get(node)
            if keys is None:
                if la is None or lo is None:
                    continue
                keys = spots.get((la, lo))
                if keys is None:
                    keys = spots[la, lo] = areas_of(la, lo, d)
            for k in keys:
                by[k].append(sid)
        by = dict(by)
        _seen.update(t=time.time(), by=by, spots=spots, index=None)
        return by
    finally:
        _seen_lock.release()


def index(d: dict, by: dict) -> bytes:
    """[[state slug, state, [[slug, name, kind, cameras, approved sightings, people]]]] for the search box and list."""
    if _seen.get("index"):
        return _seen["index"]
    rows = collections.defaultdict(list)
    for key, p in d["places"].items():
        n = len(by.get(key) or ())
        if p["c"] or p["near"] or n:
            st, pl = key.split("/")
            rows[st, p["s"]].append([pl, p["n"], p["k"][0], len(p["c"]), n, p.get("pop") or 0])
    out = json.dumps([[st, name, sorted(v, key=lambda x: x[1])] for (st, name), v in
                      sorted(rows.items(), key=lambda x: (x[0][0] not in d["us"], x[0][1]))], ensure_ascii=False, separators=(",", ":")).encode()
    _seen["index"] = out
    return out


def page(path: str, d: dict, by: dict, live: dict, base: str, sightings) -> bytes | None:
    """The page for /wall or /wall/<state>/<place>. live: node id -> (lat, lon, online) from the hub's own list;
    sightings(ids) gives the public rows for those ids."""
    t = PAGE.read_text(encoding="utf-8")
    key = path.strip("/")[4:].strip("/").lower()
    if not key or ("/" not in key and any(k.startswith(key + "/") for k in d["places"])):
        n = len(d["id"])
        title = "Your city's live camera wall"
        desc = f"Live public traffic cameras by city and county: {n:,} cameras. Find yours."
        data, card, where = {"state": key}, f"{base}/wallcard/all.jpg", "/wall" + ("/" + key if key else "")
    else:
        p = d["places"].get(key)
        ids = by.get(key) or []
        if not p or not (p["c"] or p["near"] or ids):
            return None
        def row(i):
            c = d["cams"][i]
            la, lo, on = live.get(c[0], (None, None, True))          # not in the list = unknown, so shown
            return None if not on else [c[0], c[1], d["agencies"][c[2]], la, lo]
        cams = [r for r in map(row, p["c"]) if r]
        near = [r for r in map(row, p["near"]) if r]
        full = f"{p['n']}, {p['s']}" if p["n"] != p["s"] else p["n"]
        title = f"{full}: live camera wall"
        some = lambda n, w: f"{n:,} {w}{'s' * (n != 1)}"
        desc = (f"{some(len(cams), 'public traffic camera')} in {p['n']}, live on one page." if cams else
                f"The public traffic cameras closest to {p['n']}, live on one page." if near else "")
        if ids:
            desc = f"{desc} {some(len(ids), 'approved sighting')} in {p['n']}.".strip()
        data = dict(key=key, name=p["n"], state=p["s"], kind=p["k"], cams=cams, near=near,
                    seen=sightings(ids[:SHOW]), total=len(ids),
                    links=[[k, d["places"][k]["n"], len(d["places"][k]["c"])] for k in p["links"]])
        card, where = f"{base}/wallcard/{key}.jpg", "/wall/" + key
    e = lambda s: html.escape(s, quote=True)
    head = (f"<title>{e(title)} | SparrowMap</title>\n<meta name=\"description\" content=\"{e(desc)}\">\n"
            f"<link rel=\"canonical\" href=\"{e(SITE + where)}\">\n"
            + "".join(f"<meta property=\"og:{k}\" content=\"{e(v)}\">\n" for k, v in (
                ("type", "website"), ("site_name", "SparrowMap"), ("title", title), ("description", desc),
                ("url", base + where), ("image", card)))
            + "<meta name=\"twitter:card\" content=\"summary_large_image\">")
    blob = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    return t.replace("<!--HEAD-->", head).replace("/*DATA*/null", blob).encode()


def _fetch(url: str) -> bytes:
    h = {"User-Agent": "SparrowMap/1.0 (+https://sparrowmap.com)", "Accept-Encoding": "gzip",
         "Digitraffic-User": "SparrowMap/public-cameras"}
    if "its.txdot.gov" in url:                                       # refuses a request with no Referer
        h["Referer"] = "https://its.txdot.gov/its/"
    end, parts, got = time.time() + 9, [], 0
    with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=6) as r:
        while piece := r.read(1 << 16):
            got += len(piece)
            if got > MAX_RAW or time.time() > end:                   # the socket timeout is per read, not in total
                raise ValueError("too big or too slow")
            parts.append(piece)
        raw = b"".join(parts)
        if r.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
    if "GetCctvSnapshotByIcdId" in url:                              # Texas answers JSON with the picture inside
        raw = base64.b64decode((json.loads(raw).get("snippet") or "").split("base64,")[-1])
    return raw


def _shrink(raw: bytes, width: int, q: int) -> bytes:
    from PIL import Image
    im = Image.open(io.BytesIO(raw))
    if im.width * im.height > 40_000_000 or im.width < 100:
        raise ValueError("not a camera picture")
    im.draft("RGB", (width, width))
    im = im.convert("RGB")
    n, colour = max(im.resize((160, 120), Image.NEAREST).getcolors(19200))
    if n > 9600 and max(colour) > 40:                                # over half one exact colour, and not a dark night
        raise ValueError("a notice, not a view")
    if im.width > width:
        im = im.resize((width, max(1, round(im.height * width / im.width))), Image.LANCZOS)
    out = io.BytesIO()
    im.save(out, "JPEG", quality=q)
    return out.getvalue()


def _keep(store, key, val, cap):
    with _lock:
        store[key] = val
        store.move_to_end(key)
        while len(store) > cap:
            store.popitem(last=False)


def _is_card(cid: str, raw: bytes) -> bool:
    """True when 3 or more cameras send the very same bytes: an agency's 'image unavailable' card, not a view."""
    k = hashlib.blake2b(raw, digest_size=8).digest()
    with _lock:
        s = _same.setdefault(k, set())
        s.add(cid)
        _same.move_to_end(k)
        while len(_same) > 4000:
            _same.popitem(last=False)
        return len(s) >= 3


def picture(cid: str, d: dict, big: bool = False) -> bytes | None:
    """A camera's current still, or None when it is not on the wall or is not answering."""
    cam = d["id"].get(cid)
    if not cam:
        return None
    def have(age):
        hit = _pics.get((cid, big))
        return hit[1] if hit and time.time() - hit[0] < age else None
    if (b := have(TTL)):
        return b
    if time.time() - _dead.get(cid, 0) < DEAD:
        return have(STALE)
    with _lock:
        lk = _busy.setdefault(cid, threading.Lock())
    if not lk.acquire(timeout=10):
        return have(STALE)
    try:
        if (b := have(TTL)):                                         # somebody else just brought it
            return b
        if time.time() - _dead.get(cid, 0) < DEAD:
            return have(STALE)
        if not _slots.acquire(timeout=5):
            return have(STALE)
        try:
            raw = _fetch(cam[3])
            if _is_card(cid, raw):
                raise ValueError("placeholder")
            b = _shrink(raw, BIG if big else SMALL, 82 if big else 72)
            if big:                                                  # the tile gets the same fetch for free
                _keep(_pics, (cid, False), (time.time(), _shrink(raw, SMALL, 72)), 1200)
        finally:
            _slots.release()
        _dead.pop(cid, None)
        _keep(_pics, (cid, big), (time.time(), b), 1200)
        return b
    except Exception:
        with _lock:
            if len(_dead) > 20000:
                _dead.clear()
            _dead[cid] = time.time()
        return have(STALE)
    finally:
        lk.release()
        with _lock:
            _busy.pop(cid, None)


ALL = ("ohio/columbus", "texas/austin", "washington/seattle", "minnesota/minneapolis")


def card(key: str, d: dict) -> bytes | None:
    """1200x630 link preview: up to four of the place's cameras with its name across the bottom. Traffic camera views
    only: a sighting picture is never cropped into a card, where it would lose its date and its review note."""
    p = d["places"].get(key)
    if key == "all":                                                 # /wall itself: one view from each of four cities
        p = dict(n="Find your city", s="", near=[], c=[i for k in ALL for i in (d["places"].get(k) or {"c": []})["c"][3:5]])
    if not p:
        return None
    hit = _cards.get(key)
    if hit and time.time() - hit[0] < 900:
        return hit[1]
    from PIL import Image, ImageDraw, ImageFont, ImageOps
    ids = (p["c"] or p["near"])
    ids = [d["cams"][i][0] for i in ids[::max(1, len(ids) // 8)][:8]]
    with cf.ThreadPoolExecutor(8) as ex:
        got = [b for b in ex.map(lambda c: picture(c, d), ids) if b]
    im = Image.new("RGB", (1200, 630), (8, 17, 30))
    n = 4 if len(got) >= 4 else min(len(got), 1)
    for k, b in enumerate(got[:n]):
        w, h = (1200, 630) if n == 1 else (598, 313)
        im.paste(ImageOps.fit(Image.open(io.BytesIO(b)), (w, h)), ((k % 2) * 602, (k // 2) * 317))
    shade = Image.new("L", (1, 630))
    shade.putdata([0 if y < 300 else min(235, (y - 300) * 235 // 170) for y in range(630)])
    im.paste((5, 10, 18), (0, 0), shade.resize((1200, 630)))
    dr = ImageDraw.Draw(im)
    size = 84
    while size > 40 and dr.textlength(p["n"], font=ImageFont.load_default(size)) > 1100:
        size -= 6
    dr.text((48, 566), "Live camera wall  |  SparrowMap", font=ImageFont.load_default(36), fill=(170, 196, 222), anchor="lm")
    dr.text((48, 480), p["n"], font=ImageFont.load_default(size), fill=(255, 255, 255), anchor="lm")
    if p["s"] and p["s"] != p["n"]:
        w = dr.textlength(p["n"], font=ImageFont.load_default(size))
        if 48 + w + 30 + dr.textlength(p["s"], font=ImageFont.load_default(44)) < 1170:
            dr.text((48 + w + 26, 480 + size // 6), p["s"], font=ImageFont.load_default(44), fill=(170, 196, 222), anchor="lm")
    out = io.BytesIO()
    im.save(out, "JPEG", quality=84)
    if got:                                                          # a card with no picture is not worth keeping
        _keep(_cards, key, (time.time(), out.getvalue()), 200)
    return out.getvalue()
