"""Freeze test_pine_real / dev_pine_real manifests from a folder of REAL, HAND-LABELLED receipts.

Input: --src DIR of processed-schema json docs (*.json), each with `lang` ("es"|"en") and `ground_truth`
(see scripts/README.md). This script never creates or fabricates receipts: with fewer than MIN_DOCS valid
docs (or fewer than MIN_DOCS/2 per language) it refuses to run -- label more real receipts first.

Split: seeded shuffle per language; both languages contribute equally (m = min(n_es, n_en) each), the first
ceil(test_frac*m) per language go to test, the rest of the balanced pool to dev. Surplus docs of the larger
language are left out (listed in the manifest). Existing manifests are never overwritten without --force
(frozen test set).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import sys
from pathlib import Path

MIN_DOCS = 150
LANGS = ("es", "en")


def load_valid(src: Path):
    docs, bad = [], []
    for f in sorted(src.glob("*.json")):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except ValueError:
            bad.append(f.name)
            continue
        if d.get("lang") in LANGS and isinstance(d.get("ground_truth"), dict) and d.get("id"):
            docs.append((d, f))
        else:
            bad.append(f.name)
    return docs, bad


def make_split(docs, seed: int, test_frac: float):
    by = {l: sorted([(d["id"], f) for d, f in docs if d["lang"] == l]) for l in LANGS}
    for l in LANGS:
        random.Random(f"{seed}-{l}").shuffle(by[l])
    m = min(len(by[l]) for l in LANGS)
    k = math.ceil(test_frac * m)
    test = {l: by[l][:k] for l in LANGS}
    dev = {l: by[l][k:m] for l in LANGS}
    left = {l: by[l][m:] for l in LANGS}
    return test, dev, left


def manifest(name, part, seed, src):
    items = [{"id": i, "lang": l, "sha256": hashlib.sha256(f.read_bytes()).hexdigest()}
             for l in LANGS for i, f in part[l]]
    return {"name": name, "seed": seed, "src": str(src), "n": len(items),
            "per_lang": {l: len(part[l]) for l in LANGS}, "items": items}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True, help="folder of labelled real receipts (*.json)")
    ap.add_argument("--out", default=str(Path(__file__).resolve().parent.parent))
    ap.add_argument("--seed", type=int, default=1234)
    ap.add_argument("--test-frac", type=float, default=0.6)
    ap.add_argument("--force", action="store_true", help="overwrite frozen manifests")
    a = ap.parse_args()
    src = Path(a.src)
    docs, bad = load_valid(src) if src.is_dir() else ([], [])
    n = {l: sum(d["lang"] == l for d, _ in docs) for l in LANGS}
    if len(docs) < MIN_DOCS or min(n.values()) < MIN_DOCS // 2:
        sys.exit(f"REFUSING: found {len(docs)} valid labelled receipts (es={n['es']}, en={n['en']}, "
                 f"{len(bad)} invalid) in '{src}'. Need >= {MIN_DOCS} total and >= {MIN_DOCS // 2} per language. "
                 "You must label more REAL receipts yourself; this tool never fabricates data.")
    out = Path(a.out)
    paths = {k: out / f"{k}_pine_real.json" for k in ("test", "dev")}
    if not a.force and any(p.exists() for p in paths.values()):
        sys.exit("REFUSING: manifest already exists (frozen). Use --force only if you really mean to re-freeze.")
    out.mkdir(parents=True, exist_ok=True)
    test, dev, left = make_split(docs, a.seed, a.test_frac)
    for k, part in (("test", test), ("dev", dev)):
        m = manifest(f"{k}_pine_real", part, a.seed, src)
        m["unused_surplus"] = {l: [i for i, _ in left[l]] for l in LANGS}
        paths[k].write_text(json.dumps(m, indent=1), encoding="utf-8")
        print(f"{paths[k]}: n={m['n']} per_lang={m['per_lang']}")


if __name__ == "__main__":
    main()
