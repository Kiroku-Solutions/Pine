"""Field-level P/R/F1 + Macro-F1 for MERCHANT/DATE/TOTAL/TAX.

Inputs: processed docs (ground_truth), predictions dir (<id>.json with merchant,total,date,tax),
and splits.json (--split). A prediction of null/missing = the system abstained.

Per field (over docs of the chosen split/source):
  TP = pred present and matches GT      FP = pred present and (GT absent or mismatch)
  FN = GT present and not matched (abstained OR wrong)
A field is only scored on docs whose source annotates it at all (CORD: TOTAL,TAX; SROIE: MERCHANT,DATE,TOTAL).
Matching: merchant = lowercase, punctuation stripped, spaces collapsed; total/tax = decimal within 0.01;
date = ISO yyyy-mm-dd.

Macro-F1 (both labelled in the output):
  macro_f1_4_fields    : mean over the 4 fields; an unsupported field (system emits no tax) counts as 0
                         if the data has GT for it. Fields with NO GT in the evaluated docs are excluded
                         (undefined) and listed in 'excluded_no_gt' -- never silently counted as 0 or 1.
  macro_f1_supported   : mean over the fields the system supports (merchant,date,total) with GT.
"""
from __future__ import annotations

import argparse
import json
import re
from difflib import SequenceMatcher
from pathlib import Path

from common import FIELDS, REPORTS, SPLITS_PATH, load_docs, norm_amount, norm_date, norm_text

PRED_KEY = {"MERCHANT": "merchant", "DATE": "date", "TOTAL": "total", "TAX": "tax"}
SUPPORTED_DEFAULT = ["MERCHANT", "DATE", "TOTAL"]


def match(field: str, pred, gt) -> bool:
    if field == "MERCHANT":
        return bool(norm_text(pred)) and norm_text(pred) == norm_text(gt)
    if field in ("TOTAL", "TAX"):
        a, b = norm_amount(pred), norm_amount(gt)
        return a is not None and b is not None and abs(a - b) <= 0.01 + 1e-9
    if field == "DATE":
        return norm_date(pred) is not None and norm_date(pred) == norm_date(gt)
    raise ValueError(field)


def _prf(tp, fp, fn):
    p = tp / (tp + fp) if tp + fp else 0.0
    r = tp / (tp + fn) if tp + fn else 0.0
    f = 2 * p * r / (p + r) if p + r else 0.0
    return p, r, f


def evaluate(docs: list[dict], preds: dict[str, dict], supported=SUPPORTED_DEFAULT) -> dict:
    counts = {f: {"tp": 0, "fp": 0, "fn": 0, "gt_docs": 0, "pred_docs": 0} for f in FIELDS}
    # A field is scored only on docs whose SOURCE annotates it at all (e.g. CORD has no merchant/date,
    # SROIE no tax); otherwise predictions would be counted as false positives against nothing.
    annotated = {(d["source"], f) for d in docs for f in FIELDS if d["ground_truth"].get(f) not in (None, "")}
    for d in docs:
        pred = preds.get(d["id"], {})
        for f in FIELDS:
            if (d["source"], f) not in annotated:
                continue
            gt = d["ground_truth"].get(f)
            gt = gt if gt not in (None, "") else None
            pv = pred.get(PRED_KEY[f])
            pv = pv if pv not in (None, "") else None
            c = counts[f]
            c["gt_docs"] += gt is not None
            c["pred_docs"] += pv is not None
            if pv is not None and gt is not None and match(f, pv, gt):
                c["tp"] += 1
            else:
                if pv is not None:
                    c["fp"] += 1
                if gt is not None:
                    c["fn"] += 1
    per_field, f1_4, f1_sup, excluded = {}, [], [], []
    for f in FIELDS:
        c = counts[f]
        p, r, f1 = _prf(c["tp"], c["fp"], c["fn"])
        status = "ok"
        if c["gt_docs"] == 0:
            status = "no_ground_truth"
            excluded.append(f)
        elif f not in supported:
            status = "unsupported_by_system"
        per_field[f] = {**c, "precision": round(p, 4), "recall": round(r, 4), "f1": round(f1, 4),
                        "status": status}
        if c["gt_docs"] > 0:
            f1_4.append(f1)  # unsupported field has no preds -> f1 = 0 -> counts as 0
            if f in supported:
                f1_sup.append(f1)
    mean = lambda xs: round(sum(xs) / len(xs), 4) if xs else None  # noqa: E731
    return {
        "n_docs": len(docs),
        "per_field": per_field,
        "macro_f1_4_fields (unsupported fields count as 0)": mean(f1_4),
        "macro_f1_supported_fields (" + ",".join(f for f in supported) + ")": mean(f1_sup),
        "excluded_no_gt": excluded,
    }


