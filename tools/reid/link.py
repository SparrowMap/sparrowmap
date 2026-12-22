"""Decide which published patrol-car sightings are POSSIBLY the same vehicle.

    python tools/reid/link.py              # writes data/reid/tags.json + a report
    python tools/reid/link.py --show 30    # print the largest groups

Inputs: data/reid/features.json (analyze.py: CLIP embedding index, colours),
data/reid/ocr.json (ocr.py: text read off each crop), data/reid/embeddings.npy.
Output: data/reid/tags.json for tools/reid/apply.py to write on the box.

THE RULES, in the order a reader could check them against the photo:

  N  SAME NUMBER, NEAR BY. The same 4-5 digit number read solidly on both, the
     cameras within MAX_KM (50 miles): one car, agency word or not (Matthew's
     rule, 2026-12-22). A different agency or a different painted town breaks
     it. Further apart needs the same agency word AND the same painted town.

  U  UNIT NUMBER, 2-3 digits or a shaky read. Both crops carry the same number,
     both carry an agency word (POLICE / SHERIFF / ...) that agrees, and they
     are in the same region (same state, or the same 1-degree cell when the
     town is unknown). "312" in Austin and "312" in Columbus are two cars.
     911 is never a unit NUMBER - it is painted on half the fleet - but a
     read of 911 on the car IS an agency signal, so "4715 + 911" trails
     exactly as "4715 + POLICE" does (his call, 2026-09-23).

  S  SAME CAMERA, SAME CAR, STILL THERE. Consecutive sightings from ONE
     camera under STAY_GAP apart whose CLIP embeddings agree at >= SIM_STAY.
     This is the parked Explorer that one camera reports every poll cycle:
     405 rows that are one vehicle in one bay. Linking them is what turns
     that into "seen here 12:10-14:35" instead of 405 stamps.

Groups are the union of U and S links. A group of one gets no tag - a tag
that links nothing is noise in the panel. The group's name prefers the unit
number (u:<region>:<agency>:<number>) so a later run that reads the same
number lands in the same group; otherwise s:<node>:<first id>.

WHAT THIS DELIBERATELY DOES NOT DO: link two cameras by appearance alone.
A white Explorer with POLICE on the door matches every other white Explorer
with POLICE on the door in that county. Without a number that is an agency,
not a vehicle, and the markings row already says the agency. See the schema
notes on vehicle_tag in db.py: a link must be checkable and inferred.
"""
from __future__ import annotations

import argparse
import difflib
import json
import math
import re
import time
from collections import defaultdict
from pathlib import Path

import numpy as np

import places

REPO = Path(__file__).resolve().parent.parent.parent
DATA = REPO / "data" / "reid"
# A new rev whenever the rules or the recogniser change, so apply.py
# --clear-rev retires what the old ones believed instead of leaving two
# vocabularies mixed in one column.
#   r3-numbers   a number is kept without the agency word (written "number N"
#                rather than "unit N"); POLIISI/POLIS are agency words.
#   r4-serverocr the OCR underneath is the PaddleOCR SERVER model, which reads
#                a roof number the mobile model returns as noise (see ocr.py).
#   r5-911       a read of "911" on the car counts as an agency signal, so a
#                number beside it forms a trail; markings print the word that
#                was read, not the fleet it implies.
#   r6-seattle   agency matching is CONTAINMENT-first: difflib's whole-string
#                ratio scored "SEATTLEPOLICE" 0.632 against POLICE but 0.800
#                against STATE POLICE, publishing Seattle cars as STATE POLICE.
#                A multi-word agency now needs every one of its words. The town
#                painted beside the agency word is published when the camera's
#                own town corroborates it.
#   r7-livery    markings report the whole phrase that was read
#                ("HICAGO POLICE"), not just the agency word.
#   r8-place     the livery town is corroborated against the SIGHTING'S OWN
#                coordinates, so a dashcam (whose node has no town) can have
#                one. State-level agencies name their state.
#   r9-digits    five-digit fleet numbers are kept; the guard and the
#                extractor now share MAX_UNIT_DIGITS.
#   r10-roof     roof numbers survive the caption test; an exact agency
#                word beats a fuzzy one.
#   r11-flush    text flush against the frame edge is a caption again;
#                a roof number inside the crop still counts.
#   r12-visits   a shaky number read no longer joins separate visits, and the
#                European emergency numbers are not unit numbers.
#   r13-solid    the same test decides the wording: a shaky number is not
#                printed in the markings, the trail reason or the trail name.
#   r14-near     a solid 4-5 digit number links cameras within 50 miles without
#                an agency word; the reason lists the marks that agreed. A
#                camera's burned-in date (14/11 read as "1411") is not a number.
#   r15-big      a number with two zeros counts when its digits are big (roof
#                size). A camera listed twice is counted as one camera.
REV = "r15-big"

