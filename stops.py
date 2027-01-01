"""Stop Recorder: sealed recordings of traffic stops, and the public Police Encounters page.

What the server holds of a private recording: ciphertext it cannot read, and a hash chain. The
phone encrypts every piece (AES-256-GCM, key never sent) and signs every link of the chain; this
module checks the link, adds its own signed time, and refuses to change or reorder anything it has
already accepted. So "was this recorded then, and is it unchanged" can be answered later without
trusting the phone OR this server alone.

Deleting a recording waits DELETE_WAIT_S and can be cancelled: somebody holding the phone at the
roadside must not be able to destroy the record in one tap.

Public posts are a separate thing: an edited video its owner made and chose to post. It arrives
"pending" and is visible to nobody until the operator approves it at home
(tools/encounters_review.py -> `python stops.py approve ID` on the box). There is no operator
route on the public site.

Off unless config `stop_recorder` is true: every route answers 404.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import sqlite3
import sys
import threading
import time
from pathlib import Path

import core

ROOT = core.DATA / "stops"
FILES = ROOT / "sealed"
POSTS = ROOT / "posts"
DELETE_WAIT_S = 72 * 3600
MAX_CHUNK = 6 * 1024 * 1024
MAX_EVENT = 1200 * 1024 * 1024
MAX_OWNER = 6 * 1024 * 1024 * 1024
MAX_TOTAL = 20 * 1024 * 1024 * 1024
MAX_POST = 300 * 1024 * 1024
MAX_POSTS_TOTAL = 8 * 1024 * 1024 * 1024
MAX_PENDING = 200
MIN_FREE = 5 * 1024 * 1024 * 1024       # never let recordings fill the disk the map lives on
GENESIS = "0" * 64
_LOCK = threading.Lock()
HEX64 = re.compile(r"^[0-9a-f]{64}$")
EID = re.compile(r"^[a-z2-7]{26}$")
PID = re.compile(r"^[a-z2-7]{12}$")
TRACK = re.compile(r"^[a-z0-9-]{1,24}$")
MIMES = {"video/mp4": "mp4", "video/webm": "webm"}
REASONS = ("me", "private", "false", "harass", "other")


class Refused(Exception):
    def __init__(self, code: int, why: str):
        super().__init__(why)
        self.code, self.why = code, why


def enabled() -> bool:
    return bool(core.load_config().get("stop_recorder"))


def _db() -> sqlite3.Connection:
    FILES.mkdir(parents=True, exist_ok=True)
    POSTS.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(ROOT / "stops.db", timeout=20)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.executescript("""
    CREATE TABLE IF NOT EXISTS events(id TEXT PRIMARY KEY, owner TEXT, wkey TEXT, rkey TEXT, pub TEXT,
      created REAL, closed REAL, bytes INTEGER DEFAULT 0, n INTEGER DEFAULT 0, head TEXT, meta TEXT, del_at REAL);
    CREATE INDEX IF NOT EXISTS ev_owner ON events(owner);
    CREATE TABLE IF NOT EXISTS links(eid TEXT, seq INTEGER, track TEXT, t0 INTEGER, t1 INTEGER, sha TEXT,
      csha TEXT, size INTEGER, prev TEXT, head TEXT, sig TEXT, recv INTEGER, receipt TEXT, PRIMARY KEY(eid,seq));
    CREATE TABLE IF NOT EXISTS posts(id TEXT PRIMARY KEY, token TEXT, state TEXT, created REAL, shown REAL,
      title TEXT, place TEXT, at REAL, dur REAL, mime TEXT, size INTEGER, sha TEXT, timeline TEXT,
      orig_head TEXT, orig_n INTEGER, orig_first INTEGER, orig_last INTEGER, statement TEXT, sig TEXT);
    CREATE TABLE IF NOT EXISTS reports(pid TEXT, reason TEXT, note TEXT, ts REAL);
    """)
    return c


def _h(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(a or "", b or "")


# ---- the server's own signature (Ed25519, made once, never leaves DATA) ----
_KEY = None


def _key():
    global _KEY
    if _KEY is None:
        from cryptography.hazmat.primitives import serialization as s
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        ROOT.mkdir(parents=True, exist_ok=True)
        f = ROOT / "receipt_key.pem"
        if f.exists():
            _KEY = s.load_pem_private_key(f.read_bytes(), None)
        else:
            k = Ed25519PrivateKey.generate()
            fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as o:
                o.write(k.private_bytes(s.Encoding.PEM, s.PrivateFormat.PKCS8, s.NoEncryption()))
            _KEY = k
    return _KEY


def public_key() -> str:
    from cryptography.hazmat.primitives import serialization as s
    return base64.b64encode(_key().public_key().public_bytes(s.Encoding.Raw, s.PublicFormat.Raw)).decode()


def _sign(text: str) -> str:
    return base64.b64encode(_key().sign(text.encode())).decode()


def link_text(eid, seq, track, t0, t1, sha, csha, size, prev) -> str:
    """The exact bytes of one chain link. stop-core.js and tools/verify_stop.py build the same."""
    return f"sparrow-stop-1|{eid}|{seq}|{track}|{t0}|{t1}|{sha}|{csha}|{size}|{prev}"


def receipt_text(eid, seq, head, recv) -> str:
    return f"sparrow-stop-receipt-1|{eid}|{seq}|{head}|{recv}"


def _check_sig(pub_b64: str, sig_b64: str, text: str) -> bool:
    """ECDSA P-256 / SHA-256, WebCrypto form (raw r||s)."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, utils
    try:
        raw = base64.b64decode(sig_b64, validate=True)
        if len(raw) != 64:
            return False
        der = utils.encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
        k = serialization.load_der_public_key(base64.b64decode(pub_b64, validate=True))
        if not isinstance(k, ec.EllipticCurvePublicKey) or k.curve.name != "secp256r1":
            return False
        k.verify(der, text.encode(), ec.ECDSA(hashes.SHA256()))
        return True
    except (InvalidSignature, ValueError, TypeError):
        return False


