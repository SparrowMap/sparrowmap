"""A camera two sources list is polled once, and the copy retires to the kept one.

    python tools/test_cam_twins.py
"""
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import public_cams as pc        # noqa: E402
import retire_dead_cams as rd   # noqa: E402

T = pc.TWINS
assert len(T) >= 371, "cam_twins.json did not load"
assert not set(T) & set(T.values()), "a kept camera must never be a twin itself"
assert not any("http" in k + v or "," in k + v for k, v in T.items()), "ids only"
spare, kept = next((k, v) for k, v in T.items() if k.startswith("il:"))


def cam(key, url, lat=40.0, name="Some road"):
    src, ref = key.split(":", 1)
    return {"src": src, "ref": ref, "name": name, "url": url, "lat": lat, "lon": -87.0}


twin, own, other = cam(spare, "a"), cam(kept, "b"), cam("il:IL-X-1", "c")
assert pc.dedupe_index([twin, own, other]) == [own, other]


def node(i, c, status="active"):
    return {"id": i, "kind": "public_cam", "name": pc.node_name_for(c), "status": status,
            "lat": c["lat"], "lon": c["lon"], "token": "", "superseded_by": None}


# A renumbered camera next to a twin's node must not adopt that node.
creds = pc.creds_by_name([node("n_twin", twin)])
out, unmatched, _ = pc.join_source("il", [cam("il:IL-NEW-9", "d")], creds)
assert not out and unmatched == 1

# Retire: the twin points at the kept node; the live one stays; no owner = untouched.
lone = next(k for k in T if k.startswith("il:") and k != spare)
rows = [node("n_twin", twin), node("n_own", own), node("n_live", other), node("n_lone", cam(lone, "e"))]
marks = []
with mock.patch.object(rd.db, "nodes", lambda **k: rows), \
     mock.patch.object(rd.db, "connect", mock.MagicMock()), \
     mock.patch.object(rd.db, "set_superseded", lambda a, b: marks.append((a, b))), \
     mock.patch.object(pc, "load_probe", lambda: {"x": 1}), \
     mock.patch.object(pc, "polled_index", lambda s, p: ([other], 0)), \
     mock.patch.object(pc, "raw_index", lambda s: {"il": [other, twin, cam(lone, "e")]}.get(s, [own])), \
     mock.patch.object(sys, "argv", ["x", "--source", "il", "--orphans", "--apply"]):
    assert rd.main() == 0
assert marks == [("n_twin", "n_own")], marks
print("ok: twins polled once, retired to the kept camera")
