"""CORD-v2 (naver-clova-ix/cord-v2) -> FUNSD-BIO with 4 fields. CC BY 4.0.

Mapping (only the fields CORD really has):
  total.total_price -> TOTAL
  sub_total.tax_price (and total.tax_price if present) -> TAX
MERCHANT and DATE do NOT exist in CORD annotations: left null, words stay 'O'.
Ground truth value comes from gt_parse (not re-assembled from words).

Additive extensions (older consumers ignore them; words/labels/ground_truth are unchanged):
  doc["line_items"] : [{name, qty, unit_price, price, n_rows, kind:"product"}]  from gt_parse["menu"]
  doc["sub_total"]  : {subtotal, tax, discount, service, other_service, ...}    from gt_parse["sub_total"]
  word["item_id"]   : index into line_items, on every word of a menu.* line (absent elsewhere)
  n_rows            : number of visual rows the item's words span (2 = name and price on separate rows)
  word["cord_field"]: CORD source field of every menu.* word: nm, cnt, unitprice, price, sub_nm, sub_cnt, sub_price,
                      sub_unitprice, num, discountprice, etc, itemsubtotal, vatyn (absent on non-menu words)
  line_items[i]["qty_num"]  : digits of the GT qty ('x2', '2 x', '1X' -> '2', '2', '1'); raw 'qty' is kept
  line_items[i]["modifiers"]: texts of the item's menu.sub.nm lines (modifiers are NOT items and never add a price)
  Only ITEM_KEYS words (nm/cnt/unitprice/price) carry item_id; sub/num/discountprice/... words do not, so their
  amounts cannot merge into the parent item.
"""
from __future__ import annotations

import argparse
import io
import json
import re
from pathlib import Path

from common import DATA, PROCESSED, bio, make_doc, quad_to_box, sha256_bytes, write_doc

CATEGORY_MAP = {
    "total.total_price": "TOTAL",
    "total.tax_price": "TAX",
    "sub_total.tax_price": "TAX",
}


def _gt_value(gt_parse: dict, *paths):
    for path in paths:
        cur = gt_parse
        for p in path.split("."):
            cur = cur.get(p) if isinstance(cur, dict) else None
        if isinstance(cur, list):
            cur = cur[0] if cur else None
        if isinstance(cur, str) and cur.strip():
            return cur.strip()
    return None


ITEM_KEYS = ("nm", "cnt", "unitprice", "price")
SUB_TOTAL_MAP = {"subtotal_price": "subtotal", "tax_price": "tax", "discount_price": "discount",
                 "service_price": "service", "othersvc_price": "other_service"}


def field_of(category: str | None) -> str | None:
    """'menu.sub.nm' -> 'sub_nm', 'menu.price' -> 'price'; None for non-menu categories."""
    if not category or not category.startswith("menu."):
        return None
    return category[5:].replace(".", "_")


def qty_digits(q) -> str | None:
    """Digits of a CORD qty string: 'x2' -> '2', '2 x' -> '2', '1X' -> '1', bare 'x' -> None."""
    m = re.search(r"\d+(?:[.,]\d+)?", q or "")
    return m.group(0) if m else None


def _first(v):
    if isinstance(v, list):
        v = v[0] if v else None
    return v.strip() if isinstance(v, str) and v.strip() else None


def _as_list(v):
    return v if isinstance(v, list) else ([v] if isinstance(v, dict) else [])


