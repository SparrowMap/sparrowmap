"""The review bot: a second reader for the review pen, so a person sees fewer junk cards.

His words, 2026-12-01: "can you make a bot that reviews the sightings on sparrowmap for me?
I'm basically the only person that does it ... there's still too many false sightings showing.
and a lot of them are the same parked work truck."

Measured the same night (box audit + box_puller log, 4,846 reviewed cards since 11-15):
  * 79% of the pen arrives through the near-miss band (head 0.80 to 0.979) at 50% precision.
    That band also holds 70% of the real police units, so no threshold fixes it.
  * the rest is a second-stage problem: the head picked these cards, a person then split
    them, and that split is exactly the label this model learns from.

TWO INDEPENDENT READERS, BOTH EXPLAINABLE

1. REPEAT MEMORY (a physical rule, not a list). A fixed camera that shows a near-identical
   vehicle again and again is looking at something PARKED. Once a person has said "not police"
   to it, later look-alikes from the same camera are the same object and are ruled the same
   way. The memory expires by itself: when the look-alike has not been seen for
   `expire_h` hours the vehicle has moved, and the next one goes back to a person. Every
   `reask_days` one of them is shown to a person anyway, so one wrong human call cannot hide a
   real unit for ever. A look-alike of something a person CONFIRMED is never suppressed -
   a patrol car parked at its station is a real sighting and he confirms those.

2. PEN MODEL. A logistic head on the same frozen CLIP features the police head uses, plus the
   police head's own score, trained ONLY on human pen verdicts and measured on a later slice
   of the pen it never saw. It answers the pen's question ("the head liked this - would a
   person?"), which the first-stage head cannot, because that one is trained and measured on
   the random draw.

WHAT THIS MODULE MAY DO

Nothing, on its own. It returns {verdict, p, reason, rule}; tools/review_bot.py decides what
happens with that, and its default mode is SHADOW (log only). The verdict is one of:
    "not"     confident it is not a police unit (repeat rule, or model under its reject bar)
    "cop"     confident it is (only if the model file carries a confirm bar - it ships None)
    "unsure"  everything else: a person decides, exactly as today
Every decision is logged with decided_by="bot". Never "human": review statistics filter on
that word, and a machine's opinion counted as a person's is how 13.8M automatic discards were
once read as a reviewer's work.

numpy only, on purpose: the measuring scripts, the runner and the tests share this file.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Optional

import numpy as np

from core import DATA

MODEL = DATA / "models" / "review_bot.npz"
STATE = DATA / "review_bot"
BACKUP = STATE / "memory_backup.db"


def _memory_path(state: Path = STATE) -> Path:
    """Where the memory file lives. data/review_bot/memory.path (one line) can point at a faster
    drive: on 12-24 a busy hard disk held one pass for 2.5 hours. A file in the data folder, not
    an environment variable, so the bot, a retrain and a count can never open two different ones."""
    try:
        p = (state / "memory.path").read_text(encoding="utf-8-sig").strip()
    except FileNotFoundError:
        p = ""
    return Path(p) if p else state / "memory.db"


MEMORY = _memory_path()
DECISIONS = STATE / "decisions.jsonl"

CLIP_CLASSES = ("police", "emergency", "gov_dot", "fleet", "civilian")

# --- the repeat rule's constants. MEASURED, see train/fit_review_bot.py --report-repeat and the
# numbers in the model file's `notes`. They live in the model file when it has them, so a
# retrain that re-measures them moves them without a code edit; these are the fallbacks.
SIM_REPEAT = 0.96        # cosine between two CLIP crops of the same parked vehicle (0 police lost 11-15..12-01)
EXPIRE_H = 72.0          # not seen for this long = it moved; forget it
REASK_DAYS = 7.0         # show a person one of them again this often
POLICE_MARGIN = 0.02     # a confirmed look-alike within this of the rejected one wins


def features(emb, scores: dict, conf: float, margin: float, head_conf: Optional[float]):
    """The model's input row. Order is part of the model file; do not reorder."""
    emb = np.asarray(emb, dtype=np.float32).reshape(-1)
    extra = [float((scores or {}).get(k, 0.0)) for k in CLIP_CLASSES]
    extra += [float(conf or 0.0), float(margin or 0.0),
              float(head_conf) if head_conf is not None else 0.0]
    return np.concatenate([emb, np.asarray(extra, dtype=np.float32)])


