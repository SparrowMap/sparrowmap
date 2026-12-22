"""Turn human review-pen verdicts into training labels, without walking the bank.

    python tools\\sync_pen_labels.py --box root@HOST --key KEY [--since 2026-09-02] [--dry-run]

WHY NOT tools/sync_review_labels.py
    That tool finds each verdict's crop by opening EVERY sidecar in the bank
    (BANK.rglob). On 2026-10-07 the bank held ~83 day folders of ~300k crops on
    a spinning disk - most of a day of random reads. And it wrote two things
    that quietly spoiled every retrain:

      * no `label_vocab`, so fit_local.load() dropped EVERY synced `police`
        label as an ambiguous vocab-1 "government" click - the pen's
        confirmations never trained anything;
      * `sampling="review"`, the tag of his RANDOM draw, which fit_local
        MEASURES on. Pen cards are crops the head already picked - measuring on
        them is the selection bias the 2026-09-02 notes warn about.

    This writes `sampling="pen"` (trainable, never measured) and the current
    LABEL_VOCAB.

HOW IT FINDS THE CROP
    box_puller scores an inbox pull in sighting-id order, banks each crop as it
    goes, and prints one line per crop, then `pulled ... at HH:MM:SS`. So a
    reviewed sighting's crop is the k-th sidecar written during that cycle. The
    log gives the cycle and k; one scandir per day folder gives every sidecar's
    mtime for free; then only a handful of files around position k are opened
    to confirm `sighting_id`. Nothing is inferred: a crop is labelled only when
    its own sidecar names the sighting.
"""

from __future__ import annotations

import argparse
import bisect
import json
import os
import pickle
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import DATA  # noqa: E402
import labelbank       # noqa: E402

BANK = DATA / "training"
LOG = DATA.parent / "logs" / "box_puller.log"          # the old shell-redirect log (kept, not rotated)
ROT_LOG = DATA.parent / "logs" / "box_puller.out.log"  # rotated by size since 10-27 (rotlog.py)
# sid -> "remote_<day>/<stem>" for every crop already found. The runner kills
# this step whenever BeamNG starts and re-runs it later; without this file every
# re-run repeated the whole search (10-07 night: 8 h re-finding crops already
# labelled). With it a re-run resumes where the last one stopped.
CACHE = BANK / "pen_sync_found.json"
# review:reversed (10-17): an operator took another reviewer's police call back off the map on
# /rv/approved. It is written AFTER the confirm, and fetch() keeps the latest verdict per sighting,
# so the reversal is what trains - without it a reversed vehicle kept its "police" label.
VERDICT_LABEL = {"review:confirm": "police", "review:confirm_gov": "gov",
                 "review:reject": "civilian", "review:reversed": "civilian"}
CROP = re.compile(r"^\s+#(\d+): ")
CYCLE = re.compile(r"^pulled (\d+),.* at (\d\d):(\d\d):(\d\d)\s*$")


# sid -> [stem, sighting time], written by tools/review_bot.py for every card it sees in the pen.
CROP_FILES = DATA / "review_bot" / "crop_files.json"


def noted(sid: int, notes: dict) -> Path | None:
    """The card's bank file from the review bot's note: a few opens, no folder listing."""
    if str(sid) not in notes:
        return None
    stem, ts = notes[str(sid)]
    for add in (0, 1, 2, 3):                       # banked on the day it was pulled
        day = (datetime.fromtimestamp(ts) + timedelta(days=add)).date().isoformat()
        p = BANK / f"remote_{day}" / f"{stem}.json"
        if p.exists():        # named after its bytes, so it IS this picture, also when a later sighting
            return p          # with the very same picture has put its own number in the file
    return None


def ssh(args, py: str) -> str:
    cmd = (f"cd {args.remote} && .venv/bin/python3 - <<'EOF'\n{py}\nEOF")
    return subprocess.run(["ssh", "-i", args.key, "-o", "BatchMode=yes",
                           args.box, cmd], capture_output=True, text=True,
                          timeout=300).stdout


def fetch(args, since: float) -> tuple[dict, list]:
    """Human verdicts (latest per sighting) and (id, ts) anchors."""
    py = f"""
import sqlite3, json
c = sqlite3.connect("file:data/sparrow.db?mode=ro", uri=True)
v = c.execute(\"\"\"SELECT target, action, actor, ts FROM audit
  WHERE ts > ? AND action IN ('review:confirm','review:confirm_gov','review:reject','review:reversed')
  AND actor NOT IN ('box_review') ORDER BY ts\"\"\", ({since},)).fetchall()
a = c.execute("SELECT id, ts FROM sightings WHERE ts > ? AND (tier='public' OR id % 200 = 0)",
              ({since - 3 * 86400},)).fetchall()
print(json.dumps({{"v": v, "a": a}}))
"""
    out = ssh(args, py).strip().splitlines()
    d = json.loads(out[-1])
    latest = {}
    for target, action, actor, ts in d["v"]:          # ordered: later wins
        try:
            latest[int(target)] = (action, actor, ts)
        except ValueError:
            pass
    anchors = sorted((int(i), float(t)) for i, t in d["a"])
    return latest, anchors


