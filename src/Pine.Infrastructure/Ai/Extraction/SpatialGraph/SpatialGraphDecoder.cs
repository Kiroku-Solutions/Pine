using System.Text.RegularExpressions;

namespace Pine.Infrastructure.Ai.Extraction.SpatialGraph;

/// <summary>One decoded line item, still as the text the OCR read.</summary>
internal sealed record DecodedItem(string? Name, string? Quantity, string? UnitPrice, string Price, bool IsDiscount, int RowCount, float Confidence);

/// <summary>The fields the model's roles spell out, still as text (<c>null</c> when no word carries the role).</summary>
internal sealed record DecodedReceipt(
    string? Merchant, string? Date, string? Total, string? Tax, string? Subtotal, string? Tip, string? Discount, string? Delivery,
    IReadOnlyDictionary<string, float> Confidence, IReadOnlyList<DecodedItem> Items);

/// <summary>
/// Port of <c>research/phase2/features.py</c> <c>decode_doc</c>: roles to the four headline fields plus line items,
/// grouping the words of an item (one or two rows) by following the link head to the item's anchor word.
/// </summary>
internal static partial class SpatialGraphDecoder
{
    /// <summary>Order of the model's node logits (<c>model.NODE_LABELS</c>). Never reorder without retraining.</summary>
    public static readonly IReadOnlyList<string> Labels =
    [
        "O", "MERCHANT", "DATE", "TOTAL", "SUBTOTAL", "TAX", "TAX_BASE", "TIP", "DISCOUNT", "DELIVERY",
        "PAYMENT_CHANGE", "ITEM_DESC", "ITEM_QTY", "ITEM_UNIT_PRICE", "ITEM_TOTAL", "ITEM_DISCOUNT", "CURRENCY",
    ];

    private const int Merchant = 1, Date = 2, Total = 3, Subtotal = 4, Tax = 5, Tip = 7, Discount = 8, Delivery = 9,
        ItemDesc = 11, ItemQty = 12, ItemUnit = 13, ItemTotal = 14, ItemDiscount = 15;

    private const RegexOptions Opts = RegexOptions.CultureInvariant | RegexOptions.IgnoreCase;

    [GeneratedRegex(@"^(x\d+|\d+\s*x|x)$", Opts)] private static partial Regex QuantityToken();
    [GeneratedRegex(@"^x\d{2,}$", Opts)] private static partial Regex PackSize();
    // shortcut: "7 UP" reads as qty 7 + name "UP"; applied only when the model found no quantity (OCR phrase boxes glue "2 SUNDAE").
    [GeneratedRegex(@"^(\d{1,3}(?:[.,]\d{1,3})?)\s+([^\W\d_].*)$", RegexOptions.CultureInvariant)] private static partial Regex LeadingQuantity();
    [GeneratedRegex(@"^rp\.?$", Opts)] private static partial Regex RupiahOnly();
    [GeneratedRegex(@"^rp\.?", Opts)] private static partial Regex RupiahPrefix();
    [GeneratedRegex(@"^rp\.?\d", Opts)] private static partial Regex RupiahPrefixedAmount();
    [GeneratedRegex(@"^[^\d\-]{0,3}-?(\d{1,3}([.,]\d{3})*([.,]\d{1,2})?|\d+([.,]\d+)?)$", RegexOptions.CultureInvariant)] private static partial Regex CleanAmount();
    [GeneratedRegex(@"^(?<a>.*[A-Za-z][^\d]*?)(?<n>[.,]?\d[\d.,]*)$", RegexOptions.CultureInvariant)] private static partial Regex Glued();
    [GeneratedRegex(@"\d+", RegexOptions.CultureInvariant)] private static partial Regex Digits();

