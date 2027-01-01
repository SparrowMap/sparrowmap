"""Stop Recorder for fixed cameras with their own video stream (RTSP, or a public camera's HLS).

    python tools/encounter_watch.py setup            write an empty private settings file, say where it is
    python tools/encounter_watch.py run              keep the rolling video and save confirmed police visits
    python tools/encounter_watch.py status

For every camera that is switched ON it keeps the last hours of video on THIS computer, without re-encoding.
It asks the map which of this camera's own sightings are confirmed police (never a raw guess). For those it
seals the minute before, the visit and two minutes after: the same hash chain, signatures, encryption and server
receipts as the phone recorder, so a saved visit opens on /stop and its packet checks the same way. Everything
else is overwritten when it is older than `hours` and never leaves this computer.

Sound is off unless the camera's own "sound" is true: recording people talking without their knowledge is against
the law in many places. Settings hold stream passwords, camera tokens and the recovery code: private, never in the
repo, never printed."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

CFG = Path(os.environ.get("SPARROW_ENCOUNTER_CFG") or Path.home() / ".sparrow-encounters" / "settings.json")
SEG, BEFORE, AFTER, PORT = 15, 60, 120, 8291
B32 = "abcdefghijklmnopqrstuvwxyz234567"
FLAGS = (0x08000000 | 0x00004000) if os.name == "nt" else 0          # no window, below normal priority
SAMPLE = {"hub": "https://map.sparrowmap.com", "code": "", "dir": "", "hours": 12, "max_gb": 40,
          "cams": [{"name": "Front door", "on": False, "sound": False, "url": "rtsp://...", "node_id": "", "token": ""}]}


def say(*a):
    print(time.strftime("%m-%d %H:%M:%S"), *a, flush=True)


def sha(b):
    return hashlib.sha256(b if isinstance(b, bytes) else b.encode()).hexdigest()


def b32(raw):
    return base64.b32encode(raw).decode().lower().rstrip("=")


def call(hub, path, data, head=None, tries=1):
    """POST to the map. bytes go as they are, anything else as JSON."""
    raw = isinstance(data, bytes)
    h = {"Content-Type": "application/octet-stream" if raw else "application/json", "User-Agent": "sparrow-encounter-watch", **(head or {})}
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(hub + path, data if raw else json.dumps(data).encode(), h), timeout=60) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code < 500 or i == tries - 1:
                raise
        except OSError:
            if i == tries - 1:
                raise
        time.sleep(2 * (i + 1))


class Seal:
    """One sealed recording. Written to disk first, sent afterwards, sent again until the map has all of it."""

    def __init__(self, folder: Path, code: bytes):
        from cryptography.hazmat.primitives import hashes, serialization as s
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF
        self.dir, self.s, self.ec, self.h = folder, s, ec, hashes
        self.derive = lambda info: HKDF(hashes.SHA256(), 32, b"sparrow-stop-1", info.encode()).derive(code)
        kf = folder.parent / "device_key.pem"                      # this computer's own signing key
        if not kf.exists():
            kf.parent.mkdir(parents=True, exist_ok=True)
            k = ec.generate_private_key(ec.SECP256R1())
            with os.fdopen(os.open(kf, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as o:
                o.write(k.private_bytes(s.Encoding.PEM, s.PrivateFormat.PKCS8, s.NoEncryption()))
        self.key = s.load_pem_private_key(kf.read_bytes(), None)
        self.eid, self.links, self.head = folder.name, [], "0" * 64
        if (folder / "links.json").exists():
            self.links = json.loads((folder / "links.json").read_text())
            self.head = self.links[-1]["head"] if self.links else self.head

    def _enc(self, aad, plain):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        iv = secrets.token_bytes(12)
        return iv + AESGCM(self.derive("enc|" + self.eid)).encrypt(iv, plain, aad.encode())

    def add(self, track, t0, t1, plain):
        from cryptography.hazmat.primitives.asymmetric import utils
        plain = plain if isinstance(plain, bytes) else plain.encode()
        seq = len(self.links)
        ct = self._enc(f"{self.eid}|{seq}|{track}", plain)
        m = {"seq": seq, "track": track, "t0": int(t0), "t1": int(t1), "sha": sha(plain), "csha": sha(ct), "size": len(ct), "prev": self.head}
        text = "|".join(str(x) for x in ("sparrow-stop-1", self.eid, seq, track, m["t0"], m["t1"], m["sha"], m["csha"], m["size"], m["prev"]))
        r, s = utils.decode_dss_signature(self.key.sign(text.encode(), self.ec.ECDSA(self.h.SHA256())))
        m["sig"] = base64.b64encode(r.to_bytes(32, "big") + s.to_bytes(32, "big")).decode()
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / f"{seq}.bin").write_bytes(ct)
        self.head = m["head"] = sha(text)
        self.links.append(m)

    def mark(self, t, kind, **x):
        self.add("marks", t, t, json.dumps({"t": int(t), "type": kind, **x}) + "\n")

    def finish(self):
        """Only a folder with links.json is complete; a crash before this leaves one that is thrown away."""
        t = self.dir / "links.tmp"
        t.write_text(json.dumps(self.links))
        os.replace(t, self.dir / "links.json")

    def send(self, hub, title):
        w, rd = self.derive("write|" + self.eid).hex(), self.derive("read|" + self.eid).hex()
        pub = base64.b64encode(self.key.public_key().public_bytes(self.s.Encoding.DER, self.s.PublicFormat.SubjectPublicKeyInfo)).decode()
        n = call(hub, "/api/stops/new", {"id": self.eid, "owner": sha(self.derive("owner").hex()), "wkey": sha(w), "rkey": sha(rd), "pub": pub}, tries=3)["n"]
        for m in self.links[n:]:
            head = {k: m[k] for k in ("seq", "track", "t0", "t1", "sha", "csha", "size", "prev", "sig")}
            q = base64.urlsafe_b64encode(json.dumps(head).encode()).decode().rstrip("=")
            r = call(hub, f"/api/stops/piece?e={self.eid}&m={q}", (self.dir / f"{m['seq']}.bin").read_bytes(), {"X-Stop-Key": w}, tries=4)
            if r["head"] != m["head"]:
                raise OSError("the map answered for a different piece")
        meta = base64.b64encode(self._enc(self.eid + "|meta", json.dumps({"title": title}).encode())).decode()
        call(hub, "/api/stops/close", {"id": self.eid, "meta": meta, "closed": True}, {"X-Stop-Key": w}, tries=3)
        for f in self.dir.iterdir():                                # the map holds it now, encrypted
            f.unlink()
        self.dir.rmdir()


class Cam:
    def __init__(self, c, cfg, base):
        self.c, self.cfg, self.name = c, cfg, c.get("name") or "Camera"
        self.key = sha(c["node_id"])[:12]
        self.dir, self.out, self.state = base / "ring" / self.key, base / "sealed", base / f"{self.key}.json"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.out.mkdir(parents=True, exist_ok=True)
        self.st = json.loads(self.state.read_text()) if self.state.exists() else {"done": [], "saved": []}
        self.p, self.tried, self.dur, self.at = None, 0, {}, {}

    def record(self):
        if self.p and self.p.poll() is None:
            fs = list(self.dir.glob("*.mp4"))
            if time.time() - max([self.tried] + [f.stat().st_mtime for f in fs]) < 90:
                return
            say(self.name, "no new video for 90 s, starting again")
            self.stop()
        if time.time() - self.tried < 20:
            return
        self.tried = time.time()
        u = self.c["url"]
        pre = ["-rtsp_transport", "tcp"] if u.startswith("rtsp") else [] if "://" in u else ["-re"]
        snd = ["-map", "0:a:0?", "-c:a", "aac", "-b:a", "64k"] if self.c.get("sound") is True else ["-an"]
        self.p = subprocess.Popen(
            ["ffmpeg", "-nostdin", "-v", "error", *pre, "-i", u, "-map", "0:v:0", *snd, "-c:v", "copy", "-f", "segment", "-segment_time", str(SEG),
             "-t", "21600", "-reset_timestamps", "1", "-segment_format", "mp4", "-segment_format_options", "movflags=+frag_keyframe+empty_moov+default_base_moof",
             str(self.dir / f"{int(self.tried)}-%06d.mp4")], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=FLAGS)

    def stop(self):
        if self.p and self.p.poll() is None:
            self.p.terminate()
            try:
                self.p.wait(10)
            except subprocess.TimeoutExpired:
                self.p.kill()

    def segments(self):
        """[(start, end, file)] of finished files. A file ends when it was last written; its length says when it began."""
        fs = sorted(self.dir.glob("*.mp4"), key=lambda f: (f.stat().st_mtime, f.name))
        if self.p and self.p.poll() is None and fs:
            fs = fs[:-1]                                           # the last one is still being written
        for f in fs:
            if f.name not in self.dur:
                r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type,width,height", "-of", "json", str(f)], capture_output=True, text=True, creationflags=FLAGS)
                try:
                    j = json.loads(r.stdout)
                    v = next(s for s in j["streams"] if s["codec_type"] == "video")
                    self.dur[f.name] = (float(j["format"]["duration"]), v["width"], v["height"], any(s["codec_type"] == "audio" for s in j["streams"]))
                except (ValueError, KeyError, StopIteration):
                    self.dur[f.name] = (0, 0, 0, False)
        # Streams arrive in bursts, so a file's write time is a second or so off. Files of one ffmpeg run follow each
        # other without a gap: each starts where the last ended, unless the clock says they drifted apart.
        out, last = [], None
        for f in fs:
            d, run = self.dur[f.name][0], f.name.split("-")[0]
            if d <= 0:
                continue
            if f.name not in self.at:
                end = f.stat().st_mtime
                if last and last[0] == run and abs(last[1] + d - end) < 4:
                    end = last[1] + d
                self.at[f.name] = end
            last = (run, self.at[f.name])
            out.append((last[1] - d, last[1], f))
        return out

    def prune(self, left):
        old, fs = time.time() - self.cfg["hours"] * 3600, sorted(self.dir.glob("*.mp4"), key=lambda f: -f.stat().st_mtime)
        for i, f in enumerate(fs):
            left -= f.stat().st_size
            if i and (f.stat().st_mtime < old or left < 0):
                f.unlink(missing_ok=True)
                self.dur.pop(f.name, None)
                self.at.pop(f.name, None)

    def police(self):
        since = time.time() - self.cfg["hours"] * 3600
        r = call(self.cfg["hub"], "/api/node/parked", {"node_id": self.c["node_id"], "police_since": since}, {"Authorization": "Bearer " + self.c["token"]})
        return sorted((x["ts"], x["id"]) for x in r.get("police_at", []) if x["id"] not in self.st["done"])

    def save(self, code):
        new, now = self.police(), time.time()
        fresh = [x for x in new if not any(a <= x[0] <= b for a, b in self.st["saved"])]
        self.st["done"] = (self.st["done"] + [i for t, i in new if (t, i) not in fresh])[-2000:]
        while fresh:
            g = [fresh.pop(0)]
            while fresh and fresh[0][0] - BEFORE < g[-1][0] + AFTER:
                g.append(fresh.pop(0))
            a, b = g[0][0] - BEFORE, g[-1][0] + AFTER
            if now < b + SEG + 10:                                  # the minutes after are still being filmed
                continue
            S = [s for s in self.segments() if s[1] > a and s[0] < b]
            self.st["done"] = (self.st["done"] + [i for _, i in g])[-2000:]
            if S:
                self.seal(code, g, S)
                self.st["saved"] = (self.st["saved"] + [[a, b]])[-500:]
            else:
                say(self.name, "police confirmed, but there is no video from that time")
            self.state.write_text(json.dumps(self.st))

    def seal(self, code, g, S):
        ev = Seal(self.out / b32(secrets.token_bytes(16)), code)
        ev.mark(S[0][0] * 1000, "start", how="confirmed")
        for i, (t0, t1, f) in enumerate(S):
            raw, track = f.read_bytes(), f"fixed-{i + 1}"
            _, w, h, snd = self.dur[f.name]
            ev.mark(t0 * 1000, "part", track=track, cam="fixed", mime="video/mp4", t0=int(t0 * 1000), w=w, h=h, sha=sha(raw), sound=snd)
            for k in range(0, len(raw), 4_000_000):
                ev.add(track, t0 * 1000, t1 * 1000, raw[k:k + 4_000_000])
        ev.mark(g[0][0] * 1000, "police", id=g[0][1])
        ev.mark(g[-1][0] * 1000, "police-gone", id=g[-1][1], after=int((g[-1][0] - g[0][0]) * 1000))
        ev.mark(S[-1][1] * 1000, "end")
        ev.mark(time.time() * 1000, "sealed")
        (ev.dir / "title.txt").write_text("Police at " + self.name, encoding="utf-8")
        ev.finish()
        say(self.name, f"police confirmed: {len(S)} pieces of video sealed")


def load():
    if not CFG.exists():
        sys.exit("no settings yet: run `setup` first")
    cfg = {**SAMPLE, **json.loads(CFG.read_text(encoding="utf-8"))}
    code = base64.b32decode(cfg["code"].upper().replace(" ", "").ljust(56, "=")) if cfg["code"] else b""
    if len(code) != 32:
        sys.exit("the recovery code in the settings file is not complete (Saved stops on the phone shows it)")
    if not cfg["hub"].startswith(("https://", "http://localhost", "http://127.0.0.1")):
        sys.exit("the map address must be https")
    return cfg, code, Path(cfg["dir"] or CFG.parent / "video")


def run():
    lock = socket.socket()
    try:
        lock.bind(("127.0.0.1", int(os.environ.get("SPARROW_ENCOUNTER_PORT") or PORT)))
    except OSError:
        sys.exit("already running")
    cfg, code, base = load()
    cams = [Cam(c, cfg, base) for c in cfg["cams"] if c.get("on") is True and c.get("url") and c.get("node_id") and c.get("token")]
    if not cams:
        sys.exit("no camera is switched on in the settings file")
    for d in (base / "sealed").iterdir():                          # half a recording from a crash: the video is still in the ring
        if d.is_dir() and not (d / "links.json").exists():
            [f.unlink() for f in d.iterdir()]
            d.rmdir()
    say(f"watching {len(cams)} camera(s)")
    asked, every = 0, float(os.environ.get("SPARROW_ENCOUNTER_EVERY") or 30)
    try:
        while True:
            for c in cams:
                c.record()
            if time.time() - asked > every:
                asked = time.time()
                for c in cams:
                    try:
                        c.save(code)
                        c.prune(cfg["max_gb"] * 1e9 / len(cams))
                    except (OSError, ValueError, KeyError) as e:   # never the address: it can hold a password
                        say(c.name, "will try again:", type(e).__name__, getattr(e, "code", ""))
                for d in sorted((base / "sealed").iterdir()):
                    if (d / "links.json").exists() and (d / "title.txt").exists():
                        try:
                            Seal(d, code).send(cfg["hub"], (d / "title.txt").read_text(encoding="utf-8"))
                            say("saved visit is backed up")
                        except (OSError, ValueError, KeyError) as e:
                            say("backup waits:", type(e).__name__, getattr(e, "code", ""))
            time.sleep(2)
    except KeyboardInterrupt:
        pass
    finally:
        for c in cams:
            c.stop()


def main(a):
    if a == ["setup"]:
        if not CFG.exists():
            CFG.parent.mkdir(parents=True, exist_ok=True)
            CFG.write_text(json.dumps(SAMPLE, indent=1), encoding="utf-8")
        return print("settings:", CFG)
    if a == ["status"]:
        cfg, _, base = load()
        for c in cfg["cams"]:
            fs = list((base / "ring" / sha(c["node_id"])[:12]).glob("*.mp4"))
            print(f"{c['name']}: {'on' if c.get('on') is True else 'off'}, {len(fs)} pieces, {sum(f.stat().st_size for f in fs) / 1e9:.2f} GB")
        return print("waiting to be backed up:", sum(1 for d in (base / "sealed").glob("*") if d.is_dir()))
    if a == ["run"]:
        return run()
    sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
