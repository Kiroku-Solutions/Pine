"""Train Pine-SpatialGraphFormer from scratch (clean-room) on synth + CORD/SROIE label JSONs.

Data: processed label JSON schema of scripts/synth_receipts.py / convert_cord.py / convert_sroie.py.
  - synth  : --synth-dir (<dir>/labels or <dir>); deterministic split by doc index (i%20==0 dev, ==1 test).
             With --synth-dev-dir (generated with `synth_receipts.py --vocab-split dev`, i.e. product names DISJOINT
             from the train vocabulary) the dev slice of --synth-dir is trained on instead, and the dev dir is split
             by doc index: even -> dev (early stopping/temperature), odd -> test_synth_unseen (reported only).
  - real   : --real-dirs (processed/cord processed/sroie), split by research/splits.json (train/val/test).
  - pine   : optional --pine-real-dir + --pine-real-manifest (test_pine_real.json) -> extra test report only.
Never touches WildReceipt/XFUND/FUNSD. Training: AdamW, linear warmup + cosine decay, fp16 autocast on CUDA,
early stopping on dev (mean of field Macro-F1 and Line-Item F1), best checkpoint, temperature scaling of the node
logits on dev (calibration.json), final test report with eval_fields.py metrics.
Resumable: every epoch writes <out>/last.pt (model+optimizer+scheduler+scaler+history) atomically; a rerun with the
same --out resumes from it (--no-resume to disable). --mirror-dir copies last.pt/best.pt there each epoch (Drive).
Progress is printed every --log-every steps (flushed), never silent for long.

  python train.py --synth-dir data/synth --real-dirs data/processed/cord data/processed/sroie \
      --tokenizer tokenizer.json --out runs/p2 --config full4 --epochs 30
"""
from __future__ import annotations

import argparse
import json
import math
import random
import shutil
import sys
import time
from pathlib import Path

import numpy as np
import torch
import torch.nn.functional as F

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "scripts"))

import eval_fields as ev  # noqa: E402
from features import L2I, NODE_LABELS, Tok, collate, decode_doc, doc_features  # noqa: E402
from model import Config, SpatialGraphFormer, count_params, estimate_int8_mb  # noqa: E402


# ---------------------------------------------------------------- data
def _label_dir(d: Path) -> Path:
    return d / "labels" if (d / "labels").is_dir() else d


def load_dir(d: Path, limit: int = 0) -> list[dict]:
    files = sorted(_label_dir(d).glob("*.json"))
    if limit:
        files = files[:limit]
    return [json.loads(f.read_text(encoding="utf-8")) for f in files]


def synth_split(docs: list[dict]):
    tr, dv, te = [], [], []
    for k, d in enumerate(docs):
        (dv if k % 20 == 0 else te if k % 20 == 1 else tr).append(d)
    return tr, dv, te


def build_sets(a) -> dict[str, list[dict]]:
    sets = {"train": [], "dev": [], "test_synth": [], "test_synth_unseen": [], "test_real": [], "test_cord": [],
            "test_sroie": [], "test_pine_real": []}
    if a.synth_dir:
        tr, dv, te = synth_split(load_dir(Path(a.synth_dir), a.max_synth))
        sets["train"] += tr
        sets["test_synth"] += te
        if a.synth_dev_dir:
            sets["train"] += dv  # the unseen-vocabulary dir takes over the dev role
            ud = load_dir(Path(a.synth_dev_dir), a.max_synth_dev)
            sets["dev"] += ud[0::2]
            sets["test_synth_unseen"] += ud[1::2]
        else:
            sets["dev"] += dv
    if a.real_dirs:
        splits = json.loads(Path(a.splits).read_text(encoding="utf-8"))["splits"]
        where = {i: s for s, ids in splits.items() for i in ids}
        for d in a.real_dirs:
            for doc in load_dir(Path(d), a.max_real):
                s = where.get(doc["id"])
                if s == "train":
                    sets["train"] += [doc] * (a.sroie_repeat if doc.get("source") == "sroie" else a.real_repeat)
                elif s == "val":
                    sets["dev"].append(doc)
                elif s == "test":
                    sets["test_real"].append(doc)
                    if doc.get("source") in ("cord", "sroie"):
                        sets["test_" + doc["source"]].append(doc)
    if a.pine_real_dir and a.pine_real_manifest:
        ids = {i["id"] for i in json.loads(Path(a.pine_real_manifest).read_text(encoding="utf-8"))["items"]}
        sets["test_pine_real"] = [d for d in load_dir(Path(a.pine_real_dir)) if d["id"] in ids]
    return sets


