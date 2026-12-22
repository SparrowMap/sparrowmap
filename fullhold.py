"""The full-size vehicle crops of public traffic cameras, held until a human decides.

WHY. Everything a camera posts is shrunk to 200px so no private plate can be
read. A home camera or a phone keeps the good crop on the device and hands it
over if the vehicle is published. The public-camera poller threw it away at
once: 4,175 of its police sightings were published in the 30 days before
2026-12-22 and not one had a picture larger than 200px.

THE RULES THIS KEEPS
  - Nothing here is served, scored, shown to a reviewer or copied home. The only
    reader is review_api._publish, AFTER a human confirmed the vehicle.
  - Memory only (tmpfs). It is never written to a disk and a reboot empties it.
  - A crop lives exactly as long as its sighting is undecided: still in the inbox
    (not scored yet) or in the review pen. sweep() deletes the rest, so an
    ordinary car's crop is gone minutes after the head says no.
  - Bounded in bytes. Over the bound nothing more is held; the 200px copy stands.

The name carries the node id as well as the sighting id, because the beta hub
runs from the same checkout with its own numbering.
"""

from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Optional

HOLD = Path(os.environ.get("SPARROW_FULLHOLD", "/dev/shm/sparrow_fullhold"))
MAX_BYTES = 1 << 30
GRACE_S = 900.0          # a post in flight is in neither the inbox nor the pen

_full = False
_missed: set = set()


def _file(sid: int, node_id: str) -> Path:
    return HOLD / f"{int(sid)}_{re.sub(r'[^A-Za-z0-9_-]', '', str(node_id))}.jpg"


def available() -> bool:
    """Only where a memory filesystem exists (the box). Never a real disk."""
    return HOLD.parent.is_dir()


def put(sid: int, node_id: str, raw: bytes) -> bool:
    if _full or not raw or not available():
        return False
    try:
        HOLD.mkdir(mode=0o700, exist_ok=True)
        p = _file(sid, node_id)
        tmp = p.with_suffix(".tmp")
        tmp.write_bytes(raw)
        tmp.replace(p)
        return True
    except (OSError, ValueError):
        return False


def get(sid: int, node_id: str) -> Optional[bytes]:
    try:
        return _file(sid, node_id).read_bytes()
    except (OSError, ValueError):
        return None


def drop(sid: int, node_id: str) -> None:
    try:
        _file(sid, node_id).unlink(missing_ok=True)
    except (OSError, ValueError):
        pass


def sweep(inbox: Path, review: Path) -> tuple[int, int, int]:
    """Delete every crop whose sighting can no longer be published.

    Undecided means a card in the inbox or in the pen. A crop has to be found
    undecided-less on two sweeps running, so a card on its way from one to the
    other is not mistaken for an answer. Returns (kept, deleted, bytes kept).
    """
    global _full, _missed
    kept = gone = size = 0
    missed = set()
    if HOLD.is_dir():
        now = time.time()
        for p in list(HOLD.iterdir()):
            try:
                st = p.stat()
                sid = p.name.split("_", 1)[0]
                if (now - st.st_mtime > GRACE_S
                        and not (inbox / f"{sid}.json").exists()
                        and not (review / f"{sid}.json").exists()):
                    if p.name in _missed:
                        p.unlink(missing_ok=True)
                        gone += 1
                        continue
                    missed.add(p.name)
                kept += 1
                size += st.st_size
            except OSError:
                continue
    _missed = missed
    _full = size > MAX_BYTES
    return kept, gone, size
