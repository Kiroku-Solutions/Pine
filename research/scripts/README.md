# research/scripts

## Data sources for training (commercial-clean only)

| Source | Status |
|---|---|
| CORD-v2 (CC BY 4.0) | allowed |
| SROIE | allowed |
| FATURA (CC BY 4.0) | allowed |
| CORU | allowed |
| Synthetic (`synth_receipts.py`) | allowed (own data) |
| WildReceipt | EXCLUDED (research-only licence; `convert_wildreceipt.py` is flagged `TRAINING_ALLOWED = False`) |
| XFUND | EXCLUDED |
| FUNSD | EXCLUDED |

## Processed schema additions (backwards compatible)

Doc keys `line_items` (`name, qty, unit_price, price, kind, n_rows`) and `sub_total` are optional; words may
carry `item_id` (index into `line_items`) and, for synthetic docs, `row` (visual row id). Items with
`n_rows >= 2` are two-row items (name and price on different rows).

## Phase 0 tools

- `synth_receipts.py --n 50000 --seed 1 --out DIR --noise 0.3` procedural ES/EN generator with OCR-noise injector.
- `eval_fields.py` also reports Line-Item F1, 2-Row Grouping F1, Accounting Reconciliation Rate, Brier/ECE
  (key `extended`) when GT has `line_items` / predictions carry `line_items` / `confidence`.
- `split_pine_real.py --src DIR` freezes `test_pine_real` / `dev_pine_real`; needs >= 150 real labelled receipts.
- Tests: `python -m pytest research/tests/test_phase0.py`
