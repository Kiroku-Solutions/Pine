"""Phase 2 tests: Pine-SpatialGraphFormer shapes, label list, derived targets/decoder (oracle), ONNX parity.
Needs torch + onnx + onnxruntime + tokenizers (Colab / throwaway venv); skipped when torch is absent
(research/.venv intentionally has no torch)."""
import sys
from pathlib import Path

import numpy as np
import pytest

torch = pytest.importorskip("torch")
pytest.importorskip("onnxruntime")
pytest.importorskip("tokenizers")

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "phase2"), str(ROOT / "scripts")]

import eval_fields as ev  # noqa: E402
import features as ft  # noqa: E402
import model as mdl  # noqa: E402
import synth_receipts as sr  # noqa: E402
import train_tokenizer as tt  # noqa: E402

SEVENTEEN = ["O", "MERCHANT", "DATE", "TOTAL", "SUBTOTAL", "TAX", "TAX_BASE", "TIP", "DISCOUNT", "DELIVERY",
             "PAYMENT_CHANGE", "ITEM_DESC", "ITEM_QTY", "ITEM_UNIT_PRICE", "ITEM_TOTAL", "ITEM_DISCOUNT", "CURRENCY"]


@pytest.fixture(scope="module")
def tok(tmp_path_factory):
    p = tmp_path_factory.mktemp("tok") / "tokenizer.json"
    texts = [w["text"] for i in range(60) for w in sr.generate(i, 5, 0.3)["words"]]
    tt.train(texts, 512, p)
    return p


def test_label_list_is_the_17_classes():
    assert mdl.NODE_LABELS == SEVENTEEN and mdl.N_CLASSES == 17
    assert "TAX_BASE" in mdl.NODE_LABELS and "PAYMENT_CHANGE" in mdl.NODE_LABELS
    assert ft.NODE_LABELS == mdl.NODE_LABELS  # mirrored constant must not drift


def test_forward_shapes_with_padding(tok):
    m = mdl.SpatialGraphFormer(mdl.Config.tiny()).eval()
    feats = [ft.doc_features(sr.generate(i, 1, 0.3), ft.Tok(tok)) for i in range(3)]
    b = ft.collate(feats)
    node, link = m(b["subword_ids"], b["char_ids"], b["morph"], b["bboxes"], b["attention_mask"])
    n = b["subword_ids"].shape[1]
    assert node.shape == (3, n, 17) and link.shape == (3, n, n)
    assert torch.isfinite(node).all() and torch.isfinite(link).all()


def test_full_config_param_budget():
    for layers, lo, hi in ((4, 3.5e6, 5.5e6), (6, 5.0e6, 7.5e6)):
        m = mdl.SpatialGraphFormer(mdl.Config.full(layers))
        assert lo < mdl.count_params(m) < hi, mdl.count_params(m)
        assert mdl.estimate_int8_mb(m)["est_int8_mb_with_vocab_json"] < 15


def test_derived_targets_and_decoder_roundtrip_on_synth():
    """Oracle: decoding the derived targets must reproduce the line items (validates labels, links, decoder)."""
    t = ft.Tok(None)
    docs = [sr.generate(i, 3, 0.0) for i in range(150)]
    preds, seen = {}, set()
    for d in docs:
        f = ft.doc_features(d, t)
        n = f["n"]
        seen.update(f["node_y"].tolist())
        link = np.where(f["link_y"] >= 0, f["link_y"], np.arange(n))
        preds[d["id"]] = ft.decode_doc(f, f["node_y"], np.ones(n), link)
    x = ev.evaluate_extended(docs, preds)
    assert x["line_item_f1"]["f1"] >= 0.97
    assert x["two_row_grouping_f1"]["f1"] >= 0.95  # EC SRI 2-row items grouped through links
    assert {ft.L2I[k] for k in ("ITEM_DESC", "ITEM_QTY", "ITEM_UNIT_PRICE", "ITEM_TOTAL", "SUBTOTAL", "TAX",
                                "PAYMENT_CHANGE")} <= seen


def test_onnx_export_parity_and_dynamic_seq(tok, tmp_path):
    import export_onnx as ex
    m = mdl.SpatialGraphFormer(mdl.Config.tiny()).eval()
    ck = tmp_path / "ck.pt"
    torch.save({"config": m.cfg.to_dict(), "state_dict": m.state_dict()}, ck)
    rep = ex.export_bundle(ck, tok, tmp_path / "onnx")
    assert rep["opset"] == 17
    assert rep["parity"]["fp32_ok"], rep["parity"]  # FP32 ONNX == torch within 1e-3 over 8 docs of different N
    assert rep["size"]["int8_onnx_mb"] < rep["size"]["fp32_onnx_mb"]
    assert rep["size"]["meets_hard_20mb"]
    assert np.isfinite(rep["parity"]["int8_node_max_abs_diff_vs_torch"])
    for name in ("model_int8.onnx", "tokenizer.json", "labels.json", "export_report.json"):
        assert (tmp_path / "onnx" / name).exists()
