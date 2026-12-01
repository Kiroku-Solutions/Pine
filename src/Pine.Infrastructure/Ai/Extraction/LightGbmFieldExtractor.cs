using System.Globalization;
using System.Text.Json;
using Microsoft.Extensions.Logging;
using Microsoft.ML.OnnxRuntime;
using Microsoft.ML.OnnxRuntime.Tensors;
using Pine.Core.Ai;
using Pine.Core.Transactions;

namespace Pine.Infrastructure.Ai.Extraction;

/// <summary>
/// Receipt field extractor driven by two small LightGBM models exported to ONNX (<c>TreeEnsembleClassifier</c>, CPU):
/// a role classifier that labels every OCR word (merchant, date, total, tax, item name/qty/price/total, other) and a
/// pair linker that joins the name row and the amount row of two-row items. It reads the words through
/// <see cref="LineFeatureExtractor"/> (bit-identical to the Python training features), then passes the result through
/// <see cref="MlExtractionGuard"/> and <see cref="ReceiptAccountingReconciler"/> so it can never invent money.
/// </summary>
/// <remarks>
/// <para>
/// FALLBACK IS THE HEURISTIC, ALWAYS. When the model files are missing, unreadable, built for another feature schema
/// or role list, or inference throws, this returns exactly what the heuristic extractor returns. It is also what
/// supplies the currency, and any field the models did not find.
/// </para>
/// <para>
/// MODEL CONTRACT. <c>role_classifier.onnx</c>: input <c>features</c> float [N,<see cref="LineFeatureExtractor.TokenFeatureCount"/>],
/// output <c>probabilities</c> float [N,9] in the order of <c>Roles</c>. <c>pair_linker.onnx</c> (optional): input
/// [M,<see cref="LineFeatureExtractor.PairFeatureCount"/>], output [M,2] where column 1 is P(same item).
/// <c>lgbm_meta.json</c> carries the schema string and the probability thresholds the model was validated with.
/// </para>
/// </remarks>
public sealed partial class LightGbmFieldExtractor : INlpFieldExtractor, IDisposable
{
    private const string RoleFile = "role_classifier.onnx";
    private const string PairFile = "pair_linker.onnx";
    private const string MetaFile = "lgbm_meta.json";

    private static readonly string[] Roles =
        ["O", "MERCHANT", "DATE", "TOTAL", "TAX", "ITEM_NAME", "ITEM_QTY", "ITEM_PRICE", "ITEM_TOTAL"];

    private const int RMerchant = 1, RDate = 2, RTotal = 3, RTax = 4, RItemName = 5, RItemQty = 6, RItemPrice = 7, RItemTotal = 8;

    private sealed record Thresholds(float Total, float Tax, float Field, float Pair);

    private sealed record Models(InferenceSession Role, InferenceSession? Pair, string Input, Thresholds Limits) : IDisposable
    {
        public void Dispose()
        {
            Role.Dispose();
            Pair?.Dispose();
        }
    }

    private readonly LightGbmOptions _options;
    private readonly INlpFieldExtractor _heuristic;
    private readonly ILogger? _logger;
    private readonly Lazy<Models?> _models;
    private bool _disposed;

    /// <summary>Creates the extractor. Nothing is loaded until the first <see cref="ExtractFields"/>.</summary>
    /// <param name="options">Where the models live.</param>
    /// <param name="heuristic">The extractor used as fallback and for the currency.</param>
    /// <param name="logger">Optional logger; only load failures and inference failures are logged.</param>
    public LightGbmFieldExtractor(LightGbmOptions options, INlpFieldExtractor heuristic, ILogger<LightGbmFieldExtractor>? logger = null)
    {
        ArgumentNullException.ThrowIfNull(options);
        ArgumentNullException.ThrowIfNull(heuristic);
        _options = options;
        _heuristic = heuristic;
        _logger = logger;
        _models = new Lazy<Models?>(Load, LazyThreadSafetyMode.ExecutionAndPublication);
    }

    /// <summary>True when the models loaded and match this build's feature schema.</summary>
    public bool IsAvailable => _models.Value is not null;

