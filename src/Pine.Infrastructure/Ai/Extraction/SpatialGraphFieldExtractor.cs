using Microsoft.Extensions.Logging;
using Pine.Core.Ai;
using Pine.Core.Transactions;
using Pine.Infrastructure.Ai.Extraction.SpatialGraph;

namespace Pine.Infrastructure.Ai.Extraction;

/// <summary>
/// Receipt field extractor driven by Pine-SpatialGraphFormer (clean-room, INT8 ONNX, CPU): a 2D-aware token
/// transformer that labels every OCR word with one of 17 roles and points each item word at its item's anchor word, so
/// one-row and two-row line items group the same way. The words go through <see cref="SpatialGraphFeatures"/> (exact
/// port of the Python training features), the model, <see cref="SpatialGraphDecoder"/> (port of <c>decode_doc</c>), then
/// <see cref="MlExtractionGuard"/> and <see cref="MlResultReconciler"/> so it can never invent money.
/// </summary>
/// <remarks>
/// <para>
/// FALLBACK IS THE HEURISTIC, ALWAYS. When the model files are missing, unreadable or built for another role list, or
/// inference throws, this returns exactly what the heuristic extractor returns; it never throws to the scan. The
/// heuristic also supplies the currency and any field the model did not find, and its line items win when only they
/// close the books against the total.
/// </para>
/// <para>
/// One <see cref="SpatialGraphModel"/> (one <c>InferenceSession</c>) is loaded lazily on the first scan and shared by
/// all callers; the session is thread safe.
/// </para>
/// </remarks>
public sealed partial class SpatialGraphFieldExtractor : INlpFieldExtractor, IDisposable
{
    private readonly SpatialGraphOptions _options;
    private readonly INlpFieldExtractor _heuristic;
    private readonly ILogger? _logger;
    private readonly Lazy<SpatialGraphModel?> _model;
    private bool _disposed;

    /// <summary>Creates the extractor. Nothing is loaded until the first <see cref="ExtractFields"/>.</summary>
    /// <param name="options">Where the model lives.</param>
    /// <param name="heuristic">The extractor used as fallback and for the currency.</param>
    /// <param name="logger">Optional logger; only load failures and inference failures are logged.</param>
    public SpatialGraphFieldExtractor(SpatialGraphOptions options, INlpFieldExtractor heuristic, ILogger<SpatialGraphFieldExtractor>? logger = null)
    {
        ArgumentNullException.ThrowIfNull(options);
        ArgumentNullException.ThrowIfNull(heuristic);
        _options = options;
        _heuristic = heuristic;
        _logger = logger;
        _model = new Lazy<SpatialGraphModel?>(Load, LazyThreadSafetyMode.ExecutionAndPublication);
    }

    /// <summary>True when the model loaded and matches this build.</summary>
    public bool IsAvailable => _model.Value is not null;

    [LoggerMessage(Level = LogLevel.Warning, Message = "SpatialGraph extractor unavailable, using the heuristic: {Reason}")]
    private static partial void LogUnavailable(ILogger logger, string reason);

    [LoggerMessage(Level = LogLevel.Warning, Message = "SpatialGraph inference failed, using the heuristic")]
    private static partial void LogInferenceFailed(ILogger logger, Exception exception);

    private SpatialGraphModel? Load()
    {
        try
        {
            return SpatialGraphModel.Load(_options.ResolvedDirectory);
        }
        catch (Exception ex)
        {
            // Any failure (including the ONNX runtime's own exception types) means "use the heuristic"; it must be visible on a device.
            ScanDiagnostics.Report($"spatial unavailable dir={_options.ResolvedDirectory} {ex.GetType().Name}: {ex.Message}");
            if (_logger is not null)
                LogUnavailable(_logger, ex.Message);
            return null;
        }
    }

    /// <inheritdoc />
    public ReceiptExtractionResult ExtractFields(IReadOnlyList<OcrWord> ocrWords)
    {
        var heuristic = _heuristic.ExtractFields(ocrWords);
        if (ocrWords is null || ocrWords.Count == 0 || _disposed)
            return heuristic;

        try
        {
            if (_model.Value is not { } model)
                return heuristic;
            var result = Overlay(heuristic, ocrWords, model);
            ScanDiagnostics.Report(
                $"spatial ok words={ocrWords.Count} items_ml={(result.LineItems?.Count ?? 0)} items_heuristic={(heuristic.LineItems?.Count ?? 0)} "
                + $"total_found={result.TotalAmount is not null}");
            return result;
        }
        catch (Exception ex)
        {
            ScanDiagnostics.Report($"spatial failed {ex.GetType().Name}: {ex.Message}");
            if (_logger is not null)
                LogInferenceFailed(_logger, ex);
            return heuristic;
        }
    }

    /// <summary>The words as model inputs; exposed for the parity tests.</summary>
    internal SpatialGraphInput Featurize(IReadOnlyList<OcrWord> words) =>
        SpatialGraphFeatures.Build(words, Model.Tokenizer.Encode);

    /// <summary>The loaded model; exposed for the parity tests.</summary>
    internal SpatialGraphModel Model => _model.Value ?? throw new InvalidOperationException("SpatialGraph model is not available.");

