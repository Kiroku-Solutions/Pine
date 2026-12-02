"""SRI factura XML -> processed labels: parsing (bare + CDATA + namespaced wrapper), accounting closure,
4-decimal prices, eval_fields / phase2 features compatibility, rendering geometry, anonymisation, OCR (skipped
when onnxruntime or the app's OCR models are unavailable)."""
import json
import random
import sys
from decimal import Decimal
from pathlib import Path

import numpy as np
import pytest

pytest.importorskip("PIL")

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "phase2"), str(ROOT / "scripts")]

import eval_fields as ev  # noqa: E402
import importlib.util  # noqa: E402
import sri_xml_to_labels as S  # noqa: E402


def _load(name, path):
    """Private module name: phase1/ and phase2/ both have a `features.py` (sys.modules clash)."""
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


ft = _load("phase2_features_sri_test", ROOT / "phase2" / "features.py")

FIX = Path(__file__).parent / "fixtures" / "sri"
FILES = sorted(FIX.glob("factura_demo_*.xml"))
TOTALS = {"factura_demo_1.xml": "19.33", "factura_demo_2.xml": "19.41", "factura_demo_3.xml": "26.11"}


def make(inv, seed=0, **kw):
    doc, img = S.build_doc(inv, seed, 0, **kw)
    return doc, img


def test_three_fixtures_present():
    assert [f.name for f in FILES] == list(TOTALS)


@pytest.mark.parametrize("f", FILES, ids=lambda f: f.name)
def test_parse_and_totals_close(f):
    inv = S.parse_factura(f)  # covers bare factura, CDATA wrapper and the ns2: wrapper
    assert inv["ruc"] == "1790000000001" and inv["items"]
    assert f"{inv['total']:.2f}" == TOTALS[f.name]
    acc, issues, closes = S.accounting(inv)
    assert closes and issues == []
    items = sum(i["total"] for i in inv["items"])
    assert items + Decimal(acc["tax"]) + inv["tip"] == inv["total"]


def test_wrapper_variants_parse_to_same_shape():
    assert S.parse_factura(FIX / "factura_demo_1.xml")["razon"] == "COMERCIAL DEMO S.A."   # <autorizacion> CDATA
    assert S.parse_factura(FIX / "factura_demo_2.xml")["razon"].startswith("DISTRIBUIDORA")  # bare
    assert S.parse_factura(FIX / "factura_demo_3.xml")["razon"].startswith("RESTAURANTE")    # ns2: + CDATA


def test_ground_truth_fields_and_discount():
    inv = S.parse_factura(FIX / "factura_demo_2.xml")
    doc, _ = make(inv)
    assert doc["ground_truth"] == {"MERCHANT": "DISTRIBUIDORA EJEMPLO CIA. LTDA.", "DATE": "2025-03-20",
                                   "TOTAL": "19.41", "TAX": "2.43"}
    assert doc["sub_total"]["discount"] == "0.55" and doc["sub_total"]["tax_base"] == "16.18"
    assert doc["accounting"]["line_discount"] == "0.55" and doc["accounting"]["closes"] is True
    assert doc["line_items"][0]["discount"] == "0.55" and doc["line_items"][0]["price"] == "4.95"
    tip = make(S.parse_factura(FIX / "factura_demo_3.xml"))[0]
    assert tip["sub_total"]["tip"] == "1.50"


@pytest.mark.parametrize("seed", range(4))
def test_four_decimal_prices_preserved(seed):
    inv = S.parse_factura(FIX / "factura_demo_1.xml")
    doc, _ = make(inv, seed)
    assert [Decimal(it["unit_price"]) for it in doc["line_items"]] == [i["unit"] for i in inv["items"]]
    assert "1.2345" in {it["unit_price"] for it in doc["line_items"]}
    words = {w["text"] for w in doc["words"]}
    assert "3.4567" in words and "0.9832" in words


def test_unclosed_doc_is_reported_not_fixed(tmp_path):
    src = (FIX / "factura_demo_1.xml").read_text(encoding="utf-8").replace("<importeTotal>19.33<", "<importeTotal>19.99<")
    d = tmp_path / "x"
    d.mkdir()
    (d / "bad.xml").write_text(src, encoding="utf-8")
    inv = S.parse_factura(d / "bad.xml")
    _, issues, closes = S.accounting(inv)
    assert not closes and "residual" in issues[0]
    res = S.convert_dir(d, tmp_path / "out", log=lambda *_: None)
    assert res["written"] == [] and res["unclosed"][0]["file"] == "bad.xml"
    assert not list((tmp_path / "out" / "labels").glob("*.json"))


def test_doctype_rejected(tmp_path):
    p = tmp_path / "e.xml"
    p.write_text('<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><factura/>', encoding="utf-8")
    with pytest.raises(ValueError):
        S.parse_factura(p)


