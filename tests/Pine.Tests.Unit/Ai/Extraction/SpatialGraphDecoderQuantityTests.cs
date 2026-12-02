using FluentAssertions;
using Pine.Infrastructure.Ai.Extraction.SpatialGraph;
using Xunit;

namespace Pine.Tests.Unit.Ai.Extraction;

public class SpatialGraphDecoderQuantityTests
{
    private const int ItemDesc = 11, ItemQty = 12, ItemTotal = 14;

    private static DecodedItem DecodeOne(string[] texts, int[] roles)
    {
        var n = texts.Length;
        var input = new SpatialGraphInput(n, [], [], [], [], texts, new int[n]);
        var link = new int[n];
        for (var i = 0; i < n; i++) link[i] = i == 0 ? 0 : 0; // every token points at token 0: one item
        var receipt = SpatialGraphDecoder.Decode(input, roles, [.. System.Linq.Enumerable.Repeat(0.9f, n)], link);
        return receipt.Items.Should().ContainSingle().Subject;
    }

    [Theory]
    [InlineData("2 SUNDAE CAJUN", "2", "SUNDAE CAJUN")]
    [InlineData("0,5 WHISKEY", "0.5", "WHISKEY")]
    [InlineData("12 CUPS LARGE", "12", "CUPS LARGE")]
    public void A_leading_number_in_the_name_becomes_the_quantity_when_none_was_read(string name, string qty, string rest)
    {
        var item = DecodeOne([name, "20.40"], [ItemDesc, ItemTotal]);
        item.Quantity.Should().Be(qty);
        item.Name.Should().Be(rest);
    }

    [Fact]
    public void A_quantity_the_model_read_is_never_overridden()
    {
        var item = DecodeOne(["3", "7 UP", "5.00"], [ItemQty, ItemDesc, ItemTotal]);
        item.Quantity.Should().Be("3");
        item.Name.Should().Be("7 UP");
    }

    [Fact]
    public void A_name_without_a_leading_number_is_untouched()
    {
        var item = DecodeOne(["COCA COLA 2L", "5.00"], [ItemDesc, ItemTotal]);
        item.Quantity.Should().BeNull();
        item.Name.Should().Be("COCA COLA 2L");
    }
}
