using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Threading;
using System.Threading.Tasks;
using FluentAssertions;
using Microsoft.Extensions.DependencyInjection;
using NSubstitute;
using Pine.Core.Ai;
using Pine.Infrastructure.Ai;
using Pine.Infrastructure.Ai.Categorisation;
using Pine.Infrastructure.Ai.Extraction;
using Pine.Infrastructure.DependencyInjection;
using Xunit;
using Xunit.Abstractions;
using static Pine.Tests.Unit.Ai.Extraction.SpatialGraphTestAssets;

namespace Pine.Tests.Unit.Ai.Extraction;

/// <summary>
/// The extractor never throws to the scan and always falls back to the heuristic result; with the real (uncommitted) model it
/// reads the fixture receipts. Tests that need the bundle are skipped, and reported as skipped, when it is absent.
/// </summary>
public class SpatialGraphFieldExtractorTests(ITestOutputHelper output)
{
    private sealed class FixedExtractor(ReceiptExtractionResult result) : INlpFieldExtractor
    {
        public ReceiptExtractionResult ExtractFields(IReadOnlyList<OcrWord> ocrWords) => result;
    }

    private static readonly ReceiptExtractionResult Heuristic = new("Shop", 29.12m, "USD", null, ReceiptConfidence.None);

    private static List<OcrWord> SomeWords()
    {
        using var fixture = LoadFixture();
        return Words(Cases(fixture).First());
    }

