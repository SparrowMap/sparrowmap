"""Fit the review bot's pen model from its own memory, and measure it on a later slice of the pen.

    python train\\fit_review_bot.py --test-days 5 --no-save        # measure only
    python train\\fit_review_bot.py --test-days 5                  # measure, then write a CANDIDATE
    python train\\fit_review_bot.py --memory some.db --test-from 2026-10-10 --no-save

WHAT IT LEARNS FROM
  data/review_bot/memory.db - one row per pen card the bot has seen: the model's input row and,
  once a person has answered, their verdict. Nothing else. No walk of the crop bank.
  ONLY human verdicts are labels. A bot ruling is never a label: a model trained on its own
  opinions drifts wherever it already leans.

HOW IT IS MEASURED (the only numbers that count)
  The pen is what he sees, so the test set is the pen itself: the LAST `--test-days` of cards,
  which the model never trained on and which come after everything it did train on. The reject
  bar is chosen on the TRAINING side only (out-of-fold, grouped by camera + day so a parked
  vehicle cannot sit on both sides of a fold) and then applied to the test slice as-is. So
  "real police hidden" below is a forward measurement, not the number the bar was tuned to.
  Then the whole bot - repeat memory and model together, through the same judge() the runner
  calls - is replayed over the test slice in time order, knowing only the verdicts that had
  been given by then. That replay is the shadow run on history.

THE GATE
  A candidate is written only if, on the held-out slice, it hides junk AND the share of real
  police it would hide is no more than twice the target. It is written as
  review_bot.candidate-<date>.npz, never over the live file: promoting it is a person's step.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import warnings
from datetime import datetime
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from detect import no_pyarrow  # noqa: E402,F401  (before anything that loads pandas: arrow.dll crash)
from core import DATA                                    # noqa: E402
from detect import memguard                              # noqa: E402
from detect import review_bot as rb                      # noqa: E402

HIDDEN = 256
MEMBERS = 5
ALPHA = 1e-2


def load_rows(path: Path) -> list:
    mem = rb.Memory(path)
    out = []
    for r in mem.c.execute("SELECT sid, node, ts, emb, x, head, human, human_by, human_at FROM items "
                           "WHERE x IS NOT NULL ORDER BY ts"):
        out.append({"sid": r["sid"], "node": r["node"] or "", "ts": float(r["ts"] or 0),
                    "emb": np.frombuffer(r["emb"], dtype=np.float16).astype(np.float32),
                    "x": np.frombuffer(r["x"], dtype=np.float16).astype(np.float64),
                    "head": r["head"], "human": r["human"], "by": r["human_by"],
                    "human_at": r["human_at"]})
    return out


def fit(X, y, members: int = MEMBERS, seed: int = 0) -> dict:
    """An ensemble of small networks on standardised rows. Returns plain arrays."""
    from sklearn.neural_network import MLPClassifier
    from sklearn.preprocessing import StandardScaler
    sc = StandardScaler().fit(X)
    Z = sc.transform(X)
    W1, b1, W2, b2 = [], [], [], []
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        for k in range(members):
            m = MLPClassifier(hidden_layer_sizes=(HIDDEN,), alpha=ALPHA, max_iter=200,
                              early_stopping=True, random_state=seed * 100 + k).fit(Z, y)
            W1.append(m.coefs_[0]); b1.append(m.intercepts_[0])
            W2.append(m.coefs_[1].reshape(-1)); b2.append(float(m.intercepts_[1][0]))
    return {"mean": sc.mean_, "scale": sc.scale_, "W1": np.stack(W1), "b1": np.stack(b1),
            "W2": np.stack(W2), "b2": np.array(b2)}


def predict(P: dict, X) -> np.ndarray:
    Z = (np.asarray(X, dtype=np.float64) - P["mean"]) / np.where(P["scale"] == 0, 1.0, P["scale"])
    out = np.zeros(len(Z))
    for k in range(len(P["b2"])):
        h = np.maximum(0.0, Z @ P["W1"][k] + P["b1"][k])
        out += rb._sigmoid(h @ P["W2"][k] + P["b2"][k])
    return out / len(P["b2"])


def oof(X, y, groups, folds: int = 5) -> np.ndarray:
    from sklearn.model_selection import StratifiedGroupKFold
    p = np.full(len(y), np.nan)
    for tr, te in StratifiedGroupKFold(n_splits=folds, shuffle=True, random_state=0).split(X, y, groups):
        p[te] = predict(fit(X[tr], y[tr], members=3), X[te])
    return p


def pick_bar(p, y, max_lost: float) -> float:
    """The highest bar that would have hidden at most `max_lost` of the real police."""
    ps = np.sort(p[y == 1])
    if not len(ps):
        return 0.0
    k = int(np.floor(max_lost * len(ps)))
    return float(max(0.0, ps[min(k, len(ps) - 1)] - 1e-9))


def category_vectors() -> tuple:
    """Plain-word categories for the reason line, as CLIP text vectors. Hints, never decisions."""
    import os
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    from detect.vehicle_id import VehicleIdentifier
    vid = VehicleIdentifier(device="cpu")
    names, vecs = [], []
    with vid.torch.no_grad():
        for name, prompts in CATEGORIES.items():
            t = vid.model.get_text_features(**vid.proc(text=prompts, return_tensors="pt", padding=True))
            t = t / t.norm(dim=-1, keepdim=True)
            v = t.mean(0)
            names.append(name); vecs.append((v / v.norm()).float().numpy())
    return names, np.stack(vecs)


CATEGORIES = {
    "an ambulance": ["a photo of an ambulance", "an EMS ambulance with emergency lights"],
    "a fire vehicle": ["a photo of a fire truck", "a red fire engine", "a fire department SUV or pickup truck"],
    "a tow truck": ["a photo of a tow truck", "a flatbed tow truck carrying a car"],
    "a utility or work truck": ["a utility company service truck with ladder racks",
                                "a work truck with tool boxes and equipment", "a bucket truck",
                                "a contractor pickup truck with a company logo on the door"],
    "a work or delivery van": ["a white work van with a company logo", "a delivery van", "a cargo van with ladder racks"],
    "a box truck or lorry": ["a box truck", "a large commercial lorry", "a semi truck"],
    "a road works or highway vehicle": ["a highway maintenance truck with amber warning lights",
                                        "a DOT road works truck", "a snow plow truck",
                                        "a highway assistance patrol truck"],
    "a garbage truck": ["a garbage truck", "a refuse collection lorry"],
    "a security vehicle": ["a private security patrol car", "a car with SECURITY written on the side"],
    "a news van": ["a TV news van with a satellite dish"],
    "a taxi": ["a taxi cab with a roof sign"],
    "a bus": ["a city bus", "a school bus"],
    "a small city car": ["a tiny smart car", "a small city hatchback car"],
    "a parking or municipal car": ["a parking enforcement vehicle",
                                   "a municipal city services car with a logo on the door"],
    "a plain car or SUV": ["an ordinary unmarked sedan", "an ordinary unmarked SUV", "an ordinary hatchback car"],
    "a plain pickup truck": ["an ordinary unmarked pickup truck"],
    "a plain van": ["an ordinary unmarked minivan"],
    "a two-tone or striped car": ["a black and white civilian car", "a car with racing stripes",
                                  "a white car with a dark roof"],
    "a marked police vehicle": ["a marked police car with a light bar",
                                "a police SUV with POLICE written on the side", "a sheriff patrol vehicle"],
    "a motorcycle": ["a motorcycle"],
    "not a clear vehicle": ["a blurry unrecognisable image", "an empty road", "a person walking"],
}


def save(path: Path, P: dict, t_reject: float, notes: dict, cats=None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    extra = {}
    if cats:
        extra = {"cat_names": np.array(cats[0]), "cat_vecs": np.asarray(cats[1], dtype=np.float32)}
    np.savez(path, mean=P["mean"], scale=P["scale"], W1=P["W1"], b1=P["b1"], W2=P["W2"], b2=P["b2"],
             t_reject=float(t_reject), t_confirm=float("nan"),
             sim_repeat=rb.SIM_REPEAT, expire_h=rb.EXPIRE_H, reask_days=rb.REASK_DAYS,
             notes=json.dumps(notes), **extra)


def replay(rows_before: list, rows_test: list, model: rb.Model, use_model: bool = True,
           use_repeat: bool = True, use_group: bool = False) -> list:
    """The shadow run on history: judge() over the test slice in time order.

    Memory starts with every earlier card and its verdict. A test card's own verdict becomes
    known to the memory only at the time it was actually given (`human_at`), so the repeat
    rule sees exactly what it would have seen live.
    """
    mem = rb.Memory(":memory:")
    start = min((r["ts"] for r in rows_test), default=0.0)
    late = []                 # earlier cards whose verdict only came after the slice began
    for r in rows_before:
        mem.add(r["sid"], r["node"], r["ts"], r["emb"], r["head"])
        if r["human"]:
            if (r["human_at"] or r["ts"]) <= start:
                mem.set_human(r["sid"], r["human"], r["by"] or "", r["human_at"] or r["ts"])
            else:
                late.append(r)
    pending = sorted([r for r in rows_test if r["human"]] + late,
                     key=lambda r: (r["human_at"] or (r["ts"] + 86400)))
    pi, out = 0, []
    # For grouping: cards on each camera that a person has not answered yet when a new one
    # arrives. sid -> lead sid, and each lead's eventual human answer settles its members.
    by_sid = {r["sid"]: r for r in rows_before + rows_test}
    waiting: dict = {}
    lead_of: dict = {}
    for r in rows_before:
        if not rb._is_mobile(r["node"]):
            waiting.setdefault(r["node"], []).append(r)
            lead_of[r["sid"]] = r["sid"]
    for r in sorted(rows_test, key=lambda r: r["ts"]):
        while pi < len(pending) and (pending[pi]["human_at"] or (pending[pi]["ts"] + 86400)) <= r["ts"]:
            q = pending[pi]
            mem.set_human(q["sid"], q["human"], q["by"] or "", q["human_at"] or q["ts"])
            pi += 1
        mem.add(r["sid"], r["node"], r["ts"], r["emb"], r["head"])
        d = rb.judge(model, mem, r["sid"], r["node"], r["ts"], r["emb"], r["x"],
                     use_repeat=use_repeat, use_model=use_model)
        if use_group and d["verdict"] == "unsure" and r["node"] and not rb._is_mobile(r["node"]):
            best, lead = model.sim_repeat, None
            for q in reversed(waiting.get(r["node"], [])):
                if r["ts"] - q["ts"] > model.expire_h * 3600.0:
                    break
                answered = q["human"] and (q["human_at"] or (q["ts"] + 86400)) <= r["ts"]
                if answered or q["sid"] not in lead_of:
                    continue              # already answered (the repeat rule's job) or bot-hidden
                s_ = float(r["emb"] @ q["emb"])
                if s_ >= best:
                    best, lead = s_, lead_of[q["sid"]]
            lead_of[r["sid"]] = lead if lead is not None else r["sid"]
            if lead is not None:
                d = dict(d, grouped_under=lead)
                if by_sid[lead]["human"] == "not":
                    # the person's No to the lead sweeps this card
                    d.update(verdict="not", rule="group",
                             reason=f"same vehicle as #{lead}, which a reviewer rejected")
                elif by_sid[lead]["human"] == "cop":
                    d.update(rule="group-released")       # shown to a person after the lead's Yes
            waiting.setdefault(r["node"], []).append(r)
        elif d["verdict"] == "unsure" and r["node"] and not rb._is_mobile(r["node"]):
            lead_of[r["sid"]] = r["sid"]
            waiting.setdefault(r["node"], []).append(r)
        mem.set_bot(r["sid"], d, "shadow")
        out.append((r, d))
    return out


def confusion(res: list, title: str) -> dict:
    cells = {}
    for r, d in res:
        if not r["human"]:
            continue
        key = d["verdict"] + ((" (" + d["rule"] + ")") if d.get("rule") else "")
        c = cells.setdefault(key, [0, 0])
        c[0 if r["human"] == "cop" else 1] += 1
    n_cop = sum(c[0] for c in cells.values())
    n_not = sum(c[1] for c in cells.values())
    print(f"\n{title}")
    print(f"  {'bot said':20} {'person: POLICE':>15} {'person: not':>12}")
    for k in sorted(cells):
        print(f"  {k:20} {cells[k][0]:15} {cells[k][1]:12}")
    hid_cop = sum(c[0] for k, c in cells.items() if k.startswith("not"))
    hid_not = sum(c[1] for k, c in cells.items() if k.startswith("not"))
    left = (n_cop - hid_cop) + (n_not - hid_not)
    summary = {"cards": n_cop + n_not, "police": n_cop, "not_police": n_not,
               "junk_hidden": hid_not, "police_hidden": hid_cop,
               "pen_precision_before": n_cop / max(1, n_cop + n_not),
               "pen_precision_after": (n_cop - hid_cop) / max(1, left)}
    print(f"  junk hidden {hid_not} of {n_not} ({hid_not / max(1, n_not):.1%});  "
          f"REAL POLICE hidden {hid_cop} of {n_cop} ({hid_cop / max(1, n_cop):.2%});  "
          f"cards left for a person {left} of {n_cop + n_not} "
          f"({1 - left / max(1, n_cop + n_not):.1%} fewer);  "
          f"pen precision {summary['pen_precision_before']:.1%} -> {summary['pen_precision_after']:.1%}")
    return summary


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--memory", default=str(rb.MEMORY))
    ap.add_argument("--test-days", type=float, default=5.0)
    ap.add_argument("--test-from", default="", help="ISO date; overrides --test-days")
    ap.add_argument("--max-police-lost", type=float, default=0.005,
                    help="share of real police the model rule may hide, chosen on the training side")
    ap.add_argument("--no-save", action="store_true")
    ap.add_argument("--out", default="")
    ap.add_argument("--cats", default="",
                    help="npz with `names` and `vecs` (CLIP text vectors of CATEGORIES) made earlier, "
                         "to skip loading CLIP here")
    args = ap.parse_args()
    if not memguard.wait(4, "review bot training", minutes=60):
        raise SystemExit(memguard.NO_ROOM)

    # The reason-line words need CLIP's text encoder. Loaded up front so a failure (no cached
    # model, no torch) is known before the long fit, not after it. Loading torch from the venv
    # on the HDD can take minutes while other jobs are reading the disk: it is slow, not hung.
    cats = None
    if not args.no_save:
        try:
            if args.cats:
                z = np.load(args.cats, allow_pickle=False)
                cats = ([str(n) for n in z["names"]], np.asarray(z["vecs"], dtype=np.float32))
            else:
                cats = category_vectors()
        except Exception as exc:                                   # noqa: BLE001
            print(f"(no category words in the reason line: {exc})", flush=True)

    rows = load_rows(Path(args.memory))
    lab = [r for r in rows if r["human"] in ("cop", "not") and r["ts"] > 0]
    if len(lab) < 500:
        raise SystemExit(f"only {len(lab)} cards with a human verdict in {args.memory}: not enough to fit")
    last = max(r["ts"] for r in lab)
    split = datetime.fromisoformat(args.test_from).timestamp() if args.test_from else last - args.test_days * 86400
    tr = [r for r in lab if r["ts"] < split]
    te = [r for r in lab if r["ts"] >= split]
    Xtr = np.stack([r["x"] for r in tr]); ytr = np.array([1 if r["human"] == "cop" else 0 for r in tr])
    Xte = np.stack([r["x"] for r in te]); yte = np.array([1 if r["human"] == "cop" else 0 for r in te])
    day = lambda r: f"{r['node']}|{int(r['ts'] // 86400)}"                                  # noqa: E731
    gtr = np.unique([day(r) for r in tr], return_inverse=True)[1]
    f = lambda t: datetime.fromtimestamp(t).strftime("%m-%d")                               # noqa: E731
    print(f"train {len(tr)} cards {f(tr[0]['ts'])}..{f(tr[-1]['ts'])}: {int(ytr.sum())} police, {int((ytr == 0).sum())} not")
    print(f"test  {len(te)} cards {f(te[0]['ts'])}..{f(te[-1]['ts'])}: {int(yte.sum())} police, {int((yte == 0).sum())} not"
          f"   (pen precision {yte.mean():.1%})")

    p_oof = oof(Xtr, ytr, gtr)
    bar = pick_bar(p_oof, ytr, args.max_police_lost)
    print(f"\nreject bar {bar:.4f}: chosen out-of-fold on the TRAINING side to hide at most "
          f"{args.max_police_lost:.1%} of real police "
          f"(there it hides {((p_oof <= bar) & (ytr == 0)).sum() / max(1, (ytr == 0).sum()):.1%} of the junk)")
    P = fit(Xtr, ytr)
    p_te = predict(P, Xte)
    print()
    print("the model's bar, forward on the held-out slice (model alone, no memory):")
    for target in (0.001, 0.002, 0.005, 0.01, 0.02):
        b_ = pick_bar(p_oof, ytr, target)
        hid = p_te <= b_
        print(f"  bar for {target:.1%} on the training side = {b_:.4f}: hides "
              f"{(hid & (yte == 0)).sum()} of {(yte == 0).sum()} junk "
              f"({(hid & (yte == 0)).sum() / max(1, (yte == 0).sum()):.1%}) and "
              f"{(hid & (yte == 1)).sum()} of {(yte == 1).sum()} real police "
              f"({(hid & (yte == 1)).sum() / max(1, (yte == 1).sum()):.2%})")
    for prec in (0.995, 0.99, 0.98):
        best = None
        for t in np.unique(np.round(p_oof, 4))[::-1]:
            sel = p_oof >= t
            if sel.sum() >= 50 and ytr[sel].mean() < prec:
                break
            if sel.sum() >= 50:
                best = t
        if best is not None:
            sel = p_te >= best
            print(f"  auto-CONFIRM bar for {prec:.1%} precision on the training side = {best:.4f}: on the "
                  f"slice it would confirm {sel.sum()} cards, {int(yte[sel].sum())} really police "
                  f"({(yte[sel].mean() if sel.sum() else float('nan')):.2%}), "
                  f"{(sel & (yte == 1)).sum() / max(1, yte.sum()):.0%} of all police. NOT ENABLED.")
    tmp = Path(args.memory).with_suffix(".eval-model.npz") if args.memory != ":memory:" else DATA / "review_bot.eval.npz"
    save(tmp, P, bar, {})
    try:
        model = rb.Model(tmp)
        before = [r for r in rows if r["ts"] < split]
        test_all = [r for r in rows if r["ts"] >= split]
        s_rep = confusion(replay(before, test_all, model, use_model=False), "REPEAT MEMORY ALONE, replayed over the held-out slice")
        s_mod = confusion(replay(before, test_all, model, use_repeat=False), "PEN MODEL ALONE, replayed over the held-out slice")
        s_grp = confusion(replay(before, test_all, model, use_model=False, use_repeat=False, use_group=True),
                          "GROUPING ALONE (look-alikes still waiting are filed under one lead card)")
        s_rg = confusion(replay(before, test_all, model, use_model=False, use_group=True),
                         "REPEAT MEMORY + GROUPING, NO MODEL (the parked-vehicle rules only)")
        s_all = confusion(replay(before, test_all, model, use_group=True),
                          "THE BOT (repeat memory + grouping + pen model), replayed over the held-out slice")
    finally:
        tmp.unlink(missing_ok=True)

    lost = s_all["police_hidden"] / max(1, s_all["police"])
    ok = s_all["junk_hidden"] > 0 and lost <= 2 * args.max_police_lost + 1e-9
    print("\n" + ("GATE: passes" if ok else "GATE: FAILS") +
          f" (junk hidden {s_all['junk_hidden']}, real police hidden {lost:.2%}, "
          f"allowed {2 * args.max_police_lost:.2%})")
    if args.no_save:
        print("--no-save: nothing written")
        return
    if not ok:
        print("NOT SAVED: the candidate did not pass its own gate")
        return
    # final fit on everything, bar re-chosen out-of-fold on everything
    Xall = np.vstack([Xtr, Xte]); yall = np.concatenate([ytr, yte])
    gall = np.unique([day(r) for r in tr + te], return_inverse=True)[1]
    bar_all = pick_bar(oof(Xall, yall, gall), yall, args.max_police_lost)
    Pall = fit(Xall, yall)
    out = Path(args.out) if args.out else DATA / "models" / f"review_bot.candidate-{time.strftime('%Y-%m-%d')}.npz"
    notes = {"trained_at": time.time(), "n": int(len(yall)), "n_police": int(yall.sum()),
             "test_from": split, "max_police_lost": args.max_police_lost,
             "held_out": {"repeat_only": s_rep, "group_only": s_grp, "repeat_and_group": s_rg, "model_only": s_mod, "bot": s_all},
             "bar_on_train_side": bar}
    save(out, Pall, bar_all, notes, cats)
    print(f"saved CANDIDATE {out}  (reject bar {bar_all:.4f}). Not live: copy it to "
          f"{rb.MODEL.name} to use it.")


if __name__ == "__main__":
    main()
