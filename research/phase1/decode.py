"""Turns role / pair probabilities into the prediction json eval_fields.py reads. Mirrors LightGbmFieldExtractor.cs."""
from __future__ import annotations

import features as F

R = {r: i for i, r in enumerate(F.ROLES)}
TOTAL_MIN_PROB = 0.30   # below this no total is emitted
TAX_MIN_PROB = 0.50
FIELD_MIN_PROB = 0.50   # merchant / date tokens
PAIR_MIN_PROB = 0.50


def _amount_text(words, line, k):
    """Amount at position k of a line, re-joining an OCR-split decimal ('0.' + '99'). Returns (text, [word idx])."""
    i = line[k]
    t = F.last_sub(words[i]["text"])
    inf = F.num_info(t)
    if inf["ends_sep"] == 1.0 and k + 1 < len(line):
        nxt = F.last_sub(words[line[k + 1]]["text"])
        if F.num_info(nxt)["tail2"] == 1.0:
            return t + nxt, [i, line[k + 1]]
    if F.is_amount(inf):
        return t, [i]
    return None, []


def decode(words, probs, pair_probs):
    """words: [{text, box}], probs: per word list over F.ROLES, pair_probs: P(linked) per adjacent line pair."""
    layout = F.line_layout(words)
    arg = [max(range(len(p)), key=lambda c: p[c]) for p in probs]

    def best_amount(role, floor):
        best = (floor, None)
        for line in layout:
            for k in range(len(line)):
                txt, idx = _amount_text(words, line, k)
                if txt is None:
                    continue
                score = max(probs[i][R[role]] for i in idx)
                if score > best[0]:
                    best = (score, txt)
        return best[1], best[0]

    total, tp = best_amount("TOTAL", TOTAL_MIN_PROB)
    tax, xp = best_amount("TAX", TAX_MIN_PROB)

    def joined(role):
        out = []
        for line in layout:
            out += [words[i]["text"] for i in line if arg[i] == R[role] and probs[i][R[role]] >= FIELD_MIN_PROB]
        return " ".join(out) or None

    items, used = [], set()
    for li, line in enumerate(layout):
        price = qty = unit = None
        name = []
        for k, i in enumerate(line):
            if arg[i] == R["ITEM_TOTAL"] and price is None:
                price, _ = _amount_text(words, line, k)
            elif arg[i] == R["ITEM_QTY"] and qty is None:
                qty = F.last_sub(words[i]["text"])
            elif arg[i] == R["ITEM_PRICE"] and unit is None:
                unit, _ = _amount_text(words, line, k)
            elif arg[i] == R["ITEM_NAME"]:
                name.append(words[i]["text"])
        if price is None:
            continue
        rows = 1
        if not name and li > 0 and li - 1 < len(pair_probs) and pair_probs[li - 1] >= PAIR_MIN_PROB:
            prev = layout[li - 1]
            name = [words[i]["text"] for i in prev if arg[i] == R["ITEM_NAME"]]
            rows = 2 if name else 1
        items.append({"name": " ".join(name), "qty": qty, "unit_price": unit, "price": price, "kind": "product",
                      "n_rows": rows})
    return {"merchant": joined("MERCHANT"), "date": joined("DATE"), "total": total, "tax": tax,
            "line_items": items, "confidence": {"TOTAL": tp if total else 0.0}}