# A number joins sightings from DIFFERENT visits (another camera, or later than
# VISIT_GAP_S) only when the read is trustworthy. Checked by eye 2026-12-22: the
# slashed zero on Austin roofs swaps with 6, 8, 9 and 5, so 5051, 5061 and 5093
# all read "5001", 1060 and 1086 both read "1000", and each was one false trail.
# Every wrong read had two or more zeros or scored under 0.8.
VISIT_GAP_S = 2 * 3600
MIN_VISIT_TEXT = 0.85

STAY_GAP_S = 20 * 60
SIM_STAY = 0.92
MIN_TEXT = 0.6
MAX_KM = 80.0

AGENCY = {
    "POLICE": "police", "SHERIFF": "sheriff", "TROOPER": "trooper",
    "STATE TROOPER": "trooper", "HIGHWAY PATROL": "highway patrol",
    "STATE POLICE": "state police", "CONSTABLE": "constable",
    "MARSHAL": "marshal", "PUBLIC SAFETY": "public safety",
    # 🚨 SparrowMap HAS CAMERAS IN FINLAND and the word on those cars is
    # POLIISI. Measured 2026-09-23: 4 of the 25 numbers this file discarded for
    # "no agency word" had POLIISI or POLIS read in the very same crop. An
    # English-only vocabulary is not a precision rule, it is a blind spot.
    "POLIISI": "poliisi", "POLIS": "poliisi",
}
NOT_UNITS = {"911", "011", "11", "311", "411", "2024", "2025", "2026"}
# Text burned into the FRAME by the camera, or a road sign behind the car, reads
# as digits too: "SH 358 @ FLOUR", "71 at SR-665", "EXIT 422B", "9:06",
# "127/Hamilton Ave". Measured 2026-09-12: 5 of the first 24 "unit numbers" were
# captions. A unit number on a car is a bare number, so anything that looks
# like a caption or a sign is refused before the digits are even looked at.
# 🚨 THE WORD-BOUNDARY ESCAPES HERE WERE LITERAL BACKSPACE BYTES UNTIL 2026-09-23, so the whole
# word list never matched anything and only [@/:] was doing any work. It went
# unnoticed because units_of has a second guard - text longer than 6 characters
# is refused - and every caption this was written for ("911 at SR-665",
# "EXIT 422B") is longer than 6. The rule only became load-bearing when
# agency_of started reading 911 off the car, which has no length guard.
CAPTION = re.compile(r"[@/:]|\b(AT|SR|SH|US|HWY|EXIT|BLVD|AVE|ST|RD|MILE|MI|PKWY|DR|LN)\b", re.I)


def clean(t: str) -> str:
    return re.sub(r"[^A-Z ]", "", t.upper()).strip()


def _word_match(tok: str, word: str) -> bool:
    """Is `word` on the car, allowing for a mangled read but not for a longer
    name that merely resembles it?

    🚨 CONTAINMENT FIRST, FUZZ ONLY FOR DAMAGE, AND ONLY AT COMPARABLE LENGTH.
    This is the whole of the SEATTLE POLICE bug (his catch, 2026-09-23): OCR
    read "SEATTLEPOLICE" at 0.96 and difflib scored it 0.632 against POLICE but
    0.800 against STATE POLICE, so a Seattle patrol car was published as STATE
    POLICE. difflib's whole-string ratio rewards similar LENGTH, so a
    city-plus-POLICE livery always resembles a longer agency name more than the
    short word it literally contains - the matcher was structurally biased
    towards the wrong answer, and the more crops it read the more often it
    would be wrong.

    So an exact containment is the evidence, and difflib is kept only for the
    case it was actually wanted for - a dropped or hallucinated letter
    ("POLCE", "OSHERIFF") - where the two strings are within two characters of
    each other and the comparison is meaningful.
    """
    if word in tok:
        return True
    return (abs(len(tok) - len(word)) <= 2
            and difflib.SequenceMatcher(None, tok, word).ratio() >= 0.8)


def _phrase_match(text: str, phrase: str) -> int:
    """How many words of an agency phrase are on the car (0 = not this agency).

    A multi-word agency is only matched when EVERY word of it is there, so
    "STATE POLICE" needs STATE, and "SEATTLE POLICE" can never satisfy it.
    """
    parts = phrase.split()
    toks = [t for t in [text] + text.split() if len(t) >= 4]
    if not toks:
        return 0
    for p in parts:
        if not any(_word_match(t, p) for t in toks):
            return 0
    return len(parts)