# ---- private recordings ----
def create(b: dict) -> dict:
    eid, owner = str(b.get("id") or ""), str(b.get("owner") or "")
    w, r, pub = str(b.get("wkey") or ""), str(b.get("rkey") or ""), str(b.get("pub") or "")
    if not (EID.match(eid) and HEX64.match(owner) and HEX64.match(w) and HEX64.match(r) and 80 < len(pub) < 200):
        raise Refused(400, "that is not a recorder request")
    if shutil.disk_usage(core.DATA).free < MIN_FREE:
        raise Refused(507, "the server is out of room; the recording stays on your phone")
    with _LOCK, _db() as c:
        old = c.execute("SELECT * FROM events WHERE id=?", (eid,)).fetchone()
        if old:                                     # a retry after a lost answer
            if _same(old["wkey"], w) and old["pub"] == pub:
                return {"ok": True, "n": old["n"], "head": old["head"], "server_key": public_key()}
            raise Refused(409, "that recording id is taken")
        if (c.execute("SELECT COALESCE(SUM(bytes),0) FROM events").fetchone()[0]) >= MAX_TOTAL:
            raise Refused(507, "the server is out of room; the recording stays on your phone")
        c.execute("INSERT INTO events(id,owner,wkey,rkey,pub,created,head) VALUES(?,?,?,?,?,?,?)",
                  (eid, owner, w, r, pub, time.time(), GENESIS))
    (FILES / eid).mkdir(parents=True, exist_ok=True)
    return {"ok": True, "n": 0, "head": GENESIS, "server_key": public_key()}


def _event(c, eid: str, key: str, which: str) -> sqlite3.Row:
    e = c.execute("SELECT * FROM events WHERE id=?", (eid,)).fetchone() if EID.match(eid or "") else None
    # wkey/rkey hold sha256 of the token, so a copied database cannot write or read a recording
    if e is None or not _same(e[which], _h(key or "")):
        raise Refused(404, "no such recording")     # same answer for "wrong key": do not confirm ids
    return e


