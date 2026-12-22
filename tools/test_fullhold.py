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

    p = fullhold._file(sid + 2, node)
    inbox = SCRATCH / "inbox"
    inbox.mkdir()
    card = inbox / f"{sid + 2}.json"
    card.write_text("{}")
    os.utime(p, (time.time() - 3600,) * 2)
    fullhold.sweep(inbox, pen); fullhold.sweep(inbox, pen)
    check("a crop still waiting for its score is kept", p.exists())
    card.unlink()
    fullhold.sweep(inbox, pen)
    check("one empty look is not an answer", p.exists())
    fullhold.sweep(inbox, pen)
    check("an ordinary vehicle's crop is deleted", not p.exists())
    print("\nFAILED: " + ", ".join(T.FAIL) if T.FAIL else "\nall good")
    return 1 if T.FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
