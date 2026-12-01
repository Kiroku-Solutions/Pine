"""Procedural receipt generator (stdlib only) + PP-OCRv5-style noise injector.

Emits the processed schema used by the converters (<out>/labels/<id>.json):
  words: [{text, box[x0,y0,x1,y1], label (BIO over MERCHANT/DATE/TOTAL/TAX), row, item_id?}]
  ground_truth: {MERCHANT, DATE (ISO), TOTAL, TAX} as strings, fields_available
  line_items: [{name, qty, unit_price, price, kind, rows:[row ids], n_rows, price_num}]
  sub_total: {subtotal, discount, tax, tip}       (printed strings)
  accounting: canonical decimals {subtotal, discount, tax, tax_included, tip, total}
Accounting identity (exact, by construction, Decimal arithmetic):
  sum(line prices) - discount + (tax if not tax_included else 0) + tip == total

Deterministic: doc i depends only on (seed, i), never on --n.
Locales: EC (SRI: 2-row items, 4-decimal unit prices, IVA 15%), CO, MX, CL, PE, ES (es);
         US, UK, CA (en).
"""
from __future__ import annotations

import argparse
import json
import math
import random
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

W, CW, RH = 400, 9, 30  # page width, char width, row pitch (px)
RIGHT = 385

# dp = money decimals, udp = unit-price decimals
LOCALES = {
    "EC": dict(lang="es", dp=2, udp=4, dec=".", thou=",", sym="$", rates=[Decimal("0.15")], incl=False,
               tax="IVA", idl="RUC", digits=13, dfmt="dmy", two_row=0.7, w=3),
    "CO": dict(lang="es", dp=0, udp=0, dec=",", thou=".", sym="$", rates=[Decimal("0.19")], incl=True,
               tax="IVA", idl="NIT", digits=9, dfmt="dmy", two_row=0.0, w=1),
    "MX": dict(lang="es", dp=2, udp=2, dec=".", thou=",", sym="$", rates=[Decimal("0.16")], incl=True,
               tax="IVA", idl="RFC", digits=12, dfmt="dmy", two_row=0.0, w=1),
    "CL": dict(lang="es", dp=0, udp=0, dec=",", thou=".", sym="$", rates=[Decimal("0.19")], incl=True,
               tax="IVA", idl="RUT", digits=8, dfmt="dmy", two_row=0.0, w=1),
    "PE": dict(lang="es", dp=2, udp=2, dec=".", thou=",", sym="S/", rates=[Decimal("0.18")], incl=False,
               tax="IGV", idl="RUC", digits=11, dfmt="dmy", two_row=0.0, w=1),
    "ES": dict(lang="es", dp=2, udp=2, dec=",", thou=".", sym="", rates=[Decimal("0.21"), Decimal("0.10")],
               incl=True, tax="IVA", idl="NIF", digits=8, dfmt="dmy", two_row=0.0, w=1),
    "US": dict(lang="en", dp=2, udp=2, dec=".", thou=",", sym="$",
               rates=[Decimal("0.06"), Decimal("0.07"), Decimal("0.0825"), Decimal("0.0975")], incl=False,
               tax="TAX", idl="", digits=0, dfmt="mdy", two_row=0.0, w=1),
    "UK": dict(lang="en", dp=2, udp=2, dec=".", thou=",", sym="£", rates=[Decimal("0.20")], incl=True,
               tax="VAT", idl="VAT NO", digits=9, dfmt="dmy", two_row=0.0, w=1),
    "CA": dict(lang="en", dp=2, udp=2, dec=".", thou=",", sym="$", rates=[Decimal("0.05"), Decimal("0.13")],
               incl=False, tax="GST", idl="", digits=0, dfmt="ymd", two_row=0.0, w=1),
}
LOCALE_KEYS = sorted(LOCALES)

WORDS_ES = ["ARROZ", "LECHE", "PAN", "QUESO", "POLLO", "CARNE", "CEBOLLA", "TOMATE", "ACEITE", "AZUCAR",
            "HUEVOS", "JABON", "GASEOSA", "AGUA", "CAFE", "ATUN", "FIDEOS", "PAPAS", "YOGURT", "GALLETAS",
            "SAL", "HARINA", "MANTEQUILLA", "JUGO", "CERVEZA", "PAPEL", "SHAMPOO", "DETERGENTE"]
