"""CORD label/decoder/evaluator artefact fixes: cord_field roles, modifiers, Rp prices, qty tokens, SROIE ignore,
normalised vs strict Line-Item F1. Pure numpy (train-loss test needs torch and skips without it)."""
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "phase2"), str(ROOT / "scripts")]

import importlib.util  # noqa: E402

import convert_cord as cc  # noqa: E402
import eval_fields as ev  # noqa: E402


def _load(name, path):
    """Load a module under a private name: phase1/ and phase2/ both have a `features.py` (sys.modules clash)."""
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


ft = _load("phase2_features_cord_test", ROOT / "phase2" / "features.py")


def _q(x, y):
    return {"x1": x, "y1": y, "x2": x + 40, "y2": y, "x3": x + 40, "y3": y + 20, "x4": x, "y4": y + 20}


def _line(cat, texts, x, y):
    return {"category": cat, "words": [{"text": t, "quad": _q(x + 45 * k, y), "is_key": 0} for k, t in enumerate(texts)]}


def _cord_doc():
    gt = {"gt_parse": {"menu": [{"nm": "Tea", "cnt": "x2", "price": "Rp 4.000"}], "total": {"total_price": "4.000"}},
          "valid_line": [_line("menu.nm", ["Tea"], 0, 0), _line("menu.cnt", ["x2"], 60, 0),
                         _line("menu.price", ["Rp", "4.000"], 120, 0),
                         _line("menu.sub.nm", ["Ice", "less"], 0, 30), _line("menu.sub.price", ["1.000"], 120, 30),
                         _line("menu.discountprice", ["-500"], 120, 60), _line("menu.num", ["1"], 0, 60),
                         _line("total.total_price", ["4.000"], 120, 90)]}
    return cc.convert_record(gt, "t", "x.png", 300, 200)


def test_converter_cord_field_modifiers_qty_num():
    d = _cord_doc()
    assert [w.get("cord_field") for w in d["words"]] == [
        "nm", "cnt", "price", "price", "sub_nm", "sub_nm", "sub_price", "discountprice", "num", None]
    assert [w.get("item_id") for w in d["words"]] == [0, 0, 0, 0, None, None, None, None, None, None]
    assert len(d["line_items"]) == 1
    it = d["line_items"][0]
    assert it["qty"] == "x2" and it["qty_num"] == "2" and it["modifiers"] == ["Ice less"]
    assert cc.qty_digits("1 x") == "1" and cc.qty_digits("1X") == "1" and cc.qty_digits("x") is None


def test_derive_targets_use_cord_field():
    d = _cord_doc()
    ny, _ = ft.derive_targets(d)
    names = [ft.NODE_LABELS[i] for i in ny]
    assert names == ["ITEM_DESC", "ITEM_QTY", "O", "ITEM_TOTAL", "O", "O", "O", "O", "O", "TOTAL"]


def test_sroie_item_amounts_are_ignored_not_O():
    w = lambda t, x, y, lab="O": {"text": t, "box": [x, y, x + 40, y + 20], "label": lab}  # noqa: E731
    d = {"id": "s", "words": [w("MILK", 0, 0), w("3.50", 100, 0), w("TOTAL", 0, 30), w("3.50", 100, 30, "B-TOTAL"),
                              w("THANK", 0, 60)]}
    ny, _ = ft.derive_targets(d)  # no line_items key -> SROIE-like
    assert ny[1] == ft.IGNORE and ny[3] == ft.L2I["TOTAL"] and ny[0] == ft.L2I["O"] and ny[4] == ft.L2I["O"]
    d["line_items"] = []  # annotated as having no items (CORD w/o menu, synth): amounts really are negatives
    assert ft.derive_targets(d)[0][1] == ft.L2I["O"]


def _decode(texts, labels):
    n = len(texts)
    f = {"n": n, "texts": texts, "rows": [0] * n, "id": "x"}
    node = np.array([ft.L2I[x] for x in labels])
    return ft.decode_doc(f, node, np.ones(n), np.zeros(n, dtype=int))["line_items"]


