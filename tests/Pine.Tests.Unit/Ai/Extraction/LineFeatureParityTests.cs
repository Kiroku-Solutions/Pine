using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Text.Json;
using FluentAssertions;
using Pine.Core.Ai;
using Pine.Infrastructure.Ai.Extraction;
using Xunit;

namespace Pine.Tests.Unit.Ai.Extraction;

/// <summary>
/// The C# feature extractor must produce, bit for bit, the float32 vectors research/phase1/features.py produced for the
/// same words (fixture written by gen_parity_fixtures.py). Bit equality is required, not a 1e-6 tolerance: both sides
/// use only IEEE double + - * / and one final float32 cast, so any difference is a real logic divergence that would
/// feed the model different inputs than it was trained on.
/// </summary>
public class LineFeatureParityTests
{
    private static readonly string FixturePath =
        Path.Combine(AppContext.BaseDirectory, "Ai", "Extraction", "Fixtures", "line_feature_parity.json");

    private static JsonDocument Load() => JsonDocument.Parse(File.ReadAllText(FixturePath));

    public static TheoryData<string> CaseNames()
    {
        using var doc = Load();
        var data = new TheoryData<string>();
        foreach (var c in doc.RootElement.GetProperty("cases").EnumerateArray())
            data.Add(c.GetProperty("name").GetString()!);
        return data;
    }

    private static OcrWord ToWord(JsonElement w) => new()
    {
        Text = w.GetProperty("text").GetString()!,
        Confidence = 0.9f,
        BoundingBox = new BoundingBox
        {
            X = w.GetProperty("x").GetSingle(),
            Y = w.GetProperty("y").GetSingle(),
            Width = w.GetProperty("w").GetSingle(),
            Height = w.GetProperty("h").GetSingle(),
        },
    };

    [Fact]
    public void The_schema_and_vector_sizes_match_the_python_side()
    {
        using var doc = Load();
        doc.RootElement.GetProperty("schema").GetString().Should().Be(LineFeatureExtractor.Schema);
        doc.RootElement.GetProperty("token_count").GetInt32().Should().Be(LineFeatureExtractor.TokenFeatureCount);
        doc.RootElement.GetProperty("pair_count").GetInt32().Should().Be(LineFeatureExtractor.PairFeatureCount);
    }

    [Theory]
    [MemberData(nameof(CaseNames))]
    public void Token_pair_and_layout_output_is_bit_identical_to_python(string name)
    {
        using var doc = Load();
        var c = doc.RootElement.GetProperty("cases").EnumerateArray().Single(x => x.GetProperty("name").GetString() == name);
        var words = c.GetProperty("words").EnumerateArray().Select(ToWord).ToList();

        AssertBitIdentical(name + " token", c.GetProperty("token"), LineFeatureExtractor.TokenFeatures(words));
        AssertBitIdentical(name + " pair", c.GetProperty("pair"), LineFeatureExtractor.PairFeatures(words));

        var layout = c.GetProperty("layout").EnumerateArray().Select(r => r.EnumerateArray().Select(i => i.GetInt32()).ToArray()).ToList();
        LineFeatureExtractor.LineLayout(words).Should().HaveCount(layout.Count);
        for (var i = 0; i < layout.Count; i++)
            LineFeatureExtractor.LineLayout(words)[i].Should().Equal(layout[i], $"line {i} of {name}");
    }

    private static void AssertBitIdentical(string what, JsonElement expected, float[][] actual)
    {
        var rows = expected.EnumerateArray().ToList();
        actual.Length.Should().Be(rows.Count, what + " row count");
        var mismatches = new List<string>();
        for (var r = 0; r < rows.Count; r++)
        {
            var exp = rows[r].EnumerateArray().Select(e => float.Parse(e.GetRawText(), CultureInfo.InvariantCulture)).ToArray();
            actual[r].Length.Should().Be(exp.Length, $"{what} row {r} width");
            for (var k = 0; k < exp.Length; k++)
            {
                if (BitConverter.SingleToInt32Bits(exp[k]) != BitConverter.SingleToInt32Bits(actual[r][k]))
                    mismatches.Add($"row {r} col {k}: python {exp[k]:R} vs C# {actual[r][k]:R}");
            }
        }

        mismatches.Should().BeEmpty(what + " must be bit-identical");
    }
}