def may_write(eid: str, key: str) -> None:
    """Called before the body is read: a stranger never gets to send us megabytes."""
    with _db() as c:
        _event(c, eid, key, "wkey")


def add(eid: str, key: str, m: dict, blob: bytes) -> dict:
    try:
        seq, t0, t1, size = int(m["seq"]), int(m["t0"]), int(m["t1"]), int(m["size"])
        track, sha, csha, prev, sig = (str(m[k]) for k in ("track", "sha", "csha", "prev", "sig"))
    except (KeyError, TypeError, ValueError):
        raise Refused(400, "incomplete piece")
    if not (TRACK.match(track) and HEX64.match(sha) and HEX64.match(csha) and HEX64.match(prev)):
        raise Refused(400, "incomplete piece")
    if size != len(blob) or not blob or hashlib.sha256(blob).hexdigest() != csha:
        raise Refused(422, "the piece arrived damaged, send it again")
    text = link_text(eid, seq, track, t0, t1, sha, csha, size, prev)
    head = _h(text)
    with _LOCK, _db() as c:
        e = _event(c, eid, key, "wkey")
        old = c.execute("SELECT * FROM links WHERE eid=? AND seq=?", (eid, seq)).fetchone()
        if old:
            if old["head"] == head:                 # retry: same answer, same time
                return {"ok": True, "seq": seq, "head": head, "recv": old["recv"], "receipt": old["receipt"]}
            raise Refused(409, "that piece is already sealed and cannot be changed")
        if e["closed"]:
            raise Refused(409, "this recording is closed")
        if seq != e["n"] or prev != e["head"]:
            raise Refused(409, f"out of order: expected piece {e['n']}")
        if not _check_sig(e["pub"], sig, text):
            raise Refused(403, "the signature does not match this recording")
        owned = c.execute("SELECT COALESCE(SUM(bytes),0) FROM events WHERE owner=?", (e["owner"],)).fetchone()[0]
        if e["bytes"] + size > MAX_EVENT or owned + size > MAX_OWNER \
                or shutil.disk_usage(core.DATA).free < MIN_FREE:
            raise Refused(507, "no room for more; the recording stays on your phone")
        d = FILES / eid
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / f"{seq}.tmp"
        with open(tmp, "wb") as o:
            o.write(blob)
            o.flush()
            os.fsync(o.fileno())
        os.replace(tmp, d / f"{seq}.bin")
        recv = int(time.time() * 1000)
        receipt = _sign(receipt_text(eid, seq, head, recv))
        c.execute("INSERT INTO links VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (eid, seq, track, t0, t1, sha, csha, size, prev, head, sig, recv, receipt))
        c.execute("UPDATE events SET n=?, head=?, bytes=bytes+? WHERE id=?", (seq + 1, head, size, eid))
    return {"ok": True, "seq": seq, "head": head, "recv": recv, "receipt": receipt}


def close(b: dict, key: str) -> dict:
    """End of recording, and/or the encrypted label (title, notes, corrections). The label is not
    part of the sealed chain and may change; the chain may not."""
    eid, meta = str(b.get("id") or ""), b.get("meta")
    with _LOCK, _db() as c:
        e = _event(c, eid, key, "wkey")
        if isinstance(meta, str) and len(meta) <= 2_000_000:
            c.execute("UPDATE events SET meta=? WHERE id=?", (meta, eid))
        if b.get("closed") and not e["closed"]:
            c.execute("UPDATE events SET closed=? WHERE id=?", (time.time(), eid))
    return {"ok": True}


def delete(b: dict, key: str) -> dict:
    eid, undo = str(b.get("id") or ""), bool(b.get("undo"))
    with _LOCK, _db() as c:
        e = _event(c, eid, key, "wkey")
        at = None if undo else (e["del_at"] or time.time() + DELETE_WAIT_S)
        c.execute("UPDATE events SET del_at=? WHERE id=?", (at, eid))
    return {"ok": True, "del_at": at}


def listing(owner_secret: str) -> dict:
    with _db() as c:
        rows = c.execute("SELECT id,created,closed,bytes,n,head,meta,del_at FROM events WHERE owner=? "
                         "ORDER BY created DESC LIMIT 500", (_h(owner_secret or ""),)).fetchall()
    return {"events": [dict(r) for r in rows], "server_key": public_key()}


def log(eid: str, key: str) -> dict:
    with _db() as c:
        e = _event(c, eid, key, "rkey")
        ls = c.execute("SELECT seq,track,t0,t1,sha,csha,size,prev,head,sig,recv,receipt FROM links WHERE eid=? "
                       "ORDER BY seq", (eid,)).fetchall()
    return {"id": eid, "pub": e["pub"], "server_key": public_key(), "created": e["created"],
            "closed": e["closed"], "meta": e["meta"], "del_at": e["del_at"], "links": [dict(r) for r in ls]}


def piece(eid: str, seq: str, key: str) -> Path:
    with _db() as c:
        _event(c, eid, key, "rkey")
    f = FILES / eid / f"{int(seq)}.bin"
    if not f.is_file():
        raise Refused(404, "no such piece")
    return f


# ---- public posts ----
def _clean(s, n: int) -> str:
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", str(s or "")).strip()[:n]


def post_new(b: dict) -> dict:
    mime, size, sha = str(b.get("mime") or "").split(";")[0], int(b.get("size") or 0), str(b.get("sha") or "")
    title = _clean(b.get("title"), 120)
    if mime not in MIMES or not HEX64.match(sha) or not title:
        raise Refused(400, "a post needs a title and a video")
    if not 0 < size <= MAX_POST:
        raise Refused(413, "that video is too large to post")
    if b.get("agree") is not True:
        raise Refused(400, "please confirm the posting rules first")
    tl = [{"t": max(0.0, float(x.get("t") or 0)), "text": _clean(x.get("text"), 160)}
          for x in (b.get("timeline") or [])[:60] if isinstance(x, dict)]
    o, orig = b.get("orig") or {}, (None, None, None, None)
    pid = base64.b32encode(secrets.token_bytes(8)).decode().lower().rstrip("=")[:12]
    token = secrets.token_urlsafe(24)
    with _LOCK, _db() as c:
        if o.get("id"):                             # link it to the sealed original, proven by its read key
            e = _event(c, str(o["id"]), str(o.get("key") or ""), "rkey")
            r = c.execute("SELECT MIN(recv),MAX(recv),COUNT(*) FROM links WHERE eid=?", (e["id"],)).fetchone()
            orig = (e["head"], r[2], r[0], r[1])
        if c.execute("SELECT COUNT(*) FROM posts WHERE state IN('upload','pending')").fetchone()[0] >= MAX_PENDING:
            raise Refused(503, "too many posts are waiting to be checked, please try again tomorrow")
        if c.execute("SELECT COALESCE(SUM(size),0) FROM posts WHERE state!='gone'").fetchone()[0] + size \
                > MAX_POSTS_TOTAL or shutil.disk_usage(core.DATA).free < MIN_FREE + size:
            raise Refused(507, "no room for more videos right now")
        c.execute("INSERT INTO posts(id,token,state,created,title,place,at,dur,mime,size,sha,timeline,"
                  "orig_head,orig_n,orig_first,orig_last) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (pid, _h(token), "upload", time.time(), title, _clean(b.get("place"), 80),
                   float(b.get("at") or 0), float(b.get("dur") or 0), mime, size, sha, json.dumps(tl), *orig))
    return {"ok": True, "id": pid, "token": token}


