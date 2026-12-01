"""Train the Latin BPE tokenizer (default 8192) for Pine-SpatialGraphFormer with HF `tokenizers` (Apache-2.0).

Corpus = OCR word texts of the label JSONs: synthetic ES/EN receipts + (optionally) CORD / SROIE train docs.
Never reads WildReceipt/XFUND/FUNSD. Lowercased, digits split individually (so '18.2420' never explodes the
vocab), whitespace/punctuation pre-split. Ids: 0 = [PAD], 1 = [UNK]. The learned vocab can be smaller than
--vocab-size when the corpus is small (BPE stops when no pair is left); the model embedding is sized
by Config.vocab_size, so unused rows are simply never hit.

  python train_tokenizer.py --out tokenizer.json --dirs data/synth/labels data/processed/cord/labels \
      data/processed/sroie/labels [--splits ../splits.json]
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path


def iter_texts(dirs, allowed_ids=None):
    for d in dirs:
        for f in sorted(Path(d).glob("*.json")):
            doc = json.loads(f.read_text(encoding="utf-8"))
            if allowed_ids is not None and doc["source"] != "synth" and doc["id"] not in allowed_ids:
                continue  # keep dev/test text out of the tokenizer corpus
            for w in doc["words"]:
                yield w["text"]


def train(texts, vocab_size: int, out: Path):
    from tokenizers import Tokenizer, models, normalizers, pre_tokenizers, trainers
    tk = Tokenizer(models.BPE(unk_token="[UNK]"))
    tk.normalizer = normalizers.Sequence([normalizers.NFKC(), normalizers.Lowercase()])
    tk.pre_tokenizer = pre_tokenizers.Sequence([pre_tokenizers.Whitespace(),
                                                pre_tokenizers.Digits(individual_digits=True)])
    tr = trainers.BpeTrainer(vocab_size=vocab_size, special_tokens=["[PAD]", "[UNK]"], min_frequency=2,
                             show_progress=False)
    tk.train_from_iterator(texts, tr)
    out.parent.mkdir(parents=True, exist_ok=True)
    tk.save(str(out))
    return tk


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dirs", nargs="+", required=True, help="label dirs (synth + cord + sroie)")
    ap.add_argument("--splits", type=Path, default=None, help="splits.json: real docs restricted to its train ids")
    ap.add_argument("--vocab-size", type=int, default=8192)
    ap.add_argument("--out", type=Path, default=Path("tokenizer.json"))
    a = ap.parse_args()
    allowed = set(json.loads(a.splits.read_text(encoding="utf-8"))["splits"]["train"]) if a.splits else None
    tk = train(iter_texts(a.dirs, allowed), a.vocab_size, a.out)
    print(f"tokenizer: vocab={tk.get_vocab_size()} -> {a.out} ({a.out.stat().st_size / 1e6:.3f} MB)")


if __name__ == "__main__":
    main()
