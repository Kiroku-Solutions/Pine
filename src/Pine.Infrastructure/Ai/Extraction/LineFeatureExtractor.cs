using Pine.Core.Ai;

namespace Pine.Infrastructure.Ai.Extraction;

/// <summary>
/// Deterministic per-token and per-line-pair features for the LightGBM receipt extractor. A line-by-line port of
/// <c>research/phase1/features.py</c>: same order, same count, same arithmetic.
/// </summary>
/// <remarks>
/// <para>
/// Parity is exact, not approximate. Everything is computed in IEEE <see cref="double"/> with + - * / and comparisons
/// only (no Math.Log/Exp/Pow, whose last bit can differ between runtimes), and each value is cast to
/// <see cref="float"/> once at the end, as Python does with a float32 round trip. The inputs are widened from
/// float to double, which is exact. A change here without the same change in the Python file and a new
/// <see cref="Schema"/> would silently feed the model different numbers, so the parity test compares every value.
/// </para>
/// <para>
/// Known, accepted difference: Python counts code points and C# UTF-16 units in <c>len(text)</c>; they only differ
/// for characters outside the BMP, which the Latin OCR never emits.
/// </para>
/// </remarks>
internal static class LineFeatureExtractor
{
    /// <summary>Identifies the feature layout; the model metadata must carry the same string.</summary>
    public const string Schema = "pine-lgbm-features-v1";

    private const string StripChars = ".:;,*()[]_#'\"";

    private static readonly string[] GroupWords =
    [
        "TOTAL TOTALES TOT TTL IMPORTE PAGAR AMOUNT DUE BALANCE GRAND",
        "SUBTOTAL SUBT0TAL SUBTOT SUBTTL BASE NETO",
        "IVA IGV TAX T4X VAT GST IMPUESTO IMPUESTOS ITBMS ICE TASA SST PPN",
        "PROPINA TIP SERVICIO SERVICE GRATUITY SVC",
        "CAMBIO CHANGE VUELTO VUELTOS SUCAMBIO",
        "EFECTIVO CASH TARJETA CARD VISA MASTERCARD PAGO PAYMENT CREDITO DEBITO DEBIT CREDIT RECIBIDO TENDERED PAID ABONO",
        "DESCUENTO DESCUENTOS DISCOUNT DSCTO DESC SAVINGS AHORRO PROMO PROMOCION COUPON CUPON REBAJA",
        "FECHA DATE DATA EMISION HORA TIME",
        "CANT CANTIDAD QTY DESCRIPCION DESCRIPTION ITEM ITEMS PUNIT PUNITARIO PRICE PRECIO UNIT UNITARIO ARTICULO PRODUCTO DETALLE AMT VALOR",
        "RUC NIT RFC RUT NIF CUIT FACTURA INVOICE RECEIPT RECIBO TICKET TEL TELF TELEFONO PHONE AUT AUTORIZACION CLAVE NO NRO CAJA CAJERO CASHIER ORDER",
    ];

    private static readonly HashSet<string>[] Groups =
        GroupWords.Select(g => new HashSet<string>(g.Split(' '), StringComparer.Ordinal)).ToArray();

    private static readonly double[] Pow10 = [1.0, 10.0, 100.0, 1000.0, 10000.0];

    private static readonly int G = Groups.Length;

    /// <summary>Number of values per token vector.</summary>
    public const int TokenFeatureCount = 112;

    /// <summary>Number of values per line-pair vector.</summary>
    public const int PairFeatureCount = 48;

    // ---------------------------------------------------------------- text helpers
    private static char FoldChar(char ch) => ch switch
    {
        'Á' or 'À' or 'Â' or 'Ä' or 'á' or 'à' or 'â' or 'ä' => 'A',
        'É' or 'È' or 'Ê' or 'Ë' or 'é' or 'è' or 'ê' or 'ë' => 'E',
        'Í' or 'Ì' or 'Î' or 'Ï' or 'í' or 'ì' or 'î' or 'ï' => 'I',
        'Ó' or 'Ò' or 'Ô' or 'Ö' or 'ó' or 'ò' or 'ô' or 'ö' => 'O',
        'Ú' or 'Ù' or 'Û' or 'Ü' or 'ú' or 'ù' or 'û' or 'ü' => 'U',
        'Ñ' or 'ñ' => 'N',
        >= 'a' and <= 'z' => (char)(ch - 32),
        _ => ch,
    };

