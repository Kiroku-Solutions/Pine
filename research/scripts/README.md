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

## SRI electronic invoices (Ecuador factura XML) -> labels

`sri_xml_to_labels.py` turns SRI factura XML (bare `<factura>`, or `<autorizacion>` with the `<comprobante>`
CDATA wrapper, any namespace prefix) into the processed schema used by `synth_receipts.py`
(`source: "sri"`; words, ground_truth, `line_items` with 4-decimal `unit_price`, `sub_total`, `accounting`).
`render_receipts.py` draws the thermal-style image (SRI 2-row items: name row(s) then qty/unit/total row, or a
1-row variant; grain, blur, small rotation) and provides the exact word boxes.

```
python scripts/sri_xml_to_labels.py --xml-dir DIR_WITH_XML --out OUT --seed 0 --mode render   [--anonymize]
python scripts/sri_xml_to_labels.py --xml-dir DIR_WITH_XML --out OUT --seed 0 --mode ocr      [--repeat 5 --noise 0.8]
```

- `--mode render`: words and boxes come from the layout (exact labels). `--mode ocr`: runs the repo's reference
  PP-OCRv5 ONNX pipeline (`onnx_ocr_reference.py`) with the C# app's `det.onnx/rec.onnx/dict_latin_v5.txt` on the
  rendered image; every OCR word inherits label/item_id from the GT words under its box (a line box that spans a
  keyword and its value is split at spaces unless `--no-split-lines`). Needs `onnxruntime`; if it is missing the
  command stops with a message (no fake OCR). Output has `item_recovery` per doc.
- Accounting: SRI prints `precioTotalSinImpuesto` already net of the line `descuento`, so
  `sum(items) + IVA + other taxes + propina == importeTotal` is asserted exactly (Decimal); the synth-style
  document `discount` is `0`, the real discount is in `accounting.line_discount`. Docs that do not close are not
  written; they are listed with the reason in `OUT/unclosed.json` (exit code 2). `--keep-unclosed` writes them.
  Other consistency issues (sum of bases, qty*unit-descuento vs line total) are listed in `doc["issues"]`.
- `infoAdicional` is never read. DOCTYPE/ENTITY declarations are rejected.
- Known simplification: `SUBTOTAL 0%` rows are labelled TAX_BASE by `phase2/features.derive_targets` (keyword rule), and
  small integers inside product names can be derived as ITEM_QTY (same behaviour as on synthetic data).
- Tests: `python -m pytest research/tests/test_sri_xml.py` (fixtures: `research/tests/fixtures/sri/`, fully fake).

### Exporting your own XML from the SRI portal

1. Sign in at https://srienlinea.sri.gob.ec (RUC/cedula + password) -> *Facturacion Electronica* -> *Comprobantes
   electronicos recibidos* (purchases) or *emitidos* (sales).
2. Filter by year/month and document type "Factura", press *Consultar*.
3. Use *Descargar* -> XML on a row, or the bulk download of the result page (a zip of `.xml` files; the files are
   `<autorizacion>` documents with the comprobante inside CDATA, which the converter handles).
4. Put the XML files in one folder and pass it as `--xml-dir`.

Personal data: those XML files contain the buyer's cedula/RUC, name, address, email/phone (`infoAdicional`) and the
merchant RUC. Do NOT commit them and do not share rendered images/labels made from them unless you pass
`--anonymize` (buyer name/id/address and the RUC are replaced by placeholders; the merchant name is kept so the
MERCHANT field stays learnable; add `--anonymize-merchant` to replace it too) or have edited the XML by hand.
Keep the raw XML outside the repository (e.g. under a git-ignored `research/data/`).
