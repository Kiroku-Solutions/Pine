"""Ecuador SRI electronic invoice (factura XML) -> processed label schema (same as synth_receipts.py).

Why: the XML is exact ground truth (merchant, date, total, IVA, every line item with 4-decimal unit prices).
We render a thermal-style receipt image from it (render_receipts.py) and either
  --mode render : emit the layout's own word boxes (exact labels, no OCR),
  --mode ocr    : run the real local PP-OCR (det/rec ONNX shipped with the C# app) on the rendered image and
                  let every OCR word inherit the label / item_id of the GT words it overlaps.

Accepted inputs (namespace tolerant): a bare <factura>, or an <autorizacion> (any prefix) whose <comprobante>
child holds the factura as CDATA / escaped text.

Ground truth taken from the XML
  MERCHANT  razonSocial (default) or nombreComercial (--merchant-field)
  DATE      fechaEmision dd/mm/yyyy -> ISO
  TOTAL     importeTotal
  TAX       sum of totalImpuesto/valor with codigo 2 (IVA)        (sub_total.tax_base: bases with valor > 0)
  sub_total {subtotal (=totalSinImpuestos), discount (=totalDescuento, informational), tax, tip, tax_base}
  line_items from detalles/detalle: name, qty, unit_price (up to 4+ decimals kept), price
            (=precioTotalSinImpuesto, i.e. NET of the line descuento), discount (line descuento), price_num.

Accounting (Decimal exact, no silent fixing). SRI prints precioTotalSinImpuesto already net of the line
descuento, so   sum(price_num) + IVA + other taxes + propina == importeTotal   and the document-level
`discount` of the synth identity is 0 (the real discount lives in `line_discount`, `gross_subtotal`).
Also checked and reported (`issues`): sum(price_num) == totalSinImpuestos, sum(baseImponible) ==
totalSinImpuestos, qty*unit - descuento ~ price per line (+-0.01).  A doc whose total identity does not close
is NOT written (listed in <out>/unclosed.json with the reasons) unless --keep-unclosed.

Personal data: buyer name / id / address and the RUC are replaced with placeholders by --anonymize
(--anonymize-merchant also replaces the merchant names). infoAdicional is always ignored.

  python sri_xml_to_labels.py --xml-dir DIR --out OUT --seed 0 --mode render|ocr [--anonymize] [--layout auto|2row|1row]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import sys
import xml.etree.ElementTree as ET
from datetime import datetime
from decimal import Decimal, InvalidOperation
from difflib import SequenceMatcher
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

REPO = HERE.parents[1]
OCR_DIR = REPO / "src" / "Pine.Infrastructure" / "Assets" / "Ai" / "ocr"
D0 = Decimal(0)
CENT = Decimal("0.01")

PLACEHOLDER_RUC = "0000000000001"
PLACEHOLDER_BUYER = "COMPRADOR ANONIMO"
PLACEHOLDER_BUYER_ID = "9999999999999"
PLACEHOLDER_MERCHANT = "COMERCIAL ANONIMA S.A."


# ---------------------------------------------------------------- parsing
def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _find(el, name: str):
    """First descendant (or self) whose local name is `name`."""
    for e in el.iter():
        if _local(e.tag) == name:
            return e
    return None


def _child(el, name: str):
    if el is None:
        return None
    for e in el:
        if _local(e.tag) == name:
            return e
    return None


def _text(el, name: str, default: str = "") -> str:
    c = _child(el, name)
    return (c.text or "").strip() if c is not None and c.text else default


def _dec(s: str | None, what: str = "") -> Decimal:
    try:
        return Decimal((s or "").strip())
    except InvalidOperation:
        raise ValueError(f"not a decimal: {what}={s!r}")


def _parse_xml(src: str) -> ET.Element:
    if re.search(r"<!(DOCTYPE|ENTITY)", src, re.I):  # user-supplied XML: refuse entity tricks (XXE / billion laughs)
        raise ValueError("DOCTYPE/ENTITY declarations are not accepted in SRI XML")
    src = re.sub(r"^\s*<\?xml[^>]*\?>", "", src.lstrip("﻿"), count=1).strip()
    return ET.fromstring(src)


def load_factura(path: Path) -> ET.Element:
    """Return the <factura> element from a bare factura or an autorizacion (CDATA/escaped) wrapper."""
    root = _parse_xml(path.read_text(encoding="utf-8-sig"))
    if _local(root.tag) == "factura":
        return root
    comp = _find(root, "comprobante")
    if comp is not None and (comp.text or "").strip():
        inner = _parse_xml(comp.text)
        if _local(inner.tag) == "factura":
            return inner
        f = _find(inner, "factura")
        if f is not None:
            return f
    f = _find(root, "factura")
    if f is not None:
        return f
    raise ValueError(f"{path.name}: no <factura> found (root <{_local(root.tag)}>)")


def parse_factura(path: Path) -> dict:
    fac = load_factura(path)
    trib, info, dets = _child(fac, "infoTributaria"), _child(fac, "infoFactura"), _child(fac, "detalles")
    if trib is None or info is None or dets is None:
        raise ValueError(f"{path.name}: missing infoTributaria/infoFactura/detalles")
    date_s = _text(info, "fechaEmision")
    date_iso = datetime.strptime(date_s, "%d/%m/%Y").strftime("%Y-%m-%d")
    items = []
    for d in dets:
        if _local(d.tag) != "detalle":
            continue
        items.append({
            "name": re.sub(r"\s+", " ", _text(d, "descripcion")),
            "qty": _dec(_text(d, "cantidad"), "cantidad"),
            "unit": _dec(_text(d, "precioUnitario"), "precioUnitario"),
            "discount": _dec(_text(d, "descuento", "0"), "descuento"),
            "total": _dec(_text(d, "precioTotalSinImpuesto"), "precioTotalSinImpuesto"),
        })
    taxes = []
    tci = _child(info, "totalConImpuestos")
    for t in (tci if tci is not None else []):
        if _local(t.tag) == "totalImpuesto":
            taxes.append({"codigo": _text(t, "codigo"), "pct": _text(t, "codigoPorcentaje"),
                          "base": _dec(_text(t, "baseImponible", "0")), "valor": _dec(_text(t, "valor", "0"))})
    return {
        "src": path.name,
        "razon": _text(trib, "razonSocial"), "comercial": _text(trib, "nombreComercial"),
        "ruc": _text(trib, "ruc"), "estab": _text(trib, "estab"), "pto": _text(trib, "ptoEmi"),
        "seq": _text(trib, "secuencial"),
        "date_printed": date_s, "date_iso": date_iso,
        "buyer_name": _text(info, "razonSocialComprador"), "buyer_id": _text(info, "identificacionComprador"),
        "buyer_addr": _text(info, "direccionComprador"),
        "items": items, "taxes": taxes,
        "sin_imp": _dec(_text(info, "totalSinImpuestos", "0")), "descuento": _dec(_text(info, "totalDescuento", "0")),
        "tip": _dec(_text(info, "propina", "0")), "total": _dec(_text(info, "importeTotal"), "importeTotal"),
        # infoAdicional is deliberately never read (free-text personal data)
    }


def anonymize(inv: dict, merchant: bool = False) -> dict:
    """Replace buyer data and the RUC (and optionally the merchant names) with placeholders."""
    out = dict(inv)
    out.update(ruc=PLACEHOLDER_RUC, buyer_name=PLACEHOLDER_BUYER, buyer_id=PLACEHOLDER_BUYER_ID, buyer_addr="",
               anonymized=True)
    if merchant:
        out.update(razon=PLACEHOLDER_MERCHANT, comercial="")
    return out


# ---------------------------------------------------------------- accounting
def accounting(inv: dict) -> tuple[dict, list[str], bool]:
    """(accounting block, issues, closes). `closes` is the exact total identity; other issues are reported only."""
    items, issues = inv["items"], []
    iva = sum((t["valor"] for t in inv["taxes"] if t["codigo"] == "2"), D0)
    other = sum((t["valor"] for t in inv["taxes"] if t["codigo"] != "2"), D0)
    subtotal = sum((i["total"] for i in items), D0)
    gross = sum((i["qty"] * i["unit"] for i in items), D0)
    line_disc = sum((i["discount"] for i in items), D0)
    resid = subtotal + iva + other + inv["tip"] - inv["total"]  # discount is already inside the item prices
    closes = resid == 0
    if not closes:
        issues.append(f"total identity: sum(items)={subtotal} + iva={iva} + other_taxes={other} + tip={inv['tip']} "
                      f"!= importeTotal={inv['total']} (residual {resid})")
    if subtotal != inv["sin_imp"]:
        issues.append(f"sum(precioTotalSinImpuesto)={subtotal} != totalSinImpuestos={inv['sin_imp']}")
    bases = sum((t["base"] for t in inv["taxes"]), D0)
    if inv["taxes"] and bases != inv["sin_imp"]:
        issues.append(f"sum(baseImponible)={bases} != totalSinImpuestos={inv['sin_imp']}")
    if line_disc != inv["descuento"]:
        issues.append(f"sum(line descuento)={line_disc} != totalDescuento={inv['descuento']}")
    for k, i in enumerate(items):
        if abs(i["qty"] * i["unit"] - i["discount"] - i["total"]) > CENT:
            issues.append(f"item {k} '{i['name'][:24]}': qty*unit-descuento={i['qty'] * i['unit'] - i['discount']} "
                          f"vs precioTotalSinImpuesto={i['total']} (>0.01)")
    acc = {"subtotal": str(subtotal), "discount": "0", "tax": str(iva), "tax_included": False, "tip": str(inv["tip"]),
           "total": str(inv["total"]), "other_taxes": str(other), "line_discount": str(line_disc),
           "gross_subtotal": f"{gross.normalize():f}", "closes": closes}
    return acc, issues, closes


# ---------------------------------------------------------------- labels (render mode)
def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def build_doc(inv: dict, seed: int, idx: int, layout: str = "auto", merchant_field: str = "razon",
              noise: float = 0.5, image_dir: Path | None = None) -> tuple[dict, "object"]:
    """Render the invoice; returns (doc with GT layout words, PIL image).  doc['image'] set when image_dir given."""
    import render_receipts as rr  # lazy: needs pillow + numpy
    rng = random.Random(seed * 1_000_003 + idx)
    r = rr.render(inv, rng, layout=layout, merchant_field=merchant_field, noise=noise)
    acc, issues, closes = accounting(inv)
    iva = sum((t["valor"] for t in inv["taxes"] if t["codigo"] == "2"), D0)
    base_pos = sum((t["base"] for t in inv["taxes"] if t["codigo"] == "2" and t["valor"] > 0), D0)
    merchant = (inv["comercial"] if merchant_field == "comercial" and inv["comercial"] else inv["razon"])
    gt = {"MERCHANT": merchant, "DATE": inv["date_iso"], "TOTAL": f"{inv['total']:.2f}", "TAX": f"{iva:.2f}"}
    doc_id = f"sri_{Path(inv['src']).stem}_{seed}_{idx:04d}"
    doc = {
        "id": doc_id, "source": "sri", "locale": "EC", "lang": "es", "image": None, "image_sha256": None,
        "width": r["width"], "height": r["height"], "noise": noise, "layout": r["layout"],
        "words": r["words"], "ground_truth": gt, "fields_available": [k for k, v in gt.items() if v],
        "line_items": r["line_items"],
        "sub_total": {"subtotal": f"{inv['sin_imp']:.2f}", "discount": f"{inv['descuento']:.2f}",
                      "tax": f"{iva:.2f}", "tip": f"{inv['tip']:.2f}", "tax_base": f"{base_pos:.2f}"},
        "accounting": acc, "issues": issues, "anonymized": bool(inv.get("anonymized")),
    }
    if image_dir is not None:
        image_dir.mkdir(parents=True, exist_ok=True)
        p = image_dir / f"{doc_id}.png"
        r["image"].save(p)
        doc["image"] = f"images/{p.name}"
        doc["image_sha256"] = _sha(p.read_bytes())
    return doc, r["image"]


# ---------------------------------------------------------------- OCR + alignment
def ocr_available() -> tuple[bool, str]:
    try:
        import onnxruntime  # noqa: F401
    except Exception as e:  # pragma: no cover
        return False, f"onnxruntime not importable ({e})"
    for f in ("det.onnx", "rec.onnx", "dict_latin_v5.txt"):
        if not (OCR_DIR / f).exists():
            return False, f"missing {OCR_DIR / f}"
    return True, "ok"


class Ocr:
    """The repo's reference PP-OCRv5 ONNX pipeline (onnx_ocr_reference.py) on the C# app's det/rec models."""

    def __init__(self, model_dir: Path = OCR_DIR):
        import numpy as np
        import onnxruntime as ort
        import onnx_ocr_reference as R
        self.np, self.R = np, R
        so = ort.SessionOptions()
        self.det = ort.InferenceSession(str(model_dir / "det.onnx"), so, providers=["CPUExecutionProvider"])
        self.rec = ort.InferenceSession(str(model_dir / "rec.onnx"), so, providers=["CPUExecutionProvider"])
        self.charset = R.load_charset(model_dir / "dict_latin_v5.txt", True)

    def __call__(self, pil_img) -> list[dict]:
        np, R = self.np, self.R
        bgr = np.asarray(pil_img.convert("RGB"))[:, :, ::-1].copy()
        x, shape = R.det_preprocess(bgr)
        prob = self.det.run(None, {self.det.get_inputs()[0].name: x})[0][0, 0]
        boxes, _ = R.det_postprocess(prob, shape)
        out = []
        for q in boxes:
            crop = R.crop_line(bgr, q)
            p = self.rec.run(None, {self.rec.get_inputs()[0].name: R.rec_preprocess(crop)})[0][0]
            text, conf = R.ctc_decode(p, self.charset)
            b = R.poly_to_box(q)
            if text.strip():
                out.append({"text": text, "conf": conf,
                            "box": [int(b["x"]), int(b["y"]), int(round(b["x"] + b["width"])), int(round(b["y"] + b["height"]))]})
        return out


def _norm(t: str) -> str:
    return re.sub(r"[^0-9a-z]", "", t.lower())


def _covered(gt_words: list[dict], box) -> list[int]:
    """Indices of GT words whose centre lies in `box` (fallback: one GT word covered >= 50% by it), left to right."""
    x0, y0, x1, y1 = box
    inside = [k for k, g in enumerate(gt_words)
              if x0 <= (g["box"][0] + g["box"][2]) / 2 <= x1 and y0 <= (g["box"][1] + g["box"][3]) / 2 <= y1]
    if not inside:
        best, bk = 0.0, None
        for k, g in enumerate(gt_words):
            gx0, gy0, gx1, gy1 = g["box"]
            iw, ih = min(x1, gx1) - max(x0, gx0), min(y1, gy1) - max(y0, gy0)
            if iw > 0 and ih > 0:
                a = iw * ih / max(1, (gx1 - gx0) * (gy1 - gy0))
                if a > best:
                    best, bk = a, k
        if bk is not None and best >= 0.5:
            inside = [bk]
    return sorted(inside, key=lambda k: gt_words[k]["box"][0])


def _sig(g: dict):
    return (g["label"], g.get("item_id"))


def align_ocr(gt_words: list[dict], ocr_words: list[dict], split_lines: bool = True) -> list[dict]:
    """Every OCR word inherits label/item_id from the GT words whose centre falls inside its box
    (fallback: best overlap).  Position-based; text is never used to invent labels.
    PP-OCR returns whole text lines ('FECHA: 20/03/2025'); when such a box covers GT words with different
    label/item_id and split_lines is on, it is cut at spaces (box width shared proportionally to characters)
    so the keyword does not inherit the label of the value.  Boxes covering one homogeneous run (a product
    name) stay whole."""
    pieces = []
    for ow in ocr_words:
        inside = _covered(gt_words, ow["box"])
        text = ow["text"]
        if split_lines and " " in text.strip() and len({_sig(gt_words[k]) for k in inside}) > 1:
            x0, y0, x1, y1 = ow["box"]
            n, pos = max(1, len(text)), 0
            for part in text.split(" "):
                if part:
                    bx0 = x0 + (x1 - x0) * pos / n
                    bx1 = x0 + (x1 - x0) * (pos + len(part)) / n
                    pieces.append({"text": part, "conf": ow["conf"], "box": [int(bx0), y0, int(round(bx1)), y1]})
                pos += len(part) + 1
        else:
            pieces.append(ow)
    out = []
    for ow in pieces:
        inside = _covered(gt_words, ow["box"])
        labelled = [gt_words[k]["label"] for k in inside if gt_words[k]["label"] != "O"]
        lab = labelled[0] if labelled else "O"  # first labelled GT word under the box decides B-/I-
        ids = [gt_words[k].get("item_id") for k in inside if gt_words[k].get("item_id") is not None]
        w = {"text": ow["text"], "box": [int(v) for v in ow["box"]], "label": lab, "conf": round(float(ow["conf"]), 4)}
        if ids:
            w["item_id"] = max(set(ids), key=ids.count)
        out.append(w)
    return out


def item_recovery(doc: dict) -> dict:
    """How many GT line items survive OCR + alignment: price text found among the item's OCR words and
    the item's non-numeric OCR words spell the name (SequenceMatcher >= 0.80, same rule as eval_fields)."""
    res = {"items": len(doc["line_items"]), "price_ok": 0, "name_ok": 0, "both": 0}
    for k, it in enumerate(doc["line_items"]):
        ws = sorted((w for w in doc["words"] if w.get("item_id") == k), key=lambda w: (w["box"][1] // 12, w["box"][0]))
        price_ok = any(_norm(w["text"]) == _norm(it["price"]) for w in ws)
        name = " ".join(w["text"] for w in ws if not re.fullmatch(r"[\d.,\-]+", w["text"]))
        name_ok = SequenceMatcher(None, _norm(name), _norm(it["name"])).ratio() >= 0.80
        res["price_ok"] += price_ok
        res["name_ok"] += name_ok
        res["both"] += price_ok and name_ok
    return res


# ---------------------------------------------------------------- driver
def convert_dir(xml_dir: Path, out: Path, seed: int = 0, mode: str = "render", anonymize_flag: bool = False,
                anonymize_merchant: bool = False, layout: str = "auto", merchant_field: str = "razon",
                noise: float = 0.5, repeat: int = 1, keep_unclosed: bool = False, split_lines: bool = True, log=print) -> dict:
    files = sorted(xml_dir.glob("*.xml"))
    if not files:
        raise SystemExit(f"no *.xml in {xml_dir}")
    ocr = None
    if mode == "ocr":
        ok, why = ocr_available()
        if not ok:
            raise SystemExit(f"--mode ocr cannot run here: {why}. Nothing was faked; use --mode render.")
        ocr = Ocr()
    lab_dir, img_dir = out / "labels", out / "images"
    lab_dir.mkdir(parents=True, exist_ok=True)
    unclosed, written, rec_tot = [], [], {"items": 0, "price_ok": 0, "name_ok": 0, "both": 0}
    for f in files:
        try:
            inv = parse_factura(f)
        except Exception as e:
            unclosed.append({"file": f.name, "reason": f"parse error: {e}"})
            log(f"SKIP {f.name}: parse error: {e}")
            continue
        if anonymize_flag:
            inv = anonymize(inv, anonymize_merchant)
        _, issues, closes = accounting(inv)
        if not closes and not keep_unclosed:
            unclosed.append({"file": f.name, "reason": issues})
            log(f"UNCLOSED {f.name}: {issues}")
            continue
        for rep in range(repeat):
            doc, img = build_doc(inv, seed, rep * 100000 + len(written), layout, merchant_field, noise, img_dir)
            if ocr is not None:
                gt_words = doc["words"]
                doc["gt_words"] = gt_words
                doc["words"] = align_ocr(gt_words, ocr(img), split_lines)
                doc["ocr"] = "PP-OCRv5 det.onnx/rec.onnx (onnx_ocr_reference.py)"
                rc = item_recovery(doc)
                doc["item_recovery"] = rc
                for k in rec_tot:
                    rec_tot[k] += rc[k]
                log(f"{doc['id']}: gt_words={len(gt_words)} ocr_words={len(doc['words'])} items={rc}")
                del doc["gt_words"]
            (lab_dir / f"{doc['id']}.json").write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
            written.append(doc["id"])
            if doc["issues"]:
                log(f"note {doc['id']}: {doc['issues']}")
    (out / "unclosed.json").write_text(json.dumps(unclosed, indent=1, ensure_ascii=False), encoding="utf-8")
    log(f"wrote {len(written)} docs -> {lab_dir}; unclosed/skipped: {len(unclosed)}")
    return {"written": written, "unclosed": unclosed, "recovery": rec_tot if mode == "ocr" else None}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--xml-dir", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--mode", choices=["render", "ocr"], default="render")
    ap.add_argument("--layout", choices=["auto", "2row", "1row"], default="auto")
    ap.add_argument("--merchant-field", choices=["razon", "comercial"], default="razon")
    ap.add_argument("--noise", type=float, default=0.5, help="0 clean .. 1 heavy image noise/rotation")
    ap.add_argument("--repeat", type=int, default=1, help="renders per XML (different layout/noise draws)")
    ap.add_argument("--anonymize", action="store_true", help="replace buyer data and RUC by placeholders")
    ap.add_argument("--anonymize-merchant", action="store_true", help="with --anonymize: also replace merchant names")
    ap.add_argument("--keep-unclosed", action="store_true", help="also write docs whose total identity does not close")
    ap.add_argument("--no-split-lines", action="store_true",
                    help="ocr mode: keep PP-OCR line boxes whole even when they span keyword + value")
    a = ap.parse_args(argv)
    res = convert_dir(a.xml_dir, a.out, a.seed, a.mode, a.anonymize, a.anonymize_merchant, a.layout, a.merchant_field,
                      a.noise, a.repeat, a.keep_unclosed, not a.no_split_lines)
    return 2 if res["unclosed"] else 0


if __name__ == "__main__":
    sys.exit(main())