def featurize(docs: list[dict], tok, name: str, every: int = 5000) -> list[dict]:
    out, t0 = [], time.time()
    for k, d in enumerate(docs, 1):
        out.append(doc_features(d, tok))
        if every and k % every == 0:
            print(f"  features[{name}] {k}/{len(docs)} ({time.time() - t0:.0f}s)", flush=True)
    return out


def _ceiling(docs: list[dict]):
    """Upper bound of line-item recall given the boxes the synthetic OCR dropped (None if no doc carries OCR info)."""
    docs = [d for d in docs if "ocr" in d and d.get("line_items")]
    n = sum(len(d["line_items"]) for d in docs)
    if not n:
        return None
    return round(sum(d["ocr"].get("items_recoverable", len(d["line_items"])) for d in docs) / n, 4)


def add_family_sets(sets: dict, feats: dict) -> None:
    """Split test_synth_unseen by layout family. *_receipt / *_invoice = documents WITHOUT OCR dropout (comparable with
    earlier runs and with the gates); *_all keeps the dropout docs (the evaluator then penalises missing boxes; the
    headline carries `ocr_recall_ceiling`, the recall no model can exceed)."""
    base, fb = sets.get("test_synth_unseen", []), feats.get("test_synth_unseen", [])
    def family(d):  # the pharmacy 'values-then-name' ticket is a thermal receipt but gated on its own row
        if d.get("item_layout") == "below":
            return "pharmacy_below"
        return d.get("layout")

    for fam in ("receipt", "invoice", "pharmacy_below"):
        idx = [i for i, d in enumerate(base) if family(d) == fam]
        nod = [i for i in idx if base[i].get("ocr", {}).get("n_dropped", 0) == 0]
        for suffix, sel in (("", nod), ("_all", idx)):
            sets[f"test_synth_unseen_{fam}{suffix}"] = [base[i] for i in sel]
            feats[f"test_synth_unseen_{fam}{suffix}"] = [fb[i] for i in sel]


def atomic_save(obj, path: Path):
    tmp = path.with_suffix(path.suffix + ".tmp")
    torch.save(obj, tmp)
    tmp.replace(path)


def node_loss(node, y, class_weight):
    """Node CE; targets == -100 (item-like amounts of docs without line-item labels, see features.derive_targets) are
    ignored: they contribute neither loss nor gradient."""
    return F.cross_entropy(node.float().transpose(1, 2), y, weight=class_weight, ignore_index=-100)


# ---------------------------------------------------------------- inference / eval
@torch.no_grad()
def forward_all(model, feats: list[dict], device, bs=32):
    """Returns per-doc (node_logits [n,17], link_pred [n]) numpy, in doc order."""
    model.eval()
    out = []
    order = sorted(range(len(feats)), key=lambda i: feats[i]["n"])
    res = {}
    for s in range(0, len(order), bs):
        idx = order[s:s + bs]
        b = collate([feats[i] for i in idx])
        node, link = model(b["subword_ids"].to(device), b["char_ids"].to(device), b["morph"].to(device),
                           b["bboxes"].to(device), b["attention_mask"].to(device))
        node, link = node.float().cpu(), link.float().cpu()
        for k, i in enumerate(idx):
            n = feats[i]["n"]
            res[i] = (node[k, :n].numpy(), link[k, :n, :n].argmax(-1).numpy() if n else np.zeros(0, int))
    return [res[i] for i in range(len(feats))]


def predict(model, docs, feats, device, temperature=1.0):
    preds = {}
    for d, f, (node, link) in zip(docs, feats, forward_all(model, feats, device)):
        if f["n"] == 0:
            preds[d["id"]] = {"id": d["id"], "line_items": [], "confidence": {}}
            continue
        z = node / temperature
        z = z - z.max(-1, keepdims=True)
        p = np.exp(z)
        p /= p.sum(-1, keepdims=True)
        preds[d["id"]] = decode_doc(f, p.argmax(-1), p.max(-1), link)
    return preds


def full_eval(model, docs, feats, device, temperature=1.0) -> dict:
    preds = predict(model, docs, feats, device, temperature)
    rep = ev.evaluate(docs, preds)
    rep["extended"] = ev.evaluate_extended(docs, preds)
    return rep