# ---------------------------------------------------------------- extended metrics (Phase 0)
# Prediction json may also carry:
#   line_items: [{name, qty, unit_price, price, kind?, n_rows? | rows?}]
#   tax_included (bool), subtotal/discount/tip/delivery/rounding (amounts), confidence: {FIELD: p in [0,1]}
NAME_SIM = 0.80
RECON_TOL = 0.02


def _n_rows(it):
    if it.get("n_rows") is not None:
        return it["n_rows"]
    return len(it["rows"]) if it.get("rows") else None


def qty_norm(q) -> float | None:
    """Digits of a qty string: 'x2' / '2 x' / '1X' / '2' -> 2.0; a bare 'x' -> 1.0; no digits -> None."""
    t = str(q if q is not None else "").strip()
    if re.fullmatch(r"[xX]", t):
        return 1.0
    m = re.search(r"\d+(?:[.,]\d+)?", t)
    return float(m.group(0).replace(",", ".")) if m else None


def item_match(pred: dict, gt: dict, strict_qty: bool = False) -> bool:
    """TP criteria: price within 0.01, same kind, name similarity >= 0.80, qty equal when GT annotates it.
    qty is compared after normalising BOTH sides to their digits ('x2' == '2', '1 x' == '1');
    strict_qty=True restores the old behaviour (norm_amount of the raw strings)."""
    a, b = norm_amount(pred.get("price")), norm_amount(gt.get("price"))
    if a is None or b is None or abs(a - b) > 0.01 + 1e-9:
        return False
    if (pred.get("kind") or "product") != (gt.get("kind") or "product"):
        return False
    if SequenceMatcher(None, norm_text(pred.get("name")), norm_text(gt.get("name"))).ratio() < NAME_SIM:
        return False
    if gt.get("qty") not in (None, ""):
        if strict_qty:
            qa, qb = norm_amount(pred.get("qty")), norm_amount(gt.get("qty"))
        else:
            qa, qb = qty_norm(pred.get("qty")), qty_norm(gt.get("qty"))
        if qa is None or qb is None or abs(qa - qb) > 1e-6:
            return False
    return True


def max_matching(preds: list[dict], gts: list[dict], strict_qty: bool = False) -> list[tuple[int, int]]:
    """Maximum bipartite matching on item_match (Kuhn); optimal count, deterministic."""
    adj = [[j for j, g in enumerate(gts) if item_match(p, g, strict_qty)] for p in preds]
    owner = {}

    def try_(i, seen):
        for j in adj[i]:
            if j in seen:
                continue
            seen.add(j)
            if j not in owner or try_(owner[j], seen):
                owner[j] = i
                return True
        return False

    for i in range(len(preds)):
        try_(i, set())
    return sorted((i, j) for j, i in owner.items())