    [LoggerMessage(Level = LogLevel.Warning, Message = "LightGBM extractor unavailable, using the heuristic: {Reason}")]
    private static partial void LogUnavailable(ILogger logger, string reason);

    [LoggerMessage(Level = LogLevel.Warning, Message = "LightGBM inference failed, using the heuristic")]
    private static partial void LogInferenceFailed(ILogger logger, Exception exception);

    private Models? Load()
    {
        InferenceSession? role = null;
        InferenceSession? pair = null;
        try
        {
            var dir = _options.ModelDirectory;
            if (string.IsNullOrWhiteSpace(dir))
                return Unavailable("no model directory configured");
            var rolePath = Path.Combine(dir, RoleFile);
            var metaPath = Path.Combine(dir, MetaFile);
            if (!File.Exists(rolePath) || !File.Exists(metaPath))
                return Unavailable($"{RoleFile} or {MetaFile} not found in {dir}");

            using var meta = JsonDocument.Parse(File.ReadAllText(metaPath));
            var root = meta.RootElement;
            if (root.GetProperty("schema").GetString() != LineFeatureExtractor.Schema)
                return Unavailable("feature schema mismatch");
            if (root.GetProperty("token_features").GetInt32() != LineFeatureExtractor.TokenFeatureCount
                || !root.GetProperty("roles").EnumerateArray().Select(r => r.GetString()).SequenceEqual(Roles))
                return Unavailable("feature count or role list mismatch");
            var t = root.GetProperty("thresholds");
            var limits = new Thresholds(
                t.GetProperty("total_min_prob").GetSingle(), t.GetProperty("tax_min_prob").GetSingle(),
                t.GetProperty("field_min_prob").GetSingle(), t.GetProperty("pair_min_prob").GetSingle());
            var input = root.GetProperty("input_name").GetString() ?? "features";

            using var options = new SessionOptions { LogSeverityLevel = OrtLoggingLevel.ORT_LOGGING_LEVEL_ERROR };
            role = new InferenceSession(rolePath, options);
            var pairPath = Path.Combine(dir, PairFile);
            if (File.Exists(pairPath))
                pair = new InferenceSession(pairPath, options);
            return new Models(role, pair, input, limits);
        }
        catch (Exception ex) when (ex is IOException or JsonException or KeyNotFoundException or OnnxRuntimeException
                                       or InvalidOperationException or FormatException or UnauthorizedAccessException)
        {
            role?.Dispose();
            pair?.Dispose();
            return Unavailable(ex.Message);
        }
    }

    private Models? Unavailable(string reason)
    {
        if (_logger is not null)
            LogUnavailable(_logger, reason);
        return null;
    }

    /// <inheritdoc />
    public ReceiptExtractionResult ExtractFields(IReadOnlyList<OcrWord> ocrWords)
    {
        var heuristic = _heuristic.ExtractFields(ocrWords);
        if (ocrWords is null || ocrWords.Count == 0 || _disposed || _models.Value is not { } models)
            return heuristic;

        try
        {
            return Overlay(heuristic, ocrWords, models);
        }
        catch (Exception ex) when (ex is OnnxRuntimeException or InvalidOperationException or ArgumentException or IndexOutOfRangeException)
        {
            if (_logger is not null)
                LogInferenceFailed(_logger, ex);
            return heuristic;
        }
    }

    /// <summary>Role probabilities for already-extracted token features: one row per word, one column per role.</summary>
    internal float[][] ScoreTokens(float[][] features) =>
        _models.Value is { } m ? Run(m.Role, m.Input, features, LineFeatureExtractor.TokenFeatureCount, Roles.Length)
                               : throw new InvalidOperationException("LightGBM models are not available.");