def _post(c, pid: str, token: str) -> sqlite3.Row:
    r = c.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone() if PID.match(pid or "") else None
    if r is None or not _same(r["token"], _h(token or "")):
        raise Refused(404, "no such post")
    return r


def post_may_write(pid: str, token: str) -> None:
    with _db() as c:
        if _post(c, pid, token)["state"] != "upload":
            raise Refused(409, "this post is already complete")


def post_part(pid: str, token: str, offset: int, blob: bytes) -> dict:
    with _LOCK, _db() as c:
        r = _post(c, pid, token)
        if r["state"] != "upload":
            raise Refused(409, "this post is already complete")
        f = POSTS / f"{pid}.part"
        have = f.stat().st_size if f.exists() else 0
        if offset + len(blob) <= have:
            return {"ok": True, "have": have}       # retry
        if offset != have:
            return {"ok": False, "have": have}
        if have + len(blob) > r["size"]:
            raise Refused(413, "more bytes than announced")
        with open(f, "ab") as o:
            o.write(blob)
        have += len(blob)
        if have < r["size"]:
            return {"ok": True, "have": have}
        h = hashlib.sha256()
        with open(f, "rb") as i:
            first = i.read(16)
            i.seek(0)
            for b in iter(lambda: i.read(1 << 20), b""):
                h.update(b)
        good = first[4:8] == b"ftyp" if r["mime"] == "video/mp4" else first[:4] == b"\x1a\x45\xdf\xa3"
        if h.hexdigest() != r["sha"] or not good:
            f.unlink()
            raise Refused(422, "the video arrived damaged, please send it again")
        os.replace(f, POSTS / f"{pid}.{MIMES[r['mime']]}")
        st = f"sparrow-encounter-1|{pid}|{r['sha']}|{r['orig_head'] or '-'}|{r['orig_n'] or 0}|" \
             f"{r['orig_first'] or 0}|{r['orig_last'] or 0}"
        c.execute("UPDATE posts SET state='pending', statement=?, sig=? WHERE id=?", (st, _sign(st), pid))
    return {"ok": True, "have": have, "state": "pending"}