def count_rows(boxes: list[list[int]]) -> int:
    """Distinct visual rows spanned by boxes: y-centres further apart than 0.6 * median height."""
    if not boxes:
        return 0
    hs = sorted(b[3] - b[1] for b in boxes)
    thr = 0.6 * max(1, hs[len(hs) // 2])
    cs = sorted((b[1] + b[3]) / 2 for b in boxes)
    return 1 + sum(1 for a, b in zip(cs, cs[1:]) if b - a > thr)


def extract_menu_and_subtotal(ground_truth: dict, words: list[dict], word_cats: list[tuple[int, str | None]]):
    """Return (line_items, sub_total) and tag menu words with item_id (mutates words)."""
    parse = ground_truth.get("gt_parse", {})
    items = []
    for m in _as_list(parse.get("menu")):
        items.append({"name": _first(m.get("nm")), "qty": _first(m.get("cnt")),
                      "unit_price": _first(m.get("unitprice")), "price": _first(m.get("price")),
                      "kind": "product", "n_rows": None, "qty_num": qty_digits(_first(m.get("cnt"))),
                      "modifiers": []})
    # walk the annotated lines: a repeated item key starts a new item
    cur, seen, last_line, mod_line = -1, set(), None, None
    for w, (line_no, cat) in zip(words, word_cats):
        if not cat or not cat.startswith("menu."):
            continue
        key = cat[5:]
        if key not in ITEM_KEYS:  # sub.*/num/discountprice/...: never an item word, never merged into the parent
            if key == "sub.nm" and 0 <= cur < len(items):
                if line_no == mod_line and items[cur]["modifiers"]:
                    items[cur]["modifiers"][-1] += " " + w["text"]
                else:
                    items[cur]["modifiers"].append(w["text"])
                mod_line = line_no
            continue
        if line_no != last_line:  # decide once per annotated line, not per word
            last_line = line_no
            if cur < 0 or (key in ITEM_KEYS and key in seen):
                cur += 1
                seen = set()
            seen.add(key)
        w["item_id"] = cur
    for i, it in enumerate(items):
        boxes = [w["box"] for w in words if w.get("item_id") == i]
        it["n_rows"] = count_rows(boxes) or None
    st = parse.get("sub_total")
    sub_total = {}
    if isinstance(st, dict):
        for k, v in st.items():
            v = _first(v)
            if v is not None:
                sub_total[SUB_TOTAL_MAP.get(k, k)] = v
    return items, sub_total


def convert_record(ground_truth: dict, doc_id: str, image_rel: str, width: int, height: int,
                   image_sha256: str | None = None) -> dict:
    words, word_cats = [], []
    for line_no, line in enumerate(ground_truth.get("valid_line", [])):
        field = CATEGORY_MAP.get(line.get("category"))
        n_in_field = 0
        for w in line.get("words", []):
            text = w.get("text", "")
            if not text.strip():
                continue
            label = "O"
            if field and not w.get("is_key", False):
                label = bio(field, n_in_field)
                n_in_field += 1
            word = {"text": text, "box": quad_to_box(w["quad"]), "label": label}
            if field_of(line.get("category")):
                word["cord_field"] = field_of(line["category"])
            words.append(word)
            word_cats.append((line_no, line.get("category")))
    parse = ground_truth.get("gt_parse", {})
    gt = {
        "TOTAL": _gt_value(parse, "total.total_price"),
        "TAX": _gt_value(parse, "total.tax_price", "sub_total.tax_price"),
        "MERCHANT": None,
        "DATE": None,
    }
    doc = make_doc(doc_id, "cord", image_rel, width, height, words, gt, image_sha256)
    doc["line_items"], doc["sub_total"] = extract_menu_and_subtotal(ground_truth, words, word_cats)
    return doc


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--raw", default=str(DATA / "raw" / "cord-v2"))
    ap.add_argument("--out", default=str(PROCESSED / "cord"))
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()
    from datasets import load_from_disk  # lazy: unit tests do not need it

    ds = load_from_disk(args.raw)
    out = Path(args.out)
    (out / "images").mkdir(parents=True, exist_ok=True)
    n = 0
    for split in ds:  # upstream splits are merged; our own frozen split is made by make_splits.py
        for i, ex in enumerate(ds[split]):
            if args.limit and n >= args.limit:
                break
            doc_id = f"cord_{split}_{i:05d}"
            if (out / "labels" / f"{doc_id}.json").exists():
                n += 1
                continue
            img = ex["image"].convert("RGB")
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            (out / "images" / f"{doc_id}.png").write_bytes(buf.getvalue())
            gt = json.loads(ex["ground_truth"])
            write_doc(out / "labels", convert_record(
                gt, doc_id, f"images/{doc_id}.png", img.width, img.height, sha256_bytes(buf.getvalue())))
            n += 1
    print(f"cord: {n} docs -> {out}")


if __name__ == "__main__":
    main()