    private static bool IsUpperAccent(char c) =>
        c is 'Á' or 'À' or 'Â' or 'Ä' or 'É' or 'È' or 'Ê' or 'Ë'
            or 'Í' or 'Ì' or 'Î' or 'Ï' or 'Ó' or 'Ò' or 'Ô' or 'Ö'
            or 'Ú' or 'Ù' or 'Û' or 'Ü' or 'Ñ';

    private static bool IsDigit(char c) => c >= '0' && c <= '9';

    private static bool IsAlpha(char c)
    {
        var f = FoldChar(c);
        return f >= 'A' && f <= 'Z';
    }

    private static double Clip(double x, double lo, double hi) => x < lo ? lo : (x > hi ? hi : x);

    private static double B(bool b) => b ? 1.0 : 0.0;

    private static string[] Split(string text) =>
        text.Split((char[]?)null, StringSplitOptions.RemoveEmptyEntries);

    private static double[] KeywordFlags(string text)
    {
        var subs = Split(text).Select(t => new string(t.Select(FoldChar).Where(ch => !StripChars.Contains(ch)).ToArray())).ToArray();
        var flags = new double[G];
        for (var g = 0; g < G; g++)
            flags[g] = B(subs.Any(Groups[g].Contains));
        return flags;
    }

    private static bool AllIn(string s, string chars) => s.All(c => chars.Contains(c));

    private static bool DateShaped(string t)
    {
        foreach (var sep in "/-.")
        {
            var parts = t.Split(sep);
            if (parts.Length == 3 && parts.All(p => p.Length > 0 && p.Length <= 4 && AllIn(p, "0123456789"))
                && (sep is '/' or '-' || parts[2].Length == 4 || parts[0].Length == 4))
                return true;
        }

        return false;
    }

    private static bool TimeShaped(string t)
    {
        var parts = t.Split(':');
        return parts.Length >= 2 && parts[0].Length > 0 && parts[1].Length > 0
            && AllIn(parts[0], "0123456789") && AllIn(parts[1], "0123456789")
            && parts[0].Length <= 2 && parts[1].Length == 2;
    }

    private sealed class NumInfo
    {
        public double Dec2, Dec4, Dec1, Grouped, IsInt, Small, Pct, Date, Time, Long, EndsSep, Tail2, Neg, Cur;
        public double Value = -1.0;

        public bool IsAmount => Dec2 == 1.0 || Dec4 == 1.0 || Grouped == 1.0;
    }