PUBLIC_COLS = "id,shown,title,place,at,dur,mime,size,sha,timeline,orig_head,orig_n,orig_first,orig_last,statement,sig"


def posts(limit: int = 60, before: float = 0) -> dict:
    with _db() as c:
        rows = c.execute(f"SELECT {PUBLIC_COLS} FROM posts WHERE state='public' AND shown<? "
                         "ORDER BY shown DESC LIMIT ?", (before or 9e12, min(100, max(1, limit)))).fetchall()
    return {"posts": [{**dict(r), "timeline": json.loads(r["timeline"] or "[]")} for r in rows],
            "server_key": public_key()}


def post_file(pid: str, token: str = ""):
    with _db() as c:
        r = c.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone() if PID.match(pid or "") else None
    if r is None or not (r["state"] == "public" or (token and _same(r["token"], _h(token)))):
        raise Refused(404, "no such post")
    f = POSTS / f"{pid}.{MIMES[r['mime']]}"
    if not f.is_file():
        raise Refused(404, "no such post")
    return f, r["mime"]


def post_state(pid: str, token: str) -> dict:
    with _db() as c:
        return {"id": pid, "state": _post(c, pid, token)["state"]}


def post_remove(b: dict) -> dict:
    """The owner takes their own post down: at once, and the file goes."""
    with _LOCK, _db() as c:
        r = _post(c, str(b.get("id") or ""), str(b.get("token") or ""))
        _drop(c, r["id"])
    return {"ok": True}


def _drop(c, pid: str) -> None:
    c.execute("UPDATE posts SET state='gone', title='', place='', timeline='[]' WHERE id=?", (pid,))
    for f in POSTS.glob(f"{pid}.*"):
        f.unlink(missing_ok=True)


