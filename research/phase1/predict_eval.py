"""Runs the exported ONNX models over labelled docs, writes <id>.json predictions and scores them with eval_fields.py.

  python research/phase1/predict_eval.py --model OUT --real research/data/processed/cord research/data/processed/sroie
         [--split test] [--synth DIR --synth-holdout 100] [--compare-pred DIR] [--out report.json]

Scoring calls eval_fields.evaluate / evaluate_extended (same functions the CLI uses) so numbers are comparable with
the heuristic baseline. Note: the Python decode here has no accounting reconciler or ML guard (those live in C#), so
'accounting_reconciliation_rate' and TAX confidence are NOT representative of the shipped extractor.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "scripts"))

import eval_fields as E  # noqa: E402
import features as F  # noqa: E402
from decode import decode  # noqa: E402
from train_lgbm import load_dir  # noqa: E402


def predict_docs(model_dir: Path, docs, pred_dir: Path | None = None):
    import numpy as np
    import onnxruntime as ort

    meta = json.loads((model_dir / "lgbm_meta.json").read_text(encoding="utf-8"))
    assert meta["schema"] == F.FEATURE_SCHEMA, "model trained with a different feature schema"
    role = ort.InferenceSession(str(model_dir / "role_classifier.onnx"), providers=["CPUExecutionProvider"])
    pairf = model_dir / "pair_linker.onnx"
    pair = ort.InferenceSession(str(pairf), providers=["CPUExecutionProvider"]) if pairf.exists() else None
    preds = {}
    for d in docs:
        words = [{"text": w["text"], "box": w["box"]} for w in d["words"]]
        if not words:
            preds[d["id"]] = {"id": d["id"]}
            continue
        probs = role.run(["probabilities"], {"features": np.asarray(F.token_features(words), dtype=np.float32)})[0]
        pp = []
        pf = F.pair_features(words)
        if pair is not None and pf:
            pp = pair.run(["probabilities"], {"features": np.asarray(pf, dtype=np.float32)})[0][:, 1].tolist()
        p = decode(words, probs.tolist(), pp)
        p["id"] = d["id"]
        preds[d["id"]] = p
        if pred_dir:
            pred_dir.mkdir(parents=True, exist_ok=True)
            (pred_dir / f"{d['id']}.json").write_text(json.dumps(p), encoding="utf-8")
    return preds


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", required=True)
    ap.add_argument("--real", nargs="*", default=[])
    ap.add_argument("--splits", default=str(HERE.parent / "splits.json"))
    ap.add_argument("--split", default="test", choices=["train", "val", "test"])
    ap.add_argument("--synth", nargs="*", default=[])
    ap.add_argument("--synth-holdout", type=int, default=0, help="score the last N synth docs of each --synth dir")
    ap.add_argument("--pred-out", default=None)
    ap.add_argument("--compare-pred", default=None, help="a directory of another system's <id>.json (e.g. heuristic)")
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    ids = set(json.loads(Path(a.splits).read_text(encoding="utf-8"))["splits"][a.split])
    groups = {}
    real = [d for r in a.real for d in load_dir(Path(r), ids)]
    if real:
        groups["real_" + a.split] = real
    synth = [d for s in a.synth for d in list(load_dir(Path(s), None))[-a.synth_holdout:]] if a.synth_holdout else []
    if synth:
        groups["synth_holdout"] = synth
    model = Path(a.model)
    report = {}
    for gname, docs in groups.items():
        preds = predict_docs(model, docs, Path(a.pred_out) / gname if a.pred_out else None)
        rep = {"n_docs": len(docs), **E.evaluate(docs, preds), "by_source": {
            s: E.evaluate([d for d in docs if d["source"] == s], preds) for s in sorted({d["source"] for d in docs})}}
        if any(d.get("line_items") is not None for d in docs):
            rep["extended"] = E.evaluate_extended(docs, preds)
        if a.compare_pred:
            cp = {}
            for f in Path(a.compare_pred).glob("*.json"):
                p = json.loads(f.read_text(encoding="utf-8"))
                cp[p["id"]] = p
            cdocs = [d for d in docs if d["id"] in cp]
            rep["compare_pred"] = {"n_docs": len(cdocs), **E.evaluate(cdocs, cp)} if cdocs else "no overlapping ids"
        report[gname] = rep
        key = [k for k in rep if k.startswith("macro_f1_4_fields")][0]
        print(f"== {gname}: {len(docs)} docs  {key} = {rep[key]}")
        for f, v in rep["per_field"].items():
            print(f"   {f:9s} P={v['precision']:.3f} R={v['recall']:.3f} F1={v['f1']:.3f}  ({v['status']})")
        for s, r in rep["by_source"].items():
            print(f"   [{s}] macro_f1_4_fields={r[key]}")
        if "extended" in rep:
            ex = rep["extended"]
            print(f"   line_item_f1={ex['line_item_f1']['f1']} two_row_grouping_f1={ex['two_row_grouping_f1']['f1']}")
        if a.compare_pred and isinstance(rep["compare_pred"], dict):
            print(f"   compare_pred {key} = {rep['compare_pred'][key]} on {rep['compare_pred']['n_docs']} docs")
    if a.out:
        Path(a.out).write_text(json.dumps(report, indent=1), encoding="utf-8")
        print("wrote", a.out)


if __name__ == "__main__":
    main()
