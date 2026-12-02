using System.Collections.Generic;
using System.IO;
using System.Globalization;
using System.Linq;
using System.Text.Json;
using FluentAssertions;
using Pine.Infrastructure.Ai.Extraction.SpatialGraph;
using Xunit;
using static Pine.Tests.Unit.Ai.Extraction.SpatialGraphTestAssets;

namespace Pine.Tests.Unit.Ai.Extraction;

/// <summary>
/// The C# port must reproduce research/phase2 (features.py, the BPE tokenizer, onnxruntime, decode_doc) on the cases in
/// Fixtures/spatialgraph_parity.json, written by research/phase2/gen_parity_fixtures.py: synthetic receipts at noise 0.3 and
/// 0.6 and real CORD documents. Features and decoded output are compared exactly (floats bit for bit); ONNX logits within
/// 1e-4. Tests that need the uncommitted model bundle are skipped, and reported as skipped, when it is absent.
/// </summary>
public class SpatialGraphParityTests
{
    private static float[] Floats(JsonElement e) => [.. e.EnumerateArray().Select(v => float.Parse(v.GetString()!, CultureInfo.InvariantCulture))];

    private static long[] Longs(JsonElement e) => [.. e.EnumerateArray().Select(v => v.GetInt64())];

    private static void AssertBitIdentical(string what, float[] expected, float[] actual)
    {
        actual.Length.Should().Be(expected.Length, what + " length");
        var bad = Enumerable.Range(0, expected.Length)
            .Where(i => BitConverter.SingleToInt32Bits(expected[i]) != BitConverter.SingleToInt32Bits(actual[i]))
            .Take(5).Select(i => $"[{i}] python={expected[i]:R} csharp={actual[i]:R}").ToList();
        bad.Should().BeEmpty(what + " must be bit-identical");
    }

    [Fact]
    public void The_fixture_covers_synthetic_noise_levels_and_real_cord()
    {
        using var fixture = LoadFixture();
        var names = Cases(fixture).Select(c => c.GetProperty("name").GetString()!).ToList();
        names.Should().Contain(n => n.StartsWith("synth_noise0.3", StringComparison.Ordinal));
        names.Should().Contain(n => n.StartsWith("synth_noise0.6", StringComparison.Ordinal));
        names.Should().Contain(n => n.StartsWith("cord_", StringComparison.Ordinal));
        fixture.RootElement.GetProperty("node_labels").EnumerateArray().Select(l => l.GetString()).Should().Equal(SpatialGraphDecoder.Labels);
    }

    [Fact]
    public void Reading_order_character_ids_morph_features_and_boxes_are_identical_to_python()
    {
        using var fixture = LoadFixture();
        foreach (var c in Cases(fixture))
        {
            var name = c.GetProperty("name").GetString()!;
            var input = SpatialGraphFeatures.Build(Words(c), _ => []);

            input.N.Should().Be(c.GetProperty("n").GetInt32(), name);
            input.Rows.Should().Equal(c.GetProperty("rows").EnumerateArray().Select(r => r.GetInt32()), name + " rows");
            input.CharIds.Should().Equal(Longs(c.GetProperty("char_ids")), name + " char ids");
            AssertBitIdentical(name + " morph", Floats(c.GetProperty("morph")), input.Morph);
            AssertBitIdentical(name + " bboxes", Floats(c.GetProperty("bboxes")), input.Boxes);
        }
    }

    [Fact]
    public void Decoding_the_python_predictions_gives_the_python_fields_and_line_items()
    {
        using var fixture = LoadFixture();
        foreach (var c in Cases(fixture))
        {
            var name = c.GetProperty("name").GetString()!;
            var input = SpatialGraphFeatures.Build(Words(c), _ => []);
            var decoded = SpatialGraphDecoder.Decode(
                input,
                [.. c.GetProperty("node_pred").EnumerateArray().Select(v => v.GetInt32())],
                [.. c.GetProperty("node_conf").EnumerateArray().Select(v => (float)v.GetDouble())],
                [.. c.GetProperty("link_pred").EnumerateArray().Select(v => v.GetInt32())]);
            AssertDecodedEqual(name, c.GetProperty("decoded"), decoded);
        }
    }

    [RequiresSpatialGraphModelFact]
    public void Token_ids_are_identical_to_the_python_tokenizer_for_every_word_of_the_table()
    {
        var tokenizer = BpeTokenizer.Load(Path.Combine(ModelDirectory()!, SpatialGraphModel.TokenizerFile));
        using var fixture = LoadFixture();
        var table = fixture.RootElement.GetProperty("tokenizer").EnumerateArray().ToList();
        table.Count.Should().BeGreaterThan(1000);

        var mismatches = table
            .Select(e => (Text: e[0].GetString()!, Expected: e[1].EnumerateArray().Select(i => i.GetInt32()).ToArray()))
            .Select(e => (e.Text, e.Expected, Actual: tokenizer.Encode(e.Text)))
            .Where(e => !e.Expected.SequenceEqual(e.Actual))
            .Take(10).Select(e => $"'{e.Text}' python=[{string.Join(',', e.Expected)}] csharp=[{string.Join(',', e.Actual)}]").ToList();
        mismatches.Should().BeEmpty();
    }

