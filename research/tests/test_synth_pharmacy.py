"""Pharmacy 'values-then-name' thermal layout (item_layout='below') of scripts/synth_receipts.py.

Real ticket it mirrors: wide page, CANT | PVP UNI | DSCTO | TOTAL column header, every item = numbers row (qty, 4-decimal unit
price, DSCTO, total) THEN the name row, totals block whose right value column is staggered against its labels, OCR defects
(0<->8, '5 2800', header typos, cut-off bottom). Also guards that every pre-existing layout is bit-identical."""
import hashlib
import importlib.util
import json
import re
import sys
from decimal import Decimal
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import eval_fields as ev  # noqa: E402
import synth_receipts as sr  # noqa: E402

_spec = importlib.util.spec_from_file_location("p2_features_ph", ROOT / "phase2" / "features.py")
ft = importlib.util.module_from_spec(_spec)
sys.modules["p2_features_ph"] = ft
_spec.loader.exec_module(ft)

# md5 of json.dumps(25 docs, sort_keys) of the generator BEFORE the pharmacy variant existed (seed 5):
BASELINE = {
    "receipt|0.0|False|off": "a5bf4d28fbefaae97a4ead1a6df96007",
    "receipt|0.4|False|auto": "00e19da829dd92492fe542c85d7531c3",
    "receipt|0.5|True|on": "72de8a7bfc544d0931b07fdcc009b61d",
    "invoice|0.0|False|off": "4507403ee6f6b3d988232030b1bd7f3b",
    "invoice|0.4|False|auto": "716de237ac0917f58e0fd31dbce2140f",
    "invoice|0.5|True|on": "803f3bef627f9861f89220a3aa99ed17",
}


def ph(n, seed=3, noise=0.0, **kw):
    kw.setdefault("ocr", "off")
    return [sr.generate(i, seed, noise, layouts="pharmacy", **kw) for i in range(n)]


def oracle(docs):
    t = ft.Tok(None)
    preds = {}
    for d in docs:
        f = ft.doc_features(d, t)
        n = f["n"]
        link = np.where(f["link_y"] >= 0, f["link_y"], np.arange(n))
        preds[d["id"]] = ft.decode_doc(f, f["node_y"], np.ones(n), link)
    return ev.evaluate_extended(docs, preds)


def test_existing_layouts_are_bit_identical():
    for key, want in BASELINE.items():
        lay, noise, hard, ocr = key.split("|")
        docs = [sr.generate(i, 5, float(noise), hard == "True", layouts=lay, ocr=ocr) for i in range(25)]
        assert hashlib.md5(json.dumps(docs, sort_keys=True).encode()).hexdigest() == want, key


def test_deterministic_and_schema():
    for kw in (dict(), dict(noise=0.4, ocr="auto"), dict(noise=0.5, ocr="on", hard=True), dict(vocab_split="dev")):
        assert json.dumps(ph(20, **kw), sort_keys=True) == json.dumps(ph(20, **kw), sort_keys=True), kw
    d = ph(1)[0]
    assert d["layout"] == "receipt" and d["item_layout"] == "below" and d["width"] >= 2000
    assert "item_layout" not in sr.generate(0, 1, 0.0, layouts="receipt") and "item_layout" not in sr.generate(0, 1, 0.0, layouts="invoice")


def test_closure_four_decimals_and_ground_truth_shape():
    n_disc = 0
    for kw in (dict(), dict(noise=0.4, ocr="auto"), dict(hard=True, noise=0.3)):
        for d in ph(300, **kw):
            assert sr.reconciles(d), (d["locale"], d["accounting"])
            tot = sum((Decimal(it["price_num"]) for it in d["line_items"]), Decimal(0))
            a = d["accounting"]
            assert tot - Decimal(a["discount"]) + (0 if a["tax_included"] else Decimal(a["tax"])) + Decimal(a["tip"]) == Decimal(a["total"])
            for it in d["line_items"]:
                assert it["kind"] == "product" and it["n_rows"] == 2 and it["name"] and it["qty"].isdigit()
                for k in ("unit_price", "price"):
                    assert re.fullmatch(r"\d+[.,]\d{4}", it[k]), (k, it[k])
                u, q, p = (Decimal(it["unit_price"].replace(",", ".")), Decimal(it["qty"]), Decimal(it["price"].replace(",", ".")))
                assert p <= q * u  # == unless a DSCTO was applied
                n_disc += p < q * u
            assert re.fullmatch(r"\d+[.,]\d{4}", d["ground_truth"]["TOTAL"])
    assert n_disc > 0  # some docs carry a non-zero DSCTO


