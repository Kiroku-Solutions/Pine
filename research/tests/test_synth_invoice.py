"""Invoice / table layout family + OCR-style rendering of scripts/synth_receipts.py (numpy only, no torch).

Covers: determinism, legacy (receipt, ocr off) output unchanged, accounting closure by construction (also with OCR dropout:
the GT stays the complete page), phrase boxes / dropout / truncation, layout features (aspect, table headers EN/ES,
totals block, currency + number formats, FACTURA/RUC), vocabulary hold-out for invoice item names, the --layouts CLI, the
oracle path (derive_targets -> decode_doc) on invoices, and a replica of the real phone-photographed invoice whose OCR
words came in as phrase boxes with ~30% of the tokens missing (the failure that motivated this family)."""
import hashlib
import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import eval_fields as ev  # noqa: E402
import synth_receipts as sr  # noqa: E402

# phase2/features.py loaded under its own name: research/phase1/features.py has the same module name (pytest runs both)
_spec = importlib.util.spec_from_file_location("p2_features", ROOT / "phase2" / "features.py")
ft = importlib.util.module_from_spec(_spec)
sys.modules["p2_features"] = ft
_spec.loader.exec_module(ft)

# sha256 of json.dumps(doc minus layout/ocr, sort_keys) over docs 0..19 of the PRE-invoice generator
# (git HEAD 145cb17, seed 5, noise 0.4): layouts='receipt', ocr='off' must keep reproducing it.
LEGACY = "99250e6057a868d8dfc8451a64aa2488"


def oracle(docs):
    t = ft.Tok(None)
    preds = {}
    for d in docs:
        f = ft.doc_features(d, t)
        n = f["n"]
        if n == 0:
            preds[d["id"]] = {"id": d["id"], "line_items": []}
            continue
        link = np.where(f["link_y"] >= 0, f["link_y"], np.arange(n))
        preds[d["id"]] = ft.decode_doc(f, f["node_y"], np.ones(n), link)
    return ev.evaluate_extended(docs, preds)


def inv_docs(n, seed=7, **kw):
    return [sr.generate(i, seed, layouts="invoice", **kw) for i in range(n)]


# ---------------------------------------------------------------- determinism / legacy
def test_deterministic_for_every_layout_and_ocr_mode():
    for kw in (dict(), dict(layouts="invoice"), dict(layouts="invoice", ocr="on"), dict(layouts="receipt", ocr="on", hard=True),
               dict(layouts="invoice", ocr="nodrop", vocab_split="dev")):
        a = [sr.generate(i, 5, 0.4, **kw) for i in range(20)]
        b = [sr.generate(i, 5, 0.4, **kw) for i in range(20)]
        assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True), kw
    # doc i never depends on --n / on the other docs
    assert sr.generate(7, 3, 0.3, layouts="invoice") == [sr.generate(i, 3, 0.3, layouts="invoice") for i in range(10)][7]


def test_legacy_receipt_output_without_ocr_style_is_unchanged():
    docs = [sr.generate(i, 5, 0.4, layouts="receipt", ocr="off") for i in range(20)]
    for d in docs:
        assert d["layout"] == "receipt" and d["ocr"] == {"on": False, "ocr_recall_ceiling": 1.0}
    blob = json.dumps([{k: v for k, v in d.items() if k not in ("layout", "ocr")} for d in docs], sort_keys=True)
    assert hashlib.md5(blob.encode()).hexdigest() == LEGACY


def test_mixed_share_and_layout_values():
    docs = [sr.generate(i, 3, 0.3) for i in range(1500)]
    share = sum(d["layout"] == "invoice" for d in docs) / len(docs)
    assert abs(share - sr.INVOICE_SHARE) < 0.04, share
    rec = sum(d["layout"] == "receipt" for d in docs) / len(docs)
    assert rec > 0.5 and abs(share - 0.45) < 0.04, (rec, share)  # thermal receipts keep >= half of the default mix
    assert {d["layout"] for d in docs} == {"receipt", "invoice"}
    assert all(d["layout"] == "invoice" for d in inv_docs(50))
    with pytest.raises(ValueError):
        sr.generate(0, layouts="nope")
    with pytest.raises(ValueError):
        sr.generate(0, ocr="nope")


# ---------------------------------------------------------------- accounting / GT stay complete
@pytest.mark.parametrize("kw", [dict(), dict(hard=True), dict(ocr="on"), dict(vocab_split="dev", ocr="on")])
def test_invoice_accounting_closes_by_construction(kw):
    for i in range(1500):
        d = sr.generate(i, 21, 0.0 if i % 3 == 0 else 0.5, layouts="invoice", **kw)
        assert sr.reconciles(d), (kw, i, d["locale"], d["accounting"])
        assert d["accounting"]["tax_included"] is False and "delivery" in d["accounting"]