def _sigmoid(v):
    return 1.0 / (1.0 + np.exp(-np.clip(v, -60.0, 60.0)))


class Model:
    """The fitted pen model. Missing or unreadable = `ok` False and the bot stays 'unsure'."""

    def __init__(self, path: Path = MODEL):
        self.ok, self.why, self.path = False, "", Path(path)
        self.t_reject: Optional[float] = None
        self.t_confirm: Optional[float] = None
        self.sim_repeat, self.expire_h, self.reask_days = SIM_REPEAT, EXPIRE_H, REASK_DAYS
        self.cat_names: list = []
        self.cat_vecs = None
        self.notes: dict = {}
        if not self.path.exists():
            self.why = f"no model at {self.path}"
            return
        try:
            z = np.load(self.path, allow_pickle=False)
            self.mean = np.asarray(z["mean"], dtype=np.float64).reshape(-1)
            self.scale = np.asarray(z["scale"], dtype=np.float64).reshape(-1)
            # Two shapes of model, one file format. `w`,`b` = a logistic head. `W1`,`b1`,`W2`,`b2`
            # = a small ensemble of one-hidden-layer networks (members stacked on axis 0), which
            # measured better on the held-out pen: the pen's junk is many small clusters (a tow
            # truck, a Madrid parking car, a white works van), not one direction in CLIP space.
            self.mlp = "W1" in z
            if self.mlp:
                self.W1 = np.asarray(z["W1"], dtype=np.float64)      # (k, in, hidden)
                self.b1 = np.asarray(z["b1"], dtype=np.float64)      # (k, hidden)
                self.W2 = np.asarray(z["W2"], dtype=np.float64)      # (k, hidden)
                self.b2 = np.asarray(z["b2"], dtype=np.float64).reshape(-1)   # (k,)
                width = self.W1.shape[1]
            else:
                self.w = np.asarray(z["w"], dtype=np.float64).reshape(-1)
                self.b = float(np.asarray(z["b"]).reshape(-1)[0])
                width = len(self.w)
            self.width = width
            if not (width == len(self.mean) == len(self.scale)):
                self.why = "weights and scaler disagree on width"
                return
            tr = float(z["t_reject"]) if "t_reject" in z else float("nan")
            tc = float(z["t_confirm"]) if "t_confirm" in z else float("nan")
            self.t_reject = None if np.isnan(tr) else tr
            self.t_confirm = None if np.isnan(tc) else tc
            for k in ("sim_repeat", "expire_h", "reask_days"):
                if k in z:
                    setattr(self, k, float(z[k]))
            if "cat_names" in z and "cat_vecs" in z:
                self.cat_names = [str(c) for c in z["cat_names"]]
                self.cat_vecs = np.asarray(z["cat_vecs"], dtype=np.float32)
            if "notes" in z:
                self.notes = json.loads(str(z["notes"]))
            self.ok = True
        except Exception as exc:                                   # noqa: BLE001
            self.why = f"unreadable: {exc}"

    def p(self, x) -> Optional[float]:
        """P(a person would call this a police unit), or None if the model cannot say."""
        if not self.ok:
            return None
        if x is None:
            return None
        x = np.asarray(x, dtype=np.float64).reshape(-1)
        if x.shape[0] != self.width:
            return None            # a feature in the wrong place gives plausible nonsense
        zed = (x - self.mean) / np.where(self.scale == 0, 1.0, self.scale)
        if not self.mlp:
            return float(_sigmoid(float(zed @ self.w) + self.b))
        h = np.maximum(0.0, np.einsum("i,kih->kh", zed, self.W1) + self.b1)
        return float(np.mean(_sigmoid(np.einsum("kh,kh->k", h, self.W2) + self.b2)))

    def looks_like(self, emb) -> str:
        """Plain words for the reason line. Zero-shot, so it is a hint and never the decision."""
        if self.cat_vecs is None or not len(self.cat_names):
            return ""
        s = self.cat_vecs @ np.asarray(emb, dtype=np.float32).reshape(-1)
        # Every pen card looks like police to CLIP - that is why it is in the pen - so the
        # police word wins the argmax and says nothing. Report the nearest OTHER thing.
        for i in np.argsort(-s):
            if "police" not in self.cat_names[int(i)]:
                return self.cat_names[int(i)]
        return ""


