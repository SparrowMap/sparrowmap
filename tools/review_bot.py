"""Run the review bot over the pen. SHADOW unless he has switched it on.

    python tools\\review_bot.py --box root@HOST --key KEY              # one shadow pass
    python tools\\review_bot.py --box ... --key ... --interval 300     # keep going
    python tools\\review_bot.py report                                 # bot vs people, from the log
    python tools\\review_bot.py status

WHAT A PASS DOES
  1. reads the pen (ids + meta) and the newest human verdicts from the box. READ ONLY.
  2. copies the crops of cards it has not seen (the sub-resolution, plate-less pen crops),
     reads them with the SAME CLIP + police head box_puller uses, and remembers their vectors.
  3. files the human verdicts in its memory (that is what the parked-repeat rule matches on).
  4. rules on each new card (detect/review_bot.judge) and logs it, decided_by="bot".
  5. LIVE MODE ONLY: sends its "not" rulings to tools/box_publish.py on the box, which hides the
     card in the pile /rv already has ("Show the rejected ones") with the reason on it. Nothing
     is deleted, nothing is published; a person can open that pile and overrule it.
  6. writes the likely police picks to data/review_bot/wall/ for the operator's wall page.
     Suggestions only: a person approves each batch there before anything reaches the map.

THE SWITCH
  data/review_bot/mode  holds one word. Missing or anything else = shadow.
      off      every pass exits at once
      shadow   rule on everything, log it, send NOTHING (the default)
      parked   send only the parked-vehicle rulings (repeat memory + look-alike groups);
               the pen model keeps running in shadow. Replayed over 11-27..12-01 these
               rules hid 34% of the junk and 0 of 634 real police.
      live     send the pen model's "not" rulings as well
               Also hides every waiting card under 10% police (AUTO_REJECT, his rule 12-23):
               logged in data/review_bot/auto_rejected.csv, undone from the Police wall.
  `parked` and `live` ALSO need --live on the command line, so neither a stray file nor a
  stray flag can turn it on alone. To switch off, write "off" (or "shadow") in that file: the
  next pass obeys. Nothing has to be deleted or restarted.

WHERE IT RUNS
  This PC, beside box_puller (it needs CLIP and the head). CPU by default: the pen is a few
  hundred cards a day, and the GPU belongs to the detector. It skips a pass while his game runs.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from pathlib import Path

os.environ.setdefault("HF_HUB_OFFLINE", "1")     # CLIP is cached; an expired HF login 401s every load

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# The same packages on the fast disk, when this PC has them (as in detect/box_puller.py): loading
# torch from the busy data disk took 17 minutes on 12-22.
_FAST_LIBS = Path(os.environ.get("SPARROW_FAST_LIBS", "C:/sparrow_libs"))
if (_FAST_LIBS / "torch").is_dir():
    sys.path.insert(1, str(_FAST_LIBS))

from detect import no_pyarrow  # noqa: E402,F401  (before anything that loads pandas: arrow.dll crash)
from core import DATA                                    # noqa: E402
from detect import memguard                              # noqa: E402
from detect import review_bot as rb                      # noqa: E402

MODE_FILE = rb.STATE / "mode"
SWEEP_DAYS = 14          # a hidden card nobody overruled in this long is cleared
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
HUMAN = {"review:confirm": "cop", "review:confirm_gov": "not",
         "review:reject": "not", "review:reversed": "not"}
# Not people. box_review = 13.8M automatic discards; bot = this program.
NOT_PEOPLE = ("box_review", "bot")


def mode() -> str:
    try:
        m = MODE_FILE.read_text(encoding="utf-8").strip().lower()
    except OSError:
        return "shadow"
    return m if m in ("off", "shadow", "parked", "live") else "shadow"


def ssh(args, remote_cmd: str, stdin: bytes = b"", timeout: int = 300) -> bytes:
    p = subprocess.run(["ssh", "-i", args.key, "-o", "ConnectTimeout=15", "-o", "BatchMode=yes",
                        args.box, remote_cmd], input=stdin, capture_output=True,
                       timeout=timeout, creationflags=_NO_WINDOW)
    if p.returncode != 0:
        raise RuntimeError(f"ssh failed ({p.returncode}): {p.stderr.decode('utf-8', 'replace')[:300]}")
    return p.stdout


def read_box(args, since: float) -> dict:
    """Pen ids + meta, and human verdicts newer than `since`. Opens the database read-only."""
    py = f"""
