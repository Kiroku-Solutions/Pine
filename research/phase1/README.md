# Phase 1 - LightGBM receipt extractor (ONNX, CPU, < 2.5 MB)

Replaces nothing yet: it adds an optional `LightGbmFieldExtractor` (C#) that falls back to the heuristic extractor
whenever the model files are absent. Licences: LightGBM MIT, onnxmltools / onnxconverter-common Apache-2.0,
onnxruntime MIT, scikit-learn BSD. No LayoutLMv3, no YOLO.

## What is here

| File | Role |
|---|---|
| `features.py` | Deterministic features (112 per word, 48 per adjacent line pair). `FEATURE_SCHEMA = pine-lgbm-features-v1`. stdlib only, no `log/exp`. |
| `src/Pine.Infrastructure/Ai/Extraction/LineFeatureExtractor.cs` | Line-by-line C# port. Same order, same count, same arithmetic (double, cast to float32 once). |
| `gen_parity_fixtures.py` | Writes `tests/Pine.Tests.Unit/Ai/Extraction/Fixtures/line_feature_parity.json` (inputs + expected float32 vectors). |
| `train_lgbm.py` | Role classifier (9 roles: O, MERCHANT, DATE, TOTAL, TAX, ITEM_NAME, ITEM_QTY, ITEM_PRICE, ITEM_TOTAL) + 2-row pair linker, ONNX export (`TreeEnsembleClassifier`, ai.onnx.ml v1, zipmap off), ONNX-vs-LightGBM check, size gate. |
| `decode.py`, `predict_eval.py` | Roles/pairs -> `<id>.json` predictions, scored with `eval_fields.evaluate` / `evaluate_extended`. |
| `gen_tiny_model_fixture.py` | Builds the 7 KB test model used by the C# tensor-mapping test (not a useful model). |
| `../colab/phase1_lightgbm.ipynb` | The Colab run (CPU runtime is enough). |

Roles for CORD/SROIE come from their BIO labels only (they have no item annotations in the already-converted data), so
the item roles and the pair linker are learned from the synthetic docs (which carry `line_items`/`item_id`).

## Local checks

```
research/.venv/Scripts/python.exe -m pip install -r research/phase1/requirements.txt
research/.venv/Scripts/python.exe -m pytest research/tests/test_phase1_lgbm.py -q
python research/phase1/gen_parity_fixtures.py          # only after changing features.py / the C# port
dotnet test tests/Pine.Tests.Unit --filter "FullyQualifiedName~LineFeatureParityTests|FullyQualifiedName~LightGbmFieldExtractorTests"
```

Any change to features, their order or the keyword lists MUST bump `FEATURE_SCHEMA` (Python) and `Schema` (C#),
regenerate the parity fixture and the tiny model fixture, and retrain.

## Colab, exact steps

1. Make the code reachable from Colab (pick one):
   * **git**: commit and push `research/phase1/`, `research/colab/phase1_lightgbm.ipynb` on branch
     `feature/lightweight-migration`. For a private repo put a token in `REPO_URL` (`https://<TOKEN>@github.com/...`) via a Colab secret.
   * **drive**: from the repo root run
     ```
     python -c "import zipfile,pathlib;r=pathlib.Path('research');z=zipfile.ZipFile('pine_phase1_bundle.zip','w',zipfile.ZIP_DEFLATED);[z.write(f,f.as_posix()) for p in ('phase1/*.py','scripts/*.py','splits.json') for f in sorted(r.glob(p))]"
     ```
     upload `pine_phase1_bundle.zip` to `MyDrive/pine/` and set `SOURCE = "drive"` in the notebook.
2. Upload `research/colab/phase1_lightgbm.ipynb` to Colab (or open from Drive). Runtime: **CPU** (no GPU needed).
3. Run the cells in order: config, fetch code, `pip install`, generate 50k synthetic docs (30k noise 0.3 + 20k noise 0.6),
   download + convert CORD/SROIE, train, evaluate, gate summary, package.
4. Download `pine_lgbm_models.zip` (also copied to `MyDrive/pine/phase1/`): `role_classifier.onnx`, `pair_linker.onnx`,
   `lgbm_meta.json`, `eval_report.json`.
5. To use it in the app: unzip to a folder and set `PineInfrastructureOptions.LightGbm.ModelDirectory` to it. Unset = heuristic only, no behaviour change.

## Gate (all three must hold before this replaces the heuristic path)

1. `role_classifier.onnx` + `pair_linker.onnx` <= **2.5 MB** total (printed by `train_lgbm.py`, field `gate_size_ok`).
2. CORD + SROIE test split **Macro-F1 (4 fields) >= 0.83** (`predict_eval.py` / `eval_fields.py`; heuristic baseline there is 0.702).
3. **+10 points over the heuristic on `test_pine_real`** - pending the user's real labels. Evaluate with
   `predict_eval.py --real <pine_real processed dir> --split test` and compare with the heuristic's predictions
   (`--compare-pred`). Not measured yet.

## Known limits

* Rows are grouped by y-centre (tolerance 0.6 x median word height) without deskew; a page tilted by more than a few degrees
  can split a row. The heuristic extractor deskews; this one does not.
* The Python `decode.py` has no accounting reconciler or ML guard (they are C#), so reconciliation numbers from
  `predict_eval.py` are not representative of the shipped extractor.
* US-style month-first dates are read day-first by `eval_fields.norm_date` (same for every system).
* `DefaultLocalAiProvider` still constructs `HeuristicFieldExtractor` directly; the new extractor is registered as
  `INlpFieldExtractor` (only when configured) but nothing consumes it yet. Wiring the scan pipeline is a separate step.