    [RequiresSpatialGraphModelFact]
    public void Subword_ids_of_every_case_are_identical_to_python()
    {
        var tokenizer = BpeTokenizer.Load(Path.Combine(ModelDirectory()!, SpatialGraphModel.TokenizerFile));
        using var fixture = LoadFixture();
        foreach (var c in Cases(fixture))
        {
            var input = SpatialGraphFeatures.Build(Words(c), tokenizer.Encode);
            input.SubwordIds.Should().Equal(Longs(c.GetProperty("subword_ids")), c.GetProperty("name").GetString());
        }
    }

    [RequiresSpatialGraphModelFact]
    public void Onnx_logits_roles_links_and_decoded_output_match_python_onnxruntime()
    {
        using var model = SpatialGraphModel.Load(ModelDirectory()!);
        using var fixture = LoadFixture();
        model.Temperature.Should().BeApproximately(fixture.RootElement.GetProperty("temperature").GetSingle(), 1e-6f);

        foreach (var c in Cases(fixture))
        {
            var name = c.GetProperty("name").GetString()!;
            var input = SpatialGraphFeatures.Build(Words(c), model.Tokenizer.Encode);
            var output = model.Run(input);

            var expectedNode = c.GetProperty("node_logits").EnumerateArray().Select(v => (float)v.GetDouble()).ToArray();
            output.NodeLogits.Should().HaveCount(expectedNode.Length);
            output.NodeLogits.Zip(expectedNode, (a, b) => Math.Abs(a - b)).Max().Should().BeLessThan(1e-4f, name + " node logits");

            var expectedLinkMax = c.GetProperty("link_row_max").EnumerateArray().Select(v => (float)v.GetDouble()).ToArray();
            var n = input.N;
            var linkMax = Enumerable.Range(0, n).Select(i => Enumerable.Range(0, n).Max(j => output.LinkLogits[i * n + j])).ToArray();
            linkMax.Zip(expectedLinkMax, (a, b) => Math.Abs(a - b)).Max().Should().BeLessThan(1e-4f, name + " link logits");

            var prediction = model.Predict(output);
            prediction.NodePred.Should().Equal(c.GetProperty("node_pred").EnumerateArray().Select(v => v.GetInt32()), name + " roles");
            prediction.LinkPred.Should().Equal(c.GetProperty("link_pred").EnumerateArray().Select(v => v.GetInt32()), name + " links");
            AssertDecodedEqual(name, c.GetProperty("decoded"),
                SpatialGraphDecoder.Decode(input, prediction.NodePred, prediction.NodeConfidence, prediction.LinkPred));
        }
    }

    private static void AssertDecodedEqual(string name, JsonElement expected, DecodedReceipt actual)
    {
        string? Text(string key) => expected.TryGetProperty(key, out var v) && v.ValueKind == JsonValueKind.String ? v.GetString() : null;

        actual.Merchant.Should().Be(Text("merchant"), name + " merchant");
        actual.Date.Should().Be(Text("date"), name + " date");
        actual.Total.Should().Be(Text("total"), name + " total");
        actual.Tax.Should().Be(Text("tax"), name + " tax");
        actual.Subtotal.Should().Be(Text("subtotal"), name + " subtotal");
        actual.Tip.Should().Be(Text("tip"), name + " tip");
        actual.Discount.Should().Be(Text("discount"), name + " discount");
        actual.Delivery.Should().Be(Text("delivery"), name + " delivery");

        var confidence = expected.GetProperty("confidence").EnumerateObject().ToDictionary(p => p.Name, p => p.Value.GetDouble());
        actual.Confidence.Keys.Should().BeEquivalentTo(confidence.Keys, name + " confidence keys");
        foreach (var (key, value) in confidence)
            ((double)actual.Confidence[key]).Should().BeApproximately(value, 1e-4, name + " confidence " + key);

        var items = expected.GetProperty("line_items").EnumerateArray().ToList();
        actual.Items.Should().HaveCount(items.Count, name + " item count");
        for (var i = 0; i < items.Count; i++)
        {
            string? Item(string key) => items[i].GetProperty(key).ValueKind == JsonValueKind.String ? items[i].GetProperty(key).GetString() : null;
            var item = actual.Items[i];
            item.Name.Should().Be(Item("name"), $"{name} item {i} name");
            item.Quantity.Should().Be(Item("qty"), $"{name} item {i} qty");
            item.UnitPrice.Should().Be(Item("unit_price"), $"{name} item {i} unit price");
            item.Price.Should().Be(Item("price"), $"{name} item {i} price");
            item.IsDiscount.Should().Be(Item("kind") == "discount", $"{name} item {i} kind");
            item.RowCount.Should().Be(items[i].GetProperty("n_rows").GetInt32(), $"{name} item {i} rows");
        }
    }
}
