"""Stop Recorder server test: real signatures, a scratch data folder, no network.
    python tools/test_stops.py"""
import base64, hashlib, os, sys, tempfile, time, json
from pathlib import Path
TMP = str(Path(tempfile.mkdtemp(prefix="stops_test_")).resolve())
os.environ["SPARROW_DATA"] = TMP
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import stops                                                                   # noqa: E402
from cryptography.hazmat.primitives import hashes, serialization as S          # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec, utils                # noqa: E402

assert str(stops.ROOT).startswith(TMP), "would have touched real data"
h = lambda b: hashlib.sha256(b if isinstance(b, bytes) else b.encode()).hexdigest()   # noqa: E731
k = ec.generate_private_key(ec.SECP256R1())
PUB = base64.b64encode(k.public_key().public_bytes(S.Encoding.DER, S.PublicFormat.SubjectPublicKeyInfo)).decode()
EID, W, R, OWN = "a" * 26, "w" * 64, "r" * 64, "o" * 64
fails = 0


def ok(what, good):
    global fails
    fails += not good
    print("ok  " if good else "FAIL", what)


def refused(what, code, fn, *a):
    try:
        fn(*a)
        ok(what, False)
    except stops.Refused as e:
        ok(f"{what} -> {e.code}", e.code == code)


def piece(seq, prev, blob, track="rear-1"):
    m = dict(seq=seq, track=track, t0=1000 * seq, t1=1000 * seq + 999, sha=h(b"plain"), csha=h(blob), size=len(blob), prev=prev)
    t = stops.link_text(EID, *(m[x] for x in ("seq", "track", "t0", "t1", "sha", "csha", "size", "prev")))
    r, s = utils.decode_dss_signature(k.sign(t.encode(), ec.ECDSA(hashes.SHA256())))
    m["sig"] = base64.b64encode(r.to_bytes(32, "big") + s.to_bytes(32, "big")).decode()
    return m, h(t)


new = dict(id=EID, owner=h(OWN), wkey=h(W), rkey=h(R), pub=PUB)
ok("create", stops.create(new)["n"] == 0)
ok("create again is a retry", stops.create(new)["n"] == 0)
refused("somebody else takes the id", 409, stops.create, {**new, "wkey": h("x")})
m0, h0 = piece(0, stops.GENESIS, b"aaaa")
a = stops.add(EID, W, m0, b"aaaa")
ok("first piece sealed", a["head"] == h0)
ok("resend gives the same receipt", stops.add(EID, W, m0, b"aaaa") == a)
refused("read key cannot write", 404, stops.add, EID, R, m0, b"aaaa")
refused("damaged piece", 422, stops.add, EID, W, piece(1, h0, b"bbbb")[0], b"bbbX")
refused("replace a sealed piece", 409, stops.add, EID, W, piece(0, stops.GENESIS, b"cccc")[0], b"cccc")
refused("skip a piece", 409, stops.add, EID, W, piece(2, h0, b"bbbb")[0], b"bbbb")
refused("wrong chain", 409, stops.add, EID, W, piece(1, h("z"), b"bbbb")[0], b"bbbb")
bad = piece(1, h0, b"bbbb")[0]; bad["t0"] += 5
refused("changed time breaks the signature", 403, stops.add, EID, W, bad, b"bbbb")
m1, h1 = piece(1, h0, b"bbbb", "gps")
stops.add(EID, W, m1, b"bbbb")
lg = stops.log(EID, R)
ok("log reads back in order", [x["head"] for x in lg["links"]] == [h0, h1])
refused("log without the key", 404, stops.log, EID, W)
ok("server receipt verifies", stops._key().public_key().verify(base64.b64decode(lg["links"][1]["receipt"]),
   stops.receipt_text(EID, 1, h1, lg["links"][1]["recv"]).encode()) is None)
stops.close({"id": EID, "closed": True}, W)
refused("closed recording takes no more", 409, stops.add, EID, W, piece(2, h1, b"dddd")[0], b"dddd")
ok("listed for its owner only", len(stops.listing(OWN)["events"]) == 1 and not stops.listing("other")["events"])
d = stops.delete({"id": EID}, W)["del_at"]
ok("delete waits", d > time.time() + 70 * 3600 and stops.sweep() == 0)
ok("second tap does not shorten it", stops.delete({"id": EID}, W)["del_at"] == d)
ok("delete can be cancelled", stops.delete({"id": EID, "undo": True}, W)["del_at"] is None)

v = b"\0\0\0\x18ftypmp42" + b"v" * 5000
p = dict(title="Test <b>stop</b>", place="Detroit, MI", mime="video/mp4", size=len(v), sha=h(v), agree=True, dur=5,
         at=time.time(), timeline=[{"t": 1, "text": "Lights"}], orig={"id": EID, "key": R})
refused("post without agreeing", 400, stops.post_new, {**p, "agree": False})
refused("post linked with the wrong key", 404, stops.post_new, {**p, "orig": {"id": EID, "key": "x"}})
n = stops.post_new(p)
stops.post_part(n["id"], n["token"], 0, v[:3000])
ok("a resent part is harmless", stops.post_part(n["id"], n["token"], 0, v[:3000])["have"] == 3000)
ok("upload completes as pending", stops.post_part(n["id"], n["token"], 3000, v[3000:]).get("state") == "pending")
ok("pending post is public nowhere", not stops.posts()["posts"])
refused("pending file closed to others", 404, stops.post_file, n["id"])
ok("its owner can see it", stops.post_file(n["id"], n["token"])[0].read_bytes() == v)
ok("operator approves", stops.admin("approve", n["id"]).get("ok"))
q = stops.posts()["posts"][0]
ok("public, tied to the original", q["orig_head"] == h1 and q["orig_n"] == 2 and "token" not in q)
ok("report filed", stops.report({"id": n["id"], "reason": "private"})["ok"] and len(stops.admin("pending")["reports"]) == 1)
refused("stranger cannot remove", 404, stops.post_remove, {"id": n["id"], "token": "x"})
ok("owner removes, file gone", stops.post_remove(n)["ok"] and not list(stops.POSTS.glob("*")) and not stops.posts()["posts"])
with stops._db() as c:
    c.execute("UPDATE events SET del_at=1")
ok("waited-out deletion finishes", stops.sweep() == 1 and not (stops.FILES / EID).exists())
import shutil; shutil.rmtree(TMP, ignore_errors=True)
print("ALL PASS" if not fails else f"{fails} FAILED"); sys.exit(bool(fails))
