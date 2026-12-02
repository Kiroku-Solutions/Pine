using System.Globalization;
using System.Text.RegularExpressions;
using Pine.Core.Ai;

namespace Pine.Infrastructure.Ai.Extraction.SpatialGraph;

/// <summary>The model inputs of one receipt: N words in reading order, flattened row-major.</summary>
/// <param name="N">Number of words (at most <see cref="SpatialGraphFeatures.MaxNodes"/>).</param>
/// <param name="SubwordIds">[N,4] first four BPE ids of the word, 0 padded.</param>
/// <param name="CharIds">[N,16] first 8 and last 8 characters, 0 padded.</param>
/// <param name="Morph">[N,16] morphological features.</param>
/// <param name="Boxes">[N,6] x0,y0,x1,y1,w,h divided by one scale so the page extent is at most 1.</param>
/// <param name="Texts">The word texts in reading order.</param>
/// <param name="Rows">The row id of each word in reading order.</param>
internal sealed record SpatialGraphInput(int N, long[] SubwordIds, long[] CharIds, float[] Morph, float[] Boxes, string[] Texts, int[] Rows);

/// <summary>
/// Port of <c>research/phase2/features.py</c> <c>doc_features</c>: reading order, BPE ids, character ids, the 16
/// morphological features and the normalised boxes. Line by line, same arithmetic; the parity test compares every value.
/// </summary>
/// <remarks>
/// Known, accepted differences: Python's <c>str.isdigit/isalpha/isupper</c> and <c>len</c> work on code points; this uses
/// the same Unicode categories on UTF-16 units, which only differs outside the BMP (never emitted by the Latin OCR).
/// </remarks>
internal static partial class SpatialGraphFeatures
{
    public const int MaxNodes = 256;
    public const int SubwordCount = 4;
    public const int CharCount = 16;
    public const int MorphCount = 16;
    public const int BoxCount = 6;
    private const int CharUnknown = 96;

    private static readonly HashSet<string> CurrencyTokens =
        new(["$", "S/", "S/.", "£", "€", "RM", "USD", "US$", "EUR", "COP", "MXN"], StringComparer.Ordinal);

    private const RegexOptions Opts = RegexOptions.CultureInvariant;

    [GeneratedRegex(@"^[^\d]{0,3}-?\d{1,3}([.,]\d{3})*[.,]\d{2}$|^[^\d]{0,3}-?\d+[.,]\d{2}$", Opts)] private static partial Regex Amount2();
    [GeneratedRegex(@"^[^\d]{0,3}-?\d+[.,]\d{4}$", Opts)] private static partial Regex Amount4();
    [GeneratedRegex(@"^\d{1,3}([.,]\d{3})+$", Opts)] private static partial Regex Grouped();
    [GeneratedRegex(@"^\d{1,2}$", Opts)] private static partial Regex SmallInt();
    [GeneratedRegex(@"^\d{1,3}[.,]\d{3}$", Opts)] private static partial Regex DecimalQty();
    [GeneratedRegex(@"^\d+([.,]\d+)?\s?%$", Opts)] private static partial Regex Percent();
    [GeneratedRegex(@"\d{1,4}[-/.]\d{1,2}[-/.]\d{2,4}", Opts)] private static partial Regex DateLike();
    [GeneratedRegex(@"^\d{1,2}:\d{2}(:\d{2})?", Opts)] private static partial Regex TimeLike();
    [GeneratedRegex(@"^\d{5,}$", Opts)] private static partial Regex Sku();
    [GeneratedRegex(@"\d[.,]$", Opts)] private static partial Regex SeparatorEnd();

    /// <summary>Builds the model inputs from OCR words; <paramref name="encode"/> is the tokenizer (<see cref="BpeTokenizer.Encode"/>).</summary>
    public static SpatialGraphInput Build(IReadOnlyList<OcrWord> words, Func<string, int[]> encode)
    {
        var boxes = words.Select(w => new[]
        {
            (double)w.BoundingBox.Left, w.BoundingBox.Top, w.BoundingBox.Right, w.BoundingBox.Bottom,
        }).ToArray();
        var (fullOrder, rowOf) = ReadingOrder(boxes);
        var order = fullOrder.Take(MaxNodes).ToArray();
        var n = order.Length;

        var normalised = new float[n * 4];
        for (var k = 0; k < n; k++)
            for (var c = 0; c < 4; c++)
                normalised[k * 4 + c] = (float)boxes[order[k]][c];
        if (n > 0)
        {
            var scale = 1f;
            for (var k = 0; k < n; k++)
                scale = Math.Max(scale, Math.Max(normalised[k * 4 + 2], normalised[k * 4 + 3]));
            for (var i = 0; i < normalised.Length; i++)
                normalised[i] /= scale;
        }

        var texts = order.Select(i => words[i].Text ?? string.Empty).ToArray();
        var rows = order.Select(i => rowOf[i]).ToArray();
        var input = new SpatialGraphInput(
            n, new long[n * SubwordCount], new long[n * CharCount], new float[n * MorphCount], new float[n * BoxCount], texts, rows);

        for (var k = 0; k < n; k++)
        {
            var ids = encode(texts[k]);
            for (var s = 0; s < SubwordCount && s < ids.Length; s++)
                input.SubwordIds[k * SubwordCount + s] = ids[s];
            CharIds(texts[k]).CopyTo(input.CharIds, k * CharCount);

            var splitNeighbour = k > 0 && SeparatorEnd().IsMatch(texts[k - 1])
                && rowOf[order[k - 1]] == rowOf[order[k]] && IsAllDigits(texts[k].Replace(" ", string.Empty, StringComparison.Ordinal));
            MorphFeatures(texts[k], words[order[k]].Confidence, splitNeighbour).CopyTo(input.Morph, k * MorphCount);

            var (x0, y0, x1, y1) = (normalised[k * 4], normalised[k * 4 + 1], normalised[k * 4 + 2], normalised[k * 4 + 3]);
            float[] box = [x0, y0, x1, y1, x1 - x0, y1 - y0];
            box.CopyTo(input.Boxes, k * BoxCount);
        }

        return input;
    }

