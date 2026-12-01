"""Phase 1 deterministic feature extractor (stdlib only, NO transcendental functions).

Contract shared with src/Pine.Infrastructure/Ai/Extraction/LineFeatureExtractor.cs:
  * all arithmetic in IEEE double, only + - * / comparisons, sort; final value cast to float32;
  * input = words [{text, box:[x0,y0,x1,y1]}] (box values must be float32-exact; OCR boxes are);
  * output = one fixed-length vector per word (input order) and one per adjacent line pair.
Any change to features, order or keywords MUST bump FEATURE_SCHEMA and the C# port.
"""
from __future__ import annotations

import struct

FEATURE_SCHEMA = "pine-lgbm-features-v1"

ROLES = ["O", "MERCHANT", "DATE", "TOTAL", "TAX", "ITEM_NAME", "ITEM_QTY", "ITEM_PRICE", "ITEM_TOTAL"]

_STRIP = ".:;,*()[]_#'\""
_ACCENTS = {"Á": "A", "À": "A", "Â": "A", "Ä": "A", "É": "E", "È": "E", "Ê": "E", "Ë": "E", "Í": "I", "Ì": "I",
            "Î": "I", "Ï": "I", "Ó": "O", "Ò": "O", "Ô": "O", "Ö": "O", "Ú": "U", "Ù": "U", "Û": "U", "Ü": "U",
            "Ñ": "N"}
for _k, _v in list(_ACCENTS.items()):
    _ACCENTS[_k.lower()] = _v

_UPPER_ACCENTS = frozenset(k for k in _ACCENTS if k == k.upper())

KEYWORD_GROUPS = [
    ("total", "TOTAL TOTALES TOT TTL IMPORTE PAGAR AMOUNT DUE BALANCE GRAND"),
    ("subtotal", "SUBTOTAL SUBT0TAL SUBTOT SUBTTL BASE NETO"),
    ("tax", "IVA IGV TAX T4X VAT GST IMPUESTO IMPUESTOS ITBMS ICE TASA SST PPN"),
    ("tip", "PROPINA TIP SERVICIO SERVICE GRATUITY SVC"),
    ("change", "CAMBIO CHANGE VUELTO VUELTOS SUCAMBIO"),
    ("payment", "EFECTIVO CASH TARJETA CARD VISA MASTERCARD PAGO PAYMENT CREDITO DEBITO DEBIT CREDIT RECIBIDO "
                "TENDERED PAID ABONO"),
    ("discount", "DESCUENTO DESCUENTOS DISCOUNT DSCTO DESC SAVINGS AHORRO PROMO PROMOCION COUPON CUPON REBAJA"),
    ("datekw", "FECHA DATE DATA EMISION HORA TIME"),
    ("header", "CANT CANTIDAD QTY DESCRIPCION DESCRIPTION ITEM ITEMS PUNIT PUNITARIO PRICE PRECIO UNIT UNITARIO "
               "ARTICULO PRODUCTO DETALLE AMT VALOR"),
    ("idkw", "RUC NIT RFC RUT NIF CUIT FACTURA INVOICE RECEIPT RECIBO TICKET TEL TELF TELEFONO PHONE AUT "
             "AUTORIZACION CLAVE NO NRO CAJA CAJERO CASHIER ORDER"),
]
_KW = [(n, frozenset(s.split())) for n, s in KEYWORD_GROUPS]
G = len(_KW)

_OWN = ["len_n", "digit_ratio", "alpha_ratio", "upper_ratio", "punct_ratio", "n_sub_n", "has_currency", "is_dec2",
        "is_dec4", "is_dec1", "is_grouped_int", "is_int", "is_small_int", "is_percent", "is_date", "is_time",
        "is_long_digits", "ends_sep", "is_tail2", "is_neg", "ends_colon", "is_amount", "amount_rel", "is_max_amount",
        "mixed_alnum"]