def report(b: dict) -> dict:
    pid, why = str(b.get("id") or ""), str(b.get("reason") or "")
    if why not in REASONS:
        raise Refused(400, "please pick a reason")
    with _LOCK, _db() as c:
        if not PID.match(pid) or not c.execute("SELECT 1 FROM posts WHERE id=? AND state='public'", (pid,)).fetchone():
            raise Refused(404, "no such post")
        if c.execute("SELECT COUNT(*) FROM reports WHERE ts>?", (time.time() - 86400,)).fetchone()[0] < 2000:
            c.execute("INSERT INTO reports VALUES(?,?,?,?)", (pid, why, _clean(b.get("note"), 600), time.time()))
    return {"ok": True}


def sweep() -> int:
    """Finish waited-out deletions; drop uploads nobody finished."""
    n, t = 0, time.time()
    if not (ROOT / "stops.db").exists():
        return 0
    with _LOCK, _db() as c:
        for r in c.execute("SELECT id FROM events WHERE del_at IS NOT NULL AND del_at<?", (t,)).fetchall():
            shutil.rmtree(FILES / r["id"], ignore_errors=True)
            c.execute("DELETE FROM links WHERE eid=?", (r["id"],))
            c.execute("DELETE FROM events WHERE id=?", (r["id"],))
            n += 1
        for r in c.execute("SELECT id FROM posts WHERE state='upload' AND created<?", (t - 86400,)).fetchall():
            _drop(c, r["id"])
            n += 1
    return n


# ---- routes (called by hub.py; `h` is the request handler) ----
NOSTORE = {"Cache-Control": "no-store"}


def handle_get(h, p: str, q: dict) -> None:
    key = h.headers.get("X-Stop-Key") or ""
    try:
        if p == "/api/stops/list":
            return h._json(listing(key))
        if p == "/api/stops/time":
            return h._json({"ms": int(time.time() * 1000), "server_key": public_key()})
        m = re.match(r"^/api/stops/log/([a-z2-7]{26})$", p)
        if m:
            return h._json(log(m[1], key))
        m = re.match(r"^/api/stops/piece/([a-z2-7]{26})/(\d{1,6})$", p)
        if m:
            return h._send(200, piece(m[1], m[2], key).read_bytes(), "application/octet-stream", NOSTORE)
        if p == "/api/encounters":
            return h._json(posts(before=float((q.get("before") or ["0"])[0] or 0)))
        m = re.match(r"^/api/encounters/state/([a-z2-7]{12})$", p)
        if m:
            return h._json(post_state(m[1], key))
        m = re.match(r"^/encounters/v/([a-z2-7]{12})\.(mp4|webm)$", p)
        if m:
            f, mime = post_file(m[1], key)
            return send_range(h, f, mime, (q.get("dl") or ["0"])[0] == "1")
        return h._err(404, "not found")
    except Refused as e:
        return h._err(e.code, e.why)
    except ValueError:
        return h._err(400, "bad request")


def handle_post(h, p: str, q: dict, rate_ok) -> None:
    key = h.headers.get("X-Stop-Key") or ""
    one = lambda k: (q.get(k) or [""])[0]                       # noqa: E731
    try:
        if p == "/api/stops/piece":
            may_write(one("e"), key)
            m = json.loads(base64.urlsafe_b64decode(one("m") + "=" * (-len(one("m")) % 4)))
            blob = h._raw_body(MAX_CHUNK, 25.0)
            return h._json(add(one("e"), key, m, blob or b""))
        if p == "/api/encounters/part":
            post_may_write(one("p"), key)
            blob = h._raw_body(MAX_CHUNK, 25.0)
            if not blob:
                raise Refused(422, "the piece arrived damaged, send it again")
            return h._json(post_part(one("p"), key, int(one("at") or 0), blob))
        b = h._body()
        if not isinstance(b, dict):
            raise Refused(400, "bad request")
        if p == "/api/stops/new":
            if not rate_ok(p, h.client_address[0]):
                raise Refused(429, "too many new recordings right now; yours stays on the phone and retries")
            return h._json(create(b))
        if p == "/api/stops/close":
            return h._json(close(b, key))
        if p == "/api/stops/delete":
            return h._json(delete(b, key))
        if p == "/api/encounters/new":
            if not rate_ok(p, h.client_address[0]):
                raise Refused(429, "too many posts right now, please try again in an hour")
            return h._json(post_new(b))
        if p == "/api/encounters/remove":
            return h._json(post_remove(b))
        if p == "/api/encounters/report":
            if not rate_ok(p, h.client_address[0]):
                raise Refused(429, "too many reports right now, please try again in an hour")
            return h._json(report(b))
        return h._err(404, "not found")
    except Refused as e:
        return h._err(e.code, e.why)
    except (ValueError, TypeError, KeyError, AttributeError):
        return h._err(400, "bad request")