def agency_of(items: list) -> tuple[str | None, float, str | None]:
    """What the livery says this vehicle IS. 911 counts (his call, 2026-09-23).

    🚨 "911" IS AN AGENCY SIGNAL, NEVER A UNIT NUMBER. NOT_UNITS already refuses
    it as a unit because it is painted on half the fleet - but that same
    ubiquity is exactly what makes it evidence of WHAT the car is. A crop that
    reads "4715" and "911" is a numbered emergency vehicle just as plainly as
    one that reads "4715" and "POLICE", and before this it produced no trail at
    all, because rule U needs an agency and 911 gave it none.

    It maps to "police" rather than to a kind of its own so that a car read as
    911 at one camera and POLICE at the next lands in the SAME rule-U key -
    two names for one fleet would silently prevent the very link this is for.
    Lowest precedence: a real agency word always wins. The third return value
    is the word actually READ ("POLICE", "POLIISI", "911"), so the markings row
    can say 911 rather than claim POLICE was on the car.
    """
    # 🚨 REPORT THE WHOLE PHRASE THAT WAS READ, NOT ONLY THE WORD MATCHED.
    #
    # His catch, 2026-09-25: a Chicago patrol car whose door plainly reads
    # CHICAGO POLICE was published with markings of just "POLICE". The OCR had
    # read "HICAGO POLICE" at 0.999 - the C clipped by the crop edge - and this
    # function kept only the token it recognised. The department name is the
    # single most identifying thing written on a patrol car, and this row
    # exists to say what is READ off the photograph.
    #
    # The confidence floor is what keeps it honest. At 0.999 a reader can check
    # the phrase against the picture; the 0.62 reads this file also sees
    # ("POUICG", "Potiae", "331i0d") would turn the row into noise and teach
    # people to ignore the one line that carries the evidence.
    #
    # ⚠️ AS READ, INCLUDING THE CLIPPED LETTER. "HICAGO POLICE" is what the
    # photograph shows - the C really is outside the crop - and quietly
    # correcting it to CHICAGO would be inventing a letter that was never seen.
    # 🚨 AN EXACT WORD BEATS A FUZZY ONE, WHATEVER ORDER THE TABLE IS IN.
    # His van read POLIS at 1.00 and was published as POLIISI. Both are in the
    # table (Finland is bilingual and its cars carry both), and difflib scores
    # POLIS against POLIISI at 0.833 - over the 0.8 fuzz threshold - so the
    # fuzzy entry matched too, tied on every other term, and won purely by
    # sitting earlier in the dict. Printing a word the car does not carry is
    # exactly what this row must never do, so exactness is now part of the
    # ranking rather than an accident of iteration order.
    FULL_PHRASE_MIN = 0.9
    best, score, seen, words, phrase, exact = None, 0.0, None, 0, None, False
    for txt, sc, _ in items:
        if sc < MIN_TEXT:
            continue
        c = clean(txt)
        for ph, kind in AGENCY.items():
            n = _phrase_match(c, ph)
            if not n:
                continue
            ex = all(part in c for part in ph.split())
            if (n, ex, sc) > (words, exact, score):
                best, score, seen, words, exact = kind, sc, ph, n, ex
                tidy = " ".join(c.split())
                phrase = (tidy if (sc >= FULL_PHRASE_MIN
                                   and ph in tidy and len(tidy) > len(ph))
                          else None)
    if best:
        return best, score, (phrase or seen)
    for txt, sc, box in items:
        # Same placement test a unit number gets: a caption burned along the
        # frame edge saying 911 is the camera talking, not the car.
        if sc >= MIN_TEXT and re.search(r"(?<!\d)911(?!\d)", txt) and not CAPTION.search(txt):
            seen = "911"
            score = max(score, sc)
    return ("police" if seen else None), score, seen


