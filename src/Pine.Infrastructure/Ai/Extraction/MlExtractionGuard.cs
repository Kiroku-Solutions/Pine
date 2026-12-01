using Pine.Core.Ai;
using Pine.Core.Transactions;

namespace Pine.Infrastructure.Ai.Extraction;

/// <summary>
/// Stops a learned extractor from inventing money: its total and tax are kept only when the value is printed on
/// the receipt and is arithmetically sane, otherwise that field alone falls back to the heuristic reading.
/// </summary>
internal static class MlExtractionGuard
{
    private const decimal PrintedTolerance = 0.005m;

    public static ReceiptExtractionResult Apply(
        ReceiptExtractionResult ml,
        ReceiptExtractionResult heuristic,
        IReadOnlyList<OcrWord> words)
    {
        var total = AcceptTotal(ml, words) ? ml.TotalAmount : heuristic.TotalAmount;
        var taxOk = AcceptTax(ml, total, words);
        var tax = taxOk ? ml.TaxAmount : heuristic.TaxAmount;
        var included = taxOk ? ml.TaxIncluded : heuristic.TaxIncluded;

        return total == ml.TotalAmount && tax == ml.TaxAmount && included == ml.TaxIncluded
            ? ml
            : ml with { TotalAmount = total, TaxAmount = tax, TaxIncluded = included };
    }

    private static bool AcceptTotal(ReceiptExtractionResult ml, IReadOnlyList<OcrWord> words)
    {
        if (ml.TotalAmount is not > 0m || !IsPrinted(ml.TotalAmount.Value, words))
            return false;

        // A total cannot be smaller than what was bought less the discounts.
        var lines = ml.LineItems ?? [];
        var net = lines.Where(i => i.Kind == LineItemKind.Product).Sum(i => i.TotalPrice)
            - Math.Abs(lines.Where(i => i.Kind == LineItemKind.Discount).Sum(i => i.TotalPrice));
        return ml.TotalAmount.Value >= net - ReceiptAccountingReconciler.Tolerance;
    }

    private static bool AcceptTax(ReceiptExtractionResult ml, decimal? total, IReadOnlyList<OcrWord> words) =>
        ml.TaxAmount is null
        || (ml.TaxAmount > 0m && total is > 0m && ml.TaxAmount < total && IsPrinted(ml.TaxAmount.Value, words));

    private static bool IsPrinted(decimal value, IReadOnlyList<OcrWord> words)
    {
        foreach (var word in words)
        {
            foreach (var separator in new[] { DecimalSeparator.Point, DecimalSeparator.Comma })
            {
                if (ReceiptNumberParser.TryParseAmount(word.Text, separator, out var printed)
                    && Math.Abs(printed - value) <= PrintedTolerance)
                    return true;
            }
        }

        return false;
    }
}
