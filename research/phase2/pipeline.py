"""Phase 2 pipeline (Colab T4 or any machine): every step is a subprocess that FAILS LOUDLY.

The Colab notebook (research/colab/phase2_spatialgraphformer.ipynb) calls the stage_* functions below, and
tests/test_phase2_pipeline.py runs the very same functions on CPU with a tiny configuration. Contract of `run()`:
  * non-zero exit -> StepFailed (the notebook cell errors, nothing downstream runs);
  * stdout/stderr are streamed live; a heartbeat line is printed whenever a step is silent for >= `heartbeat` s,
    so a cell is never silent for minutes;
  * elapsed time is printed per step and summarised by `print_timings()`.

CLI (same code path):  python pipeline.py --repo <repo> --out <dir> --stages data synth tokenizer train export package gates
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

GIT_URL = "https://github.com/Kiroku-Solutions/Pine.git"
GIT_BRANCH = "feature/lightweight-migration"
ZIP_NAME = "pine_spatialgraphformer_models.zip"
# Pinned to what Phase 2 was developed/tested with; torch is the Colab preinstalled build (T4 CUDA).
PIP_PACKAGES = ["tokenizers", "onnx", "onnxruntime", "onnxscript", "datasets==3.6.0", "pillow", "numpy"]

TIMINGS: list[tuple[str, float]] = []


class StepFailed(RuntimeError):
    pass


@dataclass
class Cfg:
    repo: Path = Path("/content/pine")
    out: Path = Path("/content/out")
    url: str = GIT_URL
    branch: str = GIT_BRANCH
    n_train: int = 60000          # synthetic docs, train vocabulary (3 chunks: noise .2 / .4 / .5+hard)
    n_dev: int = 3000             # synthetic docs, UNSEEN-vocabulary (split in dev / test_synth_unseen)
    layouts: str = "mixed"        # synth layout mix: 45% invoice / 55% thermal (45% plain + 10% OCR-style), 15% of the thermal docs = pharmacy 'values-then-name' layout
    config: str = "full4"
    epochs: int = 15
    patience: int = 4
    batch_size: int = 32
    lr: float = 5e-4
    vocab_size: int = 8192
    real_repeat: int = 10         # CORD train docs xN (real data weight; was 3)
    sroie_repeat: int = 3         # SROIE train docs xN
    max_real: int = 0
    device: str | None = None
    log_every: int = 200
    mirror_dir: Path | None = None
    skip_download: bool = False
    min_agree: float = 0.9        # INT8 vs torch argmax agreement required by export_onnx.py
    splits: Path | None = None    # default: <repo>/research/splits.json
    extra: dict = field(default_factory=dict)

    @property
    def research(self) -> Path:
        return self.repo / "research"

    @property
    def splits_path(self) -> Path:
        return self.splits or self.research / "splits.json"

    @property
    def processed(self) -> Path:
        return self.out / "processed"

    @property
    def synth_train(self) -> Path:
        return self.out / "synth_train"

    @property
    def synth_dev(self) -> Path:
        return self.out / "synth_dev"

    @property
    def run_dir(self) -> Path:
        return self.out / "p2"


# ---------------------------------------------------------------- runner
def run(cmd, name: str, cwd=None, heartbeat: int = 60, env=None) -> float:
    """Run a command, stream output, raise StepFailed on non-zero exit, print elapsed time."""
    cmd = [str(c) for c in cmd]
    print(f"\n=== [{name}] $ {' '.join(cmd)}", flush=True)
    t0 = time.time()
    last = [t0]
    penv = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8", **(env or {})}
    p = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
                         encoding="utf-8", errors="replace", env=penv)
    stop = threading.Event()

    def beat():
        while not stop.wait(heartbeat):
            gap = time.time() - last[0]
            if gap >= heartbeat:
                print(f"  ... [{name}] still running: {time.time() - t0:.0f}s elapsed, no output for {gap:.0f}s",
                      flush=True)

    th = threading.Thread(target=beat, daemon=True)
    th.start()
    try:
        for line in p.stdout:
            print(line, end="", flush=True)
            last[0] = time.time()
        rc = p.wait()
    finally:
        stop.set()
        if p.poll() is None:
            p.kill()
    el = time.time() - t0
    TIMINGS.append((name, el))
    if rc != 0:
        raise StepFailed(f"[{name}] FAILED with exit code {rc} after {el:.0f}s: {' '.join(cmd)}")
    print(f"=== [{name}] OK in {el:.1f}s", flush=True)
    return el


def py(script: Path, *args) -> list:
    return [sys.executable, "-u", str(script), *args]


def print_timings() -> None:
    print("\nStep timings (s):")
    for n, s in TIMINGS:
        print(f"  {n:<32s} {s:8.1f}")
    print(f"  {'TOTAL':<32s} {sum(s for _, s in TIMINGS):8.1f}")


def _count(d: Path) -> int:
    return len(list((d / "labels").glob("*.json"))) if (d / "labels").is_dir() else 0


# ---------------------------------------------------------------- stages
def stage_setup(cfg: Cfg, source: str = "git", pip: bool = True) -> None:
    """Clone (or update) the repo, pip install, show the GPU. source='git' | 'local' (repo already there)."""
    if source == "git":
        if (cfg.repo / ".git").is_dir():
            run(["git", "-C", cfg.repo, "fetch", "--depth", "1", "origin", cfg.branch], "git fetch")
            run(["git", "-C", cfg.repo, "checkout", "-B", cfg.branch, "FETCH_HEAD"], "git checkout")
        else:
            run(["git", "clone", "--depth", "1", "--branch", cfg.branch, cfg.url, cfg.repo], "git clone")
    if not (cfg.research / "phase2" / "train.py").exists():
        raise StepFailed(f"{cfg.research}/phase2/train.py not found: is branch {cfg.branch} pushed?")
    if pip and PIP_PACKAGES:
        run([sys.executable, "-m", "pip", "install", "-q", *PIP_PACKAGES], "pip install")
    run([sys.executable, "-c",
         "import torch;print('torch',torch.__version__,'cuda',torch.cuda.is_available(),"
         "torch.cuda.get_device_name(0) if torch.cuda.is_available() else 'NO GPU');"
         "import onnx,onnxruntime,tokenizers;print('onnx',onnx.__version__,'ort',onnxruntime.__version__,"
         "'tokenizers',tokenizers.__version__)"], "env check")
    if cfg.mirror_dir and (cfg.mirror_dir / "last.pt").exists() and not (cfg.run_dir / "last.pt").exists():
        cfg.run_dir.mkdir(parents=True, exist_ok=True)
        for f in ("last.pt", "best.pt"):
            if (cfg.mirror_dir / f).exists():
                shutil.copy2(cfg.mirror_dir / f, cfg.run_dir / f)
        print(f"restored checkpoints from {cfg.mirror_dir}: training will RESUME", flush=True)


def require_gpu() -> None:
    import torch
    if not torch.cuda.is_available():
        raise StepFailed("No GPU: Runtime > Change runtime type > T4 GPU, then re-run from the top.")


def stage_data(cfg: Cfg) -> None:
    """Download CORD-v2 + SROIE (HF), convert to the processed schema, sanity-check against splits.json."""
    sc = cfg.research / "scripts"
    proc = cfg.processed
    if not cfg.skip_download:
        run(py(sc / "download_datasets.py"), "download CORD+SROIE", cwd=cfg.research)
    for name, script in (("cord", "convert_cord.py"), ("sroie", "convert_sroie.py")):
        if _count(proc / name) > 0:
            print(f"[skip] {name}: {_count(proc / name)} processed docs already present", flush=True)
            continue
        run(py(sc / script, "--out", proc / name, *(["--limit", cfg.max_real] if cfg.max_real else [])),
            f"convert {name}", cwd=cfg.research)
    ids = set()
    for name in ("cord", "sroie"):
        n = _count(proc / name)
        if n == 0:
            raise StepFailed(f"{name}: 0 processed docs")
        ids |= {f.stem for f in (proc / name / "labels").glob("*.json")}
    sp = json.loads(cfg.splits_path.read_text(encoding="utf-8"))["splits"]
    want = {i for v in sp.values() for i in v}
    cover = len(want & ids) / max(1, len(want))
    n_items = 0
    for f in (proc / "cord" / "labels").glob("*.json"):
        if json.loads(f.read_text(encoding="utf-8")).get("line_items"):
            n_items += 1
    print(f"data: cord={_count(proc / 'cord')} sroie={_count(proc / 'sroie')} docs, splits.json coverage "
          f"{cover:.1%}, CORD docs with line_items: {n_items}", flush=True)
    if cover < 0.9 and not cfg.max_real:
        raise StepFailed(f"splits.json ids match only {cover:.1%} of the converted docs: wrong dataset version?")
    if n_items == 0:
        raise StepFailed("CORD conversion produced no line_items: CORD item metrics would be empty")


def stage_synth(cfg: Cfg) -> None:
    """Synthetic data v3: train vocabulary (3 noise levels, one hard) + dev docs from a DISJOINT product vocabulary.
    Every chunk uses the layout mix `cfg.layouts` (default mixed: ~45% A4 invoice/table pages, ~45% thermal receipts and
    ~10% OCR-style photographed receipts; 15% of the thermal docs use the pharmacy numbers-row-then-name-row layout) with probabilistic OCR-style output (phrase boxes, dropout, photo geometry)."""
    sy = cfg.research / "scripts" / "synth_receipts.py"
    third = cfg.n_train // 3
    half = cfg.n_dev // 2
    plan = [(cfg.synth_train, 0, third, 0.2, False, "train"), (cfg.synth_train, 1, third, 0.4, False, "train"),
            (cfg.synth_train, 2, cfg.n_train - 2 * third, 0.5, True, "train"),
            (cfg.synth_dev, 100, half, 0.3, False, "dev"), (cfg.synth_dev, 101, cfg.n_dev - half, 0.4, True, "dev")]
    for out, seed, n, noise, hard, split in plan:
        lab = out / "labels"
        marker = out / f".synth_{seed}.json"
        spec = {"n": n, "noise": noise, "hard": hard, "split": split, "layouts": cfg.layouts, "gen": "v4-pharmacy"}
        have = len(list(lab.glob(f"synth_{seed}_*.json"))) if lab.is_dir() else 0
        if have == n and marker.exists() and json.loads(marker.read_text(encoding="utf-8")) == spec:
            print(f"[skip] synth seed {seed}: {n} docs already there", flush=True)
            continue
        for f in (lab.glob(f"synth_{seed}_*.json") if lab.is_dir() else []):  # stale docs of another generator/mix
            f.unlink()
        run(py(sy, "--n", n, "--seed", seed, "--noise", noise, "--vocab-split", split, "--layouts", cfg.layouts,
               "--out", out, "--progress-every", 5000, *(["--hard"] if hard else [])), f"synth {split} seed {seed} n={n}")
        marker.write_text(json.dumps(spec), encoding="utf-8")
    for d, want in ((cfg.synth_train, cfg.n_train), (cfg.synth_dev, cfg.n_dev)):
        if _count(d) != want:
            raise StepFailed(f"{d}: expected {want} docs, found {_count(d)} (stale files from another run?)")
    # report the realised mix so a wrong generator version cannot go unnoticed
    cnt = {"receipt": 0, "invoice": 0, "receipt_ocr_style": 0, "pharmacy_below": 0}
    for d in (cfg.synth_train, cfg.synth_dev):
        for f in list((d / "labels").glob("*.json"))[::20]:
            doc = json.loads(f.read_text(encoding="utf-8"))
            lay = doc.get("layout")
            if lay not in ("receipt", "invoice"):
                raise StepFailed(f"{f.name}: no 'layout' key: stale docs from the pre-invoice generator")
            cnt["pharmacy_below" if doc.get("item_layout") == "below" else
                "receipt_ocr_style" if lay == "receipt" and doc["ocr"]["on"] else lay] += 1
    tot = sum(cnt.values())
    print("synth mix (1/20 sample): " + ", ".join(f"{k} {v / tot:.0%}" for k, v in cnt.items()), flush=True)


def stage_tokenizer(cfg: Cfg) -> Path:
    tok = cfg.run_dir / "tokenizer.json"
    proc = cfg.processed
    run(py(cfg.research / "phase2" / "train_tokenizer.py", "--dirs", cfg.synth_train / "labels",
           proc / "cord" / "labels", proc / "sroie" / "labels", "--splits", cfg.splits_path,
           "--vocab-size", cfg.vocab_size, "--out", tok), "tokenizer BPE")
    if not tok.exists():
        raise StepFailed("tokenizer.json missing")
    return tok


def stage_train(cfg: Cfg) -> None:
    proc = cfg.processed
    cmd = py(cfg.research / "phase2" / "train.py", "--synth-dir", cfg.synth_train, "--synth-dev-dir", cfg.synth_dev,
             "--real-dirs", proc / "cord", proc / "sroie", "--splits", cfg.splits_path,
             "--tokenizer", cfg.run_dir / "tokenizer.json", "--out", cfg.run_dir, "--config", cfg.config,
             "--epochs", cfg.epochs, "--batch-size", cfg.batch_size, "--lr", cfg.lr, "--patience", cfg.patience,
             "--real-repeat", cfg.real_repeat, "--sroie-repeat", cfg.sroie_repeat, "--log-every", cfg.log_every)
    if cfg.max_real:
        cmd += ["--max-real", cfg.max_real]
    if cfg.device:
        cmd += ["--device", cfg.device]
    if cfg.mirror_dir:
        cmd += ["--mirror-dir", cfg.mirror_dir]
    run(cmd, "train")
    for f in ("best.pt", "calibration.json", "metrics.json"):
        if not (cfg.run_dir / f).exists():
            raise StepFailed(f"train finished without {f}")


def stage_export(cfg: Cfg) -> None:
    r = cfg.run_dir
    run(py(cfg.research / "phase2" / "export_onnx.py", "--checkpoint", r / "best.pt", "--tokenizer",
           r / "tokenizer.json", "--out", r / "onnx", "--calibration", r / "calibration.json",
           "--min-agree", cfg.min_agree),
        "export ONNX + INT8 + parity")  # exit 1 = parity failed, exit 2 = size > 20 MB -> StepFailed
    # (on failure best.pt and calibration.json are intact in the run dir: fix and re-run only this stage)


def stage_package(cfg: Cfg) -> Path:
    r = cfg.run_dir
    members = {"model_int8.onnx": r / "onnx" / "model_int8.onnx", "tokenizer.json": r / "onnx" / "tokenizer.json",
               "calibration.json": r / "calibration.json", "metrics.json": r / "metrics.json",
               "export_report.json": r / "onnx" / "export_report.json", "labels.json": r / "onnx" / "labels.json"}
    missing = [k for k, v in members.items() if not v.exists()]
    if missing:
        raise StepFailed(f"cannot package, missing: {missing}")
    zp = cfg.out / ZIP_NAME
    with zipfile.ZipFile(zp, "w", zipfile.ZIP_DEFLATED) as z:
        for arc, f in members.items():
            z.write(f, arc)
    print(f"packaged {zp} ({zp.stat().st_size / 1e6:.2f} MB): {sorted(members)}", flush=True)
    return zp


def stage_deliver(cfg: Cfg, zp: Path) -> None:
    """Download in the browser (Colab) and copy to Drive when it is mounted. Both are best effort and say so."""
    drive = Path("/content/drive/MyDrive")
    if drive.is_dir():
        dst = drive / "pine"
        dst.mkdir(parents=True, exist_ok=True)
        shutil.copy2(zp, dst / zp.name)
        print(f"copied to Drive: {dst / zp.name}", flush=True)
    else:
        print("Drive not mounted: skipped Drive copy", flush=True)
    try:
        from google.colab import files  # type: ignore
        files.download(str(zp))
    except ImportError:
        print(f"not in Colab: take the zip from {zp}", flush=True)


def stage_gates(cfg: Cfg) -> None:
    run(py(cfg.research / "phase2" / "gates.py", "--run", cfg.run_dir), "gate table")


# ---------------------------------------------------------------- CLI
STAGES = ["setup", "data", "synth", "tokenizer", "train", "export", "package", "gates"]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[2])
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--stages", nargs="+", default=STAGES, choices=STAGES)
    ap.add_argument("--source", default="local", choices=["git", "local"])
    ap.add_argument("--no-pip", action="store_true")
    ap.add_argument("--skip-download", action="store_true")
    for k, t in (("n_train", int), ("n_dev", int), ("epochs", int), ("patience", int), ("batch_size", int),
                 ("vocab_size", int), ("real_repeat", int), ("sroie_repeat", int), ("max_real", int), ("log_every", int)):
        ap.add_argument("--" + k.replace("_", "-"), type=t, default=getattr(Cfg, k))
    ap.add_argument("--min-agree", type=float, default=0.9)
    ap.add_argument("--layouts", default="mixed", help="synth layout mix: receipt | invoice | mixed")
    ap.add_argument("--config", default="full4")
    ap.add_argument("--device")
    a = ap.parse_args()
    cfg = Cfg(repo=a.repo, out=a.out, n_train=a.n_train, n_dev=a.n_dev, epochs=a.epochs, patience=a.patience,
              batch_size=a.batch_size, vocab_size=a.vocab_size, real_repeat=a.real_repeat, sroie_repeat=a.sroie_repeat, max_real=a.max_real,
              log_every=a.log_every, layouts=a.layouts, config=a.config, device=a.device, skip_download=a.skip_download, min_agree=a.min_agree)
    t0 = time.time()
    try:
        zp = None
        for s in a.stages:
            if s == "setup":
                stage_setup(cfg, a.source, pip=not a.no_pip)
            elif s == "package":
                zp = stage_package(cfg)
            else:
                globals()["stage_" + s](cfg)
    finally:
        print_timings()
    print(f"pipeline done in {time.time() - t0:.0f}s")


if __name__ == "__main__":
    try:
        main()
    except StepFailed as e:
        print("\nPIPELINE FAILED:", e, file=sys.stderr)
        sys.exit(1)
