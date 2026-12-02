"""Thermal-style receipt renderer for parsed SRI invoices (see sri_xml_to_labels.py).

`render(inv, rng, ...)` lays the invoice out on a monospace character grid, draws it with PIL and returns
  words       [{text, box[x0,y0,x1,y1] (pixels, AFTER rotation), label (BIO), row, item_id?}]  exact GT boxes
  line_items  [{name, qty, unit_price, price, kind, rows, n_rows, price_num, discount}]
  image       PIL RGB image   width/height   layout ('2row' | '1row')

Layout variants
  2row : name row(s) wrapped at the column limit, then ONE row  qty | unit price | [descuento] | total
         (what SRI tickets look like with long descriptions; synth_receipts 'two_row' items)
  1row : qty + name + unit + total on the same row (name wrapped under it when long)
Image noise: gaussian grain, slight blur, contrast/paper tint jitter and a small rotation (boxes are rotated
with the image, then replaced by their axis-aligned bounding box).  Everything is driven by the given `rng`.

Labels follow synth_receipts: B-/I-MERCHANT on the merchant line, B-DATE on the date, B-TAX on the IVA amount,
B-TOTAL on the total amount.  Item words carry item_id (name words, qty, unit, total); the per-line descuento
amount and buyer lines are unlabelled (O, no item_id).
"""
from __future__ import annotations

import math
import random
from decimal import Decimal
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

NCOLS = 46
FONT_PX = 22
PITCH = 34
MARGIN = 22

_FONT_CANDIDATES = [
    "C:/Windows/Fonts/consola.ttf", "C:/Windows/Fonts/cour.ttf", "C:/Windows/Fonts/lucon.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf", "/usr/share/fonts/dejavu/DejaVuSansMono.ttf",
    "/System/Library/Fonts/Menlo.ttc", "DejaVuSansMono.ttf",
]


def load_font(px: int = FONT_PX):
    for p in _FONT_CANDIDATES:
        try:
            return ImageFont.truetype(p, px), p
        except OSError:
            continue
    try:
        return ImageFont.load_default(size=px), "PIL default"
    except TypeError:  # old pillow: tiny bitmap font; boxes still consistent
        return ImageFont.load_default(), "PIL default (bitmap)"


# ---------------------------------------------------------------- number formatting
def fmt_money(d: Decimal) -> str:
    return f"{d:.2f}"


def fmt_unit(d: Decimal, fixed4: bool) -> str:
    """Keep every decimal of the XML value (>= 2, and >= 4 when fixed4); trailing zeros beyond are dropped."""
    n = max(2, -d.normalize().as_tuple().exponent if d != d.to_integral() else 0)
    if fixed4:
        n = max(n, 4)
    return f"{d:.{n}f}"


def fmt_qty(d: Decimal) -> str:
    return f"{d.normalize():f}"


def wrap(text: str, width: int) -> list[str]:
    lines, cur = [], ""
    for w in text.split():
        while len(w) > width:  # hard split of an overlong token
            if cur:
                lines.append(cur)
                cur = ""
            lines.append(w[:width])
            w = w[width:]
        if not cur:
            cur = w
        elif len(cur) + 1 + len(w) <= width:
            cur += " " + w
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines or [""]


# ---------------------------------------------------------------- layout (character grid)
def _tok(text, col, label="O", item_id=None):
    return {"text": text, "col": col, "label": label, "item_id": item_id}


def _right(text, edge, label="O", item_id=None):
    return _tok(text, edge - len(text), label, item_id)


def _flow(words, col, label_first=None, item_id=None, label_rest=None):
    out = []
    for k, w in enumerate(words):
        lab = (label_first if k == 0 else label_rest) or "O"
        out.append(_tok(w, col, lab, item_id))
        col += len(w) + 1
    return out