class Memory:
    """What the pen has shown from each camera, and what was said about it.

    One row per pen card: its CLIP vector, when and where, the human verdict when one arrives,
    and the bot's own ruling. It is the bot's whole knowledge of "the same parked truck".
    """

    def __init__(self, path: Path = MEMORY):
        self.path = Path(path)
        if str(path) != ":memory:":
            # A moved memory that is not there (drive gone, wrong letter) must stop the bot. An
            # empty new one would forget every parked truck and every answer without a word.
            if self.path == MEMORY and MEMORY.parent != STATE and not self.path.exists():
                raise FileNotFoundError(f"memory.path names {self.path}, which is missing; "
                                        f"daily copy: {BACKUP}")
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.c = sqlite3.connect(str(path), timeout=60)
        self.c.row_factory = sqlite3.Row
        # Room for the whole file (110 MB): the default 2 MB re-read every card from disk each pass.
        self.c.execute("PRAGMA cache_size=-200000")
        # WAL: somebody reading this file (a retrain, a count) no longer locks the bot out. In the
        # old mode one long read cost 30 minutes of passes on 12-23 ("database is locked").
        self.c.execute("PRAGMA journal_mode=WAL")
        self.c.executescript("""
            CREATE TABLE IF NOT EXISTS items(
              sid INTEGER PRIMARY KEY, node TEXT, ts REAL, emb BLOB, x BLOB, head REAL, p REAL,
              bot TEXT, bot_rule TEXT, bot_reason TEXT, bot_at REAL, bot_mode TEXT,
              rep_of INTEGER, human TEXT, human_by TEXT, human_at REAL);
            CREATE INDEX IF NOT EXISTS items_node_ts ON items(node, ts);
            CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
        """)

    # -- writes ---------------------------------------------------------------
    def add(self, sid: int, node: str, ts: float, emb, head: Optional[float] = None,
            x=None) -> None:
        """Remember one pen card. `x` is the model's full input row (see features()): kept so
        the pen model can be retrained from this file alone, with no walk of the crop bank."""
        blob = np.asarray(emb, dtype=np.float16).reshape(-1).tobytes()
        xb = None if x is None else np.asarray(x, dtype=np.float16).reshape(-1).tobytes()
        self.c.execute("INSERT OR IGNORE INTO items(sid,node,ts,emb,x,head) VALUES(?,?,?,?,?,?)",
                       (int(sid), node or "", float(ts or 0), blob, xb, head))

    def set_human(self, sid: int, verdict: str, by: str = "", at: Optional[float] = None) -> bool:
        """verdict: 'cop' | 'not'. Returns True if a row was there to take it."""
        cur = self.c.execute("UPDATE items SET human=?, human_by=?, human_at=? WHERE sid=?",
                             (verdict, by, at or time.time(), int(sid)))
        return cur.rowcount > 0

    def set_bot(self, sid: int, d: dict, mode: str) -> None:
        self.c.execute("UPDATE items SET p=?, bot=?, bot_rule=?, bot_reason=?, bot_at=?, "
                       "bot_mode=?, rep_of=? WHERE sid=?",
                       (d.get("p"), d.get("verdict"), d.get("rule"), d.get("reason"),
                        time.time(), mode, (d.get("repeat") or {}).get("sid"), int(sid)))

    def commit(self) -> None:
        self.c.commit()

    def backup(self, to: Path = BACKUP) -> None:
        """A whole copy beside the other bot files, swapped in only when it is complete."""
        tmp = Path(to).with_suffix(".tmp")
        tmp.unlink(missing_ok=True)
        out = sqlite3.connect(str(tmp))
        try:
            self.c.backup(out)
        finally:
            out.close()
        tmp.replace(to)

    def get(self, sid: int):
        return self.c.execute("SELECT * FROM items WHERE sid=?", (int(sid),)).fetchone()

    def meta(self, k: str, v: Optional[str] = None) -> Optional[str]:
        if v is not None:
            self.c.execute("INSERT OR REPLACE INTO meta(k,v) VALUES(?,?)", (k, v))
            return v
        r = self.c.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
        return r["v"] if r else None

    # -- the repeat rule --------------------------------------------------------
    def repeat(self, node: str, emb, ts: float, sim_repeat: float = SIM_REPEAT,
               expire_h: float = EXPIRE_H, reask_days: float = REASK_DAYS,
               exclude_sid: Optional[int] = None) -> Optional[dict]:
        """Is this the same parked vehicle a person already rejected on this camera?

        Returns None (no, or not safe to say) or a dict describing the match.

        The chain: a card matches a human-rejected card, or a card the bot itself suppressed as
        a repeat, seen on the same camera within `expire_h`. So a truck parked for a month stays
        known as long as it keeps being seen, and is forgotten `expire_h` after its last
        appearance.
        """
        if not node or _is_mobile(node):
            return None            # a moving camera has no "same place"
        rows = self.c.execute(
            "SELECT sid, ts, emb, human, human_at, bot, bot_rule, rep_of FROM items "
            "WHERE node=? AND ts<=? AND ts>=? AND sid IS NOT ? "
            "AND (human IS NOT NULL OR (bot='not' AND bot_rule='repeat'))",
            (node, float(ts), float(ts) - expire_h * 3600.0, exclude_sid)).fetchall()
        if not rows:
            return None
        e = np.asarray(emb, dtype=np.float32).reshape(-1)
        M = np.stack([np.frombuffer(r["emb"], dtype=np.float16).astype(np.float32) for r in rows])
        sims = M @ e
        neg = [i for i, r in enumerate(rows) if r["human"] == "not" or (r["human"] is None and r["bot"] == "not")]
        pos = [i for i, r in enumerate(rows) if r["human"] == "cop"]
        if not neg:
            return None
        bi = max(neg, key=lambda i: sims[i])
        if sims[bi] < sim_repeat:
            return None
        best_pos = max((float(sims[i]) for i in pos), default=-1.0)
        if best_pos >= float(sims[bi]) - POLICE_MARGIN:
            return None            # it looks as much like a CONFIRMED unit: a person decides
        root = self._root(rows[bi])
        if root is None:
            return None
        # re-ask: the last time a PERSON ruled on this family
        if float(ts) - float(root["human_at"] or root["ts"] or 0) > reask_days * 86400.0:
            return None
        n = 1 + sum(1 for i in neg if sims[i] >= sim_repeat)
        return {"sid": int(rows[bi]["sid"]), "root": int(root["sid"]), "sim": float(sims[bi]),
                "age_h": (float(ts) - float(rows[bi]["ts"])) / 3600.0, "seen": n,
                "best_police_sim": best_pos}

    def _root(self, row):
        """Walk a bot-suppressed card back to the human rejection it descends from."""
        seen = set()
        while row is not None and row["human"] is None:
            if row["sid"] in seen or row["rep_of"] is None:
                return None
            seen.add(row["sid"])
            row = self.c.execute("SELECT sid, ts, human, human_at, rep_of FROM items WHERE sid=?",
                                 (row["rep_of"],)).fetchone()
        return row if (row is not None and row["human"] == "not") else None


