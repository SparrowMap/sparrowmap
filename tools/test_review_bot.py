"""The review bot: test the TRIGGERS and the REFUSALS, not that the code imports.

    python tools/test_review_bot.py

Runs in a scratch data directory (SPARROW_DATA is read at import time). Touches no live data.

What has to hold:
  * the parked-repeat rule fires on a look-alike of a HUMAN rejection on the same fixed camera,
    and on nothing else: not another camera, not a dashcam, not after the expiry, not when a
    confirmed police look-alike is as close, not past the re-ask age, not on the bot's own word
    with no person at the root;
  * the pen model only says "not" under its bar, and never says "cop" without a confirm bar;
  * on the box the bot can only HIDE: the card stays, the row is untouched, the audit line is
    `review:bot_reject` by `bot` (never `review:reject`, which trains as a human label), a
    reported card is refused, and the card is back in front of a person through the rejected pile.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import sys
import tarfile
import tempfile
from pathlib import Path

SCRATCH = Path(tempfile.mkdtemp(prefix="sparrow_reviewbot_")).resolve()
os.environ["SPARROW_DATA"] = str(SCRATCH)

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import numpy as np                         # noqa: E402

import db                                  # noqa: E402
import review_api                          # noqa: E402
import box_publish                         # noqa: E402
from detect import review_bot as rb        # noqa: E402

fails = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global fails
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail and not ok else ""))
    fails += 0 if ok else 1


rng = np.random.default_rng(7)


def unit(v):
    v = np.asarray(v, dtype=np.float32)
    return v / np.linalg.norm(v)


def near(v, eps):
    """A vector at a chosen distance from v: eps 0.05 is a re-shot of the same parked car."""
    return unit(v + eps * unit(rng.normal(size=v.shape)))


H = 3600.0
CAM = "Public traffic camera - test [t:1]"

try:
    # ---------------------------------------------------------------- repeat rule
    truck, cruiser, other = (unit(rng.normal(size=512)) for _ in range(3))
    T0 = 1_800_000_000.0

    def fresh():
        m = rb.Memory(":memory:")
        m.add(1, CAM, T0, truck, 0.9)
        m.set_human(1, "not", "1", T0 + 600)
        return m

    m = fresh()
    r = m.repeat(CAM, near(truck, 0.05), T0 + 5 * H)
    check("fires: look-alike of a human rejection, same camera, 5 h later", bool(r) and r["root"] == 1, str(r))
    check("  and reports a similarity above the bar", bool(r) and r["sim"] >= rb.SIM_REPEAT, str(r))
    check("refuses: a different vehicle on that camera", m.repeat(CAM, other, T0 + 5 * H) is None)
    check("refuses: the same look on ANOTHER camera", m.repeat("Public traffic camera - x [t:2]", near(truck, 0.05), T0 + 5 * H) is None)
    check("refuses: after the expiry (it moved)", m.repeat(CAM, near(truck, 0.05), T0 + (rb.EXPIRE_H + 1) * H) is None)

    m = rb.Memory(":memory:")
    m.add(1, "Driving 2026-11-20", T0, truck, 0.9)
    m.set_human(1, "not", "1", T0)
    check("refuses: a dashcam / drive session has no 'same place'", m.repeat("Driving 2026-11-20", near(truck, 0.05), T0 + H) is None)

    m = rb.Memory(":memory:")
    m.add(1, CAM, T0, truck, 0.9)                         # in the pen, nobody has answered
    check("refuses: nobody has ruled on the earlier card yet", m.repeat(CAM, near(truck, 0.05), T0 + H) is None)

    # a patrol car parked at its station: confirmed, and a rejected card that looks the same
    m = rb.Memory(":memory:")
    m.add(1, CAM, T0, cruiser, 0.95); m.set_human(1, "cop", "1", T0 + 60)
    m.add(2, CAM, T0 + H, near(cruiser, 0.05), 0.95); m.set_human(2, "not", "Q", T0 + H + 60)
    check("refuses: it looks as much like a CONFIRMED unit", m.repeat(CAM, near(cruiser, 0.03), T0 + 3 * H) is None)
    m = rb.Memory(":memory:")
    m.add(1, CAM, T0, cruiser, 0.95); m.set_human(1, "cop", "1", T0 + 60)
    check("refuses: a look-alike of a confirmed unit is never a repeat", m.repeat(CAM, near(cruiser, 0.03), T0 + 3 * H) is None)

    # the chain: a truck parked for days stays known through the bot's own suppressions...
    m = fresh()
    t, sid, ok = T0, 1, True
    model = rb.Model(SCRATCH / "nope.npz")                 # no model: repeat rule only
    check("a missing model is not ok, and says why", (not model.ok) and "no model" in model.why)
    for k in range(2, 6):                                  # one sighting every 40 h, 4 times
        t += 40 * H
        e = near(truck, 0.05)
        m.add(k, CAM, t, e, 0.9)
        d = rb.judge(model, m, k, CAM, t, e, None)
        ok = ok and d["verdict"] == "not" and d["rule"] == "repeat" and d["repeat"]["root"] == 1
        m.set_bot(k, d, "shadow")
    check("chain: seen every 40 h for a week stays suppressed, rooted in the human call", ok)
    # ...but not for ever: past the re-ask age a person is asked again
    t += 40 * H
    e = near(truck, 0.05)
    m.add(9, CAM, t, e, 0.9)
    d = rb.judge(model, m, 9, CAM, t, e, None)
    check(f"re-ask: {((t - T0) / 86400):.1f} days after the human call it goes back to a person", d["verdict"] == "unsure", str(d))
    check("every decision says decided_by bot", d["decided_by"] == "bot")

    # the bot's own word, with no person at the root, proves nothing
    m = rb.Memory(":memory:")
    m.add(1, CAM, T0, truck, 0.9)
    m.set_bot(1, {"verdict": "not", "rule": "repeat", "repeat": {"sid": 77}}, "shadow")
    check("refuses: a bot ruling with no human rejection behind it", m.repeat(CAM, near(truck, 0.05), T0 + H) is None)

    # ---------------------------------------------------------------- pen model
    w = np.zeros(520); w[0] = 1.0
    np.savez(SCRATCH / "m.npz", w=w, b=0.0, mean=np.zeros(520), scale=np.ones(520),
             t_reject=0.2, t_confirm=float("nan"), sim_repeat=0.95, expire_h=72.0, reask_days=7.0)
    model = rb.Model(SCRATCH / "m.npz")
    check("model loads; confirm bar absent means None", model.ok and model.t_confirm is None and model.t_reject == 0.2, model.why)
    x_lo, x_hi = np.zeros(520), np.zeros(520)
    x_lo[0], x_hi[0] = -5.0, 9.0
    d = rb.judge(model, None, 5, CAM, T0, truck, x_lo)
    check("model: under the reject bar -> not", d["verdict"] == "not" and d["rule"] == "model", str(d))
    d = rb.judge(model, None, 5, CAM, T0, truck, x_hi)
    check("model: sky-high score and no confirm bar -> still a person's", d["verdict"] == "unsure", str(d))
    d = rb.judge(model, None, 5, CAM, T0, truck, np.zeros(7))
    check("model: wrong feature width -> unsure, never a guess", d["verdict"] == "unsure" and d["p"] is None, str(d))
    x = rb.features(truck, {"police": 0.9}, 0.9, 0.5, 0.88)
    check("features: 512 + 5 + conf + margin + head = 520", x.shape == (520,) and abs(x[512] - 0.9) < 1e-6 and abs(x[519] - 0.88) < 1e-6)

    # ---------------------------------------------------------------- the box side
    assert str(db.DB_PATH).startswith(str(SCRATCH)), f"not scratch: {db.DB_PATH}"
    db.init()
    box_publish.REVIEW.mkdir(parents=True, exist_ok=True)

    def card(reported=False) -> int:
        c = db.connect()
        cur = c.execute("INSERT INTO sightings(node_id, ts, tier, vclass, source) "
                        "VALUES ('n_test', 1, 'private', 'civilian', 'phone_node')")
        c.commit()
        sid = cur.lastrowid
        meta = {"ts": 1, "node_name": CAM, "sighting_id": sid,
                "head": {"conf": 0.9, "threshold": 0.97915, "near_miss": True}}
        if reported:
            meta["reported"] = True
        (box_publish.REVIEW / f"{sid}.jpg").write_bytes(b"\xff\xd8jpg")
        (box_publish.REVIEW / f"{sid}.json").write_text(json.dumps(meta), encoding="utf-8")
        return sid

    rev = {"label": "t", "nodes": None}
    a, b, c_rep = card(), card(), card(reported=True)
    q0 = review_api.queue(rev)
    check("before: all three cards are in the normal queue", {a, b, c_rep} <= {i["id"] for i in q0["items"]})

    sys.stdin = __import__("io").StringIO(json.dumps({"bot": [
        {"id": a, "verdict": "not", "p": 0.01, "rule": "model", "reason": "pen model 0.010: looks like a tow truck"},
        {"id": c_rep, "verdict": "not", "reason": "x"},
        {"id": 999999, "verdict": "not", "reason": "x"}]}))
    out = __import__("io").StringIO()
    real_stdout, sys.stdout = sys.stdout, out
    try:
        box_publish.main()
    finally:
        sys.stdout = real_stdout
    res = json.loads(out.getvalue().strip().splitlines()[-1])
    check("box: one ruling applied, the reported card and the unknown id refused", res.get("bot") == 1 and len(res.get("errors") or []) == 2, str(res))

    q = review_api.queue(rev)
    ids = {i["id"] for i in q["items"]}
    check("box: the hidden card left the normal queue", a not in ids and b in ids and c_rep in ids, str(ids))
    check("box: and is counted, not swallowed", q["bot_final"] >= 1 and db.bot_final(a), str(q))
    qr = review_api.queue(rev, rejected=True)
    check("box: nor is it in the rejected pile: no extra queue for the bot's rejections", a not in {i["id"] for i in qr["items"]})
    check("box: the crop is still there", (box_publish.REVIEW / f"{a}.jpg").exists())
    row = db.connect().execute("SELECT reviewed, decided_by, tier FROM sightings WHERE id=?", (a,)).fetchone()
    check("box: the sighting row is untouched", row[0] is None and row[1] is None, str(tuple(row)))
    au = [tuple(x) for x in db.connect().execute("SELECT action, actor FROM audit WHERE target=?", (str(a),)).fetchall()]
    check("box: audited as review:bot_reject by bot", au == [("review:bot_reject", "bot")], str(au))
    check("box: and NOT as review:reject (that one trains as a human label)", ("review:reject", "bot") not in au)

    # his rule 2027-01-01: the bot's rejection is final for everybody else
    v = review_api.verdict({"label": "1", "nodes": None, "id": "t"}, a, "cop")
    check("another reviewer cannot approve a card the bot rejected", not v["ok"] and "restores" in v["error"], str(v))
    v = review_api.verdict({"label": "1", "nodes": None, "id": "t"}, a, "not")     # agreeing publishes nothing
    check("  agreeing with the bot is fine, and it stays final", v["ok"] and db.bot_final(a), str(v))

    try:
        box_publish.bot_one({"id": b, "verdict": "cop"})
        check("box: the bot cannot publish", False)
    except ValueError:
        check("box: the bot cannot publish", True)

    # ---------------------------------------------------------------- look-alike groups
    e1 = near(truck, 0.05); e2 = near(truck, 0.05)
    g = rb.group_pending([(11, CAM, T0, truck), (12, CAM, T0 + H, e1), (13, CAM, T0 + 2 * H, e2),
                          (14, CAM, T0 + 2 * H, other), (15, "Public traffic camera - x [t:2]", T0 + H, e1),
                          (16, "Driving 2026-11-20", T0 + H, e1),
                          (17, CAM, T0 + (rb.EXPIRE_H + 3) * H, near(truck, 0.05))])
    check("group: two repeats file under the FIRST card", g.get(12, (0,))[0] == 11 and g.get(13, (0,))[0] == 11, str(g))
    check("group: a different vehicle, another camera, a dashcam and a late one stay alone",
          not ({11, 14, 15, 16, 17} & set(g)), str(g))

    lead, m1, m2, solo = card(), card(), card(), card()
    box_publish.bot_one({"id": m1, "verdict": "same", "root": lead, "sim": 0.97, "reason": "looks 97% like the lead"})
    box_publish.bot_one({"id": m2, "verdict": "same", "root": lead, "sim": 0.96, "reason": "looks 96% like the lead"})
    q = review_api.queue(rev)
    ids = {i["id"]: i for i in q["items"]}
    check("box group: members leave the queue, the lead stays and says +2", m1 not in ids and m2 not in ids and ids[lead]["alike"] == 2, str({k: v["alike"] for k, v in ids.items()}))
    check("box group: filing a card writes no audit line (nothing decided yet)",
          not db.connect().execute("SELECT 1 FROM audit WHERE target=?", (str(m1),)).fetchall())
    try:
        box_publish.bot_one({"id": solo, "verdict": "same", "root": 424242})
        check("box group: refuses a lead that is not in the pen", False)
    except LookupError:
        check("box group: refuses a lead that is not in the pen", True)

    v = review_api.verdict({"label": "1", "nodes": None, "id": "t"}, lead, "not")
    check("box group: No on the lead reports the 2 it swept", v.get("ok") and v.get("alike") == 2, str(v))
    gone = not (box_publish.REVIEW / f"{m1}.json").exists() and not (box_publish.REVIEW / f"{m2}.json").exists()
    check("box group: the repeats are gone from the pen", gone)
    r1 = db.connect().execute("SELECT reviewed, decided_by FROM sightings WHERE id=?", (m1,)).fetchone()
    check("box group: a swept repeat is retracted with decided_by bot", tuple(r1) == ("retracted", "bot"), str(tuple(r1)))
    rl = db.connect().execute("SELECT reviewed, decided_by FROM sightings WHERE id=?", (lead,)).fetchone()
    check("box group: the lead itself is NOT marked bot", rl[0] == "retracted" and rl[1] != "bot", str(tuple(rl)))
    au1 = [tuple(x) for x in db.connect().execute("SELECT action, actor FROM audit WHERE target=?", (str(m1),)).fetchall()]
    aul = [tuple(x) for x in db.connect().execute("SELECT action, actor FROM audit WHERE target=?", (str(lead),)).fetchall()]
    check("box group: repeat audited as the bot's, lead as the person's",
          au1 == [("review:bot_reject", "bot")] and aul == [("review:reject", "1")], f"{au1} {aul}")

    # a lead that vanishes without an answer must not strand its members out of sight
    lead2, m3 = card(), card()
    box_publish.bot_one({"id": m3, "verdict": "same", "root": lead2, "reason": "x"})
    check("box group: member hidden while its lead is shown", m3 not in {i["id"] for i in review_api.queue(rev)["items"]})
    (box_publish.REVIEW / f"{lead2}.json").unlink(); (box_publish.REVIEW / f"{lead2}.jpg").unlink()
    check("box group: fails OPEN - lead gone, the member is an ordinary card again", m3 in {i["id"] for i in review_api.queue(rev)["items"]})
    # a reported member is a person's
    lead3, m4 = card(), card()
    box_publish.bot_one({"id": m4, "verdict": "same", "root": lead3, "reason": "x"})
    mp = box_publish.REVIEW / f"{m4}.json"; mm = json.loads(mp.read_text()); mm["reported"] = True; mp.write_text(json.dumps(mm))
    check("box group: a reported member is shown on its own", m4 in {i["id"] for i in review_api.queue(rev)["items"]})

    # ---------------------------------------------------------------- the 14-day sweep
    old, fresh_, lead4, mem4 = card(), card(), card(), card()
    box_publish.bot_one({"id": old, "verdict": "not", "reason": "x"})
    box_publish.bot_one({"id": fresh_, "verdict": "not", "reason": "x"})
    box_publish.bot_one({"id": mem4, "verdict": "same", "root": lead4, "reason": "x"})
    for sid_, age in ((old, 15), (mem4, 30)):
        mp = box_publish.REVIEW / f"{sid_}.json"; mm = json.loads(mp.read_text()); mm["bot"]["at"] -= age * 86400; mp.write_text(json.dumps(mm))
    n = box_publish.bot_sweep(14)
    check("sweep: clears the card hidden 15 days ago, and only that one", n == 1 and not (box_publish.REVIEW / f"{old}.json").exists(), str(n))
    check("sweep: a card hidden today stays", (box_publish.REVIEW / f"{fresh_}.json").exists())
    check("sweep: a grouped look-alike is never swept", (box_publish.REVIEW / f"{mem4}.json").exists())
    ro = db.connect().execute("SELECT reviewed, decided_by FROM sightings WHERE id=?", (old,)).fetchone()
    check("sweep: retracted with decided_by bot", tuple(ro) == ("retracted", "bot"), str(tuple(ro)))
    auo = [tuple(x) for x in db.connect().execute("SELECT action, actor FROM audit WHERE target=?", (str(old),)).fetchall()]
    check("sweep: audited review:bot_reject_final by bot, never review:reject",
          ("review:bot_reject_final", "bot") in auo and not any(a_ == "review:reject" for a_, _ in auo), str(auo))
    check("sweep: refuses a window under a day", box_publish.bot_sweep(0.01) == 0 and (box_publish.REVIEW / f"{fresh_}.json").exists())

    # ---------------------------------------------------------------- undo of the bot's own hide
    u = card()
    box_publish.bot_one({"id": u, "verdict": "not", "p": .03, "rule": "under10", "reason": "x"})
    hid = u not in {i["id"] for i in review_api.queue(rev)["items"]}
    box_publish.bot_one({"id": u, "verdict": "release"})
    check("undo: the card is back in the queue", hid and u in {i["id"] for i in review_api.queue(rev)["items"]})
    for v_ in ("not", "release"):
        try:
            box_publish.bot_one({"id": u, "verdict": v_}); check(f"undo: the bot cannot {v_} it again", False)
        except ValueError:
            check(f"undo: the bot cannot {v_} it again", True)
    auu = {x[0] for x in db.connect().execute("SELECT action FROM audit WHERE target=?", (str(u),)).fetchall()}
    check("undo: no human label in the audit", auu == {"review:bot_reject", "review:bot_release"}, str(auu))

    # ---------------------------------------------------------------- bot said no, a driver says police
    import io as io_
    from PIL import Image as Im_
    import node_label
    import review_auth
    buf = io_.BytesIO(); Im_.new("RGB", (900, 600), (20, 40, 90)).save(buf, "JPEG"); BIG = buf.getvalue()
    pool_ = {"label": "someone", "nodes": None, "scope": "pool", "created_by": "self", "id": 9}
    def key_(tok):
        return review_auth.identify({"Authorization": "Bearer " + tok})
    wall_ = key_(review_auth.issue("the wall", "pool", [], created_by="self"))
    self_ = key_(review_auth.issue("a camera", "pool", ["n_test"], created_by="self"))
    check("held: his wall key is told apart from a self-service one", wall_["hand_minted"] and not self_["hand_minted"]
          and not review_api.is_trusted(wall_))
    def tier_(s): return db.sighting(s)["tier"]
    def ids_(r, **k): return {i["id"] for i in review_api.queue(r, limit=999, **k)["items"]}
    h = card(); ok_ = card()
    box_publish.bot_one({"id": h, "verdict": "not", "p": 0.03, "rule": "under10", "reason": "x"})
    def closed_(s_, what):
        """No label, undo or approval from anybody gets this one onto the map, in any order."""
        for lab, un in (("police", ""), ("civilian", ""), ("police", ""), ("gov", ""), ("", "retracted"),
                        ("", "reclassified:police"), ("", "recorded_civilian"), ("police", "")):
            r = node_label.apply(s_, db.sighting(s_), lab, undo=un)
            check(f"final, {what}: a driver's '{lab or 'undo ' + un}' changes nothing",
                  r.get("final") and not r["published"] and tier_(s_) == "private", str(r))
        for who_ in (pool_, self_, wall_):
            check(f"final, {what}: no approve over it", not review_api.verdict(who_, s_, "cop")["ok"] and tier_(s_) == "private")
        try:
            db.promote_sighting(s_, "police"); check(f"final, {what}: the database refuses it too", False)
        except PermissionError:
            check(f"final, {what}: the database refuses it too", tier_(s_) == "private")
        check(f"final, {what}: in nobody's queue", not any(s_ in ids_(r_, rejected=x_) for r_ in (wall_, pool_) for x_ in (False, True)))
    closed_(h, "in the pen")
    check("final: a card the bot did not reject publishes as before",
          node_label.apply(ok_, db.sighting(ok_), "police")["did"] == "promoted" and tier_(ok_) == "public")
    sw = card()                                            # rejected, then swept out of the pen
    box_publish.bot_one({"id": sw, "verdict": "not"}); review_api._delete_pen(sw); db.review_sighting(sw, "retracted")
    closed_(sw, "swept")
    old_ = card(); box_publish.bot_one({"id": old_, "verdict": "not"})   # rejected before bot_no existed
    db.connect().execute("DELETE FROM bot_no"); db.connect().commit(); db._migrate(db.connect())
    check("final: earlier rejections are carried over", all(db.bot_final(x_) for x_ in (h, sw, old_)) and not db.bot_final(ok_))
    # only he reverses it, from the Rejections page
    (box_publish.REVIEW / f"{h}.jpg").write_bytes(BIG)
    check("restore: refused to others", not review_api.restore(pool_, h, BIG)["ok"] and not review_api.restore(self_, h, BIG)["ok"] and db.bot_final(h))
    check("restore: in his review, not on the map", review_api.restore(wall_, h, None)["ok"] and h in ids_(wall_)
          and h not in ids_(pool_) and tier_(h) == "private" and not db.sighting(h)["reviewed"])
    r = node_label.apply(h, db.sighting(h), "police")
    check("restore: a driver still cannot publish it", r.get("final") and tier_(h) == "private" and h in ids_(wall_), str(r))
    check("restore: nobody else can answer it", not review_api.verdict(pool_, h, "cop")["ok"] and tier_(h) == "private")
    check("restore: his approve publishes it", review_api.verdict(wall_, h, "cop")["ok"] and tier_(h) == "public")
    check("restore: one already on the map is left alone", not review_api.restore(wall_, h, BIG)["ok"] and tier_(h) == "public")
    check("restore: nothing to look at, nothing asked", not review_api.restore(wall_, sw, None)["ok"] and db.bot_final(sw))
    check("restore: a swept one comes back with its banked picture", review_api.restore(wall_, sw, BIG)["ok"] and sw in ids_(wall_))
    check("restore: the pen copy is pen size", max(Im_.open(box_publish.REVIEW / f"{sw}.jpg").size) <= 200)
    check("restore: he looks again and says no = closed again", review_api.verdict(wall_, sw, "not")["ok"] and db.bot_final(sw))
    closed_(sw, "restored and refused")
    g = card(); review_api.verdict(wall_, g, "not")         # a person's own rejection can be restored too
    check("restore: a person's rejection too", review_api.restore(wall_, g, BIG)["ok"] and g in ids_(wall_) and g not in ids_(pool_))
    # ---------------------------------------------------------------- the switch, runner side
    import review_bot as runner            # tools/review_bot.py
    def row(bot, rule):
        return {"bot": bot, "bot_rule": rule}
    check("switch: parked sends the repeat rule only", runner.acts_on("parked", "repeat") and not runner.acts_on("parked", "model"))
    check("switch: live sends both rules", runner.acts_on("live", "repeat") and runner.acts_on("live", "model"))
    check("switch: shadow sends nothing standing", not runner.standing_send(row("not", "repeat"), {}, "shadow"))
    check("switch: parked sends a standing repeat ruling the box has not hidden",
          runner.standing_send(row("not", "repeat"), {}, "parked"))
    check("switch: parked keeps a standing MODEL ruling in shadow", not runner.standing_send(row("not", "model"), {}, "parked"))
    check("switch: live sends a standing model ruling", runner.standing_send(row("not", "model"), {}, "live"))
    check("switch: never re-sends a card the box already hid",
          not runner.standing_send(row("not", "repeat"), {"bot": {"verdict": "not"}}, "parked"))
    check("switch: never sends a reported card", not runner.standing_send(row("not", "repeat"), {"reported": True}, "live"))
    check("switch: a standing unsure/same is not a hide",
          not runner.standing_send(row("unsure", ""), {}, "live") and not runner.standing_send(row("same", "group"), {}, "live"))
    # ---------------------------------------------------------------- under 10% = auto-reject
    A = runner.auto_reject
    check("under10: .0999 goes, .10 stays", A(.0999, "unsure", None, {}, "live") and not A(.10, "unsure", None, {}, "live"))
    check("under10: a grouped look-alike goes too", A(.05, "same", None, {}, "live"))
    check("under10: never answered, reported, given-back or already ruled cards, nor outside live",
          not (A(.05, "unsure", "cop", {}, "live") or A(.05, "unsure", None, {"reported": True}, "live")
               or A(.05, "unsure", None, {"bot_released": 1}, "live") or A(.05, "not", None, {}, "live")
               or A(None, "unsure", None, {}, "live") or A(.05, "unsure", None, {}, "parked")))
    check("under10: a given-back card is not re-sent", not runner.standing_send(row("not", "under10"), {"bot_released": 1}, "live"))
    runner.AUTO_LOG, runner.AUTO_UNDO = SCRATCH / "auto.csv", SCRATCH / "undo.json"
    runner.auto_note("rejected", "b1", [(1, .01, "cam, a")]); runner.auto_note("rejected", "b2", [(2, .02, "c"), (3, .03, "c")])
    s_ = runner.auto_summary()
    check("under10: the log counts all and names the last batch", s_["n"] == 3 and s_["last"] == {"batch": "b2", "n": 2}, str(s_))
    calls, sets = [], []
    class M_:
        def set_bot(self, i, d, mo): sets.append((i, d["verdict"]))
        def commit(self): pass
    real_send = runner.send_box
    runner.send_box = lambda a_, req: calls.append(req) or {"ok": True}
    pen_u = {"2": {"bot": {"verdict": "not"}}}                 # 3 was answered by a person since
    check("undo: nothing asked, nothing done", runner.undo_auto(None, M_(), {"pen": pen_u}) == 0 and not calls)
    runner.AUTO_UNDO.write_text('{"batch": "b2"}')
    n = runner.undo_auto(None, M_(), {"pen": pen_u})
    runner.send_box = real_send
    check("undo: gives back the last batch, once", n == 1 and calls == [{"bot": [{"id": 2, "verdict": "release"}]}]
          and sets == [(2, "unsure")] and pen_u["2"].get("bot_released") and not runner.AUTO_UNDO.exists(), str((n, calls, sets)))
    check("undo: then the batch before it is the last", runner.auto_summary()["last"] == {"batch": "b1", "n": 1})
    # ---------------------------------------------------------------- the wall: suggestions only
    W = {1: (.9995, None, None), 2: (.89, None, None), 3: (.9999, "not", None), 4: (.9999, "same", None),
         5: (.9999, None, "cop"), 6: (.9999, None, None), 7: (None, None, None), 8: (.9999, "same", None)}
    get = lambda i: {"p": W[i][0], "bot": W[i][1], "human": W[i][2], "ts": i, "node": "n", "rep_of": 1 if W[i][1] == "same" else None} if i in W else None  # noqa: E731
    pen_ = {str(i): {} for i in list(W) + [9]}
    pen_["6"] = {"reported": True}
    pen_["8"] = {"bot_released": True}
    got = [r["id"] for r in runner.wall_picks({"pen": pen_}, get)]
    check("wall: likely ones first, then unsure; none answered, hid, grouped or reported", got == [8, 1, 2], str(got))
    hp = {"5": {"owner_only": "restored"}, "3": {"owner_only": "restored"}, "1": {}}
    got = [(r["id"], r.get("held"), r["sure"]) for r in runner.wall_picks({"pen": hp}, get)]
    check("wall: his own held cards come first, whatever was answered before",
          sorted(got[:2]) == [(3, "restored", False), (5, "restored", False)] and got[2][0] == 1, str(got))
    got = [(r["id"], r["sure"]) for r in runner.wall_picks({"pen": pen_}, get, {"8": "CHASER", "1": ""})]
    check("wall: lettering that is not police is never a police pick", got == [(1, True), (8, False), (2, False)], str(got))
    pen_["1"] = {"bot": {"verdict": "not"}}
    got = [r["id"] for r in runner.wall_picks({"pen": pen_}, get)]
    check("wall: a look-alike whose lead was hidden comes back on its own", 4 in got, str(got))
    pic = SCRATCH / "77.jpg"; pic.write_bytes(b"x")
    check("wall: an unread picture waits", not runner.wall_ready(pic, {}) and runner.wall_ready(pic, {"77": ""}))
    os.utime(pic, (1, 1))
    check("wall: but not for ever", runner.wall_ready(pic, {}) and not runner.wall_ready(SCRATCH / "78.jpg", {"78": ""}))
    # the full-size picture: matched by sighting AND node, a dead camera box never ends the pass
    def tar_(names):
        b = io.BytesIO()
        with tarfile.open(fileobj=b, mode="w") as t:
            for nm in names:
                ti = tarfile.TarInfo(nm); ti.size = 3; t.addfile(ti, io.BytesIO(b"big"))
        return b.getvalue()
    asked, real_ssh = [], runner.ssh

    def ssh_(a, cmd, stdin=b"", timeout=300):
        asked.append((a.box, stdin.decode().split()))
        if a.box == "down":
            raise RuntimeError("ssh failed")
        return tar_(["5_n_a.jpg", "5_n_other.jpg", "../6_n_b.jpg"])
    runner.ssh = ssh_
    A_ = argparse.Namespace(box="hub", cam_box=["cam2"], key="k")
    pen_f = {"5": {"node_id": "n_a"}, "6": {"node_id": "n_b"}, "7": {}, "8": {"node_id": "x; rm"}}
    full_ = SCRATCH / "full"
    ok = runner.fetch_full(A_, [5, 6, 7, 8], pen_f, full_)
    check("full size: only the named crop of the right camera is kept",
          ok and [f.name for f in full_.iterdir()] == ["5.jpg"], str(list(full_.iterdir())))
    check("full size: every camera box asked, odd node ids never sent",
          asked == [("hub", ["5_n_a.jpg", "6_n_b.jpg"]), ("cam2", ["5_n_a.jpg", "6_n_b.jpg"])], str(asked))
    A_.cam_box = ["down"]
    check("full size: a dead camera box = ask again later, no crash", runner.fetch_full(A_, [5], pen_f, full_) is False)
    runner.ssh = real_ssh
    import cv2
    import numpy as np
    fs_, notes_ = SCRATCH / "fs", SCRATCH / "full_scores.jsonl"
    fs_.mkdir()
    cv2.imwrite(str(fs_ / "7.jpg"), np.full((300, 640, 3), 90, np.uint8))
    vid_ = type("V", (), {"classify": lambda self, im: {"_embedding": np.ones(512, np.float32) / 512 ** .5,
                                                       "scores": {}, "conf": .5, "margin": .1}})()
    mod_ = type("M", (), {"p": lambda self, x: .25})()
    mem_ = type("R", (), {"get": lambda self, i: {"head": .8, "p": .9}})()
    first = runner.score_full(vid_, mod_, mem_, fs_, notes_)
    again = runner.score_full(vid_, mod_, mem_, fs_, notes_)
    note = json.loads(notes_.read_text(encoding="utf-8"))
    check("large-picture notes: written once per card, with both scores",
          (first, again, note["sid"], note["px"], note["p"], note["p_200"]) == (1, 0, 7, 640, .25, .9), str(note)[:200])
    sys.path.insert(0, str(Path(__file__).resolve().parent / "reid"))
    st = SCRATCH / "botstate"
    st.mkdir()
    check("memory path: beside the bot's files by default", rb._memory_path(st) == st / "memory.db")
    (st / "memory.path").write_text(f"{SCRATCH / 'fast' / 'memory.db'}\n", encoding="utf-8")
    check("memory path: memory.path can move it", rb._memory_path(st) == SCRATCH / "fast" / "memory.db")
    keep_mem, rb.MEMORY = rb.MEMORY, rb._memory_path(st)
    try:
        rb.Memory(rb.MEMORY)
        gone = False
    except FileNotFoundError:
        gone = True
    rb.MEMORY = keep_mem
    check("memory path: a moved file that is missing stops the bot, never starts empty",
          gone and not (SCRATCH / "fast" / "memory.db").exists())
    bm = rb.Memory(st / "a.db")
    bm.add(1, "n", 1.0, [0.0] * 4)
    bm.commit()
    bm.backup(st / "b.db")
    back = rb.Memory(st / "b.db")
    check("memory backup: the copy holds the card", back.get(1) is not None)
    bm.c.close()
    back.c.close()

    import lettering
    say =lambda *t: lettering.blocking_word([[x, .95, [0, 0, 1, 1]] for x in t])  # noqa: E731
    for t, want in ((("STORM", "CHASER"), "STORM"), (("STORMCHASER",), "CHASER"), (("SECURITY", "POLICE"), "SECURITY"),
                    (("JOE'S TOWING",), "TOWING"), (("POLICE", "TOW"), ""), (("PULICE", "TOW"), ""), (("SHCRIFT",), ""),
                    (("INTERCEPTOR", "UTILITY"), ""), (("HIGHWAY PATROL", "TOW"), ""), (("4715",), ""), ((), "")):
        check(f"lettering: {t} -> {want!r}", say(*t) == want, say(*t))
    check("lettering: a shaky read blocks nothing", lettering.blocking_word([["TOWING", .3, [0, 0, 1, 1]]]) == "")
finally:
    shutil.rmtree(SCRATCH, ignore_errors=True)

print("\nALL PASS" if not fails else f"\n{fails} FAILED")
sys.exit(1 if fails else 0)