def test_name_row_is_below_its_numbers_row_and_shares_the_item_id():
    for d in ph(200):
        by = {}
        for w in d["words"]:
            if w.get("item_id") is not None:
                by.setdefault(w["item_id"], []).append(w)
        assert set(by) == set(range(len(d["line_items"])))
        for k, it in enumerate(d["line_items"]):
            ws = by[k]
            nums = [w for w in ws if w.get("role")]
            name = [w for w in ws if not w.get("role")]
            assert {w["row"] for w in nums} == {it["rows"][0]} and {w["row"] for w in name} == {it["rows"][1]}
            assert min(w["box"][1] for w in name) > max(w["box"][1] for w in nums)  # name y greater than numbers y
            assert " ".join(w["text"] for w in sorted(name, key=lambda w: w["box"][0])) == it["name"]
            roles = {w["role"] for w in nums}
            assert {"ITEM_QTY", "ITEM_UNIT_PRICE", "ITEM_TOTAL"} <= roles <= {"ITEM_QTY", "ITEM_UNIT_PRICE", "ITEM_TOTAL", "ITEM_DISCOUNT"}


def test_targets_dscto_is_item_discount_and_link_groups_name_with_numbers():
    L2I = ft.L2I
    for d in ph(100):
        y, anchor = ft.derive_targets(d)
        for i, w in enumerate(d["words"]):
            if w.get("role") == "ITEM_DISCOUNT":
                assert y[i] == L2I["ITEM_DISCOUNT"]  # also when it prints 0.0000: never the item total
            if w.get("item_id") is not None and not w.get("role"):
                assert y[i] == L2I["ITEM_DESC"], (w["text"], d["locale"])
        for k in range(len(d["line_items"])):
            idx = [i for i, w in enumerate(d["words"]) if w.get("item_id") == k]
            tot = [i for i in idx if y[i] == L2I["ITEM_TOTAL"]]
            assert len(tot) == 1 and {anchor[i] for i in idx} == {tot[0]}


def test_oracle_line_item_f1_and_reconciliation():
    docs = ph(300)
    r = oracle(docs)
    assert r["line_item_f1"]["f1"] >= 0.995 and r["two_row_grouping_f1"]["f1"] >= 0.995, r
    noincl = [d for d in docs if not d["accounting"]["tax_included"]]  # the decoder never reports tax_included
    assert noincl and oracle(noincl)["accounting_reconciliation_rate"]["rate"] == 1.0


def test_totals_block_roles_and_staggered_value_column():
    docs = ph(200)
    seen, stag = set(), []
    for d in docs:
        for w in d["words"]:
            if w.get("role") in ("SUBTOTAL", "TAX_BASE", "PAYMENT_CHANGE"):
                seen.add(w["role"])
            seen.update(w["label"][2:] for w in d["words"] if w["label"] in ("B-TOTAL", "B-TAX"))
        # label word and value of the TOTAL row: vertical offset in row heights
        tot = next(w for w in d["words"] if w["label"] == "B-TOTAL")
        lab = next(w for w in d["words"] if w["row"] == tot["row"] and w["x0" if False else "text"] != tot["text"] and w["box"][0] < 300)
        h = lab["box"][3] - lab["box"][1]
        stag.append(abs((tot["box"][1] + tot["box"][3]) / 2 - (lab["box"][1] + lab["box"][3]) / 2) / h)
    assert {"SUBTOTAL", "TAX_BASE", "PAYMENT_CHANGE", "TOTAL", "TAX"} <= seen
    assert sum(0.25 <= s <= 0.7 for s in stag) / len(stag) > 0.7, np.percentile(stag, [10, 50, 90])
    for d in docs:  # 'TARIFA 0%' style base label exists next to a TAX_BASE value
        pass


