"""Phase 2: score the public mirror's phone crops on the home node, then publish.

A public phone contributor's crop lands on the mirror, which cannot tell a
patrol car from a minivan - it has no GPU. The mirror parks the crop, already
destroyed below plate legibility, in its inbox (mirror.quarantine_write). This
runs on the HOME node, where CLIP lives:

    pull the mirror's inbox  ->  CLIP on each crop
      clearly MARKED law enforcement  ->  publish on the public map
      anything else                   ->  discard
    delete every pulled crop from the mirror either way

WHY MARKED-ONLY, AND NOT THE TRAINED HEAD.
⚠️ WRITTEN WHEN THE HEAD ANSWERED IS-IT-GOVERNMENT. Since 2026-09-02 it is
fitted police-only (train/fit_local.POSITIVE), which removes the buses, fire
trucks, ambulances and works trucks that used to reach the pen - they were
correct answers to the wrong question. The Escalade argument below is about
UNMARKED vehicles and still stands unchanged.
The head answered is-it-government, trained on the home camera's catches. It
learned to fire on unmarked black SUVs - it scored a civilian Cadillac Escalade
0.98 and put it on the public map. Measured on the real crops: an Escalade
false-positive reached CLIP police conf 0.923, HIGHER than two genuine patrol
cars - so neither the head nor a loose CLIP threshold can separate marked from
unmarked. What does separate is the strict zero-shot gate whose prompts are all
marked-specific (light bar, door decals, emergency lights): at conf >= 0.96 and
margin >= 0.90 it sits just above every Escalade in the set and admits only
clearly-marked units (about one crop in 335 of ordinary traffic, all genuinely
marked). Low recall, high precision - correct for a pipeline that publishes with
no human in the loop. Unmarked government vehicles are simply not a target; a
photograph of a black SUV is a photograph of somebody's neighbour.

The mirror grows no HTTP surface for this: crops are pulled and the verdict is
applied over the existing SSH admin channel, so a mirror breach still yields
only the public record. Wrong calls are retracted after the fact with
tools/box_retract.py.

    # against your mirror, over ssh:
    python -m detect.box_puller --once \
      --box root@your-mirror-host --key ~/.ssh/your_key
    # against a local staging mirror's inbox (no ssh):
    python -m detect.box_puller --once --inbox /path/to/mirror/data/inbox
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import subprocess
import sys
import shutil
import tempfile
import time
from pathlib import Path

# torch from a fast disk when a copy of the SAME version is there: off the slow
# data disk it took 7-28 min to load (12-22), and nothing is scored meanwhile.
# Make one: copy site-packages/torch into this folder.
_FAST_LIBS = Path(os.environ.get("SPARROW_FAST_LIBS", "C:/sparrow_libs"))


def _use_fast_torch() -> bool:
    for d in sys.path:
        v = Path(d) / "torch" / "version.py"
        if v.is_file():
            try:
                if v.read_bytes() == (_FAST_LIBS / "torch" / "version.py").read_bytes():
                    sys.path.insert(0, str(_FAST_LIBS))
                    return True
            except OSError:
                pass
            return False
    return False


_use_fast_torch()
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import DATA                              # noqa: E402
from detect import bank as _bank                  # noqa: E402
from detect.vehicle_id import VehicleIdentifier    # noqa: E402

REMOTE_PY = "/opt/sparrowmap/.venv/bin/python"
REMOTE_PUBLISH = "/opt/sparrowmap/tools/box_publish.py"

# 🪟 NO POPUP WINDOW. On Windows every subprocess that launches a console child
# (ssh, tar, a nested python) flashes a console window unless told not to. The
# puller runs on a loop and peeks-then-pulls over ssh each cycle, so without
# this a CMD window blinks on his desktop every pass - reported as annoying, and
# rightly. CREATE_NO_WINDOW exists only on Windows; getattr keeps this a no-op
# everywhere else.
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

# 🎮 PAUSE WHILE HE PLAYS (his call, 2026-11-17). CLIP scoring took ~30% of the
# GPU while he played BeamNG and lagged his game. While his OWN game runs, the
# loop scores nothing: it checks every GAME_POLL_S and resumes only after the
# game has been closed GAME_QUIET_S (a quick restart of the game is not a gap).
# His game = the MAIN BeamNG.drive.x64.exe process (its CEF children carry
# --type=...) that is NOT a test copy; test copies run with -userpath E:/ir/...
# A command line we cannot read counts as his game: pausing wrongly costs a few
# minutes of crops, lagging him wrongly is what this exists to stop.
# On by default on purpose: run_box_puller.bat must never get longer (see the
# bat), so this cannot depend on a new flag.
GAME_EXE = "beamng.drive.x64.exe"
GAME_POLL_S = 10.0
GAME_QUIET_S = 60.0


def _is_his_game(cmdline: str | None) -> bool:
    if not cmdline:
        return True                       # unreadable: assume it is his game
    c = cmdline.replace("\\", "/").lower()
    if "--type=" in c:                    # CEF helper, not the game itself
        return False
    import re
    if re.search(r'-userpath[\s=]+"?e:/ir/', c):
        return False                      # one of our test copies
    return True


def his_game_running(procs=None) -> bool:
    """True when his own BeamNG is running. `procs` = [(name, cmdline)] for tests."""
    if procs is None:
        try:
            import psutil
        except ImportError:
            return False
        procs = []
        for p in psutil.process_iter(["name"]):
            if (p.info.get("name") or "").lower() != GAME_EXE:
                continue
            try:
                procs.append((GAME_EXE, " ".join(p.cmdline())))
            except (psutil.NoSuchProcess, psutil.ZombieProcess):
                continue
            except psutil.AccessDenied:
                procs.append((GAME_EXE, None))
    return any((n or "").lower() == GAME_EXE and _is_his_game(c) for n, c in procs)


class _GameGate:
    """Cached his_game_running(), re-read at most every GAME_POLL_S seconds, so the
    per-crop check inside a 1200-crop chunk costs nothing."""

    def __init__(self, probe=his_game_running, clock=time.monotonic):
        self.probe, self.clock = probe, clock
        self._at, self._val = None, False

    def running(self) -> bool:
        now = self.clock()
        if self._at is None or now - self._at >= GAME_POLL_S:
            self._at, self._val = now, bool(self.probe())
        return self._val


_game = _GameGate()


def wait_while_game(gate=None, sleep=time.sleep, clock=time.monotonic) -> float:
    """Block while his game runs, until it has been closed GAME_QUIET_S.
    Returns the seconds spent paused (0 when the game was not running)."""
    gate = gate or _game
    if not gate.running():
        return 0.0
    t0 = last_seen = clock()
    print(f"PAUSED: BeamNG is running, scoring stops until it has been closed "
          f"{GAME_QUIET_S:.0f}s ({time.strftime('%H:%M:%S')})", flush=True)
    while True:
        sleep(GAME_POLL_S)
        if gate.running():
            last_seen = clock()
        elif clock() - last_seen >= GAME_QUIET_S:
            break
    paused = clock() - t0
    print(f"RESUMED: game closed, paused {paused / 60:.1f} min "
          f"({time.strftime('%H:%M:%S')})", flush=True)
    return paused

# The marked-law-enforcement gate. These classes' prompts are all marked-
# specific (see vehicle_id.CLASSES); the thresholds are measured to sit above
# every unmarked false positive in the ground-truth set. Deliberately strict:
# this publishes with no human review.
# 🚨 POLICE ONLY. `gov_dot` USED TO BE HERE AND IT PUBLISHED BIN LORRIES.
#
# The zero-shot prompts behind gov_dot are "a municipal works truck with warning
# lights", "a government utility vehicle with high visibility markings", "a snow
# plow or road maintenance truck". A yellow commercial refuse truck matches every
# one of those on sight, and three of them published at 0.97-0.98 with margins
# above 0.94 - the strict gate did not help, because the model was not uncertain,
# it was confident and wrong about WHOSE truck it was.
#
# Municipal and commercial heavy vehicles are not visually separable without
# reading the door, which is exactly the judgement a person makes and a
# zero-shot prompt cannot. So gov_dot now goes to review like everything else,
# and nothing publishes unattended except a clearly-marked patrol car.
MARKED_CLASSES = {"police"}
MIN_CONF, MIN_MARGIN = 0.96, 0.90

# 🚨 A NEAR MISS GOES TO A PERSON, NOT THE BIN.
#
# The head's operating point (0.97915 since 2026-09-02) was chosen for a CLEAN
# pen, and it does that. But everything under it was discarded unseen, and the
# labelled bank says what lives just below the bar (bank_index, all-time):
#
#     0.95 - 0.979   21 police /  0 civilian
#     0.90 - 0.95    19 police /  8 other
#     0.80 - 0.90    23 police /  8 civilian
#
# So most of what the head nearly accepted WAS police, and none of it reached a
# reviewer. Found 2026-09-29 when a contributor's grey Tahoe scored head 0.877 /
# CLIP police 0.889 and was thrown away without a human ever seeing it.
#
# Measured volume: ~40 crops/day in [0.80, threshold) on 2026-08-16/17, against
# ~22/day above the bar. A few dozen extra cards a day is what the pen is for.
# They are flagged `near_miss` so the reviewer knows the model said "almost",
# and the threshold itself is NOT lowered - nothing publishes without a person.
NEAR_MISS_FLOOR = 0.80

# A FEW RANDOM CARDS, SO THE HEAD'S MISSES CAN BE COUNTED (his yes, 12-12).
# The pen only shows what the head picked, so nobody ever sees a patrol car it
# missed. Of the public-camera crops the head turned down, a few go to the pen
# anyway, picked by the sighting id's hash (never by looks). The odds are written
# with the crop, so one missed patrol car drawn at 1 in 1,000 stands for 1,000.
# Odds per score band: data/models/random_draw.json, [[lowest score, odds], ...].
# No file = no draws.
DRAW_FILE = DATA / "models" / "random_draw.json"
DRAW_LOG = DATA / "models" / "random_draws.jsonl"


def draw_p(sid: int, head_conf: float) -> float:
    """The odds this crop was drawn with, or 0 when it was not drawn."""
    try:
        bands = json.loads(DRAW_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0.0
    p = next((q for low, q in sorted(bands, reverse=True) if head_conf >= low), 0.0)
    u = int(hashlib.sha256(f"draw{sid}".encode()).hexdigest()[:12], 16) / 16 ** 12
    return float(p) if u < p else 0.0

# 🚨 THE SAME CROP WAS BEING SCORED UP TO FOUR TIMES.
#
# Measured 2026-09-03 over one run: 10,449 of 90,687 sightings were scored more
# than once, ~11% of all CLIP inference wasted. Every repeat was exactly one
# pull after the last, in contiguous blocks of sighting ids.
#
# The cause is not a failed delete and not two pullers racing (checked both: the
# box reported the discards, and of the two box_puller processes one is a venv
# launcher shim with 0.1s of CPU against the worker's 1,948s). It is
# `mirror.quarantine_write`, which names the inbox entry after the SIGHTING:
#
#     (INBOX / f"{sighting_id}.jpg").write_bytes(crop_bytes)
#
# A vehicle that stays in a traffic camera's view posts again under the same
# sighting id, so the file this cycle deleted is written back before the next
# pull tars the directory. Nothing is broken - the mirror is right to keep the
# freshest crop for a sighting - the puller was simply paying full price to
# rediscover an answer it already had.
#
# 📌 SKIP ONLY WHEN THE BYTES ARE IDENTICAL. The obvious fix - "don't score a
# sighting twice" - would be wrong: a second crop of the same vehicle can be a
# BETTER crop (closer, less motion blur, a clearer angle), and refusing to look
# at it would cost exactly the recall the head exists to provide. Hashing the
# image means a genuinely new picture is always scored and only a byte-for-byte
# repeat is answered from cache, so this cannot change any verdict.
_SEEN_MAX, _SEEN_TTL_S = 8000, 3600.0
_seen: dict[int, tuple] = {}          # sid -> (sha256, verdict, when)


def _remember(sid: int, digest: str, verdict) -> None:
    """Cache one decision, and keep the cache bounded and fresh."""
    now = time.time()
    _seen[sid] = (digest, verdict, now)
    if len(_seen) > _SEEN_MAX:
        # Drop expired first, then the oldest, so a busy hour cannot grow this
        # without limit on a machine that also holds CLIP.
        for k, v in [(k, v) for k, v in _seen.items() if now - v[2] > _SEEN_TTL_S]:
            _seen.pop(k, None)
        while len(_seen) > _SEEN_MAX:
            _seen.pop(min(_seen, key=lambda k: _seen[k][2]), None)


def _recall(sid: int, digest: str):
    """The verdict we already reached for these exact bytes, or None."""
    hit = _seen.get(sid)
    if not hit:
        return None
    seen_digest, verdict, when = hit
    if seen_digest != digest or time.time() - when > _SEEN_TTL_S:
        return None
    return verdict


# --------------------------------------------------------------------------
# Pulling: either a local staging dir, or the live box over ssh.
# --------------------------------------------------------------------------
class BoxUnreachable(RuntimeError):
    """The inbox could not be read at all.

    Deliberately distinct from "the inbox was empty". Those two states produced
    identical output and identical exit codes, so nothing automated could tell a
    broken puller from a quiet network - and the puller is the ONLY route a
    phone contributor's crop has to a human.
    """


# Runs on the box: prints the files of this cycle, contributors' crops first and
# then the oldest fleet crops up to the cap. No quotes of the ' kind in here, the
# whole program travels inside one pair of them.
_PICK = """
import json, os, sys
root, cap = sys.argv[1], int(sys.argv[2])
names = set(os.listdir(root))
first, fleet = [], []
for n in names:
    if not n.endswith(".json"):
        continue
    stem = n[:-5]
    if stem + ".jpg" not in names:
        continue
    try:
        with open(os.path.join(root, n), encoding="utf-8") as fh:
            m = json.load(fh)
        mine = bool(m.get("live") or m.get("contributor"))
    except Exception:
        mine = False
    (first if mine else fleet).append(stem)