    /// <summary>Decodes one receipt. <paramref name="nodeConfidence"/> is the temperature-scaled probability of the predicted role.</summary>
    public static DecodedReceipt Decode(SpatialGraphInput f, int[] nodePred, float[] nodeConfidence, int[] linkPred)
    {
        var n = f.N;
        (int Row, int Index) Pos(int i) => (f.Rows[i], i);
        int ByPos(int a, int b) => Pos(a).CompareTo(Pos(b));
        List<int> Of(int role) => [.. Enumerable.Range(0, n).Where(i => nodePred[i] == role)];

        var confidence = new Dictionary<string, float>();
        string? merchant = null;
        var merchants = Of(Merchant);
        if (merchants.Count > 0)
        {
            merchants.Sort(ByPos);
            merchant = string.Join(' ', merchants.Select(i => f.Texts[i]));
            confidence["MERCHANT"] = Mean(merchants, nodeConfidence);
        }

        string? BestGroupText(int role, bool amount, string? key)
        {
            var idx = Of(role);
            if (idx.Count == 0)
                return null;
            var g = BestRowGroup(idx, f.Rows, nodeConfidence);
            g.Sort(ByPos);
            if (key is not null)
                confidence[key] = Mean(g, nodeConfidence);
            return amount ? JoinAmount(g.Select(i => f.Texts[i])) : string.Join(' ', g.Select(i => f.Texts[i]));
        }

        var date = BestGroupText(Date, false, "DATE");
        var total = BestGroupText(Total, true, "TOTAL");
        var tax = BestGroupText(Tax, true, "TAX");
        var subtotal = BestGroupText(Subtotal, true, null);
        var tip = BestGroupText(Tip, true, null);
        var discount = BestGroupText(Discount, true, null);
        var delivery = BestGroupText(Delivery, true, null);

        return new DecodedReceipt(merchant, date, total, tax, subtotal, tip, discount, delivery, confidence, DecodeItems(f, nodePred, nodeConfidence, linkPred));
    }

    private static List<DecodedItem> DecodeItems(SpatialGraphInput f, int[] nodePred, float[] nodeConfidence, int[] linkPred)
    {
        var n = f.N;
        (int Row, int Index) Pos(int i) => (f.Rows[i], i);

        // Follow link pointers to a root (at most 4 hops) and group by root, in first-seen order.
        var groups = new List<(int Root, List<int> Members)>();
        for (var i = 0; i < n; i++)
        {
            if (nodePred[i] is < ItemDesc or > ItemDiscount)
                continue;
            var r = i;
            for (var hop = 0; hop < 4; hop++)
            {
                var next = linkPred[r];
                if (next == r || next < 0 || next >= n)
                    break;
                r = next;
            }

            var at = groups.FindIndex(g => g.Root == r);
            if (at < 0)
                groups.Add((r, [i]));
            else
                groups[at].Members.Add(i);
        }

        var items = new List<(DecodedItem Item, (int, int) Position)>();
        foreach (var (_, members) in groups)
        {
            members.Sort((a, b) => Pos(a).CompareTo(Pos(b)));
            List<int> Sel(int role) => [.. members.Where(i => nodePred[i] == role)];
            var totals = Sel(ItemTotal);
            var isDiscount = totals.Count == 0;
            if (isDiscount)
                totals = Sel(ItemDiscount);
            if (totals.Count == 0)
                continue;

            var desc = Sel(ItemDesc);
            var qtyDesc = desc.Where(i => QuantityToken().IsMatch(f.Texts[i].Trim()) && !PackSize().IsMatch(f.Texts[i].Trim())).ToList();
            var parts = desc.Where(i => !qtyDesc.Contains(i)).Select(i => (Pos: Pos(i), Text: f.Texts[i])).ToList();

            string Amount(List<int> idxs)
            {
                var tokens = new List<string>();
                foreach (var i in idxs)
                {
                    var (prefix, number) = Unglue(f.Texts[i]);
                    if (prefix is not null && RupiahOnly().IsMatch(prefix.Trim()))
                        prefix = null; // 'Rp35.000' is one price token, not a name 'Rp' + amount
                    if (prefix is not null)
                        parts.Add((Pos(i), prefix));
                    tokens.Add(number);
                }

                return ItemAmount(tokens);
            }

            var unit = Amount(Sel(ItemUnit));
            var price = Amount(totals);
            var name = string.Join(' ', parts.OrderBy(p => p.Pos).Select(p => p.Text));
            var qty = QuantityValue([.. Sel(ItemQty).Select(i => f.Texts[i])], [.. qtyDesc.Select(i => f.Texts[i])]);
            if (qty is null && LeadingQuantity().Match(name) is { Success: true } lead)
            {
                qty = lead.Groups[1].Value.Replace(',', '.');
                name = lead.Groups[2].Value;
            }

            items.Add((new DecodedItem(
                name.Length == 0 ? null : name,
                qty,
                unit.Length == 0 ? null : unit,
                price,
                isDiscount,
                members.Select(i => f.Rows[i]).Distinct().Count(),
                totals.Min(i => nodeConfidence[i])), members.Min(Pos)));
        }

        return [.. items.OrderBy(x => x.Position).Select(x => x.Item)];
    }

