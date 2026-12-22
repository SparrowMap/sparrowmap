"""Does confirming a PUBLIC-CAMERA vehicle publish the full-size picture, and is
everybody else's crop deleted?

    python tools\\test_fullhold.py

Scratch directories only; no socket, no live data.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
SCRATCH = Path(tempfile.mkdtemp(prefix="sparrow_hold_"))
os.environ["SPARROW_FULLHOLD"] = str(SCRATCH / "hold")

import fullhold                                                   # noqa: E402
import test_fullres_on_confirm as T                               # noqa: E402
from test_fullres_on_confirm import check, db, jpeg, mirror, review_api, snap_size  # noqa: E402


mirror.INBOX = SCRATCH / "inbox"
review_api.TRIMS = SCRATCH / "trims"


def main() -> int:
    conn = db.connect()
    sid, node = 777001, "n_cam"
    conn.execute("INSERT INTO nodes (id,name,pubkey,token,lat,lon,kind,status,created)"
                 " VALUES (?,?,?,?,?,?,?,?,?)",
                 (node, "Public traffic camera - test", "", "t", 0, 0, "fixed",
                  "active", time.time()))
    for i in (sid, sid + 1, sid + 2):
        conn.execute("INSERT INTO sightings (id,node_id,ts,lat,lon,tier,vclass,source)"
                     " VALUES (?,?,?,0,0,'private','unknown','phone_node')",
                     (i, node, time.time()))
        fullhold.put(i, node, jpeg(640, 400))
    conn.commit()
    pen = mirror.REVIEW
    for i in (sid, sid + 1):
        (pen / f"{i}.jpg").write_bytes(jpeg(200, 125))
        (pen / f"{i}.json").write_text(json.dumps({"sighting_id": i, "node_id": node}))

    check("another hub's numbering cannot read it", fullhold.get(sid, "n_x") is None)
    review_api._publish(sid, {"label": "t"}, force_vclass="police")
    row = db.sighting(sid)
    check("a confirm publishes the full-size crop",
          bool(row["snap"]) and max(snap_size(row["snap"])) >= 600,
          str(snap_size(row["snap"])))
    check("and the row says so", row["snap_full"] == row["snap"])
    check("and the held copy is gone", fullhold.get(sid, node) is None)

    review_api._publish(sid + 1, {"label": "t"}, force_vclass="police",
                        crop_box={"x": .25, "y": .25, "w": .5, "h": .5})
    w, h = snap_size(db.sighting(sid + 1)["snap"])
    check("the reviewer's trim is kept", 300 <= w <= 340, f"{w}x{h}")

    # A poller on another box: the hub publishes the small copy first.
    far = sid + 3
    conn.execute("INSERT INTO sightings (id,node_id,ts,lat,lon,tier,vclass,source)"
                 " VALUES (?,?,?,0,0,'private','unknown','phone_node')",
                 (far, node, time.time()))
    conn.commit()
    (pen / f"{far}.jpg").write_bytes(jpeg(200, 125))
    (pen / f"{far}.json").write_text(json.dumps({"sighting_id": far, "node_id": node}))
    check("undecided in the pen: kept, not asked for",
          review_api.fullres_bulk({node: [far]}) == ([], [far]))
    check("another camera is told nothing",
          review_api.fullres_bulk({"n_x": [far]}) == ([], []))
    review_api._publish(far, {"label": "t"}, force_vclass="police",
                        crop_box={"x": .25, "y": .25, "w": .5, "h": .5})
    check("published small: the full picture is wanted",
          review_api.fullres_bulk({node: [far]}) == ([far], []))
    cut = review_api.trimmed(far, jpeg(640, 400))
    size = T.Image.open(T.io.BytesIO(cut)).size
    check("and the trim is applied to it", size == (320, 200), str(size))

    p = fullhold._file(sid + 2, node)
    inbox = mirror.INBOX
    inbox.mkdir(exist_ok=True)
    card = inbox / f"{sid + 2}.json"
    card.write_text("{}")
    os.utime(p, (time.time() - 3600,) * 2)

    def beat() -> None:
        asked = fullhold.held()
        want, keep = review_api.fullres_bulk(asked)
        fullhold.settle(asked, set(want) | set(keep))

    beat(); beat()
    check("a crop still waiting for its score is kept", p.exists())
    card.unlink()
    beat()
    check("one empty look is not an answer", p.exists())
    beat()
    check("an ordinary vehicle's crop is deleted", not p.exists())
    check("nothing is left held", fullhold.usage() == (0, 0), str(fullhold.usage()))
    print("\nFAILED: " + ", ".join(T.FAIL) if T.FAIL else "\nall good")
    return 1 if T.FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
