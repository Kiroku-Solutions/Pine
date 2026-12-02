"""Synth v2 tests: large product lexicon, vocab hold-out (train/dev disjoint), layouts, --hard, determinism."""
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import synth_receipts as sr  # noqa: E402

SCHEMA = {"id", "source", "locale", "lang", "image", "image_sha256", "width", "height", "noise", "words",
          "ground_truth", "fields_available", "line_items", "sub_total", "accounting", "layout", "ocr"}


def norm(name: str) -> str:
    return sr._strip_acc(name).upper()


def product_names(docs):
    return {norm(it["name"]) for d in docs for it in d["line_items"] if it["kind"] == "product"}


@pytest.mark.parametrize("lang", ["es", "en"])
def test_lexicon_size_per_language_and_split(lang):
    full, tr, dv = sr.lexicon(lang), sr.lexicon(lang, "train"), sr.lexicon(lang, "dev")
    assert len(full) >= 1500 and len(tr) >= 1500 and len(dv) >= 1500
    assert len(set(full)) == len(full)
    assert not set(tr) & set(dv)  # lexicon level hold-out
    assert set(tr) | set(dv) == set(full)
    print(f"\nlexicon {lang}: full={len(full)} train={len(tr)} dev={len(dv)}")


def test_printed_names_are_diverse_per_language():
    docs = [sr.generate(i, 11, 0.0) for i in range(4000)]
    for lang in ("es", "en"):
        names = product_names(d for d in docs if d["lang"] == lang)
        assert len(names) >= 1500, (lang, len(names))
        print(f"\ndistinct printed product names {lang}: {len(names)}")


def test_ecuador_products_and_sri_style_present():
    ec = [sr.generate(i, 2, 0.0) for i in range(400)]
    ec = [d for d in ec if d["locale"] == "EC"]
    blob = " ".join(norm(it["name"]) for d in ec for it in d["line_items"])
    assert any(k in blob for k in ("ENCEBOLLADO", "CHIFLES", "FRITADA", "HORNADO", "LOCRO", "GUATITA", "BOLON",
                                   "NARANJILLA", "PILSENER", "CAMOTE", "YUCA", "MOTE", "COLADA"))


def test_deterministic_incl_hard_and_vocab_split():
    for kw in (dict(), dict(hard=True), dict(vocab_split="dev"), dict(hard=True, vocab_split="train", split_seed=3)):
        a = [sr.generate(i, 5, 0.4, **kw) for i in range(25)]
        b = [sr.generate(i, 5, 0.4, **kw) for i in range(25)]
        assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True), kw
    assert json.dumps(sr.generate(3, 5, 0.4)) != json.dumps(sr.generate(3, 5, 0.4, vocab_split="dev"))
    assert set(sr.generate(0, 0, 0.3)) == SCHEMA == set(sr.generate(0, 0, 0.3, hard=True, vocab_split="dev"))


@pytest.mark.parametrize("kw", [dict(), dict(hard=True), dict(vocab_split="train"), dict(vocab_split="dev"),
                                dict(hard=True, vocab_split="dev")])
def test_reconciliation_closes_over_2000_docs(kw):
    n_disc = 0
    for i in range(2000):
        d = sr.generate(i, 21, 0.0 if i % 2 else 0.5, **kw)
        assert sr.reconciles(d), (kw, i, d["locale"], d["accounting"])
        n_disc += any(it["kind"] == "discount" for it in d["line_items"])
    assert n_disc > 0


def test_vocab_split_train_dev_names_disjoint_by_construction():
    tr_docs = [sr.generate(i, 31, 0.0, vocab_split="train", hard=bool(i % 2)) for i in range(2500)]
    dv_docs = [sr.generate(i, 32, 0.0, vocab_split="dev", hard=bool(i % 2)) for i in range(2500)]
    tr, dv = product_names(tr_docs), product_names(dv_docs)
    assert len(tr) > 1500 and len(dv) > 300
    assert not tr & dv, sorted(tr & dv)[:10]
    # stronger: head words are disjoint too, and every printed name carries a head of its own split
    for docs, split in ((tr_docs, "train"), (dv_docs, "dev")):
        for d in docs:
            for it in d["line_items"]:
                if it["kind"] != "product":
                    continue
                heads = {sr.head_split(w) for w in it["name"].split() if sr.head_split(w)}
                assert heads == {split}, (split, it["name"])
    # different split seeds give a different partition
    assert sr.lexicon("es", "dev", 0) != sr.lexicon("es", "dev", 1)


def test_dev_vocab_is_exactly_the_configured_fraction():
    m = sr._split_map(0)
    frac = sum(v == "dev" for v in m.values()) / len(m)
    assert abs(frac - sr.DEV_FRACTION) < 0.01