    private static NumInfo Num(string sub)
    {
        var r = new NumInfo();
        var s = sub;
        if (s.EndsWith('%'))
            r.Pct = 1.0;
        if (DateShaped(s))
            r.Date = 1.0;
        if (TimeShaped(s))
            r.Time = 1.0;
        if (s.StartsWith("S/", StringComparison.Ordinal))
        {
            s = s[2..];
            r.Cur = 1.0;
        }

        if (s.Any(c => c is '$' or '£' or '€'))
        {
            r.Cur = 1.0;
            s = new string(s.Where(c => c is not ('$' or '£' or '€')).ToArray());
        }

        if (s.StartsWith('-') || s.EndsWith('-'))
        {
            r.Neg = 1.0;
            s = s.Trim('-');
        }

        if (s.Length == 0 || !AllIn(s, "0123456789.,") || !s.Any(IsDigit))
            return r;
        if (s[^1] is '.' or ',')
        {
            r.EndsSep = 1.0;
            s = s[..^1];
            if (s.Length == 0 || !s.Any(IsDigit))
                return r;
        }

        var last = Math.Max(s.LastIndexOf('.'), s.LastIndexOf(','));
        var digits = new string(s.Where(IsDigit).ToArray());
        if (last < 0)
        {
            if (digits.Length >= 8)
                r.Long = 1.0;
            r.IsInt = 1.0;
            if (digits.Length <= 2)
            {
                r.Small = long.Parse(digits, System.Globalization.CultureInfo.InvariantCulture) >= 1 ? 1.0 : 0.0;
                if (r.EndsSep == 0.0)
                    r.Tail2 = 1.0;
            }

            if (digits.Length <= 15)
                r.Value = (double)long.Parse(digits, System.Globalization.CultureInfo.InvariantCulture);
            return r;
        }

        var k = s.Length - last - 1;
        var head = s[..last];
        var nsep = s.Count(c => c is '.' or ',');
        if (k == 3 && (nsep > 1 || head.Length <= 3))
        {
            r.Grouped = 1.0;
            if (digits.Length <= 15)
                r.Value = (double)long.Parse(digits, System.Globalization.CultureInfo.InvariantCulture);
            return r;
        }

        if (k is 1 or 2 or 4 && head.Any(IsDigit) && digits.Length <= 15)
        {
            if (k == 1)
                r.Dec1 = 1.0;
            else if (k == 2)
                r.Dec2 = 1.0;
            else
                r.Dec4 = 1.0;
            r.Value = (double)long.Parse(digits, System.Globalization.CultureInfo.InvariantCulture) / Pow10[k];
        }

        return r;
    }

    private static string LastSub(string text)
    {
        var parts = Split(text);
        return parts.Length > 0 ? parts[^1] : string.Empty;
    }

    private static (int Chars, int Dig, int Alp, int Up, int Pun) TextStats(string t)
    {
        int chars = 0, dig = 0, alp = 0, up = 0, pun = 0;
        foreach (var c in t)
        {
            if (c == ' ')
                continue;
            chars++;
            if (IsDigit(c))
                dig++;
            else if (IsAlpha(c))
            {
                alp++;
                if ((c >= 'A' && c <= 'Z') || IsUpperAccent(c))
                    up++;
            }
            else
                pun++;
        }

        return (chars, dig, alp, up, pun);
    }

    /// <summary>The last whitespace-separated piece of a word's text (what the numeric features describe).</summary>
    public static string LastToken(string text) => LastSub(text);

    /// <summary>Whether the last piece of <paramref name="text"/> is an amount, ends in a separator ("0."), or is a bare 1-2 digit tail ("99").</summary>
    public static (bool IsAmount, bool EndsSeparator, bool IsTail) AmountShape(string text)
    {
        var n = Num(LastSub(text));
        return (n.IsAmount, n.EndsSep == 1.0, n.Tail2 == 1.0);
    }

    // ---------------------------------------------------------------- analysis
    private sealed class Line
    {
        public int[] Idx = [];
        public double[] Kw = [];
        public double X0, X1, Top, Bottom, Cy, DigitRatio, AlphaRatio;
        public int[] AmountIdx = [];
    }

    private sealed class Doc
    {
        public int N;
        public double[] X0 = [], Y0 = [], X1 = [], Y1 = [], Cy = [];
        public double MedH, MinX, MinY, Pw, Ph, MaxV;
        public List<Line> Lines = [];
        public NumInfo[] Infos = [];
    }