    private static float[][] Run(InferenceSession session, string input, float[][] rows, int width, int classes)
    {
        if (rows.Length == 0)
            return [];
        var flat = new float[rows.Length * width];
        for (var r = 0; r < rows.Length; r++)
            Array.Copy(rows[r], 0, flat, r * width, width);
        var tensor = new DenseTensor<float>(flat, [rows.Length, width]);
        using var results = session.Run([NamedOnnxValue.CreateFromTensor(input, tensor)], ["probabilities"]);
        var output = results[0].AsTensor<float>();
        if (output.Dimensions.Length != 2 || output.Dimensions[0] != rows.Length || output.Dimensions[1] != classes)
            throw new InvalidOperationException($"unexpected probabilities shape [{string.Join(',', output.Dimensions.ToArray())}]");
        var probs = new float[rows.Length][];
        for (var r = 0; r < rows.Length; r++)
        {
            probs[r] = new float[classes];
            for (var c = 0; c < classes; c++)
                probs[r][c] = output[r, c];
        }

        return probs;
    }

    private static ReceiptExtractionResult Overlay(ReceiptExtractionResult heuristic, IReadOnlyList<OcrWord> words, Models models)
    {
        var probs = Run(models.Role, models.Input, LineFeatureExtractor.TokenFeatures(words), LineFeatureExtractor.TokenFeatureCount, Roles.Length);
        var layout = LineFeatureExtractor.LineLayout(words);
        var pairProbs = new float[Math.Max(layout.Count - 1, 0)];
        if (models.Pair is not null && layout.Count > 1)
        {
            var pr = Run(models.Pair, models.Input, LineFeatureExtractor.PairFeatures(words), LineFeatureExtractor.PairFeatureCount, 2);
            for (var i = 0; i < pairProbs.Length; i++)
                pairProbs[i] = pr[i][1];
        }

        var lineTexts = layout.Select(l => string.Join(' ', l.Select(i => words[i].Text))).ToList();
        var separator = ReceiptNumberParser.Infer(lineTexts);
        var limits = models.Limits;
        var argmax = probs.Select(p => Array.IndexOf(p, p.Max())).ToArray();

        // Amount candidates, re-joining an OCR-split decimal ("0." + "99").
        (string Text, int[] Words)? AmountAt(int[] line, int k)
        {
            var text = LineFeatureExtractor.LastToken(words[line[k]].Text);
            var (isAmount, endsSep, _) = LineFeatureExtractor.AmountShape(words[line[k]].Text);
            if (endsSep && k + 1 < line.Length && LineFeatureExtractor.AmountShape(words[line[k + 1]].Text).IsTail)
                return (text + LineFeatureExtractor.LastToken(words[line[k + 1]].Text), [line[k], line[k + 1]]);
            return isAmount ? (text, [line[k]]) : null;
        }

        (decimal Amount, float Score)? BestAmount(int role, float floor)
        {
            (decimal, float)? best = null;
            foreach (var line in layout)
            {
                for (var k = 0; k < line.Length; k++)
                {
                    if (AmountAt(line, k) is not { } c)
                        continue;
                    var score = c.Words.Max(i => probs[i][role]);
                    if (score > floor && (best is null || score > best.Value.Item2)
                        && ReceiptNumberParser.TryParseAmount(c.Text, separator, out var amount))
                        best = (amount, score);
                }
            }

            return best;
        }

        (string Text, float Score)? Joined(int role)
        {
            var picked = layout.SelectMany(l => l).Where(i => argmax[i] == role && probs[i][role] >= limits.Field).ToList();
            return picked.Count == 0 ? null : (string.Join(' ', picked.Select(i => words[i].Text)), picked.Min(i => probs[i][role]));
        }

        var total = BestAmount(RTotal, limits.Total);
        var tax = BestAmount(RTax, limits.Tax);
        var merchant = Joined(RMerchant);
        var dateText = Joined(RDate);
        var date = dateText is { } d ? ReceiptDateParser.Parse(d.Text, dayFirst: ReceiptDateParser.InferDayFirst(lineTexts)) : null;

        var items = new List<ReceiptLineItem>();
        var itemScores = new List<float>();
        for (var li = 0; li < layout.Count; li++)
        {
            var line = layout[li];
            (string Text, int[] Words)? price = null;
            (string Text, int[] Words)? unit = null;
            string? qty = null;
            var name = new List<string>();
            for (var k = 0; k < line.Length; k++)
            {
                var i = line[k];
                if (argmax[i] == RItemTotal && price is null)
                    price = AmountAt(line, k);
                else if (argmax[i] == RItemQty && qty is null)
                    qty = LineFeatureExtractor.LastToken(words[i].Text);
                else if (argmax[i] == RItemPrice && unit is null)
                    unit = AmountAt(line, k);
                else if (argmax[i] == RItemName)
                    name.Add(words[i].Text);
            }

            if (price is not { } p || !ReceiptNumberParser.TryParse(p.Text, separator, out var totalPrice))
                continue;
            if (name.Count == 0 && li > 0 && pairProbs[li - 1] >= limits.Pair)
                name = layout[li - 1].Where(i => argmax[i] == RItemName).Select(i => words[i].Text).ToList();
            var quantity = qty is not null && ReceiptNumberParser.TryParseToken(qty, separator, out var q) && q > 0m ? q : 1m;
            var unitPrice = unit is { } u && ReceiptNumberParser.TryParse(u.Text, separator, out var up) ? up : totalPrice / quantity;
            items.Add(new ReceiptLineItem(string.Join(' ', name), quantity, unitPrice, totalPrice));
            itemScores.Add(p.Words.Min(i => probs[i][RItemTotal]));
        }

        FieldConfidence Conf(float? score) => score is { } s ? FieldConfidence.FromWordScores([s]) : FieldConfidence.NotFound;
        var ml = new ReceiptExtractionResult(
            merchant?.Text ?? heuristic.Merchant,
            total?.Amount,
            heuristic.CurrencyCode,
            date?.Value ?? heuristic.Date,
            new ReceiptConfidence(
                merchant is null ? heuristic.Confidence.Merchant : Conf(merchant.Value.Score),
                Conf(total?.Score),
                date is null ? heuristic.Confidence.Date : Conf(dateText!.Value.Score),
                itemScores.Select(s => FieldConfidence.FromWordScores([s])).ToList()),
            items,
            date?.IsAmbiguous ?? heuristic.DateIsAmbiguous,
            date?.Alternative ?? heuristic.AlternativeDate,
            tax?.Amount,
            false,
            null,
            heuristic.OcrWords,
            heuristic.OcrImageWidth,
            heuristic.OcrImageHeight,
            heuristic.OcrAlignedImageBytes);

        var guarded = MlExtractionGuard.Apply(ml, heuristic, words);
        if (guarded.TotalAmount != ml.TotalAmount)
            guarded = guarded with { Confidence = guarded.Confidence with { Total = heuristic.Confidence.Total } };
        return Reconcile(guarded, heuristic);
    }

