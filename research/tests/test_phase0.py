"""Phase 0 tests: synth generator, noise injector, extended metrics, CORD menu extraction, real-split guard."""
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import convert_cord as cc  # noqa: E402
import eval_fields as ev  # noqa: E402
import synth_receipts as sr  # noqa: E402
from common import norm_amount  # noqa: E402


# ---------------- generator
def test_generator_deterministic_and_independent_of_n():
    a = [sr.generate(i, seed=7, noise=0.5) for i in range(20)]
    b = [sr.generate(i, seed=7, noise=0.5) for i in range(20)]
    assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)
    assert json.dumps(sr.generate(3, 8, 0.5)) != json.dumps(a[3])  # seed matters


def test_cli_writes_same_files_for_same_seed(tmp_path):
    for d in ("a", "b"):
        subprocess.run([sys.executable, str(ROOT / "scripts" / "synth_receipts.py"), "--n", "5", "--seed", "3",
                        "--out", str(tmp_path / d), "--noise", "0.4"], check=True, capture_output=True)
    fa = sorted((tmp_path / "a" / "labels").glob("*.json"))
    fb = sorted((tmp_path / "b" / "labels").glob("*.json"))
    assert len(fa) == 5 and [f.read_bytes() for f in fa] == [f.read_bytes() for f in fb]


def test_reconciliation_closes_by_construction_all_locales():
    seen, n_2row = set(), 0
    for i in range(600):
        d = sr.generate(i, seed=1, noise=0.0)
        assert sr.reconciles(d), (d["locale"], d["accounting"])
        assert abs(norm_amount(d["ground_truth"]["TOTAL"]) - float(d["accounting"]["total"])) < 0.005
        seen.add(d["locale"])
        n_2row += any(it["n_rows"] == 2 for it in d["line_items"])
    assert seen == set(sr.LOCALES)
    assert n_2row > 0


def test_ecuador_sri_two_row_four_decimals():
    for i in range(200):
        d = sr.generate(i, 5, 0.0, layouts="receipt")
        if d["locale"] == "EC" and any(it["n_rows"] == 2 for it in d["line_items"]):
            it = d["line_items"][0]
            assert it["n_rows"] == 2 and re.fullmatch(r"\d+\.\d{4}", it["unit_price"])
            rows = {w["row"] for w in d["words"] if w.get("item_id") == 0}
            assert rows == set(it["rows"])
            return
    pytest.fail("no EC two-row doc found")


def test_clean_labels_match_ground_truth():
    d = sr.generate(0, 2, 0.0)
    lab = {k: " ".join(w["text"] for w in d["words"] if w["label"].endswith(k))
           for k in ("MERCHANT", "DATE", "TOTAL", "TAX")}
    assert lab["MERCHANT"] == d["ground_truth"]["MERCHANT"]
    assert lab["TOTAL"] == d["ground_truth"]["TOTAL"] and lab["TAX"] == d["ground_truth"]["TAX"]


# ---------------- noise
def test_noise_produces_split_decimals_glue_and_confusions():
    docs = [sr.generate(i, 1, 1.0) for i in range(60)]
    words = [w for d in docs for w in d["words"]]
    texts = [w["text"] for w in words]
    split = sum(1 for d in docs for a, b in zip(d["words"], d["words"][1:])
                if re.fullmatch(r"\d*[.,]", a["text"]) and re.fullmatch(r"\d{2,4}", b["text"])
                and a["row"] == b["row"])
    assert split > 20
    assert "T4X" in texts
    assert any(re.fullmatch(r"[A-Z]{3,}\d{0,3}[.,]\d{2,4}", t) for t in texts)  # glued, e.g. CEBO.30 / ARROZ12.50
    assert any(re.search(r"[A-Z]0[A-Z]|[A-Z]1[A-Z]", t) for t in texts)  # O/0, I/1 confusion
    assert any((w["box"][3] - w["box"][1]) != 22 for w in words)  # rotation/skew changed boxes
    assert all(sr.reconciles(d) for d in docs)  # noise never touches the ground truth


