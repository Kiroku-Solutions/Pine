using System;
using System.Collections.Generic;
using System.Linq;
using Pine.Core.Transactions;

namespace Pine.Core.Ai;

/// <summary>One reading of a receipt: its lines, the total and the tax it claims (<c>null</c> when none).</summary>
public sealed record ReceiptAccountingCandidate(IReadOnlyList<ReceiptLineItem> Items, decimal Total, decimal? Tax);

/// <summary>Whether a candidate closes, how far off it is (<c>computed - total</c>) and whether the tax is inside the prices.</summary>
public sealed record ReceiptReconciliation(bool Closes, decimal Difference, bool TaxIncluded);

/// <summary>
/// Checks that products + tax (when charged on top) + tip + delivery + rounding - discount equals the total.
/// Pure and deterministic, decimal arithmetic only.
/// </summary>
/// <remarks>
/// The tolerance is two cents: SRI invoices print 4-decimal unit prices but a 2-decimal total, so the lines
/// legitimately differ from the total by sub-cent amounts. A discount is subtracted whatever its sign.
/// Tax is read from <see cref="ReceiptAccountingCandidate.Tax"/>, or from the Tax lines when it is null, never from both.
/// </remarks>
public static class ReceiptAccountingReconciler
{
    /// <summary>The largest gap, in currency units, that still counts as closed.</summary>
    public const decimal Tolerance = 0.02m;

    /// <summary>Evaluates one candidate. When only the tax-free sum matches while a tax exists, the tax is already in the prices.</summary>
    public static ReceiptReconciliation Evaluate(ReceiptAccountingCandidate candidate)
    {
        ArgumentNullException.ThrowIfNull(candidate);
        decimal Sum(LineItemKind kind) => candidate.Items.Where(i => i.Kind == kind).Sum(i => i.TotalPrice);

        var baseAmount = Sum(LineItemKind.Product) + Sum(LineItemKind.Tip) + Sum(LineItemKind.Delivery)
            + Sum(LineItemKind.Rounding) - Math.Abs(Sum(LineItemKind.Discount));
        var tax = candidate.Tax ?? Sum(LineItemKind.Tax);

        var onTop = baseAmount + tax - candidate.Total;
        if (Math.Abs(onTop) <= Tolerance)
            return new ReceiptReconciliation(true, onTop, false);

        var without = baseAmount - candidate.Total;
        return tax > 0m && Math.Abs(without) <= Tolerance
            ? new ReceiptReconciliation(true, without, true)
            : new ReceiptReconciliation(false, onTop, false);
    }

    /// <summary>Index of the closing candidate with the smallest gap (the first on a tie), or -1 when none closes.</summary>
    public static int Pick(IReadOnlyList<ReceiptAccountingCandidate> candidates)
    {
        ArgumentNullException.ThrowIfNull(candidates);
        var best = -1;
        var bestGap = decimal.MaxValue;
        for (var i = 0; i < candidates.Count; i++)
        {
            var r = Evaluate(candidates[i]);
            var gap = Math.Abs(r.Difference);
            if (r.Closes && gap < bestGap)
            {
                best = i;
                bestGap = gap;
            }
        }

        return best;
    }
}