def send_range(h, f: Path, mime: str, download: bool) -> None:
    """A posted video, in pieces. Safari will not play a video without Range answers."""
    size = f.stat().st_size
    a, z, code = 0, size - 1, 200
    m = re.match(r"^bytes=(\d*)-(\d*)$", h.headers.get("Range") or "")
    if m and (m[1] or m[2]):
        a = int(m[1]) if m[1] else max(0, size - int(m[2]))
        z = min(size - 1, int(m[2])) if m[1] and m[2] else size - 1
        if a > z:
            return h._send(416, b"", "text/plain", {"Content-Range": f"bytes */{size}"})
        code = 206
    h._status = code
    h.send_response(code)
    h.send_header("Content-Type", mime)
    h.send_header("Content-Length", str(z - a + 1))
    h.send_header("Accept-Ranges", "bytes")
    if code == 206:
        h.send_header("Content-Range", f"bytes {a}-{z}/{size}")
    if download:
        h.send_header("Content-Disposition", f'attachment; filename="police-encounter-{f.name}"')
    h.send_header("Cache-Control", "no-store")      # a takedown must take effect at once
    h.send_header("X-Content-Type-Options", "nosniff")
    h.send_header("Referrer-Policy", "no-referrer")
    h.end_headers()
    if getattr(h, "_head_only", False):
        return
    try:
        with open(f, "rb") as i:
            i.seek(a)
            left = z - a + 1
            while left > 0:
                b = i.read(min(1 << 18, left))
                if not b:
                    break
                h.wfile.write(b)
                left -= len(b)
    except (BrokenPipeError, ConnectionResetError, OSError):
        pass


# ---- operator, at home, over ssh (tools/encounters_review.py) ----
def admin(cmd: str, pid: str = "") -> dict:
    with _LOCK, _db() as c:
        if cmd == "pending":
            cols = "id,state,created,title,place,at,dur,mime,size,sha,timeline,orig_n"
            return {"pending": [dict(r) for r in c.execute(
                        f"SELECT {cols} FROM posts WHERE state='pending' ORDER BY created")],
                    "reports": [dict(r) for r in c.execute(
                        "SELECT r.pid,r.reason,r.note,r.ts,p.title FROM reports r JOIN posts p ON p.id=r.pid "
                        "WHERE p.state='public' ORDER BY r.ts DESC LIMIT 200")],
                    "sealed": dict(c.execute("SELECT COUNT(*) n, COALESCE(SUM(bytes),0) bytes FROM events").fetchone()),
                    "dir": str(POSTS)}
        r = c.execute("SELECT state FROM posts WHERE id=?", (pid,)).fetchone() if PID.match(pid) else None
        if r is None:
            return {"error": "no such post"}
        if cmd == "approve" and r["state"] == "pending":
            c.execute("UPDATE posts SET state='public', shown=? WHERE id=?", (time.time(), pid))
        elif cmd in ("refuse", "takedown") and r["state"] in ("pending", "public"):
            _drop(c, pid)
        else:
            return {"error": f"cannot {cmd} a post that is {r['state']}"}
        return {"ok": True, "id": pid, "did": cmd}


if __name__ == "__main__":
    print(json.dumps(admin(sys.argv[1] if len(sys.argv) > 1 else "pending", *sys.argv[2:3]), indent=1))