    private static List<int> BestRowGroup(List<int> idx, int[] rows, float[] confidence)
    {
        var byRow = new List<(int Row, List<int> Members)>();
        foreach (var i in idx)
        {
            var at = byRow.FindIndex(g => g.Row == rows[i]);
            if (at < 0)
                byRow.Add((rows[i], [i]));
            else
                byRow[at].Members.Add(i);
        }

        // First of equal means wins, like Python's max over an insertion-ordered dict.
        var best = byRow[0].Members;
        var bestMean = Mean(best, confidence);
        foreach (var (_, members) in byRow.Skip(1))
        {
            var mean = Mean(members, confidence);
            if (mean > bestMean)
            {
                best = members;
                bestMean = mean;
            }
        }

        return [.. best];
    }

    private static float Mean(List<int> idx, float[] confidence) => (float)idx.Average(i => (double)confidence[i]);

    // ------------------------------------------------------------------ text helpers (features.py)
    private static bool NumLike(string t) =>
        t.Length > 0 && t.Any(char.IsDigit) && t.All(c => char.IsDigit(c) || ".,-$OoIl".Contains(c, StringComparison.Ordinal));

    /// <summary>O/o to 0 and I/l to 1 inside a token that is mostly digits (OCR slip repair for amounts).</summary>
    internal static string FixDigits(string t) =>
        NumLike(t.Replace("O", "0", StringComparison.Ordinal).Replace("I", "1", StringComparison.Ordinal))
            ? t.Replace("O", "0", StringComparison.Ordinal).Replace("o", "0", StringComparison.Ordinal)
                .Replace("I", "1", StringComparison.Ordinal).Replace("l", "1", StringComparison.Ordinal)
            : t;

    private static string JoinAmount(IEnumerable<string> texts) => string.Concat(texts.Select(FixDigits));

    private static (string? Prefix, string Number) Unglue(string t)
    {
        var m = Glued().Match(t);
        return m.Success && !NumLike(t) && m.Groups["n"].Value.TrimStart('.', ',').Length >= 2
            ? (m.Groups["a"].Value, m.Groups["n"].Value)
            : (null, t);
    }

    private static string ItemAmount(List<string> tokens)
    {
        tokens = [.. tokens.Where(t => !RupiahOnly().IsMatch(t.Trim()))
            .Select(t => RupiahPrefixedAmount().IsMatch(t) ? RupiahPrefix().Replace(t, string.Empty) : t)];
        var full = JoinAmount(tokens);
        if (CleanAmount().IsMatch(full))
            return full;
        for (var k = tokens.Count - 1; k > 0; k--)
        {
            var joined = JoinAmount(tokens.Take(k));
            if (CleanAmount().IsMatch(joined))
                return joined;
        }

        return full;
    }

    private static string? QuantityValue(List<string> quantityTokens, List<string> descTokens)
    {
        static bool Bare(string t) => t.Trim().Equals("x", StringComparison.OrdinalIgnoreCase);
        static string Val(string t)
        {
            t = t.Trim();
            if (!QuantityToken().IsMatch(t))
                return FixDigits(t);
            var m = Digits().Match(t);
            return m.Success ? m.Value : "1";
        }

        var real = quantityTokens.Where(t => !Bare(t)).Select(Val).ToList();
        if (real.Count > 0)
            return string.Join(' ', real);
        var candidates = descTokens.Where(t => !Bare(t)).Select(Val).ToList();
        if (candidates.Count == 0)
            candidates = [.. quantityTokens.Concat(descTokens).Select(Val)];
        return candidates.Count > 0 ? candidates[0] : null;
    }
}
