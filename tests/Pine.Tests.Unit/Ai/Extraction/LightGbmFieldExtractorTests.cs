using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Text.Json;
using FluentAssertions;
using Microsoft.Extensions.DependencyInjection;
using Pine.Core.Ai;
using Pine.Infrastructure.Ai.Extraction;
using Pine.Infrastructure.DependencyInjection;
using Xunit;

namespace Pine.Tests.Unit.Ai.Extraction;

/// <summary>
/// The model in Fixtures/lgbm_tiny is a 3-round, 4-leaf LightGBM trained for this test (see gen_tiny_model_fixture.py);
/// it proves the ONNX output-tensor mapping and the fallback behaviour, NOT extraction quality.
/// </summary>
public class LightGbmFieldExtractorTests
{
    private static readonly string Fixtures = Path.Combine(AppContext.BaseDirectory, "Ai", "Extraction", "Fixtures");
    private static readonly string TinyDir = Path.Combine(Fixtures, "lgbm_tiny");

    private sealed class FixedExtractor(ReceiptExtractionResult result) : INlpFieldExtractor
    {
        public ReceiptExtractionResult ExtractFields(IReadOnlyList<OcrWord> ocrWords) => result;
    }

    private static readonly ReceiptExtractionResult Heuristic =
        new("Shop", 29.12m, "USD", null, ReceiptConfidence.None);

    private static List<OcrWord> CaseWords(string name)
    {
        using var doc = JsonDocument.Parse(File.ReadAllText(Path.Combine(Fixtures, "line_feature_parity.json")));
        var c = doc.RootElement.GetProperty("cases").EnumerateArray().Single(x => x.GetProperty("name").GetString() == name);
        return c.GetProperty("words").EnumerateArray().Select(w => new OcrWord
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
        }).ToList();
    }

    [Fact]
    public void Token_probabilities_from_the_onnx_model_match_python_onnxruntime()
    {
        using var expected = JsonDocument.Parse(File.ReadAllText(Path.Combine(TinyDir, "expected.json")));
        using var extractor = new LightGbmFieldExtractor(new LightGbmOptions { ModelDirectory = TinyDir }, new FixedExtractor(Heuristic));
        extractor.IsAvailable.Should().BeTrue();

        foreach (var c in expected.RootElement.GetProperty("cases").EnumerateArray())
        {
            var name = c.GetProperty("name").GetString()!;
            var actual = extractor.ScoreTokens(LineFeatureExtractor.TokenFeatures(CaseWords(name)));
            var rows = c.GetProperty("token_probs").EnumerateArray().ToList();
            actual.Length.Should().Be(rows.Count, name);
            for (var r = 0; r < rows.Count; r++)
            {
                var exp = rows[r].EnumerateArray().Select(e => (float)e.GetDouble()).ToArray();
                actual[r].Should().HaveCount(exp.Length);
                for (var k = 0; k < exp.Length; k++)
                {
                    // 1e-5, not bit equality: Python ran onnxruntime 1.32, this runs 1.29.0; the tree sums are float32
                    // and may differ in the last ulps. A wrong class order or output column would be off by ~1e-1.
                    actual[r][k].Should().BeApproximately(exp[k], 1e-5f, $"{name} row {r} class {k}");
                }
            }
        }
    }

    [Fact]
    public void Extraction_with_the_tiny_model_returns_a_guarded_result_without_throwing()
    {
        using var extractor = new LightGbmFieldExtractor(new LightGbmOptions { ModelDirectory = TinyDir }, new FixedExtractor(Heuristic));

        var result = extractor.ExtractFields(CaseWords("tilted_two_row_item"));

        result.Should().NotBeNull();
        // The guard guarantees any total it reports is printed on the receipt (or the heuristic's).
        var printed = new[] { 12.50m, 14.37m, Heuristic.TotalAmount!.Value };
        result.TotalAmount.Should().NotBeNull();
        printed.Should().Contain(result.TotalAmount!.Value);
    }

    [Fact]
    public void Missing_model_files_return_the_heuristic_result_untouched()
    {
        var dir = Path.Combine(Path.GetTempPath(), "pine-lgbm-missing-" + Guid.NewGuid().ToString("N"));
        using var extractor = new LightGbmFieldExtractor(new LightGbmOptions { ModelDirectory = dir }, new FixedExtractor(Heuristic));

        extractor.IsAvailable.Should().BeFalse();
        extractor.ExtractFields(CaseWords("tilted_two_row_item")).Should().BeSameAs(Heuristic);
    }

    [Fact]
    public void A_model_built_for_another_feature_schema_is_refused()
    {
        var dir = Path.Combine(Path.GetTempPath(), "pine-lgbm-schema-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(dir);
        try
        {
            File.Copy(Path.Combine(TinyDir, "role_classifier.onnx"), Path.Combine(dir, "role_classifier.onnx"));
            File.WriteAllText(
                Path.Combine(dir, "lgbm_meta.json"),
                File.ReadAllText(Path.Combine(TinyDir, "lgbm_meta.json")).Replace(LineFeatureExtractor.Schema, "pine-lgbm-features-v0", StringComparison.Ordinal));
            using var extractor = new LightGbmFieldExtractor(new LightGbmOptions { ModelDirectory = dir }, new FixedExtractor(Heuristic));

            extractor.IsAvailable.Should().BeFalse();
            extractor.ExtractFields(CaseWords("tilted_two_row_item")).Should().BeSameAs(Heuristic);
        }
        finally
        {
            Directory.Delete(dir, true);
        }
    }

    [Fact]
    public void An_empty_page_returns_the_heuristic_result()
    {
        using var extractor = new LightGbmFieldExtractor(new LightGbmOptions { ModelDirectory = TinyDir }, new FixedExtractor(Heuristic));

        extractor.ExtractFields([]).Should().BeSameAs(Heuristic);
    }

    [Fact]
    public void The_extractor_is_registered_only_when_a_model_directory_is_configured()
    {
        static bool Registered(Action<PineInfrastructureOptions> configure)
        {
            var services = new ServiceCollection();
            services.AddPineInfrastructure(configure);
            return services.Any(d => d.ServiceType == typeof(INlpFieldExtractor));
        }

        Registered(o => o.SpatialGraph.Enabled = false).Should().BeFalse("with no model path nothing changes");
        Registered(o => { o.LightGbm.ModelDirectory = TinyDir; o.SpatialGraph.Enabled = false; }).Should().BeTrue();
        Registered(o => { o.LightGbm.ModelDirectory = TinyDir; o.LightGbm.Enabled = false; o.SpatialGraph.Enabled = false; }).Should().BeFalse();
    }
}