@pytest.mark.parametrize("layout", ["2row", "1row", "auto"])
@pytest.mark.parametrize("f", FILES, ids=lambda f: f.name)
def test_labels_load_in_eval_fields_and_phase2(f, layout):
    inv = S.parse_factura(f)
    doc, _ = make(inv, 3, layout=layout)
    docs = [doc]
    preds = {doc["id"]: {"id": doc["id"], "merchant": doc["ground_truth"]["MERCHANT"], "date": doc["ground_truth"]["DATE"],
                         "total": doc["ground_truth"]["TOTAL"], "tax": doc["ground_truth"]["TAX"], "tip": doc["sub_total"]["tip"],
                         "line_items": [{k: it[k] for k in ("name", "qty", "unit_price", "price", "kind", "n_rows")}
                                        for it in doc["line_items"]]}}
    rep = ev.evaluate(docs, preds, supported=["MERCHANT", "DATE", "TOTAL", "TAX"])
    assert json.dumps(rep)  # loads and scores
    ext = ev.evaluate_extended(docs, preds)
    assert ext["line_item_f1"]["f1"] == 1.0
    assert ext["accounting_reconciliation_rate"]["rate"] == 1.0
    # phase2: features + derived targets
    feats = ft.doc_features(json.loads(json.dumps(doc)), ft.Tok(None))
    assert feats["n"] == len(doc["words"]) and feats["node_y"].shape == (feats["n"],)
    labs = [ft.NODE_LABELS[i] for i in feats["node_y"]]
    assert labs.count("TOTAL") == 1 and labs.count("TAX") == 1 and labs.count("MERCHANT") >= 2
    n_items = len(doc["line_items"])
    assert labs.count("ITEM_TOTAL") == n_items and labs.count("ITEM_UNIT_PRICE") == n_items
    assert labs.count("ITEM_QTY") >= n_items  # + small ints inside names (derive_targets heuristic, same on synth)
    assert labs.count("TAX_BASE") >= 1
    assert len({a for a in feats["link_y"] if a >= 0}) == n_items


@pytest.mark.parametrize("seed", range(3))
@pytest.mark.parametrize("f", FILES, ids=lambda f: f.name)
def test_render_boxes_inside_image_and_on_ink(f, seed):
    doc, img = make(S.parse_factura(f), seed, noise=0.8)
    W, H = img.size
    assert (doc["width"], doc["height"]) == (W, H)
    g = np.asarray(img.convert("L"))
    for w in doc["words"]:
        x0, y0, x1, y1 = w["box"]
        assert 0 <= x0 < x1 <= W and 0 <= y0 < y1 <= H, w
        assert g[y0:y1, x0:x1].min() < 170, f"no ink under box of {w['text']!r}"  # boxes follow the rotation


def test_layouts_differ_in_rows():
    inv = S.parse_factura(FIX / "factura_demo_3.xml")
    two, _ = make(inv, 1, layout="2row")
    one, _ = make(inv, 1, layout="1row")
    assert two["layout"] == "2row" and one["layout"] == "1row"
    assert all(it["n_rows"] >= 2 for it in two["line_items"])
    for it in two["line_items"]:  # qty/unit/total sit on the last row, below the name rows
        r = {w["row"] for w in two["words"] if w.get("item_id") == two["line_items"].index(it)}
        assert len(r) == it["n_rows"]


def test_anonymize_removes_buyer_and_ruc():
    inv = S.parse_factura(FIX / "factura_demo_1.xml")
    anon = S.anonymize(inv)
    doc, _ = make(anon)
    blob = json.dumps(doc, ensure_ascii=False)
    for secret in ("0912345678", "COMPRADOR DE PRUEBA", "CALLE FALSA", "comprador.prueba", "1790000000001"):
        assert secret not in blob
    texts = " ".join(w["text"] for w in doc["words"])
    assert S.PLACEHOLDER_RUC in texts and S.PLACEHOLDER_BUYER in texts and doc["anonymized"] is True
    assert doc["ground_truth"]["MERCHANT"] == "COMERCIAL DEMO S.A."  # merchant kept by default
    doc2, _ = make(S.anonymize(inv, merchant=True))
    assert doc2["ground_truth"]["MERCHANT"] == S.PLACEHOLDER_MERCHANT
    assert "COMERCIAL DEMO" not in json.dumps(doc2) and "SUPERMERCADO DEMO" not in json.dumps(doc2)
    assert "comprador.prueba" not in json.dumps(make(inv)[0])  # infoAdicional never read


def test_cli_render_end_to_end(tmp_path):
    rc = S.main(["--xml-dir", str(FIX), "--out", str(tmp_path), "--seed", "2", "--mode", "render", "--anonymize"])
    assert rc == 0
    labels = sorted((tmp_path / "labels").glob("*.json"))
    assert len(labels) == 3 and len(list((tmp_path / "images").glob("*.png"))) == 3
    for p in labels:
        d = json.loads(p.read_text(encoding="utf-8"))
        assert (tmp_path / d["image"]).exists() and d["source"] == "sri" and d["image_sha256"]


def test_deterministic():
    inv = S.parse_factura(FIX / "factura_demo_2.xml")
    a, _ = make(inv, 5)
    b, _ = make(inv, 5)
    assert a["words"] == b["words"] and a["layout"] == b["layout"]


_ok, _why = S.ocr_available()


@pytest.mark.skipif(not _ok, reason=f"OCR not runnable here: {_why}")
def test_ocr_alignment_recovers_items():
    ocr = S.Ocr()
    tot = {"items": 0, "both": 0}
    for f in FILES:
        doc, img = make(S.parse_factura(f), 0, noise=0.5)
        words = S.align_ocr(doc["words"], ocr(img))
        assert len(words) > 10 and all(w["text"].strip() for w in words)
        doc["words"] = words
        rc = S.item_recovery(doc)
        tot["items"] += rc["items"]
        tot["both"] += rc["both"]
        assert sum(w["label"] == "B-TOTAL" for w in words) == 1
    assert tot["both"] / tot["items"] >= 0.75
