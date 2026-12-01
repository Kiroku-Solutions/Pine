using System.Linq;
using System.Collections.Generic;
using FluentAssertions;
using Pine.Core.Ai;
using Pine.Core.Transactions;
using Pine.Infrastructure.Ai.Extraction;
using Xunit;

namespace Pine.Tests.Unit.Ai.Extraction;

public class MlExtractionGuardTests
{
    private static OcrWord Word(string text) => new() { Text = text, Confidence = 0.9f };

    private static readonly IReadOnlyList<OcrWord> Words = [Word("SUBTOTAL"), Word("25,32"), Word("IVA"), Word("3,80"), Word("TOTAL"), Word("29,12")];

    private static ReceiptExtractionResult Result(decimal? total, decimal? tax, bool included = false, params decimal[] items) =>
        new("Shop", total, "USD", null, ReceiptConfidence.None,
            LineItems: items.Select(p => new ReceiptLineItem("x", 1m, p, p, LineItemKind.Product)).ToList(),
            TaxAmount: tax, TaxIncluded: included);

    [Fact]
    public void A_total_that_is_not_printed_on_the_receipt_falls_back_to_the_heuristic()
    {
        var ml = Result(31.50m, 3.80m);
        var heuristic = Result(29.12m, 3.80m);

        MlExtractionGuard.Apply(ml, heuristic, Words).TotalAmount.Should().Be(29.12m);
    }

    [Fact]
    public void A_total_below_the_items_is_rejected_even_when_printed()
    {
        var ml = Result(3.80m, null, false, 25.32m);
        var heuristic = Result(29.12m, null);

        MlExtractionGuard.Apply(ml, heuristic, Words).TotalAmount.Should().Be(29.12m);
    }

    [Fact]
    public void A_tax_larger_than_the_total_is_rejected_per_field_and_the_total_is_kept()
    {
        var ml = Result(25.32m, 29.12m);
        var heuristic = Result(29.12m, 3.80m);

        var merged = MlExtractionGuard.Apply(ml, heuristic, Words);

        merged.TotalAmount.Should().Be(25.32m);
        merged.TaxAmount.Should().Be(3.80m);
    }

    [Fact]
    public void A_tax_that_is_not_printed_falls_back_to_the_heuristic_tax()
    {
        var ml = Result(29.12m, 4.44m);
        var heuristic = Result(29.12m, 3.80m);

        MlExtractionGuard.Apply(ml, heuristic, Words).TaxAmount.Should().Be(3.80m);
    }

    [Fact]
    public void A_consistent_model_result_is_kept_unchanged()
    {
        var ml = Result(29.12m, 3.80m, false, 25.32m);

        MlExtractionGuard.Apply(ml, Result(1m, null), Words).Should().Be(ml);
    }
}