    private static Doc Analyse(IReadOnlyList<OcrWord> words)
    {
        var n = words.Count;
        var d = new Doc { N = n, X0 = new double[n], Y0 = new double[n], X1 = new double[n], Y1 = new double[n], Cy = new double[n] };
        for (var i = 0; i < n; i++)
        {
            var b = words[i].BoundingBox;
            d.X0[i] = b.X;
            d.Y0[i] = b.Y;
            d.X1[i] = (double)b.X + b.Width;
            d.Y1[i] = (double)b.Y + b.Height;
        }

        var hs = Enumerable.Range(0, n).Select(i => d.Y1[i] - d.Y0[i]).OrderBy(h => h).ToArray();
        d.MedH = hs[n / 2];
        if (d.MedH <= 0.0)
            d.MedH = 1.0;
        d.MinX = d.X0.Min();
        d.MinY = d.Y0.Min();
        d.Pw = Math.Max(d.X1.Max() - d.MinX, 1.0);
        d.Ph = Math.Max(d.Y1.Max() - d.MinY, 1.0);
        for (var i = 0; i < n; i++)
            d.Cy[i] = (d.Y0[i] + d.Y1[i]) / 2.0;

        var order = Enumerable.Range(0, n).ToList();
        order.Sort((a, b) =>
        {
            var c = d.Cy[a].CompareTo(d.Cy[b]);
            if (c != 0)
                return c;
            c = d.X0[a].CompareTo(d.X0[b]);
            return c != 0 ? c : a.CompareTo(b);
        });

        var groups = new List<List<int>>();
        var cur = new List<int>();
        var ssum = 0.0;
        foreach (var i in order)
        {
            if (cur.Count > 0 && Math.Abs(d.Cy[i] - ssum / cur.Count) > 0.6 * d.MedH)
            {
                groups.Add(cur);
                cur = [];
                ssum = 0.0;
            }

            cur.Add(i);
            ssum += d.Cy[i];
        }

        if (cur.Count > 0)
            groups.Add(cur);

        d.Infos = words.Select(w => Num(LastSub(w.Text))).ToArray();
        d.MaxV = -1.0;
        foreach (var inf in d.Infos)
        {
            if (inf.IsAmount && inf.Value > d.MaxV)
                d.MaxV = inf.Value;
        }

        foreach (var g in groups)
        {
            var ln = new Line();
            var idx = g.ToList();
            idx.Sort((a, b) =>
            {
                var c = d.X0[a].CompareTo(d.X0[b]);
                return c != 0 ? c : a.CompareTo(b);
            });
            ln.Idx = idx.ToArray();
            ln.Kw = new double[G];
            foreach (var i in ln.Idx)
            {
                var f = KeywordFlags(words[i].Text);
                for (var k = 0; k < G; k++)
                    ln.Kw[k] = ln.Kw[k] == 1.0 || f[k] == 1.0 ? 1.0 : 0.0;
            }

            ln.X0 = ln.Idx.Min(i => d.X0[i]);
            ln.X1 = ln.Idx.Max(i => d.X1[i]);
            ln.Top = ln.Idx.Min(i => d.Y0[i]);
            ln.Bottom = ln.Idx.Max(i => d.Y1[i]);
            var s = 0.0;
            foreach (var i in ln.Idx)
                s += d.Cy[i];
            ln.Cy = s / ln.Idx.Length;
            ln.AmountIdx = ln.Idx.Where(i => d.Infos[i].IsAmount).ToArray();
            int chars = 0, dig = 0, alp = 0;
            foreach (var i in ln.Idx)
            {
                foreach (var c in words[i].Text)
                {
                    if (c == ' ')
                        continue;
                    chars++;
                    if (IsDigit(c))
                        dig++;
                    if (IsAlpha(c))
                        alp++;
                }
            }

            ln.DigitRatio = chars > 0 ? (double)dig / chars : 0.0;
            ln.AlphaRatio = chars > 0 ? (double)alp / chars : 0.0;
            d.Lines.Add(ln);
        }

        return d;
    }

    private static float[] ToF32(List<double> v) => v.Select(x => (float)x).ToArray();

    /// <summary>Word indices of each line, top to bottom and left to right.</summary>
    public static IReadOnlyList<int[]> LineLayout(IReadOnlyList<OcrWord> words) =>
        words.Count == 0 ? [] : Analyse(words).Lines.Select(l => l.Idx).ToList();