    /// <summary>Reading order and the row id of every ORIGINAL word: chain-clusters by centre y with 0.6 x median height.</summary>
    internal static (int[] Order, int[] RowOf) ReadingOrder(double[][] boxes)
    {
        if (boxes.Length == 0)
            return ([], []);
        var heights = boxes.Select(b => Math.Max(1.0, b[3] - b[1])).OrderBy(h => h).ToArray();
        var threshold = 0.6 * heights[heights.Length / 2];
        double CentreY(int i) => (boxes[i][1] + boxes[i][3]) / 2;
        var byY = Enumerable.Range(0, boxes.Length).OrderBy(CentreY).ToArray(); // stable, like Python's sorted

        var rows = new List<List<int>>();
        var current = new List<int>();
        double? last = null;
        foreach (var i in byY)
        {
            var cy = CentreY(i);
            if (last is { } l && cy - l > threshold)
            {
                rows.Add(current);
                current = [];
            }

            current.Add(i);
            last = cy;
        }

        rows.Add(current);
        var order = new List<int>(boxes.Length);
        var rowOf = new int[boxes.Length];
        for (var r = 0; r < rows.Count; r++)
        {
            var members = rows[r].OrderBy(i => boxes[i][0]).ToList();
            foreach (var i in members)
                rowOf[i] = r;
            order.AddRange(members);
        }

        return ([.. order], rowOf);
    }

    /// <summary>First 8 + last 8 characters (when longer than 16) as printable-ASCII ids 1..95, 96 for anything else, 0 padded.</summary>
    internal static long[] CharIds(string text)
    {
        var cps = CodePoints(text);
        if (cps.Length > CharCount)
            cps = [.. cps.Take(8), .. cps.Skip(cps.Length - 8)];
        var ids = new long[CharCount];
        for (var i = 0; i < cps.Length; i++)
            ids[i] = cps[i] is >= 32 and <= 126 ? cps[i] - 31 : CharUnknown;
        return ids;
    }

    /// <summary>The 16 morphological features of one word, in the order of <c>MORPH_NAMES</c>.</summary>
    internal static float[] MorphFeatures(string text, float confidence, bool splitNeighbour)
    {
        var t = text.Trim();
        var cps = CodePoints(t);
        var n = Math.Max(1, cps.Length);
        var digits = cps.Count(IsDigit);
        var alpha = cps.Count(c => c < 0x10000 && char.IsLetter((char)c));
        var upper = cps.Count(c => c < 0x10000 && char.IsUpper((char)c));
        static float B(bool v) => v ? 1f : 0f;

        return
        [
            B(Amount2().IsMatch(t)), B(Amount4().IsMatch(t)), B(Grouped().IsMatch(t)),
            B(SmallInt().IsMatch(t) && IsQuantity(t)), B(DecimalQty().IsMatch(t)),
            B(Percent().IsMatch(t)), B(DateLike().IsMatch(t)), B(TimeLike().IsMatch(t)),
            B(Sku().IsMatch(t)), B(t.AsSpan().IndexOfAny("$£€") >= 0 || CurrencyTokens.Contains(t.ToUpperInvariant())),
            (float)((double)digits / n), (float)((double)upper / n), (float)((double)alpha / n),
            (float)(Math.Log(1.0 + cps.Length) / 3.0), confidence,
            B(splitNeighbour || SeparatorEnd().IsMatch(t)),
        ];
    }

    // 1 <= int(t) <= 99 for a one or two digit string (any Unicode decimal digit, as Python's int()).
    private static bool IsQuantity(string t)
    {
        var value = t.Aggregate(0, (acc, c) => acc * 10 + CharUnicodeInfo.GetDecimalDigitValue(c));
        return value is >= 1 and <= 99;
    }

    // Python str.isdigit: Unicode Numeric_Type Digit or Decimal.
    private static bool IsDigit(int codePoint) => codePoint < 0x10000 && CharUnicodeInfo.GetDigitValue((char)codePoint) >= 0;

    private static bool IsAllDigits(string s) => s.Length > 0 && CodePoints(s).All(IsDigit);

    private static int[] CodePoints(string s) => [.. s.EnumerateRunes().Select(r => r.Value)];
}