_GEO = ["x0n", "y0n", "x1n", "y1n", "wn", "hrel", "cxn", "cyn"]
_CTX = ["row_idx_n", "row_from_bottom_n", "row_frac", "pos_in_line", "is_first", "is_last", "line_count_n",
        "line_x0n", "line_x1n", "line_amount_cnt_n", "is_last_amount_in_line", "line_has_amount",
        "line_digit_ratio", "line_alpha_ratio", "line_many_tokens", "line_is_single"]
_NB = ["left_is_amount", "left_ends_sep", "left_alpha", "right_is_amount", "right_is_tail2", "right_alpha",
       "gap_left", "gap_right", "prev_has_amount", "next_has_amount", "prev_ntok_n", "next_ntok_n", "col_support"]
_KWN = [n for n, _ in _KW]
TOKEN_FEATURE_NAMES = (_OWN + ["own_kw_" + n for n in _KWN] + _GEO + _CTX
                       + ["line_kw_" + n for n in _KWN] + ["left_kw_" + n for n in _KWN]
                       + ["prev_kw_" + n for n in _KWN] + ["next_kw_" + n for n in _KWN] + _NB)
_LINE = ["ntok_n", "x0n", "x1n", "cyn", "has_amount", "amount_cnt_n", "last_is_amount", "first_is_int",
         "alpha_ratio", "digit_ratio"]
_PAIR = ["dy", "dx0", "dx1", "gap", "a_row_n", "b_from_bottom_n", "amt_xor", "amt_and"]
PAIR_FEATURE_NAMES = (["a_" + n for n in _LINE + ["kw_" + k for k in _KWN]]
                      + ["b_" + n for n in _LINE + ["kw_" + k for k in _KWN]] + _PAIR)
TOKEN_FEATURE_COUNT = len(TOKEN_FEATURE_NAMES)
PAIR_FEATURE_COUNT = len(PAIR_FEATURE_NAMES)


def f32(x: float) -> float:
    return struct.unpack("<f", struct.pack("<f", x))[0]


def fold(s: str) -> str:
    out = []
    for ch in s:
        ch = _ACCENTS.get(ch, ch)
        if "a" <= ch <= "z":
            ch = chr(ord(ch) - 32)
        out.append(ch)
    return "".join(out)


def _isdig(c: str) -> bool:
    return "0" <= c <= "9"


def _isalpha(c: str) -> bool:
    c = fold(c)
    return "A" <= c <= "Z"


def _clip(x: float, lo: float, hi: float) -> float:
    return lo if x < lo else (hi if x > hi else x)


def kw_flags(text: str) -> list[float]:
    subs = ["".join(ch for ch in fold(t) if ch not in _STRIP) for t in text.split()]
    return [1.0 if any(t in words for t in subs) else 0.0 for _, words in _KW]


def _all_in(s: str, chars: str) -> bool:
    return all(c in chars for c in s)


def _date_shaped(t: str) -> bool:
    for sep in "/-.":
        parts = t.split(sep)
        if len(parts) == 3 and all(p and len(p) <= 4 and _all_in(p, "0123456789") for p in parts):
            if sep in "/-" or len(parts[2]) == 4 or len(parts[0]) == 4:
                return True
    return False


def _time_shaped(t: str) -> bool:
    parts = t.split(":")
    return (len(parts) >= 2 and all(p and _all_in(p, "0123456789") for p in parts[:2])
            and len(parts[0]) <= 2 and len(parts[1]) == 2)