    /// <summary>One vector of <see cref="TokenFeatureCount"/> values per word, in input order.</summary>
    public static float[][] TokenFeatures(IReadOnlyList<OcrWord> words)
    {
        if (words.Count == 0)
            return [];
        var a = Analyse(words);
        var n = a.N;
        var nl = a.Lines.Count;
        var where = new (int Line, int Pos)[n];
        for (var li = 0; li < nl; li++)
        {
            for (var k = 0; k < a.Lines[li].Idx.Length; k++)
                where[a.Lines[li].Idx[k]] = (li, k);
        }

        var zeroKw = new double[G];
        double AlphaOf(int j)
        {
            var (c, _, al, _, _) = TextStats(words[j].Text);
            return c > 0 ? (double)al / c : 0.0;
        }

        var result = new float[n][];
        for (var i = 0; i < n; i++)
        {
            var t = words[i].Text;
            var inf = a.Infos[i];
            var (chars, dig, alp, up, pun) = TextStats(t);
            var amt = inf.IsAmount;
            var subs = Split(t);
            var v = new List<double>(TokenFeatureCount)
            {
                Math.Min(t.Length, 30) / 30.0,
                chars > 0 ? (double)dig / chars : 0.0,
                chars > 0 ? (double)alp / chars : 0.0,
                alp > 0 ? (double)up / alp : 0.0,
                chars > 0 ? (double)pun / chars : 0.0,
                Math.Min(subs.Length, 6) / 6.0,
                inf.Cur, inf.Dec2, inf.Dec4, inf.Dec1, inf.Grouped, inf.IsInt, inf.Small, inf.Pct,
                B(subs.Any(DateShaped)),
                B(subs.Any(TimeShaped)),
                inf.Long, inf.EndsSep, inf.Tail2, inf.Neg,
                B(t.TrimEnd().EndsWith(':')),
                B(amt),
                amt && a.MaxV > 0.0 ? Clip(inf.Value / a.MaxV, 0.0, 1.0) : 0.0,
                B(amt && a.MaxV > 0.0 && inf.Value == a.MaxV),
                B(alp > 0 && dig > 0),
            };
            v.AddRange(KeywordFlags(t));
            double x0 = a.X0[i], y0 = a.Y0[i], x1 = a.X1[i], y1 = a.Y1[i];
            v.AddRange(
            [
                (x0 - a.MinX) / a.Pw, (y0 - a.MinY) / a.Ph, (x1 - a.MinX) / a.Pw, (y1 - a.MinY) / a.Ph,
                (x1 - x0) / a.Pw, Math.Min((y1 - y0) / a.MedH, 4.0) / 4.0, ((x0 + x1) / 2.0 - a.MinX) / a.Pw,
                (a.Cy[i] - a.MinY) / a.Ph,
            ]);
            var (li, k) = where[i];
            var ln = a.Lines[li];
            var cnt = ln.Idx.Length;
            var rightAmounts = ln.AmountIdx.Any(j => a.X1[j] > x1 || (a.X1[j] == x1 && j > i));
            v.AddRange(
            [
                Math.Min(li, 100) / 100.0, Math.Min(nl - 1 - li, 100) / 100.0, nl > 1 ? (double)li / (nl - 1) : 0.0,
                cnt > 1 ? (double)k / (cnt - 1) : 0.0, B(k == 0), B(k == cnt - 1),
                Math.Min(cnt, 10) / 10.0, (ln.X0 - a.MinX) / a.Pw, (ln.X1 - a.MinX) / a.Pw,
                Math.Min(ln.AmountIdx.Length, 4) / 4.0, B(amt && !rightAmounts),
                B(ln.AmountIdx.Length > 0), ln.DigitRatio, ln.AlphaRatio, B(cnt > 3), B(cnt == 1),
            ]);
            int? left = k > 0 ? ln.Idx[k - 1] : null;
            int? right = k < cnt - 1 ? ln.Idx[k + 1] : null;
            var prev = li > 0 ? a.Lines[li - 1] : null;
            var next = li < nl - 1 ? a.Lines[li + 1] : null;
            v.AddRange(ln.Kw);
            v.AddRange(left is { } lj ? KeywordFlags(words[lj].Text) : zeroKw);
            v.AddRange(prev?.Kw ?? zeroKw);
            v.AddRange(next?.Kw ?? zeroKw);
            var support = 0;
            if (amt)
            {
                for (var j = 0; j < n; j++)
                {
                    if (j != i && a.Infos[j].IsAmount && Math.Abs(a.X1[j] - x1) <= 0.5 * a.MedH)
                        support++;
                }
            }

            v.AddRange(
            [
                B(left is { } l1 && a.Infos[l1].IsAmount),
                left is { } l2 ? a.Infos[l2].EndsSep : 0.0,
                left is { } l3 ? AlphaOf(l3) : 0.0,
                B(right is { } r1 && a.Infos[r1].IsAmount),
                right is { } r2 ? a.Infos[r2].Tail2 : 0.0,
                right is { } r3 ? AlphaOf(r3) : 0.0,
                left is { } l4 ? Clip((x0 - a.X1[l4]) / a.MedH, -1.0, 10.0) / 10.0 : 0.0,
                right is { } r4 ? Clip((a.X0[r4] - x1) / a.MedH, -1.0, 10.0) / 10.0 : 0.0,
                B(prev is not null && prev.AmountIdx.Length > 0), B(next is not null && next.AmountIdx.Length > 0),
                prev is not null ? Math.Min(prev.Idx.Length, 10) / 10.0 : 0.0,
                next is not null ? Math.Min(next.Idx.Length, 10) / 10.0 : 0.0,
                Math.Min(support, 20) / 20.0,
            ]);
            if (v.Count != TokenFeatureCount)
                throw new InvalidOperationException($"token feature count {v.Count} != {TokenFeatureCount}");
            result[i] = ToF32(v);
        }

        return result;
    }