def city_of(items: list, place: str | None = None,
            lat=None, lon=None) -> str | None:
    """Whose fleet it is: "City Of Linden", or the town painted beside the
    agency word when the camera's own town CONFIRMS it.

    The second rule is what the SEATTLE POLICE bug exposed: the livery said
    SEATTLE POLICE and the only thing published was the agency, so the most
    identifying words on the car were thrown away. The town is not taken on the
    recogniser's word - "TTLEPOLICE" would otherwise publish a car belonging to
    the town of Ttle. It is only used when it matches the town the camera is
    already known to be in, which makes it corroborated rather than read.
    """
    for txt, sc, _ in items:
        c = clean(txt)
        m = re.search(r"(?:CITY|TOWN|VILLAGE|COUNTY) OF ([A-Z ]{3,})", c)
        if m and sc >= 0.5:
            return m.group(0).title()
    town = (place or "").split(",")[0].strip()
    if len(town) < 4 and lat is not None:
        # 🚨 A MOVING CAMERA HAS NO TOWN, BUT THE SIGHTING HAS COORDINATES.
        # A dashcam node carries no place, so the livery town had nothing to
        # be checked against and went out uncorroborated - measured, a Chicago
        # patrol car published as "HICAGO POLICE". The
        # position was there all along; places.near turns it into a town, from
        # a cache so the pipeline is not paying a second per sighting.
        town = (places.known(lat, lon)[0] or "").strip()
    if len(town) < 4:
        return None
    up = clean(town)
    for txt, sc, _ in items:
        if sc < MIN_TEXT:
            continue
        c = clean(txt)
        for word in AGENCY:
            if not c.endswith(word) or len(c) <= len(word):
                continue
            prefix = c[:-len(word)].strip()
            if len(prefix) >= 4 and _word_match(prefix, up):
                return town
    return None


#: How many digits a fleet number may have. 🚨 ONE CONSTANT, USED BY BOTH THE
#: GUARD AND THE EXTRACTOR, because they disagreed and it cost a perfect read.
#:
#: His catch, 2026-09-25: a patrol car with 12020 plainly painted on the roof
#: published no markings at all. PaddleOCR had read "12020" at confidence 1.00 -
#: the single cleanest read in the whole store - it sat mid-crop so the caption
#: and edge tests both passed it, and then the extractor threw it away, because
#: `\d{2,4}` with a no-digit-either-side lookaround cannot match a FIVE digit
#: number. The guard on the line above allowed up to five. The two bounds were
#: written separately, they drifted by one, and the failure was silent: every
#: five-digit fleet number this network has ever seen was deleted after being
#: read correctly.
#:
#: ⚠️ Roof numbers are the one marking that identifies an individual car rather
#: than a department, so this is exactly the reading the markings row exists to
#: carry - and 12020 is a real number on a real car, not a guess.
MAX_UNIT_DIGITS = 5
BIG_DIGITS_PX = 22
#: Photos whose number is the camera's own caption, seen by eye (sighting ids).
CAPTION_NUMBER = {35767295}


def units_of(items: list, size=None) -> list[tuple[str, float]]:
    out, zeros = [], []
    w, h = (size or (0, 0))
    for txt, sc, box in items:
        if sc < MIN_TEXT or len(re.findall(r"\d", txt)) > MAX_UNIT_DIGITS:
            continue
        if CAPTION.search(txt) or len(txt.strip()) > 6:
            continue
        # 🚨 A ROOF NUMBER IS AT THE TOP OF THE CROP. THAT IS WHERE ROOFS ARE.
        #
        # This used to refuse the top and bottom 12% outright, on the reasoning
        # that "captions are burned along the FRAME's edge". True of a frame,
        # false of a CROP: what this function reads is a tight box around one
        # vehicle, so the top of it is the roof - and a roof number is the only
        # marking that identifies an individual car rather than a department.
        #
        # His catch, 2026-09-26 (a Finnish patrol van, POLIS on the door, 207 on
        # the roof, no markings row at all): OCR read "-207" at confidence 1.00
        # at y=12 in a 200x173 crop. The cut was 20.8, so a perfect read of the
        # most valuable marking on the car was discarded for being 9 pixels too
        # high. Every overhead traffic camera - which is most of this network -
        # puts roof numbers in exactly that band.
        #
        # ⚠️ WHAT A BURNED-IN CAPTION ACTUALLY LOOKS LIKE IS A BANNER: it spans
        # the picture and hugs the very edge. So both have to be true before the
        # text is refused for its position, and a narrow number near the top is
        # read as what it is. The caption REGEX and the 6-character length guard
        # are untouched and still carry the cases they were measured on
        # ("911 at SR-665", "EXIT 422B", "9:06").
        # ⚠️ FLUSH AGAINST THE EDGE IS THE TELL, AND WIDTH ALONE MISSED IT.
        # Relaxing this to "wide AND near an edge" (for the roof number above)
        # let a NARROW caption back in: measured on the Ceresco sighting the
        # same day, OCR read the camera's own banner "Ceresco NE" at y=0..10 in
        # a 104px crop - only 20% of the width, so the banner test did not fire.
        # That one carried no bare number and was caught by the length guard,
        # but "77" or "4821" burned into the same corner would have published
        # as a unit number.
        #
        # A burned-in caption is DRAWN FLUSH to the frame: its box starts at 0
        # or ends at the height. A roof number sits inside the crop - the
        # Finnish van's was at y=12 of 173. So touching the edge is refused on
        # its own, and the banner test stays for wide strips that sit just
        # inside it.
        if h and w:
            touches = box[1] <= 2 or box[3] >= h - 2
            wide = (box[2] - box[0]) >= 0.45 * w
            near = box[1] < 0.05 * h or box[3] > 0.95 * h
            if touches or (wide and near):
                continue
        for m in re.finditer(r"(?<!\d)(\d{2,%d})(?!\d)" % MAX_UNIT_DIGITS, txt):
            n = m.group(1)
            if n in NOT_UNITS:
                continue
            # Two digits are a unit number only when that is ALL the text says
            # and the recogniser is sure; "28" inside a longer read is a fragment.
            if len(n) == 2 and not (txt.strip() == n and sc >= 0.9):
                continue
            # Small zeros are guesses (6, 8, 9 and 2 look the same): keep the read
            # but mark it shaky. Checked by eye 2026-12-22 on every such read:
            # right at 25+ px tall, wrong ones all 14 px or less.
            # "00..." is 900 or 600 on a roof seen upside down.
            if n.count("0") >= 2 and (box[3] - box[1] < BIG_DIGITS_PX or sc < 0.97 or n[:2] == "00"):
                if sc >= 0.97:
                    zeros.append(n)
                sc = min(sc, MIN_VISIT_TEXT - 0.01)
            out.append((n, sc))
    # The roof says 5920, the tail clearly 5020: one is misread, so trust neither.
    return [(n, min(sc, MIN_VISIT_TEXT - 0.01) if any(
        len(z) == len(n) and sum(a != b for a, b in zip(z, n)) == 1 for z in zeros) else sc)
        for n, sc in out]


