"""Writes the Python<->C# parity fixture for Pine-SpatialGraphFormer (inputs + expected tensors + decoded output).

  python research/phase2/gen_parity_fixtures.py [--models DIR] [--out tests/Pine.Tests.Unit/Ai/Extraction/Fixtures/spatialgraph_parity.json]

DIR holds model_int8.onnx, tokenizer.json, calibration.json (default: research/checkpoints/pine_spatialgraphformer,
else research/colab/pine_spatialgraphformer_models (2)). Needs: numpy, onnxruntime, tokenizers.
RUN IT WITH THE onnxruntime VERSION OF Directory.Packages.props (Microsoft.ML.OnnxRuntime, 1.29.0): the INT8 graph is not
bit-stable across versions (1.32.0 differs from 1.29.0 by 0.1 logit on one test receipt and flips one link argmax).

Cases: synthetic receipts at noise 0.3 and 0.6 (synth_receipts.generate) and real CORD processed labels when present
locally. Words carry x,y,w,h exactly representable as float32 (what OcrWord holds) and a float32 confidence.
Expected values, all from the Python path (features.doc_features / onnxruntime / features.decode_doc):
  token ids, char ids, morph (shortest decimal that round-trips float32 -> C# compares bits), bboxes, reading-order rows,
  node logits (5 decimals), link argmax + per-row max link logit, node argmax + confidence, decoded fields/line_items.
Also a tokenizer table: word -> full BPE ids, for exact tokenizer parity beyond the first four ids.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
RESEARCH = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(RESEARCH / "scripts"))

import features as F  # noqa: E402
import synth_receipts as S  # noqa: E402

DEFAULT_OUT = RESEARCH.parent / "tests" / "Pine.Tests.Unit" / "Ai" / "Extraction" / "Fixtures" / "spatialgraph_parity.json"
MODEL_DIRS = [RESEARCH / "checkpoints" / "pine_spatialgraphformer", RESEARCH / "colab" / "pine_spatialgraphformer_models (2)"]
CORD_DIR = RESEARCH / "data" / "processed" / "cord" / "labels"
EDGE_WORDS = ["Nº", "TÓTAL", "S/.", "€12,50", "US$", "1.234,56", "JABON13.1923", "x2", "2x", "Rp35.000", "ñandú", "CAFÉ",
              "A/B", "(5,00)", "50%", "12:30:45", "2026-03-05", "05/03/2026", "ﬁne", "Ａ１", "0.", "99", "--", "",
              "#123", "ÁÉÍÓÚ", "Straße", "İstanbul", "100%", "a_b", "x²"]


def f32(v: float) -> float:
    return float(np.float32(v))


def short32(v) -> str:
    v = np.float32(v)
    for p in range(1, 10):
        s = f"{float(v):.{p}g}"
        if np.float32(float(s)) == v:
            return s
    return f"{float(v):.9g}"


def pick(docs, lo=30, hi=60, count=2):
    return [d for d in docs if lo <= len(d["words"]) <= hi][:count]


def quantise(doc: dict) -> dict:
    """Round-trip every box through float32 x,y,w,h exactly as the C# side (OcrWord) will hold it."""
    words = []
    for w in doc["words"]:
        x0, y0, x1, y1 = (np.float32(v) for v in w["box"])
        x, y, ww, hh = x0, y0, np.float32(x1 - x0), np.float32(y1 - y0)
        words.append({"text": w["text"], "x": float(x), "y": float(y), "w": float(ww), "h": float(hh),
                      "conf": f32(w.get("conf", 0.9)),
                      # the box the C# side reconstructs: Right = X + Width in float32
                      "box": [float(x), float(y), float(np.float32(x + ww)), float(np.float32(y + hh))]})
    return {"id": doc["id"], "words": words}


def softmax_conf(node: np.ndarray, temperature: float):
    z = node / temperature
    z = z - z.max(-1, keepdims=True)
    p = np.exp(z)
    p /= p.sum(-1, keepdims=True)
    return p.argmax(-1), p.max(-1)


def build_case(name: str, doc: dict, tok: F.Tok, sess, temperature: float) -> dict:
    q = quantise(doc)
    f = F.doc_features({"id": q["id"], "words": [{"text": w["text"], "box": w["box"], "conf": w["conf"]} for w in q["words"]]},
                       tok, with_targets=False)
    n = f["n"]
    out = sess.run(None, {"subword_ids": f["subword_ids"][None], "char_ids": f["char_ids"][None],
                          "morph_features": f["morph"][None], "bboxes": f["bboxes"][None]})
    node, link = out[0][0], out[1][0]
    pred, conf = softmax_conf(node, temperature)
    link_pred = link.argmax(-1)
    decoded = F.decode_doc(f, pred, conf, link_pred)
    return {
        "name": name, "n": n,
        "words": [{k: w[k] for k in ("text", "x", "y", "w", "h", "conf")} for w in q["words"]],
        "rows": f["rows"],
        "subword_ids": f["subword_ids"].reshape(-1).tolist(),
        "char_ids": f["char_ids"].reshape(-1).tolist(),
        "morph": [short32(v) for v in f["morph"].reshape(-1)],
        "bboxes": [short32(v) for v in f["bboxes"].reshape(-1)],
        "node_logits": [round(float(v), 5) for v in node.reshape(-1)],
        "node_pred": pred.tolist(),
        "node_conf": [round(float(v), 6) for v in conf],
        "link_pred": link_pred.tolist(),
        "link_row_max": [round(float(v), 5) for v in link.max(-1)],
        "decoded": decoded,
    }


def tokenizer_table(tok: F.Tok, docs: list[dict]) -> list:
    words = list(EDGE_WORDS)
    seen = set(words)
    for d in docs:
        for w in d["words"]:
            if w["text"] not in seen:
                seen.add(w["text"])
                words.append(w["text"])
    return [[t, tok.tk.encode(t).ids] for t in words]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--models", type=Path, default=None)
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--seed", type=int, default=7)
    a = ap.parse_args()
    models = a.models or next((d for d in MODEL_DIRS if (d / "model_int8.onnx").exists()), None)
    if models is None:
        sys.exit("model_int8.onnx not found; pass --models")
    import onnxruntime as ort
    sess = ort.InferenceSession(str(models / "model_int8.onnx"), providers=["CPUExecutionProvider"])
    temperature = float(json.loads((models / "calibration.json").read_text(encoding="utf-8"))["node_temperature"])
    tok = F.Tok(models / "tokenizer.json")

    cases, corpus = [], []
    for noise in (0.3, 0.6):
        docs = [S.generate(i, seed=a.seed, noise=noise) for i in range(120)]
        for k, d in enumerate(pick(docs)):
            cases.append(build_case(f"synth_noise{noise}_{k}", d, tok, sess, temperature))
        corpus += docs[:20]
    if CORD_DIR.exists():
        cord = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(CORD_DIR.glob("cord_test_*.json"))[:150]]
        for k, d in enumerate(pick(cord, 35, 60, 2)):
            cases.append(build_case(f"cord_{d['id']}", d, tok, sess, temperature))
        corpus += cord[:60]
    fixture = {"schema": "pine-spatialgraph-parity-v1", "temperature": temperature, "node_labels": F.NODE_LABELS,
               "tokenizer": tokenizer_table(tok, corpus), "cases": cases}
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text(json.dumps(fixture, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"wrote {a.out} ({a.out.stat().st_size / 1024:.0f} KB): {len(cases)} cases, {len(fixture['tokenizer'])} tokenizer words")


if __name__ == "__main__":
    main()
