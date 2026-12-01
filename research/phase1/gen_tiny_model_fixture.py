"""Builds the tiny LightGBM ONNX test fixture used by LightGbmFieldExtractorTests (NOT a useful model).

Trains 3-round / 4-leaf models on 150 synthetic docs, then records the Python onnxruntime probabilities for the
token vectors of the parity-fixture cases so the C# test can prove the output-tensor mapping (shape, class order,
probabilities column) against the real Microsoft.ML.OnnxRuntime.

  python research/phase1/gen_tiny_model_fixture.py [--out tests/Pine.Tests.Unit/Ai/Extraction/Fixtures/lgbm_tiny]
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "scripts"))

import features as F  # noqa: E402
import synth_receipts as S  # noqa: E402
from gen_parity_fixtures import DEFAULT_OUT, short32  # noqa: E402

DEFAULT_MODEL_DIR = DEFAULT_OUT.parent / "lgbm_tiny"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(DEFAULT_MODEL_DIR))
    a = ap.parse_args()
    out = Path(a.out)
    with tempfile.TemporaryDirectory() as tmp:
        labels = Path(tmp) / "synth" / "labels"
        labels.mkdir(parents=True)
        for i in range(150):
            d = S.generate(i, 11, 0.3)
            (labels / f"{d['id']}.json").write_text(json.dumps(d), encoding="utf-8")
        subprocess.run([sys.executable, str(HERE / "train_lgbm.py"), "--synth", str(labels.parent), "--splits", "",
                        "--out", str(out), "--rounds", "3", "--pair-rounds", "3", "--leaves", "4", "--jobs", "1"],
                       check=True)
    import numpy as np
    import onnxruntime as ort

    sess = ort.InferenceSession(str(out / "role_classifier.onnx"), providers=["CPUExecutionProvider"])
    pairs = ort.InferenceSession(str(out / "pair_linker.onnx"), providers=["CPUExecutionProvider"])
    parity = json.loads(DEFAULT_OUT.read_text(encoding="utf-8"))
    exp = []
    for c in parity["cases"][:4]:
        words = [{"text": w["text"], "box": [w["x"], w["y"], w["x"] + w["w"], w["y"] + w["h"]]} for w in c["words"]]
        p = sess.run(["probabilities"], {"features": np.asarray(F.token_features(words), dtype=np.float32)})[0]
        q = pairs.run(["probabilities"], {"features": np.asarray(F.pair_features(words), dtype=np.float32)})[0]
        exp.append({"name": c["name"],
                    "token_probs": [[float(short32(F.f32(float(x)))) for x in row] for row in p],
                    "pair_probs": [[float(short32(F.f32(float(x)))) for x in row] for row in q]})
    (out / "expected.json").write_text(json.dumps({"cases": exp}), encoding="utf-8")
    sizes = {f.name: f.stat().st_size for f in out.iterdir()}
    print("tiny fixture:", sizes, "total", sum(sizes.values()), "bytes")


if __name__ == "__main__":
    main()
