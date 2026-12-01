"""Phase 1: trains the LightGBM role classifier + 2-row pair linker and exports both to ONNX (TreeEnsembleClassifier).

  python research/phase1/train_lgbm.py --synth DIR [--real DIR ...] [--splits research/splits.json] --out OUT
      [--max-docs N] [--rounds 300] [--leaves 15]

--synth / --real take a directory containing labels/<id>.json (synth_receipts.py / convert_cord.py / convert_sroie.py).
Real docs are used only for ids in splits.json "train" (val ids feed early stopping), so the test split stays unseen.
Synthetic docs: the last 5% (by sorted id) are the validation set.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import warnings
from pathlib import Path

warnings.filterwarnings("ignore", category=UserWarning)
warnings.filterwarnings("ignore", message=".*eval_set.*")
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import features as F  # noqa: E402

ROLE_IDX = {r: i for i, r in enumerate(F.ROLES)}
FIELD_ROLES = {"MERCHANT", "DATE", "TOTAL", "TAX"}


# ---------------------------------------------------------------- labels
def _squash(s) -> str:
    return "".join(str(s).split()) if s is not None else ""


def word_roles(doc: dict) -> list[str]:
    """Role per word. Field labels (B-/I- stripped) win; otherwise words of a line item are split into
    ITEM_TOTAL / ITEM_PRICE (unit) / ITEM_QTY / ITEM_NAME by matching the item's printed strings (split decimals
    are matched by re-joining trailing words). Docs without line_items label everything else 'O'."""
    words = doc["words"]
    roles = ["O"] * len(words)
    items = doc.get("line_items") or []
    by_item: dict[int, list[int]] = {}
    for i, w in enumerate(words):
        lab = w.get("label", "O")
        if lab != "O" and lab[2:] in FIELD_ROLES:
            roles[i] = lab[2:]
        elif w.get("item_id") is not None:
            by_item.setdefault(w["item_id"], []).append(i)
    for iid, idx in by_item.items():
        if iid >= len(items):
            continue
        it = items[iid]
        left = list(idx)

        def take_suffix(target, role):
            target = _squash(target)
            if not target:
                return
            acc, picked = "", []
            for i in reversed(left):
                acc = _squash(words[i]["text"]) + acc
                picked.append(i)
                if acc == target:
                    for p in picked:
                        roles[p] = role
                        left.remove(p)
                    return
                if len(acc) > len(target):
                    return

        take_suffix(it.get("price"), "ITEM_TOTAL")
        take_suffix(it.get("unit_price"), "ITEM_PRICE")
        qty_done = False
        for i in list(left):
            if not qty_done and _squash(words[i]["text"]) == _squash(it.get("qty")):
                roles[i] = "ITEM_QTY"
                left.remove(i)
                qty_done = True
        for i in left:
            roles[i] = "ITEM_NAME"
    return roles


def pair_labels(doc: dict) -> list[int] | None:
    """1 when adjacent lines i, i+1 hold words of the same line item. None when the doc has no item annotation."""
    if doc.get("line_items") is None:
        return None
    words = [{"text": w["text"], "box": w["box"]} for w in doc["words"]]
    layout = F.line_layout(words)
    ids = [{doc["words"][i].get("item_id") for i in ln} - {None} for ln in layout]
    return [1 if ids[k] & ids[k + 1] else 0 for k in range(len(layout) - 1)]


# ---------------------------------------------------------------- data
def load_dir(d: Path, ids: set[str] | None):
    for f in sorted((d / "labels").glob("*.json")):
        if ids is not None and f.stem not in ids:
            continue
        yield json.loads(f.read_text(encoding="utf-8"))


def _featurize_doc(d):
    words = [{"text": w["text"], "box": w["box"]} for w in d["words"]]
    if not words:
        return [], [], [], []
    pl = pair_labels(d)
    return (F.token_features(words), [ROLE_IDX[r] for r in word_roles(d)],
            F.pair_features(words) if pl is not None else [], pl or [])


def featurize(docs, jobs=1):
    import numpy as np

    if jobs > 1 and len(docs) > 200:
        import multiprocessing as mp

        with mp.Pool(jobs) as pool:
            parts = pool.map(_featurize_doc, docs, chunksize=64)
    else:
        parts = [_featurize_doc(d) for d in docs]
    X, y, PX, py = [], [], [], []
    for a, b, c, e in parts:
        X += a
        y += b
        PX += c
        py += e
    return (np.asarray(X, dtype=np.float32).reshape(-1, F.TOKEN_FEATURE_COUNT), np.asarray(y, dtype=np.int64),
            np.asarray(PX, dtype=np.float32).reshape(-1, F.PAIR_FEATURE_COUNT), np.asarray(py, dtype=np.int64))


def build_sets(args):
    splits = json.loads(Path(args.splits).read_text(encoding="utf-8"))["splits"] if args.splits else None
    train, val = [], []
    for d in map(Path, args.synth):
        docs = list(load_dir(d, None))[: args.max_docs]
        cut = max(1, int(len(docs) * 0.95))
        train += docs[:cut]
        val += docs[cut:]
    for d in map(Path, args.real):
        train += list(load_dir(d, set(splits["train"]) if splits else None))
        val += list(load_dir(d, set(splits["val"]) if splits else None))
    return train, val


# ---------------------------------------------------------------- ONNX
def export(model, n_features: int, path: Path, opset: int):
    from onnxmltools import convert_lightgbm
    from onnxmltools.convert.common.data_types import FloatTensorType

    onx = convert_lightgbm(model, initial_types=[("features", FloatTensorType([None, n_features]))],
                           target_opset=opset, zipmap=False)
    for o in onx.graph.output:  # 'label' is declared [1] by the converter; make the batch dim symbolic (silences ORT warnings)
        d = o.type.tensor_type.shape.dim[0]
        d.ClearField("dim_value")
        d.dim_param = "N"
    path.write_bytes(onx.SerializeToString())
    return onx


def check_onnx(model, path: Path, X):
    import numpy as np
    import onnxruntime as ort

    sess = ort.InferenceSession(str(path), providers=["CPUExecutionProvider"])
    arr = np.asarray(X, dtype=np.float32)
    out = sess.run(None, {"features": arr})
    probs = np.asarray(out[1], dtype=np.float32)
    ref = model.predict_proba(arr)
    return {"outputs": [o.name for o in sess.get_outputs()], "shape": list(probs.shape),
            "max_abs_prob_diff": float(np.abs(probs - ref).max()),
            "argmax_agreement": float((probs.argmax(1) == ref.argmax(1)).mean()), "n_checked": int(len(arr))}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--synth", nargs="*", default=[])
    ap.add_argument("--real", nargs="*", default=[])
    ap.add_argument("--splits", default=str(HERE.parent / "splits.json"))
    ap.add_argument("--out", required=True)
    ap.add_argument("--max-docs", type=int, default=None, help="cap per synth dir (smoke tests)")
    ap.add_argument("--rounds", type=int, default=300)
    ap.add_argument("--leaves", type=int, default=15)
    ap.add_argument("--pair-rounds", type=int, default=120)
    ap.add_argument("--opset", type=int, default=13)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--jobs", type=int, default=4, help="featurization processes")
    ap.add_argument("--max-total-mb", type=float, default=2.5)
    a = ap.parse_args()
    import lightgbm as lgb
    import numpy as np

    t0 = time.time()
    train, val = build_sets(a)
    X, y, PX, py = featurize(train, a.jobs)
    VX, vy, VPX, vpy = featurize(val, a.jobs)
    print(f"docs train={len(train)} val={len(val)} | token rows train={len(X)} val={len(VX)} | "
          f"pair rows train={len(PX)} (pos {int(py.sum())}) val={len(VPX)} (pos {int(vpy.sum())}) | featurize {time.time()-t0:.1f}s")
    print("role counts:", {r: int((y == i).sum()) for i, r in enumerate(F.ROLES)})
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    common = dict(learning_rate=0.1, num_leaves=a.leaves, min_child_samples=20, subsample=0.8, subsample_freq=1,
                  colsample_bytree=0.8, reg_lambda=1.0, random_state=a.seed, n_jobs=4, verbose=-1)
    stop = [lgb.early_stopping(20, verbose=False)]

    t1 = time.time()
    role = lgb.LGBMClassifier(objective="multiclass", n_estimators=a.rounds, **common)
    role.fit(X, y, eval_set=[(VX, vy)] if len(VX) else None, callbacks=stop if len(VX) else None)
    print(f"role classifier: {role.best_iteration_ or a.rounds} rounds x {len(F.ROLES)} classes, {time.time()-t1:.1f}s")
    pair = None
    if len(PX) and 0 < py.sum() < len(py):
        t1 = time.time()
        pair = lgb.LGBMClassifier(objective="binary", n_estimators=a.pair_rounds, **common)
        pair.fit(PX, py, eval_set=[(VPX, vpy)] if len(VPX) else None, callbacks=stop if len(VPX) else None)
        print(f"pair linker: {pair.best_iteration_ or a.pair_rounds} rounds, {time.time()-t1:.1f}s")

    report = {"schema": F.FEATURE_SCHEMA, "roles": F.ROLES, "token_features": F.TOKEN_FEATURE_COUNT,
              "pair_features": F.PAIR_FEATURE_COUNT, "docs_train": len(train), "docs_val": len(val),
              "thresholds": {"total_min_prob": 0.30, "tax_min_prob": 0.50, "field_min_prob": 0.50,
                             "pair_min_prob": 0.50},
              "input_name": "features"}
    for name, model, nf, Xv in (("role_classifier", role, F.TOKEN_FEATURE_COUNT, VX if len(VX) else X[:2000]),
                                ("pair_linker", pair, F.PAIR_FEATURE_COUNT, VPX if len(VPX) else PX[:2000])):
        if model is None:
            continue
        path = out / f"{name}.onnx"
        onx = export(model, nf, path, a.opset)
        chk = check_onnx(model, path, Xv[:5000])
        report[name] = {"file": path.name, "bytes": path.stat().st_size,
                        "opsets": {o.domain or "ai.onnx": o.version for o in onx.opset_import},
                        "ops": sorted({n.op_type for n in onx.graph.node}), "onnx_vs_lightgbm": chk,
                        "best_iteration": int(model.best_iteration_ or 0)}
        print(f"{name}: {path.stat().st_size/1024:.1f} KB, opsets={report[name]['opsets']}, ops={report[name]['ops']}, "
              f"outputs={chk['outputs']} shape={chk['shape']}, max|dP|={chk['max_abs_prob_diff']:.2e}, "
              f"argmax agreement={chk['argmax_agreement']:.4f} on {chk['n_checked']} rows")
        if len(VX) and name == "role_classifier":
            from sklearn.metrics import f1_score

            pred = model.predict(VX)
            report[name]["val_token_accuracy"] = float((pred == vy).mean())
            report[name]["val_macro_f1_present_roles"] = float(f1_score(vy, pred, average="macro"))
            print(f"  val token accuracy={report[name]['val_token_accuracy']:.4f} "
                  f"macro-F1(roles present)={report[name]['val_macro_f1_present_roles']:.4f}")
    total = sum(report[k]["bytes"] for k in ("role_classifier", "pair_linker") if k in report)
    report["total_bytes"] = total
    report["gate_size_ok"] = total <= a.max_total_mb * 1024 * 1024
    (out / "lgbm_meta.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
    print(f"TOTAL ONNX size: {total/1024:.1f} KB ({total/1024/1024:.3f} MB); gate <= {a.max_total_mb} MB: "
          f"{'PASS' if report['gate_size_ok'] else 'FAIL'}; wrote {out/'lgbm_meta.json'}")


if __name__ == "__main__":
    main()
