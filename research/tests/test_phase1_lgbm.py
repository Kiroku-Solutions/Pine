"""Phase 1 tests: feature extractor contract, role/pair labels, decode, and a tiny train->ONNX->predict smoke."""
import json
import struct
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "phase1"))

import decode as dc  # noqa: E402
import features as F  # noqa: E402
import synth_receipts as sr  # noqa: E402
import train_lgbm as tl  # noqa: E402


def words_of(doc):
    return [{"text": w["text"], "box": w["box"]} for w in doc["words"]]


def test_feature_counts_and_names_are_consistent():
    assert F.TOKEN_FEATURE_COUNT == len(F.TOKEN_FEATURE_NAMES) == 112
    assert F.PAIR_FEATURE_COUNT == len(F.PAIR_FEATURE_NAMES) == 48
    assert len(set(F.TOKEN_FEATURE_NAMES)) == F.TOKEN_FEATURE_COUNT
    assert F.FEATURE_SCHEMA == "pine-lgbm-features-v1"


def test_features_are_deterministic_float32_and_fixed_width():
    d = sr.generate(5, 0, 0.5)
    a, b = F.token_features(words_of(d)), F.token_features(words_of(d))
    assert a == b and len(a) == len(d["words"])
    for row in a:
        assert len(row) == F.TOKEN_FEATURE_COUNT
        for x in row:
            assert struct.unpack("<f", struct.pack("<f", x))[0] == x  # already a float32 value
            assert 0.0 <= x <= 1.0 or -1.0 <= x <= 1.0
    pairs = F.pair_features(words_of(d))
    assert all(len(p) == F.PAIR_FEATURE_COUNT for p in pairs)
    assert len(pairs) == len(F.line_layout(words_of(d))) - 1


def test_empty_and_single_word_inputs():
    assert F.token_features([]) == [] and F.pair_features([]) == []
    one = F.token_features([{"text": "X", "box": [5, 5, 15, 15]}])
    assert len(one) == 1 and F.pair_features([{"text": "X", "box": [5, 5, 15, 15]}]) == []


def test_number_shapes():
    ni = F.num_info
    assert ni("12.50")["dec2"] == 1.0 and ni("12.50")["value"] == 12.5
    assert ni("0.5900")["dec4"] == 1.0
    assert ni("1,591,600")["grouped"] == 1.0 and ni("60.000")["grouped"] == 1.0
    assert ni("0.")["ends_sep"] == 1.0 and ni("99")["tail2"] == 1.0
    assert ni("15%")["pct"] == 1.0 and ni("S/")["value"] == -1.0
    assert ni("01/02/2024")["date"] == 1.0 and ni("12:30")["time"] == 1.0


def test_keywords_fold_accents_and_ocr_variants():
    flags = dict(zip([n for n, _ in F.KEYWORD_GROUPS], F.kw_flags("TÓTAL I.V.A. T4X")))
    assert flags["total"] == 1.0 and flags["tax"] == 1.0 and flags["tip"] == 0.0


def test_right_amount_column_gets_total_keyword_context():
    d = sr.generate(0, 0, 0.0)
    f = F.token_features(words_of(d))
    names = F.TOKEN_FEATURE_NAMES
    i_total = max(i for i, w in enumerate(d["words"]) if w["label"] == "B-TOTAL")
    assert f[i_total][names.index("left_kw_total")] == 1.0
    assert f[i_total][names.index("is_amount")] == 1.0  # (cash tendered can exceed the total, so is_max_amount is only a cue)


def test_roles_cover_fields_and_items_and_pairs():
    d = sr.generate(0, 0, 0.0)
    roles = tl.word_roles(d)
    assert {"TOTAL", "TAX", "MERCHANT", "DATE", "ITEM_NAME", "ITEM_QTY", "ITEM_TOTAL"} <= set(roles)
    for it in d["line_items"]:
        price = [w["text"] for w, r in zip(d["words"], roles) if r == "ITEM_TOTAL" and w.get("item_id") is not None]
        assert it["price"] in price
    two_row = next(sr.generate(i, 0, 0.0) for i in range(100) if sr.generate(i, 0, 0.0)["locale"] == "EC"
                   and any(it["n_rows"] == 2 for it in sr.generate(i, 0, 0.0)["line_items"]))
    assert 1 in tl.pair_labels(two_row)
    assert tl.pair_labels({"words": [], "id": "x"}) is None


def test_decode_picks_total_tax_and_rejoins_split_decimals():
    words = [{"text": "TOTAL", "box": [10, 10, 60, 30]}, {"text": "12.", "box": [300, 10, 320, 30]},
             {"text": "50", "box": [321, 10, 340, 30]}, {"text": "IVA", "box": [10, 40, 40, 60]},
             {"text": "1.50", "box": [300, 40, 340, 60]}]
    probs = [[1] + [0] * 8, [0, 0, 0, .9, .05, 0, 0, 0, 0], [0, 0, 0, .8, 0, 0, 0, 0, 0],
             [1] + [0] * 8, [0, 0, 0, 0, .95, 0, 0, 0, 0]]
    probs = [[float(x) for x in p] + [0.0] * (9 - len(p)) for p in probs]
    out = dc.decode(words, probs, [0.0])
    assert out["total"] == "12.50" and out["tax"] == "1.50" and out["merchant"] is None


@pytest.mark.slow
def test_tiny_train_export_and_predict_roundtrip(tmp_path):
    pytest.importorskip("lightgbm")
    pytest.importorskip("onnxmltools")
    pytest.importorskip("onnxruntime")
    import subprocess

    labels = tmp_path / "synth" / "labels"
    labels.mkdir(parents=True)
    for i in range(120):
        d = sr.generate(i, 3, 0.3)
        (labels / f"{d['id']}.json").write_text(json.dumps(d), encoding="utf-8")
    out = tmp_path / "model"
    subprocess.run([sys.executable, str(ROOT / "phase1" / "train_lgbm.py"), "--synth", str(labels.parent),
                    "--splits", "", "--out", str(out), "--rounds", "5", "--pair-rounds", "5", "--leaves", "4",
                    "--jobs", "1"], check=True)
    meta = json.loads((out / "lgbm_meta.json").read_text(encoding="utf-8"))
    assert meta["role_classifier"]["onnx_vs_lightgbm"]["max_abs_prob_diff"] < 1e-5
    assert meta["role_classifier"]["onnx_vs_lightgbm"]["argmax_agreement"] == 1.0
    assert meta["gate_size_ok"] is True
    import predict_eval as pe

    docs = [sr.generate(i, 3, 0.3) for i in range(5)]
    preds = pe.predict_docs(out, docs)
    assert set(preds) == {d["id"] for d in docs}
