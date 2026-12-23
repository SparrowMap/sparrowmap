"""Mint one labelled review key on the box and save it straight into a file here, never on a screen.

    SPARROW_BOX=... SPARROW_KEY=... python tools/mint_review_key.py --label "my app" --save PATH
    ... --replace        revoke the live key with that label first (a lost or leaked one)

Runs in two halves. Here: ssh to the box, run this same file there with --emit, write what comes
back to PATH. There (--emit): make the key and hand it to the pipe; it refuses a terminal.

NARROW ON PURPOSE. The key can read the shared review queue and answer a card, nothing else.
created_by is "self" because review_api.is_trusted treats every other value as operator-issued, and
that adds the withdrawn-photo shelf, the oversight pages and undoing other people's calls.
Revoke it alone on the reviewer tokens page, by its label.
"""
from __future__ import annotations

import argparse
import os
import shlex
import subprocess
import sys
from pathlib import Path

REMOTE = "/opt/sparrowmap"


def emit(label: str, replace: bool) -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    if sys.stdout.isatty():
        sys.exit("refusing to show a key on a terminal")
    import db
    import review_auth
    live = [t for t in db.list_review_tokens(include_revoked=False) if t["label"] == label]
    if live and not replace:
        sys.exit("a live key with that label exists; use --replace")
    for t in live:
        review_auth.revoke(t["id"])
    sys.stdout.write("KEY " + review_auth.issue(label, "pool", [], created_by="self") + "\n")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", required=True)
    ap.add_argument("--save", type=Path)
    ap.add_argument("--replace", action="store_true")
    ap.add_argument("--emit", action="store_true", help=argparse.SUPPRESS)
    a = ap.parse_args()
    if a.emit:
        return emit(a.label, a.replace)
    if not a.save or not a.save.parent.is_dir():
        sys.exit("--save needs a file path in a folder that exists")
    cmd = (f"cd {REMOTE} && sudo -u sparrow .venv/bin/python3 tools/mint_review_key.py --emit "
           f"--label {shlex.quote(a.label)}" + (" --replace" if a.replace else ""))
    r = subprocess.run(["ssh", "-i", os.environ["SPARROW_KEY"], "-o", "BatchMode=yes",
                        os.environ["SPARROW_BOX"], cmd],
                       capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=120)
    keys = [ln[4:].strip() for ln in r.stdout.splitlines() if ln.startswith("KEY ")]
    if r.returncode or len(keys) != 1:
        sys.exit(f"no key made (exit {r.returncode}): {r.stderr.strip()[-300:]}")
    a.save.write_text(keys[0], encoding="utf-8")
    print(f"saved a review key labelled {a.label!r}")


if __name__ == "__main__":
    main()
