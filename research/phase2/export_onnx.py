"""Export Pine-SpatialGraphFormer to ONNX (opset 17, dynamic batch + sequence axes), apply dynamic INT8
quantization (onnxruntime), verify onnxruntime vs torch, report size (model + tokenizer vocab).

  pip install torch onnx onnxruntime onnxscript tokenizers
  python export_onnx.py --checkpoint runs/p2/best.pt --tokenizer tokenizer.json --out runs/p2/onnx \
      [--calibration runs/p2/calibration.json]

Contract (batch 1 in production; N = OCR words, dynamic):
  inputs : subword_ids int64 [B,N,4], char_ids int64 [B,N,16], morph_features f32 [B,N,16], bboxes f32 [B,N,6]
  outputs: node_logits f32 [B,N,17], link_logits f32 [B,N,N]
No attention mask input: production runs one receipt (no padding). Relative 2D geometry is computed inside the graph.

Checks:  FP32 ONNX vs torch  : max |diff| <= --fp32-atol (hard fail)
         INT8 ONNX vs torch  : node argmax agreement >= --min-agree and link argmax agreement >= --min-agree
                               (INT8 is lossy, so logits are only compared by agreement + max diff reported).
Size gates: target <= 15 MB (model_int8.onnx + tokenizer.json), hard <= 20 MB (exit code 2 if exceeded).
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

import numpy as np
import torch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "scripts"))

from features import NODE_LABELS, Tok, collate, doc_features  # noqa: E402
from model import Config, SpatialGraphFormer, count_params  # noqa: E402

INPUT_NAMES = ["subword_ids", "char_ids", "morph_features", "bboxes"]
OUTPUT_NAMES = ["node_logits", "link_logits"]


class Export(torch.nn.Module):
    def __init__(self, m):
        super().__init__()
        self.m = m

    def forward(self, subword_ids, char_ids, morph_features, bboxes):
        return self.m(subword_ids, char_ids, morph_features, bboxes, None)


def load_model(ckpt: Path) -> SpatialGraphFormer:
    st = torch.load(ckpt, map_location="cpu", weights_only=True)
    m = SpatialGraphFormer(Config(**st["config"]))
    m.load_state_dict(st["state_dict"])
    return m.eval()


def export_fp32(model, path: Path, example: dict, opset: int = 17):
    ex = tuple(example[k] for k in ("subword_ids", "char_ids", "morph", "bboxes"))
    axes = {n: {0: "batch", 1: "seq"} for n in INPUT_NAMES + ["node_logits"]}
    axes["link_logits"] = {0: "batch", 1: "seq", 2: "seq_k"}
    torch.onnx.export(Export(model).eval(), ex, str(path), input_names=INPUT_NAMES, output_names=OUTPUT_NAMES,
                      dynamic_axes=axes, opset_version=opset, dynamo=False)


def quantize(src: Path, dst: Path, quantize_embeddings: bool = True):
    from onnxruntime.quantization import QuantType, quantize_dynamic
    ops = ["MatMul", "Gemm"] + (["Gather"] if quantize_embeddings else [])
    quantize_dynamic(str(src), str(dst), weight_type=QuantType.QInt8, op_types_to_quantize=ops)


def ort_run(path: Path, f: dict):
    import onnxruntime as ort
    s = ort.InferenceSession(str(path), providers=["CPUExecutionProvider"])
    feed = {"subword_ids": f["subword_ids"][None], "char_ids": f["char_ids"][None],
            "morph_features": f["morph"][None], "bboxes": f["bboxes"][None]}
    return s.run(None, feed)


def sample_feats(tok: Tok, n_docs: int = 8):
    import synth_receipts as sr
    return [doc_features(sr.generate(i, seed=123, noise=0.4), tok, with_targets=False) for i in range(n_docs)]


def verify(model, fp32: Path, int8: Path, feats: list[dict], fp32_atol: float, min_agree: float) -> dict:
    d32 = d8 = 0.0
    na = nn_ = la = ln = 0
    for f in feats:
        if f["n"] == 0:
            continue
        with torch.no_grad():
            t_node, t_link = model(torch.from_numpy(f["subword_ids"])[None], torch.from_numpy(f["char_ids"])[None],
                                   torch.from_numpy(f["morph"])[None], torch.from_numpy(f["bboxes"])[None], None)
        t_node, t_link = t_node[0].numpy(), t_link[0].numpy()
        o_node, o_link = (x[0] for x in ort_run(fp32, f))
        q_node, q_link = (x[0] for x in ort_run(int8, f))
        d32 = max(d32, float(np.abs(o_node - t_node).max()), float(np.abs(o_link - t_link).max()))
        d8 = max(d8, float(np.abs(q_node - t_node).max()))
        na += int((q_node.argmax(-1) == t_node.argmax(-1)).sum())
        nn_ += f["n"]
        la += int((q_link.argmax(-1) == t_link.argmax(-1)).sum())
        ln += f["n"]
    rep = {"docs": len(feats), "fp32_max_abs_diff_vs_torch": d32, "int8_node_max_abs_diff_vs_torch": d8,
           "int8_node_argmax_agreement": na / max(1, nn_), "int8_link_argmax_agreement": la / max(1, ln),
           "fp32_ok": d32 <= fp32_atol, "int8_ok": na / max(1, nn_) >= min_agree and la / max(1, ln) >= min_agree}
    return rep


def export_bundle(ckpt: Path, tokenizer: Path, out: Path, calibration: Path | None = None, opset: int = 17,
                  quantize_embeddings: bool = True, fp32_atol: float = 1e-3, min_agree: float = 0.9) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    model = load_model(ckpt)
    tok = Tok(tokenizer)
    feats = sample_feats(tok)
    ex = collate(feats[:2])
    fp32, int8 = out / "model_fp32.onnx", out / "model_int8.onnx"
    export_fp32(model, fp32, ex, opset)
    quantize(fp32, int8, quantize_embeddings)
    shutil.copy(tokenizer, out / "tokenizer.json")
    (out / "labels.json").write_text(json.dumps(NODE_LABELS), encoding="utf-8")
    (out / "config.json").write_text(json.dumps(model.cfg.to_dict(), indent=1), encoding="utf-8")
    if calibration and Path(calibration).exists():
        shutil.copy(calibration, out / "calibration.json")
    ver = verify(model, fp32, int8, feats, fp32_atol, min_agree)
    mb = lambda p: p.stat().st_size / 1e6  # noqa: E731
    size = {"params": count_params(model), "fp32_onnx_mb": round(mb(fp32), 3), "int8_onnx_mb": round(mb(int8), 3),
            "tokenizer_mb": round(mb(out / "tokenizer.json"), 3),
            "int8_plus_vocab_mb": round(mb(int8) + mb(out / "tokenizer.json"), 3)}
    size["meets_target_15mb"] = size["int8_plus_vocab_mb"] <= 15.0
    size["meets_hard_20mb"] = size["int8_plus_vocab_mb"] <= 20.0
    rep = {"opset": opset, "size": size, "parity": ver}
    (out / "export_report.json").write_text(json.dumps(rep, indent=1), encoding="utf-8")
    return rep


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--checkpoint", type=Path, required=True)
    ap.add_argument("--tokenizer", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--calibration", type=Path)
    ap.add_argument("--opset", type=int, default=17)
    ap.add_argument("--no-quantize-embeddings", action="store_true", help="keep Gather (embedding) tables FP32")
    ap.add_argument("--fp32-atol", type=float, default=1e-3)
    ap.add_argument("--min-agree", type=float, default=0.9)
    a = ap.parse_args()
    rep = export_bundle(a.checkpoint, a.tokenizer, a.out, a.calibration, a.opset, not a.no_quantize_embeddings,
                        a.fp32_atol, a.min_agree)
    print(json.dumps(rep, indent=1))
    if not rep["parity"]["fp32_ok"] or not rep["parity"]["int8_ok"]:
        sys.exit(1)
    if not rep["size"]["meets_hard_20mb"]:
        sys.exit(2)


if __name__ == "__main__":
    main()