fleet.sort(key=lambda x: (len(x), x), reverse=len(sys.argv) > 3)
if len(sys.argv) > 3:
    first = []
for stem in first + (fleet[:cap] if cap else fleet):
    print(stem + ".jpg")
    print(stem + ".json")
"""


def _remote_tar(args) -> str:
    """The command that streams this cycle's crops, not the whole inbox.

    12-22: every cycle used to unpack the WHOLE inbox to score 1,200 of it. At
    12,000 waiting crops the unpacking passed its 60 s limit, so nothing was
    scored, so the inbox only grew and no later try could succeed either.
    """
    cap = args.limit or getattr(args, "fleet_chunk", 0)
    return (f"python3 -c '{_PICK}' {args.remote} {int(cap)}"
            f"{' helper' if getattr(args, 'helper', False) else ''} 2>/dev/null | "
            f"tar -C {args.remote} --ignore-failed-read -cf - -T - 2>/dev/null || true")


def pull(args) -> tuple[Path, bool]:
    """Return (dir holding the crops, is_local).

    A remote inbox is streamed as a single tar over ssh - not scp'd file by
    file. scp -r opens a fresh round trip per file, and against a high-latency
    box a full inbox (hundreds of tiny files) blows past any timeout while
    transferring only a few hundred KB. One tar = one round trip.
    """
    if args.inbox:
        return Path(args.inbox), True
    # 🚨 "COULD NOT REACH THE BOX" AND "THE BOX HAS NOTHING" LOOKED IDENTICAL.
    #
    # The exit code was never checked and the remote command ends `|| true`, so
    # any ssh failure - host down, key rejected, network gone - returned an
    # empty directory that reads exactly like a healthy empty inbox. The puller
    # then reported success and exited 0. Meanwhile mirror._prune_inbox deletes
    # every phone contributor's crop after 12 hours, so a quiet failure here
    # destroys their contributions unread: the sighting rows still land, but the
    # crop, its scoring and its only route to review go dark.
    #
    # `|| true` stays - it is what stops an EMPTY inbox looking like an error -
    # so the ssh exit code alone cannot distinguish the two. What can: ssh
    # returns 255 for its own failures, and a reachable host with an empty
    # directory still produces a valid (tiny) tar on stdout.
    try:
        proc = subprocess.run(
            ["ssh", "-i", args.key, "-o", "ConnectTimeout=15", "-o", "BatchMode=yes",
             "-o", "StrictHostKeyChecking=accept-new", args.box,
             _remote_tar(args)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120,
            creationflags=_NO_WINDOW)
    except subprocess.TimeoutExpired:
        # 🚨 A STALLED SSH IS "COULD NOT REACH THE BOX THIS CYCLE", NOT A CRASH.
        # His uplink blips, and a hung ssh raised TimeoutExpired straight past
        # the loop's BoxUnreachable handler and KILLED the puller - which then
        # stayed dead while the box's 12h inbox TTL deleted crops unread. The
        # remote tar itself takes ~0.1s; the timeout only ever fires on the
        # link, so convert it to the recoverable error the loop already retries.
        raise BoxUnreachable(f"ssh to {args.box} timed out reading the inbox")
    if proc.returncode != 0 or not proc.stdout:
        err = (proc.stderr or b"").decode("utf-8", "replace").strip()[:200]
        raise BoxUnreachable(
            f"could not read the inbox from {args.box} "
            f"(ssh exit {proc.returncode}): {err or 'no output'}")
    # 🐞 10-27: the temp dir is made only NOW, after the read succeeded. It used
    # to be made first, and every BoxUnreachable raised above left it behind -
    # run_once's finally never ran because pull() never returned. ~10 a day,
    # one per network blip: 1,519 orphaned box_inbox_* dirs by 10-27.
    tmp = Path(tempfile.mkdtemp(prefix="box_inbox_"))
    try:
        subprocess.run(["tar", "-C", str(tmp), "-xf", "-"],
                       input=proc.stdout, capture_output=True, timeout=180,
                       check=True, creationflags=_NO_WINDOW)
    except Exception as exc:                                  # noqa: BLE001
        shutil.rmtree(tmp, ignore_errors=True)
        # An unreadable archive is also not an empty inbox.
        raise BoxUnreachable(f"inbox transferred but could not be extracted: {exc}")
    return tmp, False


# --------------------------------------------------------------------------
# Applying the verdict: publish marked crops, discard the rest, and clear every
# processed crop from the mirror.
# --------------------------------------------------------------------------
def apply_verdict(args, publish: list[dict], review: list[dict],
                  discard: list[int], local_dir: Path, is_local: bool) -> dict:
    if not publish and not review and not discard:
        return {"ok": True, "published": 0, "reviewed": 0, "discarded": 0,
                "errors": []}
    payload = json.dumps({"publish": publish, "review": review,
                          "discard": discard})

    if is_local:
        repo = Path(local_dir).resolve().parent.parent
        proc = subprocess.run(
            [sys.executable, str(repo / "tools" / "box_publish.py")],
            input=payload, capture_output=True, text=True, timeout=120,
            cwd=str(repo), creationflags=_NO_WINDOW)
    else:
        proc = subprocess.run(
            ["ssh", "-i", args.key, "-o", "ConnectTimeout=15", "-o", "BatchMode=yes",
             "-o", "StrictHostKeyChecking=accept-new", args.box,
             REMOTE_PY + " " + REMOTE_PUBLISH],
            input=payload, capture_output=True, text=True, timeout=180,
            creationflags=_NO_WINDOW)

    out = (proc.stdout or "").strip()
    try:
        return json.loads(out.splitlines()[-1]) if out else {
            "ok": False, "error": "no output", "stderr": proc.stderr}
    except Exception:
        return {"ok": False, "error": "unparseable output", "raw": out,
                "stderr": proc.stderr}


def run_once(vid: VehicleIdentifier, args) -> dict:
    """One pull-score-verdict cycle.

    🚨 THE SCRATCH DIRECTORY HAS TO GO AT THE END, AND FOR YEARS IT DID NOT.
    `pull()` makes a fresh mkdtemp every cycle and this ran every two seconds,
    so %TEMP% held **157,487** `box_inbox_*` directories by 2026-09-03. Nothing
    failed and nothing said so - it is the quietest kind of leak, one directory
    at a time, and it costs inodes and makes every %TEMP% listing slower.

    ⚠️ ONLY WHEN IT IS OURS. `--inbox` points `pull()` at a REAL mirror inbox
    and returns is_local=True; deleting that would destroy every contributor's
    crop that had not been processed yet. The flag is the whole guard, which is
    why the cleanup is keyed off it rather than off the path looking temporary.
    """
    import cv2
    import numpy as np

    src, is_local = pull(args)
    try:
        return _run_once(vid, args, src, is_local)
    finally:
        if not is_local:
            import shutil
            shutil.rmtree(src, ignore_errors=True)


SCORE_BATCH = 24


def _bank_scored(raw: bytes, meta: dict, sid: int, clip: dict, p: float) -> bool:
    """Store one scored crop as training data; True when its sidecar was written."""
    banked = _bank.bank_remote(
        raw, meta.get("node_name") or "remote",
        {"ts": meta.get("ts"), "cls_name": meta.get("body") or "car",
         "det_conf": meta.get("det_conf")},
        extra=None if p else {"clip": clip, "sighting_id": sid})
    if not p and banked:
        return True
    sc = _bank.sidecar(banked) if banked else None
    if not (sc and sc.exists()):
        return False
    d = json.loads(sc.read_text(encoding="utf-8"))
    d["clip"] = clip
    d["sighting_id"] = sid    # so a review verdict can label it
    if p:
        d["draw_p"] = p
    sc.write_text(json.dumps(d, indent=1), encoding="utf-8")
    if p:
        with open(DRAW_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps({"sid": sid, "p": p, "head": clip["head_conf"],
                                "t": time.time(), "file": str(sc)}) + "\n")
    return True


def _score_ahead(vid, metas: list, i: int, scored: dict) -> None:
    """Score crops i..i+SCORE_BATCH in one model pass, into `scored` by path."""
    import cv2
    import numpy as np
    keys, imgs = [], []
    for jm in metas[i:i + SCORE_BATCH]:
        try:
            raw = jm.with_suffix(".jpg").read_bytes()
            if _recall(int(jm.stem), hashlib.sha256(raw).hexdigest()) is not None:
                continue
            img = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)
        except Exception:                                     # noqa: BLE001
            continue              # the main loop judges a bad crop, not this
        if img is not None:
            keys.append(jm)
            imgs.append(img)
    if imgs:
        scored.update(zip(keys, vid.classify_many(imgs)))


def _run_once(vid: VehicleIdentifier, args, src: Path, is_local: bool) -> dict:
    """Score one pulled folder. Training copies are written by a few threads:
    D: is a slow disk and 12-22 each crop waited ~0.1 s on it, which capped the
    puller at 400 crops a minute while the graphics card sat at 22%."""
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(8) as pool:
        return _score_all(vid, args, src, is_local, pool)


def _touch(path: Path) -> None:
    try:
        path.read_bytes()
    except OSError:
        pass            # the main loop judges a bad file, not this


def _score_all(vid: VehicleIdentifier, args, src: Path, is_local: bool, pool) -> dict:
    import cv2
    import numpy as np

    # The first open of a fresh file waits ~20 ms on the virus scan, a third of
    # a cycle one by one (measured 12-22). Open them all at once here instead.
    list(pool.map(_touch, src.iterdir()))
    metas = sorted(src.glob("*.json"))

    # 🚨 A PERSON'S CROP FIRST, AND ITS VERDICT SENT BEFORE THE FLEET'S.
    # A cycle scores ~6,000-7,000 traffic-camera crops (~11 min) and only then
    # sends every verdict at once, so a driver's crop waited behind all of
    # them: 2026-10-07 his drive-mode patrol car was posted 15:31:56 and parked
    # 15:46:38, after drive mode's 12-minute "is this a cop?" window had closed
    # and after he had stopped driving - the popup never appeared. The mirror
    # marks contributor crops (mirror.quarantine_write); they are scored first
    # and their verdict is applied the moment they are done.
    #
    # 🚨 AND THE FLEET IN CHUNKS, BECAUSE "FIRST" ONLY HELPS A CROP THAT WAS
    # ALREADY PULLED. One that lands a second after the pull waits for the
    # whole fleet pass plus the next pull. Measured 2026-10-31 on the live box:
    # drive-mode crops got their verdict a median 15-35 min after posting (up
    # to 140 min on 10-30), against the page's 12-min window - his four patrol
    # cars of 10-30 22:09 UTC were parked 34 min later, the drive long over, and
    # he approved them in the pen the next day. A cycle now scores at most
    # --fleet-chunk fleet crops (the rest stay on the box for the next pull), so
    # a driver's crop waits ~2-3 min. Throughput is unchanged; the extra cost
    # is one ~0.1 s tar and one ssh per cycle.
    # Order: "live" (a mobile camera, a driver waiting on the popup), then the
    # other contributors, then the fleet.
    def _rank(jm):
        try:
            m = json.loads(jm.read_text(encoding="utf-8"))
        except Exception:
            return 2
        return 0 if m.get("live") else (1 if m.get("contributor") else 2)
    ranks = {jm: _rank(jm) for jm in metas}
    metas.sort(key=lambda jm: ranks[jm])              # stable: sid order kept
    n_contrib = sum(1 for r in ranks.values() if r < 2)
    fleet_cap = args.limit or getattr(args, "fleet_chunk", 0)
    if fleet_cap:
        metas = metas[:n_contrib + fleet_cap]
    early = None
    early_counts = (0, 0, 0)

    publish, review, discard = [], [], []
    # Crops that arrived corrupt. Counted, never destroyed - see below.
    undecodable = 0
    # Byte-identical re-arrivals answered from cache instead of from CLIP.
    repeats = 0
    game_stop = 0
    scored: dict = {}
    for i, jm in enumerate(metas):
        # 🎮 His game started mid-chunk: stop scoring now. The crops not yet
        # scored are in no list, so no verdict touches them and they stay on the
        # box for the next pull (same as the --fleet-chunk remainder).
        if _game.running():
            game_stop = len(metas) - i
            print(f"BeamNG started: stopping this chunk, {game_stop} crops left "
                  f"on the box for after the game", flush=True)
            break
        if (i == n_contrib and n_contrib and not args.dry_run
                and (publish or review or discard)):
            early = apply_verdict(args, publish, review, discard, src, is_local)
            early_counts = (len(publish), len(review), len(discard))
            print(f"contributors first: {n_contrib} scored, "
                  f"{len(review)} to review, verdict sent", flush=True)
            publish, review, discard = [], [], []
        stem = jm.stem
        jpg_path = jm.with_suffix(".jpg")
        if not jpg_path.exists():
            continue
        try:
            meta = json.loads(jm.read_text(encoding="utf-8"))
        except Exception:
            continue
        try:
            sid = int(meta.get("sighting_id") or stem)
        except (TypeError, ValueError):
            continue

        # Answer a byte-identical re-arrival from cache. The verdict still has
        # to be RE-SENT, not merely skipped: the whole reason this crop is here
        # again is that the box has a fresh copy of the file, and only a verdict
        # clears it. Skipping silently would leave it to be re-pulled forever.
        raw = jpg_path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        cached = _recall(sid, digest)
        if cached is not None:
            if cached == "discard":
                discard.append(sid)
            else:
                review.append(cached)
            repeats += 1
            continue

        img = cv2.imdecode(np.frombuffer(raw, np.uint8),
                           cv2.IMREAD_COLOR)
        if img is None:
            # ⚠️ DO NOT DISCARD. `discard` is permanent - box_publish.reject_one
            # unlinks the crop on the box - so a truncated transfer would
            # destroy a perfectly good contribution and report it as "the head
            # said ordinary". Leaving it alone costs one re-pull next cycle;
            # discarding costs the contribution and the evidence that anything
            # went wrong.
            undecodable += 1
            continue

        if jm not in scored and hasattr(vid, "classify_many"):
            _score_ahead(vid, metas, i, scored)
        r = scored.pop(jm, None) or vid.classify(img)
        call = VehicleIdentifier.gov_call(r)
        head_pos = call.get("source") == "head" and call.get("gov")
        hc = call["conf"] if call.get("source") == "head" else None
        # 🚨 NOTHING AUTO-PUBLISHES WITHOUT THE TRAINED HEAD AGREEING (his call).
        # `marked` used to be CLIP alone: argmax in MARKED_CLASSES over a
        # confidence and margin bar. That published a stranger's vehicle to the
        # public tier on a zero-shot guess, with no human and no head - and
        # CLIP's argmax alone calls a large fraction of ordinary traffic police.
        #
        # Now the head must have RULED and ruled positive. If the head did not
        # speak at all, this does not fall back to publishing: it declines, and
        # the crop goes to a human instead. "No opinion" is not consent to
        # publish. That is the whole difference between a queue that wastes a
        # reviewer's time and a map that names an innocent driver.
        clip_marked = (r["vclass"] in MARKED_CLASSES
                       and r["conf"] >= MIN_CONF and r["margin"] >= MIN_MARGIN)
        marked = bool(clip_marked and head_pos)

        # 🚨 WHEN THE HEAD HAS RULED, THE HEAD DECIDES.
        # This was `r["vclass"] in MARKED_CLASSES or head_pos`, and the `or`
        # let CLIP's bare argmax overrule a head REJECTION. The head still ran,
        # its number was still written into the `why` string a human reads -
        # it just was not allowed to say no. 477 of the 485 items sitting in the
        # live review pen came in that way, from one browser contributor, with
        # CLIP at ~0.50 and the head at ~0.00: the queue filled with cars the
        # model had already dismissed, which reads to a human as the classifier
        # calling civilians police.
        #
        # CLIP's argmax alone calls a large fraction of ordinary traffic police;
        # rejecting those is the entire job the trained head exists to do. So
        # honour it whenever it spoke, and fall back to the zero-shot gate only
        # when it did not. Same rule hub's own review queue already applies.
        #
        # Nothing is lost by declining: every pulled crop is banked as training
        # data above, BEFORE this decision, and the ones a head rejects are the
        # hard negatives that improve it most.
        near_miss = False
        if call.get("source") == "head":
            candidate = bool(head_pos)
            if not candidate and hc is not None and hc >= NEAR_MISS_FLOOR:
                candidate = near_miss = True
        else:
            candidate = r["vclass"] in MARKED_CLASSES

        # Store EVERY pulled crop as training data for the head. It is already
        # plate-illegible (sub-resolution), and banking it with the CLIP/head
        # features it was scored on is how the model gets better the longer the
        # network runs - especially the ones a human later calls civilian, which
        # are the hard negatives (the black-SUV false positives) it needs most.
        # Unlabelled here; a review verdict or a labelling pass sets the label.
        drawn = 0.0
        try:
            clip = {"vclass": r["vclass"], "conf": r["conf"],
                    "margin": r["margin"], "scores": r["scores"],
                    "head_conf": hc, "head_gov": bool(head_pos)}
            p = (draw_p(sid, hc) if hc is not None and ranks[jm] == 2
                 and not (marked or candidate or args.dry_run) else 0.0)
            if p:                 # a random check needs its sidecar first
                if _bank_scored(raw, meta, sid, clip, p):
                    drawn = p
            else:
                pool.submit(_bank_scored, raw, meta, sid, clip, 0.0)
        except Exception:
            pass          # banking is a bonus; never fail the pull for it

        # 🚨 NOTHING REACHES THE PUBLIC MAP WITHOUT A PERSON (his call, under
        # press scrutiny). `marked` used to auto-publish a contributor's crop
        # the moment CLIP called it clearly-marked and the head agreed. Two
        # models agreeing is a strong signal and it is still not a human, and
        # the project's public position is that a person decides.
        #
        # So `marked` no longer publishes; it raises the crop to the FRONT of
        # the review queue as a strong candidate. The whole difference is who
        # presses the button, and the delay is one review click.
        #
        # Kept as a separate flag rather than folded into `candidate` because
        # the reviewer should be able to see which ones both models liked.
        if marked or candidate or drawn:
            vclass = "police" if r["vclass"] == "police" else "gov"
            review.append({
                "id": sid, "vclass": vclass, "head_conf": hc,
                # Carry the operating point the score was judged against, so a
                # pen item is self-describing. The public box cannot load the
                # head at all (no numpy there), so it can never work this out
                # for itself - and a threshold it has to guess is a threshold
                # that drifts away from the model that set it.
                "head_threshold": call.get("threshold")
                if call.get("source") == "head" else None,
                "node_name": meta.get("node_name"),
                # Surfaced so the reviewer can see at a glance which candidates
                # both CLIP and the head called clearly-marked - the ones that
                # used to publish themselves.
                "strong": bool(marked),
                # Below the head's bar but above NEAR_MISS_FLOOR. review_api
                # shows it in the normal queue instead of the rejected pile.
                "near_miss": near_miss,
                # A random check, not a suspect: the card says so.
                "draw": bool(drawn),
                # 🚨 CARRY THE CROP TO THE PEN. The box moves its own inbox
                # copy into the review pen - but mirror._prune_inbox deletes
                # inbox crops after 12h, so if this puller was delayed (a
                # backlog, an outage) the box copy is already gone when the
                # verdict lands, and box_publish.review_one would park a
                # crop-less card the reviewer can never see. Sending the
                # sub-resolution, plate-less crop we just scored makes the pen
                # image independent of whether the box copy survived the wait.
                "crop_b64": base64.b64encode(jpg_path.read_bytes()).decode("ascii"),
                "why": (f"contributor ({meta.get('node_name') or 'a phone'}); "
                        + ("clearly-marked " if marked else "")
                        + f"{r['vclass']} conf {r['conf']:.2f}"
                        + (f", head {hc:.2f}" if hc is not None else "")
                        + (" (near miss, under the bar)" if near_miss else "")
                        + (" (random check, the model said no)" if drawn else "")
                        + " - needs a human")})
            tag = ("  -> REVIEW (strong)" if marked
                   else "  -> REVIEW (near miss)" if near_miss
                   else "  -> REVIEW (random check)" if drawn else "  -> REVIEW")
            _remember(sid, digest, review[-1])
        else:
            discard.append(sid)
            tag = ""
            _remember(sid, digest, "discard")

        print(f"  #{sid}: {r['vclass']} conf={r['conf']:.2f} "
              f"margin={r['margin']:.2f}"
              f"{f' head={hc:.2f}' if hc is not None else ''}{tag}"
              f"{'  (dry)' if args.dry_run else ''}")

    if args.dry_run:
        return {"pulled": len(metas), "marked": len(publish),
                "review": len(review), "discarded": len(discard),
                "undecodable": undecodable, "repeats": repeats, "dry": True}

    res = apply_verdict(args, publish, review, discard, src, is_local)
    if early and isinstance(res, dict) and isinstance(early, dict):
        # One summary line per cycle, as before: fold the early batch in.
        res = dict(res)
        for k in ("published", "reviewed", "discarded"):
            res[k] = (res.get(k) or 0) + (early.get(k) or 0)
        res["errors"] = (res.get("errors") or []) + (early.get("errors") or [])
    return {"pulled": len(metas), "marked": len(publish) + early_counts[0],
            "review": len(review) + early_counts[1],
            "discarded": len(discard) + early_counts[2],
            "undecodable": undecodable, "repeats": repeats, "box": res}


def new_code() -> bool:
    """True once a newer COMMITTED copy of our own code is on disk.

    This loop runs elevated under its task, so a deploy can neither see nor
    restart it: one copy ran week-old code on 12-21. It now leaves by itself
    between two pulls and the 5-minute watchdog starts it on the new code.
    Uncommitted or minutes-old edits are never picked up."""
    root = Path(__file__).resolve().parent.parent
    mine = ["detect/box_puller.py", "detect/vehicle_id.py", "detect/head.py"]
    try:
        newest = max((root / f).stat().st_mtime for f in mine)
        if newest <= _BORN or time.time() - newest < 120:
            return False
        return subprocess.run(["git", "diff", "--quiet", "HEAD", "--", *mine],
                              cwd=root, timeout=60,
                              creationflags=_NO_WINDOW).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


_BORN = time.time()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--box", default=None,
                    help="ssh target of the public mirror, e.g. root@your-host "
                         "(required unless --inbox is given)")
    ap.add_argument("--key", default=None,
                    help="ssh identity file for the box (e.g. ~/.ssh/id_ed25519)")
    ap.add_argument("--remote", default="/opt/sparrowmap/data/inbox",
                    help="the mirror's inbox path on the box")
    ap.add_argument("--inbox", default=None,
                    help="read a LOCAL inbox dir instead of ssh (staging)")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--interval", type=float, default=0.0)
    ap.add_argument("--idle-max", type=float, default=15.0,
                    help="when the inbox has been empty, back off the poll up to "
                         "this many seconds (snaps back to --interval the instant "
                         "a crop arrives). Cuts idle ssh churn; a live drive is "
                         "untouched. Set equal to --interval to disable.")
    ap.add_argument("--limit", type=int, default=0,
                    help="process at most N fleet crops this run, after every "
                         "contributor crop (0 = --fleet-chunk)")
    ap.add_argument("--fleet-chunk", type=int, default=1200,
                    help="fleet crops scored per cycle (~2 min); the rest wait "
                         "for the next pull so a driver's crop is never stuck "
                         "behind a whole fleet pass. 0 = all")
    ap.add_argument("--helper", action="store_true",
                    help="a second copy beside the main one while a backlog drains: "
                         "newest fleet crops only, so the two never score the same crop")
    ap.add_argument("--log", metavar="PATH",
                    help="write to this file, rotated by size (rotlog.py), instead of "
                         "stdout. A shell redirect grew box_puller.log to 1.4 GB.")
    ap.add_argument("--dry-run", action="store_true",
                    help="score and print, but neither publish nor delete")
    ap.add_argument("--singleton", action="store_true",
                    help="exit quietly if another copy is already running, so a "
                         "scheduled task can double as a supervisor")
    args = ap.parse_args()
    if args.log:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from rotlog import redirect
        redirect(args.log)

    # 🚨 THE LOCK IS WHAT LETS THE 5-MINUTE TASK BECOME A WATCHDOG.
    #
    # This used to run as `--once` every 5 minutes, which meant a drive-mode
    # crop waited up to 5 minutes plus a 17.5s cold start before anyone could
    # be told it was a patrol car - and 12.6s of that 17.5 was loading CLIP and
    # the head, paid again on every single run for a job that mostly finds an
    # empty inbox. As a long-running loop the model is loaded once and a cycle
    # costs seconds.
    #
    # A loop needs supervising, though, and the Task Scheduler entry that used
    # to DO the work is already a perfectly good supervisor: keep it firing
    # every 5 minutes, and let the second copy exit here on a held port. If the
    # loop is alive nothing happens; if it died, the next tick restarts it. No
    # new moving parts, and the failure mode is "back within 5 minutes" rather
    # than "off until somebody notices".
    #
    # AN OS FILE LOCK, NOT A PORT, AND NOT A PIDFILE.
    #
    # 🚨 A PORT WAS THE FIRST ATTEMPT AND IT FAILED ON THE FIRST REAL TEST.
    # 8799 was already held by youtube_stream.py on this machine, so the loop
    # bound nothing and took its own "someone else is running" branch: silently
    # dead, which is worse than the 5-minute cold start it replaced. A port
    # cannot tell "another copy of me" from "an unrelated program", and the
    # quiet exit that makes a supervisor tick cheap is exactly what makes that
    # collision invisible.
    #
    # A pidfile is worse still: it survives a crash and then lies about what is
    # running. An advisory lock on a file this program owns has the property
    # that actually matters - the OS drops it the instant the process dies,
    # whatever killed it - and the file cannot be claimed by anything else.
    _lock = None
    if args.singleton:
        from core import DATA
        DATA.mkdir(parents=True, exist_ok=True)
        _lock = open(DATA / "box_puller.lock", "a+b")
        # 🚨 SEEK FIRST. msvcrt.locking() locks a byte range starting at the
        # CURRENT FILE POSITION, and this file is opened in append mode, where
        # the position is the end of the file. Two copies that disagree about
        # where the end is - or a file that has grown between them - lock two
        # DIFFERENT bytes and both believe they are alone.
        #
        # On 2026-09-02 two copies had been running side by side since 25
        # August, one under D:\LLM\.venv and one under the system Python312,
        # both passing --singleton. Both held a head from the 18th, so a
        # retrained classifier changed nothing about what reached the queue.
        # Byte 0 is the only position both copies can agree on without having
        # to agree on anything else.
        _lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(_lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(_lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            # Not an error and must not look like one: this is the supervisor
            # tick finding a healthy loop, which is the normal case. Exit 0 and
            # say nothing that would fill a log with noise every five minutes.
            return
    if not args.inbox and not (args.box and args.key):
        ap.error("give --inbox <dir> for a local mirror, or both --box and --key "
                 "to pull over ssh")

    # Lean: this reloads a ~600MB CLIP per run and fires every few minutes, but
    # the inbox is empty on most runs. Peek first over a cheap ssh, and skip
    # loading the model when there is nothing to score.
    if args.once and not args.inbox:
        try:
            cnt = subprocess.run(
                ["ssh", "-i", args.key, "-o", "ConnectTimeout=15",
                 "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new",
                 args.box, f"ls {args.remote}/*.json 2>/dev/null | wc -l"],
                capture_output=True, text=True, timeout=40,
                creationflags=_NO_WINDOW).stdout.strip()
            if cnt == "0":
                print(f"inbox empty at {time.strftime('%H:%M:%S')}; nothing to do")
                return
        except Exception as exc:                              # noqa: BLE001
            print(f"inbox peek failed ({exc}); proceeding to a full run",
                  file=sys.stderr)

    # 🎮 Not even the model load while he plays: CLIP is ~600 MB on his card.
    if args.once or not args.interval:
        if _game.running():
            print("BeamNG is running; skipping this one-shot run", flush=True)
            return
    else:
        wait_while_game()
    print(f"marked-law-enforcement gate: classes {sorted(MARKED_CLASSES)}, "
          f"conf >= {MIN_CONF}, margin >= {MIN_MARGIN}")
    print("loading CLIP...")
    vid = VehicleIdentifier()

    def report(s: dict) -> None:
        box = s.get("box") or {}
        extra = ""
        if not s.get("dry") and box:
            extra = (f"; box published {box.get('published', '?')}, "
                     f"queued {box.get('reviewed', '?')} for review, "
                     f"discarded {box.get('discarded', '?')}"
                     + (f", ERRORS {box['errors']}" if box.get("errors") else ""))
        if s.get("repeats"):
            # Not a fault - see _SEEN_MAX. A number that stays near the pull
            # size means the mirror is re-quarantining almost everything, which
            # would be worth looking at; a modest fraction is just vehicles
            # staying in frame across two cycles.
            extra += f", {s['repeats']} identical re-arrivals answered from cache"
        if s.get("undecodable"):
            # Corrupt crops are left on the box to be re-pulled, so a number
            # that keeps growing means the transfer is damaging them.
            extra += f", {s['undecodable']} UNDECODABLE (left on the box)"
        print(f"pulled {s['pulled']}, {s['marked']} publish, "
              f"{s.get('review', 0)} review, "
              f"{s['discarded']} discarded{' (dry run)' if s.get('dry') else ''}"
              f"{extra} at {time.strftime('%H:%M:%S')}")

    # 🚨 AN UNREACHABLE BOX MUST BE LOUD AND MUST NOT EXIT 0.
    # Both modes used to swallow it: a failed pull returned an empty directory,
    # got reported as "pulled 0", and exited 0. Nothing supervising this - cron,
    # a task scheduler, a human reading a log - could tell a dead puller from a
    # quiet night, while the box's 12h inbox TTL quietly deleted the crops it
    # was failing to collect.
    if args.interval and not args.once:
        print(f"polling the box every {args.interval:.0f}s "
              f"(backing off to {args.idle_max:.0f}s when idle); Ctrl-C to stop")
        fails = 0
        idle = 0
        while True:
            wait_while_game()
            try:
                result = run_once(vid, args)
                report(result)
                fails = 0
                # An empty pull means nobody is contributing right now. A crop
                # resets this to 0 immediately, so a live drive always polls at
                # the fast rate - only genuine quiet stretches slow down.
                idle = 0 if result.get("pulled") else idle + 1
            except BoxUnreachable as exc:
                fails += 1
                idle = 0                      # a failure is not a quiet inbox
                print(f"BOX UNREACHABLE ({fails} in a row): {exc}",
                      file=sys.stderr)
                # A blip is not an outage; a run of them is. Keep polling either
                # way - stopping would guarantee the backlog is never collected.
                if fails == 3:
                    print("  the inbox has now been unreadable three times "
                          "running. Crops on the box expire after 12 hours, so "
                          "contributions are being lost while this persists.",
                          file=sys.stderr)
            # 🔌 ADAPTIVE BACKOFF, because SSH multiplexing is impossible here:
            # both ssh clients on Windows (MSYS Cygwin sockets, native named
            # pipes) refuse ControlMaster, so every cycle is a fresh connection.
            # Polling an empty inbox every 2s opened ~10 ssh/min around the
            # clock. Instead, double the wait each consecutive empty cycle up to
            # --idle-max, and snap back to the fast rate the instant a crop
            # lands. Idle connections drop several-fold; a live drive is
            # untouched (its first crop waits at most --idle-max, then fast).
            if args.singleton and new_code():
                print("newer code is committed; leaving so the watchdog starts it",
                      flush=True)
                return
            wait = min(args.idle_max, args.interval * (2 ** min(idle, 6)))
            time.sleep(wait)
    else:
        try:
            report(run_once(vid, args))
        except BoxUnreachable as exc:
            print(f"BOX UNREACHABLE: {exc}", file=sys.stderr)
            raise SystemExit(4)


if __name__ == "__main__":
    main()