def ts_of(sid: int, anchors: list) -> float | None:
    """Sighting ids rise with time, so interpolate between the nearest rows."""
    ids = [a[0] for a in anchors]
    j = bisect.bisect_left(ids, sid)
    if j == 0 or j >= len(ids):
        return None
    (i0, t0), (i1, t1) = anchors[j - 1], anchors[j]
    return t0 + (t1 - t0) * (sid - i0) / max(1, i1 - i0)


def parse_log(want: set, since: float = 0.0) -> dict:
    """sid -> (cycle_end_hms, prev_end_hms, k, n_printed) for wanted sids."""
    found, cur, prev = {}, [], None
    from rotlog import chain
    # Oldest first: the old single log, then the rotated files, then the live one.
    # The old single log ended 10-28 and is 1.4 GB: skip it when no verdict can be in it.
    old = [LOG] if LOG.exists() and LOG.stat().st_mtime > since - 3 * 86400 else []
    helper = ROT_LOG.with_name("box_puller.helper.log")    # the second copy, while a backlog drains
    for path in old + chain(ROT_LOG) + chain(helper):
      # 8 MB reads: the text reader asks for 8 KB at a time, and on a busy disk
      # that made 170 MB of logs take an hour (12-21).
      with open(path, "rb", buffering=8 << 20) as f:
        for raw in f:
            line = raw.decode("utf-8", "replace").replace("\r\n", "\n")
            m = CROP.match(line)
            if m:
                cur.append(int(m.group(1)))
                continue
            m = CYCLE.match(line)
            if m:
                hms = (int(m.group(2)), int(m.group(3)), int(m.group(4)))
                for k, sid in enumerate(cur):
                    if sid in want:
                        found[sid] = (hms, prev, k, len(cur))
                prev, cur = hms, []
            elif line.startswith("loading CLIP") or line.startswith("marked-law"):
                cur, prev = [], None                 # a restart: no open cycle
    return found


_listing: dict = {}
LISTINGS = BANK.parent / "bank_listings"
NOT_FOUND = LISTINGS / "not_found.json"
_until = float("inf")         # when the folder search must stop, also halfway a listing


class OutOfTime(Exception):
    pass


def listing(day: str) -> list:
    """[(mtime, stem)] for one day folder, sorted. One scandir, no opens; a finished day is kept on file,
    because one folder (278,000 cards) took 31 minutes to list on 12-22 and is never added to again."""
    kept = LISTINGS / f"{day}.pickle"
    if day not in _listing and kept.exists():
        _listing[day] = pickle.loads(kept.read_bytes())
    if day not in _listing:
        rows = []
        over = day < datetime.now().date().isoformat()
        d = BANK / f"remote_{day}"
        try:
            with os.scandir(d) as it:
                for e in it:
                    if time.time() > _until:       # one folder took over an hour on 12-21
                        raise OutOfTime
                    if e.name.endswith(".json"):
                        rows.append((e.stat().st_mtime, e.name[:-5]))
        except FileNotFoundError:
            pass
        rows.sort()
        _listing[day] = rows
        if over and rows:
            LISTINGS.mkdir(parents=True, exist_ok=True)
            tmp = kept.with_suffix(".tmp")
            tmp.write_bytes(pickle.dumps(rows))
            os.replace(tmp, kept)
        print(f"  listed remote_{day}: {len(rows):,} sidecars", flush=True)
    return _listing[day]


_ids: dict = {}


def id_of(day: str, stem: str) -> int | None:
    if stem not in _ids:
        try:
            _ids[stem] = json.loads((BANK / f"remote_{day}" / f"{stem}.json").read_text(encoding="utf-8")
                                    ).get("sighting_id")
        except Exception:
            _ids[stem] = None
    return _ids[stem]


def in_window(sid: int, day: str, window: list) -> Path | None:
    """The card of this sighting. One pull writes its cards in a few runs of rising ids, so read every 8th card
    and then only the stretches that can hold this id: between a smaller and a larger one, or where a new run
    starts. ~50 small reads (shared with the next card of the same pull) instead of up to 400, which took
    a minute per card on the busy disk (12-22)."""
    step = max(8, int(len(window) ** 0.5 * 0.6))
    marks = [(i, id_of(day, window[i][1])) for i in range(0, len(window), step)]
    marks = [(-1, None)] + [m for m in marks if m[1]] + [(len(window), None)]
    for (i, a), (j, b) in zip(marks, marks[1:]):
        if a and b and a <= b and not a <= sid <= b:
            continue
        for k in range(max(0, i - 1), min(len(window), j + 2)):
            if id_of(day, window[k][1]) == sid:
                return BANK / f"remote_{day}" / f"{window[k][1]}.json"
    return None


