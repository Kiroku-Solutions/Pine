"""End-to-end check with the REAL OCR: synthetic docs -> rendered image -> PP-OCRv5 ONNX (app models) -> exported
SpatialGraphFormer INT8 -> decode -> eval_fields. Measures what the phone does, minus the camera.

  python research/scripts/e2e_ocr_eval.py [--n 40] [--layouts invoice receipt pharmacy] [--seed 777] [--scale 2] [--save DIR]

`pharmacy` = the numbers-row-then-name-row ticket of the generator (item_layout='below'); it is already page-sized (~2300 px)
so it is rendered at scale 1.

Run with the main venv (needs onnxruntime, tokenizers, PIL, the app OCR models; see sri_xml_to_labels.ocr_available).
Docs use the generator with noise=0 and ocr=off, so every loss comes from rendering + OCR + model, not from the
generator's simulated dropout. Words are drawn with the doc's own boxes (font sized to the box height).
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

HERE = Path(__file__).resolve().parent
RESEARCH = HERE.parent
sys.path[:0] = [str(RESEARCH / "phase2"), str(HERE)]

import eval_fields as ev  # noqa: E402
import features as F  # noqa: E402
import sri_xml_to_labels as S  # noqa: E402
import synth_receipts as SR  # noqa: E402

MODELS = RESEARCH / "checkpoints" / "pine_spatialgraphformer"
FONTS = {"invoice": ["arial.ttf", "calibri.ttf", "times.ttf", "verdana.ttf"], "receipt": ["cour.ttf", "lucon.ttf", "arial.ttf"],
         "pharmacy": ["arial.ttf"]}  # the pharmacy 'values-then-name' ticket is a wide page (~2300 px) in arial, like the real photo


def render(doc: dict, scale: int, rng: np.random.Generator) -> Image.Image:
    layout = "pharmacy" if doc.get("item_layout") == "below" else doc["layout"]
    fonts = FONTS[layout]
    name = fonts[int(rng.integers(len(fonts)))]
    W, H = doc["width"] * scale, doc["height"] * scale
    img = Image.new("RGB", (W, H), (255, 255, 255))
    dr = ImageDraw.Draw(img)
    cache: dict[int, ImageFont.FreeTypeFont] = {}
    for w in doc["words"]:
        x0, y0, x1, y1 = (v * scale for v in w["box"])
        size = max(8, int((y1 - y0) * 0.85))
        f = cache.get(size) or cache.setdefault(size, ImageFont.truetype(name, size))
        dr.text((x0, y0), w["text"], font=f, fill=(20, 20, 20))
    return img.filter(ImageFilter.GaussianBlur(0.6))


def run_model(sess, tok, temperature, words, doc_id):
    f = F.doc_features({"id": doc_id, "words": words}, tok, with_targets=False)
    out = sess.run(None, {"subword_ids": f["subword_ids"][None], "char_ids": f["char_ids"][None],
                          "morph_features": f["morph"][None], "bboxes": f["bboxes"][None]})
    node, link = out[0][0], out[1][0]
    z = node / temperature
    z = z - z.max(-1, keepdims=True)
    p = np.exp(z)
    p /= p.sum(-1, keepdims=True)
    return F.decode_doc(f, p.argmax(-1), p.max(-1), link.argmax(-1)), p.argmax(-1)


def main():
    import onnxruntime as ort

    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=40, help="docs per layout")
    ap.add_argument("--layouts", nargs="*", default=["invoice", "receipt"])
    ap.add_argument("--seed", type=int, default=777)
    ap.add_argument("--scale", type=int, default=2)
    ap.add_argument("--save", default=None, help="directory for the rendered images")
    ap.add_argument("--models", default=str(MODELS))
    a = ap.parse_args()
    ok, why = S.ocr_available()
    if not ok:
        sys.exit(f"OCR unavailable: {why}")
    ocr = S.Ocr()
    models = Path(a.models)
    sess = ort.InferenceSession(str(models / "model_int8.onnx"), providers=["CPUExecutionProvider"])
    temperature = float(json.loads((models / "calibration.json").read_text(encoding="utf-8"))["node_temperature"])
    tok = F.Tok(models / "tokenizer.json")
    rng = np.random.default_rng(a.seed)
    save = Path(a.save) if a.save else None
    if save:
        save.mkdir(parents=True, exist_ok=True)
    groups: dict[str, list] = defaultdict(list)
    preds: dict[str, dict] = {}
    docs = []
    for layout in a.layouts:
        for i in range(a.n):
            d = SR.generate(i, seed=a.seed, noise=0.0, layouts=layout, ocr="off", vocab_split="dev")
            d["id"] = f"{layout}_{d['id']}"  # same (seed, i) across layouts would collide
            sc = 1 if layout == "pharmacy" else a.scale
            img = render(d, sc, rng)
            if save:
                img.save(save / f"{layout}_{i:03d}_{d['locale']}.png")
            ow = [{"text": w["text"], "box": [round(v / sc) for v in w["box"]], "conf": w["conf"]}
                  for w in ocr(img)]
            if not ow:
                pred = {"id": d["id"], "line_items": []}
            else:
                pred, _ = run_model(sess, tok, temperature, ow, d["id"])
            d["_n_ocr"], d["_n_gt"] = len(ow), len(d["words"])
            preds[d["id"]] = pred
            docs.append(d)
            groups[layout].append(d)
            groups[f"{layout}:{d['locale']}"].append(d)
    print(f"{'group':<18}{'docs':>5}{'ocr/gt words':>14}{'field F1':>10}{'item F1':>9}{'total ok':>10}{'recon':>7}")
    for g, ds in groups.items():
        rep = ev.evaluate_extended(ds, preds)
        fl = ev.evaluate(ds, preds, supported=["MERCHANT", "DATE", "TOTAL", "TAX"])
        tot = np.mean([str(preds[d["id"]].get("total", "")).replace(",", "") == d["ground_truth"]["TOTAL"].replace(",", "")
                       for d in ds])
        wr = sum(d["_n_ocr"] for d in ds) / max(1, sum(d["_n_gt"] for d in ds))
        mf = fl.get("macro_f1_4_fields", fl.get("macro_f1_supported", float("nan")))
        print(f"{g:<18}{len(ds):>5}{wr:>14.2f}{mf:>10.3f}{rep['line_item_f1']['f1']:>9.3f}{tot:>10.2f}"
              f"{rep['accounting_reconciliation_rate']['rate']:>7.2f}")
    if save:
        (save / "preds.json").write_text(json.dumps(preds, indent=1, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()
