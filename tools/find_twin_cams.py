"""Find public cameras that two sources both list, and write tools/cam_twins.json.

    python tools/find_twin_cams.py --in polled_dir --tokens creds.json
    python tools/find_twin_cams.py --in polled_dir --tokens creds.json --write

polled_dir holds the pollers' own lists (data/index_cache/polled_*.json, from
both boxes); creds.json is `public_cams.py tokens`' export. Run it again after
enrolling cameras: an owner's camera WITHOUT a node is never a reason to drop
the copy we do poll. Needs cv2. The kept camera is the OWNER's (the state or city that
runs it); the spare is the copy a neighbour relays. A pair counts when
  1. the relayed ref names the owner's camera, or both use the same URL, or
  2. they stand within 200 m and are each other's best picture match;
and in every case the two pictures must show the same scene (edge match >= .4).
Measured 2026-12-22 on 6,739 cameras: cross-source scores are two-peaked, all
pairs looked at from .41 up were real; the 9 between .2 and .4 are left alone.
Same-source look-alikes are NOT merged: they are named views of one pole whose
camera happens to be parked on the same scene today.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import math
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import public_cams as pc        # noqa: E402

#: relaying source -> the sources whose cameras it repeats
RELAYS = {"il": ("in", "ia"), "oh": ("kytc",), "wsd": ("sea",), "on": ("tor",)}
NEAR_M, SAME = 200.0, 0.40


def key(c):
    return f"{c['src']}:{c['ref']}"


def metres(a, b):
    return math.hypot((a["lat"] - b["lat"]) * 111320.0,
                      (a["lon"] - b["lon"]) * 111320.0 * math.cos(math.radians(a["lat"])))


def relayed_ref(c):
    """Illinois writes Indiana's own camera id into its ref: IN-InDOT-<id>-0."""
    ref = str(c["ref"])
    return "in:" + ref[9:].rsplit("-", 1)[0] if ref.startswith("IN-InDOT-") else None


def edges(raw):
    import cv2
    import numpy as np
    im = cv2.imdecode(np.frombuffer(raw, np.uint8), 0)
    if im is None or im.std() <= 6:
        return None
    g = cv2.GaussianBlur(cv2.resize(im, (320, 180), interpolation=cv2.INTER_AREA)
                         .astype(np.float32), (0, 0), 1)
    m = cv2.magnitude(cv2.Sobel(g, 5, 1, 0), cv2.Sobel(g, 5, 0, 1))
    return (m / (cv2.GaussianBlur(m, (0, 0), 12) + 6))[22:158]     # captions cut off


def score(a, b):
    import cv2
    b = cv2.copyMakeBorder(b, 6, 6, 10, 10, cv2.BORDER_REFLECT)
    return float(cv2.matchTemplate(b, a, cv2.TM_CCOEFF_NORMED).max())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--in", dest="folder", required=True)
    ap.add_argument("--tokens", required=True)
    ap.add_argument("--write", action="store_true")
    a = ap.parse_args()
    cams = defaultdict(list)
    for p in Path(a.folder).rglob("polled_*.json"):
        for c in json.loads(p.read_text(encoding="utf-8")):
            if key(c) not in pc.TWINS:
                cams[c["src"]].append(c)
    creds = json.loads(Path(a.tokens).read_text(encoding="utf-8"))
    for src in {o for own in RELAYS.values() for o in own}:
        cams[src] = pc.join_source(src, cams[src], creds)[0]     # enrolled only
    known = set(pc.TWINS.values())
    pairs = []                                   # (named pair first, spare, owner)
    for src, owners in RELAYS.items():
        own = [c for o in owners for c in cams[o] if key(c) not in known]
        by_ref = {key(c): c for c in own}
        by_url = {c["url"].lower(): c for c in own}
        for c in cams[src]:
            o = by_ref.get(relayed_ref(c)) or by_url.get(c["url"].lower())
            if o:
                pairs.append((1, c, o))
            else:
                pairs += [(0, c, o) for o in own if abs(o["lat"] - c["lat"]) < .003
                          and metres(c, o) <= NEAR_M]
    need = {key(c): c["url"] for p in pairs for c in p[1:]}

    def look(item):
        try:
            return item[0], edges(pc.fetch_image(item[1]))
        except Exception:
            return item[0], None
    with cf.ThreadPoolExecutor(16) as ex:
        pic = dict(ex.map(look, need.items()))
    rated = sorted(((named, score(pic[key(c)], pic[key(o)]), c, o) for named, c, o in pairs
                    if pic[key(c)] is not None and pic[key(o)] is not None),
                   key=lambda r: (-r[0], -r[1]))
    new, used = {}, set()
    for named, s, c, o in rated:
        if s < SAME or key(c) in used or key(o) in used:
            continue
        used |= {key(c), key(o)}
        new[key(c)] = key(o)
        print(f"  {s:.2f} {metres(c, o):8.0f} m  {key(c)} = {key(o)}")
    print(f"{len(pairs)} pair(s) looked at, {len(new)} new twin(s) "
          f"{dict(Counter(k.split(':')[0] for k in new))}, {len(pc.TWINS)} already known")
    if a.write and new:
        pc.TWINS_FILE.write_text(json.dumps(dict(sorted({**pc.TWINS, **new}.items())),
                                            indent=0), encoding="utf-8")
        print("written - commit it, deploy, then retire_dead_cams.py --source <src>")
    return 0


if __name__ == "__main__":
    sys.exit(main())