WORDS_EN = ["MILK", "BREAD", "EGGS", "CHEESE", "CHICKEN", "BEEF", "ONION", "TOMATO", "OIL", "SUGAR", "RICE",
            "SOAP", "SODA", "WATER", "COFFEE", "TUNA", "PASTA", "POTATO", "YOGURT", "COOKIES", "SALT",
            "FLOUR", "BUTTER", "JUICE", "BEER", "TISSUE", "SHAMPOO", "DETERGENT"]
SIZES = ["1L", "500G", "2KG", "250ML", "XL", "FAM", "BIO", "LIGHT", "ORG", "6PK"]
SHOP_ES = ["SUPERMAXI", "MEDICITY", "TUTI", "LA FAVORITA", "FARMACIA SANA", "TIENDA DON PEPE", "PANADERIA LUNA",
           "MERCADO CENTRAL", "COMISARIATO SUR", "BODEGA NORTE", "ABARROTES LA ESQUINA", "DROGUERIA VIDA"]
SHOP_EN = ["FRESH MART", "CORNER STORE", "BLUE DINER", "GREEN GROCER", "CITY PHARMACY", "MAPLE CAFE",
           "OAK MARKET", "HARBOR DELI", "PRIME FOODS", "SUNRISE BAKERY", "RIVER HARDWARE", "METRO WINE"]
SUFFIX = ["S.A.", "CIA. LTDA.", "S.A.S.", "LTDA", "INC", "LTD", "CO", ""]
STREETS_ES = ["AV. AMAZONAS", "CALLE 10", "CARRERA 7", "AV. REFORMA", "CALLE MAYOR", "AV. LIBERTAD"]
STREETS_EN = ["MAIN ST", "HIGH ST", "OAK AVE", "KING ST W", "ELM RD", "BROADWAY"]

L = {  # label text per language
    "es": dict(qty="CANT", desc="DESCRIPCION", unit="P.UNIT", tot="TOTAL", sub="SUBTOTAL", disc="DESCUENTO",
               tip="PROPINA", total="TOTAL", cash="EFECTIVO", change="CAMBIO", date="FECHA:"),
    "en": dict(qty="QTY", desc="ITEM", unit="PRICE", tot="AMT", sub="SUBTOTAL", disc="DISCOUNT",
               tip="TIP", total="TOTAL", cash="CASH", change="CHANGE", date="DATE:"),
}


# ---------------------------------------------------------------- money
def quant(x: Decimal, dp: int) -> Decimal:
    return x.quantize(Decimal(1).scaleb(-dp), rounding=ROUND_HALF_UP)


def fmt(x: Decimal, dp: int, loc: dict, sym: bool = False, thou: bool = True) -> str:
    s = f"{abs(quant(x, dp)):.{dp}f}"
    ip, _, fp = s.partition(".")
    if thou and len(ip) > 3:
        ip = f"{int(ip):,}".replace(",", loc["thou"])
    out = ip + (loc["dec"] + fp if dp else "")
    if sym and loc["sym"]:
        out = loc["sym"] + out
    return out


# ---------------------------------------------------------------- document
def _tok(text, x, label="O", item_id=None):
    return {"text": text, "x": x, "label": label, "item_id": item_id}


def _right(text, label="O", item_id=None, edge=RIGHT):
    return _tok(text, edge - len(text) * CW, label, item_id)


def _pick_locale(rng: random.Random) -> str:
    return rng.choices(LOCALE_KEYS, weights=[LOCALES[k]["w"] for k in LOCALE_KEYS])[0]


def _date(rng, loc):
    y, m, d = rng.randint(2022, 2026), rng.randint(1, 12), rng.randint(1, 28)
    f = loc["dfmt"]
    printed = {"dmy": f"{d:02d}/{m:02d}/{y}", "mdy": f"{m:02d}/{d:02d}/{y}", "ymd": f"{y}-{m:02d}-{d:02d}"}[f]
    return printed, f"{y:04d}-{m:02d}-{d:02d}"