def _is_mobile(node: str) -> bool:
    """Dashcams and drive sessions: no fixed view, so no parked-repeat reasoning."""
    n = (node or "").lower()
    return n.startswith("driving ") or "dash" in n or "portable" in n


def group_pending(cards: list, sim_repeat: float = SIM_REPEAT, expire_h: float = EXPIRE_H) -> dict:
    """Look-alikes among cards still WAITING for a person. {member sid: (lead sid, similarity)}.

    `cards` = [(sid, node, ts, emb)]. Per fixed camera, in time order, a card joins the group
    of the most similar earlier card within `expire_h` if they look at least `sim_repeat` alike;
    the first card of a group is its lead. The lead is what a person is shown, with a count.

    This is the half of "the same parked truck" the repeat memory cannot reach: he reviews in
    batches, so most repeats are ALREADY in the pen by the time the first one is answered
    (measured on history: the forward-only rule caught 1% of junk, grouping 8 to 17%).
    Nothing is decided here - a person's answer to the lead is what settles the group.
    """
    by_node: dict = {}
    for sid, node, ts, emb in cards:
        if node and not _is_mobile(node):
            by_node.setdefault(node, []).append((float(ts), int(sid), np.asarray(emb, dtype=np.float32).reshape(-1)))
    out: dict = {}
    for node, L in by_node.items():
        L.sort(key=lambda c: (c[0], c[1]))
        lead = {}
        for i, (ts, sid, e) in enumerate(L):
            best, bj = sim_repeat, None
            for j in range(i - 1, -1, -1):
                if ts - L[j][0] > expire_h * 3600.0:
                    break
                s_ = float(e @ L[j][2])
                if s_ >= best:
                    best, bj = s_, j
            if bj is None:
                lead[sid] = sid
            else:
                lead[sid] = lead[L[bj][1]]
                out[sid] = (lead[sid], best)
    return out


