"""Writes the Python<->C# feature parity fixture (inputs + expected float32 vectors).

  python research/phase1/gen_parity_fixtures.py [--out tests/Pine.Tests.Unit/Ai/Extraction/Fixtures/line_feature_parity.json]

Inputs are x,y,w,h exactly representable as float32 (what OcrWord carries). Expected values are stored as the shortest
decimal that round-trips to the same float32, so the C# side parses them with float.Parse/GetSingle and compares bits.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "scripts"))

import features as F  # noqa: E402
import synth_receipts as S  # noqa: E402

DEFAULT_OUT = HERE.parent.parent / "tests" / "Pine.Tests.Unit" / "Ai" / "Extraction" / "Fixtures" / "line_feature_parity.json"



def short32(v: float) -> str:
    for p in range(1, 10):
        s = f"{v:.{p}g}"
        if F.f32(float(s)) == v:
            return s
    return f"{v:.9g}"


def _enc(vec):
    return "[" + ",".join(short32(x) for x in vec) + "]"


EDGE = [
    ("accents_and_keywords", [
        ("FACTURA Nº", 10, 10, 90, 20), ("TÓTAL", 10, 40, 60, 20), ("1.234,56", 300, 40, 80, 20),
        ("IVA", 10, 70, 30, 20), ("15%", 60, 70, 30, 20), ("160,43", 300.5, 70.25, 70, 20),
        ("Subt0tal:", 10, 100, 80, 20), ("S/", 250, 100, 20, 20), ("99.9", 280, 100, 40, 20),
        ("0.", 300, 130, 15, 20), ("99", 316, 130, 15, 20), ("-3,50", 300, 160, 50, 20),
        ("1,591,600", 280, 190, 100, 20), ("60.000", 280, 220, 90, 20), ("12345678", 10, 250, 100, 20),
    ]),
    ("sroie_multiword_and_dates", [
        ("TAN CHAY YEE", 143, 43, 219, 37), ("ABC HO TRADING", 129, 86, 180, 25),
        ("TOTAL: 31.00", 107, 112, 221, 22), ("09/01/2019 8:01:11 PM", 20, 400, 200, 22),
        ("2024-03-14", 20, 440, 120, 22), ("01.02.2024", 20, 480, 110, 22), ("12:30", 200, 480, 50, 22),
        ("RM 9.00", 300, 520, 90, 22), ("€12,50", 300, 560, 80, 22), ("$0.30", 300, 600, 70, 22),
    ]),
    ("single_and_degenerate", [("X", 5, 5, 10, 10)]),
    ("zero_height_and_ties", [("A", 0, 0, 10, 0), ("B", 0, 0, 10, 0), ("1.50", 20, 0, 30, 0), ("1.50", 20, 0, 30, 0)]),
    ("tilted_two_row_item", [
        ("ARROZ", 60, 40, 60, 22), ("1", 10, 71, 9, 22), ("12.5000", 240, 72, 63, 22), ("12.50", 330, 73, 45, 22),
        ("SUBTOTAL", 190, 101, 72, 22), ("12.50", 330, 103, 45, 22), ("TOTAL", 190, 131, 45, 22),
        ("14.37", 330, 132, 45, 22),
    ]),
]


def build_case(name: str, ws: list[dict]) -> dict:
    words = [{"text": w["text"], "box": [w["x"], w["y"], w["x"] + w["w"], w["y"] + w["h"]]} for w in ws]
    return {"name": name, "words": ws, "token": F.token_features(words), "pair": F.pair_features(words),
            "layout": F.line_layout(words)}


def synth_case(i: int, noise: float, seed: int = 7) -> dict:
    d = S.generate(i, seed, noise)
    ws = [{"text": w["text"], "x": w["box"][0], "y": w["box"][1], "w": w["box"][2] - w["box"][0],
           "h": w["box"][3] - w["box"][1]} for w in d["words"]]
    return build_case(f"synth_{d['locale']}_{i}_noise{noise}", ws)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--synth", type=int, default=10)
    a = ap.parse_args()
    cases = [synth_case(i, (0.0, 0.3, 0.9)[i % 3]) for i in range(a.synth)]
    for name, rows in EDGE:
        cases.append(build_case(name, [{"text": t, "x": x, "y": y, "w": w, "h": h} for t, x, y, w, h in rows]))
    parts = []
    for c in cases:
        words = ",".join(json.dumps(w, ensure_ascii=True) for w in c["words"])
        parts.append('{"name":%s,"words":[%s],"token":[%s],"pair":[%s],"layout":%s}' % (
            json.dumps(c["name"]), words, ",".join(_enc(v) for v in c["token"]),
            ",".join(_enc(v) for v in c["pair"]), json.dumps(c["layout"])))
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    text = '{"schema":%s,"token_count":%d,"pair_count":%d,"cases":[\n%s\n]}\n' % (
        json.dumps(F.FEATURE_SCHEMA), F.TOKEN_FEATURE_COUNT, F.PAIR_FEATURE_COUNT, ",\n".join(parts))
    out.write_text(text, encoding="utf-8")
    nt = sum(len(c["token"]) for c in cases)
    npair = sum(len(c["pair"]) for c in cases)
    print(f"{out}: {len(cases)} cases, {nt} token vectors, {npair} pair vectors, {out.stat().st_size} bytes")


if __name__ == "__main__":
    main()
