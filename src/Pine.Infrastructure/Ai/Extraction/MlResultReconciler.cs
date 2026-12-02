using Pine.Core.Ai;

namespace Pine.Infrastructure.Ai.Extraction;

/// <summary>
/// Shared last step of the learned extractors: choose between the model's line items and the heuristic's by which one
/// closes the books against the (guarded) total, and decide whether the tax is already inside the prices.
/// </summary>
internal static class MlResultReconciler
{
    /// <summary>Keeps the reading whose lines close the books against the (guarded) total; the model's own when both do.</summary>
    internal static ReceiptExtractionResult Reconcile(ReceiptExtractionResult guarded, ReceiptExtractionResult heuristic)
    {
        var total = guarded.TotalAmount ?? 0m;
        var own = new ReceiptAccountingCandidate(guarded.LineItems ?? [], total, guarded.TaxAmount);
        var theirs = new ReceiptAccountingCandidate(heuristic.LineItems ?? [], total, guarded.TaxAmount);
        switch (ReceiptAccountingReconciler.Pick([own, theirs]))
        {
            case 0:
                return WithTaxIncluded(guarded, ReceiptAccountingReconciler.Evaluate(own));
            case 1:
                return WithTaxIncluded(
                    guarded with
                    {
                        LineItems = heuristic.LineItems,
                        Confidence = guarded.Confidence with { LineItems = heuristic.Confidence.LineItems },
                    },
                    ReceiptAccountingReconciler.Evaluate(theirs));
            default:
                // Neither reading closes the books: an empty model reading must not erase the heuristic's lines.
                return (guarded.LineItems?.Count ?? 0) == 0 && (heuristic.LineItems?.Count ?? 0) > 0
                    ? guarded with
                    {
                        LineItems = heuristic.LineItems,
                        Confidence = guarded.Confidence with { LineItems = heuristic.Confidence.LineItems },
                    }
                    : guarded;
        }
    }

    private static ReceiptExtractionResult WithTaxIncluded(ReceiptExtractionResult result, ReceiptReconciliation r) =>
        result.TaxAmount is > 0m ? result with { TaxIncluded = r.TaxIncluded } : result;
}