def _first(rep, prefix):
    return next((v for k, v in rep.items() if k.startswith(prefix)), None)


def headline(rep: dict) -> dict:
    x = rep["extended"]
    return {"macro_f1_4_fields": _first(rep, "macro_f1_4_fields"),
            "macro_f1_supported": _first(rep, "macro_f1_supported"),
            "line_item_f1": x["line_item_f1"]["f1"], "line_item_f1_strict": x["line_item_f1_strict"]["f1"],
            "two_row_grouping_f1": x["two_row_grouping_f1"]["f1"],
            "accounting_reconciliation_rate": x["accounting_reconciliation_rate"]["rate"],
            "brier": x["brier_score"]["value"], "ece": x["ece_10bin"], "n_docs": rep["n_docs"]}


def dev_score(h: dict) -> float:
    v = [x for x in (h["macro_f1_4_fields"], h["line_item_f1"]) if x is not None]
    return float(np.mean(v)) if v else 0.0


def node_macro_f1(model, feats, device):
    """Token-level macro-F1 over classes that occur in dev (informational)."""
    outs = forward_all(model, feats, device)
    conf = np.zeros((len(NODE_LABELS), len(NODE_LABELS)), dtype=np.int64)
    for f, (node, _) in zip(feats, outs):
        for t, p in zip(f["node_y"], node.argmax(-1)):
            if t >= 0:  # -100 = ignored target
                conf[t, p] += 1
    f1s = {}
    for c, name in enumerate(NODE_LABELS):
        tp, fp, fn = conf[c, c], conf[:, c].sum() - conf[c, c], conf[c, :].sum() - conf[c, c]
        if tp + fn:
            f1s[name] = round(2 * tp / max(1, 2 * tp + fp + fn), 4)
    return round(float(np.mean(list(f1s.values()))), 4), f1s


# ---------------------------------------------------------------- calibration
def fit_temperature(model, feats, device) -> dict:
    zs, ys = [], []
    for f, (node, _) in zip(feats, forward_all(model, feats, device)):
        zs.append(node)
        ys.append(f["node_y"])
    z, y = torch.from_numpy(np.concatenate(zs)), torch.from_numpy(np.concatenate(ys))
    nll0 = F.cross_entropy(z, y).item()
    logt = torch.zeros(1, requires_grad=True)
    opt = torch.optim.LBFGS([logt], lr=0.1, max_iter=100)

    def closure():
        opt.zero_grad()
        loss = F.cross_entropy(z / logt.exp(), y)
        loss.backward()
        return loss

    opt.step(closure)
    t = float(logt.detach().exp().clamp(0.05, 20.0))
    return {"node_temperature": round(t, 5), "dev_tokens": int(len(y)), "dev_nll_before": round(nll0, 5),
            "dev_nll_after": round(F.cross_entropy(z / t, y).item(), 5)}