def judge(model: Model, mem: Optional[Memory], sid: int, node: str, ts: float, emb, x,
          use_repeat: bool = True, use_model: bool = True) -> dict:
    """One card -> {verdict, p, reason, rule, repeat?}. Pure: reads memory, writes nothing."""
    p = model.p(x) if model.ok else None
    out = {"sid": int(sid), "verdict": "unsure", "p": p, "rule": "", "reason": "",
           "decided_by": "bot"}
    if use_repeat and mem is not None:
        rep = mem.repeat(node, emb, ts, model.sim_repeat, model.expire_h, model.reask_days,
                         exclude_sid=sid)
        if rep:
            out.update(verdict="not", rule="repeat", repeat=rep, reason=(
                f"same parked vehicle as #{rep['root']}, which a reviewer rejected on this camera "
                f"(looks {rep['sim']:.0%} alike, last seen {rep['age_h']:.0f} h ago, "
                f"{rep['seen']} times)"))
            return out
    if not use_model or p is None:
        if p is None and use_model:
            out["reason"] = model.why or "no model"
        return out
    like = model.looks_like(emb)
    if model.t_reject is not None and p <= model.t_reject:
        out.update(verdict="not", rule="model", reason=(
            f"pen model {p:.3f} (reject bar {model.t_reject:.3f})"
            + (f": looks like {like}" if like else "")))
    elif model.t_confirm is not None and p >= model.t_confirm:
        out.update(verdict="cop", rule="model",
                   reason=f"pen model {p:.3f} (confirm bar {model.t_confirm:.3f})")
    else:
        out["reason"] = f"pen model {p:.3f}: left for a person" + (f" (looks like {like})" if like else "")
    return out


def log_decision(d: dict, mode: str, extra: Optional[dict] = None, path: Path = DECISIONS) -> None:
    """Append one decision. decided_by is ALWAYS 'bot'."""
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {"at": time.time(), "mode": mode, **{k: v for k, v in d.items() if k != "x"},
           "decided_by": "bot"}
    if extra:
        row.update(extra)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")
