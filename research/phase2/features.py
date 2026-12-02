"""Phase 2 data layer for Pine-SpatialGraphFormer (clean-room, stdlib + numpy only; torch imported lazily).

Turns a processed label JSON (synth_receipts.py / convert_cord.py / convert_sroie.py schema) into model
inputs and training targets, and decodes model outputs back into the prediction schema consumed by
research/scripts/eval_fields.py.

Model inputs per document (N = number of OCR words, reading order, N <= MAX_NODES):
  subword_ids [N,4] int64   first 4 BPE ids of the word (0 = pad)
  char_ids    [N,16] int64  first 8 + last 8 chars (0 = pad, 96 = unknown char)
  morph       [N,16] f32    16 deterministic morphological features (MORPH_NAMES)
  bboxes      [N,6] f32     x0,y0,x1,y1,w,h, ALL divided by one scale max(W,H) of the OCR extent -> [0,1]
Targets:
  node_y [N] int            index into NODE_LABELS (model.py)
  link_y [N] int            index of the anchor node of the item the word belongs to (-1 = no link loss)

NOTE on supervision of the 17 classes. The processed corpora only carry BIO labels for
MERCHANT/DATE/TOTAL/TAX (+ item_id on synth and CORD). The remaining classes are DERIVED here
(`derive_targets`): item roles by matching word text against line_items fields, SUBTOTAL/DISCOUNT/TIP/
DELIVERY/PAYMENT_CHANGE/TAX_BASE by the row keyword, CURRENCY by symbol. This derivation is exact on
synth, approximate on CORD/SROIE (SROIE has no line items at all; TAX_BASE is never produced by the
generator). Classes with no support in the training data will not be learned; see README.
"""
from __future__ import annotations

import math
import re
from pathlib import Path

import numpy as np

MAX_NODES = 256
N_SUB, N_CHAR = 4, 16
N_MORPH = 16
CHAR_UNK = 96  # printable ASCII 32..126 -> 1..95, everything else -> 96, pad -> 0

# NODE_LABELS is the single source of truth, defined in model.py; mirrored here without importing torch.
NODE_LABELS = ["O", "MERCHANT", "DATE", "TOTAL", "SUBTOTAL", "TAX", "TAX_BASE", "TIP", "DISCOUNT", "DELIVERY",
               "PAYMENT_CHANGE", "ITEM_DESC", "ITEM_QTY", "ITEM_UNIT_PRICE", "ITEM_TOTAL", "ITEM_DISCOUNT",
               "CURRENCY"]
L2I = {n: i for i, n in enumerate(NODE_LABELS)}
ITEM_ROLES = {L2I[k] for k in ("ITEM_DESC", "ITEM_QTY", "ITEM_UNIT_PRICE", "ITEM_TOTAL", "ITEM_DISCOUNT")}

MORPH_NAMES = ["is_amount_2dec", "is_amount_4dec", "is_grouped_int", "is_small_int_qty", "is_decimal_qty",
               "is_percent", "is_date_candidate", "is_time_candidate", "is_long_id_sku", "has_currency_sym",
               "digit_ratio", "upper_ratio", "alpha_ratio", "log_token_len", "ocr_confidence",
               "is_split_decimal_neighbor"]