def test_zero_noise_has_no_artifacts():
    texts = [w["text"] for i in range(60) for w in sr.generate(i, 1, 0.0)["words"]]
    assert "T4X" not in texts and not any(re.fullmatch(r"\d*[.,]", t) for t in texts)


# ---------------- metrics (hand computed)
def D(i, items, total="10"):
    return {"id": i, "source": "x", "ground_truth": {"TOTAL": total, "MERCHANT": None, "DATE": None, "TAX": None},
            "line_items": items}


def I(name, price, n_rows=1, qty=None):
    return {"name": name, "price": price, "qty": qty, "n_rows": n_rows}


def test_line_item_f1_toy():
    gt = [D("a", [I("milk", "1.00"), I("bread", "2.00"), I("eggs", "3.00")])]
    pr = {"a": {"line_items": [I("milk", "1.00"), I("bread", "2.00"), I("juice", "9.00")]}}
    r = ev.evaluate_extended(gt, pr)["line_item_f1"]
    assert (r["tp"], r["fp"], r["fn"]) == (2, 1, 1) and r["f1"] == round(2 / 3, 4)


def test_line_item_qty_and_name_threshold():
    assert not ev.item_match(I("milk", "1.00", qty="2"), I("milk", "1.00", qty="3"))
    assert ev.item_match(I("MILK 1L", "1,00"), I("milk 1l", "1.00"))
    assert not ev.item_match(I("zzzz", "1.00"), I("milk", "1.00"))


def test_two_row_grouping_f1_toy():
    gt = [D("a", [I("a", "1.00", 2), I("b", "2.00", 1), I("c", "3.00", 2)])]
    pr = {"a": {"line_items": [I("a", "1.00", 2), I("b", "2.00", 2)]}}
    r = ev.evaluate_extended(gt, pr)["two_row_grouping_f1"]
    # GT 2-row {a,c}; pred 2-row {a,b}: tp=1 (a), fp=1 (b), fn=1 (c) -> P=R=.5
    assert (r["tp"], r["fp"], r["fn"]) == (1, 1, 1) and r["f1"] == 0.5


def test_reconciliation_rate_toy():
    g1, g2 = D("1", [], total="16.50"), D("2", [], total="12")
    pr = {"1": {"total": "16.50", "tax": "1.50", "line_items": [{"price": "10"}, {"price": "5"}]},  # closes
          "2": {"total": "12", "tax": "1", "line_items": [{"price": "10"}]}}  # 11 != 12
    r = ev.evaluate_extended([g1, g2], pr)["accounting_reconciliation_rate"]
    assert (r["ok"], r["n"], r["rate"]) == (1, 2, 0.5)
    pr["2"].update(tax_included=True, tax="2")  # 10 + 0 != 12 still fails
    assert ev.evaluate_extended([g2], {"2": pr["2"]})["accounting_reconciliation_rate"]["ok"] == 0
    pr["2"].update(tip="2")  # 10 + 2 == 12 closes
    assert ev.evaluate_extended([g2], {"2": pr["2"]})["accounting_reconciliation_rate"]["ok"] == 1


def test_brier_and_ece_toy():
    g = {"id": "a", "source": "x", "ground_truth": {"TOTAL": "10.00", "TAX": "1.00", "MERCHANT": None, "DATE": None}}
    pr = {"a": {"total": "10.00", "tax": "5.00", "confidence": {"TOTAL": 0.9, "TAX": 0.8}}}
    r = ev.evaluate_extended([g], pr)
    assert r["brier_score"]["value"] == round((0.1 ** 2 + 0.8 ** 2) / 2, 4)  # 0.325
    assert r["ece_10bin"] == 0.45  # (|0.9-1| + |0.8-0|) / 2


def test_existing_evaluate_unchanged():
    out = ev.evaluate([D("a", [])], {"a": {"total": "10"}})
    assert out["per_field"]["TOTAL"]["f1"] == 1.0 and "extended" not in out