def test_decoder_qty_tokens_labelled_as_name():
    for q, want in (("x2", "2"), ("1X", "1"), ("3x", "3")):
        (it,) = _decode(["Tea", q, "4.000"], ["ITEM_DESC", "ITEM_DESC", "ITEM_TOTAL"])
        assert it["qty"] == want and it["name"] == "Tea"
    (it,) = _decode(["Tea", "1", "x", "4.000"], ["ITEM_DESC", "ITEM_QTY", "ITEM_DESC", "ITEM_TOTAL"])
    assert it["qty"] == "1" and it["name"] == "Tea"
    (it,) = _decode(["Tea", "x", "4.000"], ["ITEM_DESC", "ITEM_DESC", "ITEM_TOTAL"])
    assert it["qty"] == "1" and it["name"] == "Tea"


def test_decoder_rp_and_concatenated_prices():
    (it,) = _decode(["Tea", "Rp", "35.000"], ["ITEM_DESC", "ITEM_TOTAL", "ITEM_TOTAL"])
    assert it["price"] == "35.000" and it["name"] == "Tea"
    (it,) = _decode(["Tea", "Rp35.000"], ["ITEM_DESC", "ITEM_TOTAL"])
    assert it["price"] == "35.000" and it["name"] == "Tea"
    (it,) = _decode(["Tea", "35.000", "35.000"], ["ITEM_DESC", "ITEM_TOTAL", "ITEM_TOTAL"])
    assert it["price"] == "35.000"
    (it,) = _decode(["Tea", "12.", "50"], ["ITEM_DESC", "ITEM_TOTAL", "ITEM_TOTAL"])  # split decimal still joins
    assert it["price"] == "12.50"


def test_item_match_normalised_vs_strict_qty():
    I = lambda q: {"name": "tea", "price": "4.00", "qty": q}  # noqa: E731
    for g, p in (("x2", "2"), ("1 x", "1"), ("1X", "1")):  # norm_amount already strips letters: both rules accept
        assert ev.item_match(I(p), I(g)) and ev.item_match(I(p), I(g), strict_qty=True)
    assert ev.item_match(I("1"), I("x")) and not ev.item_match(I("1"), I("x"), strict_qty=True)  # bare 'x' = 1
    assert not ev.item_match(I("3"), I("x2"))
    assert ev.item_match(I("2"), I("2"), strict_qty=True)


def test_evaluate_extended_reports_both_f1():
    gt = [{"id": "a", "source": "cord", "ground_truth": {"TOTAL": "4.00"},
           "line_items": [{"name": "tea", "price": "4.00", "qty": "x", "n_rows": 1}]}]
    pr = {"a": {"line_items": [{"name": "tea", "price": "4.00", "qty": "1", "n_rows": 1}]}}
    x = ev.evaluate_extended(gt, pr)
    assert x["line_item_f1"]["f1"] == 1.0 and x["line_item_f1_strict"]["f1"] == 0.0


def test_train_loss_ignores_minus_100():
    torch = pytest.importorskip("torch")
    saved = {k: sys.modules.get(k) for k in ("features", "model", "eval_fields")}
    try:  # train.py imports phase2 `features`/`model` by plain name; do not leave them in sys.modules
        train = _load("phase2_train_cord_test", ROOT / "phase2" / "train.py")
    finally:
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
    node = torch.randn(1, 3, len(ft.NODE_LABELS), requires_grad=True)
    cw = torch.ones(len(ft.NODE_LABELS))
    y = torch.tensor([[1, -100, 2]])
    a = train.node_loss(node, y, cw)
    b = train.node_loss(node[:, [0, 2]], y[:, [0, 2]], cw)
    assert torch.allclose(a, b)
    a.backward()
    assert node.grad[0, 1].abs().sum() == 0


def test_decoder_leading_number_in_name_is_qty_only_when_no_qty_read():
    (it,) = _decode(["2 SUNDAE", "20.40"], ["ITEM_DESC", "ITEM_TOTAL"])
    assert it["qty"] == "2" and it["name"] == "SUNDAE"
    (it,) = _decode(["0,5 WHISKEY", "20.40"], ["ITEM_DESC", "ITEM_TOTAL"])
    assert it["qty"] == "0.5" and it["name"] == "WHISKEY"
    (it,) = _decode(["3", "7 UP", "5.00"], ["ITEM_QTY", "ITEM_DESC", "ITEM_TOTAL"])
    assert it["qty"] == "3" and it["name"] == "7 UP"
    (it,) = _decode(["COCA COLA 2L", "5.00"], ["ITEM_DESC", "ITEM_TOTAL"])
    assert it["qty"] is None and it["name"] == "COCA COLA 2L"