CURRENCY_TOKENS = {"$", "S/", "S/.", "£", "€", "RM", "USD", "US$", "EUR", "COP", "MXN"}
_RE = {
    "a2": re.compile(r"^[^\d]{0,3}-?\d{1,3}([.,]\d{3})*[.,]\d{2}$|^[^\d]{0,3}-?\d+[.,]\d{2}$"),
    "a4": re.compile(r"^[^\d]{0,3}-?\d+[.,]\d{4}$"),
    "grp": re.compile(r"^\d{1,3}([.,]\d{3})+$"),
    "qty": re.compile(r"^\d{1,2}$"),
    "dq": re.compile(r"^\d{1,3}[.,]\d{3}$"),
    "pct": re.compile(r"^\d+([.,]\d+)?\s?%$"),
    "date": re.compile(r"\d{1,4}[-/.]\d{1,2}[-/.]\d{2,4}"),
    "time": re.compile(r"^\d{1,2}:\d{2}(:\d{2})?"),
    "sku": re.compile(r"^\d{5,}$"),
    "num": re.compile(r"^[\d.,\-$£€]+$"),
    "sep_end": re.compile(r"\d[.,]$"),
    "glue": re.compile(r"^(?P<a>.*[A-Za-z][^\d]*?)(?P<n>[.,]?\d[\d.,]*)$"),  # 'JABON13.1923' (OCR glued word+amount)
}


def numlike(t: str) -> bool:
    """Mostly digits/separators (tolerates one O/I-for-digit OCR slip such as '4O.8986')."""
    return (len(t) > 0 and any(c.isdigit() for c in t) and all(c.isdigit() or c in ".,-$£€OoIl" for c in t))


def fix_digits(t: str) -> str:
    """O->0, I/l->1 inside a token that is mostly digits (OCR slip repair for amount fields)."""
    return t.replace("O", "0").replace("o", "0").replace("I", "1").replace("l", "1") if numlike(t.replace("O", "0").replace("I", "1")) else t



# ---------------------------------------------------------------- per-word features
def char_ids(text: str) -> list[int]:
    t = text if len(text) <= N_CHAR else text[:8] + text[-8:]
    out = [(ord(c) - 31) if 32 <= ord(c) <= 126 else CHAR_UNK for c in t]
    return out + [0] * (N_CHAR - len(out))


def morph_features(text: str, conf: float = 1.0, split_neighbor: bool = False) -> list[float]:
    t = text.strip()
    n = max(1, len(t))
    digits = sum(c.isdigit() for c in t)
    alpha = sum(c.isalpha() for c in t)
    upper = sum(c.isupper() for c in t)
    f = [
        float(bool(_RE["a2"].match(t))), float(bool(_RE["a4"].match(t))), float(bool(_RE["grp"].match(t))),
        float(bool(_RE["qty"].match(t)) and 1 <= int(t) <= 99), float(bool(_RE["dq"].match(t))),
        float(bool(_RE["pct"].match(t))), float(bool(_RE["date"].search(t))), float(bool(_RE["time"].match(t))),
        float(bool(_RE["sku"].match(t))), float(any(c in "$£€" for c in t) or t.upper() in CURRENCY_TOKENS),
        digits / n, upper / n, alpha / n, math.log1p(len(t)) / 3.0, float(conf),
        float(split_neighbor or bool(_RE["sep_end"].search(t))),
    ]
    return f