    private static List<double> LineVec(Doc a, Line ln)
    {
        var first = a.Infos[ln.Idx[0]];
        var v = new List<double>
        {
            Math.Min(ln.Idx.Length, 10) / 10.0, (ln.X0 - a.MinX) / a.Pw, (ln.X1 - a.MinX) / a.Pw,
            (ln.Cy - a.MinY) / a.Ph, B(ln.AmountIdx.Length > 0), Math.Min(ln.AmountIdx.Length, 4) / 4.0,
            B(a.Infos[ln.Idx[^1]].IsAmount), B(first.IsInt == 1.0 && first.Small == 1.0), ln.AlphaRatio, ln.DigitRatio,
        };
        v.AddRange(ln.Kw);
        return v;
    }

    /// <summary>One vector of <see cref="PairFeatureCount"/> values per adjacent line pair (line i, i + 1).</summary>
    public static float[][] PairFeatures(IReadOnlyList<OcrWord> words)
    {
        if (words.Count == 0)
            return [];
        var a = Analyse(words);
        var nl = a.Lines.Count;
        var vecs = a.Lines.Select(l => LineVec(a, l)).ToList();
        var result = new float[Math.Max(nl - 1, 0)][];
        for (var i = 0; i < nl - 1; i++)
        {
            var p = a.Lines[i];
            var q = a.Lines[i + 1];
            var v = new List<double>(vecs[i]);
            v.AddRange(vecs[i + 1]);
            v.AddRange(
            [
                Clip((q.Cy - p.Cy) / a.MedH, 0.0, 5.0) / 5.0, Clip((q.X0 - p.X0) / a.Pw, -1.0, 1.0),
                Clip((q.X1 - p.X1) / a.Pw, -1.0, 1.0), Clip((q.Top - p.Bottom) / a.MedH, -1.0, 5.0) / 5.0,
                Math.Min(i, 100) / 100.0, Math.Min(nl - 1 - (i + 1), 100) / 100.0,
                B((p.AmountIdx.Length > 0) != (q.AmountIdx.Length > 0)),
                B(p.AmountIdx.Length > 0 && q.AmountIdx.Length > 0),
            ]);
            if (v.Count != PairFeatureCount)
                throw new InvalidOperationException($"pair feature count {v.Count} != {PairFeatureCount}");
            result[i] = ToF32(v);
        }

        return result;
    }
}
