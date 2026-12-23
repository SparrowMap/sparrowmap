"""Move named sightings to a position a HUMAN says they belong at.

🚨 THIS IS NOT resnap_sightings.py AND MUST NOT BECOME IT.

`resnap_sightings.py` RECOMPUTES: it takes a stored point that failed to snap
and puts it on the nearest road. That is a correction derived from the data.

This one takes a position from a PERSON - the contributor who was there - and
re-places sightings whose true position is gone. It exists because the original
GPS is never stored: `sightings` keeps only the published point, so once a
sighting is written to the wrong street there is nothing to recompute FROM.

⚠️ WHEN THIS IS LEGITIMATE, AND WHEN IT IS FABRICATION.
Legitimate: the camera's owner says "I was here, these eight are mine, they are
on the wrong street". That is the same authority the review pen already trusts
to publish or retract a vehicle, applied to position instead of class.
Fabrication: guessing from a map because a dot looks wrong. If nobody who was
there is telling you where it was, do not run this.

The position is an ARGUMENT, never a constant in this file - the repo is
public and a contributor's position does not belong in it.

    python tools/replace_sightings.py --ids 1,2,3 --at LAT,LON
    python tools/replace_sightings.py --ids 1,2,3 --at LAT,LON --apply
    python tools/replace_sightings.py --ids 1,2,3 --to-twin --max-m 50000
"""
from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _m(a, b) -> float:
    (la1, lo1), (la2, lo2) = a, b
    R = 6371000.0
    p1, p2 = math.radians(la1), math.radians(la2)
    dp, dl = p2 - p1, math.radians(lo2 - lo1)
    h = (math.sin(dp / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2)
    return 2 * R * math.asin(math.sqrt(h))


def twin_owner(db):
    """A lookup: node id of a relayed copy -> (the owner's node, reason if none)."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import public_cams as pc
    from find_twin_cams import relayed_ref
    every = {n["id"]: n for n in db.nodes(active_only=False)}
    creds = pc.creds_by_name([n for n in every.values() if n.get("kind") == "public_cam"])
    joined: dict = {}

    def owner(node_id):
        mine = pc.ref_of((every.get(node_id) or {}).get("name") or "")
        # not picture-matched (one of the two was dark): Illinois still writes
        # Indiana's own camera id into its ref, and that names the owner
        ref = pc.TWINS.get(mine) or relayed_ref({"ref": mine.partition(":")[2]})
        if not ref:
            return None, "its camera is not a relayed copy (cam_twins.json)"
        src = ref.split(":")[0]
        if src not in joined:         # the poller's own join: names get renumbered
            idx = pc.dedupe_index(pc.raw_index(src), keep_twins=True)
            joined[src] = {f"{c['src']}:{c['ref']}": c["node_id"]
                           for c in pc.join_source(src, idx, creds)[0]}
        nd = every.get(joined[src].get(ref))
        if not nd or nd.get("status") != "active" or nd.get("superseded_by"):
            return None, f"the owner's camera {ref} is not on the map"
        return nd, ""
    return owner


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ids", required=True, help="comma-separated sighting ids")
    ap.add_argument("--at", help="LAT,LON the person says they were at")
    # 🚨 --on-span IS NOT A HUMAN'S GUESS, IT IS A RECOMPUTATION.
    # A fixed camera's sightings belong on its published watched span, and the
    # span is already stored. When one has escaped it - see the GPS-overrides-
    # span bug in nodes.sighting_position - putting it back needs no
    # coordinates from anybody, so this mode takes none.
    ap.add_argument("--on-span", action="store_true",
                    help="re-place onto the sighting's own node's watched span")
    # A camera one source relays from another (cam_twins.json) was sometimes
    # listed at the wrong place. The OWNER's position is the true one and is
    # already stored on the owner's node, so this mode takes none either.
    ap.add_argument("--to-twin", action="store_true",
                    help="move to the owner's camera when this one is a relayed "
                         "copy (needs a larger --max-m)")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--max-m", type=float, default=400.0,
                    help="refuse to move a sighting further than this")
    a = ap.parse_args()

    import db
    import nodes as node_mod
    import road

    if bool(a.at) + a.on_span + a.to_twin != 1:
        print("pass exactly one of --at LAT,LON, --on-span or --to-twin")
        return 2
    owner = twin_owner(db) if a.to_twin else None
    lat = lon = None
    if a.at:
        try:
            lat, lon = (float(x) for x in a.at.split(","))
        except ValueError:
            print("--at must be LAT,LON")
            return 2
    ids = [int(x) for x in a.ids.split(",") if x.strip()]

    # 🚨 SNAP FROM THE STATED POINT, THE SAME WAY INGEST NOW DOES.
    # Not "put them all on one pixel": each keeps its own seed, so they spread
    # along the road exactly as a live sighting would. Stacking eight dots on a
    # single point would claim a precision nobody has - he said "roughly".
    conn = db.connect()
    moves, refused = [], []
    for sid in ids:
        row = conn.execute("SELECT id, node_id, ts, lat, lon, source, vclass "
                           "FROM sightings WHERE id=?", (sid,)).fetchone()
        if not row:
            refused.append((sid, "no such sighting"))
            continue
        r = dict(row)
        if a.to_twin:
            nd, why = owner(r["node_id"])
            if not nd:
                refused.append((sid, why))
                continue
            snapped = node_mod.sighting_position(nd, seed=f"twin:{sid}")
        elif a.on_span:
            n = conn.execute("SELECT * FROM nodes WHERE id=?",
                             (r["node_id"],)).fetchone()
            nd = dict(n) if n else None
            span = node_mod.span_of(nd) if nd else None
            if not span:
                refused.append((sid, "its node has no watched span"))
                continue
            if (nd.get("kind") or "") in ("phone", "mobile", "drive"):
                # A moving node's span is only where it enrolled; pinning a
                # dashcam sighting to it would be the wrong-street bug again.
                refused.append((sid, f"node kind={nd.get('kind')} moves"))
                continue
            snapped = road.point_on_span(span, f"respan:{sid}")
        else:
            if (r.get("source") or "") not in ("phone_node", "drive", "mobile"):
                # A fixed camera's position is its own and is not a
                # contributor's recollection to correct.
                refused.append((sid, f"source={r.get('source')} is not mobile"))
                continue
            snapped = road.snap_point(lat, lon, f"replace:{sid}")
        if not snapped:
            refused.append((sid, "no road near the stated position"))
            continue
        d = _m((r["lat"], r["lon"]), snapped)
        if d > a.max_m:
            refused.append((sid, f"would move {d:.0f} m, over --max-m {a.max_m:.0f}"))
            continue
        moves.append((sid, (r["lat"], r["lon"]), snapped, d))

    for sid, old, new, d in moves:
        print(f"  {sid}: {old[0]:.6f},{old[1]:.6f} -> {new[0]:.6f},{new[1]:.6f}"
              f"   ({d:.0f} m)")
    for sid, why in refused:
        print(f"  {sid}: REFUSED - {why}")
    print(f"\n{len(moves)} to move, {len(refused)} refused")

    if not a.apply:
        print("dry run - nothing written. Pass --apply to commit.")
        return 0
    for sid, _old, new, _d in moves:
        conn.execute("UPDATE sightings SET lat=?, lon=? WHERE id=?",
                     (new[0], new[1], sid))
        # The move is a claim about a published record, so it is auditable.
        try:
            db.audit("sighting_replaced", str(sid), actor="operator")
        except Exception:
            pass
    conn.commit()
    print(f"moved {len(moves)} sighting(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