import sqlite3, json, glob, os
c = sqlite3.connect("file:{args.remote}/data/sparrow.db?mode=ro", uri=True, timeout=30)
v = c.execute(\"\"\"SELECT target, action, actor, ts FROM audit WHERE ts > ? AND action IN
  ('review:confirm','review:confirm_gov','review:reject','review:reversed') ORDER BY ts\"\"\",
  ({since},)).fetchall()
pen = {{}}
for f in glob.glob("{args.remote}/data/review/*.json"):
    try:
        m = json.load(open(f)); m.pop("crop_b64", None)
        pen[os.path.basename(f)[:-5]] = m
    except Exception:
        pass
ids = [int(s) for s in pen if s.isdigit()]
for k in range(0, len(ids), 800):
    part = ids[k:k + 800]
    for sid, node in c.execute("SELECT id, node_id FROM sightings WHERE id IN (%s)" % ",".join("?" * len(part)), part):
        pen[str(sid)]["node_id"] = node
print(json.dumps({{"v": v, "pen": pen}}))
"""
    out = ssh(args, "python3 -", py.encode("utf-8"))
    return json.loads(out.decode("utf-8").strip().splitlines()[-1])


def fetch_crops(args, sids: list, into: Path) -> None:
    """Copy named pen crops. A read: tar writes to stdout, nothing on the box changes."""
    for i in range(0, len(sids), 400):
        names = " ".join(f"{int(s)}.jpg" for s in sids[i:i + 400])
        raw = ssh(args, f"cd {args.remote}/data/review && tar -cf - --ignore-failed-read {names} 2>/dev/null; true")
        if raw:
            with tarfile.open(fileobj=io.BytesIO(raw)) as t:
                for m in t.getmembers():
                    if m.isfile() and m.name.endswith(".jpg") and "/" not in m.name.strip("./"):
                        (into / Path(m.name).name).write_bytes(t.extractfile(m).read())


FULLHOLD = "/dev/shm/sparrow_fullhold"     # fullhold.HOLD on every box that polls cameras


def fetch_full(args, sids: list, pen: dict, into: Path) -> bool:
    """Copy the held full-size crops (fullhold.py, up to 900 px) of named pen cards. A read.

    FOR THE OPERATOR'S OWN WALL ONLY (his rule 2026-12-25: he is the reviewer, and 200 px is too
    small to read a door). They stay on this PC and go when the card leaves the wall. Matched by
    sighting id AND node id: the beta hub numbers its own sightings. A camera box that does not
    answer costs the big pictures of this pass, never the pass. False = ask again later.
    """
    want = {f"{int(s)}_{node}.jpg": int(s) for s in sids
            if re.fullmatch(r"[A-Za-z0-9_-]+", node := str((pen.get(str(s)) or {}).get("node_id") or ""))}
    if not want:
        return True
    into.mkdir(parents=True, exist_ok=True)
    ok = True
    for host in [args.box] + list(getattr(args, "cam_box", None) or []):
        try:
            raw = ssh(argparse.Namespace(box=host, key=args.key),
                      f"cd {FULLHOLD} 2>/dev/null && tar -cf - --ignore-failed-read -T - 2>/dev/null; true",
                      "\n".join(want).encode(), timeout=90)
            if not raw:
                continue
            with tarfile.open(fileobj=io.BytesIO(raw)) as t:
                for m in t.getmembers():
                    if m.isfile() and m.name in want:
                        tmp = into / f"{want[m.name]}.tmp"
                        tmp.write_bytes(t.extractfile(m).read())
                        os.replace(tmp, into / f"{want[m.name]}.jpg")
        except (RuntimeError, OSError, tarfile.TarError, subprocess.TimeoutExpired) as exc:
            print(f"full-size crops: a camera box did not answer ({type(exc).__name__})", file=sys.stderr)
            ok = False
    return ok


CROP_FILES = DATA / "review_bot" / "crop_files.json"     # sid -> [bank file stem, sighting time]


def note_files(sids: list, folder: Path, pen: dict) -> int:
    """Remember which bank file each pen card is, for tools/sync_pen_labels.py.

    The bank names a crop by the blake2b of its bytes (detect/bank.py) and the pen holds the
    same bytes, so the name is known here for free. Without this note the nightly sync had to
    list day folders of 500k files to find a crop: 25+ minutes EACH on the busy disk (12-21).
    """
    try:
        known = json.loads(CROP_FILES.read_text(encoding="utf-8"))
    except FileNotFoundError:
        known = {}
    n = len(known)
    for sid in sids:
        f = folder / f"{sid}.jpg"
        if f.exists():
            known[str(sid)] = [hashlib.blake2b(f.read_bytes(), digest_size=8).hexdigest(),
                               float((pen.get(str(sid)) or {}).get("ts") or time.time())]
    if len(known) != n:
        tmp = CROP_FILES.with_suffix(".tmp")
        tmp.write_text(json.dumps(known), encoding="utf-8")
        os.replace(tmp, CROP_FILES)
    return len(known) - n


def acts_on(m: str, rule: str) -> bool:
    """Does mode `m` send a "not" ruling made by `rule`? parked = the repeat rule only."""
    return m == "live" or (m == "parked" and rule == "repeat")


def standing_send(row, meta: dict, m: str) -> bool:
    """A "not" ruling already in memory (made while the bot only watched, or a send that never
    landed) for a card still WAITING on the box: should this pass send it?

    Without this, switching shadow -> parked would only ever act on cards that arrive after the
    switch; the repeats it had already spotted in the pen would sit in front of people for ever.
    The box is the judge of "already hidden": its meta, not this memory.
    """
    return (m in ("parked", "live") and row is not None and row["bot"] == "not"
            and acts_on(m, row["bot_rule"] or "") and not meta.get("reported")
            and not meta.get("bot_released")
            and (meta.get("bot") or {}).get("verdict") != "not")


# His rule 12-23: "Auto reject anything under 10% for the bot". Hidden on the box like every other bot
# ruling (actor `bot`, never a person's label), logged below, and his to undo from the Police wall.
AUTO_REJECT = 0.10
AUTO_RULE = "under10"
AUTO_LOG = DATA / "review_bot" / "auto_rejected.csv"      # a file he can open: one line per card, newest last
AUTO_UNDO = DATA / "review_bot" / "auto_undo.json"        # {"batch": "..."} written by the wall's Undo button


def auto_reject(p, bot, human, meta: dict, m: str) -> bool:
    """Is this waiting card the under-10% rule's? `bot` = its ruling so far (unsure or grouped)."""
    return (m == "live" and p is not None and p < AUTO_REJECT and human is None and bot in ("unsure", "same")
            and not meta.get("reported") and not meta.get("bot_released"))