def num_info(sub: str) -> dict:
    """Numeric shape of one whitespace-free sub-token. value = -1.0 when not an amount-like number."""
    r = dict(dec2=0.0, dec4=0.0, dec1=0.0, grouped=0.0, isint=0.0, small=0.0, pct=0.0, date=0.0, time=0.0,
             long=0.0, ends_sep=0.0, tail2=0.0, neg=0.0, cur=0.0, value=-1.0)
    s = sub
    if s.endswith("%"):
        r["pct"] = 1.0
    if _date_shaped(s):
        r["date"] = 1.0
    if _time_shaped(s):
        r["time"] = 1.0
    if s.startswith("S/"):
        s = s[2:]
        r["cur"] = 1.0
    if any(c in "$£€" for c in s):
        r["cur"] = 1.0
        s = "".join(c for c in s if c not in "$£€")
    if s.startswith("-") or s.endswith("-"):
        r["neg"] = 1.0
        s = s.strip("-")
    if not s or not _all_in(s, "0123456789.,") or not any(_isdig(c) for c in s):
        return r
    if s[-1] in ".,":
        r["ends_sep"] = 1.0
        s = s[:-1]
        if not s or not any(_isdig(c) for c in s):
            return r
    last = max(s.rfind("."), s.rfind(","))
    digits = "".join(c for c in s if _isdig(c))
    if last < 0:
        if len(digits) >= 8:
            r["long"] = 1.0
        r["isint"] = 1.0
        if len(digits) <= 2:
            r["small"] = 1.0 if int(digits) >= 1 else 0.0
            if r["ends_sep"] == 0.0:
                r["tail2"] = 1.0
        if len(digits) <= 15:
            r["value"] = float(int(digits))
        return r
    k = len(s) - last - 1
    head = s[:last]
    nsep = sum(1 for c in s if c in ".,")
    if k == 3 and (nsep > 1 or len(head) <= 3):
        r["grouped"] = 1.0
        if len(digits) <= 15:
            r["value"] = float(int(digits))
        return r
    if k in (1, 2, 4) and any(_isdig(c) for c in head) and len(digits) <= 15:
        r["dec1" if k == 1 else ("dec2" if k == 2 else "dec4")] = 1.0
        r["value"] = float(int(digits)) / (10.0 ** k)
    return r


def last_sub(text: str) -> str:
    parts = text.split()
    return parts[-1] if parts else ""


def is_amount(info: dict) -> bool:
    return info["dec2"] == 1.0 or info["dec4"] == 1.0 or info["grouped"] == 1.0


class _Line:
    pass