def build_clean(rng: random.Random, code: str) -> dict:
    """Clean receipt as rows of tokens + metadata. No noise."""
    loc = LOCALES[code]
    lang, lab, dp, udp = loc["lang"], L[loc["lang"]], loc["dp"], loc["udp"]
    rows: list[list[dict]] = []
    items: list[dict] = []

    def add(toks):
        rows.append(toks)
        return len(rows) - 1

    # header
    shop = rng.choice(SHOP_ES if lang == "es" else SHOP_EN)
    suf = rng.choice(SUFFIX)
    mwords = (shop + (" " + suf if suf else "")).split()
    x = 20
    toks = []
    for k, w in enumerate(mwords):
        toks.append(_tok(w, x, ("B-" if k == 0 else "I-") + "MERCHANT"))
        x += (len(w) + 1) * CW
    add(toks)
    st = rng.choice(STREETS_ES if lang == "es" else STREETS_EN)
    add(_flow(st.split() + [str(rng.randint(1, 999))], 20))
    if loc["idl"]:
        add(_flow([loc["idl"] + ":", "".join(str(rng.randint(0, 9)) for _ in range(loc["digits"]))], 20))
    dprinted, diso = _date(rng, loc)
    add([_tok(lab["date"], 20), _tok(dprinted, 20 + (len(lab["date"]) + 1) * CW, "B-DATE"),
         _tok(f"{rng.randint(7, 21):02d}:{rng.randint(0, 59):02d}", 20 + (len(lab["date"]) + 13) * CW)])

    # items
    two_row = rng.random() < loc["two_row"]
    add([_tok(lab["qty"], 10), _tok(lab["desc"], 60), _right(lab["unit"], edge=290), _right(lab["tot"])])
    names = WORDS_ES if lang == "es" else WORDS_EN
    pool = []
    for _ in range(rng.randint(1, 10)):
        nm = [rng.choice(names)]
        if rng.random() < 0.5:
            nm.append(rng.choice(names if rng.random() < 0.5 else SIZES))
        qty = rng.choice([1, 1, 1, 2, 2, 3, 4, 6])
        if udp == 0:
            unit = Decimal(rng.randint(2, 400) * 50)
        else:
            unit = Decimal(rng.randint(30, 6000)) / 100
            if udp == 4:  # SRI: 4-decimal unit prices
                unit += Decimal(rng.randint(0, 99)) / 10000
            unit = quant(unit, udp)
        pool.append((" ".join(nm), nm, qty, unit))
    subtotal = Decimal(0)
    for idx, (name, nm, qty, unit) in enumerate(pool):
        price = quant(qty * unit, dp)
        subtotal += price
        udisp = fmt(unit, udp, loc, thou=False) if udp == 4 else fmt(unit, udp, loc)
        pdisp = fmt(price, dp, loc)
        if two_row:  # SRI style: description row, then qty / unit / total row
            r1 = add(_flow(nm, 60, item_id=idx))
            r2 = add([_tok(str(qty), 10, item_id=idx), _right(udisp, item_id=idx, edge=290),
                      _right(pdisp, item_id=idx)])
            rws = [r1, r2]
        else:
            show_unit = lang == "es"
            toks = [_tok(str(qty), 10, item_id=idx)] + _flow(nm, 60, item_id=idx)
            if show_unit:
                toks.append(_right(udisp, item_id=idx, edge=290))
            toks.append(_right(pdisp, item_id=idx))
            rws = [add(toks)]
        items.append({"name": name, "qty": str(qty), "unit_price": udisp if (two_row or lang == "es") else None,
                      "price": pdisp, "kind": "product", "rows": rws, "n_rows": len(rws),
                      "price_num": str(price)})

    # totals (Decimal-exact)
    discount = quant(subtotal * Decimal(rng.randint(5, 15)) / 100, dp) if rng.random() < 0.25 else Decimal(0)
    base = subtotal - discount
    rate = rng.choice(loc["rates"])
    tip = quant(base * Decimal("0.15"), dp) if (code in ("US", "CA") and rng.random() < 0.3) else Decimal(0)
    if loc["incl"]:
        total = base + tip
        tax = quant(base * rate / (1 + rate), dp)
    else:
        tax = quant(base * rate, dp)
        total = base + tax + tip
    rpct = f"{(rate * 100).normalize():f}%"
    sub_total = {"subtotal": fmt(subtotal, dp, loc), "tax": fmt(tax, dp, loc)}
    add([_tok(lab["sub"], 190), _right(sub_total["subtotal"])])
    if discount:
        sub_total["discount"] = fmt(discount, dp, loc)
        add([_tok(lab["disc"], 190), _right("-" + sub_total["discount"])])
    taxname = loc["tax"] + (" INCL" if loc["incl"] and lang == "en" else "")
    add([_tok(taxname, 190), _tok(rpct, 190 + (len(taxname) + 1) * CW), _right(sub_total["tax"], "B-TAX")])
    if tip:
        sub_total["tip"] = fmt(tip, dp, loc)
        add([_tok(lab["tip"], 190), _right(sub_total["tip"])])
    tot_s = fmt(total, dp, loc)
    add([_tok(lab["total"], 190), _right(tot_s, "B-TOTAL")])
    given = total + quant(Decimal(rng.randint(0, 20)) * (Decimal(1) if dp == 0 else Decimal("0.5")), dp)
    add([_tok(lab["cash"], 190), _right(fmt(given, dp, loc))])
    add([_tok(lab["change"], 190), _right(fmt(given - total, dp, loc))])

    return dict(code=code, rows=rows, items=items, sub_total=sub_total, merchant=" ".join(mwords), date=diso,
                total=tot_s, tax=sub_total["tax"],
                accounting=dict(subtotal=str(subtotal), discount=str(discount), tax=str(tax),
                                tax_included=loc["incl"], tip=str(tip), total=str(total)))


