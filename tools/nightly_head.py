"""Nightly retrain of the police head from the review pen's verdicts (his yes, 12-12).

    python tools/nightly_head.py --box root@HOST --key KEY [--dry-run] [--days 10]

1. sync the newest human verdicts into the training bank (tools/sync_pen_labels.py)
2. fit a candidate and measure it against the live head's recipe on the same held-out
   random-draw rows (train/fit_local.py --versus-live)
3. only on a PASS: back up the live head and put the candidate in its place. detect/head.py
   sees the new file within 30 s, so nothing is restarted.
4. one line of numbers a night in data/models/nightly_head.jsonl

It does nothing while BeamNG runs, and stops if BeamNG starts.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import DATA                                      # noqa: E402
import psutil   # noqa: E402
from detect import memguard   # noqa: E402
from detect.box_puller import DRAW_LOG, his_game_running   # noqa: E402

MODELS = DATA / "models"
LIVE = MODELS / "vehicle_head.npz"
HISTORY = MODELS / "nightly_head.jsonl"
KEEP = 7


def yield_disk(p: subprocess.Popen) -> None:
    """Lowest disk priority for the step and its children. 12-21: the folder search kept the bank's
    disk so busy that the detector and the review bot, starting at the same time, took 20+ min to load."""
    try:
        me = psutil.Process(p.pid)
        for q in [me, *me.children(recursive=True)]:
            q.ionice(psutil.IOPRIO_VERYLOW if os.name == "nt" else psutil.IOPRIO_CLASS_IDLE)
    except psutil.Error:
        pass


def step(cmd: list[str]) -> int:
    """Run one step below normal priority; -1 when BeamNG started and it was stopped."""
    print("===", " ".join(Path(c).name if os.sep in c else c for c in cmd[1:3]), flush=True)
    p = subprocess.Popen([sys.executable, "-u", *cmd[1:]], cwd=ROOT, stdout=sys.stdout, stderr=sys.stderr,
                         creationflags=0x4000 | 0x08000000 if os.name == "nt" else 0)
    time.sleep(2)
    while p.poll() is None:
        yield_disk(p)
        if his_game_running():
            p.kill()
            p.wait()
            return -1
        time.sleep(10)
    return p.returncode


def draws() -> dict:
    """What the random cards say: how much police did the head turn down?"""
    n = judged = police = 0
    missed = 0.0
    if DRAW_LOG.exists():
        for line in DRAW_LOG.read_text(encoding="utf-8").splitlines():
            r = json.loads(line)
            n += 1
            try:
                d = json.loads(Path(r["file"]).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if d.get("labelled_from") != "rv_review":
                continue
            judged += 1
            if d.get("label") == "police":
                police += 1
                missed += 1 / r["p"]
    return {"draws": n, "draws_judged": judged, "draws_police": police,
            "police_missed_estimate": round(missed)}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--box", required=True)
    ap.add_argument("--key", required=True)
    ap.add_argument("--days", type=int, default=10, help="sync verdicts this many days back")
    ap.add_argument("--dry-run", action="store_true", help="measure, never replace the live head")
    args = ap.parse_args()
    day = time.strftime("%Y-%m-%d")
    print(f"=== {time.strftime('%Y-%m-%d %H:%M:%S')} nightly head", flush=True)
    if his_game_running():
        print("BeamNG is running: skipped tonight")
        return 0

    since = time.strftime("%Y-%m-%d", time.localtime(time.time() - args.days * 86400))
    cand, rep = MODELS / f"vehicle_head.candidate-{day}.npz", MODELS / "nightly_report.json"
    cand.unlink(missing_ok=True)
    rep.unlink(missing_ok=True)
    line = {"day": day, "promoted": False}
    for name, cmd in (
            ("sync", ["py", "tools/sync_pen_labels.py", "--box", args.box, "--key", args.key,
                      "--since", since, "--search-minutes", "60"]),
            ("fit", ["py", "train/fit_local.py", "--versus-live", "--out", str(cand),
                     "--report", str(rep)])):
        code = step(cmd)
        if code:
            line["stopped"] = f"{name}: " + ("BeamNG started" if code == -1 else
                                            "no free memory for an hour" if code == memguard.NO_ROOM else f"exit {code}")
            break
    if rep.exists():
        line.update(json.loads(rep.read_text(encoding="utf-8")))
    line.update(draws())
    if line.get("passed") and "stopped" not in line and cand.exists() and not args.dry_run:
        shutil.copy2(LIVE, MODELS / f"vehicle_head.before-{day}.npz")
        os.replace(cand, LIVE)
        line["promoted"] = True
    with open(HISTORY, "a", encoding="utf-8") as f:
        f.write(json.dumps(line) + "\n")
    print(json.dumps(line, indent=1))
    for kind in ("before", "candidate"):
        for old in sorted(MODELS.glob(f"vehicle_head.{kind}-*.npz"))[:-KEEP]:
            old.unlink()
    return 1 if "exit" in line.get("stopped", "") else 0


if __name__ == "__main__":
    raise SystemExit(main())