def auto_ruling(sid: int, p: float) -> dict:
    return {"sid": sid, "verdict": "not", "p": p, "rule": AUTO_RULE, "decided_by": "bot",
            "reason": f"scored {p:.1%} police, under the {AUTO_REJECT:.0%} auto-reject line"}


def auto_note(action: str, batch: str, rows: list) -> None:
    """Add lines to the log. rows = [(id, score, camera)]."""
    if not rows:
        return
    first = not AUTO_LOG.exists()
    with open(AUTO_LOG, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if first:
            w.writerow(["time", "action", "id", "score", "camera", "batch"])
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        w.writerows([now, action, i, f"{p:.4f}", cam, batch] for i, p, cam in rows)


def auto_batches() -> dict:
    """batch -> {id: (score, camera)} still standing, oldest first. An undone batch is gone."""
    out: dict = {}
    try:
        with open(AUTO_LOG, newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                if r["action"] == "rejected":
                    out.setdefault(r["batch"], {})[int(r["id"])] = (float(r["score"]), r["camera"])
                elif r["action"] == "undone":
                    out.pop(r["batch"], None)
    except FileNotFoundError:
        pass
    return out


def auto_summary() -> dict:
    b = auto_batches()
    last = next(reversed(b), None)
    return {"n": sum(map(len, b.values())), "under": AUTO_REJECT, "log": str(AUTO_LOG).replace("\\", "/"),
            "last": {"batch": last, "n": len(b[last])} if last else None}


def undo_auto(args, mem: rb.Memory, box: dict) -> int:
    """His Undo tap: give the cards of that batch back to him, and keep the bot off them."""
    try:
        batch = str(json.loads(AUTO_UNDO.read_text(encoding="utf-8"))["batch"])
    except (OSError, ValueError, KeyError, TypeError):
        return 0
    cards = auto_batches().get(batch) or {}
    send = [{"id": i, "verdict": "release"} for i in cards
            if ((box["pen"].get(str(i)) or {}).get("bot") or {}).get("verdict") == "not"]
    if send:
        res = send_box(args, {"bot": send})
        bad = {int(e["id"]) for e in res.get("errors") or [] if str(e.get("id")).isdigit()}
        if bad:
            print(f"undo: the box refused {len(bad)}: {res.get('errors')}", file=sys.stderr)
        send = [it for it in send if it["id"] not in bad]
    for it in send:
        i = it["id"]
        meta = box["pen"][str(i)]
        meta.pop("bot", None)
        meta["bot_released"] = time.time()
        mem.set_bot(i, {"p": cards[i][0], "verdict": "unsure", "rule": "", "reason": "auto-reject undone"}, "live")
    mem.commit()
    auto_note("undone", batch, [(i, *c) for i, c in cards.items()])
    AUTO_UNDO.unlink(missing_ok=True)
    return len(send)


def send_box(args, req: dict) -> dict:
    out = ssh(args, f"cd {args.remote} && sudo -u sparrow .venv/bin/python3 tools/box_publish.py",
              json.dumps(req).encode("utf-8"), timeout=180)
    return json.loads(out.decode("utf-8").strip().splitlines()[-1])


WALL = DATA / "review_bot" / "wall"     # <sid>.jpg + wall.json, read by the operator's private page
WALL_FULL = WALL / "full"      # <id>.jpg, up to 900 px; PRIVATE, only for the operator
# 0.90: of the cards people answered 12-01..12-22 the model scored this high, 2,178 were police and 68
# were not, about 1 wrong in 33. A person checks every one, so the bar buys coverage, not certainty.
WALL_BAR = 0.90


WALL_TEXT = DATA / "review_bot" / "wall_text.json"     # sid -> non-police word or "", by tools/reid/fast.py
WALL_UNREAD_S = 3600     # a new picture waits this long to be read, then shows anyway (reader down, or he is gaming)


def wall_words() -> dict:
    try:
        return json.loads(WALL_TEXT.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def wall_picks(box: dict, get, words: dict | None = None) -> list:
    """Every waiting card: likely police first (newest first), then the unsure ones, best score first.
    SUGGESTIONS ONLY.

    His words 12-22: "I have to review it tho before they post to the map or videos." So this
    writes a local list and publishes nothing; a person's answer goes through /api/rv/verdict.
    `sure` = the page starts it as "police". An unsure card starts as "not sure" and is only sent if
    he taps it (12-23: "there are 100 sightings that aren't in there yet"). A vehicle whose lettering
    says it is not police (12-23, STORM CHASER) is never `sure`, whatever it scored; `word` says why.
    Hidden cards, look-alikes filed under a lead, and public reports are left out.
    """
    def lead_waits(row, meta) -> bool:
        """Its lead card is still in front of a person. If not, nobody would ever answer this one."""
        root = (meta.get("bot") or {}).get("root") or row["rep_of"]
        lead = box["pen"].get(str(root))
        r = get(int(root)) if lead is not None else None
        return (r is not None and r["bot"] != "not"
                and (lead.get("bot") or {}).get("verdict") not in ("not", "same"))

    out = []
    for s, meta in box["pen"].items():
        row = get(int(s))
        if meta.get("owner_only"):
            # Kept for him alone: he restored it, or a driver said police where the bot had said no.
            # It was answered before, so neither that answer nor the bot's may hide it again.
            out.append({"id": int(s), "ts": meta.get("ts") or (row["ts"] if row else 0),
                        "p": round(float((row["p"] if row else None) or 0), 5), "sure": False, "word": "",
                        "held": meta["owner_only"], "camera": (row["node"] if row else meta.get("node_name")) or "",
                        "place": meta.get("place") or ""})
            continue
        if row is None or row["p"] is None or row["human"] is not None:
            continue
        if meta.get("reported") or row["bot"] == "not":
            continue
        if (meta.get("bot") or {}).get("verdict") == "not":
            continue
        grouped = (meta.get("bot") or {}).get("verdict") == "same" or (
            row["bot"] == "same" and not meta.get("bot_released"))
        if grouped and lead_waits(row, meta):
            continue
        word = (words or {}).get(s) or ""
        out.append({"id": int(s), "ts": row["ts"], "p": round(float(row["p"]), 5),
                    "sure": row["p"] >= WALL_BAR and not word, "word": word,
                    "camera": row["node"] or "", "place": meta.get("place") or ""})
    return sorted(out, key=lambda r: (not r.get("held"), not r["sure"], -(r["ts"] or 0) if r["sure"] else -r["p"]))


def wall_ready(pic: Path, words: dict) -> bool:
    """Fetched, and its lettering checked (or it has waited long enough for that)."""
    try:
        return time.time() - pic.stat().st_mtime > WALL_UNREAD_S or pic.stem in words
    except OSError:
        return False


_asked: dict = {}        # sid -> times the camera boxes were asked for its full-size crop


def picture_px(p: Path) -> int:
    """Longest side in pixels; 0 = there is no such picture."""
    try:
        from PIL import Image
        with Image.open(p) as im:
            return max(im.size)
    except (OSError, ValueError):
        return 0


FULL_SCORES = DATA / "review_bot" / "full_scores.jsonl"


def score_full(vid, model, mem, folder: Path = None, out: Path = None) -> int:
    """Note what the models say about the LARGE picture of each wall card. Notes only: no ruling
    reads this file. The models were fitted on 200px crops, and a rejected card's large picture is
    deleted, so without these notes nobody could ever measure (or fit) them on large ones.
    Join it to people's verdicts by sid."""
    import base64
    import cv2
    import numpy as np
    from detect import head
    folder, out = folder or WALL_FULL, out or FULL_SCORES
    done = set()
    if out.exists():
        for line in out.read_text(encoding="utf-8").splitlines():
            try:
                done.add(int(json.loads(line)["sid"]))
            except (ValueError, KeyError):
                continue
    n = 0
    for f in sorted(folder.glob("*.jpg")):
        if not f.stem.isdigit() or int(f.stem) in done:
            continue
        img = cv2.imdecode(np.frombuffer(f.read_bytes(), np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            continue
        r, row = vid.classify(img), mem.get(int(f.stem))
        emb = r["_embedding"]
        hc = head.score(emb, r["scores"], r["conf"], r["margin"])
        x = rb.features(emb, r["scores"], r["conf"], r["margin"], hc)
        rec = {"sid": int(f.stem), "at": time.time(), "px": max(img.shape[:2]), "head": hc, "p": model.p(x),
               "head_200": row["head"] if row else None, "p_200": row["p"] if row else None,
               "x": base64.b64encode(np.asarray(x, dtype=np.float16).tobytes()).decode()}
        with out.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")
        n += 1
    return n


def write_wall(args, mem: rb.Memory, box: dict) -> int:
    """Keep the wall's list and pictures on this PC in step with the pen."""
    words = wall_words()
    picks = wall_picks(box, mem.get, words)
    WALL.mkdir(parents=True, exist_ok=True)
    have = {f.stem for f in WALL.glob("*.jpg")}
    need = [r["id"] for r in picks if str(r["id"]) not in have]
    if need:
        fetch_crops(args, need, WALL)
    # The largest picture there is, for him to open: his rule 2026-12-25 (POLICE-WALL-FULL-RES).
    big = {f.stem for f in WALL_FULL.glob("*.jpg")}
    ask = [r["id"] for r in picks if str(r["id"]) not in big and _asked.get(r["id"], 0) < 3]
    if ask and fetch_full(args, ask, box["pen"], WALL_FULL):
        for i in ask:                      # a car that was small in the frame never had a bigger one
            _asked[i] = _asked.get(i, 0) + 1
    for r in picks:
        r["px"] = picture_px(WALL_FULL / f"{r['id']}.jpg")
    keep = {str(r["id"]) for r in picks}
    to_read = [r["id"] for r in picks if r["p"] >= WALL_BAR and str(r["id"]) not in words]
    # only a card that would start as "police" has to wait for its lettering to be read
    picks = [r for r in picks if (wall_ready(WALL / f"{r['id']}.jpg", words) if r["sure"]
                                  else (WALL / f"{r['id']}.jpg").exists())]
    tmp = WALL / "wall.tmp"
    tmp.write_text(json.dumps({"built": time.time(), "bar": WALL_BAR, "pen": len(box["pen"]),
                               "to_read": to_read, "auto": auto_summary(), "picks": picks}), encoding="utf-8")
    os.replace(tmp, WALL / "wall.json")
    for s in have - keep:
        (WALL / f"{s}.jpg").unlink(missing_ok=True)
    for f in WALL_FULL.glob("*.jpg"):
        if f.stem not in keep:
            f.unlink(missing_ok=True)
    return len(picks)


def his_game_running() -> bool:
    try:
        from detect.box_puller import his_game_running as g
        return bool(g())
    except Exception:
        return False


def one_pass(args, vid, mem: rb.Memory, model: rb.Model, m: str) -> dict:
    import cv2
    import numpy as np
    from detect import head
    since = float(mem.meta("audit_ts") or (time.time() - 14 * 86400))
    box = read_box(args, since)
    # 3 first: people's verdicts, so this pass's repeat rule can use them
    newest = since
    for target, action, actor, ts in box["v"]:
        newest = max(newest, float(ts))
        if actor in NOT_PEOPLE or not str(target).isdigit():
            continue
        mem.set_human(int(target), HUMAN[action], actor or "", float(ts))
    mem.meta("audit_ts", str(newest))
    mem.commit()                              # never hold the file while waiting on the network
    undone = undo_auto(args, mem, box)
    batch, camera = time.strftime("%Y-%m-%d %H:%M:%S"), {}
    new = [int(s) for s in box["pen"] if mem.get(int(s)) is None]
    counts = {"pen": len(box["pen"]), "new": len(new), "not": 0, "cop": 0, "unsure": 0, "sent": 0}
    tmp = Path(tempfile.mkdtemp(prefix="review_bot_"))
    send = []
    try:
        if new:
            fetch_crops(args, new, tmp)
            note_files(new, tmp, box["pen"])
        for sid in sorted(new):
            f = tmp / f"{sid}.jpg"
            if not f.exists():
                continue                      # ruled on by a person in between: nothing to do
            img = cv2.imdecode(np.frombuffer(f.read_bytes(), np.uint8), cv2.IMREAD_COLOR)
            if img is None:
                continue
            meta = box["pen"][str(sid)]
            r = vid.classify(img)
            emb = r["_embedding"]
            hc = head.score(emb, r["scores"], r["conf"], r["margin"])
            if hc is None:
                hc = (meta.get("head") or {}).get("conf")
            x = rb.features(emb, r["scores"], r["conf"], r["margin"], hc)
            mem.add(sid, meta.get("node_name") or "", float(meta.get("ts") or time.time()), emb, hc, x)
        mem.commit()
        # Rule on every pen card that has no ruling yet - from memory, so a card remembered by
        # an earlier pass (or seeded from history) that was never judged is not skipped for ever.
        for s_ in sorted(box["pen"], key=int):
            sid = int(s_)
            row = mem.get(sid)
            meta = box["pen"][s_]
            if row is not None:
                camera[sid] = row["node"] or ""
            if row is not None and row["bot"] is not None:
                if auto_reject(row["p"], row["bot"], row["human"], meta, m):
                    d = auto_ruling(sid, float(row["p"]))
                    mem.set_bot(sid, d, m)
                    rb.log_decision(d, m, {"node": row["node"], "ts": row["ts"], "head": row["head"]})
                    counts["not"] += 1
                    send.append({k: d[k] for k in ("verdict", "p", "rule", "reason")} | {"id": sid})
                    continue
                if standing_send(row, meta, m):
                    mem.c.execute("UPDATE items SET bot_mode=? WHERE sid=?", (m, sid))
                    counts["standing"] = counts.get("standing", 0) + 1
                    send.append({"id": sid, "verdict": "not", "p": row["p"], "rule": row["bot_rule"],
                                 "reason": row["bot_reason"]})
                continue
            if row is None or row["x"] is None:
                continue
            emb = np.frombuffer(row["emb"], dtype=np.float16).astype(np.float32)
            x = np.frombuffer(row["x"], dtype=np.float16).astype(np.float64)
            d = rb.judge(model, mem, sid, row["node"], row["ts"], emb, x)
            # A card somebody REPORTED is in the pen for a different question. Never the bot's.
            if meta.get("reported"):
                d.update(verdict="unsure", rule="", reason="reported by the public: a person decides")
            if auto_reject(d.get("p"), d["verdict"], row["human"], meta, m):
                d = auto_ruling(sid, float(d["p"]))
            # In `parked` mode the model's own rulings are not sent: they stay shadow, and are
            # recorded as shadow so `report` can keep scoring them against what people say.
            acts = d["verdict"] == "not" and acts_on(m, d["rule"])
            as_mode = m if (acts or d["verdict"] != "not") else "shadow"
            mem.set_bot(sid, d, as_mode)
            rb.log_decision(d, as_mode, {"node": row["node"], "ts": row["ts"], "head": row["head"]})
            counts[d["verdict"]] += 1
            if acts:
                send.append({"id": sid, "verdict": "not", "p": d.get("p"), "rule": d.get("rule"),
                             "reason": d.get("reason")})
        # Look-alikes among everything still waiting: file the repeats under their lead card.
        # A card counts as hidden (so it is no group's lead or member) when the box hid it, or when
        # this mode hides it. In parked mode a MODEL "not" stays shadow: the card is still in front
        # of a person, so it can lead or join a group like any other. Shadow simulates live.
        waiting = []
        for s_ in box["pen"]:
            row = mem.get(int(s_))
            meta = box["pen"][s_]
            if row is None or meta.get("reported") or meta.get("bot_released"):
                continue
            if (meta.get("bot") or {}).get("verdict") == "not" or (
                    row["bot"] == "not" and (m == "shadow" or acts_on(m, row["bot_rule"] or ""))):
                continue
            h = meta.get("head") or {}
            shown = bool(h.get("near_miss")) or bool(h.get("draw")) or h.get("conf") is None or h.get("threshold") is None                 or float(h["conf"]) >= float(h["threshold"])
            if not shown:
                continue                  # already in the head-rejected pile: not part of any group
            waiting.append((int(s_), row["node"], row["ts"],
                            np.frombuffer(row["emb"], dtype=np.float16).astype(np.float32)))
        grp = rb.group_pending(waiting, model.sim_repeat, model.expire_h)
        counts["same"] = 0
        for sid, (root, sim) in sorted(grp.items()):
            have = (box["pen"][str(sid)].get("bot") or {})
            if have.get("verdict") == "same" and int(have.get("root") or 0) == root:
                continue                  # already filed under that lead
            d = {"sid": sid, "verdict": "same", "rule": "group", "p": mem.get(sid)["p"],
                 "repeat": {"sid": root, "sim": sim},
                 "reason": f"looks {sim:.0%} like #{root}, also waiting from this camera"}
            if mem.get(sid)["bot"] != "same" or mem.get(sid)["rep_of"] != root:
                mem.set_bot(sid, d, m)
                rb.log_decision(d, m, {"node": mem.get(sid)["node"]})
            counts["same"] += 1
            send.append({"id": sid, "verdict": "same", "root": root, "sim": sim, "reason": d["reason"]})
        mem.commit()
        counts["hide"] = sum(1 for it in send if it["verdict"] == "not")
        # Once a day, in a sending mode: cards hidden SWEEP_DAYS ago that nobody overruled are
        # cleared on the box (retracted, decided_by='bot'), so the hidden pile cannot only grow.
        sweep = (m in ("parked", "live") and args.live
                 and time.time() - float(mem.meta("sweep_at") or 0) > 86400)
        if m in ("parked", "live") and args.live and (send or sweep):
            req = {"bot": send}
            if sweep:
                req["bot_sweep_days"] = SWEEP_DAYS
                mem.meta("sweep_at", str(time.time()))
                mem.commit()
            res = send_box(args, req)
            bad = {str(e.get("id")) for e in res.get("errors") or []}
            auto = [(it["id"], float(it["p"]), camera.get(it["id"], "")) for it in send
                    if it.get("rule") == AUTO_RULE and str(it["id"]) not in bad]
            auto_note("rejected", batch, auto)
            counts["auto"] = len(auto)
            counts["sent"] = int(res.get("bot", 0))
            if not res.get("ok"):
                print(f"box refused some bot rulings: {res.get('errors')}", file=sys.stderr)
        counts["undone"] = undone
        counts["wall"] = write_wall(args, mem, box)
        try:
            score_full(vid, model, mem)
        except Exception as exc:                                   # noqa: BLE001
            print(f"large-picture notes skipped: {exc}")           # never costs him the wall
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return counts


_copying = None


def daily_backup() -> None:
    """Once a day, copy a memory that lives on another drive back beside the bot's other files.

    In a thread with its own connection: a slow disk must hold up the copy, never the passes."""
    global _copying
    if rb.MEMORY.parent == rb.STATE or (_copying and _copying.is_alive()):
        return
    try:
        if time.time() - rb.BACKUP.stat().st_mtime < 86400:
            return
    except FileNotFoundError:
        pass

    def copy() -> None:
        try:
            t0 = time.time()
            rb.Memory().backup()
            print(f"{time.strftime('%H:%M:%S')} memory backed up in {time.time() - t0:.0f}s", flush=True)
        except Exception as exc:                                       # noqa: BLE001
            print(f"{time.strftime('%H:%M:%S')} memory backup failed: {exc}", file=sys.stderr, flush=True)

    _copying = threading.Thread(target=copy, daemon=True)
    _copying.start()


def report(mem: rb.Memory) -> None:
    """Bot rulings against what people then said. Shadow rulings only: nobody saw them."""
    rows = mem.c.execute("SELECT bot, bot_rule, human, bot_mode FROM items "
                         "WHERE bot IS NOT NULL AND human IS NOT NULL AND bot_mode='shadow'").fetchall()
    pend = mem.c.execute("SELECT COUNT(*) FROM items WHERE bot IS NOT NULL AND human IS NULL").fetchone()[0]
    print(f"{len(rows)} shadow rulings a person has since answered ({pend} still waiting)\n")
    print(f"{'bot said':22} {'person: police':>15} {'person: not':>12}")
    # `same (group)` = filed under a lead card; what happens to it follows the lead's answer.
    for b, rule in sorted({(r["bot"], r["bot_rule"] or "") for r in rows}):
        sel = [r for r in rows if r["bot"] == b and (r["bot_rule"] or "") == rule]
        cop = sum(1 for r in sel if r["human"] == "cop")
        print(f"{(b + (' (' + rule + ')' if rule else '')):22} {cop:15} {len(sel) - cop:12}")
    wrong = [r for r in rows if r["bot"] == "not" and r["human"] == "cop"]
    allcop = sum(1 for r in rows if r["human"] == "cop")
    print(f"\nreal police the bot would have hidden: {len(wrong)} of {allcop}"
          + (f" ({len(wrong) / allcop:.2%})" if allcop else ""))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", nargs="?", default="run", choices=["run", "report", "status"])
    ap.add_argument("--box")
    ap.add_argument("--key")
    ap.add_argument("--cam-box", action="append",
                    help="another box that polls cameras, asked for full-size wall pictures (repeatable)")
    ap.add_argument("--remote", default="/opt/sparrowmap")
    ap.add_argument("--interval", type=float, default=0, help="seconds between passes; 0 = one pass")
    ap.add_argument("--device", default="cpu")
    ap.add_argument("--live", action="store_true",
                    help="send rulings to the box. Needs data/review_bot/mode = live as well.")
    args = ap.parse_args()

    if args.cmd == "status":
        model = rb.Model()
        print(json.dumps({"mode": mode(), "model_ok": model.ok, "model_why": model.why,
                          "t_reject": model.t_reject, "t_confirm": model.t_confirm,
                          "sim_repeat": model.sim_repeat, "expire_h": model.expire_h,
                          "notes": model.notes, "memory": str(rb.MEMORY)}, indent=1))
        return
    mem = rb.Memory()
    if args.cmd == "report":
        report(mem)
        return
    if not args.box or not args.key:
        raise SystemExit("--box and --key are required to run")
    m = mode()
    if m == "off":
        print("review bot is OFF (data/review_bot/mode)")
        return
    if args.live and m not in ("parked", "live"):
        raise SystemExit(f"--live given but data/review_bot/mode says {m!r}: staying out. "
                         "Write 'parked' or 'live' in that file first; both are needed.")
    memguard.wait(3, "review bot")        # loading it on a full PC killed it for 45 min (12-21)
    from detect.vehicle_id import VehicleIdentifier
    model = rb.Model()
    if not model.ok:
        print(f"no pen model ({model.why}): the repeat rule still runs, the model rule does not")
    vid = memguard.load(lambda: VehicleIdentifier(device=args.device), 2, "review bot")
    while True:
        m = mode()
        if m == "off":
            print("switched off; stopping")
            return
        if his_game_running():
            print("his game is running: skipping this pass", flush=True)
        else:
            try:
                # the file says act but the flag is missing: behave exactly as shadow
                c = one_pass(args, vid, mem, model, m if (m == "shadow" or args.live) else "shadow")
                print(f"{time.strftime('%H:%M:%S')} [{m}] pen {c['pen']}, new {c['new']}: "
                      f"not {c['not']}, cop {c['cop']}, unsure {c['unsure']}, grouped {c.get('same', 0)}, "
                      f"standing {c.get('standing', 0)}, to hide {c.get('hide', 0)}, sent {c['sent']}, "
                      f"under 10% {c.get('auto', 0)}, undone {c.get('undone', 0)}, "
                      f"wall {c.get('wall', 0)}", flush=True)
                if args.interval:
                    daily_backup()
            except Exception as exc:                               # noqa: BLE001
                print(f"{time.strftime('%H:%M:%S')} pass failed: {exc}", file=sys.stderr, flush=True)
                mem.c.rollback()          # half a pass must not stay open and block the next one
                if not args.interval:
                    raise
        if not args.interval:
            return
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