def test_gt_is_the_complete_page_even_when_ocr_dropped_words():
    docs = inv_docs(400, noise=0.3, ocr="on")
    dropped = [d for d in docs if d["ocr"]["n_dropped"] > 0]
    assert len(dropped) > 300
    lost_total = [d for d in docs if not any(w["label"].endswith("TOTAL") for w in d["words"])]
    assert lost_total, "documents whose TOTAL box was dropped must exist"
    for d in lost_total:  # still valid: GT total present, no total label, accounting closed
        assert d["ground_truth"]["TOTAL"] and "TOTAL" in d["fields_available"] and sr.reconciles(d)
        f = ft.doc_features(d, ft.Tok(None))
        assert ft.L2I["TOTAL"] not in f["node_y"].tolist()
    for d in docs:
        assert 0.0 <= d["ocr"]["ocr_recall_ceiling"] <= 1.0
        assert d["ocr"]["n_items"] == len(d["line_items"])
    # nodrop keeps every box: ceiling 1.0 for every doc
    assert all(d["ocr"]["ocr_recall_ceiling"] == 1.0 for d in inv_docs(100, noise=0.3, ocr="nodrop"))
    c = sr.ocr_recall_ceiling(docs)
    assert 0.2 < c < 0.9, c  # recall 60-95% on every box -> clearly below 1


def test_ocr_ceiling_bounds_what_the_oracle_can_recover():
    docs = inv_docs(300, noise=0.3, ocr="on")
    li = oracle(docs)["line_item_f1"]
    recall = li["tp"] / (li["tp"] + li["fn"])
    assert abs(recall - sr.ocr_recall_ceiling(docs)) < 0.08, (recall, sr.ocr_recall_ceiling(docs))


# ---------------------------------------------------------------- OCR-style features
def test_phrase_boxes_truncation_merge_and_no_mixed_role_boxes():
    docs = inv_docs(300, noise=0.3, ocr="on") + [sr.generate(i, 9, 0.3, layouts="receipt", ocr="on") for i in range(300)]
    multi = [w for d in docs for w in d["words"] if " " in w["text"]]
    assert len(multi) > 1000
    for d in docs:
        for w in d["words"]:
            if " " in w["text"]:
                # a box that mixes roles is never produced: labelled fields and amounts stay single boxes
                assert w["label"] in ("O", "B-MERCHANT"), w
                assert w.get("role", "O") == "O", w
                assert not re.fullmatch(r"[^\d\s]{0,3}-?\d[\d.,]*[.,]\d{2,4}", w["text"]), w
    assert sum(d["ocr"]["n_truncated"] for d in docs) > 20
    assert any(d["ocr"]["n_merged"] > 30 for d in docs)
    heads = " ".join(w["text"] for d in docs for w in d["words"] if w["row"] < 12)
    assert re.search(r"\b(AMO|DES|Descr|Quant|Unit|PRI|Sub|Tax)\b", heads)  # truncated header words exist
    # photo geometry: boxes are not all the same height any more and stay in the positive quadrant
    assert all(min(w["box"][0] for w in d["words"]) >= 0 and min(w["box"][1] for w in d["words"]) >= 0 for d in docs)


def test_merchant_phrase_keeps_merchant_label_and_gt_text():
    for d in inv_docs(200, noise=0.0, ocr="nodrop"):
        m = [w for w in d["words"] if w["label"].endswith("MERCHANT")]
        assert m and m[0]["label"] == "B-MERCHANT"
        assert " ".join(w["text"] for w in m) == d["ground_truth"]["MERCHANT"]