def _flow(ws, x, item_id=None):
    out = []
    for w in ws:
        out.append(_tok(w, x, "O", item_id))
        x += (len(w) + 1) * CW
    return out


# ---------------------------------------------------------------- noise
def _is_amount(t: str) -> bool:
    return any(c.isdigit() for c in t) and not t.endswith("%") and ":" not in t and "/" not in t and "-" not in t[1:]


def _split_pos(t: str):
    """Index just after the last decimal separator of an amount like '0.99' / '12,50' / '1.2345'."""
    for i in range(len(t) - 2, 0, -1):
        if t[i] in ".," and t[i + 1:].isdigit() and t[:i].replace(",", "").replace(".", "").lstrip("-$S/£").isdigit():
            return i + 1
    return None


def apply_noise(rng: random.Random, doc: dict, noise: float) -> list[dict]:
    """Flatten rows to word dicts with boxes and inject OCR errors. noise in [0,1]; 0 = clean."""
    words = []
    for r, row in enumerate(doc["rows"]):
        for t in row:
            w = {"text": t["text"], "label": t["label"], "row": r,
                 "box": [t["x"], r * RH + 10, t["x"] + len(t["text"]) * CW, r * RH + 32]}
            if t["item_id"] is not None:
                w["item_id"] = t["item_id"]
            words.append(w)
    if noise > 0:
        words = _chars(rng, words, noise)
        words = _glue(rng, words, doc, noise)
        words = _split(rng, words, noise)
        _geometry(rng, words, noise)
    for w in words:
        w["box"] = [int(round(v)) for v in w["box"]]
    return words


def _chars(rng, words, noise):
    for w in words:
        t = w["text"]
        if t.upper() == "TAX" and rng.random() < 0.5 * noise:
            t = "T4X"
        elif t.isalpha() and w["label"] == "O":
            if "O" in t and rng.random() < 0.2 * noise:
                t = t.replace("O", "0", 1)
            if "I" in t and rng.random() < 0.15 * noise:
                t = t.replace("I", "1", 1)
        elif _is_amount(t) and w["label"] == "O" and "item_id" in w and rng.random() < 0.05 * noise:
            t = t.replace("0", "O", 1)
        w["text"] = t
    return words


