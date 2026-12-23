"""Does the lettering on a vehicle say it is NOT police? Used for the Police wall (tools/review_bot.py).

WHY. 2026-12-23 the wall offered an SUV with STORM CHASER down its side at 0.955: the pen model looks at
the whole picture (dark SUV, light bar, big letters) and cannot read. The words settle it.

A police word on the same vehicle wins (a sheriff's truck beside a tow truck stays), except over SECURITY:
private security is built to look like police, and the ruling in classify.py is that it always loses.
Only a word from the fixed list below ever leaves this file, never the text that was read: the
vehicle is unconfirmed and may be somebody's private car.
"""
from __future__ import annotations

import difflib
import re

MIN_SCORE = 0.6
POLICE = ("POLICE", "SHERIFF", "SHERIFFS", "TROOPER", "CONSTABLE", "MARSHAL", "DEPUTY", "INTERCEPTOR",
          "POLIISI", "POLICIA")
POLICE_PHRASES = ("HIGHWAYPATROL", "STATEPATROL")
# UTILITY alone is safe only because INTERCEPTOR is a police word: Ford's badge reads INTERCEPTOR UTILITY.
BLOCK = ("CHASER", "CHASERS", "STORM", "TOW", "TOWING", "WRECKER", "ROADSIDE", "UTILITY", "UTILITIES", "ELECTRIC",
         "PLUMBING", "CONSTRUCTION", "AMBULANCE", "TAXI", "COURIER", "RENTAL", "LANDSCAPING", "PILOT", "ESCORT",
         "OVERSIZE")
JOINED = {"STORMCHASER": "CHASER", "STORMCHASERS": "CHASER"}


def _like(word: str, target: str, bar: float) -> bool:
    return word == target or (len(word) >= 5 and len(target) >= 5
                              and difflib.SequenceMatcher(None, word, target).ratio() >= bar)


def blocking_word(items: list) -> str:
    """The listed word that rules police out, or "". `items` = ocr.read_crop's [[text, score, box], ...]."""
    words = []
    for it in items:
        if it[1] >= MIN_SCORE:
            words += [w for w in re.split(r"[^A-Z]+", it[0].upper()) if w]
    joined = "".join(words)
    if any(_like(w, "SECURITY", 0.85) for w in words) and "HOMELAND" not in words:
        return "SECURITY"
    # 0.72 keeps the misreads seen on real patrol cars: PULICE, SHCRIFT.
    if any(_like(w, p, 0.72) for w in words for p in POLICE) or any(p in joined for p in POLICE + POLICE_PHRASES):
        return ""
    for w in words:
        if w in BLOCK:
            return w
        if w in JOINED:
            return JOINED[w]
    return ""