# ---------------------------------------------------------------- train
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--synth-dir")
    ap.add_argument("--max-synth", type=int, default=0, help="use only the first N synth docs (0 = all)")
    ap.add_argument("--synth-dev-dir", help="synth docs generated with --vocab-split dev (unseen product names)")
    ap.add_argument("--max-synth-dev", type=int, default=0)
    ap.add_argument("--real-dirs", nargs="*", default=[])
    ap.add_argument("--splits", default=str(HERE.parent / "splits.json"))
    ap.add_argument("--max-real", type=int, default=0, help="use only the first N docs of each real dir (smoke tests)")
    ap.add_argument("--real-repeat", type=int, default=10, help="oversample CORD train docs xN")
    ap.add_argument("--sroie-repeat", type=int, default=3, help="oversample SROIE train docs xN")
    ap.add_argument("--pine-real-dir")
    ap.add_argument("--pine-real-manifest")
    ap.add_argument("--tokenizer", required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--config", default="full4", choices=["full4", "full5", "full6", "tiny"])
    ap.add_argument("--hidden", type=int, default=0, help="override H (full configs)")
    ap.add_argument("--epochs", type=int, default=30)
    ap.add_argument("--batch-size", type=int, default=32)
    ap.add_argument("--lr", type=float, default=5e-4)
    ap.add_argument("--weight-decay", type=float, default=0.01)
    ap.add_argument("--warmup-frac", type=float, default=0.06)
    ap.add_argument("--patience", type=int, default=5)
    ap.add_argument("--o-weight", type=float, default=0.5, help="CE weight of class O")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--device", default="cuda" if torch.cuda.is_available() else "cpu")
    ap.add_argument("--no-amp", action="store_true")
    ap.add_argument("--log-every", type=int, default=100, help="print training progress every N steps")
    ap.add_argument("--no-resume", action="store_true", help="ignore <out>/last.pt")
    ap.add_argument("--mirror-dir", type=Path, help="copy last.pt/best.pt here after every epoch (e.g. Drive)")
    a = ap.parse_args()

    random.seed(a.seed)
    np.random.seed(a.seed)
    torch.manual_seed(a.seed)
    dev = torch.device(a.device)
    amp = dev.type == "cuda" and not a.no_amp
    a.out.mkdir(parents=True, exist_ok=True)

    cfg = {"tiny": Config.tiny(), "full4": Config.full(4), "full5": Config.full(5), "full6": Config.full(6)}[a.config]
    if a.hidden and a.config != "tiny":
        cfg.hidden = a.hidden
        cfg.ffn = 4 * a.hidden
    tok = Tok(a.tokenizer)
    if tok.tk is not None and tok.tk.get_vocab_size() > cfg.vocab_size:
        sys.exit(f"tokenizer vocab {tok.tk.get_vocab_size()} > model vocab_size {cfg.vocab_size}")

    sets = build_sets(a)
    t0 = time.time()
    print({k: len(v) for k, v in sets.items()}, flush=True)
    feats = {k: featurize(v, tok, k) for k, v in sets.items()}
    add_family_sets(sets, feats)
    print("features done in", f"{time.time() - t0:.1f}s", flush=True)
    if not sets["train"] or not sets["dev"]:
        sys.exit("need train and dev docs")

    model = SpatialGraphFormer(cfg).to(dev)
    print(f"params: {count_params(model):,}  {estimate_int8_mb(model)}")
    opt = torch.optim.AdamW(model.parameters(), lr=a.lr, weight_decay=a.weight_decay)
    steps_per_epoch = math.ceil(len(feats["train"]) / a.batch_size)
    total = steps_per_epoch * a.epochs
    warm = max(1, int(a.warmup_frac * total))
    sched = torch.optim.lr_scheduler.LambdaLR(
        opt, lambda s: (s + 1) / warm if s < warm else 0.5 * (1 + math.cos(math.pi * (s - warm) / max(1, total - warm))))
    scaler = torch.amp.GradScaler("cuda", enabled=amp)
    cw = torch.ones(len(NODE_LABELS), device=dev)
    cw[L2I["O"]] = a.o_weight

    best, bad, hist, start_ep = -1.0, 0, [], 0
    ck, last = a.out / "best.pt", a.out / "last.pt"
    if last.exists() and not a.no_resume:
        st = torch.load(last, map_location=dev, weights_only=True)
        model.load_state_dict(st["model"])
        opt.load_state_dict(st["opt"])
        sched.load_state_dict(st["sched"])
        scaler.load_state_dict(st["scaler"])
        best, bad, hist, start_ep = st["best"], st["bad"], st["hist"], st["epoch"]
        print(f"RESUMED from {last} at epoch {start_ep}/{a.epochs} (best dev {best:.4f})", flush=True)
    t_train = time.time()
    for ep in range(start_ep, a.epochs):
        if bad >= a.patience:
            print("early-stop state restored; skipping remaining epochs", flush=True)
            break
        model.train()
        perm = np.random.RandomState(a.seed * 1000 + ep).permutation(len(feats["train"]))
        tl, t1, nstep = 0.0, time.time(), 0
        for s in range(0, len(perm), a.batch_size):
            b = {k: v.to(dev) for k, v in collate([feats["train"][i] for i in perm[s:s + a.batch_size]]).items()}
            with torch.autocast(device_type=dev.type, dtype=torch.float16, enabled=amp):
                node, link = model(b["subword_ids"], b["char_ids"], b["morph"], b["bboxes"], b["attention_mask"])
            loss = node_loss(node, b["node_y"], cw)
            if (b["link_y"] != -100).any():
                loss = loss + F.cross_entropy(link.float().transpose(1, 2), b["link_y"], ignore_index=-100)
            opt.zero_grad(set_to_none=True)
            scaler.scale(loss).backward()
            scaler.unscale_(opt)
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            scaler.step(opt)
            scaler.update()
            sched.step()
            tl += loss.item()
            nstep += 1
            if a.log_every and nstep % a.log_every == 0:
                el = time.time() - t1
                print(f"  ep {ep + 1} step {nstep}/{steps_per_epoch} loss {tl / nstep:.4f} "
                      f"{el:.0f}s elapsed, epoch ETA {el / nstep * (steps_per_epoch - nstep):.0f}s", flush=True)
        h = headline(full_eval(model, sets["dev"], feats["dev"], dev))
        sc = dev_score(h)
        hist.append({"epoch": ep + 1, "train_loss": round(tl / steps_per_epoch, 4), "dev": h, "dev_score": round(sc, 4)})
        hist[-1]["seconds"] = round(time.time() - t1, 1)
        print(f"ep {ep + 1}/{a.epochs} loss {tl / steps_per_epoch:.4f} dev_score {sc:.4f} "
              f"macroF1 {h['macro_f1_4_fields']} LI-F1 {h['line_item_f1']} (strict {h['line_item_f1_strict']}) ({time.time() - t1:.0f}s)", flush=True)
        if sc > best:
            best, bad = sc, 0
            atomic_save({"config": cfg.to_dict(), "state_dict": model.state_dict(), "epoch": ep + 1,
                         "dev_score": sc}, ck)
        else:
            bad += 1
        atomic_save({"model": model.state_dict(), "opt": opt.state_dict(), "sched": sched.state_dict(),
                     "scaler": scaler.state_dict(), "best": best, "bad": bad, "hist": hist, "epoch": ep + 1}, last)
        if a.mirror_dir:
            try:
                a.mirror_dir.mkdir(parents=True, exist_ok=True)
                for f in (last, ck):
                    if f.exists():
                        shutil.copy2(f, a.mirror_dir / f.name)
            except OSError as e:  # mirroring is best effort; the local checkpoint is the source of truth
                print("WARNING: mirror failed:", e, flush=True)
        print(f"checkpoint saved: {last} (epoch {ep + 1})", flush=True)
        if bad >= a.patience:
            print(f"early stop at epoch {ep + 1}", flush=True)
            break

    state = torch.load(ck, map_location=dev, weights_only=True)
    model.load_state_dict(state["state_dict"])
    cal = fit_temperature(model, feats["dev"], dev)
    nm, per_class = node_macro_f1(model, feats["dev"], dev)
    cal.update({"dev_node_macro_f1": nm, "dev_node_f1_per_class": per_class, "labels": NODE_LABELS})
    (a.out / "calibration.json").write_text(json.dumps(cal, indent=1), encoding="utf-8")
    print("calibration:", {k: cal[k] for k in ("node_temperature", "dev_nll_before", "dev_nll_after")})

    report = {"config": cfg.to_dict(), "params": count_params(model), "size_estimate": estimate_int8_mb(model),
              "best_epoch": state["epoch"], "history": hist,
              "train_seconds_this_run": round(time.time() - t_train, 1),
              "set_sizes": {k: len(v) for k, v in sets.items()}, "calibration": cal, "test": {}}
    for name in ("test_synth", "test_synth_unseen", "test_synth_unseen_receipt", "test_synth_unseen_invoice",
                 "test_synth_unseen_pharmacy_below", "test_synth_unseen_receipt_all", "test_synth_unseen_invoice_all",
                 "test_synth_unseen_pharmacy_below_all", "test_real", "test_cord",
                 "test_sroie", "test_pine_real"):
        if sets.get(name):
            report["test"][name] = {"uncalibrated": headline(full_eval(model, sets[name], feats[name], dev, 1.0)),
                                    "calibrated": headline(full_eval(model, sets[name], feats[name], dev, cal["node_temperature"]))}
            for k in ("uncalibrated", "calibrated"):
                report["test"][name][k]["ocr_recall_ceiling"] = _ceiling(sets[name])
    (a.out / "metrics.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
    print(json.dumps(report["test"], indent=1))
    print("gates: run phase2/gates.py (macroF1>=0.90 test_real, LI-F1>=0.85 test_cord + test_synth_unseen, "
          "2-row F1>=0.85)", flush=True)


if __name__ == "__main__":
    main()