def test_two_row_items_still_present_and_wrapping_layouts():
    docs = [sr.generate(i, 4, 0.0, layouts="receipt") for i in range(600)]
    ec_two = [it for d in docs if d["locale"] == "EC" for it in d["line_items"] if it["n_rows"] == 2
              and it["unit_price"] and re.fullmatch(r"\d+\.\d{4}", it["unit_price"])]
    assert ec_two, "SRI 2-row items missing"
    wrapped = [it for d in docs if d["locale"] != "EC" for it in d["line_items"]
               if it["n_rows"] >= 2 and it["kind"] == "product"]
    assert wrapped, "long names never wrap onto a 2nd row outside SRI"
    d = next(d for d in docs for it in d["line_items"] if it["n_rows"] >= 2)
    it = next(it for it in d["line_items"] if it["n_rows"] >= 2)
    rows = {w["row"] for w in d["words"] if w.get("item_id") == d["line_items"].index(it)}
    assert rows == set(it["rows"])


def test_layout_variety_qty_position_unit_column_weight_discount_distractors():
    docs = [sr.generate(i, 6, 0.0, layouts="receipt") for i in range(800)]  # receipt-strip layout variety
    qty_after = unit_absent = weight = no_qty = 0
    for d in docs:
        by_item = {}
        for w in d["words"]:
            if w.get("item_id") is not None:
                by_item.setdefault(w["item_id"], []).append(w)
        for k, it in enumerate(d["line_items"]):
            if it["kind"] != "product" or it["n_rows"] != 1:
                if it["kind"] == "product" and it["qty"] and re.fullmatch(r"\d+\.\d{3}", it["qty"]):
                    weight += 1
                continue
            ws = by_item[k]
            if it["qty"] is None:
                no_qty += 1
            else:
                left = min(ws, key=lambda w: w["box"][0])
                qty_after += left["text"] != it["qty"]
            unit_absent += it["unit_price"] is None
    assert qty_after > 20 and unit_absent > 50 and weight > 5 and no_qty > 20, (qty_after, unit_absent, weight, no_qty)
    texts = " ".join(w["text"] for d in docs for w in d["words"])
    for marker in ("GRACIAS", "PUNTOS", "CAJERO", "TEL:", "SAVE", "THANK"):
        assert marker in texts, marker


def test_names_have_mixed_case_digits_percent_abbrev_and_codes():
    docs = [sr.generate(i, 8, 0.0) for i in range(1500)]
    names = [it["name"] for d in docs for it in d["line_items"] if it["kind"] == "product"]
    assert any(n != n.upper() for n in names)  # title/lower case
    assert any("%" in n for n in names)
    assert any(re.search(r"\d", n) for n in names)
    assert any(re.search(r"\b[A-Z]{3,5}\.", n) for n in names)  # CHOC. / INTEG.
    assert any(re.match(r"[A-Z]\d{2,4} ", n) for n in names)  # alnum SKU in the name
    eans = [w["text"] for d in docs for w in d["words"] if re.fullmatch(r"\d{12,13}", w["text"])]
    assert eans
    assert any(len(n.split()) == 1 for n in names) and any(len(n.split()) >= 3 for n in names)
    assert any(a != sr._strip_acc(a) for a in names), "accented names expected when accents are kept"


def test_hard_mode_is_harder_than_default():
    def stats(hard):
        docs = [sr.generate(i, 9, 0.2, hard=hard, layouts="receipt", ocr="off") for i in range(300)]  # receipt strip
        return (sum(len(d["words"]) for d in docs) / len(docs),
                sum(it["n_rows"] >= 2 for d in docs for it in d["line_items"]) / len(docs), docs[0]["noise"])
    (w0, r0, n0), (w1, r1, n1) = stats(False), stats(True)
    assert w1 > 1.3 * w0 and r1 > r0 and n1 > n0


def test_cli_flags_hard_and_vocab_split(tmp_path):
    for sp in ("train", "dev"):
        subprocess.run([sys.executable, str(ROOT / "scripts" / "synth_receipts.py"), "--n", "6", "--seed", "3",
                        "--out", str(tmp_path / sp), "--hard", "--vocab-split", sp, "--progress-every", "3"],
                       check=True, capture_output=True)
    fa = sorted((tmp_path / "train" / "labels").glob("*.json"))
    assert len(fa) == 6
    tr = [json.loads(f.read_text(encoding="utf-8")) for f in fa]
    dv = [json.loads(f.read_text(encoding="utf-8")) for f in sorted((tmp_path / "dev" / "labels").glob("*.json"))]
    assert not product_names(tr) & product_names(dv)
    assert tr[0] == sr.generate(0, 3, 0.3, hard=True, vocab_split="train")
