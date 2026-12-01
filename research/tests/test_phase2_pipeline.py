"""Smoke test of the Colab pipeline on CPU: the same stage_* functions (and the notebook's own code cells) that run on
a T4 are executed here with a tiny model and 300 synthetic docs. Hermetic: CORD/SROIE are replaced by synthetic
stand-ins written in the processed schema (the real download/convert path is network-bound and covered manually).
Needs torch + onnx + onnxruntime + tokenizers (skipped otherwise, like test_phase2.py)."""
import json
import re
import sys
import zipfile
from pathlib import Path

import pytest

pytest.importorskip("torch")
pytest.importorskip("onnxruntime")
pytest.importorskip("tokenizers")

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "phase2"), str(ROOT / "scripts")]

import pipeline as P  # noqa: E402
import synth_receipts as sr  # noqa: E402

NOTEBOOK = ROOT / "colab" / "phase2_spatialgraphformer.ipynb"


def fake_real_data(out: Path) -> Path:
    """Write synthetic docs as stand-ins for processed CORD/SROIE + a splits.json over their ids."""
    ids = {"train": [], "val": [], "test": []}
    for name, n in (("cord", 60), ("sroie", 40)):
        d = out / "processed" / name / "labels"
        d.mkdir(parents=True, exist_ok=True)
        for k in range(n):
            doc = sr.generate(k, 900 + (name == "sroie"), 0.3)
            doc["id"], doc["source"] = f"{name}_test_{k:05d}", name
            if name == "sroie":
                doc.pop("line_items")
            (d / f"{doc['id']}.json").write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
            ids["train" if k % 10 < 7 else "val" if k % 10 == 7 else "test"].append(doc["id"])
    sp = out / "splits.json"
    sp.write_text(json.dumps({"splits": ids}), encoding="utf-8")
    return sp


def tiny(cfg: "P.Cfg") -> "P.Cfg":
    cfg.config, cfg.epochs, cfg.batch_size, cfg.vocab_size = "tiny", 2, 16, 1500
    cfg.real_repeat, cfg.device, cfg.log_every, cfg.min_agree, cfg.skip_download = 1, "cpu", 5, 0.5, True
    return cfg


def test_run_fails_loudly_and_heartbeats(capsys):
    with pytest.raises(P.StepFailed, match="exit code 3"):
        P.run([sys.executable, "-c", "import sys; sys.exit(3)"], "boom")
    P.run([sys.executable, "-u", "-c", "import time; time.sleep(2.6); print('done')"], "quiet", heartbeat=1)
    out = capsys.readouterr().out
    assert "still running" in out and "done" in out and "OK in" in out


def test_pipeline_stages_end_to_end_cpu_and_resume(tmp_path, capsys):
    cfg = tiny(P.Cfg(repo=ROOT.parent, out=tmp_path / "out", n_train=300, n_dev=60))
    cfg.splits = fake_real_data(cfg.out)
    P.stage_data(cfg)
    P.stage_synth(cfg)
    P.stage_tokenizer(cfg)
    cfg.epochs = 1
    P.stage_train(cfg)
    assert (cfg.run_dir / "last.pt").exists()
    cfg.epochs = 2
    P.stage_train(cfg)  # resumes from last.pt after epoch 1
    log = capsys.readouterr().out
    assert "RESUMED from" in log and "ep 2/2" in log and "step 5/" in log  # progress lines every 5 steps
    P.stage_export(cfg)
    zp = P.stage_package(cfg)
    assert {"model_int8.onnx", "tokenizer.json", "calibration.json", "metrics.json"} <= set(zipfile.ZipFile(zp).namelist())
    P.stage_gates(cfg)
    rows = json.loads((cfg.run_dir / "gates.json").read_text(encoding="utf-8"))
    status = {r["gate"]: r["status"] for r in rows}
    assert status["Android ARM64 P95 latency"] == "NOT MEASURED" and status["Macro-F1 test_pine_real"] == "NOT MEASURED"
    assert status["Size INT8 ONNX + tokenizer"] == "PASS"
    m = json.loads((cfg.run_dir / "metrics.json").read_text(encoding="utf-8"))
    assert {"test_synth", "test_synth_unseen", "test_real", "test_cord", "test_sroie"} <= set(m["test"])


def test_stage_fails_loudly_when_a_step_breaks(tmp_path):
    cfg = tiny(P.Cfg(repo=ROOT.parent, out=tmp_path / "out", n_train=300, n_dev=60))
    cfg.splits = fake_real_data(cfg.out)
    with pytest.raises(P.StepFailed):
        P.stage_train(cfg)  # no tokenizer / synth data yet -> train.py exits non-zero


def test_notebook_code_cells_run_top_to_bottom_cpu(tmp_path, monkeypatch, capsys):
    nb = json.loads(NOTEBOOK.read_text(encoding="utf-8"))
    cells = [("".join(c["source"])) for c in nb["cells"] if c["cell_type"] == "code"]
    for src in cells:  # no bare shell escapes / magics: failures must surface as exceptions
        assert not re.search(r"^\s*[!%]", src, re.M), src
    s = cells[0]
    for var, val in (("SOURCE", '"local"'), ("REPO_DIR", repr(str(ROOT.parent))), ("OUT_DIR", repr(str(tmp_path / "out"))),
                     ("N_TRAIN", "300"), ("N_DEV", "60"), ("CONFIG", '"tiny"'), ("EPOCHS", "2"),
                     ("MOUNT_DRIVE", "False")):
        s, k = re.subn(rf"^{var}\s*=\s*[^#\n]+", lambda m, v=var, x=val: f"{v} = {x} ", s, flags=re.M)
        assert k == 1, var
    monkeypatch.setattr(P, "PIP_PACKAGES", [])       # no network/pip in the test
    monkeypatch.setattr(P, "require_gpu", lambda: None)
    sp = fake_real_data(tmp_path / "out")
    ns: dict = {}
    exec(compile(s, "nb-cell-settings", "exec"), ns)
    exec(compile(cells[1], "nb-cell-setup", "exec"), ns)
    cfg = tiny(ns["cfg"])
    cfg.splits = sp
    for i, src in enumerate(cells[2:], 2):
        exec(compile(src, f"nb-cell-{i}", "exec"), ns)
    out = capsys.readouterr().out
    assert (tmp_path / "out" / "pine_spatialgraphformer_models.zip").exists()
    assert "GATE" in out and "NOT MEASURED" in out and "Step timings" in out