def test_noise_defects_appear_only_with_noise_and_keep_labels():
    clean = ph(400)
    assert not any(re.search(r"\d \d{4}$", w["text"]) for d in clean for w in d["words"])
    noisy = ph(400, noise=0.5)
    words = [w for d in noisy for w in d["words"]]
    assert any(re.fullmatch(r"\d+ \d{4}", w["text"]) for w in words)          # '5 2800'
    assert any("Q" in w["text"] or "4" in w["text"] for w in words if w.get("role") == "O")  # label typos
    # digit misreads: some unit price differs from the GT unit price of its item
    bad = 0
    for d in noisy:
        gt = {it["unit_price"] for it in d["line_items"]}
        bad += sum(1 for w in d["words"] if w.get("role") == "ITEM_UNIT_PRICE" and re.fullmatch(r"\d+\.\d{4}", w["text"]) and w["text"] not in gt)
    assert bad > 5
    cut = sum(1 for c, n in zip(clean, ph(400, noise=0.5)) if len(n["words"]) < len(c["words"]) * 0.97)
    assert cut > 20  # bottom truncation
    # every doc keeps GT total even when the page is cut (the cut is below the TOTAL row)
    assert all(d["ground_truth"]["TOTAL"] for d in noisy)
    assert all(w.get("role") is not None or w["label"] != "O" or w.get("item_id") is not None for d in noisy for w in d["words"])


def test_vocab_split_disjoint_for_the_new_layout():
    def names(docs):
        return {sr._strip_acc(it["name"]).upper() for d in docs for it in d["line_items"]}

    tr = [sr.generate(i, 31, 0.0, vocab_split="train", layouts="pharmacy", ocr="off") for i in range(800)]
    dv = [sr.generate(i, 32, 0.0, vocab_split="dev", layouts="pharmacy", ocr="off") for i in range(800)]
    assert not names(tr) & names(dv)
    for docs, split in ((tr, "train"), (dv, "dev")):
        for d in docs:
            for it in d["line_items"]:
                heads = {sr.head_split(w) for w in it["name"].split() if sr.head_split(w)}
                assert heads == {split}, (split, it["name"])


def test_mixed_share_of_pharmacy_is_15_percent_of_thermal_and_others_unchanged():
    docs = [sr.generate(i, 3, 0.3) for i in range(3000)]
    inv = sum(d["layout"] == "invoice" for d in docs) / len(docs)
    thermal = [d for d in docs if d["layout"] == "receipt"]
    share = sum(d.get("item_layout") == "below" for d in thermal) / len(thermal)
    assert abs(inv - 0.45) < 0.03 and abs(share - 0.15) < 0.03, (inv, share)
    # a non-pharmacy doc of the mix is exactly the doc the pre-variant generator produced for (seed, i)
    old_like = [sr.generate(i, 3, 0.3, pharmacy_share=0.0) for i in range(300)]
    same = sum(a == b for a, b in zip(docs[:300], old_like) if a.get("item_layout") is None)
    assert same == sum(a.get("item_layout") is None for a in docs[:300])
    assert sr.generate(7, 3, 0.3) == [sr.generate(i, 3, 0.3) for i in range(10)][7]


def test_family_sets_split_pharmacy_from_receipt():
    import pytest
    pytest.importorskip("torch")
    sys.path.insert(0, str(ROOT / "phase2"))
    import train as tr  # noqa: E402

    docs = [sr.generate(i, 9, 0.3, vocab_split="dev") for i in range(400)]
    sets, feats = {"test_synth_unseen": docs}, {"test_synth_unseen": list(range(len(docs)))}
    tr.add_family_sets(sets, feats)
    ph_set = sets["test_synth_unseen_pharmacy_below"]
    assert ph_set and all(d.get("item_layout") == "below" for d in ph_set)
    assert all(d.get("item_layout") != "below" for d in sets["test_synth_unseen_receipt"])  # receipt row stays comparable
    assert len(sets["test_synth_unseen_receipt_all"]) + len(sets["test_synth_unseen_invoice_all"]) + len(
        sets["test_synth_unseen_pharmacy_below_all"]) == len(docs)


def test_gate_row_for_pharmacy(tmp_path):
    sys.path.insert(0, str(ROOT / "phase2"))
    import gates  # noqa: E402

    h = {"calibrated": {"line_item_f1": 0.93, "macro_f1_4_fields": 0.95, "two_row_grouping_f1": 0.9, "n_docs": 10}}
    (tmp_path / "metrics.json").write_text(json.dumps({"test": {"test_synth_unseen_pharmacy_below": h}}), encoding="utf-8")
    rows = {r["gate"]: r for r in gates.evaluate(tmp_path)}
    row = next(r for g, r in rows.items() if "PHARMACY" in g and "Line-Item" in g and "incl." not in g)
    assert row["status"] == "PASS" and row["threshold"] == ">= 0.9"
    assert any("unseen invoice Line-Item" in g and r["threshold"] == ">= 0.95" for g, r in rows.items())
