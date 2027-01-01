"""The reviewer API: serve the pending pool, cast verdicts, manage tokens.

The pool is the review pen (mirror.REVIEW): sub-resolution, plate-less crops of
government CANDIDATES that a human has to confirm before they reach the map -
his own camera's ambiguous calls (parked at ingest) and contributors' calls
that were not clearly-marked enough to auto-publish (parked by box_puller). A
reviewer confirms the real ones onto the map and rejects the rest; every verdict
is audited under their name and is reversible.

The hub wires HTTP routes to these functions and enforces who may call them
(a valid reviewer token for the queue/verdict, the operator secret for token
management). Nothing here trusts the caller on its own.
"""

from __future__ import annotations

import base64
import io
import json
import secrets
import time
from pathlib import Path
from typing import Optional

from PIL import Image

import db
import fullhold
import mirror
import snapshot
import review_auth
from core import CONFIG, EVIDENCE, HELD, SNAPS


def _pen_meta(sid: int) -> dict:
    mp = mirror.REVIEW / f"{sid}.json"
    if mp.exists():
        try:
            return json.loads(mp.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def fullres_keep(node_id: str, ids) -> list[int]:
    """Of the ids a phone says it still HOLDS, the ones it must keep holding.

    🚨 2026-10-13: every phone-camera police sighting published in the week
    before (7 of 7 fixed, 16 of 17 drive) kept the 200px preview with the plate
    band painted out. The phone guessed how long to hold its clear crop (1 h,
    48 entries) and a review lands 2.6 h after capture at the median and up to
    6.9 days later. A busy road pushed 48 entries out in about 15 minutes.

    So the phone no longer guesses: it names what it holds and the hub, which
    knows, says which are still undecided. A crop still waiting in the inbox
    (box_puller has not scored it) or in the review pen (a human has not
    answered) may yet be published; everything else can never be, and the phone
    deletes it. Published rows are not here - they are wanted, not kept.

    ⚠️ OWN NODE ONLY, same as wants_fullres_among: ids are public, and answering
    for another camera's sightings would be a government-candidate oracle.
    """
    try:
        ids = sorted({int(i) for i in ids})[:400]
    except (TypeError, ValueError):
        return []
    if not ids:
        return []
    q = ",".join("?" * len(ids))
    rows = db.connect().execute(
        f"""SELECT id FROM sightings
             WHERE node_id = ? AND id IN ({q}) AND tier != 'public'
               AND (snap_full IS NULL OR snap_full = '')""",
        (node_id, *ids)).fetchall()
    return [int(r["id"]) for r in rows
            if (mirror.INBOX / f"{r['id']}.json").exists()
            or (mirror.REVIEW / f"{r['id']}.json").exists()]


def fullres_bulk(held: dict) -> tuple[list[int], list[int]]:
    """(wanted, undecided) for a poller that holds crops of many cameras.

    One query instead of two per camera. Same guards as wants_fullres_among and
    fullres_keep: a camera is answered only about its own sightings.
    """
    owner = {}
    for node_id, ids in held.items():
        for i in list(ids)[:400]:
            try:
                owner[int(i)] = node_id
            except (TypeError, ValueError):
                continue
    want, keep, ids = [], [], sorted(owner)
    for k in range(0, len(ids), 800):
        part = ids[k:k + 800]
        rows = db.connect().execute(
            f"""SELECT id, node_id, tier, snap FROM sightings
                 WHERE id IN ({",".join("?" * len(part))})
                   AND (snap_full IS NULL OR snap_full = '')""", part).fetchall()
        for r in rows:
            sid = int(r["id"])
            if r["node_id"] != owner[sid]:
                continue
            if r["tier"] == "public":
                if r["snap"]:
                    want.append(sid)
            elif ((mirror.INBOX / f"{sid}.json").exists()
                  or (mirror.REVIEW / f"{sid}.json").exists()):
                keep.append(sid)
    return want, keep


TRIMS = mirror.REVIEW.parent / "review_trims"


def _note_trim(sid: int, box: Optional[dict]) -> None:
    """Remember a reviewer's trim, so a better picture arriving later gets it too."""
    if not box:
        return
    try:
        TRIMS.mkdir(parents=True, exist_ok=True)
        (TRIMS / f"{int(sid)}.json").write_text(json.dumps(
            {k: float(box[k]) for k in ("x", "y", "w", "h") if k in box}),
            encoding="utf-8")
    except Exception as exc:
        print(f"[review] could not note the trim of {sid}: {exc}")


def trimmed(sid: int, raw: bytes) -> bytes:
    """``raw`` cut the way the reviewer cut the small copy of this sighting.

    🚨 WITHOUT THIS A TRIM IS UNDONE. A reviewer cuts a person out of the small
    crop, and minutes later the camera answers want_full with the same picture
    uncut. The box is fractions, so it lands in the same place on the larger one.
    """
    p = TRIMS / f"{int(sid)}.json"
    if not p.exists():
        return raw
    return tighten(raw, json.loads(p.read_text(encoding="utf-8")))


def _score(meta: dict, row: Optional[dict]) -> Optional[float]:
    if meta.get("score") is not None:
        return meta["score"]
    head = meta.get("head") or {}
    if head.get("conf") is not None:
        return head["conf"]
    return (row or {}).get("vclass_conf")


def head_rejected(meta: dict) -> bool:
    """Did the trained head already rule this crop out?

    🚨 THE PEN WAS SHOWING HUMANS CARS THE MODEL HAD ALREADY DISMISSED.
    Contributor crops are parked here by box_puller, which used to admit
    anything CLIP's bare argmax called a marked class - even when the head had
    scored it and said no. The head's number was written into the `why` string
    the reviewer reads, and then ignored by the gate that put it there. 477 of
    485 live pen items arrived that way from one browser contributor, CLIP at
    ~0.50 against a head at ~0.00, and a queue full of ordinary cars reads as
    the classifier getting worse rather than as a filter that was never applied.

    Both numbers must be present to hide anything. A score without its operating
    point is not a judgement, and this box cannot load the head to supply one -
    so an item that does not carry its own threshold is SHOWN, not hidden.
    Failing towards a human looking at an extra car is the safe direction; the
    opposite failure hides a real patrol unit for ever.
    """
    h = meta.get("head") or {}
    # A near miss was parked ON PURPOSE because it scored under the bar - see
    # box_puller.NEAR_MISS_FLOOR. Hiding it here again would put it straight
    # back in the pile nobody works, which is the bug that parked it.
    # A random check (box_puller.draw_p) is under the bar by definition.
    if h.get("near_miss") or h.get("draw"):
        return False
    conf, thr = h.get("conf"), h.get("threshold")
    if conf is None or thr is None:
        return False
    try:
        return float(conf) < float(thr)
    except (TypeError, ValueError):
        return False


def bot_rejected(meta: dict) -> bool:
    """Did the review bot hide this card? (tools/review_bot.py, live mode only.)

    Same pile as head_rejected, same safety: the card stays in the pen with its crop, and a
    person who opens "Show the rejected ones" sees the bot's reason and can overrule it. A card
    the public REPORTED is never hidden - that question was put to a person.
    """
    b = meta.get("bot") or {}
    return b.get("verdict") == "not" and not meta.get("reported")


# --- cards only the operator may answer (2027-01-01) ---------------------------------------------
# His ask: a sighting whose driving-camera label the review bot rejected goes to HIS review before it
# can go public (an ordinary SUV reached the map that way), and a wrong rejection can be restored,
# "through his approve, never straight public". Both are the same thing: the card goes (back) into
# the pen marked `owner_only`, and nobody but the operator sees it or can answer it.

def sees_held_for_owner(reviewer: dict) -> bool:
    return is_operator(reviewer) or bool(reviewer.get("hand_minted"))


def bot_said_no(sid: int, row: Optional[dict]) -> bool:
    """Did the review bot reject this sighting, with no answer from the operator since?"""
    meta = _pen_meta(sid)
    if meta.get("owner_only") or bot_rejected(meta):
        return True
    return ((row or {}).get("decided_by") == "bot" and (row or {}).get("reviewed") == "retracted")


def _write_meta(sid: int, meta: dict) -> None:
    """By rename: a pen file box_puller wrote is root's, and the hub may replace it, not write in it."""
    mp = mirror.REVIEW / f"{int(sid)}.json"
    tmp = mp.with_name(f".{mp.name}.{secrets.token_hex(4)}.tmp")
    tmp.write_text(json.dumps(meta, indent=1), encoding="utf-8")
    tmp.replace(mp)


def hold_for_owner(sid: int, row: dict, how: str, why: str, photo: Optional[bytes] = None) -> bool:
    """Put this sighting in front of the operator, and nobody else. Publishes nothing.

    `how` = "label" (a camera operator said police, the bot had said no) or "restored". The pen's
    own crop is kept when it is still there; otherwise `photo` is shrunk to pen size. False = there
    is no picture to judge by, so there is nothing to ask him.
    """
    sid = int(sid)
    meta = _pen_meta(sid)
    if meta and (mirror.REVIEW / f"{sid}.jpg").exists():
        if meta.get("owner_only"):
            return True
        if meta.get("bot"):
            meta["bot_was"] = meta.pop("bot")
    else:
        if not photo:
            return False
        try:
            crop = snapshot.subres_from_stored(photo)
        except Exception:
            return False
        node = db.node(row.get("node_id") or "") or {}
        if not mirror.review_write(sid, crop, {
                "ts": row.get("ts"), "node_id": row.get("node_id") or "",
                "node_name": node.get("name") or "a camera",
                "vclass": row.get("was_vclass") or row.get("vclass"), "body": row.get("body")}):
            return False
        meta = dict(_pen_meta(sid), remade=True)
    if head_rejected(meta):
        meta["head"] = dict(meta["head"], near_miss=True)      # or the head's own filter hides it
    meta.update(owner_only=how, bot_released=time.time(), why=why)
    _write_meta(sid, meta)
    db.unreview_sighting(sid)
    return True


def unhold(sid: int) -> None:
    """The camera operator took the label back: the card goes back to where the bot had put it."""
    meta = _pen_meta(sid)
    if meta.get("owner_only") != "label":
        return
    if meta.get("remade"):
        _delete_pen(sid)
        db.review_sighting(sid, "retracted")
        return
    for k in ("owner_only", "bot_released"):
        meta.pop(k, None)
    if meta.get("bot_was"):
        meta["bot"] = meta.pop("bot_was")
    _write_meta(sid, meta)


def restore(reviewer: dict, sid: int, photo: Optional[bytes], ip: str = "") -> dict:
    """A rejection was wrong: back to the operator's own review. Never straight to the map."""
    if not sees_held_for_owner(reviewer):
        return {"ok": False, "error": "operator only"}
    sid = int(sid)
    row = db.sighting(sid)
    if not row:
        return {"ok": False, "error": "this sighting is no longer in the database"}
    if row.get("tier") == "public":
        return {"ok": False, "error": "it is already on the map"}
    if not hold_for_owner(sid, row, "restored", "you restored this one from the rejections", photo):
        return {"ok": False, "error": "there is no picture of it left to review"}
    db.audit("review:restored", str(sid), actor=reviewer.get("label") or "reviewer", ip=ip)
    return {"ok": True, "id": sid}


def _group_root(sid: int, meta: dict, metas: dict) -> Optional[int]:
    """The card this one is a look-alike of, if the review bot grouped it and the lead card is
    still in front of a person. Otherwise None, and the card is shown on its own.

    Grouping (tools/review_bot.py, live mode): a fixed camera that shows a near-identical vehicle
    again and again is looking at something PARKED, and asking a person about each frame of it
    is the "same parked work truck" he complained about. The bot marks the repeats `same` and
    names the first one as the lead; the queue shows the lead with a count, and the answer given
    to the lead settles the group (see _settle_group).

    Fails OPEN, towards a person seeing the card: the lead has gone, the lead is itself hidden,
    the card was reported by the public - any of those and the card is an ordinary card again.
    """
    b = meta.get("bot") or {}
    if b.get("verdict") != "same" or meta.get("reported"):
        return None
    try:
        root = int(b.get("root"))
    except (TypeError, ValueError):
        return None
    lead = metas.get(root)
    if lead is None or root == sid:
        return None
    if head_rejected(lead) or bot_rejected(lead) or (lead.get("bot") or {}).get("verdict") == "same":
        return None
    return root


def _group_members(root: int) -> list[int]:
    out = []
    if not mirror.REVIEW.exists():
        return out
    for jp in mirror.REVIEW.glob("*.json"):
        try:
            sid = int(jp.stem)
        except ValueError:
            continue
        b = (_pen_meta(sid).get("bot") or {})
        if b.get("verdict") == "same" and str(b.get("root")) == str(root) and sid != root:
            out.append(sid)
    return out


def _settle_group(root: int, call: str, who: str, ip: str = "") -> int:
    """A person answered the lead card of a look-alike group; deal with the rest of it.

    "not": the repeats are the same parked vehicle, so they go the way the lead went. Each is
    recorded as the BOT's act (`review:bot_reject` by `bot`, decided_by='bot'), never as the
    reviewer's: the person looked at one card, and the audit must not say they looked at twelve.

    Anything else (cop, gov): the repeats are released back into the ordinary queue, one by
    one. Publishing is a person's click per sighting, and a look-alike of a confirmed patrol
    car is still its own sighting.
    """
    n = 0
    for sid in _group_members(root):
        if call == "not":
            _delete_pen(sid)
            try:
                db.review_sighting(sid, "retracted")
                c = db.connect()
                c.execute("UPDATE sightings SET decided_by='bot' WHERE id=?", (sid,))
                c.commit()
            except Exception:
                pass
            db.audit("review:bot_reject", str(sid), actor="bot", ip="")
        else:
            mp = mirror.REVIEW / f"{sid}.json"
            try:
                meta = json.loads(mp.read_text(encoding="utf-8"))
                meta.pop("bot", None)
                # So the bot does not file it under a new lead on its next pass: a person
                # just said this vehicle IS police, and each of its sightings is theirs to call.
                meta["bot_released"] = time.time()
                # By rename: a pen file box_puller wrote is root's, and the hub runs as sparrow,
                # which may replace it (it owns the directory) but not write into it.
                tmp = mp.with_name(f".{mp.name}.{secrets.token_hex(4)}.tmp")
                tmp.write_text(json.dumps(meta, indent=1), encoding="utf-8")
                tmp.replace(mp)
            except Exception:
                pass
        n += 1
    return n


def queue(reviewer: dict, scope: str = "pool", limit: int = 60,
          rejected: bool = False) -> dict:
    """Pending pool items this reviewer may see, newest first.

    `rejected=True` returns ONLY the items the trained head threw out - the
    pile the normal queue hides.

    🚨 THIS IS WHERE A MISSED PATROL CAR WOULD BE. The filter is right: a
    reviewer seeing an extra car costs seconds, and hiding a real patrol unit
    defeats the project, so the default queue stays filtered. But held-out
    recall is about 86%, so roughly one government vehicle in seven lands in
    this pile - and until now there was no way to look at it. A filter nobody
    can audit is a filter nobody should trust.

    They are returned SEPARATELY rather than merged in. Mixing them would lose
    the one fact that matters about them: the classifier already said no, and
    the reviewer is second-guessing it deliberately rather than working a queue.
    """
    allowed = reviewer.get("nodes")            # None = all nodes
    if not mirror.REVIEW.exists():
        return {"items": [], "count": 0, "hidden": 0}
    items = []
    hidden = 0
    metas = {}
    for jp in mirror.REVIEW.glob("*.json"):
        try:
            metas[int(jp.stem)] = _pen_meta(int(jp.stem))
        except ValueError:
            continue
    alike: dict = {}
    held_too = sees_held_for_owner(reviewer)
    for sid, meta in metas.items():
        if meta.get("owner_only") and not held_too:
            continue
        # A look-alike the review bot grouped under a lead card: counted on the lead, not shown.
        root = _group_root(sid, meta, metas)
        if root is not None:
            alike[root] = alike.get(root, 0) + 1
            continue
        row = db.sighting(sid) if hasattr(db, "sighting") else None
        node_id = meta.get("node_id") or (row or {}).get("node_id") or ""
        node_name = meta.get("node_name")
        if not node_name and node_id:
            nd = db.node(node_id)
            node_name = (nd or {}).get("name")
        # 'own' scope, or a pool token that names specific nodes, filters here.
        #
        # ⚠️ SCOPE IS APPLIED BEFORE THE HEAD FILTER ON PURPOSE. It used to be
        # counted after, so `hidden` included other people's cameras and a
        # single-camera volunteer was told hundreds of their crops were held
        # back when almost none of them were theirs. A number about someone
        # else's cameras is worse than no number.
        if allowed is not None and node_id not in allowed:
            continue
        # ⚠️ "MINE" HAS TO KEEP MEANING MINE FOR A POOL-SCOPED REVIEWER.
        # A camera key now grants the pool (see review_auth.identify), so
        # `allowed` is None for it and this filter would pass everything -
        # "my queue" would quietly become the whole network's queue. own_nodes
        # is the camera the key belongs to, and it is what "mine" means.
        mine_only = reviewer.get("own_nodes") or allowed
        if scope == "mine" and mine_only is not None and node_id not in mine_only:
            continue
        by_bot = bot_rejected(meta)
        was_rejected = head_rejected(meta) or by_bot
        if was_rejected:
            hidden += 1
        if was_rejected != bool(rejected):
            continue
        items.append({
            "id": sid, "node_id": node_id,
            "node_name": node_name or "a camera",
            "score": _score(meta, row),
            "ts": meta.get("ts") or (row or {}).get("ts"),
            "crop": f"/api/rv/crop/{sid}",
            "rejected": was_rejected,
            "near_miss": bool((meta.get("head") or {}).get("near_miss")),
            "draw": bool((meta.get("head") or {}).get("draw")),
            "threshold": (meta.get("head") or {}).get("threshold"),
            # 🚨 A FLAG THE REVIEWER CANNOT SEE IS STILL A BLACK HOLE.
            # park_reported writes `why` into the pen meta under a comment
            # saying it is "shown to the reviewer as the reason this is in
            # front of them", and this function never returned it - so a public
            # flag arrived looking exactly like a fresh candidate. The reviewer
            # then answered the question the card appeared to ask ("is this a
            # government vehicle?") instead of the one that was actually put
            # ("somebody says this is wrong, and here is why"). Routing the
            # report into the pen was only half the fix.
            "reported": bool(meta.get("reported")),
            "report_reason": meta.get("report_reason") or "",
            "why": meta.get("why") or "",
            "owner_only": meta.get("owner_only") or "",
            # The review bot's ruling and its reason, so the rejected pile says WHY.
            "bot": ((meta.get("bot") or {}).get("reason") or "bot") if by_bot else "",
            # People standing in the crop (sparrow_content/daily/officers.py --pen --mark): officers on foot at a
            # stop or a scene = the news-station shot Matthew asked for 12-20. Shown and put first.
            "on_foot": meta.get("on_foot") or 0,
            "persons": meta.get("persons") or 0,
        })
    for it in items:
        # How many look-alikes ride on this card's answer. Shown, so the reviewer knows.
        it["alike"] = alike.get(it["id"], 0)
    if rejected:
        # 🚨 NEWEST-FIRST IS THE WRONG ORDER FOR AN AUDIT.
        # 89% of this pile scores below 0.01 - the head was not hesitating, it
        # was certain. Confirming a 0.0002 teaches nothing and changes no
        # decision, so a reviewer working newest-first spends their attention
        # on the least informative crops in the set. He did 60 that way and
        # found nothing, which was the expected outcome and therefore weak
        # evidence.
        #
        # The only crops where a miss can plausibly hide are the ones the head
        # nearly accepted. Highest score first puts those on top: ten of them
        # say more about whether the filter is safe than sixty from the floor,
        # and they are also the labels worth having, because a confirmed
        # negative next to the threshold moves the boundary and one at 0.0002
        # does not.
        items.sort(key=lambda x: x.get("score") or 0.0, reverse=True)
    else:
        # Newest first, except cards with people standing in them go on top (Matthew 12-20: "i just approved some
        # sightings with cops standing outside their cars, i want more like that").
        items.sort(key=lambda x: (x.get("on_foot") or 0, x.get("ts") or 0), reverse=True)
    # `hidden` is reported rather than swallowed. A filter that silently shrinks
    # a queue is indistinguishable from a queue that is genuinely empty, and
    # this one is capable of hiding hundreds of items at once.
    return {"items": items[:limit], "count": len(items), "hidden": hidden}


def crop_bytes(sid: int) -> Optional[bytes]:
    """The picture a reviewer judges by, and the one a confirmation publishes.

    🚨 THE ORIGINAL FIRST, THE 200px PEN COPY ONLY AS A FALLBACK.
    Both callers want the best picture that exists: the reviewer deciding
    whether this is a patrol car, and `_publish`, which attaches whatever this
    returns as the published photograph. Reading the pen copy meant every
    confirmed sighting on the map was a 200px thumbnail of a car - the operator
    marked one from the road and got a picture too small to show what he had
    just seen - and the reviewer was judging livery at the same size.
    Sub-resolution is a rule about PLATES on vehicles nobody has vouched for;
    applying it to the government candidate itself destroyed the record.

    core.EVIDENCE holds the full-resolution original for exactly as long as the
    decision is outstanding, and only at home. When it is not there - a mirror,
    a swept candidate, a reported item parked by `park_reported` - the pen copy
    is still correct and still what gets used.
    """
    for p in (EVIDENCE / f"{int(sid)}.jpg", mirror.REVIEW / f"{int(sid)}.jpg"):
        if p.exists():
            try:
                return p.read_bytes()
            except Exception:
                continue
    return None


def contributed(reviewer: dict) -> dict:
    """What this reviewer's camera(s) have actually contributed.

    🚨 AN EMPTY QUEUE HAS TO READ AS SUCCESS, NOT AS A BROKEN PAGE.
    A volunteer opens their review link and, most of the time, correctly sees
    nothing: the head rejected everything their camera caught, which is the
    normal and desirable outcome. "Nothing waiting for review" next to a blank
    screen reads as "this doesn't work", and the person who just installed a
    camera concludes their camera is not working either.

    So the empty state gets to say what the camera HAS done. These are counts,
    never rows - no plate, no image, nothing about any individual vehicle. A
    contributor is told the size of their contribution, not shown the traffic.
    """
    allowed = reviewer.get("nodes")          # None = pool scope = the whole network
    conn = db.connect()
    if allowed is None:
        where, args = "1=1", ()
    else:
        nodes = [n for n in allowed if n]
        if not nodes:
            return {"scope": "own", "cameras": 0, "sightings": 0, "published": 0}
        where = "node_id IN (%s)" % ",".join("?" * len(nodes))
        args = tuple(nodes)
    row = conn.execute(
        f"SELECT COUNT(*) AS n, "
        f"SUM(CASE WHEN tier='public' THEN 1 ELSE 0 END) AS pub, "
        f"COUNT(DISTINCT node_id) AS cams "
        f"FROM sightings WHERE {where}", args).fetchone()
    return {
        "scope": "pool" if allowed is None else "own",
        "cameras": int(row["cams"] or 0),
        "sightings": int(row["n"] or 0),
        "published": int(row["pub"] or 0),
    }


def is_trusted(reviewer: dict) -> bool:
    """May this reviewer see the retracted-photo shelf?

    Pool scope, which today is one token. The other reviewers are 'own'-scoped
    volunteers who may only see their own camera.

    🔑 WHY THIS GATE AND NOT AN OPERATOR ONE. A mirror deliberately has NO
    operator surface - mirror.route_allowed 404s /review and /api/operator
    outright, on the argument that a disabled review page is still a review
    page to find a bug in. Adding an operator route here to reach these photos
    would reopen exactly that. The gate reuses an existing, audited, revocable
    mechanism instead of cutting a new hole.

    🚨 IT USED TO SAY `scope == "pool"` AND THAT STOPPED BEING SAFE.
    The reasoning above rested on a sentence that is no longer true - "pool
    scope, which today is one token". Pool review is now self-service: any
    camera owner can take a pool token, because a crowd-labelling queue only
    the operator can reach is not a crowd. The old justification was that a
    pool reviewer "can already see every crop and publish or retract anything,
    so showing them these photographs grants no power they did not hold" - and
    that is still true of PUBLISHING. It is not true of DELETION. These are
    photographs of sightings the map has already withdrawn; the shelf exists to
    clear them, and deletion is the one action here that cannot be undone by
    another reviewer. Handing that to every signup after a viral week is not a
    trade anyone chose.

    So trust follows WHO MINTED THE TOKEN, not what it is scoped to.
    `created_by="self"` is the self-service door; anything else was issued by
    the operator by hand.
    """
    return (reviewer.get("nodes") is None
            and reviewer.get("scope") == "pool"
            and (reviewer.get("created_by") or "") != "self")


def retracted(reviewer: dict) -> dict:
    """Photographs still on disk for sightings the map no longer claims."""
    if not is_trusted(reviewer):
        return {"items": [], "count": 0}
    out = []
    for r in db.retracted_with_photo():
        if not (SNAPS / Path(str(r["snap"])).name).exists():
            continue          # row remembers a file that is already gone
        node = db.node(r.get("node_id") or "") or {}
        out.append({
            "id": r["id"], "ts": r.get("ts"),
            "retracted_at": r.get("reviewed_at"),
            "node_name": node.get("name") or "a camera",
            "vclass": r.get("vclass"), "why": r.get("vclass_why"),
            "photo": f"/api/rv/retracted/photo/{r['id']}",
        })
    return {"items": out, "count": len(out)}


def delete_retracted_photo(reviewer: dict, sid: int, ip: str = "") -> dict:
    """Delete the leftover photograph of a retracted sighting.

    Row reference first, file second - see db.clear_snap. The sighting itself
    is kept: the vehicle really did pass, and deleting the row would replace
    one wrong claim with another. Only the picture goes.
    """
    if not is_trusted(reviewer):
        return {"ok": False, "error": "not permitted"}
    row = db.sighting(int(sid))
    if not row or row.get("reviewed") != "retracted":
        return {"ok": False, "error": "not a retracted sighting"}
    name = db.clear_snap(int(sid))
    if not name:
        return {"ok": False, "error": "no photo to delete"}
    try:
        (SNAPS / Path(name).name).unlink(missing_ok=True)
    except Exception:
        pass                  # reference is already cleared; an orphan file is tidy-up
    db.audit("retracted:photo_delete", str(sid),
             actor=reviewer.get("label") or "reviewer", ip=ip)
    return {"ok": True, "id": int(sid)}


def retracted_photo_bytes(reviewer: dict, sid: int) -> Optional[bytes]:
    if not is_trusted(reviewer):
        return None
    row = db.sighting(int(sid))
    if not row or row.get("reviewed") != "retracted" or not row.get("snap"):
        return None
    p = SNAPS / Path(str(row["snap"])).name
    if not p.exists():
        return None
    try:
        return p.read_bytes()
    except Exception:
        return None


def park_reported(sid: int, row: dict, reason: str = "") -> bool:
    """Put a publicly-flagged sighting in front of a human.

    🚨 A FLAG THAT ONLY REACHES A TABLE IS A BLACK HOLE.
    /api/report wrote a `reports` row and stopped. The only reader was the
    OPERATOR queue, which is local-only and does not exist on a public mirror
    at all - so on the live site every public flag landed somewhere nothing
    running on that machine could display. Six real reports sat unresolved,
    four of them "not a government vehicle": the public correctly telling us a
    car was wrong, into a void.

    Parking it in the pen puts it in the reviewer app beside everything else,
    and the existing verdict path already does the right thing from there:
    "not a cop" calls db.review_sighting(sid, "retracted"), which demotes the
    row to private, drops the plate text, and resolves the flags.

    Note what is deliberately NOT recorded here: no `head` verdict. The queue
    filter hides an item only when it has both a score and a threshold, so an
    item with neither is always shown - which is what a human flag deserves.
    A model already had its say on this vehicle and a person is disagreeing.
    """
    if not row or row.get("tier") != "public":
        return False
    jp = mirror.REVIEW / f"{int(sid)}.json"
    if jp.exists():
        return False                      # already queued; a second flag is not a second job
    snap = row.get("snap")
    if not snap:
        return False
    src = SNAPS / Path(str(snap)).name
    if not src.exists():
        return False
    try:
        crop = snapshot.subres_from_stored(src.read_bytes())
    except Exception:
        return False
    node = db.node(row.get("node_id") or "") or {}
    return bool(mirror.review_write(int(sid), crop, {
        "ts": row.get("ts"),
        "node_id": row.get("node_id") or "",
        "node_name": node.get("name") or "a camera",
        "vclass": row.get("vclass"),
        "body": row.get("body"),
        "reported": True,
        "report_reason": reason,
        # Shown to the reviewer as the reason this is in front of them. It is
        # the public's claim, attributed as such - not the model's.
        "why": f"flagged by the public: {db.REPORT_REASONS.get(reason, reason)}",
    }))


def _flags(sid: int) -> list:
    try:
        return db.reports_for(int(sid), open_only=True) or []
    except Exception:
        return []


def _flag_reason(sid: int) -> str:
    f = _flags(sid)
    if not f:
        return ""
    return db.REPORT_REASONS.get(f[0].get("reason") or "", f[0].get("reason") or "")


def _flag_note(sid: int) -> str:
    for f in _flags(sid):
        if f.get("note"):
            return str(f["note"])[:500]
    return ""


def hold_photo(sid: int, row: dict, reason: str = "") -> bool:
    """Take a published photograph off the map NOW, before anyone reviews it.

    🚨 CLEARING THE COLUMN IS NOT TAKING IT DOWN. `/snap/<name>` serves any file
    in SNAPS by name, with no reference to the row - that is precisely how the
    retracted-photo shelf came to exist. So a hold MOVES the file into core.HELD,
    which no route serves, and only then clears `snap`. Reference-first would
    leave a window where the row says nothing and the URL still answers.

    📌 Why this one reason acts before a human does. Every other flag is a claim
    about a VEHICLE, and being wrong about a vehicle for a few hours is
    correctable. This one is a claim about a PERSON who did not ask to be on the
    map - the arm on the wheel of the car alongside, a face through a window, a
    watch. The harm accrues while the queue waits, and the queue is measured in
    hours. Failing towards nobody seeing the photograph is the recoverable
    direction; the opposite failure is not recoverable at all.

    It is a hold and never a delete. The flag may be mistaken, and the stored
    original is the only thing a full-quality crop can be cut from - cropping
    the pen's 200px copy instead would permanently degrade a photograph that
    turned out to be fine.

    ⚠️ ABUSE IS REAL AND ACCEPTED. Anyone can flag, so anyone can strip photos
    (rate-limited to 20/hr per IP). A reviewer restores or crops them back, and
    the sighting itself - dot, class, time - never moves. A recoverable outage
    beats an unrecoverable leak. If it is ever used as a weapon the answer is to
    require a token for this reason, not to stop holding.
    """
    if not row:
        return False
    name = row.get("snap")
    if not name or row.get("snap_held"):
        return False              # nothing served, or already held
    name = Path(str(name)).name
    src = SNAPS / name
    if not src.exists():
        # The row points at a file that is gone: nothing is being served, so
        # there is nothing to hold. Clear the reference so the queue is not
        # given an item whose photograph can never be shown.
        db.set_snap_held(int(sid), None, None)
        return False
    try:
        HELD.mkdir(parents=True, exist_ok=True)
        dst = HELD / name
        if dst.exists():
            dst.unlink()          # a previous hold of the same file; the source wins
        src.replace(dst)          # move, not copy - a copy leaves the original served
    except Exception as exc:
        print(f"[review] could not hold photo for {sid}: {exc}")
        return False
    db.set_snap_held(int(sid), name, None)
    db.audit("photo:held", str(sid), actor="public", ip="")
    return True


def may_fix(reviewer: dict, row: dict) -> bool:
    """May this reviewer work on this held photograph at all?

    Same node rule as the pen: a pool token sees everything, an 'own' token sees
    only its own cameras. Read from the sighting row rather than pen meta,
    because a held photo has no pen card of its own.
    """
    allowed = reviewer.get("nodes")
    if allowed is None:
        return True
    return (row or {}).get("node_id") in allowed


def held_queue(reviewer: dict) -> dict:
    """Photographs held off the map, waiting for someone to look.

    Items carry `photo`, which is the ORIGINAL - the full-quality file, held but
    not destroyed. That is the whole reason it is kept: a crop cut from the pen's
    200px copy would permanently shrink a photograph the flag turned out to be
    wrong about.
    """
    allowed = reviewer.get("nodes")
    rows = db.held_photos(None if allowed is None else list(allowed))
    out = []
    for r in rows:
        name = Path(str(r.get("snap_held") or "")).name
        if not name or not (HELD / name).exists():
            continue              # row remembers a file that is already gone
        out.append({
            "id": r["id"], "ts": r.get("ts"), "held_at": r.get("held_at"),
            "node_id": r.get("node_id") or "",
            "node_name": r.get("node_name") or "a camera",
            "vclass": r.get("vclass"),
            "body": r.get("body"), "color": r.get("color"),
            # The newest OPEN flag, in the flagger's own words where they left
            # any. A reviewer who cannot see what was objected to is guessing at
            # which part of the frame to cut, and a wrong guess here publishes
            # the complaint again.
            "reason": _flag_reason(r["id"]),
            "note": _flag_note(r["id"]),
            "photo": f"/api/rv/held/photo/{r['id']}",
            # Restoring UNTOUCHED is the only action that puts the exact flagged
            # pixels back, so the page hides that button unless the token may.
            "may_restore": is_trusted(reviewer),
        })
    return {"items": out, "count": len(out)}


def held_photo_bytes(reviewer: dict, sid: int) -> Optional[bytes]:
    row = db.sighting(int(sid))
    if not row or not row.get("snap_held") or not may_fix(reviewer, row):
        return None
    p = HELD / Path(str(row["snap_held"])).name
    if not p.exists():
        return None
    try:
        return p.read_bytes()
    except Exception:
        return None


def _drop_file(directory: Path, name: Optional[str], except_id: int) -> None:
    """Unlink a photograph, unless another live sighting still points at it."""
    if not name:
        return
    name = Path(str(name)).name
    if db.snap_referenced_elsewhere(name, int(except_id)):
        return
    try:
        (directory / name).unlink(missing_ok=True)
    except Exception:
        pass


def fix_photo(reviewer: dict, sid: int, action: str,
              box: Optional[dict] = None, ip: str = "") -> dict:
    """Rule on a held photograph: crop it back, restore it whole, or destroy it.

    🔑 THE ASYMMETRY IS DELIBERATE. Cropping and deleting are open to any
    reviewer who may touch the camera; restoring UNTOUCHED needs a trusted
    token. Both of the open actions can only ever make the map show LESS of the
    person who complained - `tighten` cannot pan, zoom or reach back to the
    original frame, and delete removes the picture entirely while the sighting
    itself stays. Restoring is the single action that puts the exact flagged
    pixels back in public, so it is the single one that is gated.

    Making this queue easy to work in the private direction and hard to work in
    the public one is the only arrangement where opening it to volunteers is not
    a way to overrule the person in the photograph.
    """
    sid = int(sid)
    action = (action or "").lower()
    who = reviewer.get("label") or "reviewer"
    row = db.sighting(sid)
    if not row or not row.get("snap_held"):
        return {"ok": False, "error": "no held photo"}
    if not may_fix(reviewer, row):
        return {"ok": False, "error": "not your camera"}
    held_name = Path(str(row["snap_held"])).name
    src = HELD / held_name

    if action == "delete":
        db.set_snap_held(sid, None, None)
        _drop_file(HELD, held_name, sid)
        db.audit("photo:deleted", str(sid), actor=who, ip=ip)
        return {"ok": True, "id": sid, "action": "delete"}

    if action == "restore":
        if not is_trusted(reviewer):
            return {"ok": False, "error": "restoring an untouched photo is "
                                          "limited to an operator-issued token"}
        if not src.exists():
            db.set_snap_held(sid, None, None)
            return {"ok": False, "error": "the held file is gone"}
        try:
            SNAPS.mkdir(parents=True, exist_ok=True)
            src.replace(SNAPS / held_name)
        except Exception as exc:
            return {"ok": False, "error": f"could not restore: {exc}"}
        db.set_snap_held(sid, None, held_name)
        db.audit("photo:restored", str(sid), actor=who, ip=ip)
        return {"ok": True, "id": sid, "action": "restore"}

    if action == "crop":
        if not src.exists():
            db.set_snap_held(sid, None, None)
            return {"ok": False, "error": "the held file is gone"}
        try:
            raw = src.read_bytes()
        except Exception as exc:
            return {"ok": False, "error": f"could not read the photo: {exc}"}
        cropped = tighten(raw, box)
        if cropped == raw:
            # 🚨 SAY SO RATHER THAN PUBLISHING THE FLAGGED PICTURE.
            # tighten() returns the input untouched when the box is missing,
            # degenerate, full-frame or unparseable - which is right for the pen,
            # where the fallback is the crop the reviewer was already happy with.
            # Here the fallback would be re-publishing the exact photograph
            # somebody complained about, dressed as a fix. That is a restore, and
            # a restore is gated, so it cannot happen by accident through this door.
            return {"ok": False, "error": "that box did not change the photo - "
                                          "drag a smaller one"}
        try:
            name = f"{int(row.get('ts') or time.time())}_{secrets.token_hex(4)}.jpg"
            SNAPS.mkdir(parents=True, exist_ok=True)
            (SNAPS / name).write_bytes(cropped)
        except Exception as exc:
            return {"ok": False, "error": f"could not write the crop: {exc}"}
        db.set_snap_held(sid, None, name)
        # Only now is the original expendable: the map is already serving the
        # cropped file, so an unlink that fails leaves a held orphan, not a gap.
        _drop_file(HELD, held_name, sid)
        db.audit("photo:cropped", str(sid), actor=who, ip=ip)
        return {"ok": True, "id": sid, "action": "crop", "snap": name}

    return {"ok": False, "error": "unknown action"}


def may_touch(reviewer: dict, sid: int) -> bool:
    """May this reviewer see or rule on this pen item?

    🚨 SCOPE HAS TO BE CHECKED ON EVERY ACCESS, NOT JUST ON THE LISTING.
    `queue()` filters an 'own'-scoped reviewer down to their own cameras, and
    that was the only place the check existed - so a token scoped to one camera
    could still fetch, publish or reject any other camera's crop simply by
    naming its id. Ids are sequential and appear next to sightings on the public
    map, so guessing one is not a feat. A pool token is unrestricted by design.
    """
    allowed = reviewer.get("nodes")
    meta = _pen_meta(sid)
    if meta.get("owner_only") and not sees_held_for_owner(reviewer):
        return False
    if allowed is None:                       # pool scope: the whole queue
        return True
    node_id = meta.get("node_id")
    if not node_id:
        row = db.sighting(sid) if hasattr(db, "sighting") else None
        node_id = (row or {}).get("node_id") or ""
    return node_id in allowed


def _delete_pen(sid: int) -> None:
    (mirror.REVIEW / f"{sid}.jpg").unlink(missing_ok=True)
    (mirror.REVIEW / f"{sid}.json").unlink(missing_ok=True)
    # 🚨 AND THE UNREDACTED ORIGINAL, ON EVERY VERDICT.
    # This function is the one path every outcome funnels through - confirm,
    # confirm-as-gov, reject, and the orphan-clearing branch - which is exactly
    # why the deletion belongs here rather than beside any one of them. The
    # justification for holding a full-resolution plate at all is that somebody
    # is about to look; the moment they have, it expires. `_publish` has
    # already taken its copy through crop_bytes by the time it calls this.
    (EVIDENCE / f"{sid}.jpg").unlink(missing_ok=True)


def tighten(raw: bytes, box: Optional[dict]) -> bytes:
    """Cut the published photo down to the rectangle a reviewer dragged.

    🚨 IT CAN ONLY EVER REMOVE PIXELS. The box arrives as four fractions of the
    image the reviewer was looking at, and every one is clamped into [0,1]
    before use, so the result is a sub-rectangle of the crop and nothing else.
    That is the property that makes this safe to expose to anyone with a token:
    an editor that could pan, zoom out or reach back to the original frame
    could serve pixels the sub-resolution guard and the background strip were
    put there to destroy. This cannot. The worst a malicious box does is
    publish a smaller picture.

    A too-small rectangle is IGNORED rather than honoured - under about 8% of
    either edge is a mis-drag or a stray tap, and silently publishing a
    forty-pixel smear as the evidence for a claim is worse than publishing the
    untouched crop.

    Returns the original bytes unchanged on any failure. The photograph is
    worth more than the trim.
    """
    if not box:
        return raw
    try:
        img = Image.open(io.BytesIO(raw))
        w, h = img.size

        def frac(key, default):
            v = float(box.get(key, default))
            return min(1.0, max(0.0, v))

        x0, y0 = frac("x", 0.0), frac("y", 0.0)
        x1, y1 = min(1.0, x0 + frac("w", 1.0)), min(1.0, y0 + frac("h", 1.0))
        px0, py0 = int(round(x0 * w)), int(round(y0 * h))
        px1, py1 = int(round(x1 * w)), int(round(y1 * h))
        if (px1 - px0) < w * 0.08 or (py1 - py0) < h * 0.08:
            return raw
        if (px1 - px0) >= w and (py1 - py0) >= h:
            return raw                      # the whole thing; nothing to do
        out = io.BytesIO()
        img.convert("RGB").crop((px0, py0, px1, py1)).save(
            out, "JPEG", quality=88)
        return out.getvalue()
    except Exception as exc:
        print(f"[review] could not apply the reviewer's crop: {exc}")
        return raw


def _publish(sid: int, reviewer: dict, force_vclass: Optional[str] = None,
             crop_box: Optional[dict] = None) -> None:
    """Publish a pen item. ``force_vclass`` is the REVIEWER'S own call.

    Without it the class is inherited from whatever the model guessed, which
    makes the two buttons a single decision: a human who can see the vehicle is
    a better judge of police-versus-ordinary-government than the classifier
    that could not tell them apart, and the distinction matters - a patrol car
    and a council pickup are the same tier but not the same claim.

    ``crop_box`` is an optional tighten-only rectangle the reviewer dragged.
    """
    meta = _pen_meta(sid)
    row = db.sighting(sid) if hasattr(db, "sighting") else None
    vclass = force_vclass or meta.get("vclass") or (row or {}).get("vclass") or "gov"
    vclass = "police" if vclass == "police" else "gov"
    kind = "a patrol vehicle" if vclass == "police" else "a government vehicle"
    why = f"confirmed by reviewer {reviewer.get('label')} as {kind}"

    # Attach the pen crop as the published photo (plate-less already).
    # A public traffic camera's full-size crop of the same rectangle is held in
    # memory until this moment (fullhold.py); the reviewer's trim is fractions of
    # the picture, so it lands on the same part of the vehicle. A reported item
    # is already published and never uses it.
    node_id = str((row or {}).get("node_id") or "")
    full = None if meta.get("reported") else fullhold.get(sid, node_id)
    crop = tighten(full or crop_bytes(sid), crop_box)

    db.promote_sighting(sid, vclass, _score(meta, row), why)
    name = attach_confirmed_photo(sid, row, crop,
                           ts=meta.get("ts"),
                           node_name=meta.get("node_name") or "a camera",
                           vclass=vclass,
                           # 🚨 A REPORTED ITEM'S PEN CROP IS THE PUBLISHED FILE
                           # ITSELF (park_reported -> subres_from_stored), so it
                           # has already been stamped AND already had its
                           # background stripped. Neither is idempotent: the
                           # caption lands on top of the caption, and the strip
                           # keeps a rectangle of a rectangle. Both had to be
                           # suppressed on the same condition, and only one was.
                           stamp=not meta.get("reported"),
                           isolate=not meta.get("reported"))
    if full and name:
        db.mark_fullres(sid, name)
    elif not meta.get("reported"):
        _note_trim(sid, crop_box)
    fullhold.drop(sid, node_id)
    _delete_pen(sid)


def attach_confirmed_photo(sid: int, row: Optional[dict], crop: Optional[bytes],
                           *, ts: Optional[float] = None,
                           node_name: str = "a camera",
                           vclass: str = "police",
                           stamp: bool = True,
                           isolate: bool = True) -> Optional[str]:
    """Make ``crop`` the published photograph of an already-public sighting.

    🚨 ONE PUBLISH-A-PHOTO, BECAUSE THERE ARE NOW TWO HUMANS WHO CAN SAY YES.
    A reviewer confirms in the pen (`_publish` above) and a camera operator or
    a driver confirms at the camera (`/api/node/label`). Both are the same
    decision - a person vouched for this vehicle, so this picture becomes the
    map's picture - and the swap has three parts that are each easy to leave
    out. When this logic lived inside `_publish` the second path had none of
    them: it promoted the row and published whatever 200px thumbnail ingest had
    already stored, which is why every drive-mode and camera-labelled patrol
    car on the map is a 160-200px smudge.

    Returns the new snapshot name, or None if nothing was attached (no crop, or
    storing it failed) - in which case the row keeps the photograph it had.
    Publication itself is NOT this function's job and has already happened: a
    picture that cannot be stored must never cost the sighting its place on the
    map.
    """
    if not crop:
        return None
    snap = None
    try:
        data_url = "data:image/jpeg;base64," + base64.b64encode(crop).decode()
        # 🚨 A REPORTED ITEM IS ALREADY STAMPED. park_reported builds its
        # pen crop with subres_from_stored, i.e. from the file the map was
        # already serving, and that file was captioned when it was first
        # stored. Stamping it again lands the second caption on top of the
        # first at the same size and position, so it does not look like a
        # bug - the strip just goes darker and another layer of text is
        # burned into the evidence every time round the report-confirm
        # loop. Everything else in the pen arrives unstamped and still
        # needs one.
        snap = snapshot.store_confirmed(data_url, {
            "ts": ts or time.time(), "node_id": "review",
            "node_name": node_name,
            "tier": "public", "vclass": vclass, "watermark": "CONFIRMED"},
            stamp=stamp, isolate=isolate)
    except Exception:
        # 🚨 THE FALLBACK MUST STILL PROVE IT IS AN IMAGE.
        # It wrote whatever it was handed straight into SNAPS, which was
        # survivable while the only caller passed bytes it had just read out of
        # a stored .jpg. It is not survivable now: /api/node/label reaches this
        # from the network, and unopenable bytes would be written out as the
        # published photograph AND would delete the good one below - so a
        # corrupt upload does not merely fail, it destroys the picture it was
        # meant to improve. Caught by tools/test_fullres_on_confirm.py, which
        # is why that test hands it garbage on purpose.
        try:
            Image.open(io.BytesIO(crop)).verify()
            name = f"{int(ts or time.time())}_{secrets.token_hex(4)}.jpg"
            SNAPS.mkdir(parents=True, exist_ok=True)
            (SNAPS / name).write_bytes(crop)
            snap = name
        except Exception:
            snap = None
    if not snap:
        return None

    # 🚨 THE PHOTOGRAPH THIS REPLACES HAS TO STOP BEING SERVED.
    # This wrote the new name over the old one and left the old FILE in
    # place, and `/snap/<name>` hands out any file in SNAPS by name with no
    # reference to the row - so a reviewer who cropped a person out of a
    # published photo swapped which picture the map linked to and changed
    # nothing about what was reachable. The uncropped original stayed one
    # URL away, which is the same leak the retracted-photo shelf exists to
    # clean up after. Unlinked is not deleted.
    old = (row or {}).get("snap")
    conn = db.connect()
    conn.execute("UPDATE sightings SET snap=? WHERE id=?", (snap, sid))
    conn.commit()
    if old and Path(str(old)).name != snap:
        _drop_file(SNAPS, old, sid)
    # 🚨 TWO PATHS CAN PUBLISH A PHOTO AND ONLY ONE KNEW ABOUT THE HOLD.
    # A reported sighting is BOTH held and parked in the pen, so confirming
    # it here republished the picture while `snap_held` still pointed at the
    # held original. db.set_snap_held's own docstring says a row carrying
    # both is claiming the same picture is in two places - and it was: the
    # map served the new crop, the fix queue went on listing the item as
    # waiting, and the held file was orphaned in core.HELD with nothing left
    # to clean it up. Observed live on 45852.
    held = (row or {}).get("snap_held")
    if held:
        db.set_snap_held(sid, None, snap)
        _drop_file(HELD, held, sid)
    return snap


def verdict(reviewer: dict, sid: int, call: str, ip: str = "",
            crop_box: Optional[dict] = None) -> dict:
    sid = int(sid)
    call = (call or "").lower()
    who = reviewer.get("label") or "reviewer"
    if not may_touch(reviewer, sid):
        return {"ok": False, "error": "not your camera"}
    if call == "cop":
        # 🚨 TELL THE REVIEWER THE TRUTH IF THEIR DECISION CANNOT LAND.
        # promote_sighting now raises when the row is gone, which happens when
        # the retention sweep deletes a sighting whose card is still in the pen.
        # Returning {"ok": true} there told a person their judgement had been
        # recorded when it had been destroyed - and, worse, wrote an audit line
        # under their name saying so. The card is cleared because it is now an
        # orphan pointing at nothing, but the answer says plainly that nothing
        # was published.
        try:
            _publish(sid, reviewer, force_vclass="police",
                     crop_box=crop_box)
        except LookupError as exc:
            _delete_pen(sid)
            db.audit("review:confirm_failed", str(sid), actor=who, ip=ip)
            return {"ok": False, "id": sid, "error": str(exc),
                    "note": "this card has been cleared - the vehicle it "
                            "referred to is no longer in the database"}
        db.audit("review:confirm", str(sid), actor=who, ip=ip)
        try:
            db.record_call(sid, str(reviewer.get("id") or ""), who)      # so a reversal can reach them
        except Exception:
            pass
        _settle_group(sid, "cop", who, ip)
        return {"ok": True, "id": sid, "verdict": "cop"}
    if call == "gov":
        # 🚨 NO LONGER A PUBLISH. public_tiers is police-only (see core.py), and
        # _publish never consulted it - so this button was the one route that
        # could still put a council truck on a police map. The verdict is still
        # RECORDED, because "a human looked and said government-but-not-police"
        # is exactly the label the classifier needs to learn the difference; it
        # simply no longer reaches the public tier.
        #
        # What it used to say, and what is no longer true: "a publicly owned
        # vehicle doing public work is a public record either way". It still
        # is - it is just not what this map is FOR, and a council truck sitting
        # beside a patrol car weakens the only claim the project makes.
        _delete_pen(sid)
        db.review_sighting(sid, "confirmed_gov")
        db.audit("review:confirm_gov", str(sid), actor=who, ip=ip)
        _settle_group(sid, "gov", who, ip)
        return {"ok": True, "id": sid, "verdict": "gov",
                "note": "recorded as government but not published - the map "
                        "shows police vehicles only"}

    if call == "not":
        # Never published, so nothing to retract: drop the crop, leave the row
        # private. The verdict is logged so the call is attributable and the crop
        # can be harvested as a civilian training label at home.
        _delete_pen(sid)
        # 🚨 AND RECORD THAT A HUMAN LOOKED. Without this the row stays
        # `reviewed IS NULL`, which is exactly what backfill_pen searches for -
        # so every rejected vehicle came back to be judged again on the next
        # sweep, and a reviewer's work quietly undid itself.
        try:
            db.review_sighting(sid, "retracted")
        except Exception:
            pass
        db.audit("review:reject", str(sid), actor=who, ip=ip)
        return {"ok": True, "id": sid, "verdict": "not",
                "alike": _settle_group(sid, "not", who, ip)}
    if call == "skip":
        db.audit("review:skip", str(sid), actor=who, ip=ip)
        return {"ok": True, "id": sid, "verdict": "skip"}
    return {"ok": False, "error": "unknown verdict"}


# --- others' approvals + reversal feedback (10-17) ---------------------------
# His ask: two reviewers kept confirming non-police vehicles - "i dont think they are being nefarious.
# but we need a way to let them know to be more careful". A Cop call publishes at once (his call,
# no 2-reviewer gate), so the recovery is: he looks over OTHER people's recent approvals, 20 at a
# time, reverses the wrong ones in one go, and each reversal is shown to whoever made the call the
# next time they open /rv, with the photo, until they tap "Got it".
APPROVED_PAGE = 20
APPROVED_DAYS = 14


def is_operator(reviewer: dict) -> bool:
    """May this reviewer reverse other people's published calls?

    An operator-minted pool token (is_trusted), or a camera key for a camera listed in config
    `operator_nodes` - he reviews signed in with his own camera's key, which is the self-service
    door (created_by "self") and so is never trusted on its own.
    """
    if is_trusted(reviewer):
        return True
    ops = set(CONFIG.get("operator_nodes") or [])
    return bool(ops & set(reviewer.get("own_nodes") or ()))


def _mine(reviewer: dict, call: dict) -> bool:
    rid = call.get("reviewer_id")
    if rid:
        return rid == str(reviewer.get("id") or "")
    return (call.get("label") or "") == (reviewer.get("label") or "")


def approved(reviewer: dict, page: int = 0, size: int = APPROVED_PAGE) -> dict:
    """Recent police calls by OTHER reviewers that are still on the map, newest first, one page."""
    if not is_operator(reviewer):
        return {"ok": False, "error": "not permitted"}
    calls = [c for c in db.confirmed_calls(time.time() - APPROVED_DAYS * 86400) if not _mine(reviewer, c)]
    size = max(1, min(int(size), 60))
    pages = max(1, (len(calls) + size - 1) // size)
    page = max(0, min(int(page), pages - 1))
    items = []
    names = {}
    for c in calls[page * size:(page + 1) * size]:
        row = db.sighting(c["sid"]) or {}
        nid = row.get("node_id") or ""
        if nid not in names:
            names[nid] = (db.node(nid) or {}).get("name") or "a camera"
        items.append({"id": c["sid"], "ts": row.get("ts"), "confirmed_at": c["ts"],
                      "reviewer": c["label"] or "a reviewer", "node_name": names[nid],
                      "photo": ("/snap/" + Path(str(row["snap"])).name) if row.get("snap") else None})
    return {"ok": True, "items": items, "total": len(calls), "page": page, "pages": pages,
            "size": size, "days": APPROVED_DAYS}


def reverse(reviewer: dict, ids: list, ip: str = "") -> dict:
    """Take other reviewers' police calls back off the map, and queue a notice for each of them."""
    if not is_operator(reviewer):
        return {"ok": False, "error": "not permitted"}
    who = reviewer.get("label") or "reviewer"
    done, skipped, told = [], 0, 0
    for raw in (ids or [])[:200]:
        try:
            sid = int(raw)
        except (TypeError, ValueError):
            skipped += 1
            continue
        row = db.sighting(sid)
        if not row or row.get("tier") != "public" or row.get("reviewed") != "confirmed":
            skipped += 1                  # already reversed (another tab) or never published
            continue
        call = db.call_for(sid)
        db.review_sighting(sid, "retracted")
        try:                              # ground truth for the head; best effort, like the operator route
            from detect import bank
            bank.label_by_sighting(sid, "civilian")
        except Exception:
            pass
        if call:
            db.add_feedback(sid, call.get("reviewer_id"), call.get("label") or "", who)
            told += 1
        db.audit("review:reversed", str(sid), actor=who, ip=ip)
        done.append(sid)
    return {"ok": True, "reversed": done, "skipped": skipped, "told": told}


def feedback(reviewer: dict) -> dict:
    """This reviewer's Cop calls that someone reversed and they have not acknowledged yet."""
    rows = db.unseen_feedback(str(reviewer.get("id") or ""), reviewer.get("label") or "")
    items = []
    for f in rows:
        row = db.sighting(f["sid"]) or {}
        items.append({"fid": f["id"], "id": f["sid"], "ts": row.get("ts"), "reversed_at": f["ts"],
                      "photo": f"/api/rv/feedback/photo/{f['sid']}" if row.get("snap") else None})
    return {"items": items, "count": len(items)}


def feedback_ack(reviewer: dict, ids: list) -> dict:
    return {"ok": True, "seen": db.ack_feedback(list(ids or []), str(reviewer.get("id") or ""),
                                                reviewer.get("label") or "")}


def feedback_photo_bytes(reviewer: dict, sid: int) -> Optional[bytes]:
    """The photo of a reversed call - only to the reviewer who made it, while it is unacknowledged."""
    if not any(f["sid"] == int(sid) for f in db.unseen_feedback(str(reviewer.get("id") or ""),
                                                                 reviewer.get("label") or "")):
        return None
    row = db.sighting(int(sid))
    if not row or not row.get("snap"):
        return None
    p = SNAPS / Path(str(row["snap"])).name
    try:
        return p.read_bytes() if p.exists() else None
    except Exception:
        return None


# --- token administration (operator-gated in the hub) ----------------------
def issue_token(label: str, scope: str, nodes: Optional[list]) -> dict:
    tok = review_auth.issue(label, scope, nodes, created_by="operator")
    return {"ok": True, "token": tok, "label": label, "scope": scope,
            "nodes": nodes or []}


def revoke_token(token_id: int) -> dict:
    return {"ok": review_auth.revoke(token_id)}


def list_tokens() -> dict:
    return {"tokens": review_auth.listing()}
