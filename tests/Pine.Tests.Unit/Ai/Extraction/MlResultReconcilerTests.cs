using System.Collections.Generic;
using System.Linq;
using FluentAssertions;
using Pine.Core.Ai;
using Pine.Core.Transactions;
using Pine.Infrastructure.Ai.Extraction;
using Xunit;

namespace Pine.Tests.Unit.Ai.Extraction;

public class MlResultReconcilerTests
{
    private static ReceiptExtractionResult Result(decimal total, params decimal[] items) =>
        new("Shop", total, "USD", null, ReceiptConfidence.None,
            LineItems: items.Select(p => new ReceiptLineItem("x", 1m, p, p, LineItemKind.Product)).ToList());

    [Fact]
    public void An_empty_model_reading_does_not_erase_the_heuristic_lines_when_neither_closes()
    {
        var ml = Result(100m);
        var heuristic = Result(100m, 30m, 20m);

        MlResultReconciler.Reconcile(ml, heuristic).LineItems.Should().HaveCount(2);
    }

    [Fact]
    public void The_model_lines_win_when_only_they_close_the_books()
    {
        var ml = Result(50m, 30m, 20m);
        var heuristic = Result(50m, 30m);

        MlResultReconciler.Reconcile(ml, heuristic).LineItems.Should().HaveCount(2);
    }
}
