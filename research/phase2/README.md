# Phase 2 - Pine-SpatialGraphFormer (clean-room, from scratch)

Tiny 2D-spatial token transformer + biaffine/SPADE item-link head over OCR words. PyTorch, trained from
scratch. **No LayoutLMv3 weights or code, no distillation from it, no WildReceipt / XFUND / FUNSD.**
Design source: `research/docs/lightweight-kie-without-layoutlmv3.md` section 4.

| File | Role |
|---|---|
| `model.py` | model, `Config` (`full(4..6)`, `tiny()`), **`NODE_LABELS` (the one 17-class list)**, size estimator |
| `features.py` | BPE/char/16 morph features, reading order, derived 17-class + link targets, decoder to the `eval_fields.py` schema |
| `train_tokenizer.py` | BPE 8k (`tokenizers`) on synth + CORD/SROIE **train** text only |
| `train.py` | training, early stopping, temperature scaling, eval with `eval_fields.py` |
| `export_onnx.py` | ONNX opset 17, dynamic batch+seq, dynamic INT8, ORT-vs-torch parity, size report |
| `../colab/phase2_spatialgraphformer.ipynb` | Colab T4 notebook running all of this |
| `../tests/test_phase2.py` | pytest (needs torch; skipped without it) |

## Model
Per OCR word: BPE-8k mean of first 4 subwords (128d) + Char-CNN (k=2,3,4 over first 8 + last 8 chars, 64d) +
16 morphological features (32d) + box (6 numbers, 32d) -> Linear -> H. 4-6 pre-LN layers (H=256, 8 heads, FFN 1024)
whose attention gets a learned **relative 2D bias**: signed log buckets of dx and dy (in units of word height) per head
per layer + 6 geometric flags (same_row, right_align, left_align, below, above, log height ratio). The geometry is
computed inside the graph from `bboxes`; the ONNX has 4 inputs only.

Outputs: `node_logits [B,N,17]` and `link_logits [B,N,N]`. Biaffine head: each item word (desc / qty / unit / total /
item-discount) points to the **anchor** of its item (ITEM_TOTAL; the left fragment when OCR split the price). Grouping
is therefore independent of row layout: 1-row items and 2-row SRI items use the same mechanism. `n_rows` of a predicted
item is the number of distinct reading-order rows among its words.

### The 17 node classes (`model.NODE_LABELS`, index = id)
`0 O, 1 MERCHANT, 2 DATE, 3 TOTAL, 4 SUBTOTAL, 5 TAX, 6 TAX_BASE, 7 TIP, 8 DISCOUNT, 9 DELIVERY, 10 PAYMENT_CHANGE,
11 ITEM_DESC, 12 ITEM_QTY, 13 ITEM_UNIT_PRICE, 14 ITEM_TOTAL, 15 ITEM_DISCOUNT, 16 CURRENCY`. Do not reorder.

### Supervision caveat (read this)
The corpora only carry BIO labels for MERCHANT/DATE/TOTAL/TAX (+ `item_id`). The other classes are **derived**
(`features.derive_targets`): item roles by matching word text to `line_items`, SUBTOTAL/DISCOUNT/TIP/DELIVERY/
PAYMENT_CHANGE/TAX_BASE by row keyword, CURRENCY by symbol. Exact on synth, approximate on CORD, SROIE has no items.
The synth generator never emits TAX_BASE, DELIVERY, CURRENCY or ITEM_DISCOUNT rows, so those classes are **untrained
until labelled data for them exists** (the head and the label list are ready). Do not expect them to work from this run.

### Known evaluation ceilings (verified by an oracle run, see below)
- `eval_fields.norm_date` is day-first, so synth US/CA-style `mm/dd/yyyy` dates score as wrong even when read perfectly;
  synth Macro-F1 is capped at 0.975 (oracle). It is an eval/generator quirk, not a model error.
- Chars glued into one OCR box (`JABON13.1923`) are handled by a deterministic un-glue + O/I->0/1 repair in the decoder
  (`features.decode_doc`). The C# reconciler should do the same.