def _center_flow(line: str, labels: tuple[str, str] | None = None, first=True):
    ws = line.split()
    col = max(0, (NCOLS - len(line)) // 2)
    toks = _flow(ws, col)
    if labels:
        for k, t in enumerate(toks):
            t["label"] = labels[0] if (k == 0 and first) else labels[1]
    return toks


def build_rows(inv: dict, rng: random.Random, layout: str, merchant_field: str):
    items = inv["items"]
    if layout == "auto":
        longest = max((len(i["name"]) for i in items), default=0)
        layout = "2row" if longest > 24 and rng.random() < 0.8 else rng.choice(["2row", "1row"])
    fixed4 = rng.random() < 0.6
    rows: list[list[dict]] = []
    line_items: list[dict] = []

    def add(toks):
        rows.append(toks)
        return len(rows) - 1

    # header
    lab_name = inv["comercial"] if merchant_field == "comercial" and inv["comercial"] else inv["razon"]
    other = inv["razon"] if lab_name == inv["comercial"] else inv["comercial"]
    if other and other != lab_name and rng.random() < 0.8:
        for ln in wrap(other, NCOLS - 4):
            add(_center_flow(ln))
    first = True
    for ln in wrap(lab_name, NCOLS - 4):
        add(_center_flow(ln, ("B-MERCHANT" if first else "I-MERCHANT", "I-MERCHANT"), first))
        first = False
    add(_flow(["RUC:", inv["ruc"]], 2))
    add(_flow(["FACTURA", "No.", f"{inv['estab']}-{inv['pto']}-{inv['seq']}"], 2))
    add([_tok("FECHA:", 2), _tok(inv["date_printed"], 9, "B-DATE")])
    if inv["buyer_name"]:
        nm = wrap(inv["buyer_name"], NCOLS - 10)
        add(_flow(["CLIENTE:"] + nm[0].split(), 2))
        for ln in nm[1:]:
            add(_flow(ln.split(), 10))
    if inv["buyer_id"]:
        add(_flow(["CI/RUC:", inv["buyer_id"]], 2))
    has_disc = any(i["discount"] > 0 for i in items)

    # items
    if layout == "2row":
        hdr = [_tok("CANT", 1), _tok("DESCRIPCION", 7)]
        add(hdr)
        add([_right("P.UNIT", 29), *([_right("DESC", 38)] if has_disc else []), _right("TOTAL", NCOLS - 1)])
    else:
        add([_tok("CANT", 1), _tok("DESCRIPCION", 7), _right("P.UNIT", 36), _right("TOTAL", NCOLS - 1)])
    for k, it in enumerate(items):
        name = it["name"]
        qty_s, unit_s, price_s = fmt_qty(it["qty"]), fmt_unit(it["unit"], fixed4), fmt_money(it["total"])
        rws = []
        if layout == "2row":
            for ln in wrap(name, NCOLS - 4):
                rws.append(add(_flow(ln.split(), 3, item_id=k)))
            num = [_tok(qty_s, 1, item_id=k), _right(unit_s, 29, item_id=k)]
            if has_disc:
                num.append(_right(fmt_money(it["discount"]), 38))
            num.append(_right(price_s, NCOLS - 1, item_id=k))
            rws.append(add(num))
        else:
            lines = wrap(name, 22)
            for j, ln in enumerate(lines):
                toks = _flow(ln.split(), 7, item_id=k)
                if j == 0:
                    toks.insert(0, _tok(qty_s, 1, item_id=k))
                    toks.append(_right(unit_s, 36, item_id=k))
                    toks.append(_right(price_s, NCOLS - 1, item_id=k))
                rws.append(add(toks))
            if it["discount"] > 0:
                add([_tok("DESCUENTO", 7), _right("-" + fmt_money(it["discount"]), NCOLS - 1)])
        line_items.append({"name": name, "qty": qty_s, "unit_price": unit_s, "price": price_s, "kind": "product",
                           "rows": rws, "n_rows": len(rws), "price_num": str(it["total"]),
                           "discount": fmt_money(it["discount"]) if it["discount"] > 0 else None})

    # totals
    for t in inv["taxes"]:
        if t["codigo"] == "2":
            rate = {"0": "0", "2": "12", "3": "14", "4": "15", "5": "5", "6": "0", "7": "0", "8": "8", "10": "13"}.get(
                t["pct"], t["pct"])
            add([_tok("SUBTOTAL", 14), _tok(f"{rate}%", 23), _right(fmt_money(t["base"]), NCOLS - 1)])
    add([_tok("SUBTOTAL", 14), _right(fmt_money(inv["sin_imp"]), NCOLS - 1)])
    if inv["descuento"] > 0:
        add([_tok("DESCUENTO", 14), _right(fmt_money(inv["descuento"]), NCOLS - 1)])
    for t in inv["taxes"]:
        if t["codigo"] == "2" and t["valor"] > 0:
            rate = {"2": "12", "3": "14", "4": "15", "5": "5", "8": "8", "10": "13"}.get(t["pct"], t["pct"])
            add([_tok("IVA", 14), _tok(f"{rate}%", 18), _right(fmt_money(t["valor"]), NCOLS - 1, "B-TAX")])
    if inv["tip"] > 0:
        add([_tok("PROPINA", 14), _right(fmt_money(inv["tip"]), NCOLS - 1)])
    add([_tok("VALOR", 14), _tok("TOTAL", 20), _right(fmt_money(inv["total"]), NCOLS - 1, "B-TOTAL")])
    add(_center_flow("GRACIAS POR SU COMPRA"))
    return rows, line_items, layout


# ---------------------------------------------------------------- drawing
def _rot_pt(x, y, c, s, cx, cy, ncx, ncy):
    """Point (x,y) in the source image -> expanded rotated canvas (PIL rotate(): counter-clockwise by theta)."""
    dx, dy = x - cx, y - cy
    return ncx + c * dx + s * dy, ncy - s * dx + c * dy


def render(inv: dict, rng: random.Random, layout: str = "auto", merchant_field: str = "razon",
           noise: float = 0.5, rotate_deg: float | None = None) -> dict:
    rows, line_items, layout = build_rows(inv, rng, layout, merchant_field)
    font, font_name = load_font()
    cw = font.getlength("M")
    W = int(NCOLS * cw + 2 * MARGIN)
    H = int(len(rows) * PITCH + 2 * MARGIN)
    paper = tuple(int(v) for v in np.clip([250 - 10 * noise * rng.random()] * 3 + np.array([0, 0, -4 * noise]), 200, 255))
    ink = int(40 + 50 * noise * rng.random())
    img = Image.new("RGB", (W, H), paper)
    dr = ImageDraw.Draw(img)
    words = []
    for r, row in enumerate(rows):
        for t in row:
            if not t["text"]:
                continue
            x = MARGIN + t["col"] * cw
            y = MARGIN + r * PITCH
            dr.text((x, y), t["text"], fill=(ink, ink, ink), font=font)
            w = {"text": t["text"], "label": t["label"], "row": r,
                 "box": [x, y + 1, x + len(t["text"]) * cw, y + FONT_PX + 4]}
            if t["item_id"] is not None:
                w["item_id"] = t["item_id"]
            words.append(w)
    # image noise
    if noise > 0:
        if rng.random() < 0.7:
            img = img.filter(ImageFilter.GaussianBlur(radius=0.3 + 0.5 * noise * rng.random()))
        a = np.asarray(img).astype(np.float32)
        a += np.random.default_rng(rng.randrange(2 ** 32)).normal(0, 6 * noise, a.shape)
        img = Image.fromarray(np.clip(a, 0, 255).astype(np.uint8))
    # rotation
    deg = rotate_deg if rotate_deg is not None else rng.uniform(-2.5, 2.5) * noise
    if abs(deg) > 1e-6:
        th = math.radians(deg)
        c, s = math.cos(th), math.sin(th)
        cx, cy = W / 2, H / 2
        big = img.rotate(deg, resample=Image.BICUBIC, expand=True, fillcolor=paper)
        ncx, ncy = big.size[0] / 2, big.size[1] / 2
        for w in words:
            x0, y0, x1, y1 = w["box"]
            pts = [_rot_pt(px, py, c, s, cx, cy, ncx, ncy) for px in (x0, x1) for py in (y0, y1)]
            w["box"] = [min(p[0] for p in pts), min(p[1] for p in pts), max(p[0] for p in pts), max(p[1] for p in pts)]
        img, W, H = big, big.size[0], big.size[1]
    for w in words:
        x0, y0, x1, y1 = w["box"]
        w["box"] = [int(math.floor(max(0, x0))), int(math.floor(max(0, y0))),
                    int(math.ceil(min(W, x1))), int(math.ceil(min(H, y1)))]
    return {"width": W, "height": H, "words": words, "line_items": line_items, "image": img, "layout": layout,
            "font": font_name, "rotation_deg": deg}


if __name__ == "__main__":  # tiny manual smoke: python render_receipts.py factura.xml out.png
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import sri_xml_to_labels as S
    r = render(S.parse_factura(Path(sys.argv[1])), random.Random(0))
    r["image"].save(sys.argv[2])
    print(r["width"], r["height"], len(r["words"]), r["layout"], r["font"])