# ---------------------------------------------------------------- layout features
def test_invoice_layout_domain_coverage():
    docs = inv_docs(1200, noise=0.0)
    asp = [d["width"] / d["height"] for d in docs]
    assert sum(0.7 <= a <= 1.4 for a in asp) / len(asp) > 0.9 and min(asp) < 0.9 and max(asp) > 1.15
    texts = " ".join(w["text"] for d in docs for w in d["words"])
    for tok in ("INVOICE", "FACTURA", "Bill", "Facturar", "Ship", "Invoice", "QTY", "CANT.", "DESCRIPTION", "DESCRIPCIÓN",
                "UNIT", "P.", "AMOUNT", "IMPORTE", "VALOR", "Subtotal", "Sales", "IVA", "VAT", "Discount", "Shipping",
                "TOTAL", "Balance", "Due", "Vencimiento", "Terms", "Signature", "Firma", "RUC:", "P.O.#"):
        assert tok in texts, tok
    # columns appear in several orders and the qty column is optional
    orders = set()
    for d in docs[:300]:
        hdr = [w["text"] for w in sorted((w for w in d["words"] if w["row"] == d["line_items"][0]["rows"][0] - 1), key=lambda w: w["box"][0])]
        orders.add(tuple(re.sub(r"[^A-Za-z]", "", h)[:2].upper() for h in hdr))
    assert len(orders) > 15
    assert any(it["qty"] is None for d in docs for it in d["line_items"])
    assert any(it["unit_price"] is None for d in docs for it in d["line_items"])
    # money formats 1,234.56 / 1.234,56 / 1234.56 and currency symbols $ € none
    tot = [d["ground_truth"]["TOTAL"] for d in docs]
    assert any(re.search(r"\d,\d{3}\.\d{2}$", t) for t in tot) and any(re.search(r"\d\.\d{3},\d{2}$", t) for t in tot)
    assert any(re.fullmatch(r"\d{4,}\.\d{2}", t) for t in tot) and any(re.fullmatch(r"\d{1,3}\.\d{2}", t) for t in tot)
    assert any(t.startswith("$") for t in tot) and any(t.startswith("€") for t in tot) and any(t[0].isdigit() for t in tot)
    assert any(w["text"] in ("$", "€") and w.get("role") == "CURRENCY" for d in docs for w in d["words"])
    # Ecuador FACTURA with RUC lines and the SRI-style totals block (explicit TAX_BASE roles)
    ec = [d for d in docs if d["locale"] == "EC" and any(w["text"] == "AUTORIZACIÓN" for w in d["words"])]
    assert ec and any(w.get("role") == "TAX_BASE" for d in ec for w in d["words"])
    assert any(w["text"].startswith("RUC") for d in ec for w in d["words"])
    assert {d["lang"] for d in docs} == {"en", "es"}


def test_invoice_roles_reach_the_targets():
    d = next(d for d in inv_docs(200, noise=0.0) if d["accounting"]["delivery"] != "0" and d["accounting"]["discount"] != "0"
             and "AUTORIZACIÓN" not in " ".join(w["text"] for w in d["words"]))
    f = ft.doc_features(d, ft.Tok(None))
    present = {ft.NODE_LABELS[i] for i in f["node_y"].tolist()}
    assert {"MERCHANT", "DATE", "TOTAL", "TAX", "SUBTOTAL", "DISCOUNT", "DELIVERY", "ITEM_DESC", "ITEM_TOTAL"} <= present, present
    # the Due Date value is NOT the DATE: it stays O (only the invoice date carries the label)
    dates = [w["text"] for w in d["words"] if w["label"].endswith("DATE")]
    assert len(dates) == 1


# ---------------------------------------------------------------- vocabulary hold-out
def test_invoice_item_vocab_split_is_disjoint():
    tr = inv_docs(800, seed=31, vocab_split="train", noise=0.0)
    dv = inv_docs(800, seed=32, vocab_split="dev", noise=0.0)
    names = lambda docs: {sr._strip_acc(it["name"]).upper() for d in docs for it in d["line_items"]}  # noqa: E731
    a, b = names(tr), names(dv)
    assert len(a) > 800 and len(b) > 400 and not a & b
    for docs, split in ((tr, "train"), (dv, "dev")):
        for d in docs:
            for it in d["line_items"]:
                assert {sr.head_split(w) for w in it["name"].split() if sr.head_split(w)} == {split}, it["name"]


# ---------------------------------------------------------------- oracle path
def test_oracle_recovers_invoice_line_items():
    clean = oracle(inv_docs(300, noise=0.0))
    assert clean["line_item_f1"]["f1"] >= 0.95, clean["line_item_f1"]
    nodrop = oracle(inv_docs(300, noise=0.3, ocr="nodrop"))  # phrase boxes, truncation, merges, photo geometry, char noise
    assert nodrop["line_item_f1"]["f1"] >= 0.95, nodrop["line_item_f1"]
    # both families stay decodable through the oracle path (no dropout): neither is traded for the other
    rec = oracle([sr.generate(i, 7, 0.0, layouts="receipt") for i in range(300)])
    assert rec["line_item_f1"]["f1"] >= 0.95, rec["line_item_f1"]
    rec_nd = oracle([sr.generate(i, 7, 0.3, layouts="receipt", ocr="nodrop") for i in range(300)])
    assert rec_nd["line_item_f1"]["f1"] >= 0.95, rec_nd["line_item_f1"]
    mix = oracle([sr.generate(i, 8, 0.0) for i in range(400)])
    assert mix["line_item_f1"]["f1"] >= 0.95, mix["line_item_f1"]


