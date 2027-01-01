"""Test: a sighting rejected, confirmed, then rejected again must leave the public map (scratch DB, 01-01-2027 bug)."""
import sys, tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import db

with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
    db.DB_PATH = Path(tmp) / "t.db"
    db.init()
    ids = [db.insert_sighting(dict(ts=db.now(), tier="public", vclass="police", vclass_conf=.9, node_id="n")) for _ in range(2)]
    c = db.connect()
    for s in ids:
        db.review_sighting(s, "retracted")
        assert db.sighting(s)["tier"] == "private", "first no"
    c.execute("UPDATE sightings SET tier='public', vclass='police', reviewed='confirmed'"); c.commit()   # confirmed again
    for s in ids:
        db.review_sighting(s, "retracted")
        r = db.sighting(s)
        assert (r["tier"], r["reviewed"]) == ("private", "retracted"), f"second no left it {r['tier']}/{r['reviewed']}"
        k = c.execute("SELECT was_vclass, was_conf FROM sightings WHERE id=?", (s,)).fetchone()
        assert tuple(k) == ("police", .9), "what the model believed first must be kept"
    db.close_thread()
print("ok: a second no takes it off the map")
