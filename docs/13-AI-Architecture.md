# 13 — AI Architecture

| Field            | Value                                                                                |
|------------------|--------------------------------------------------------------------------------------|
| Document ID      | `PINE-DOC-13-AI-ARCHITECTURE`                                                        |
| Status           | Partially implemented — the receipt pipeline is real; the rest is not                |
| Reconciled       | 2026-08-31 · Detection, OCR, field extraction and the encrypted per-vault categoriser exist (TD-16, TD-20, TD-21, TD-22). The assistant, forecasting, anomaly detection, recommendation engine and model registry do not. |
| Owner            | Engineering Review Board                                                             |
| Created          | 2026-07-08                                                                           |
| Last Updated     | 2026-07-08                                                                           |
| Specification Standard | Internal (ML systems)                                                          |
| Glossary         | `PINE-DOC-03-GLOSSARY`                                                               |
| Prerequisites    | `00-Vision`..`12-Plugin-Architecture`                                                |
| Decisions closed | OD-06 (local AI model packaging and on-device update strategy) — partial baseline    |
| Related Documents| `09-System-Architecture`, `10-Domain-Model`, `11-Data-Model`, `32-AI-Training`        |

---

## 1. Purpose

Define the AI architecture of Pine: the model registry, the on-device
runtime, the receipt scanning pipeline, the assistant, the
forecasting, the anomaly detection, the recommendation engine, and
the model-replacement strategy.

## 2. Scope

In scope: model types, runtime, packaging, update, evaluation,
explainability, on-device guarantees, opt-out, plugin integration.

Out of scope: dataset curation → `32-AI-Training`; domain model →
`10-Domain-Model`; threat model → `38-Threat-Model`; UX rules →
`42-UX-Guidelines`.

## 3. Definitions

| Term                 | Working definition                                                                                |
|----------------------|------------------------------------------------------------------------------------------------------|
| Model                | A self-contained AI model (weights + manifest + entry point) usable by Pine.                       |
| On-device runtime    | The runtime that executes a model locally.                                                           |
| Model registry       | The catalogue of models known to Pine, including their type, version, status and source.            |
| Confidence score     | A per-field and per-document value in [0, 1] expressing the model's certainty.                       |
| Explanation          | A human-readable description of why a model produced a given output.                                 |
| Prompt               | The input fed to a generative or assistant model.                                                    |
| Inference            | A single run of a model on a single input.                                                           |
| Fine-tuning          | A process that adapts a pre-trained model to a user's data, on-device.                               |
| Federated evaluation | On-device evaluation that aggregates metrics without uploading raw data.                         |

> **Assumption AI-A-1.** A model is a *plugin-attachable* component.
> The SDK is defined in `33-Plugin-SDK`; the AI-specific contracts
> are normative here.

## 4. Closing OD-06 (partial) — Local AI Model Packaging and On-Device Update Strategy

OD-06 from `00-Vision` §14 is **partially closed by this document** as
follows:

1. A model is distributed as a *package*: weights + manifest + (optional)
   tokenizer + (optional) inference glue. The package is signed.
2. The package is stored in the user's model directory; the host
   verifies the signature on load.
3. A model is *versioned* with SemVer. A major version bump indicates
   a behaviour change that requires user re-confirmation.
4. Updates are pulled from a *user-chosen* source (built-in catalogue
   or plugin-provided source). The host never auto-updates a model
   silently.
5. The user can keep an older model installed alongside a newer one
   and select which one is active per model type.
6. A model is removable; the host keeps a small retention window so
   the user can recover.

**Rationale (partial).** The remaining open part of OD-06 is the
*training* side (datasets, evaluation, on-device fine-tuning), which
is owned by `32-AI-Training`. OD-06 stays open until that document
is approved.

## 5. Model Types