## Steps (Colab, GPU T4)
1. **Bundle on your PC** (from repo root; data/ is not in git):
   ```
   python -c "import zipfile,pathlib as p;z=zipfile.ZipFile('pine_phase2_bundle.zip','w',zipfile.ZIP_DEFLATED);r=p.Path('research')
   [z.write(f,f.relative_to(r)) for d in ('phase2','scripts') for f in (r/d).rglob('*.py')]
   [z.write(f,f.relative_to(r)) for d in ('cord','sroie') for f in (r/'data/processed'/d/'labels').glob('*.json')]
   z.write(r/'splits.json','splits.json')"
   ```
   (optional: add `test_pine_real.json` + the real labelled docs). Upload to Drive `MyDrive/pine/`.
2. Open `research/colab/phase2_spatialgraphformer.ipynb` in Colab, Runtime -> T4, run all cells in order.
3. The notebook: synth 51k docs (3 noise levels) -> BPE 8k -> train `full4` (<=30 epochs, early stop patience 5) ->
   temperature scaling (`calibration.json`) -> metrics (`metrics.json`) -> ONNX INT8 (`onnx/`) -> gate check -> Drive.
4. CLI equivalent (any machine with torch): see the docstrings of `train_tokenizer.py`, `train.py`, `export_onnx.py`.
5. Optional: freeze real hand-labelled receipts with `scripts/split_pine_real.py`, then add
   `--pine-real-dir <dir> --pine-real-manifest research/test_pine_real.json` to the `train.py` call to get the
   `test_pine_real` report (never trained on).
6. **Android P95**: copy `onnx/model_int8.onnx` + `tokenizer.json` to the device, run it with onnxruntime-android on the
   target phone (N in 60/150/220), 50+ runs after warm-up, take P95. The notebook's CPU timing is NOT that number.

Expected runtime on a T4: not measured (no GPU was available when this was written). Rough planning figure
only: tens of minutes to ~1.5 h for `full4` on ~50k synth docs; use `--max-synth 10000 --epochs 10` for a first dry run.

## Acceptance gates (docs/32-AI-Training.md section 8.3)
| Gate | Threshold | Where it is measured |
|---|---|---|
| Size (INT8 model + tokenizer.json) | <= 15 MB (hard <= 20 MB) | `onnx/export_report.json` |
| Android ARM64 latency | P95 <= 80 ms | device only (step 6) |
| Field Macro-F1 (`macro_f1_4_fields`) | >= 0.90 on CORD+SROIE test **and** test_pine_real | `metrics.json` -> `test_real`, `test_pine_real` |
| Line-Item F1 | >= 0.85 | `metrics.json` (synth test; real only where CORD items exist) |
| 2-Row grouping F1 | >= 0.85 | `metrics.json` (synth EC/SRI 2-row items) |
| Calibration | report ECE / Brier before and after temperature scaling | `metrics.json` |

Notes: CORD has no merchant/date and SROIE no tax, so `macro_f1_4_fields` follows `eval_fields.py` rules (fields without GT
are excluded). Real-data Line-Item / 2-Row numbers depend on CORD's `line_items`; synth is the only source of 2-row GT.
No quality number exists yet for the real corpora: the gates above are **unverified until you run Colab**.

### Optional A/B (not implemented)
Pruned `Multilingual-MiniLM-L6-H384` (MIT) + the same 2D bias and biaffine head (`docs/lightweight-kie-without-layoutlmv3.md`
option 2). Worth building only if an unseen-merchant evaluation shows a lexical gap on unseen Spanish merchants/products
(>= +3 Macro-F1 expected to justify 15-19 MB). Use `Config`/`SpatialGraphFormer.encode` as the integration point.

## Size and parameter budget
Full config (V=8192, H=256, FFN 1024, 8 heads), counted from the real PyTorch modules (see the smoke section of the
report for actual exported sizes): 4 layers = 4,347,961 params, 5 layers = 5,138,177, 6 layers = 5,928,393.
INT8 (MatMul/Gemm/Gather quantized): about 4.5 / 5.5 / 6.2 MB + tokenizer.json (~0.3 MB for a full 8k vocab).
Dynamic quantization does not quantize `Conv` (Char-CNN, ~14k weights) - negligible.
