"""CLIP embeddings for a directory of crops. Cached, because they never change.

CLIP is frozen and used purely as a feature extractor here. Everything SparrowMap
gets for free from its pretraining - tolerance of lighting, viewpoint, weather,
partial occlusion - is retained; the only part being replaced is the decision
boundary, which is the part measured to be broken (it calls POLICE on 40% of
ordinary traffic).

Embeddings are cached to a .npz keyed by the file's content hash, so re-running
after adding a few hundred new labels only embeds the new ones. On a 2070 Super
this is the difference between seconds and a coffee break, and it is what makes
retraining-on-every-new-label practical rather than a chore nobody does.

    python train\\embed.py --dir data\\training_public
    python train\\embed.py --dir data\\training          # the node's own bank
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import DATA   # noqa: E402

CACHE = DATA / "embeddings"
EXTS = {".jpg", ".jpeg", ".png", ".webp"}


def file_key(p: Path) -> str:
    return hashlib.blake2b(p.read_bytes(), digest_size=12).hexdigest()


def embed_only(root: Path, only, batch: int = 32) -> dict:
    """{keys, vecs, paths} for JUST these images, from a small cache of its own.

    Keyed by the path under root, not by the bytes: a banked crop is named after its own
    bytes (detect/bank.py) and is never rewritten. So a cached crop costs no disk read at all.
    Before 12-21 this loaded the embeddings of the whole 655k-crop bank (5 GB of memory, on a
    PC that then ran out and lost other programs) and re-read every labelled picture nightly.
    """
    files = {str(Path(f).relative_to(root)): Path(f) for f in only}
    small, full = CACHE / (root.name + ".labelled.npz"), CACHE / (root.name + ".npz")
    CACHE.mkdir(parents=True, exist_ok=True)
    known: dict[str, np.ndarray] = {}
    src = small if small.exists() else full          # the first run takes its rows from the big one
    if src.exists():
        # 32 MB reads: numpy asks for a few KB at a time, over an hour for the big file on a busy disk
        with open(src, "rb", buffering=32 << 20) as fh, np.load(fh, allow_pickle=True) as z:
            names = z["paths"]
            rows = [(i, str(n)) for i, n in enumerate(names) if src is small or str(n) in files]
            del names
            v = z["vecs"]
            known = {n: v[i].copy() for i, n in rows}
            del v
        print(f"  {len(known)} embeddings cached ({src.name})", flush=True)
    todo = [(rel, f) for rel, f in files.items() if rel not in known]
    keys, vecs, paths, new = [], [], [], {}
    if todo:
        print(f"  {len(todo)} to embed", flush=True)
        from PIL import Image
        from detect.vehicle_id import VehicleIdentifier
        vid = VehicleIdentifier()
        imgs, names = [], []
        for n, (rel, f) in enumerate(todo, 1):
            img = cv2.imread(str(f)) if f.exists() else None      # pruned crops stay out
            if img is not None:
                imgs.append(Image.fromarray(cv2.cvtColor(img, cv2.COLOR_BGR2RGB)))
                names.append((rel, rel))
            if imgs and (len(imgs) >= batch or n == len(todo)):
                _flush(vid, vid.torch, imgs, names, keys, vecs, paths, new)
                imgs, names = [], []
        known.update({rel: v for rel, (v, _) in new.items()})
    if known and (new or src is not small):
        tmp = CACHE / (root.name + ".labelled.tmp.npz")
        np.savez(tmp, paths=np.array(list(known)), vecs=np.array(list(known.values())))
        os.replace(tmp, small)
    have = [r for r in files if r in known]
    print(f"  {len(have)} embeddings ready, {len(new)} new", flush=True)
    return {"keys": have, "vecs": np.array([known[r] for r in have]), "paths": have}


def embed_dir(root: Path, batch: int = 32, only=None) -> dict:
    """{keys, vecs, paths} for images under root.

    Normally walks the whole tree. If `only` is given (an iterable of image
    Paths), embeds JUST those. The measurement needs the ~1,900 LABELLED crops,
    not the 655k-crop bank - walking and embedding the whole bank held the 8 GB
    GPU for hours and starved box_puller's CLIP.
    """
    if only is not None:
        return embed_only(root, only, batch)
    from detect.vehicle_id import VehicleIdentifier
    vid = VehicleIdentifier()
    torch = vid.torch

    CACHE.mkdir(parents=True, exist_ok=True)
    cache_file = CACHE / (root.name + ".npz")
    keys: list[str] = []
    vecs: list[np.ndarray] = []
    paths: list[str] = []
    known: dict[str, np.ndarray] = {}
    if cache_file.exists():
        z = np.load(cache_file, allow_pickle=True)
        for k, v in zip(z["keys"], z["vecs"]):
            known[str(k)] = v
        print(f"  {len(known)} embeddings cached")

    files = [f for f in sorted(root.rglob("*")) if f.suffix.lower() in EXTS]

    todo, batch_imgs = [], []
    from PIL import Image

    for f in files:
        if not f.exists():           # a labelled crop may have been pruned
            continue
        k = file_key(f)
        rel = str(f.relative_to(root))
        if k in known:
            keys.append(k); vecs.append(known[k]); paths.append(rel)
            continue
        img = cv2.imread(str(f))
        if img is None:
            continue
        batch_imgs.append(Image.fromarray(cv2.cvtColor(img, cv2.COLOR_BGR2RGB)))
        todo.append((k, rel))
        if len(batch_imgs) >= batch:
            _flush(vid, torch, batch_imgs, todo, keys, vecs, paths)
            batch_imgs, todo = [], []
    if batch_imgs:
        _flush(vid, torch, batch_imgs, todo, keys, vecs, paths)

    # The processed set IS the whole tree, so it is the cache.
    np.savez_compressed(cache_file, keys=np.array(keys),
                        vecs=np.array(vecs), paths=np.array(paths))
    print(f"  {len(keys)} embeddings -> {cache_file}")
    return {"keys": keys, "vecs": np.array(vecs), "paths": paths}


def _flush(vid, torch, imgs, todo, keys, vecs, paths, new=None):
    with torch.no_grad():
        inp = vid.proc(images=imgs, return_tensors="pt").to(vid.device)
        f = vid.model.get_image_features(**inp)
        f = (f / f.norm(dim=-1, keepdim=True)).float().cpu().numpy()
    for (k, rel), v in zip(todo, f):
        keys.append(k); vecs.append(v); paths.append(rel)
        if new is not None:
            new[k] = (v, rel)
    print(f"    embedded {len(keys)}", end="\r")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    args = ap.parse_args()
    root = Path(args.dir)
    if not root.is_dir():
        raise SystemExit(f"not a directory: {root}")
    print(f"embedding {root}")
    embed_dir(root)


if __name__ == "__main__":
    main()