| Type             | Built-in model | Plugin-replaceable | Inputs                                | Outputs                                                       |
|------------------|----------------|--------------------|---------------------------------------|----------------------------------------------------------------|
| OCR              | yes            | yes                | Image (receipt, statement).            | Plain text + per-token bounding boxes.                          |
| Receipt Detection| yes            | yes                | Image.                                 | Boolean + bounding box.                                         |
| Layout Analysis  | yes            | yes                | Image + OCR output.                    | Zoned text (header, line items, totals, footer).                |
| Field Extraction | yes            | yes                | Zoned text.                            | Structured fields with confidence.                              |
| Categorisation   | yes            | yes                | Transaction (text + amount + account).| Category + confidence + alternative candidates.                  |
| Anomaly Detection| yes            | yes                | Stream of transactions.                | Score + reason.                                                  |
| Recommendation   | yes            | yes                | User's data + recent events.           | Suggestion + explanation + confidence.                           |
| Insights         | yes            | yes                | Aggregated data.                       | Human-readable insight.                                          |
| Forecasting      | yes            | yes                | Time series + scenario.                | Forecast + confidence band + explanation.                        |
| Assistant (chat) | yes            | yes                | User prompt + context (user's data).   | Answer + sources + confidence.                                   |

**Rationale.** Every AI capability is a *model type* with a *contract*.
The built-in default is replaceable by a plugin. The contract does
not change when the model is replaced.

## 6. AI Subsystem Architecture

```mermaid
graph LR
    subgraph HOST["Application Core"]
        UC["Use Cases (Receipt, Categorisation, Forecast, ...)"]
        PORT["IAIProvider (SDK port)"]
    end
    subgraph AI["AI Subsystem"]
        REG["Model Registry"]
        RUN["On-device Runtime"]
        EXP["Explainability Layer"]
        BENCH["Local Benchmarks"]
    end
    subgraph MOD["Models"]
        M1["Built-in OCR"]
        M2["Built-in Categorisation"]
        M3["Built-in Anomaly"]
        M4["Built-in Forecast"]
        M5["Built-in Assistant"]
        M6["Plugin-provided Model"]
        M7["Self-hosted Model (user)"]
    end
    UC --> PORT
    PORT --> REG
    PORT --> RUN
    PORT --> EXP
    REG --> M1
    REG --> M2
    REG --> M3
    REG --> M4
    REG --> M5
    REG --> M6
    REG --> M7
    RUN --> BENCH
```

**Rationale.** The host sees only the `IAIProvider` port. Models are
behind the port. The runtime, the registry, the explainability
layer and the benchmarks are *infrastructure*.

## 7. Receipt Scanning Pipeline (normative)

The flow in `00-Vision` §11 is normative. The pipeline is:

1. **Image capture.** The user takes a picture. The image stays on
   the device.
2. **Receipt Detection.** A binary classifier decides whether the
   image is a receipt. Confidence MUST be exposed.
3. **OCR.** The image is converted to text. Per-token bounding
   boxes MUST be preserved.
4. **Layout Analysis.** The text is zoned (header, line items,
   totals, footer). Per-zone confidence MUST be exposed.
5. **Field Extraction.** Per-field values are extracted with
   confidence:
   merchant, date, time, currency, taxes, subtotal, total, products,
   quantities, payment method, invoice number, location (if
   available).
6. **Validation.** The pipeline runs cross-field checks (e.g. line
   items + tax = total). Failures are surfaced to the user.
7. **Categorisation.** A category is suggested with confidence and
   alternatives.
8. **User Confirmation.** The user reviews the result, edits fields,
   accepts or rejects. Low-confidence fields MUST be highlighted.
9. **Save.** On accept, the transaction and the attachment are
   written to the local encrypted store.

**Rationale.** The pipeline is the *only* path from a receipt photo
to a saved transaction. It is observable, replaceable, and always
under the user's control.

### 7.1 Tuned-constants boundary (TD-118)

The receipt pipeline contains roughly twenty numeric constants that are **not** configuration:
the detection confidence and area/aspect cutoffs, letterbox size and anchor count in
`ReceiptDetector`; the geometry and OCR kernel parameters in `OpenCvImageProcessor`; and the
zone-detection ratios in `HeuristicFieldExtractor`; and, for the managed ONNX OCR backend, the detector and
recogniser constants in `OnnxOcrEngine`, `DbPostProcessor` and `SkiaImagePreprocessor` (section 7.3), and the Skia crop in `SkiaReceiptDetector`, `ReceiptQuadFinder`, `YoloPostProcessor`, `ReceiptEnhancer` and `ScreenPatternDetector` (section 7.4; measurements in docs/65 section 14). They stay literals, on purpose.

- They are the algorithm, tuned together with the shipped model version. Changing one in isolation
  changes what counts as a receipt.
- They are not in `PineOptions`. Exposing them would let a user break detection and report the
  result as a bug. Limits a user can reasonably own (paths, sizes, timeouts, thresholds that do not
  encode model behaviour) are options; these are not.
- Each of the classes above carries a `TUNED-CONSTANTS BOUNDARY (TD-118)` remark pointing back to
  this section, and `TunedConstantsBoundaryTests` fails if a marker or this section disappears.
- A change to any of these constants requires re-evaluating the whole pipeline against the
  fixtures, in the same change that updates the model or its version.

### 7.2 Optional layout model (LayoutLMv3 field extraction)

> **Production extractor: Pine-SpatialGraphFormer, not LayoutLMv3.** The extractor Pine ships and runs is Pine-SpatialGraphFormer, a clean-room 2D-aware token transformer (BPE + character CNN + morphology + box geometry, a node head over 17 roles and a biaffine item-link head) trained from scratch on our own data: CORD and SROIE (CC BY) plus synthetic receipts, with no LayoutLM weights, code or distillation. Its INT8 ONNX (about 5 MB) runs on CPU behind `INlpFieldExtractor` (`SpatialGraphFieldExtractor`, `Ai/Extraction/SpatialGraph/`) and falls back to the heuristic extractor when its files are absent or fail. It replaces LayoutLMv3 as the production path; the LayoutLMv3 description below is kept for the optional research-only overlay.


`LayoutLmFieldExtractor` (Pine.Infrastructure, `Ai/Extraction/LayoutLm/`) runs a LayoutLMv3
token-classification model through ONNX Runtime, offline, and reads Merchant, Date, Total and Tax
from the OCR lines **and** the page image. `INlpFieldExtractor` takes no image, so the model has its
own port, `IVisualFieldExtractor` (Pine.Core); `DefaultLocalAiProvider` is the one place that holds both
the words and the image, runs the heuristics first, and overlays the fields the model found. A missing
model, a failed load or an inference exception logs a warning (no receipt text) and returns the
heuristic result; after three consecutive failures the model is left alone for the process. Tax is
reported in `ReceiptExtractionResult.TaxAmount` (the heuristics keep emitting tax as an adjustment line).

- **Not shipped.** The int8 model is about 128 MB and its licence (LayoutLMv3: CC BY-NC-SA) is
  unresolved: the weights are CC BY-NC-SA 4.0 (research use) and are never bundled or committed.
  It is configured by path, with no code change, through `Pine:Ai:LayoutLmModelPath` and optionally
  `Pine:Ai:LayoutLmTokenizerPath` (`PineAiOptions`; default null = off). The composition root copies them
  into `PineInfrastructureOptions.LayoutLm`. When the tokenizer path is omitted, `tokenizer.json` must sit
  beside the model file. Without a path the pipeline is unchanged; a path to a missing file is not a startup
  error (warning without the path or receipt text, heuristic result). Only the Windows head has receipt vision.
- **Trying it.** Put the keys in the user's `appsettings.json` (see `packaging/appsettings.example.json`) or set
  `PINE_Pine__Ai__LayoutLmModelPath` to the absolute model path, restart Pine and scan a receipt.
- **Interchangeable.** Inputs `input_ids`, `bbox` (0..1000), `attention_mask` (int64, dynamic length) and
  `pixel_values` (float32 [1,3,224,224]); output logits [1,S,9]; labels O, B/I-MERCHANT, B/I-DATE,
  B/I-TOTAL, B/I-TAX. Windows of 512 tokens with stride 128; a word takes the label of its first sub-token.
- **Parity.** The tokenizer is a byte-level BPE read from `tokenizer.json`; unit tests compare its ids and
  windows with Hugging Face `tokenizers`, and the image resize with PIL (within 1 grey level). The window,
  stride and image size are literals under the same boundary as 7.1 (`TUNED-CONSTANTS BOUNDARY (TD-118)`).
- **Tests.** The integration tests use `PINE_LAYOUTLM_MODEL` / `PINE_LAYOUTLM_TOKENIZER` or the files under
  `research/`, and are reported as skipped when they are absent.

### 7.2.1 Spanish receipts, number formats and the limits of the layout model

- **One number reader.** Every amount is parsed by `Pine.Core.Ai.ReceiptNumberParser` (heuristics, LayoutLM
  decoding, tests). The decimal separator is inferred once per receipt from all its numbers
  (`ReceiptNumberParser.Infer`) and only then used to read ambiguous tokens: with `2,08`-style amounts a
  `1,000`/`2,500` is a three-decimal quantity, with `1,591,600` or `60.000` and no other evidence it is a
  thousands group. Percentages (`12,00%`, `6.25%`) are rates, never amounts; five or more bare digits in an
  item row (ZIP, RUC, invoice number) are identifiers, not prices.
- **Day/month order per receipt.** `ReceiptDateParser.InferDayFirst` reads every numeric date on the receipt:
  `26/02/2019` proves `11/02/2019` is 11 February, so the date is no longer offered as ambiguous.
  Month-name dates (`20 de noviembre de 2026`, `18-NOV-2026`, `Nov 15, 2026`) parse in Spanish and English.
- **Spanish and English keywords.** The heuristics fold accents (`DESCRIPCIÓN`, `EMISIÓN`) and recognise
  TOTAL / VALOR TOTAL / TOTAL A PAGAR / IMPORTE TOTAL, SUBTOTAL, IVA / IGV / ICE, PROPINA / SERVICIO,
  DESCUENTO, plus tax BASES (`SUBTOTAL 12%`, `TARIFA 0%`, `BASE IMPONIBLE`, `OP. GRAVADA`) that are neither
  taxes nor items. Item rows are cross-checked against the printed subtotal; one or two rows whose removal
  makes the sums agree are discarded.
- **What is NOT known.** The LayoutLMv3 model was fine-tuned on WildReceipt, CORD and SROIE (English,
  Indonesian, Malaysian receipts). Its accuracy on Spanish text is **unmeasured**: no labelled Spanish photo
  exists in the repository, and `LayoutLmResultMerger.Overlay` lets the model override the heuristics whenever it
  finds a field. The OCR recogniser (`dict_latin_v5`) does cover accents and ñ. The regression corpus under
  `tests/Pine.Tests.Unit/Ai/SpanishReceipts` is hand-written text (no OCR, no model), so it guards the text
  stage only. Recommended next step, not started: label a few hundred real Spanish receipts and fine-tune or
  at least evaluate the model on them before trusting the overlay.

### 7.2.2 Tax model of a scanned receipt

- **A tax is never a Product.** `ReceiptExtractionResult.TaxAmount` is the sum of every tax row printed on the
  receipt (IVA, IGV, ITBMS, ISV, VAT, GST, HST, PST, QST, PB1/PPN, sales/state tax, `TAX 1`/`TAX 2`, ICE when it
  stands alone as a row, tolerant of OCR such as `T4X` and `I.V.A.`). When the tax is charged on top of the
  prices, each row also becomes its own `LineItemKind.Tax` line, labelled as printed (`Sales Tax 6.25%`), so the
  breakdown survives. A "total tax" row that repeats the sum of the others is not counted twice.
- **Tax already inside the prices** (`IVA INCLUIDO`, `GST (Included)`, or items that already add up to the printed
  total) is reported in `TaxAmount` only; adding it as a line would push the lines past the total.
- **Not taxes:** tax bases and exempt rows (`SUBTOTAL 12%`, `TARIFA 0%`, `BASE IMPONIBLE`, `OP. GRAVADA`, `EXENTO`),
  totals "with tax" (`Total with GST`), a bare rate without an amount (`IVA 15%`), and `ICE CREAM`.
- **Other kinds.** Tip/service charge (`PROPINA`, `SERVICIO 10%`, `Service Charge`), discount, rounding
  (`ROUNDING`, `REDONDEO`, signed) have their own `LineItemKind`; cash, change, card and net/final-total rows are
  not lines at all. Tax-code flags printed after a price (`3.99 F`) are dropped from the description.
  Delivery, shipping and freight (`ENVIO`, `DOMICILIO`, `DELIVERY`, `SHIPPING`, `FLETE`) are `LineItemKind.Delivery`:
  not a product, not in the items total (stored by name, no migration).
- **Arithmetic backstop.** If no keyword caught a tax, a product row equal to total minus the printed subtotal, or
  equal to the rate in its own text times the other items, is reclassified as tax. Items are also checked against
  the printed subtotal (or the per-rate `SUBTOTAL 12%` + `SUBTOTAL 0%` bases) and misread rows are dropped.
- **UI.** The scan screen shows `ProductsTotal` (products only) and `AdjustmentsTotal` (tax, tip, discount, rounding)
  separately; the reconciliation difference is still total minus every line, i.e.
  products + tax + tip + delivery + rounding - discount. The form has a **Tax total** field filled from `TaxAmount`
  (also when the tax is included in the prices, flagged "included" and never added). The domain has no tax column,
  so the field is persisted as the transaction's single Tax line: while the tax is on top of the prices the field
  and that line move together; included tax is shown but not saved.
- **One tax, two readers.** After `LayoutLmResultMerger.Overlay` the `TaxAmount` and the Tax lines agree. If the
  layout model and the heuristics read different taxes, the reading that reconciles with the other lines and the
  total wins; the other is `TaxAlternative` and the form shows it as a warning.
- **Measured** (research OCR set, 164 documents, TAX field F1): heuristics 0.05 -> 0.81, LayoutLM 0.91,
  hybrid 0.94. Adjustment-like rows (cash, change, subtotal, GST, rounding, service) read as products in 54 of 164
  documents (78 of 337 items) before, 1 of 164 after.

### 7.3 OCR backend (`IOcrEngine`, docs/65)

`DefaultLocalAiProvider` receives its OCR engine by constructor (`IOcrEngine`, Pine.Core) instead of constructing
one. Two implementations exist and the backend is chosen by configuration, `Pine:Ai:OcrBackend` (`PineAiOptions`,
composition root -> `PineInfrastructureOptions.OcrBackend`):

- `Paddle` (default): `PaddleOcrEngine`, Sdcb.PaddleOCR on Paddle Inference + OpenCV. Windows only.
- `Onnx`: `OnnxOcrEngine`, the same PP-OCRv5 weights as two ONNX models (`det.onnx`, `rec.onnx`, plus
  `dict_latin_v5.txt`, shipped in `Assets/Ai/ocr/`) run by ONNX Runtime, with `SkiaImagePreprocessor` (decode, resize,
  deskew), `DbPostProcessor` (probability map to boxes) and `CtcDecoder` as pure managed code. `Pine:Ai:OcrModelDirectory`
  overrides the model folder. These three classes and the engine carry the `TUNED-CONSTANTS BOUNDARY (TD-118)` remark:
  limit side 960, binarisation 0.3, box score 0.7, unclip 1.5, recogniser height 48 and widths 320..3200 are literals.
- Parity (docs/65 section 5 and 9): on the 20 test images the C# engine reproduces the Python reference exactly
  (565/565 lines, 0.00 % CER); against Paddle Inference it matches 99.3 % of lines. The golden fixtures are generated by
  `research/scripts/gen_onnx_ocr_csharp_fixtures.py`; the research-data parity run is skipped when `research/data` is absent.
- The default stays `Paddle` until the Windows switch (docs/65 section 9, B3). Only heads that scan receipts read the key.

### 7.4 Receipt vision levels (`ReceiptVisionLevel`, docs/65 phase C)

`PineHeadCapabilities.ReceiptVision` is `None`, `OcrOnly` or `Full`. `HasReceiptScan` (`OcrOnly` or `Full`) gates the scan
page, its nav button and the dashboard shortcut and chooses `DefaultLocalAiProvider` over `PortableAiProvider`;
`HasReceiptVision` (`Full` only) gates the live scanner, the manual crop screen, the retake button, and every
OpenCV registration (`ReceiptDetector`, `OpenCvImageProcessor`, `OpenCvCameraSource`).

| Head | Level | Detect/crop stage (`IReceiptDetector`) | OCR |
|---|---|---|---|
| Windows | `Full` | `ReceiptDetector` (YOLO + OpenCV) | `Pine:Ai:OcrBackend` (Paddle default) |
| Android | `OcrOnly` | `SkiaReceiptDetector`: `YoloReceiptSegmenter` (same model and thresholds as Windows, managed post-processing), then `ReceiptQuadFinder`, then EXIF + downscale to 2048 px; Skia homography crop | `OnnxOcrEngine`, forced |
| macOS, iOS | `None` | n/a | n/a |

`SkiaReceiptDetector` (docs/65 B2) runs YOLO first (`YoloReceiptSegmenter`, `YoloPostProcessor`, same literals as `ReceiptDetector`), and its fallback is classical: Otsu threshold, largest region, convex hull, maximum-area inscribed quadrilateral,
then a 4-point homography drawn by Skia. It answers "a sheet-like quadrilateral covering 12-95 % of the frame", never "certainly a receipt".
Its constants are literals under the 7.1 boundary (`ReceiptQuadFinder.cs`). The YOLO model stays Windows-only.

Camera on an `OcrOnly` head (docs/65 phase D): the head may register an `ICameraSource` (Android: `AndroidCameraSource`, Camera2, CAMERA permission
requested on the first Take Photo tap, no INTERNET permission, frames in memory only). `ScanReceiptViewModel.HasCameraCapture` is true only when a
camera source exists and the head has no live scanner page; it shows a viewfinder, Capture and Cancel, and the captured frame runs through the same
pipeline as a picked file. `HasLiveScanner` keeps its meaning (Windows, `Full`).

On an `OcrOnly` head nothing that names an OpenCvSharp type is registered or constructed
(`AndroidOcrOnlyCompositionTests`). LayoutLM's image decode is Skia on every head. The Android head copies the OCR models
from APK assets to its files directory on first run; the LayoutLM model is never bundled (see docs/65 section 12).

## 8. Assistant Architecture (high level)

- The assistant is a *chat* model with a tool-use interface.
- The assistant has access only to the *projections* the user has
  allowed; it MUST NOT have direct access to the local store.
- Every answer MUST cite the projections it used.
- The assistant MUST NOT call a paid third-party API.
- The assistant MUST allow the user to inspect the data it used.

```mermaid
sequenceDiagram
    participant U as User
    participant A as Assistant
    participant P as Projections (read model)
    participant M as Local Model
    U->>A: ask
    A->>P: query (read-only)
    P-->>A: result
    A->>M: prompt + result
    M-->>A: answer + confidence
    A-->>U: answer + sources
```

## 9. Forecasting Architecture (high level)

- A forecast is a `Forecast` aggregate (see `10-Domain-Model` §6.15).
- The forecast is generated by a model of type `forecasting`.
- The forecast MUST include an explanation (model, data window,
  confidence band, key assumptions).
- The forecast MUST NOT silently mutate user data.
- The user MUST be able to reject a forecast.

## 10. Anomaly Detection Architecture (high level)

- Anomaly detection runs as a stream processor over transactions.
- A detected anomaly is a `Prediction` (see `10-Domain-Model` §6.7).
- The rule engine can subscribe to anomalies and emit notifications.
- The user MUST be able to disable anomaly detection.

## 11. Recommendation Architecture (high level)

- A recommendation is generated from the user's data, never from
  external data.
- A recommendation MUST include a confidence and a reason.
- A recommendation MUST be explainable in human-readable form.
- A recommendation MUST NOT be a *purchase* prompt; it MUST be
  educational.

## 12. Confidence and Explainability

- Every prediction has a confidence score.
- Every prediction has an explanation.
- The explanation MUST be in the user's locale.
- The explanation MUST NOT expose personal data to anyone but the
  user.

## 13. On-Device Guarantees

- All inference runs on-device by default.
- A user MAY route inference to a *self-hosted* model on their own
  network. The user controls the URL and the credentials; the host
  enforces the permission.
- The system MUST NOT call a paid third-party API.
- The system MUST NOT send raw financial data to an external model
  without explicit, revocable consent.

## 14. Model Replacement and Sandboxing

- A model runs inside the AI runtime, not in the application core.
- A model has no access to the local store; it receives inputs and
  produces outputs.
- A model is swappable: replacing a model MUST NOT require code
  changes.
- A model update is atomic and auditable.
- A model MAY be disabled by the user.

## 15. Local Evaluation and Monitoring

- The runtime runs *local benchmarks* on the user's device to detect
  performance regressions.
- Federated evaluation MAY be used to collect aggregated metrics;
  raw data MUST NEVER leave the device.
- Telemetry about AI is opt-in only.

## 16. Cross-Cutting AI Constraints

- A model MUST NOT include paid third-party API calls.
- A model MUST NOT include code that bypasses the user's consent.
- A model MUST be signed and MUST be removable.
- A model MUST declare its provenance, training data summary, and
  licence.
- A model MUST be tested in CI for the basic capabilities it
  advertises.

## 17. Deferred Decisions

| ID     | Decision                                                                                  | Owning document(s)         |
|--------|-------------------------------------------------------------------------------------------|----------------------------|
| AI-D-1 | On-device fine-tuning support for end users.                                              | `32-AI-Training`            |
| AI-D-2 | Default model tier for the MVP (CPU-only vs. GPU-accelerated).                            | `32-AI-Training`            |
| AI-D-3 | Federated evaluation protocol and aggregation window.                                     | `32-AI-Training`            |
| AI-D-4 | Format of model explanations (templates, JSON, human-readable).                            | `42-UX-Guidelines`         |

## 18. Quality Checklist

- [x] Model types, runtime, packaging, update, evaluation,
      explainability are all present.
- [x] Receipt pipeline is normative and step-by-step.
- [x] Assistant, forecasting, anomaly and recommendation are
      positioned.
- [x] On-device guarantees are explicit.
- [x] Cross-cutting constraints are explicit.
- [x] OD-06 is partially closed (the rest is in `32-AI-Training`).
- [x] No TODO placeholders.
- [x] No contradiction with `00-Vision`..`12-Plugin-Architecture`.

## 19. Revision History

| Version | Date       | Author                | Change                                                       |
|---------|------------|-----------------------|--------------------------------------------------------------|
| 0.1     | 2026-07-08 | Engineering Review Board | Initial AI architecture; partial close of OD-06.         |