def reading_order(boxes: list[list[float]]) -> tuple[list[int], list[int]]:
    """(order, row_id_per_ORIGINAL_index). Chain-cluster by centre-y with 0.6*median height tolerance."""
    if not boxes:
        return [], []
    hs = sorted(max(1.0, b[3] - b[1]) for b in boxes)
    thr = 0.6 * hs[len(hs) // 2]
    idx = sorted(range(len(boxes)), key=lambda i: (boxes[i][1] + boxes[i][3]) / 2)
    rows, cur, last = [], [], None
    for i in idx:
        cy = (boxes[i][1] + boxes[i][3]) / 2
        if last is not None and cy - last > thr:
            rows.append(cur)
            cur = []
        cur.append(i)
        last = cy
    rows.append(cur)
    order, row_of = [], [0] * len(boxes)
    for r, members in enumerate(rows):
        members.sort(key=lambda i: boxes[i][0])
        for i in members:
            row_of[i] = r
        order += members
    return order, row_of


# ---------------------------------------------------------------- target derivation
_KW = [  # (role, first-word prefixes)
    ("SUBTOTAL", ("SUBTOTAL", "SUB-TOTAL", "SUB")),
    ("DISCOUNT", ("DESC", "DESCUENTO", "DISCOUNT", "SAVINGS", "COUPON", "AHORRO", "DTO")),
    ("TIP", ("PROPINA", "TIP", "SERVICE", "SERVICIO", "SVC", "GRATUITY")),
    ("DELIVERY", ("ENVIO", "ENVÍO", "DELIVERY", "DOMICILIO", "FLETE", "SHIPPING")),
    ("PAYMENT_CHANGE", ("EFECTIVO", "CASH", "CAMBIO", "CHANGE", "TARJETA", "CARD", "PAGO", "PAID", "TENDER",
                        "VISA", "MASTERCARD", "DEBIT", "CREDIT")),
]
_BASE_KW = ("SUBTOTAL", "BASE", "TARIFA", "NETO", "GRAVADO", "TAXABLE")


def _row_role(first: str, has_pct: bool) -> str | None:
    f = first.upper().strip(":.")
    if has_pct and any(f.startswith(k) for k in _BASE_KW):
        return "TAX_BASE"
    for role, kws in _KW:
        if any(f == k or (len(k) >= 4 and f.startswith(k)) for k in kws):
            return role
    return None


IGNORE = -100  # node target that the loss skips (cross_entropy ignore_index)
_RP = re.compile(r"^rp\.?$", re.I)
# CORD source field -> role. Modifiers (sub_*), row numbers, per-item discounts and others are NOT item roles.
_CORD_ROLE = {"nm": "ITEM_DESC", "cnt": "ITEM_QTY", "unitprice": "ITEM_UNIT_PRICE", "price": "ITEM_TOTAL"}


def _cord_role(w: dict) -> str:
    """Role of a word that carries the CORD source field (`word['cord_field']`, scripts/convert_cord.py)."""
    role = _CORD_ROLE.get(w["cord_field"], "O")
    if role in ("ITEM_UNIT_PRICE", "ITEM_TOTAL") and _RP.match(w["text"].strip()):
        return "O"  # the 'Rp' prefix token is not part of the amount
    return role


def _item_role(w: dict, it: dict | None) -> str:
    t = w["text"]
    if it is None:
        return "ITEM_DESC"
    if it.get("kind") == "discount" and _RE["num"].match(t):
        return "ITEM_DISCOUNT"
    pr, un, qy = it.get("price"), it.get("unit_price"), it.get("qty")
    if pr and t == pr:
        return "ITEM_TOTAL"
    if un and t == un:
        return "ITEM_UNIT_PRICE"
    if qy and t == qy and t.isdigit():
        return "ITEM_QTY"
    if qy and fix_digits(t) == qy and t.upper() in ("O", "I", "L"):
        return "ITEM_QTY"
    if qy and t == qy and numlike(t):  # weighed items: '0.350' KG x 2.50
        return "ITEM_QTY"
    m = _RE["glue"].match(t)
    if m and not numlike(t):
        n = m.group("n").lstrip(".,")
        if len(n) >= 2 and un and un.endswith(n):
            return "ITEM_UNIT_PRICE"
        if len(n) >= 2 and pr and pr.endswith(n):
            return "ITEM_TOTAL"
    if numlike(t):
        tt = fix_digits(t)
        if pr and (pr.startswith(tt) or pr.endswith(tt)):  # OCR-split price fragment / O-for-0 slip
            return "ITEM_TOTAL"
        if un and (un.startswith(tt) or un.endswith(tt)):
            return "ITEM_UNIT_PRICE"
        if tt.isdigit() and len(tt) <= 2:
            return "ITEM_QTY"
        return "ITEM_TOTAL" if (pr and not un) or not pr else "ITEM_UNIT_PRICE"
    return "ITEM_DESC"


def derive_targets(doc: dict) -> tuple[list[int], list[int]]:
    """Return (node_label_idx, anchor_idx) per ORIGINAL word index; anchor -1 = not an item word."""
    words = doc["words"]
    n = len(words)
    boxes = [w["box"] for w in words]
    if all("row" in w for w in words):
        row_of = [w["row"] for w in words]
    else:
        row_of = reading_order(boxes)[1]
    items = doc.get("line_items") or []
    lab = ["O"] * n
    for i, w in enumerate(words):
        b = w.get("label", "O")
        if b != "O":
            lab[i] = b[2:]
        elif "role" in w:  # explicit role (synthetic invoices): no text/row heuristics for this word
            lab[i] = w["role"]
        elif w.get("cord_field"):
            lab[i] = _cord_role(w)
        elif w.get("item_id") is not None and w["item_id"] >= 0:
            k = w["item_id"]
            lab[i] = _item_role(w, items[k] if k < len(items) else None)
        elif w["text"] in CURRENCY_TOKENS:
            lab[i] = "CURRENCY"
    by_row: dict[int, list[int]] = {}
    for i in range(n):
        by_row.setdefault(row_of[i], []).append(i)
    for members in by_row.values():
        members.sort(key=lambda i: boxes[i][0])
        first = next((words[i]["text"] for i in members if any(c.isalpha() for c in words[i]["text"])), "")
        has_pct = any(_RE["pct"].match(words[i]["text"]) for i in members)
        role = _row_role(first, has_pct) if first else None
        if role:
            for i in members:
                t = words[i]["text"]
                if lab[i] == "O" and "role" not in words[i] and not words[i].get("cord_field") and _RE["num"].match(t) and any(c.isdigit() for c in t) and not _RE["pct"].match(t):
                    lab[i] = role
    if doc.get("line_items") is None:  # no line-item annotation (SROIE): item-row amounts are unlabelled, not negatives -> loss ignores them
        for i, w in enumerate(words):
            if lab[i] == "O" and _RE["a2"].match(w["text"].strip()):
                lab[i] = "IGNORE"
    anchor = [-1] * n
    groups: dict[int, list[int]] = {}
    for i, w in enumerate(words):
        if w.get("item_id") is not None and w["item_id"] >= 0 and lab[i] in L2I and L2I[lab[i]] in ITEM_ROLES:
            groups.setdefault(w["item_id"], []).append(i)
    for k, members in groups.items():
        it = items[k] if k < len(items) else {}
        pr = it.get("price")
        nums = sorted((i for i in members if lab[i] in ("ITEM_TOTAL", "ITEM_UNIT_PRICE") and numlike(words[i]["text"])
                       and not words[i].get("cord_field")),
                      key=lambda i: (row_of[i], boxes[i][0]))
        if pr:  # rightmost numeric tokens that spell the price are ITEM_TOTAL, earlier numeric tokens the unit price
            for kk in range(1, len(nums) + 1):
                if "".join(fix_digits(words[i]["text"]) for i in nums[-kk:]) == pr:
                    for i in nums[:-kk]:
                        lab[i] = "ITEM_UNIT_PRICE"
                    for i in nums[-kk:]:
                        lab[i] = "ITEM_TOTAL"
                    break
        tot = [i for i in members if lab[i] == "ITEM_TOTAL"]
        a = min(tot, key=lambda i: boxes[i][0]) if tot else members[0]
        for i in members:
            anchor[i] = a
    return [IGNORE if x == "IGNORE" else L2I[x] for x in lab], anchor


# ---------------------------------------------------------------- tokenizer + doc features
class Tok:
    """Thin wrapper over a `tokenizers` BPE json (lowercasing is part of the tokenizer)."""

    def __init__(self, path: str | Path | None):
        self.tk = None
        self.cache: dict[str, list[int]] = {}
        if path:
            from tokenizers import Tokenizer
            self.tk = Tokenizer.from_file(str(path))

    def ids(self, text: str) -> list[int]:
        r = self.cache.get(text)
        if r is None:
            if self.tk is None:  # fallback: stable hash of the lowercased word, only for tests without a tokenizer
                r = [1 + (hash_str(text) % 4000)]
            else:
                r = self.tk.encode(text).ids[:N_SUB]
            r = r[:N_SUB] + [0] * (N_SUB - len(r[:N_SUB]))
            self.cache[text] = r
        return r


def hash_str(s: str) -> int:
    h = 2166136261
    for c in s.lower():
        h = ((h ^ ord(c)) * 16777619) & 0xFFFFFFFF
    return h


def doc_features(doc: dict, tok: Tok, with_targets: bool = True, max_nodes: int = MAX_NODES) -> dict:
    words = doc["words"]
    n0 = len(words)
    boxes = [[float(v) for v in w["box"]] for w in words]
    order, row_of = reading_order(boxes)
    order = order[:max_nodes]
    inv = {o: k for k, o in enumerate(order)}
    ow = [words[i] for i in order]
    ob = np.array([boxes[i] for i in order], dtype=np.float32).reshape(-1, 4)
    n = len(order)
    if n:
        scale = max(1.0, float(max(ob[:, 2].max(), ob[:, 3].max())))
        ob = ob / scale
    bb = np.concatenate([ob, (ob[:, 2:3] - ob[:, 0:1]), (ob[:, 3:4] - ob[:, 1:2])], 1) if n else np.zeros((0, 6), np.float32)
    # split-decimal neighbour: previous word on the same row ends in "<digit><sep>" and touches this box
    sn = [False] * n
    for k in range(1, n):
        a, b = ow[k - 1]["text"], ow[k]["text"]
        if _RE["sep_end"].search(a) and row_of[order[k - 1]] == row_of[order[k]] and b.replace(" ", "").isdigit():
            sn[k] = True
    morph = np.array([morph_features(w["text"], float(w.get("conf", 1.0)), sn[k]) for k, w in enumerate(ow)],
                     dtype=np.float32).reshape(n, N_MORPH)
    out = {
        "id": doc.get("id"), "n": n, "n_total_words": n0,
        "subword_ids": np.array([tok.ids(w["text"]) for w in ow], dtype=np.int64).reshape(n, N_SUB),
        "char_ids": np.array([char_ids(w["text"]) for w in ow], dtype=np.int64).reshape(n, N_CHAR),
        "morph": morph, "bboxes": bb.astype(np.float32),
        "texts": [w["text"] for w in ow], "rows": [row_of[i] for i in order],
    }
    if with_targets:
        ny, anc = derive_targets(doc)
        out["node_y"] = np.array([ny[i] for i in order], dtype=np.int64)
        out["link_y"] = np.array([inv.get(anc[i], -1) if anc[i] >= 0 else -1 for i in order], dtype=np.int64)
    return out


def collate(feats: list[dict]):
    """Pad a list of doc_features into a torch batch dict (+ attention_mask)."""
    import torch
    b, nmax = len(feats), max(1, max(f["n"] for f in feats))
    t = {
        "subword_ids": torch.zeros(b, nmax, N_SUB, dtype=torch.long),
        "char_ids": torch.zeros(b, nmax, N_CHAR, dtype=torch.long),
        "morph": torch.zeros(b, nmax, N_MORPH),
        "bboxes": torch.zeros(b, nmax, 6),
        "attention_mask": torch.zeros(b, nmax, dtype=torch.long),
        "node_y": torch.full((b, nmax), -100, dtype=torch.long),
        "link_y": torch.full((b, nmax), -100, dtype=torch.long),
    }
    for i, f in enumerate(feats):
        n = f["n"]
        if not n:
            continue
        t["subword_ids"][i, :n] = torch.from_numpy(f["subword_ids"])
        t["char_ids"][i, :n] = torch.from_numpy(f["char_ids"])
        t["morph"][i, :n] = torch.from_numpy(f["morph"])
        t["bboxes"][i, :n] = torch.from_numpy(f["bboxes"])
        t["attention_mask"][i, :n] = 1
        if "node_y" in f:
            t["node_y"][i, :n] = torch.from_numpy(f["node_y"])
            ly = torch.from_numpy(f["link_y"]).clone()
            ly[ly < 0] = -100
            t["link_y"][i, :n] = ly
    return t


# ---------------------------------------------------------------- decoding to eval_fields schema
def _join_amount(texts):
    return "".join(fix_digits(t) for t in texts)


_QTY_TOK = re.compile(r"^(x\d+|\d+\s*x|x)$", re.I)
# OCR returns a whole phrase box, so "2 SUNDAE" arrives as one word the model calls a name: with no quantity read, a leading
# number followed by a word is the quantity. shortcut: "7 UP" reads as qty 7, name "UP"; it only applies when no ITEM_QTY exists.
_LEAD_QTY = re.compile(r"^(\d{1,3}(?:[.,]\d{1,3})?)\s+([^\W\d_].*)$")
_PACK = re.compile(r"^x\d{2,}$", re.I)  # 'X12'/'X99' inside a name is a pack size, not a quantity (CORD uses x1..x4)
_RP_PRE = re.compile(r"^rp\.?", re.I)
_CLEAN_AMT = re.compile(r"^[^\d\-]{0,3}-?(\d{1,3}([.,]\d{3})*([.,]\d{1,2})?|\d+([.,]\d+)?)$")


def _qty_value(qty_toks: list[str], desc_toks: list[str]) -> str | None:
    """Quantity text. qty_toks: ITEM_QTY-labelled tokens (joined by space as before; 'x2'/'2x' -> digits); desc_toks:
    qty-looking tokens the model called ITEM_DESC (used only when there is no real quantity). A bare 'x' means 1 and
    is ignored whenever a numeric quantity exists ('1' + 'x' -> '1')."""
    bare = lambda t: t.strip().lower() == "x"  # noqa: E731

    def val(t: str) -> str:
        t = t.strip()
        if _QTY_TOK.match(t):
            m = re.search(r"\d+", t)
            return m.group(0) if m else "1"
        return fix_digits(t)

    real = [val(t) for t in qty_toks if not bare(t)]
    if real:
        return " ".join(real)
    cand = [val(t) for t in desc_toks if not bare(t)] or [val(t) for t in qty_toks + desc_toks]
    return cand[0] if cand else None


def _item_amount(toks: list[str]) -> str:
    """Amount of an item field from its tokens. 'Rp' prefix tokens are dropped; if the joined string is not one clean
    amount (the model tagged a unit price AND the line total, e.g. '35.00035.000') the longest clean prefix wins."""
    toks = [t for t in toks if not _RP.match(t.strip())]
    toks = [_RP_PRE.sub("", t) if re.match(r"^rp\.?\d", t, re.I) else t for t in toks]
    full = _join_amount(toks)
    if _CLEAN_AMT.match(full):
        return full
    for k in range(len(toks) - 1, 0, -1):
        j = _join_amount(toks[:k])
        if _CLEAN_AMT.match(j):
            return j
    return full


def _unglue(t: str):
    """'JABON13.1923' -> ('JABON', '13.1923'); plain tokens -> (None, t)."""
    m = _RE["glue"].match(t)
    if m and not numlike(t) and len(m.group("n").lstrip(".,")) >= 2:
        return m.group("a"), m.group("n")
    return None, t


def _best_row_group(idx: list[int], rows: list[int], conf: np.ndarray) -> list[int]:
    by: dict[int, list[int]] = {}
    for i in idx:
        by.setdefault(rows[i], []).append(i)
    return max(by.values(), key=lambda g: float(np.mean([conf[i] for i in g]))) if by else []


def decode_doc(f: dict, node_pred: np.ndarray, node_conf: np.ndarray, link_pred: np.ndarray) -> dict:
    """node_pred/node_conf/link_pred are length-N arrays (conf = temperature-scaled prob of the predicted class)."""
    n, texts, rows = f["n"], f["texts"], f["rows"]
    pos = lambda i: (rows[i], i)  # noqa: E731  (nodes are already in reading order)
    by = {c: [i for i in range(n) if node_pred[i] == L2I[c]] for c in NODE_LABELS}
    pred: dict = {"id": f["id"], "confidence": {}}
    if by["MERCHANT"]:
        g = sorted(by["MERCHANT"], key=pos)
        pred["merchant"] = " ".join(texts[i] for i in g)
        pred["confidence"]["MERCHANT"] = float(np.mean([node_conf[i] for i in g]))
    for c, key in (("DATE", "date"), ("TOTAL", "total"), ("TAX", "tax")):
        if by[c]:
            g = sorted(_best_row_group(by[c], rows, node_conf), key=pos)
            pred[key] = " ".join(texts[i] for i in g) if c == "DATE" else _join_amount(texts[i] for i in g)
            pred["confidence"][c] = float(np.mean([node_conf[i] for i in g]))
    for c, key in (("SUBTOTAL", "subtotal"), ("TIP", "tip"), ("DISCOUNT", "discount"), ("DELIVERY", "delivery")):
        if by[c]:
            g = sorted(_best_row_group(by[c], rows, node_conf), key=pos)
            pred[key] = _join_amount(texts[i] for i in g)
    # line items: follow link pointers to a root (<=4 hops), group by root
    item_nodes = [i for i in range(n) if int(node_pred[i]) in ITEM_ROLES]
    groups: dict[int, list[int]] = {}
    for i in item_nodes:
        r = i
        for _ in range(4):
            nx = int(link_pred[r])
            if nx == r or nx < 0 or nx >= n:
                break
            r = nx
        groups.setdefault(r, []).append(i)
    items = []
    for members in groups.values():
        members.sort(key=pos)
        sel = lambda role: [i for i in members if node_pred[i] == L2I[role]]  # noqa: E731
        tot = sel("ITEM_TOTAL") or sel("ITEM_DISCOUNT")
        if not tot:
            continue
        desc = sel("ITEM_DESC")
        qty_desc = [i for i in desc if _QTY_TOK.match(texts[i].strip()) and not _PACK.match(texts[i].strip())]  # 'x2' / '1X' / '1 x' the model called a name
        parts = [(pos(i), texts[i]) for i in desc if i not in qty_desc]
        amt = {}
        for role, idxs in (("u", sel("ITEM_UNIT_PRICE")), ("t", tot)):
            toks = []
            for i in idxs:
                pre, num = _unglue(texts[i])
                if pre and _RP.match(pre.strip()):
                    pre = None  # 'Rp35.000' is one price token, not a name 'Rp' + amount
                if pre:
                    parts.append((pos(i), pre))
                toks.append(num)
            amt[role] = _item_amount(toks)
        name = " ".join(t for _, t in sorted(parts)) or None
        qty = _qty_value([texts[i] for i in sel("ITEM_QTY")], [texts[i] for i in qty_desc])
        lead = _LEAD_QTY.match(name) if name and qty is None else None
        if lead:
            qty, name = lead.group(1).replace(",", "."), lead.group(2)
        items.append({
            "name": name,
            "qty": qty,
            "unit_price": amt["u"] or None,
            "price": amt["t"],
            "kind": "discount" if (sel("ITEM_DISCOUNT") and not sel("ITEM_TOTAL")) else "product",
            "n_rows": len({rows[i] for i in members}),
            "_pos": min(pos(i) for i in members),
        })
    items.sort(key=lambda it: it["_pos"])
    for it in items:
        it.pop("_pos", None)
    pred["line_items"] = items
    return pred