def evaluate_extended(docs: list[dict], preds: dict[str, dict]) -> dict:
    li = {"tp": 0, "fp": 0, "fn": 0}
    li_strict = {"tp": 0, "fp": 0, "fn": 0}
    two = {"tp": 0, "fp": 0, "fn": 0}
    recon_ok = recon_n = 0
    brier, ece_bins = [], [[0, 0.0, 0.0] for _ in range(10)]  # per bin: n, sum conf, sum correct
    n_li_docs = 0
    for d in docs:
        pred = preds.get(d["id"], {})
        gts = d.get("line_items")
        if gts is not None:
            n_li_docs += 1
            pit = pred.get("line_items") or []
            pairs = max_matching(pit, gts)
            li["tp"] += len(pairs)
            li["fp"] += len(pit) - len(pairs)
            li["fn"] += len(gts) - len(pairs)
            ps = max_matching(pit, gts, strict_qty=True)
            li_strict["tp"] += len(ps)
            li_strict["fp"] += len(pit) - len(ps)
            li_strict["fn"] += len(gts) - len(ps)
            g2 = {j for j, g in enumerate(gts) if (_n_rows(g) or 0) >= 2}
            p2 = {i for i, p in enumerate(pit) if (_n_rows(p) or 0) >= 2}
            tp2 = sum(1 for i, j in pairs if j in g2 and i in p2)
            two["tp"] += tp2
            two["fp"] += len(p2) - tp2
            two["fn"] += len(g2) - tp2
        # reconciliation: only docs whose GT has a total; missing prediction counts as failure
        gt_total = norm_amount(d["ground_truth"].get("TOTAL"))
        if gt_total is not None and (gts is not None or pred.get("line_items") is not None):
            recon_n += 1
            pt = norm_amount(pred.get("total"))
            items = [norm_amount(i.get("price")) for i in pred.get("line_items") or []]
            if pt is not None and items and None not in items and abs(pt - gt_total) <= 0.01 + 1e-9:
                g = lambda k: norm_amount(pred.get(k)) or 0.0  # noqa: E731
                tax = 0.0 if pred.get("tax_included") else g("tax")
                resid = sum(items) + tax + g("tip") + g("delivery") + g("rounding") - g("discount") - pt
                recon_ok += abs(resid) <= RECON_TOL + 1e-9
        # calibration: confidence for each field the system emitted
        conf = pred.get("confidence") or {}
        for f in FIELDS:
            pv = pred.get(PRED_KEY[f])
            gt = d["ground_truth"].get(f)
            if f in conf and pv not in (None, "") and gt not in (None, ""):
                c = min(1.0, max(0.0, float(conf[f])))
                y = 1.0 if match(f, pv, gt) else 0.0
                brier.append((c - y) ** 2)
                b = ece_bins[min(9, int(c * 10))]
                b[0] += 1
                b[1] += c
                b[2] += y
    _, _, li_f1 = _prf(**li)
    _, _, li_s_f1 = _prf(**li_strict)
    _, _, two_f1 = _prf(**two)
    n = len(brier)
    ece = sum(b[0] * abs(b[1] - b[2]) / b[0] for b in ece_bins if b[0]) / n if n else None
    r = lambda x: None if x is None else round(x, 4)  # noqa: E731
    return {
        "line_item_f1": {**li, "f1": r(li_f1) if n_li_docs else None, "docs": n_li_docs},
        "line_item_f1_strict": {**li_strict, "f1": r(li_s_f1) if n_li_docs else None, "docs": n_li_docs},
        "two_row_grouping_f1": {**two, "f1": r(two_f1) if (two["tp"] + two["fn"] + two["fp"]) else None},
        "accounting_reconciliation_rate": {"ok": recon_ok, "n": recon_n,
                                           "rate": r(recon_ok / recon_n) if recon_n else None},
        "brier_score": {"n": n, "value": r(sum(brier) / n) if n else None},
        "ece_10bin": r(ece),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pred", required=True, help="directory with <id>.json predictions")
    ap.add_argument("--split", default="test", choices=["train", "val", "test", "all"])
    ap.add_argument("--source", default="all", choices=["all", "cord", "sroie"])
    ap.add_argument("--out", default=str(REPORTS / "baseline_eval.json"))
    args = ap.parse_args()
    ids = None
    if args.split != "all":
        ids = set(json.loads(SPLITS_PATH.read_text(encoding="utf-8"))["splits"][args.split])
    docs = [d for d in load_docs(args.source) if ids is None or d["id"] in ids]
    preds = {}
    for f in Path(args.pred).glob("*.json"):
        p = json.loads(f.read_text(encoding="utf-8"))
        preds[p["id"]] = p
    missing = [d["id"] for d in docs if d["id"] not in preds]
    rep = {"split": args.split, "source": args.source, "docs_without_prediction_file": len(missing),
           **evaluate(docs, preds)}
    if any(d.get("line_items") is not None for d in docs) or any("confidence" in p for p in preds.values()):
        rep["extended"] = evaluate_extended(docs, preds)
    # also per-source breakdown when evaluating everything
    if args.source == "all":
        rep["by_source"] = {s: evaluate([d for d in docs if d["source"] == s], preds)
                            for s in sorted({d["source"] for d in docs})}
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(rep, indent=1), encoding="utf-8")
    print(json.dumps(rep, indent=1))


if __name__ == "__main__":
    main()
