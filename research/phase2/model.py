"""Pine-SpatialGraphFormer: tiny 2D-spatial token transformer + Biaffine/SPADE item-link head.

Clean-room PyTorch, trained from scratch (no LayoutLM/LayoutLMv3 weights or code, no distillation).
Design: docs/lightweight-kie-without-layoutlmv3.md section 4 (BROS-style relative 2D attention bias,
SPADE-style linking head). Pure standard ops (Gather, Conv, MatMul, Softmax, LayerNorm, Add) so that
ONNX opset 17 + onnxruntime dynamic INT8 works on CPU / Android ARM64.

Inputs (batch B, N words in reading order):
  subword_ids [B,N,4] int64   BPE ids (0 = pad)
  char_ids    [B,N,16] int64  (0 = pad)
  morph       [B,N,16] f32    morphological features (features.MORPH_NAMES)
  bboxes      [B,N,6]  f32    x0,y0,x1,y1,w,h all divided by ONE scale (max(W,H)) -> [0,1]
  attention_mask [B,N] (optional; omit for batch=1 inference)
Outputs:
  node_logits [B,N,17]   over NODE_LABELS
  link_logits [B,N,N]    row i = scores over candidate anchors j for word i (softmax over j at train time).
                         Item words (ITEM_*) point to their item's anchor (ITEM_TOTAL, left fragment if the
                         price was split by OCR). Works unchanged for 1-row and 2-row items.
Relative geometry is computed INSIDE the graph from `bboxes` (units of the source word's height):
  dx,dy -> signed log buckets (25 each) -> per-layer per-head learned bias (+ 6 geometric flags: same_row,
  right_align, left_align, below, above, log height ratio), also fed to the biaffine link score.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass

import torch
import torch.nn as nn
import torch.nn.functional as F

# ---------------------------------------------------------------------------------------------
# THE label list (single source of truth). Index = class id of node_logits. Mirrored (and tested) in
# features.NODE_LABELS. Never reorder without retraining.
#  0 O                noise: address, tax-id, legal footer, cashier, column headers, SKU
#  1 MERCHANT         2 DATE            3 TOTAL (grand total payable)
#  4 SUBTOTAL         5 TAX (amount)    6 TAX_BASE ("SUBTOTAL 15%", "TARIFA 0%", base imponible)
#  7 TIP              8 DISCOUNT        9 DELIVERY
# 10 PAYMENT_CHANGE   (cash tendered / card / change -- must not contaminate TOTAL or items)
# 11 ITEM_DESC 12 ITEM_QTY 13 ITEM_UNIT_PRICE 14 ITEM_TOTAL 15 ITEM_DISCOUNT
# 16 CURRENCY
# ---------------------------------------------------------------------------------------------
NODE_LABELS = ["O", "MERCHANT", "DATE", "TOTAL", "SUBTOTAL", "TAX", "TAX_BASE", "TIP", "DISCOUNT", "DELIVERY",
               "PAYMENT_CHANGE", "ITEM_DESC", "ITEM_QTY", "ITEM_UNIT_PRICE", "ITEM_TOTAL", "ITEM_DISCOUNT",
               "CURRENCY"]
N_CLASSES = len(NODE_LABELS)
N_BUCKETS = 25  # signed buckets -12..12
BUCKET_K = 12.0
BUCKET_RANGE = 64.0  # |delta| (in word heights) mapped to the outermost bucket
NEG = -1e4


@dataclass
class Config:
    vocab_size: int = 8192
    n_layers: int = 4
    hidden: int = 256
    heads: int = 8
    ffn: int = 1024
    d_bpe: int = 128
    d_char: int = 64
    d_morph: int = 32
    d_pos: int = 32
    char_vocab: int = 128
    char_emb: int = 24
    char_filters: int = 64
    d_rel: int = 64
    dropout: float = 0.1
    n_morph: int = 16

    @staticmethod
    def full(layers: int = 4) -> "Config":
        return Config(n_layers=layers)

    @staticmethod
    def tiny() -> "Config":  # CPU smoke test only
        return Config(vocab_size=2048, n_layers=2, hidden=64, heads=4, ffn=128, d_bpe=32, d_char=16, d_morph=8,
                      d_pos=8, char_emb=8, char_filters=16, d_rel=16)

    def to_dict(self):
        return asdict(self)


def _bucket(v: torch.Tensor) -> torch.Tensor:
    """Signed log-bucket of a delta given in word-height units -> long index in [0, 24]."""
    b = torch.sign(v) * torch.log1p(v.abs()) * (BUCKET_K / math.log1p(BUCKET_RANGE))
    return (torch.round(b).clamp(-BUCKET_K, BUCKET_K) + BUCKET_K).long()


def pair_geometry(bb: torch.Tensor):
    """bb [B,N,6] -> (dx_bucket [B,N,N], dy_bucket [B,N,N], flags [B,N,N,6]); pair (i,j) from the view of i."""
    x0, y0, x1, y1, _, h = bb.unbind(-1)
    h = h.clamp(min=1e-3)
    cx, cy = (x0 + x1) * 0.5, (y0 + y1) * 0.5
    hi = h.unsqueeze(2)
    dx = (cx.unsqueeze(1) - cx.unsqueeze(2)) / hi
    dy = (cy.unsqueeze(1) - cy.unsqueeze(2)) / hi
    ov = (torch.minimum(y1.unsqueeze(2), y1.unsqueeze(1)) - torch.maximum(y0.unsqueeze(2), y0.unsqueeze(1))).clamp(min=0)
    ov = ov / torch.minimum(hi, h.unsqueeze(1))
    same_row = (ov > 0.5).float()
    right = ((x1.unsqueeze(1) - x1.unsqueeze(2)).abs() / hi < 0.5).float()
    left = ((x0.unsqueeze(1) - x0.unsqueeze(2)).abs() / hi < 0.5).float()
    below = ((dy > 0.6) & (dy < 2.2)).float()
    above = ((dy < -0.6) & (dy > -2.2)).float()
    lhr = torch.log(hi / h.unsqueeze(1)).clamp(-2, 2)
    return _bucket(dx), _bucket(dy), torch.stack([same_row, right, left, below, above, lhr], -1)


class Layer(nn.Module):
    def __init__(self, c: Config):
        super().__init__()
        self.h, self.dh = c.heads, c.hidden // c.heads
        self.ln1, self.ln2 = nn.LayerNorm(c.hidden), nn.LayerNorm(c.hidden)
        self.qkv = nn.Linear(c.hidden, 3 * c.hidden)
        self.o = nn.Linear(c.hidden, c.hidden)
        self.ff1, self.ff2 = nn.Linear(c.hidden, c.ffn), nn.Linear(c.ffn, c.hidden)
        self.ex, self.ey = nn.Embedding(N_BUCKETS, c.heads), nn.Embedding(N_BUCKETS, c.heads)
        self.eg = nn.Linear(6, c.heads)
        self.drop = nn.Dropout(c.dropout)

    def forward(self, x, kbias, dxb, dyb, flags):
        b, n, d = x.shape
        q, k, v = self.qkv(self.ln1(x)).reshape(b, n, 3, self.h, self.dh).permute(2, 0, 3, 1, 4).unbind(0)
        bias = (self.ex(dxb) + self.ey(dyb) + self.eg(flags)).permute(0, 3, 1, 2)  # [B,h,N,N]
        s = torch.matmul(q, k.transpose(-1, -2)) / math.sqrt(self.dh) + bias + kbias
        a = self.drop(torch.softmax(s, -1))
        y = torch.matmul(a, v).transpose(1, 2).reshape(b, n, d)
        x = x + self.drop(self.o(y))
        return x + self.drop(self.ff2(F.gelu(self.ff1(self.ln2(x)))))


class SpatialGraphFormer(nn.Module):
    def __init__(self, c: Config | None = None):
        super().__init__()
        self.cfg = c = c or Config()
        self.bpe = nn.Embedding(c.vocab_size, c.d_bpe, padding_idx=0)
        self.chr = nn.Embedding(c.char_vocab, c.char_emb, padding_idx=0)
        self.convs = nn.ModuleList(nn.Conv1d(c.char_emb, c.char_filters, k) for k in (2, 3, 4))
        self.char_proj = nn.Linear(3 * c.char_filters, c.d_char)
        self.morph = nn.Linear(c.n_morph, c.d_morph)
        self.pos = nn.Linear(6, c.d_pos)
        self.inp = nn.Linear(c.d_bpe + c.d_char + c.d_morph + c.d_pos, c.hidden)
        self.inp_ln = nn.LayerNorm(c.hidden)
        self.layers = nn.ModuleList(Layer(c) for _ in range(c.n_layers))
        self.out_ln = nn.LayerNorm(c.hidden)
        self.node_head = nn.Linear(c.hidden, N_CLASSES)
        # Biaffine / SPADE link head: s_ij = [h_i;1]^T U [t_j;1] + w_g . g_ij
        self.link_h, self.link_t = nn.Linear(c.hidden, c.d_rel), nn.Linear(c.hidden, c.d_rel)
        self.U = nn.Parameter(torch.zeros(c.d_rel + 1, c.d_rel + 1))
        nn.init.xavier_uniform_(self.U)
        self.link_g = nn.Linear(6, 1)
        self.drop = nn.Dropout(c.dropout)

    def encode(self, subword_ids, char_ids, morph, bboxes, attention_mask=None):
        b, n = subword_ids.shape[:2]
        sm = (subword_ids > 0).to(morph.dtype).unsqueeze(-1)
        e_bpe = (self.bpe(subword_ids) * sm).sum(2) / sm.sum(2).clamp(min=1.0)
        ce = self.chr(char_ids.reshape(b * n, -1)).transpose(1, 2)  # [BN, C, 16]
        e_chr = self.char_proj(torch.cat([torch.relu(cv(ce)).amax(-1) for cv in self.convs], -1)).reshape(b, n, -1)
        x = torch.cat([e_bpe, e_chr, torch.relu(self.morph(morph)), self.pos(bboxes)], -1)
        x = self.drop(self.inp_ln(self.inp(x)))
        if attention_mask is None:
            kbias = torch.zeros(b, 1, 1, n, dtype=x.dtype, device=x.device)
        else:
            kbias = ((1 - attention_mask.to(x.dtype)) * NEG).reshape(b, 1, 1, n)
        dxb, dyb, flags = pair_geometry(bboxes)
        for layer in self.layers:
            x = layer(x, kbias, dxb, dyb, flags)
        return self.out_ln(x), flags

    def forward(self, subword_ids, char_ids, morph, bboxes, attention_mask=None):
        x, flags = self.encode(subword_ids, char_ids, morph, bboxes, attention_mask)
        node = self.node_head(x)
        one = torch.ones_like(x[..., :1])
        hh = torch.cat([self.link_h(x), one], -1)
        tt = torch.cat([self.link_t(x), one], -1)
        link = torch.matmul(torch.matmul(hh, self.U), tt.transpose(1, 2)) + self.link_g(flags).squeeze(-1)
        if attention_mask is not None:
            link = link + ((1 - attention_mask.to(link.dtype)) * NEG).unsqueeze(1)
        return node, link


def count_params(m: nn.Module) -> int:
    return sum(p.numel() for p in m.parameters())


def estimate_int8_mb(m: nn.Module, vocab_json_mb: float = 0.25) -> dict:
    """Rough INT8 size: weights of Linear/Conv/Embedding at 1 byte, everything else (biases, LN, U, bias
    tables) FP32. Dynamic quantization only quantizes MatMul/Gemm (+Gather if enabled), so this is the
    optimistic bound reached with --quantize-embeddings."""
    q = sum(mod.weight.numel() for mod in m.modules() if isinstance(mod, (nn.Linear, nn.Conv1d, nn.Embedding)))
    fp = count_params(m) - q  # biases, LayerNorm, biaffine U, geometry bias tables stay FP32
    return {"params": count_params(m), "int8_weight_params": q, "fp32_params": fp,
            "est_int8_mb": round((q + 4 * fp) / 1e6, 2), "est_int8_mb_with_vocab_json": round((q + 4 * fp) / 1e6 + vocab_json_mb, 2),
            "fp32_mb": round(count_params(m) * 4 / 1e6, 2)}