def is_phone_number(n: str, lat, lon) -> bool:
    """Is this the emergency number painted on every car, not one car's number?

    112 across Europe (the handset icon beside it reads as a leading 0 or 4), and
    in Spain 091/092 plus Madrid's 28x plate code on every national police car.
    """
    if lat is None or lon is None or not (34 <= lat <= 72 and -25 <= lon <= 45):
        return False
    if n in ("112", "0112", "4112", "6112"):
        return True
    spain = lat < 44 and lon < 4.5
    return spain and (n in ("091", "0091", "1091", "092", "0092")
                      or bool(re.fullmatch(r"2[0-9]0", n)))


def joins_visits(n: str, score: float) -> bool:
    """Is this read good enough to say two separate visits were one car?"""
    return score >= MIN_VISIT_TEXT      # units_of() already lowered small two-zero reads


def km(a, b) -> float:
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * 6371 * math.asin(math.sqrt(h))


def region_of(f: dict) -> str:
    place = f.get("place") or ""
    if "," in place:
        return place.rsplit(",", 1)[1].strip().lower().replace(" ", "-")
    return f"cell{int(f['lat'])}_{int(f['lon'])}"


# Words that do not contradict each other: a STATE POLICE car cropped to POLICE,
# a trooper's car that also says HIGHWAY PATROL. 911 says nothing about who.
_STATE = {"state police", "trooper", "highway patrol", "public safety"}


def agencies_clash(a: dict, b: dict) -> bool:
    """Do two markings name two different agencies?"""
    x, y = (m["agency"] if m["agency_word"] != "911" else None for m in (a, b))
    if not x or not y or x == y:
        return False
    return not ({x, y} <= _STATE | {"police"} and ({x, y} & _STATE))


def _town(m: dict) -> str | None:
    return re.sub(r"^(city|town|village) of ", "", m["city"].lower()) if m["city"] else None


def same_car(fa: dict, ma: dict, fb: dict, mb: dict) -> bool:
    """Two solid reads of one 4-5 digit number: is it one car?"""
    ta, tb = _town(ma), _town(mb)
    if agencies_clash(ma, mb) or (ta and tb and ta != tb):
        return False
    if km((fa["lat"], fa["lon"]), (fb["lat"], fb["lon"])) <= MAX_KM:
        return True
    return bool(ma["agency"] and ma["agency"] == mb["agency"] and ta and ta == tb)


def number_groups(rows: list, marks: dict) -> list[list]:
    """Split the solid reads of one number into cars. Everyone in a group is
    checked against its FIRST read for distance and against all for a clash."""
    groups: list[list] = []
    for f in sorted(rows, key=lambda f: f["ts"]):
        m = marks[f["id"]]
        for g in groups:
            if same_car(g[0], marks[g[0]["id"]], f, m) and not any(
                    agencies_clash(marks[x["id"]], m) or
                    (_town(m) and _town(marks[x["id"]]) not in (None, _town(m))) for x in g):
                g.append(f)
                break
        else:
            groups.append([f])
    return groups


