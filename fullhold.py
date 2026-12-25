"""The full-size vehicle crops of public traffic cameras, held until a human decides.

WHY. Everything a camera posts is shrunk to 200px so no private plate can be
read. A home camera or a phone keeps the good crop on the device and hands it
over if the vehicle is published. The public-camera poller threw it away at
once: 4,175 of its police sightings were published in the 30 days before
2026-12-22 and not one had a picture larger than 200px.

THE RULES THIS KEEPS
  - Nothing here is served or published before a human decides. ONE exception, the
    operator's rule of 2026-12-25: the cards on his own private wall are copied to
    his own PC (tools/review_bot.py fetch_full), because nobody can read a door at
    200px. He is the reviewer. They are deleted there when the card leaves the wall.
    Every other reviewer still sees the 200px copy.
  - For everything public it leaves only AFTER a human confirmed the vehicle: read by review_api._publish when
    the poller runs beside the hub, or sent to /api/sighting/fullres by a poller
    on another box when the bulk heartbeat asks for it (`want_full`).
  - Memory only (tmpfs). It is never written to a disk and a reboot empties it.
  - A crop lives as long as its sighting is undecided: still in the inbox (not
    scored yet) or in the review pen. The poller names what it holds on the bulk
    heartbeat, the hub answers which are undecided (`keep`), settle() deletes the
    rest, so an ordinary car's crop is gone soon after the head says no.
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
MAX_AGE_S = 7 * 86400.0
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


def held() -> dict:
    """{node_id: [sighting ids]} of everything held long enough to have an answer."""
    out: dict = {}
    now = time.time()
    try:
        for p in HOLD.glob("*.jpg"):
            sid, node = p.stem.split("_", 1)
            if now - p.stat().st_mtime > GRACE_S:
                out.setdefault(node, []).append(int(sid))
    except (OSError, ValueError):
        pass
    return out


def settle(asked: dict, alive: set) -> int:
    """Delete the crops the hub was asked about and did not name as undecided.

    A crop has to go unnamed twice running, so a card on its way from the inbox
    to the pen is not mistaken for an answer. Anything never answered for (its
    camera stopped, the hub was down) goes after MAX_AGE_S.
    """
    gone = 0
    for node, ids in asked.items():
        for sid in ids:
            key = (sid, node)
            if sid in alive:
                _missed.discard(key)
            elif key in _missed:
                _missed.discard(key)
                drop(sid, node)
                gone += 1
            else:
                _missed.add(key)
    return gone


def usage() -> tuple[int, int]:
    """(crops, bytes) held now. Also ages out the forgotten and sets the bound."""
    global _full
    n = size = 0
    now = time.time()
    if HOLD.is_dir():
        for p in list(HOLD.iterdir()):
            try:
                st = p.stat()
                if now - st.st_mtime > MAX_AGE_S:
                    p.unlink(missing_ok=True)
                    continue
                n += 1
                size += st.st_size
            except OSError:
                continue
    _full = size > MAX_BYTES
    return n, size