def test_cli_layouts_flag(tmp_path):
    for mode in ("receipt", "invoice", "mixed", "receipt,invoice"):
        out = tmp_path / mode.replace(",", "_")
        subprocess.run([sys.executable, str(ROOT / "scripts" / "synth_receipts.py"), "--n", "40", "--seed", "3", "--out", str(out),
                        "--layouts", mode, "--progress-every", "0"], check=True, capture_output=True)
        docs = [json.loads(f.read_text(encoding="utf-8")) for f in sorted((out / "labels").glob("*.json"))]
        kinds = {d["layout"] for d in docs}
        assert kinds == ({"receipt"} if mode == "receipt" else {"invoice"} if mode == "invoice" else {"receipt", "invoice"}), mode
        assert docs[0] == json.loads(json.dumps(sr.generate(0, 3, 0.3, layouts=mode if mode in ("receipt", "invoice") else "mixed"),
                                                ensure_ascii=False))
    bad = subprocess.run([sys.executable, str(ROOT / "scripts" / "synth_receipts.py"), "--n", "1", "--out", str(tmp_path / "x"),
                          "--layouts", "bogus"], capture_output=True)
    assert bad.returncode != 0


# ---------------------------------------------------------------- the real device failure: replica
OCR_ORDER = ["East Repair Inc.", "New York, NY 12210", "1912 Harvest Lane", "John Smith", "Bill To", "Ship To", "Invoice Date",
             "Invoice #", "Due Date", "P.O.#", "QTY", "2", "1", "New set of pedal arms", "Front and rear brake cables",
             "DESCRIPTION", "UNIT PRICE", "100.00", "AMO", "3", "Labor 3hrs", "15.00", "5.00", "Subtotal", "Sales Tax 6.25%",
             "TOTAL"]


def replica_page():
    """(all_tokens, ocr_tokens) of the real A4 invoice: header, Bill/Ship/meta blocks, QTY|DESCRIPTION|UNIT PRICE|AMOUNT table
    (1 Front and rear brake cables 100.00 100.00 / 2 New set of pedal arms 15.00 30.00 / 3 Labor 3hrs 5.00 15.00) and the
    right-aligned Subtotal 145.00 / Sales Tax 6.25% 9.06 / TOTAL $154.06 block. Positions: 1000 x 1300 px page, 12 px per
    character. `ocr=<n>` marks the tokens the phone OCR returned (its position in the real word list); everything else
    (30.00, the second 100.00, 15.00 of item 2, 145.00, 9.06, $154.06, dates, invoice no., title) was missing."""
    T = []

    def t(text, x, y, label="O", item=None, role=None, right=False, ocr=None, ocr_text=None):
        w = 12 * len(text)
        T.append(dict(text=text, x0=x - w if right else x, y=y, w=w, label=label, item=item, role=role, ocr=ocr,
                      ocr_text=ocr_text))

    o = OCR_ORDER.index
    t("East Repair Inc.", 60, 60, "B-MERCHANT", ocr=o("East Repair Inc."))
    t("1912 Harvest Lane", 60, 95, ocr=o("1912 Harvest Lane"))
    t("New York, NY 12210", 60, 130, ocr=o("New York, NY 12210"))
    t("INVOICE", 940, 60, right=True)
    t("Bill To", 60, 220, ocr=o("Bill To")); t("John Smith", 60, 255, ocr=o("John Smith")); t("Ship To", 340, 220, ocr=o("Ship To"))
    t("Invoice #", 620, 220, ocr=o("Invoice #")); t("US-001", 940, 220, right=True)
    t("Invoice Date", 620, 255, ocr=o("Invoice Date")); t("11/02/2019", 940, 255, "B-DATE", right=True)
    t("P.O.#", 620, 290, ocr=o("P.O.#")); t("2312/2019", 940, 290, right=True)
    t("Due Date", 620, 325, ocr=o("Due Date")); t("26/02/2019", 940, 325, right=True)
    t("QTY", 60, 420, ocr=o("QTY")); t("DESCRIPTION", 160, 420, ocr=o("DESCRIPTION"))
    t("UNIT PRICE", 700, 420, right=True, ocr=o("UNIT PRICE")); t("AMOUNT", 940, 420, right=True, ocr=o("AMO"), ocr_text="AMO")
    # (qty, name, unit, amount) per item and which of the boxes the OCR returned
    rows = [("1", "Front and rear brake cables", "100.00", "100.00"), ("2", "New set of pedal arms", "15.00", "30.00"),
            ("3", "Labor 3hrs", "5.00", "15.00")]
    got = {0: dict(q=o("1"), n=o("Front and rear brake cables"), a=o("100.00")),
           1: dict(q=o("2"), n=o("New set of pedal arms")),
           2: dict(q=o("3"), n=o("Labor 3hrs"), u=o("5.00"), a=o("15.00"))}
    for k, (q, n, u, a) in enumerate(rows):
        y, g = 470 + 40 * k, got[k]
        t(q, 60, y, item=k, ocr=g.get("q")); t(n, 160, y, item=k, ocr=g.get("n"))
        t(u, 700, y, item=k, right=True, ocr=g.get("u")); t(a, 940, y, item=k, right=True, ocr=g.get("a"))
    t("Subtotal", 620, 640, ocr=o("Subtotal")); t("145.00", 940, 640, role="SUBTOTAL", right=True)
    t("Sales Tax 6.25%", 620, 680, ocr=o("Sales Tax 6.25%")); t("9.06", 940, 680, "B-TAX", right=True)
    t("TOTAL", 620, 720, ocr=o("TOTAL")); t("$154.06", 940, 720, "B-TOTAL", right=True)
    seen = sorted((k for k in T if k["ocr"] is not None), key=lambda k: k["ocr"])
    seen = [dict(k, text=k["ocr_text"] or k["text"], w=12 * len(k["ocr_text"] or k["text"])) for k in seen]
    return T, seen