def _glue(rng, words, doc, noise):
    """Name's last word + price glued in one box ('CEBO' + '0.30' -> 'CEBO.30'), single-row items only."""
    out, i = [], 0
    while i < len(words):
        w = words[i]
        nxt = words[i + 1] if i + 1 < len(words) else None
        if (nxt and w.get("item_id") is not None and nxt.get("item_id") == w["item_id"] and w["row"] == nxt["row"]
                and w["text"].isalpha() and w["label"] == "O" and _is_amount(nxt["text"])
                and rng.random() < 0.35 * noise):
            p = nxt["text"]
            glued = w["text"] + (p[1:] if p.startswith(("0.", "0,")) else p)
            out.append({**w, "text": glued, "box": [w["box"][0], w["box"][1], nxt["box"][2], nxt["box"][3]]})
            i += 2
            continue
        out.append(w)
        i += 1
    return out


def _split(rng, words, noise):
    out = []
    for w in words:
        t = w["text"]
        k = _split_pos(t) if _is_amount(t) else None
        if k and rng.random() < 0.5 * noise:
            x0, y0, x1, y1 = w["box"]
            xm = x0 + (x1 - x0) * k / len(t)
            lab = w["label"]
            lab2 = ("I-" + lab[2:]) if lab != "O" else "O"
            out.append({**w, "text": t[:k], "box": [x0, y0, xm, y1]})
            out.append({**w, "text": t[k:], "box": [xm, y0, x1, y1], "label": lab2})
        else:
            out.append(w)
    return out


def _geometry(rng, words, noise):
    th = math.radians(rng.uniform(-3, 3) * noise)
    c, s = math.cos(th), math.sin(th)
    cx, cy = W / 2, max(w["box"][3] for w in words) / 2
    for w in words:
        x0, y0, x1, y1 = w["box"]
        pts = [(c * (x - cx) - s * (y - cy) + cx, s * (x - cx) + c * (y - cy) + cy) for x in (x0, x1) for y in (y0, y1)]
        jx, jy = rng.uniform(-2, 2) * noise, rng.uniform(-2, 2) * noise
        w["box"] = [min(p[0] for p in pts) + jx, min(p[1] for p in pts) + jy,
                    max(p[0] for p in pts) + jx, max(p[1] for p in pts) + jy]


# ---------------------------------------------------------------- public API
def generate(i: int, seed: int = 0, noise: float = 0.3) -> dict:
    rng = random.Random(seed * 1_000_003 + i)
    code = _pick_locale(rng)
    d = build_clean(rng, code)
    words = apply_noise(rng, d, noise)
    ys = [w["box"][3] for w in words]
    gt = {"MERCHANT": d["merchant"], "DATE": d["date"], "TOTAL": d["total"], "TAX": d["tax"]}
    return {
        "id": f"synth_{seed}_{i:06d}", "source": "synth", "locale": code, "lang": LOCALES[code]["lang"],
        "image": None, "image_sha256": None, "width": W, "height": max(ys) + 20, "noise": noise,
        "words": words, "ground_truth": gt, "fields_available": [k for k, v in gt.items() if v],
        "line_items": d["items"], "sub_total": d["sub_total"], "accounting": d["accounting"],
    }


def reconciles(doc: dict) -> bool:
    a = doc["accounting"]
    items = sum((Decimal(it["price_num"]) for it in doc["line_items"]), Decimal(0))
    tax = Decimal(0) if a["tax_included"] else Decimal(a["tax"])
    return items - Decimal(a["discount"]) + tax + Decimal(a["tip"]) == Decimal(a["total"])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=50000)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--out", required=True)
    ap.add_argument("--noise", type=float, default=0.3, help="0 = clean .. 1 = heavy PP-OCR-style errors")
    a = ap.parse_args()
    out = Path(a.out) / "labels"
    out.mkdir(parents=True, exist_ok=True)
    for i in range(a.n):
        d = generate(i, a.seed, a.noise)
        (out / f"{d['id']}.json").write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    print(f"synth: {a.n} docs -> {out}")


if __name__ == "__main__":
    main()