    private static string NewEmptyDirectory()
    {
        var dir = Path.Combine(Path.GetTempPath(), "pine-spatialgraph-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(dir);
        return dir;
    }

    [Fact]
    public void A_missing_model_returns_the_heuristic_result_untouched()
    {
        using var extractor = new SpatialGraphFieldExtractor(
            new SpatialGraphOptions { ModelDirectory = Path.Combine(Path.GetTempPath(), "pine-spatialgraph-missing-" + Guid.NewGuid().ToString("N")) },
            new FixedExtractor(Heuristic));

        extractor.IsAvailable.Should().BeFalse();
        extractor.ExtractFields(SomeWords()).Should().BeSameAs(Heuristic);
    }

    [Fact]
    public void Corrupt_model_files_never_throw_and_return_the_heuristic_result()
    {
        var dir = NewEmptyDirectory();
        try
        {
            File.WriteAllText(Path.Combine(dir, "model_int8.onnx"), "not an onnx model");
            File.WriteAllText(Path.Combine(dir, "tokenizer.json"), "{ not json");
            using var extractor = new SpatialGraphFieldExtractor(new SpatialGraphOptions { ModelDirectory = dir }, new FixedExtractor(Heuristic));

            extractor.IsAvailable.Should().BeFalse();
            extractor.ExtractFields(SomeWords()).Should().BeSameAs(Heuristic);
        }
        finally
        {
            Directory.Delete(dir, true);
        }
    }

    [Fact]
    public void A_role_list_from_another_build_is_refused()
    {
        var dir = NewEmptyDirectory();
        try
        {
            File.WriteAllText(Path.Combine(dir, "model_int8.onnx"), "x");
            File.WriteAllText(Path.Combine(dir, "tokenizer.json"), "{}");
            File.WriteAllText(Path.Combine(dir, "labels.json"), "[\"O\",\"OTHER\"]");
            using var extractor = new SpatialGraphFieldExtractor(new SpatialGraphOptions { ModelDirectory = dir }, new FixedExtractor(Heuristic));

            extractor.IsAvailable.Should().BeFalse();
            extractor.ExtractFields(SomeWords()).Should().BeSameAs(Heuristic);
        }
        finally
        {
            Directory.Delete(dir, true);
        }
    }

    [Fact]
    public void A_zero_DSCTO_column_never_becomes_the_item_total()
    {
        // Ecuador pharmacy ticket: CANT | PVP UNI | DSCTO | TOTAL, item name above its numbers.
        var words = new List<OcrWord>();
        void Add(string text, float x, float y, float w) => words.Add(new OcrWord
        {
            Text = text, Confidence = 0.95f, BoundingBox = new BoundingBox { X = x, Y = y, Width = w, Height = 20 },
        });
        Add("FARMACIAS", 150, 10, 200);
        Add("CANT", 20, 100, 60); Add("PVP UNI", 150, 100, 90); Add("DSCTO", 280, 100, 80); Add("TOTAL", 400, 100, 80);
        var y = 140f;
        foreach (var (name, qty, unit, total) in new[] { ("DOLORGESIC CAP 600MG", "12", "0.4400", "5.2800"), ("UMBRAL TAB REC 1G", "10", "0.5082", "5.0820"), ("SINGRIPAL TAB CAP", "6", "0.2000", "1.2000") })
        {
            Add(name, 20, y, 300);
            Add(qty, 20, y + 30, 40); Add(unit, 150, y + 30, 90); Add("0.0000", 280, y + 30, 80); Add(total, 400, y + 30, 80);
            y += 70;
        }

        Add("TOTAL USD", 20, y + 20, 120); Add("11.5820", 400, y + 20, 100);
        using var extractor = new SpatialGraphFieldExtractor(new SpatialGraphOptions { ModelDirectory = ModelDirectory() }, new FixedExtractor(Heuristic));

        var items = extractor.ExtractFields(words).LineItems ?? [];

        items.Where(i => i.Kind == Pine.Core.Transactions.LineItemKind.Product).Should().OnlyContain(i => i.TotalPrice > 0m);
    }

    [Fact]
    public void An_empty_page_returns_the_heuristic_result()
    {
        using var extractor = new SpatialGraphFieldExtractor(new SpatialGraphOptions { ModelDirectory = ModelDirectory() }, new FixedExtractor(Heuristic));

        extractor.ExtractFields([]).Should().BeSameAs(Heuristic);
    }

    [Fact]
    public void The_extractor_is_registered_only_when_the_model_file_is_present_and_enabled()
    {
        static bool Registered(Action<PineInfrastructureOptions> configure)
        {
            var services = new ServiceCollection();
            services.AddPineInfrastructure(configure);
            return services.Any(d => d.ServiceType == typeof(INlpFieldExtractor));
        }

        var empty = NewEmptyDirectory();
        try
        {
            Registered(o => o.SpatialGraph.ModelDirectory = empty).Should().BeFalse("no model file, nothing changes");
            if (ModelDirectory() is { } bundle)
            {
                Registered(o => o.SpatialGraph.ModelDirectory = bundle).Should().BeTrue();
                Registered(o => { o.SpatialGraph.ModelDirectory = bundle; o.SpatialGraph.Enabled = false; }).Should().BeFalse();
            }
        }
        finally
        {
            Directory.Delete(empty, true);
        }
    }

    [Fact]
    public async Task The_provider_runs_the_registered_extractor_instead_of_a_hard_wired_heuristic()
    {
        var words = new List<OcrWord>
        {
            new() { Text = "SUPER MARKET", Confidence = 0.9f, BoundingBox = new BoundingBox { X = 10, Y = 10, Width = 160, Height = 24 } },
        };
        var ocr = Substitute.For<IOcrEngine>();
        ocr.ExtractTextAsync(Arg.Any<Stream>(), Arg.Any<CancellationToken>()).Returns(Task.FromResult<IReadOnlyList<OcrWord>>(words));
        var extractor = Substitute.For<INlpFieldExtractor>();
        extractor.ExtractFields(Arg.Any<IReadOnlyList<OcrWord>>()).Returns(new ReceiptExtractionResult("From the model", 5m, "USD", null, ReceiptConfidence.None));
        using var provider = new DefaultLocalAiProvider(Substitute.For<IMlNetCategorizer>(), ocrEngine: ocr, fieldExtractor: extractor);
        var image = Path.Combine(Pine.Tests.Unit.Ai.Ocr.OcrTestAssets.FixtureDirectory(), "onnx_ocr_receipt_synthetic.png");
        await using var stream = File.OpenRead(image);

        var result = await provider.ExtractReceiptDataAsync(stream);

        extractor.Received(1).ExtractFields(Arg.Any<IReadOnlyList<OcrWord>>());
        result.Merchant.Should().Be("From the model");
        result.TotalAmount.Should().Be(5m);
    }

    [RequiresSpatialGraphModelFact]
    public void The_real_model_reads_every_fixture_receipt_and_reports_its_fields()
    {
        var heuristicExtractor = new HeuristicFieldExtractor();
        using var extractor = new SpatialGraphFieldExtractor(new SpatialGraphOptions { ModelDirectory = ModelDirectory() }, heuristicExtractor);
        extractor.IsAvailable.Should().BeTrue();
        using var fixture = LoadFixture();

        foreach (var c in Cases(fixture))
        {
            var name = c.GetProperty("name").GetString()!;
            var words = Words(c);
            var ml = extractor.ExtractFields(words);
            var heuristic = heuristicExtractor.ExtractFields(words);
            output.WriteLine($"{name}: words={words.Count} merchant='{ml.Merchant}' (heuristic '{heuristic.Merchant}') total={ml.TotalAmount} (heuristic {heuristic.TotalAmount}) "
                + $"tax={ml.TaxAmount} date={ml.Date:yyyy-MM-dd} items={ml.LineItems?.Count} (heuristic {heuristic.LineItems?.Count}) taxIncluded={ml.TaxIncluded}");
            foreach (var item in ml.LineItems ?? [])
                output.WriteLine($"    {item.Kind} '{item.Description}' qty={item.Quantity} unit={item.UnitPrice} total={item.TotalPrice}");

            ml.TotalAmount.Should().NotBeNull(name);
            // Only the model's own reading of the merchant, the date and the headline amounts can differ from the heuristic's.
            var decoded = c.GetProperty("decoded");
            if (decoded.TryGetProperty("merchant", out var merchant))
                ml.Merchant.Should().Be(merchant.GetString(), name);
        }
    }

    [RequiresSpatialGraphModelFact]
    public void CPU_latency_of_a_150_word_receipt_on_this_machine()
    {
        using var extractor = new SpatialGraphFieldExtractor(new SpatialGraphOptions { ModelDirectory = ModelDirectory() }, new FixedExtractor(Heuristic));
        extractor.IsAvailable.Should().BeTrue();
        using var fixture = LoadFixture();
        var seed = Words(Cases(fixture).First(c => c.GetProperty("name").GetString()!.StartsWith("synth", StringComparison.Ordinal)));
        var words = new List<OcrWord>();
        for (var page = 0; words.Count < 150; page++)
        {
            foreach (var w in seed.Take(150 - words.Count))
            {
                var box = w.BoundingBox;
                box.Y += page * 600;
                words.Add(w with { BoundingBox = box });
            }
        }

        words.Should().HaveCount(150);
        for (var i = 0; i < 5; i++)
            extractor.ExtractFields(words); // warm-up

        var total = new double[100];
        var model = new double[100];
        for (var i = 0; i < 100; i++)
        {
            var clock = Stopwatch.StartNew();
            extractor.ExtractFields(words);
            total[i] = clock.Elapsed.TotalMilliseconds;
            var input = extractor.Featurize(words);
            clock.Restart();
            extractor.Model.Run(input);
            model[i] = clock.Elapsed.TotalMilliseconds;
        }

        static string Stats(double[] ms) => $"median {ms.OrderBy(x => x).ElementAt(ms.Length / 2):F1} ms, P95 {ms.OrderBy(x => x).ElementAt((int)(ms.Length * 0.95) - 1):F1} ms";
        output.WriteLine($"150 words, 100 runs, {Environment.ProcessorCount} logical CPUs, desktop (not Android):");
        output.WriteLine($"  ONNX run only:                 {Stats(model)}");
        output.WriteLine($"  features+ONNX+decode+reconcile: {Stats(total)}");
        total.Max().Should().BeLessThan(10_000, "a scan must never wait seconds for the extractor");
    }
}