    private static ReceiptExtractionResult Overlay(ReceiptExtractionResult heuristic, IReadOnlyList<OcrWord> words, SpatialGraphModel model)
    {
        var input = SpatialGraphFeatures.Build(words, model.Tokenizer.Encode);
        var prediction = model.Predict(model.Run(input));
        var decoded = SpatialGraphDecoder.Decode(input, prediction.NodePred, prediction.NodeConfidence, prediction.LinkPred);

        if (ScanDiagnostics.VerboseContent)
        {
            // Developer-only (off by default): every word with its predicted role, in chunks that fit one logcat entry.
            var dump = string.Join(" ; ", input.Texts.Select((t, i) => $"{t}|{SpatialGraphDecoder.Labels[prediction.NodePred[i]]}"));
            for (var at = 0; at < dump.Length; at += 800)
                ScanDiagnostics.Report("spatial words " + new string(dump.AsSpan(at, Math.Min(800, dump.Length - at))));
        }

        ScanDiagnostics.Report($"spatial decoded items={decoded.Items.Count}");

        var lineTexts = input.Texts.Select((t, i) => (Text: t, Row: input.Rows[i]))
            .GroupBy(x => x.Row).Select(g => string.Join(' ', g.Select(x => x.Text))).ToList();
        var separator = ReceiptNumberParser.Infer(lineTexts);

        decimal? Amount(string? text) => ReceiptNumberParser.TryParseAmount(text, separator, out var v) ? v : null;
        float Score(string key) => decoded.Confidence.TryGetValue(key, out var s) ? s : 0f;
        FieldConfidence Conf(string key) => decoded.Confidence.ContainsKey(key) ? FieldConfidence.FromWordScores([Score(key)]) : FieldConfidence.NotFound;

        var total = Amount(decoded.Total);
        var tax = Amount(decoded.Tax);
        var date = decoded.Date is { } dateText
            ? ReceiptDateParser.Parse(dateText, dayFirst: ReceiptDateParser.InferDayFirst(lineTexts))
            : null;

        var items = new List<ReceiptLineItem>();
        var itemScores = new List<float>();
        foreach (var d in decoded.Items)
        {
            if (!ReceiptNumberParser.TryParse(d.Price, separator, out var price))
                continue;
            var quantity = d.Quantity is not null && ReceiptNumberParser.TryParseToken(d.Quantity, separator, out var q) && q > 0m ? q : 1m;
            var unit = d.UnitPrice is not null && ReceiptNumberParser.TryParse(d.UnitPrice, separator, out var u) ? u : price / quantity;
            // Ecuador-style columns CANT | PVP UNI | DSCTO | TOTAL: the model can pick the all-zero DSCTO column as the item total.
            // A zero total next to a real quantity x unit price is that mistake; the line is worth quantity x unit.
            if (!d.IsDiscount && price == 0m && quantity * unit > 0m)
                price = Math.Round(quantity * unit, 2, MidpointRounding.AwayFromZero);
            items.Add(d.IsDiscount
                ? new ReceiptLineItem(d.Name ?? "Discount", 1m, -Math.Abs(price), -Math.Abs(price), LineItemKind.Discount)
                : new ReceiptLineItem(d.Name ?? string.Empty, quantity, unit, price, LineItemKind.Product));
            itemScores.Add(d.Confidence);
        }

        // Tip, delivery and the whole-bill discount are adjustment lines, as the heuristic reports them (TD-19).
        if (ReceiptNumberParser.TryParseAmount(decoded.Tip, separator, out var tip))
            items.Add(new ReceiptLineItem("Tip", 1m, tip, tip, LineItemKind.Tip));
        if (ReceiptNumberParser.TryParseAmount(decoded.Delivery, separator, out var delivery))
            items.Add(new ReceiptLineItem("Delivery", 1m, delivery, delivery, LineItemKind.Delivery));
        if (ReceiptNumberParser.TryParse(decoded.Discount, separator, out var discount) && discount != 0m)
            items.Add(new ReceiptLineItem("Discount", 1m, -Math.Abs(discount), -Math.Abs(discount), LineItemKind.Discount));

        var ml = new ReceiptExtractionResult(
            decoded.Merchant ?? heuristic.Merchant,
            total,
            heuristic.CurrencyCode,
            date?.Value ?? heuristic.Date,
            new ReceiptConfidence(
                decoded.Merchant is null ? heuristic.Confidence.Merchant : Conf("MERCHANT"),
                Conf("TOTAL"),
                date is null ? heuristic.Confidence.Date : Conf("DATE"),
                itemScores.Select(s => FieldConfidence.FromWordScores([s])).ToList()),
            items,
            date?.IsAmbiguous ?? heuristic.DateIsAmbiguous,
            date?.Alternative ?? heuristic.AlternativeDate,
            tax,
            false,
            null,
            heuristic.OcrWords,
            heuristic.OcrImageWidth,
            heuristic.OcrImageHeight,
            heuristic.OcrAlignedImageBytes);

        var guarded = MlExtractionGuard.Apply(ml, heuristic, words);
        if (guarded.TotalAmount != ml.TotalAmount)
            guarded = guarded with { Confidence = guarded.Confidence with { Total = heuristic.Confidence.Total } };
        return MlResultReconciler.Reconcile(guarded, heuristic);
    }

    /// <inheritdoc />
    public void Dispose()
    {
        if (_disposed)
            return;
        _disposed = true;
        if (_model.IsValueCreated)
            _model.Value?.Dispose();
    }
}