def as_doc(tokens, items):
    words = []
    for t in tokens:
        w = {"text": t["text"], "label": t["label"], "box": [t["x0"], t["y"], t["x0"] + t["w"], t["y"] + 26],
             "row": t["y"] // 20}
        if t["item"] is not None:
            w["item_id"] = t["item"]
        if t["role"] is not None:
            w["role"] = t["role"]
        elif t["label"] == "O" and t["item"] is None:
            w["role"] = "O"
        words.append(w)
    return {"id": "replica", "source": "synth", "words": words, "line_items": items,
            "ground_truth": {"MERCHANT": "East Repair Inc.", "DATE": "2019-02-11", "TOTAL": "$154.06", "TAX": "9.06"},
            "width": 1000, "height": 1300}


def test_real_invoice_replica_oracle_recovers_the_items_when_words_are_present():
    full, ocr_words = replica_page()
    items = [{"name": n, "qty": q, "unit_price": u, "price": a, "kind": "product", "rows": [k], "n_rows": 1, "price_num": a}
             for k, (q, n, u, a) in enumerate([("1", "Front and rear brake cables", "100.00", "100.00"),
                                                ("2", "New set of pedal arms", "15.00", "30.00"), ("3", "Labor 3hrs", "5.00", "15.00")])]
    # (a) every word of the page present (phrase boxes): oracle path derive_targets -> decode_doc gets all 3 items
    d = as_doc(full, items)
    x = oracle([d])
    assert x["line_item_f1"]["tp"] == 3 and x["line_item_f1"]["f1"] == 1.0, x["line_item_f1"]
    f = ft.doc_features(d, ft.Tok(None))
    pred = ft.decode_doc(f, f["node_y"], np.ones(f["n"]), np.where(f["link_y"] >= 0, f["link_y"], np.arange(f["n"])))
    assert pred["total"] == "$154.06" and pred["tax"] == "9.06" and pred["merchant"] == "East Repair Inc."
    assert pred["subtotal"] == "145.00"
    labels = {ft.NODE_LABELS[i] for i in f["node_y"]}
    assert {"ITEM_DESC", "ITEM_QTY", "ITEM_UNIT_PRICE", "ITEM_TOTAL", "TOTAL", "TAX", "SUBTOTAL", "MERCHANT", "DATE"} <= labels
    # (b) the words the device OCR really returned: the oracle recovers exactly the items whose price+qty+name boxes exist
    texts = [w["text"] for w in as_doc(ocr_words, items)["words"]]
    assert texts == OCR_ORDER  # exactly the real device word list, in the real order
    assert "30.00" not in texts and "145.00" not in texts and "$154.06" not in texts
    d2 = as_doc(ocr_words, items)
    x2 = oracle([d2])["line_item_f1"]
    assert (x2["tp"], x2["fp"], x2["fn"]) == (2, 0, 1), x2  # items 1 and 3; item 2 has no price box (ceiling 2/3)