def group_reason(n: str, group: list, marks: dict) -> str:
    """The marks that agree, in words a reader can check on the photos."""
    cams = {}
    for f in group:             # two agencies can list one camera twice: count the spot once
        if not any(km((f["lat"], f["lon"]), (c["lat"], c["lon"])) < 0.1 for c in cams.values()):
            cams[f["node_id"]] = f
    out = [f"the same number {n} is read on all {len(group)} photos" if len(group) > 2
           else f"the same number {n} is read on both photos"]
    if len(cams) > 1:
        c = list(cams.values())
        far = max(km((a["lat"], a["lon"]), (b["lat"], b["lon"])) for a in c for b in c) / 1.609
        out.append(f"{len(cams)} cameras within {max(1, math.ceil(far))} mile"
                   f"{'s' if far > 1 else ''}")
    else:
        out.append("same camera")
    ag = [(marks[f["id"]]["agency_word"] or "").upper() for f in group]
    ag = [a for a in ag if a]
    if ag:
        out.append(f"{max(sorted(set(ag)), key=ag.count)} read on "
                   + ("each" if len(ag) == len(group) else f"{len(ag)} of {len(group)}"))
    else:
        out.append("no agency word readable")
    towns = {marks[f["id"]]["city"] for f in group} - {None}
    if len(towns) == 1:
        out.append(f"painted town {towns.pop()}")
    return ", ".join(out)


def is_burned_date(n: str, box, size, ts) -> bool:
    """14/11 burned into the bottom of a frame on 14 November reads as "1411"."""
    if len(n) != 4 or not ts or not size or not size[1]:
        return False
    if 0.2 * size[1] < (box[1] + box[3]) / 2 < 0.8 * size[1]:
        return False
    for h in (-12, 0, 12):      # the camera's own clock is local
        d = time.gmtime(ts + h * 3600)
        if n in (f"{d.tm_mday:02d}{d.tm_mon:02d}", f"{d.tm_mon:02d}{d.tm_mday:02d}"):
            return True
    return False


class DSU:
    def __init__(self): self.p = {}
    def find(self, x):
        self.p.setdefault(x, x)
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]; x = self.p[x]
        return x
    def union(self, a, b): self.p[self.find(a)] = self.find(b)