def locate(sid: int, info: tuple, ts: float) -> Path | None:
    hms, prev, k, n = info
    base = datetime.fromtimestamp(ts)
    for add in (0, 1, 2):                          # pulled on the day, or after
        day = (base + timedelta(days=add)).date()
        end = datetime(day.year, day.month, day.day, *hms).timestamp()
        if end < ts - 600:
            continue
        start = end - 7200
        if prev:
            p = datetime(day.year, day.month, day.day, *prev).timestamp()
            start = p if p <= end else p - 86400
        rows = listing(day.isoformat())
        lo = bisect.bisect_left(rows, (start - 2, ""))
        hi = bisect.bisect_right(rows, (end + 2, "~"))
        window = rows[lo:hi]
        if not window:
            continue
        hit = in_window(sid, day.isoformat(), window)
        if hit:
            return hit
    return None


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--box", required=True)
    ap.add_argument("--key", required=True)
    ap.add_argument("--remote", default="/opt/sparrowmap")
    ap.add_argument("--since", default="2026-09-02")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--search-minutes", type=float, default=1e9,
                    help="stop searching day folders after this long (cards the review bot "
                         "noted need no search and are always done)")
    args = ap.parse_args()
    since = datetime.fromisoformat(args.since).timestamp()

    t0 = time.time()
    verdicts, anchors = fetch(args, since)
    print(f"{len(verdicts):,} sightings with a human verdict since {args.since}; "
          f"{len(anchors):,} time anchors", flush=True)
    from tools import bank_index
    db = None if args.dry_run else bank_index.connect()
    try:
        cache = json.loads(CACHE.read_text(encoding="utf-8"))
    except Exception:
        cache = {}
    print(f"{len(cache):,} crops already found by an earlier run", flush=True)
    try:
        notes = json.loads(CROP_FILES.read_text(encoding="utf-8"))
    except FileNotFoundError:
        notes = {}
    # A card searched for once and not there is not searched for again: 2,400 of them cost an hour a night (12-22).
    try:
        gone = set(json.loads(NOT_FOUND.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        gone = set()
    # The cheap ones first, then the rest newest first, so a time limit drops the oldest.
    easy = {s for s in verdicts if str(s) in cache or str(s) in notes}
    rest = {s for s in set(verdicts) - easy if str(s) not in gone} if args.search_minutes > 0 else set()
    found = parse_log(rest, since) if rest else {}
    print(f"{len(easy):,} have a known file; {len(found):,} more appear in the puller log "
          f"({time.time() - t0:.0f}s)", flush=True)
    todo = sorted(easy) + sorted(found, reverse=True)
    global _until
    _until = time.time() + args.search_minutes * 60

    def save_cache():
        if not args.dry_run:
            tmp = CACHE.with_suffix(".tmp")
            tmp.write_text(json.dumps(cache), encoding="utf-8")
            os.replace(tmp, CACHE)
            LISTINGS.mkdir(parents=True, exist_ok=True)
            tmp = NOT_FOUND.with_suffix(".tmp")
            tmp.write_text(json.dumps(sorted(gone)), encoding="utf-8")
            os.replace(tmp, NOT_FOUND)

    applied = same = missing = conflict = late = 0
    for n, sid in enumerate(todo):
        if n % 250 == 0:
            print(f"  {n:,}/{len(todo):,}  applied {applied:,}  already {same:,}  "
                  f"missing {missing:,}  ({time.time() - t0:.0f}s)", flush=True)
            save_cache()
            if db:
                db.commit()
        jf = BANK / cache[str(sid)] if str(sid) in cache else None
        if jf is None or not jf.exists():
            jf = noted(sid, notes)
            if jf is None and sid in found:
                if time.time() > _until:
                    late += 1
                    continue
                ts = ts_of(sid, anchors)
                try:
                    jf = locate(sid, found[sid], ts) if ts else None
                except OutOfTime:
                    late += 1
                    continue
            if jf:
                cache[str(sid)] = f"{jf.parent.name}/{jf.name}"
        if not jf:
            missing += 1
            if sid in found and time.time() - verdicts[sid][2] > 2 * 86400:    # its day folders are complete
                gone.add(str(sid))
            continue
        action, actor, vts = verdicts[sid]
        want = VERDICT_LABEL[action]
        d = json.loads(jf.read_text(encoding="utf-8"))
        have = d.get("label")
        if have and have != want and d.get("labelled_from") != "rv_review":
            conflict += 1                 # a human labelled it otherwise: keep
            continue
        tag = "draw" if d.get("draw_p") else "pen"    # a random-draw card, see box_puller.draw_p
        if have == want and d.get("sampling") == tag:
            same += 1
            continue
        if not args.dry_run:
            d.update(label=want, labelled_at=vts, labelled_from="rv_review",
                     labelled_by=actor or "reviewer", sampling=tag,
                     label_vocab=labelbank.LABEL_VOCAB)
            jf.write_text(json.dumps(d, indent=1), encoding="utf-8")
            bank_index.update_one(db, jf.parent.name, jf.stem, commit=False)
        applied += 1
    save_cache()
    if db:
        db.commit()
    print(f"\napplied {applied:,}, already done {same:,}, crop not found "
          f"{missing:,}, kept a different human label {conflict:,}, "
          f"left for another run {late:,}"
          f"{' (dry run)' if args.dry_run else ''}  in {time.time() - t0:.0f}s")


if __name__ == "__main__":
    main()
