"""Acceptance-gate table for a Phase 2 run (reads <run>/metrics.json and <run>/onnx/export_report.json).

  python gates.py --run /content/out/p2 [--strict]

Each row is PASS / FAIL / NOT MEASURED. Gates that cannot be measured by this pipeline (test_pine_real unless the
manifest was supplied to train.py, Android ARM64 latency) are reported as NOT MEASURED and never counted as PASS.
Exit code: 0, or 1 with --strict when any measured gate FAILs.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PASS, FAIL, NA = "PASS", "FAIL", "NOT MEASURED"


def _cal(m: dict, name: str) -> dict | None:
    r = m.get("test", {}).get(name)
    return r["calibrated"] if r else None


def _row(gate: str, threshold: str, value, ok: bool | None, note: str = "") -> dict:
    status = NA if ok is None else (PASS if ok else FAIL)
    return {"gate": gate, "threshold": threshold, "value": "-" if value is None else value, "status": status,
            "note": note}


def _metric(m: dict, name: str, key: str, thr: float, gate: str, note: str = "") -> dict:
    h = _cal(m, name)
    if h and key == "line_item_f1" and h.get("line_item_f1_strict") is not None:  # side by side, same row
        note = f"strict-qty (old) {h['line_item_f1_strict']} {note}".strip()
    v = h.get(key) if h else None
    if v is None:
        return _row(gate, f">= {thr}", None, None, note or f"no {key} on {name} (set missing or no GT)")
    return _row(gate, f">= {thr}", round(v, 4), v >= thr, f"{name}, n_docs={h.get('n_docs')} {note}".strip())


def evaluate(run: Path) -> list[dict]:
    m = json.loads((run / "metrics.json").read_text(encoding="utf-8"))
    ep = run / "onnx" / "export_report.json"
    e = json.loads(ep.read_text(encoding="utf-8")) if ep.exists() else None
    rows = []
    if e:
        s = e["size"]
        rows.append(_row("Size INT8 ONNX + tokenizer", "<= 15 MB", s["int8_plus_vocab_mb"], s["meets_target_15mb"],
                         f"int8 {s['int8_onnx_mb']} MB + tokenizer {s['tokenizer_mb']} MB (hard limit 20 MB)"))
        p = e["parity"]
        rows.append(_row("ONNX parity (fp32 vs torch, int8 argmax agreement)", "fp32 ok and int8 ok",
                         f"int8 node {p['int8_node_argmax_agreement']:.3f} / link {p['int8_link_argmax_agreement']:.3f}",
                         bool(p["fp32_ok"] and p["int8_ok"])))
    else:
        rows.append(_row("Size INT8 ONNX + tokenizer", "<= 15 MB", None, None, "export_report.json missing"))
    rows.append(_metric(m, "test_real", "macro_f1_4_fields", 0.90, "Macro-F1 CORD+SROIE (4 fields)"))
    rows.append(_metric(m, "test_cord", "line_item_f1", 0.85, "Line-Item F1 on CORD items (real, qty normalised)"))
    rows.append(_metric(m, "test_synth_unseen", "line_item_f1", 0.85, "Line-Item F1 on synthetic dev, UNSEEN products (qty normalised)"))
    rows.append(_metric(m, "test_synth_unseen", "two_row_grouping_f1", 0.85,
                        "2-Row grouping F1 (synthetic dev, unseen products)", "(synthetic is the only 2-row GT)"))
    if "test_pine_real" in m.get("test", {}):
        rows.append(_metric(m, "test_pine_real", "macro_f1_4_fields", 0.90, "Macro-F1 test_pine_real"))
    else:
        rows.append(_row("Macro-F1 test_pine_real", ">= 0.90", None, None,
                         "no frozen test_pine_real manifest was passed to train.py"))
    rows.append(_row("Android ARM64 P95 latency", "<= 80 ms", None, None,
                     "device-only; run model_int8.onnx with onnxruntime-android (README step 6)"))
    return rows


def print_table(rows: list[dict]) -> None:
    w = max(len(r["gate"]) for r in rows)
    print(f"{'GATE':<{w}}  {'THRESHOLD':<20} {'VALUE':<16} STATUS")
    for r in rows:
        print(f"{r['gate']:<{w}}  {r['threshold']:<20} {str(r['value']):<16} {r['status']}")
        if r["note"]:
            print(f"{'':<{w}}    {r['note']}")
    n_fail = sum(r["status"] == FAIL for r in rows)
    n_na = [r["gate"] for r in rows if r["status"] == NA]
    n_pass = sum(r["status"] == PASS for r in rows)
    print(f"\n{n_pass} PASS, {n_fail} FAIL, {len(n_na)} NOT MEASURED")
    if n_na:
        print("NOT MEASURED (cannot be concluded from this run): " + "; ".join(n_na))
    print("NOTE: values come from synthetic + CORD/SROIE only; the real-world quality gates on test_pine_real and "
          "Android latency are still open until they are measured.")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", type=Path, required=True)
    ap.add_argument("--strict", action="store_true")
    a = ap.parse_args()
    rows = evaluate(a.run)
    print_table(rows)
    (a.run / "gates.json").write_text(json.dumps(rows, indent=1), encoding="utf-8")
    return 1 if a.strict and any(r["status"] == FAIL for r in rows) else 0


if __name__ == "__main__":
    sys.exit(main())