def marking_of(f: dict, items: list) -> dict:
    """What one crop's OCR read says about the vehicle, as the markings row prints it.

    One function for both callers - the full nightly link and the fast lane
    (fast.py), which marks a sighting the minute it is confirmed - so the two can
    never disagree about what a read means. `f` needs place, lat, lon and size.
    """
    agency, asc, agency_word = agency_of(items)
    city = city_of(items, f.get("place"), f.get("lat"), f.get("lon"))
    plain = items if agency else [
        t for t in items if not is_burned_date(re.sub(r"\D", "", t[0]), t[2], f.get("size"), f.get("ts"))]
    units = [u for u in units_of(plain, f.get("size"))
             if not is_phone_number(u[0], f.get("lat"), f.get("lon"))]
    unit = max(units, key=lambda u: u[1]) if units else None
    parts = []
    # The WORD that was read, not the fleet it implies: a crop whose only
    # evidence is "911" must not print "POLICE" as though the word were on
    # the car. The markings row exists to be checked against the photo.
    if agency: parts.append((agency_word or agency).upper())
    # 🚨 "STATE POLICE" WITHOUT THE STATE IS HALF AN ANSWER. Michigan State
    # Police and Illinois State Police are different forces, and the row is
    # supposed to identify a vehicle. The state comes from where the
    # sighting HAPPENED, which is corroboration rather than a guess - and
    # if that is unknown the row simply says STATE POLICE, as before.
    if agency in ("state police", "trooper", "highway patrol") and not city:
        st = (places.known(f.get("lat"), f.get("lon")) or (None, None))[1]
        if st:
            parts.append(st)
    if city: parts.append(city)
    # 🚨 A NUMBER READ OFF A CAR IS KEPT WHETHER OR NOT THE AGENCY WORD WAS
    # READ TOO (his call, 2026-09-23: "numbers on cars even not plates
    # should be searchable").
    #
    # This used to throw the number away unless the same crop also read
    # POLICE or SHERIFF, on the reasoning that "4228" alone might be the
    # road sign behind the car. But the sign case is already handled where
    # it belongs - by WHERE the text sits in the frame (CAPTION, the
    # top/bottom edge test in units_of), which is the actual discriminator.
    # Requiring the agency word on top of that was a second, blunter filter
    # that mostly deleted true readings: 25 numbers discarded against 13
    # kept, and four of the discards had POLIISI in the crop all along.
    #
    # What changes is the WORDING, not the confidence. With an agency word
    # it is a "unit"; without one it is a "number", because that is exactly
    # what is known - a number painted on a published government vehicle.
    # The photograph is on the row either way, so a reader can check it.
    # A shaky read names the wrong car (5061 published as "unit 5001"), so it is
    # kept for same-visit linking below but never printed.
    if f.get("id") in CAPTION_NUMBER:
        unit = None
    if unit and joins_visits(*unit):
        parts.append(f"unit {unit[0]}" if agency else f"number {unit[0]}")
    # Colours only ride along with something READ. On their own they are a
    # k-means guess on a night crop ("black/brown" for a white Explorer) and
    # a markings row that says only that would teach readers to ignore it.
    # No colours: measured 2026-09-12, k-means called a black-and-white
    # Austin unit "green/silver" (windshield sunshade) - a wrong colour in
    # the panel teaches readers to ignore the row that carries the number.
    return {"agency": agency, "agency_sc": asc, "city": city,
            "agency_word": agency_word,
            "unit": unit, "text": " · ".join(parts) if parts else None}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--show", type=int, default=10)
    args = ap.parse_args()

    feats = json.load(open(DATA / "features.json"))
    ocr = json.load(open(DATA / "ocr.json"))
    embs = np.load(DATA / "embeddings.npy")
    by_id = {f["id"]: f for f in feats}

    # ---- per-sighting markings -------------------------------------------
    marks = {f["id"]: marking_of(f, ocr.get(str(f["id"]), [])) for f in feats}


    dsu = DSU()
    why = defaultdict(list)          # id -> reasons
    conf = defaultdict(float)

    # ---- rule N: the same solid 4-5 digit number near by --------------------
    by_num = defaultdict(list)
    for f in feats:
        u = marks[f["id"]]["unit"]
        if u and len(u[0]) >= 4 and joins_visits(*u):
            by_num[u[0]].append(f)
    n_links = 0
    for n, rows in by_num.items():
        for group in number_groups(rows, marks):
            if len(group) < 2:
                continue
            text = group_reason(n, group, marks)
            for f in group:
                dsu.union(group[0]["id"], f["id"])
                why[f["id"]].append(text)
                conf[f["id"]] = max(conf[f["id"]], min(0.9, 0.5 + 0.4 * marks[f["id"]]["unit"][1]))
                n_links += 1

    # ---- rule U: unit number -----------------------------------------------
    by_key = defaultdict(list)
    for f in feats:
        m = marks[f["id"]]
        if m["unit"] and m["agency"]:
            by_key[(region_of(f), m["agency"], m["unit"][0])].append(f)
    u_links = 0
    for (region, agency, n), group in by_key.items():
        if len(group) < 2:
            continue
        group.sort(key=lambda f: f["ts"])
        # Good reads all join the first good read; a shaky one only joins the
        # sighting just before it at the same camera, in the same visit.
        good = [f for f in group if len(n) < 4 and joins_visits(n, marks[f["id"]]["unit"][1])]
        anchor = good[0] if good else None
        last_at = {}
        pairs = []
        for f in group:
            prev = last_at.get(f["node_id"])
            if prev and f["ts"] - prev["ts"] <= VISIT_GAP_S:
                pairs.append((prev, f))
            last_at[f["node_id"]] = f
            if (anchor and f is not anchor and len(n) < 4 and joins_visits(n, marks[f["id"]]["unit"][1])
                    and km((anchor["lat"], anchor["lon"]), (f["lat"], f["lon"])) <= MAX_KM):
                pairs.append((anchor, f))
        for a, b in pairs:
            dsu.union(a["id"], b["id"])
        for f in {x["id"]: x for p in pairs for x in p}.values():
            m = marks[f["id"]]
            if len(n) >= 4 and why[f["id"]]:
                continue            # rule N already said why
            _ev = (m.get("agency_word") or agency).upper()
            what = (f"unit number {n}" if joins_visits(*m["unit"])
                    else "the same hard-to-read number")
            why[f["id"]].append(f"{what} read on the photo ({m['unit'][1]:.2f}), "
                                f"{_ev} livery, {region.replace('-', ' ').title()}")
            conf[f["id"]] = max(conf[f["id"]], min(0.9, 0.5 + 0.4 * m["unit"][1]))
            u_links += 1

    # ---- rule S: same camera, still there ----------------------------------
    by_node = defaultdict(list)
    for f in feats:
        by_node[f["node_id"]].append(f)
    s_links = 0
    for node, rows in by_node.items():
        rows.sort(key=lambda f: f["ts"])
        for a, b in zip(rows, rows[1:]):
            if b["ts"] - a["ts"] >= STAY_GAP_S:
                continue
            sim = float(embs[a["emb"]] @ embs[b["emb"]])
            if sim < SIM_STAY:
                continue
            dsu.union(a["id"], b["id"])
            mins = (b["ts"] - a["ts"]) / 60
            why[b["id"]].append(f"the same camera saw a matching vehicle {mins:.0f} min earlier "
                                f"(image similarity {sim:.2f}), so it had not left")
            conf[b["id"]] = max(conf[b["id"]], min(0.85, 0.4 + 0.5 * (sim - SIM_STAY) / (1 - SIM_STAY)))
            if not why[a["id"]]:
                why[a["id"]].append("first of a run of sightings of one vehicle at this camera")
                conf[a["id"]] = max(conf[a["id"]], 0.6)
            s_links += 1

    # ---- groups -> tags ------------------------------------------------------
    groups = defaultdict(list)
    for f in feats:
        if f["id"] in dsu.p:
            groups[dsu.find(f["id"])].append(f)
    tags = []
    named = {}
    for root, members in groups.items():
        if len(members) < 2:
            continue
        members.sort(key=lambda f: f["ts"])
        unit_keys = [(region_of(f), marks[f["id"]]["agency"] or "number", marks[f["id"]]["unit"][0])
                     for f in members if marks[f["id"]]["unit"]
                     and (marks[f["id"]]["agency"] or (len(marks[f["id"]]["unit"][0]) >= 4
                                                       and joins_visits(*marks[f["id"]]["unit"])))]
        if unit_keys:
            # sorted(): max() over a bare set breaks ties in hash order, which
            # changes every process, so a tie renamed the group on each run.
            r, a, n = max(sorted(set(unit_keys)), key=unit_keys.count)
            # Without a trustworthy read the number does not name one car.
            solid = any(marks[f["id"]]["unit"] and marks[f["id"]]["unit"][0] == n
                        and joins_visits(*marks[f["id"]]["unit"]) for f in members)
            name = (f"u:{r}:{a.replace(' ', '-')}:{n}" if solid
                    else f"s:{members[0]['node_id']}:{members[0]['id']}")
        else:
            name = f"s:{members[0]['node_id']}:{members[0]['id']}"
        if name in named:           # two cars, one number, one state
            name += f":{members[0]['id']}"
        named[name] = members
        for f in members:
            tags.append({"id": f["id"], "tag": name, "conf": round(conf[f["id"]] or 0.6, 2),
                         "why": "; ".join(why[f["id"]]) or "part of a run of matching sightings"})

    markings = [{"id": i, "text": m["text"]} for i, m in marks.items() if m["text"]]
    # 🚨 SAY WHICH ROWS WERE JUDGED, NOT ONLY WHICH ONES GOT A MARKING.
    # A row that HAD a marking under the old rules and gets none under the new
    # ones is never named in this file, so apply.py used to leave the old value
    # in place for ever and the column quietly held two generations of guess.
    # That is how a Seattle car stayed labelled STATE POLICE after the rules
    # that produced the label were replaced. "considered" lets apply.py clear
    # exactly the rows this run looked at and decided had nothing to say.
    json.dump({"rev": REV, "markings": markings, "tags": tags,
               "considered": [f["id"] for f in feats]},
              open(DATA / "tags.json", "w"), indent=0)

    n_ag = sum(1 for m in marks.values() if m["agency"])
    n_un = sum(1 for m in marks.values() if m["unit"])
    cams = {f["node_id"] for f in feats}
    multi = [(k, v) for k, v in named.items() if len({f['node_id'] for f in v}) > 1]
    print(f"{len(feats)} sightings from {len(cams)} cameras")
    print(f"agency word read on {n_ag} ({100 * n_ag / len(feats):.0f}%), "
          f"unit number on {n_un} ({100 * n_un / len(feats):.0f}%), markings written for {len(markings)}")
    print(f"links: {n_links} by near number, {u_links} by unit number, {s_links} same-camera stays")
    print(f"groups: {len(named)} (covering {len(tags)} sightings); "
          f"{len(multi)} span more than one camera - those are the real trails")
    for k, v in sorted(named.items(), key=lambda kv: -len(kv[1]))[:args.show]:
        cams_ = len({f['node_id'] for f in v})
        span = (v[-1]["ts"] - v[0]["ts"]) / 3600
        print(f"  {len(v):4d} sightings  {cams_} cam  {span:6.1f} h  {k}  "
              f"[{marks[v[0]['id']]['text']}]")


if __name__ == "__main__":
    main()