# ---------------- converter
def _q(x, y):
    return {"x1": x, "y1": y, "x2": x + 40, "y2": y, "x3": x + 40, "y3": y + 20, "x4": x, "y4": y + 20}


def _line(cat, text, x, y):
    return {"category": cat, "words": [{"text": text, "quad": _q(x, y), "is_key": 0}]}


def test_cord_menu_extraction_synthetic():
    gt = {"gt_parse": {"menu": [{"nm": "Tea", "cnt": "2 x", "price": "4.000"}, {"nm": "Cake", "price": "9.000"}],
                       "sub_total": {"subtotal_price": "13.000", "tax_price": "1.300", "discount_price": "0"},
                       "total": {"total_price": "14.300"}},
          "valid_line": [_line("menu.nm", "Tea", 0, 0), _line("menu.cnt", "2", 60, 0),
                         _line("menu.price", "4.000", 120, 0), _line("menu.nm", "Cake", 0, 30),
                         _line("menu.price", "9.000", 120, 60), _line("total.total_price", "14.300", 120, 90)]}
    d = cc.convert_record(gt, "t", "x.png", 200, 200)
    assert d["ground_truth"]["TOTAL"] == "14.300" and d["sub_total"]["tax"] == "1.300"
    assert [i["name"] for i in d["line_items"]] == ["Tea", "Cake"]
    assert [w.get("item_id") for w in d["words"]] == [0, 0, 0, 1, 1, None]
    assert [i["n_rows"] for i in d["line_items"]] == [1, 2]  # Cake: name and price on different rows
    assert d["words"][-1]["label"] == "B-TOTAL"


CORD = ROOT / "data" / "raw" / "cord-v2"


@pytest.mark.skipif(not CORD.exists(), reason="CORD-v2 raw not present")
def test_cord_real_samples():
    datasets = pytest.importorskip("datasets")
    ds = datasets.load_from_disk(str(CORD))["train"]
    for i in (0, 5, 9):
        gt = json.loads(ds[i]["ground_truth"])
        d = cc.convert_record(gt, f"c{i}", "x", 1, 1)
        menu = gt["gt_parse"]["menu"]
        assert len(d["line_items"]) == (len(menu) if isinstance(menu, list) else 1)
        assert max(w["item_id"] for w in d["words"] if "item_id" in w) == len(d["line_items"]) - 1
        assert d["line_items"][0]["price"] and d["sub_total"]


# ---------------- real split guard
def _fill(tmp_path, n):
    for i in range(n):
        (tmp_path / f"{i}.json").write_text(json.dumps(
            {"id": str(i), "lang": "es" if i % 2 else "en", "ground_truth": {"TOTAL": "1"}}))


def _split(src, out):
    return subprocess.run([sys.executable, str(ROOT / "scripts" / "split_pine_real.py"), "--src", str(src),
                           "--out", str(out)], capture_output=True, text=True)


def test_split_refuses_below_150(tmp_path):
    _fill(tmp_path, 149)
    p = _split(tmp_path, tmp_path / "o")
    assert p.returncode != 0 and "REFUSING" in p.stderr and "label" in p.stderr
    assert not (tmp_path / "o").exists()


def test_split_stratified_and_seeded(tmp_path):
    _fill(tmp_path, 160)
    assert _split(tmp_path, tmp_path / "o1").returncode == 0 and _split(tmp_path, tmp_path / "o2").returncode == 0
    t1 = json.loads((tmp_path / "o1" / "test_pine_real.json").read_text())
    assert t1 == json.loads((tmp_path / "o2" / "test_pine_real.json").read_text())
    assert t1["per_lang"]["es"] == t1["per_lang"]["en"] == 48
    dev = json.loads((tmp_path / "o1" / "dev_pine_real.json").read_text())
    assert not {i["id"] for i in t1["items"]} & {i["id"] for i in dev["items"]}
    assert _split(tmp_path, tmp_path / "o1").returncode != 0  # frozen: no overwrite
