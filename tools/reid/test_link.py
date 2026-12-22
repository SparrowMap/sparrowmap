"""The trail rules, as cases a reader can check against a photograph.

    python tools/reid/test_link.py

No test framework on purpose: this runs in either venv, next to the pipeline,
and the point is that the rules stay checkable after somebody changes them.
Every case is a crop the recogniser could plausibly produce.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import link  # noqa: E402

H = 200


def mid(t, s=0.95):
    """Text painted on the car: in the middle of the frame."""
    return [t, s, [40, 80, 90, 100]]


def edge(t, s=0.95):
    """Text burned along the frame edge: the camera talking, not the car.

    A real caption is a BANNER - it spans the picture and hugs the edge. Both
    of those are what gets it refused; being merely high up does not, or every
    roof number would go with it.
    """
    return [t, s, [0, 2, 199, 14]]


def roof(t, s=1.0):
    """A number painted on the ROOF: high in a tight crop, but narrow.

    His catch 2026-09-26 - a Finnish van read "-207" at 1.00 at y=12 in a
    200x173 crop and the old top-12% cut threw it away.
    """
    return [t, s, [83, 12, 141, 54]]


CASES = [
    # name,                items,                                       trails?
    ("number + POLICE",    [mid("4715"), mid("POLICE")],                True),
    # 911 is an agency signal, never a unit number (his call 2026-09-23)
    ("number + 911",       [mid("4715"), mid("911")],                   True),
    ("number + 911 + word", [mid("4715"), mid("911"), mid("POLICE")],   True),
    ("911 alone",          [mid("911")],                                False),
    ("number alone",       [mid("4715")],                               False),
    # a caption that happens to contain 911 is not a car marking
    ("911 in a caption",   [mid("4715"), edge("911 at SR-665")],        False),
    ("road sign",          [mid("4715"), mid("EXIT 422B")],             False),
    ("real word beats 911", [mid("4715"), mid("911"), mid("SHERIFF")],  True),
    ("911 read too weakly", [mid("4715"), mid("911", 0.40)],            False),
    ("Finnish livery",     [mid("522"), mid("POLIISI")],                True),
    # 🚨 FIVE DIGITS. His catch 2026-09-25: a roof number read at 1.00
    # produced no markings at all, because the guard allowed five digits and
    # the extractor matched at most four. Both are MAX_UNIT_DIGITS now.
    ("five-digit roof no.", [mid("12020"), mid("POLICE")],              True),
    ("five digits alone",  [mid("12020")],                              False),
    # A roof number is at the top of the crop because that is where roofs are.
    ("roof number + livery", [roof("-207"), mid("POLIS")],              True),
]

#: The agency a livery is published as, and the town beside it. His catch
#: 2026-09-23: a Seattle patrol car was published as STATE POLICE.
#: (items, camera's place, expected agency, expected town)
AGENCY_CASES = [
    ([mid("SEATTLEPOLICE")], "Seattle, Washington",  "police",       "Seattle"),
    ([mid("SEATILEPOLICE")], "Seattle, Washington",  "police",       "Seattle"),
    # a mangled prefix must not invent the town of Ttle
    ([mid("TTLEPOLICE")],    "Seattle, Washington",  "police",       None),
    # the town is corroborated by the camera, never taken on the read alone
    ([mid("SEATTLEPOLICE")], "Columbus, Ohio",       "police",       None),
    ([mid("SEATTLEPOLICE")], None,                   "police",       None),
    # a real state car still reads as one
    ([mid("STATEPOLICE")],   "Lansing, Michigan",    "state police", None),
    ([mid("HIGHWAYPATROL")], None,                   "highway patrol", None),
    # damage the fuzz exists for
    ([mid("POLCE")],         None,                   "police",       None),
    ([mid("OSHERIFF")],      None,                   "sheriff",      None),
    ([mid("CITY OF LINDEN")], "Linden, Michigan",    None,           "City Of Linden"),
]


def main() -> int:
    bad = 0
    for name, items, want in CASES:
        agency, _, word = link.agency_of(items)
        units = link.units_of(items, (H, H))
        unit = max(units, key=lambda u: u[1]) if units else None
        parts = []
        if agency:
            parts.append((word or agency).upper())
        if unit:
            parts.append(f"unit {unit[0]}" if agency else f"number {unit[0]}")
        got = bool(unit and agency)
        ok = got == want
        bad += not ok
        print(f"{'ok  ' if ok else 'FAIL'} {name:22s} {' / '.join(parts) or '-':24s} "
              f"trail={'yes' if got else 'no':3s} want={'yes' if want else 'no'}")
    for items, place, want_agency, want_town in AGENCY_CASES:
        agency, _, _ = link.agency_of(items)
        town = link.city_of(items, place)
        ok = agency == want_agency and town == want_town
        bad += not ok
        print(f"{'ok  ' if ok else 'FAIL'} {items[0][0]:16s} @ {str(place):20s} "
              f"agency={str(agency):14s} town={str(town):15s} "
              f"want {want_agency} / {want_town}")

    # 911 in the markings must never read as a unit number
    assert "911" not in [u[0] for u in link.units_of([mid("911")], (H, H))], \
        "911 must never be a unit number"
    # A five-digit fleet number must SURVIVE the extractor and six must not:
    # the guard and the regex have to agree, which is what MAX_UNIT_DIGITS is for.
    assert [u[0] for u in link.units_of([mid("12020", 1.0)], (H, H))] == ["12020"], (
        "a five-digit fleet number must be kept")
    assert not link.units_of([mid("123456", 1.0)], (H, H)), (
        "six digits is not a fleet number")
    assert not link.units_of([edge("12020", 1.0)], (H, H)), (
        "a five-digit read on the frame edge is a caption, not a car")
    # A roof number must survive the caption test, and a real burned-in banner
    # (wide AND hard against the edge) must still be refused.
    assert [u[0] for u in link.units_of([roof("-207")], (200, 173))] == ["207"], (
        "a roof number is not a caption")
    assert not link.units_of([edge("1234")], (200, 173)), (
        "a wide banner on the frame edge is still a caption")
    # The word printed must be the word READ: POLIS is in the table and must not
    # lose to a fuzzy match on POLIISI just for being later in the dict.
    assert link.agency_of([mid("POLIS", 1.0)])[2] == "POLIS", (
        "an exact agency word must beat a fuzzy one")
    assert link.agency_of([mid("POLIISI", 1.0)])[2] == "POLIISI", (
        "POLIISI still reads as POLIISI")
    # A BARE number burned into the frame corner is a caption, not a unit -
    # narrow enough to miss the banner test, so "flush against the edge" is
    # what catches it. Measured on the Ceresco banner, 2026-09-26.
    assert not link.units_of([["77", 1.0, [123, 0, 140, 10]]], (200, 104)), (
        "a bare number flush at the top edge is a caption")
    assert not link.units_of([["4821", 1.0, [10, 0, 60, 11]]], (200, 104)), (
        "a four-digit number flush at the top edge is a caption")
    assert not link.units_of([["1432", 1.0, [10, 95, 60, 104]]], (200, 104)), (
        "a bare number flush at the bottom edge is a caption")
    # ...and the roof number, which sits INSIDE the crop, still survives.
    assert [u[0] for u in link.units_of([["-207", 1.0, [83, 12, 141, 54]]],
                                        (200, 173))] == ["207"], (
        "a roof number inside the crop is not a caption")
    # Numbers read by eye 2026-12-22: these reads were false trails.
    for n, sc in (("5001", 0.79), ("1002", 1.0), ("0140", 0.98), ("1000", 1.0), ("151", 0.76)):
        assert not link.joins_visits(*link.units_of([[n, sc, [40, 80, 90, 94]]], (H, H))[0]), f"{n} must not join separate visits"
    assert not link.joins_visits(*link.units_of([["006", 1.0, [59, 43, 109, 81]]], (H, H))[0])     # 900 upside down
    two = [["5920", 0.88, [55, 50, 110, 72]], ["5020", 0.997, [78, 122, 99, 133]]]
    assert not any(link.joins_visits(*u) for u in link.units_of(two, (H, H)))
    # ...but roof-size digits are read right, zeros and all
    assert link.joins_visits(*link.units_of([["5000", 1.0, [40, 80, 90, 109]]], (H, H))[0])
    for n, sc in (("3856", 0.92), ("5032", 0.89), ("104", 0.85), ("8705", 1.0)):
        assert link.joins_visits(n, sc), f"{n} is a good read"
    assert link.is_phone_number("0112", 65.0, 25.5) and link.is_phone_number("280", 40.4, -3.7)
    assert not link.is_phone_number("108", 65.0, 25.5) and not link.is_phone_number("4112", 30.3, -97.7)
    # The published text names a number only when the read is solid.
    f = {"place": "Austin, Texas", "lat": None, "lon": None, "size": (H, H)}
    text = lambda *items: link.marking_of(f, list(items))["text"]  # noqa: E731
    assert text(mid("5001", 0.79), mid("POLICE")) == "POLICE"
    assert text(mid("5001", 1.0), mid("POLICE")) == "POLICE"
    assert text(mid("5001", 1.0)) is None
    assert text(mid("3856", 0.92), mid("POLICE")) == "POLICE · unit 3856"
    assert text(mid("3856", 0.92)) == "number 3856"
    # Rule N: a solid 4-5 digit number within 50 miles is one car (2026-12-22).
    def car(items, lat=30.27, lon=-97.74, ts=0, size=(H, H)):
        f = {"id": id(items), "node_id": str(lat), "place": None, "lat": None, "lon": None, "size": size, "ts": ts}
        return dict(f, lat=lat, lon=lon), link.marking_of(f, items)
    a, near, far = car([mid("3824")]), car([mid("3824"), mid("POLICE")], 30.3), car([mid("3824"), mid("POLICE")], 40.0)
    sher = car([mid("3824"), mid("SHERIFF")], 30.3)
    town = [mid("3824"), mid("POLICE"), mid("CITY OF LINDEN")]
    assert link.same_car(*a, *near) and not link.same_car(*a, *far) and not link.same_car(*near, *far)
    assert not link.same_car(*near, *sher) and link.same_car(*a, *sher)
    assert link.same_car(*car(town), *car(list(town), 40.0))
    assert not link.same_car(*car(town), *car([mid("3824"), mid("TOWN OF FENTON")]))
    assert not link.agencies_clash(car([mid("STATE POLICE")])[1], car([mid("POLICE")])[1])
    rows = [a, near, sher]
    assert [len(g) for g in link.number_groups([r[0] for r in rows], {r[0]["id"]: r[1] for r in rows})] == [2, 1]
    # 14/11 burned into the bottom of a frame on 14 November is a date
    nov14 = 1794684370
    assert car([["1411", 0.9, [100, 165, 180, 190]]], ts=nov14)[1]["unit"] is None
    assert car([mid("1411")], ts=nov14)[1]["unit"] and car([["1411", 0.9, [100, 165, 180, 190]]], ts=nov14 + 9e6)[1]["unit"]
    total = len(CASES) + len(AGENCY_CASES)
    print(f"\n{total - bad}/{total} pass")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