def _analyse(words):
    n = len(words)
    x0 = [float(w["box"][0]) for w in words]
    y0 = [float(w["box"][1]) for w in words]
    x1 = [float(w["box"][2]) for w in words]
    y1 = [float(w["box"][3]) for w in words]
    hs = sorted(y1[i] - y0[i] for i in range(n))
    med_h = hs[n // 2]
    if med_h <= 0.0:
        med_h = 1.0
    minx, maxx, miny, maxy = min(x0), max(x1), min(y0), max(y1)
    pw = max(maxx - minx, 1.0)
    ph = max(maxy - miny, 1.0)
    cy = [(y0[i] + y1[i]) / 2.0 for i in range(n)]
    order = sorted(range(n), key=lambda i: (cy[i], x0[i], i))
    groups, cur, ssum = [], [], 0.0
    for i in order:
        if cur and abs(cy[i] - ssum / len(cur)) > 0.6 * med_h:
            groups.append(cur)
            cur, ssum = [], 0.0
        cur.append(i)
        ssum += cy[i]
    if cur:
        groups.append(cur)
    infos = [num_info(last_sub(w["text"])) for w in words]
    maxv = -1.0
    for inf in infos:
        if is_amount(inf) and inf["value"] > maxv:
            maxv = inf["value"]
    lines = []
    for g in groups:
        ln = _Line()
        ln.idx = sorted(g, key=lambda i: (x0[i], i))
        ln.kw = [0.0] * G
        for i in ln.idx:
            f = kw_flags(words[i]["text"])
            ln.kw = [1.0 if (p == 1.0 or q == 1.0) else 0.0 for p, q in zip(ln.kw, f)]
        ln.x0 = min(x0[i] for i in ln.idx)
        ln.x1 = max(x1[i] for i in ln.idx)
        ln.top = min(y0[i] for i in ln.idx)
        ln.bottom = max(y1[i] for i in ln.idx)
        s = 0.0
        for i in ln.idx:
            s += cy[i]
        ln.cy = s / len(ln.idx)
        ln.amount_idx = [i for i in ln.idx if is_amount(infos[i])]
        chars = dig = alp = 0
        for i in ln.idx:
            for c in words[i]["text"]:
                if c == " ":
                    continue
                chars += 1
                dig += 1 if _isdig(c) else 0
                alp += 1 if _isalpha(c) else 0
        ln.digit_ratio = dig / chars if chars else 0.0
        ln.alpha_ratio = alp / chars if chars else 0.0
        lines.append(ln)
    return dict(n=n, x0=x0, y0=y0, x1=x1, y1=y1, cy=cy, med_h=med_h, minx=minx, miny=miny, pw=pw, ph=ph,
                lines=lines, infos=infos, maxv=maxv)


def _text_stats(t: str):
    chars = dig = alp = up = pun = 0
    for c in t:
        if c == " ":
            continue
        chars += 1
        if _isdig(c):
            dig += 1
        elif _isalpha(c):
            alp += 1
            if "A" <= c <= "Z" or c in _UPPER_ACCENTS:
                up += 1
        else:
            pun += 1
    return chars, dig, alp, up, pun


def token_features(words) -> list[list[float]]:
    if not words:
        return []
    a = _analyse(words)
    n, lines, infos, med_h, pw = a["n"], a["lines"], a["infos"], a["med_h"], a["pw"]
    nl = len(lines)
    where = {}
    for li, ln in enumerate(lines):
        for k, i in enumerate(ln.idx):
            where[i] = (li, k)
    zero_kw = [0.0] * G

    def alpha_of(j):
        c, _, al, _, _ = _text_stats(words[j]["text"])
        return al / c if c else 0.0

    out = []
    for i in range(n):
        t = words[i]["text"]
        inf = infos[i]
        chars, dig, alp, up, pun = _text_stats(t)
        amt = is_amount(inf)
        subs = t.split()
        v = [min(len(t), 30) / 30.0, dig / chars if chars else 0.0, alp / chars if chars else 0.0,
             up / alp if alp else 0.0, pun / chars if chars else 0.0, min(len(subs), 6) / 6.0, inf["cur"],
             inf["dec2"], inf["dec4"], inf["dec1"], inf["grouped"], inf["isint"], inf["small"], inf["pct"],
             1.0 if any(_date_shaped(s) for s in subs) else 0.0,
             1.0 if any(_time_shaped(s) for s in subs) else 0.0, inf["long"], inf["ends_sep"], inf["tail2"],
             inf["neg"], 1.0 if t.rstrip().endswith(":") else 0.0, 1.0 if amt else 0.0,
             _clip(inf["value"] / a["maxv"], 0.0, 1.0) if amt and a["maxv"] > 0.0 else 0.0,
             1.0 if amt and a["maxv"] > 0.0 and inf["value"] == a["maxv"] else 0.0,
             1.0 if alp > 0 and dig > 0 else 0.0]
        v += kw_flags(t)
        x0, y0, x1, y1 = a["x0"][i], a["y0"][i], a["x1"][i], a["y1"][i]
        v += [(x0 - a["minx"]) / pw, (y0 - a["miny"]) / a["ph"], (x1 - a["minx"]) / pw, (y1 - a["miny"]) / a["ph"],
              (x1 - x0) / pw, min((y1 - y0) / med_h, 4.0) / 4.0, ((x0 + x1) / 2.0 - a["minx"]) / pw,
              (a["cy"][i] - a["miny"]) / a["ph"]]
        li, k = where[i]
        ln = lines[li]
        cnt = len(ln.idx)
        right_amounts = [j for j in ln.amount_idx if a["x1"][j] > x1 or (a["x1"][j] == x1 and j > i)]
        v += [min(li, 100) / 100.0, min(nl - 1 - li, 100) / 100.0, li / (nl - 1) if nl > 1 else 0.0,
              k / (cnt - 1) if cnt > 1 else 0.0, 1.0 if k == 0 else 0.0, 1.0 if k == cnt - 1 else 0.0,
              min(cnt, 10) / 10.0, (ln.x0 - a["minx"]) / pw, (ln.x1 - a["minx"]) / pw,
              min(len(ln.amount_idx), 4) / 4.0, 1.0 if amt and not right_amounts else 0.0,
              1.0 if ln.amount_idx else 0.0, ln.digit_ratio, ln.alpha_ratio, 1.0 if cnt > 3 else 0.0,
              1.0 if cnt == 1 else 0.0]
        left = ln.idx[k - 1] if k > 0 else None
        right = ln.idx[k + 1] if k < cnt - 1 else None
        prev_ln = lines[li - 1] if li > 0 else None
        next_ln = lines[li + 1] if li < nl - 1 else None
        v += ln.kw
        v += kw_flags(words[left]["text"]) if left is not None else zero_kw
        v += prev_ln.kw if prev_ln else zero_kw
        v += next_ln.kw if next_ln else zero_kw
        support = 0
        if amt:
            for j in range(n):
                if j != i and is_amount(infos[j]) and abs(a["x1"][j] - x1) <= 0.5 * med_h:
                    support += 1
        v += [
            1.0 if left is not None and is_amount(infos[left]) else 0.0,
            infos[left]["ends_sep"] if left is not None else 0.0,
            alpha_of(left) if left is not None else 0.0,
            1.0 if right is not None and is_amount(infos[right]) else 0.0,
            infos[right]["tail2"] if right is not None else 0.0,
            alpha_of(right) if right is not None else 0.0,
            _clip((x0 - a["x1"][left]) / med_h, -1.0, 10.0) / 10.0 if left is not None else 0.0,
            _clip((a["x0"][right] - x1) / med_h, -1.0, 10.0) / 10.0 if right is not None else 0.0,
            1.0 if prev_ln and prev_ln.amount_idx else 0.0, 1.0 if next_ln and next_ln.amount_idx else 0.0,
            min(len(prev_ln.idx), 10) / 10.0 if prev_ln else 0.0,
            min(len(next_ln.idx), 10) / 10.0 if next_ln else 0.0,
            min(support, 20) / 20.0]
        assert len(v) == TOKEN_FEATURE_COUNT, (len(v), TOKEN_FEATURE_COUNT)
        out.append([f32(x) for x in v])
    return out


def _line_vec(a, ln):
    pw = a["pw"]
    first = a["infos"][ln.idx[0]]
    return [min(len(ln.idx), 10) / 10.0, (ln.x0 - a["minx"]) / pw, (ln.x1 - a["minx"]) / pw,
            (ln.cy - a["miny"]) / a["ph"], 1.0 if ln.amount_idx else 0.0, min(len(ln.amount_idx), 4) / 4.0,
            1.0 if is_amount(a["infos"][ln.idx[-1]]) else 0.0,
            1.0 if first["isint"] == 1.0 and first["small"] == 1.0 else 0.0, ln.alpha_ratio, ln.digit_ratio] + ln.kw


def line_layout(words) -> list[list[int]]:
    """Word indices of each line, top to bottom, left to right (the order pair_features uses)."""
    return [ln.idx for ln in _analyse(words)["lines"]] if words else []


def pair_features(words) -> list[list[float]]:
    """One vector per adjacent line pair (line i, i+1), for the 2-row item linker."""
    if not words:
        return []
    a = _analyse(words)
    lines, nl, med_h = a["lines"], len(a["lines"]), a["med_h"]
    vecs = [_line_vec(a, ln) for ln in lines]
    out = []
    for i in range(nl - 1):
        p, q = lines[i], lines[i + 1]
        v = vecs[i] + vecs[i + 1]
        v += [_clip((q.cy - p.cy) / med_h, 0.0, 5.0) / 5.0, _clip((q.x0 - p.x0) / a["pw"], -1.0, 1.0),
              _clip((q.x1 - p.x1) / a["pw"], -1.0, 1.0), _clip((q.top - p.bottom) / med_h, -1.0, 5.0) / 5.0,
              min(i, 100) / 100.0, min(nl - 1 - (i + 1), 100) / 100.0,
              1.0 if bool(p.amount_idx) != bool(q.amount_idx) else 0.0,
              1.0 if p.amount_idx and q.amount_idx else 0.0]
        assert len(v) == PAIR_FEATURE_COUNT, (len(v), PAIR_FEATURE_COUNT)
        out.append([f32(x) for x in v])
    return out