    /// <summary>Keeps the reading whose lines close the books against the (guarded) total; the model's own when both do.</summary>
    private static ReceiptExtractionResult Reconcile(ReceiptExtractionResult guarded, ReceiptExtractionResult heuristic)
    {
        var total = guarded.TotalAmount ?? 0m;
        var own = new ReceiptAccountingCandidate(guarded.LineItems ?? [], total, guarded.TaxAmount);
        var theirs = new ReceiptAccountingCandidate(heuristic.LineItems ?? [], total, guarded.TaxAmount);
        switch (ReceiptAccountingReconciler.Pick([own, theirs]))
        {
            case 0:
                return WithTaxIncluded(guarded, ReceiptAccountingReconciler.Evaluate(own));
            case 1:
                return WithTaxIncluded(
                    guarded with
                    {
                        LineItems = heuristic.LineItems,
                        Confidence = guarded.Confidence with { LineItems = heuristic.Confidence.LineItems },
                    },
                    ReceiptAccountingReconciler.Evaluate(theirs));
            default:
                return guarded;
        }
    }

    private static ReceiptExtractionResult WithTaxIncluded(ReceiptExtractionResult result, ReceiptReconciliation r) =>
        result.TaxAmount is > 0m ? result with { TaxIncluded = r.TaxIncluded } : result;

    /// <inheritdoc />
    public void Dispose()
    {
        if (_disposed)
            return;
        _disposed = true;
        if (_models.IsValueCreated)
            _models.Value?.Dispose();
    }
}
