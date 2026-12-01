using System.Collections.Generic;
using FluentAssertions;
using Pine.Core.Ai;
using Pine.Core.Transactions;
using Xunit;

namespace Pine.Tests.Unit.Ai;

public class ReceiptAccountingReconcilerTests
{
    private static ReceiptLineItem Item(decimal price, LineItemKind kind = LineItemKind.Product) =>
        new("x", 1m, price, price, kind);

    [Fact]
    public void Ecuador_four_decimal_prices_close_on_the_two_decimal_total_with_tax_on_top()
    {
        // 18.2420 + 7.0800 = 25.3220; 15% IVA = 3.7983; 29.1203 prints as 29.12.
        var result = ReceiptAccountingReconciler.Evaluate(
            new ReceiptAccountingCandidate([Item(18.2420m), Item(7.0800m)], 29.12m, 3.80m));

        result.Closes.Should().BeTrue();
        result.TaxIncluded.Should().BeFalse();
    }

    [Fact]
    public void Items_that_already_add_up_to_the_total_mean_the_tax_is_included()
    {
        var result = ReceiptAccountingReconciler.Evaluate(
            new ReceiptAccountingCandidate([Item(10m), Item(5m)], 15m, 1.96m));

        result.Closes.Should().BeTrue();
        result.TaxIncluded.Should().BeTrue();
    }

    [Fact]
    public void A_discount_line_is_subtracted_whatever_its_sign()
    {
        var negative = ReceiptAccountingReconciler.Evaluate(
            new ReceiptAccountingCandidate([Item(20m), Item(-3m, LineItemKind.Discount)], 17m, null));
        var positive = ReceiptAccountingReconciler.Evaluate(
            new ReceiptAccountingCandidate([Item(20m), Item(3m, LineItemKind.Discount)], 17m, null));

        negative.Closes.Should().BeTrue();
        positive.Closes.Should().BeTrue();
    }

    [Fact]
    public void Signed_rounding_tip_and_delivery_are_added()
    {
        var result = ReceiptAccountingReconciler.Evaluate(new ReceiptAccountingCandidate(
            [Item(9.97m), Item(2m, LineItemKind.Tip), Item(1m, LineItemKind.Delivery), Item(0.03m, LineItemKind.Rounding)],
            13m, null));

        result.Closes.Should().BeTrue();
    }

    [Fact]
    public void A_gap_beyond_the_tolerance_is_reported_as_a_mismatch_with_its_difference()
    {
        var result = ReceiptAccountingReconciler.Evaluate(
            new ReceiptAccountingCandidate([Item(10m)], 12m, null));

        result.Closes.Should().BeFalse();
        result.Difference.Should().Be(-2m);
    }

    [Fact]
    public void Pick_chooses_the_candidate_that_closes_and_none_when_nothing_does()
    {
        var wrong = new ReceiptAccountingCandidate([Item(10m)], 99m, null);
        var right = new ReceiptAccountingCandidate([Item(10m)], 10m, null);

        ReceiptAccountingReconciler.Pick([wrong, right]).Should().Be(1);
        ReceiptAccountingReconciler.Pick([wrong]).Should().Be(-1);
        ReceiptAccountingReconciler.Pick(new List<ReceiptAccountingCandidate>()).Should().Be(-1);
    }
}
