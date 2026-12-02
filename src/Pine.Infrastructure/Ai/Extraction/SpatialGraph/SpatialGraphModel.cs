using System.Globalization;
using System.Text.Json;
using Microsoft.ML.OnnxRuntime;
using Microsoft.ML.OnnxRuntime.Tensors;

namespace Pine.Infrastructure.Ai.Extraction.SpatialGraph;

/// <summary>Raw model outputs for one receipt: node logits [N,17] and link logits [N,N], row-major.</summary>
internal sealed record SpatialGraphOutput(int N, float[] NodeLogits, float[] LinkLogits);

/// <summary>What the model decided for each word: role, confidence of that role (temperature-scaled) and link target.</summary>
internal sealed record SpatialGraphPrediction(int[] NodePred, float[] NodeConfidence, int[] LinkPred);

/// <summary>
/// The Pine-SpatialGraphFormer INT8 ONNX model, its BPE tokenizer and its calibration temperature. One shared
/// <see cref="InferenceSession"/>: <c>Run</c> is thread safe, so concurrent scans may call <see cref="Run"/> freely.
/// </summary>
/// <remarks>
/// MODEL CONTRACT (research/phase2/export_onnx.py). Inputs: <c>subword_ids</c> int64 [1,N,4], <c>char_ids</c> int64 [1,N,16],
/// <c>morph_features</c> float [1,N,16], <c>bboxes</c> float [1,N,6]. Outputs: <c>node_logits</c> float [1,N,17] over
/// <see cref="SpatialGraphDecoder.Labels"/> and <c>link_logits</c> float [1,N,N]. No attention mask (one receipt, no padding);
/// the relative 2D geometry is computed inside the graph. Failures are reported as <see cref="InvalidOperationException"/>.
/// </remarks>
internal sealed class SpatialGraphModel : IDisposable
{
    public const string ModelFile = "model_int8.onnx";
    public const string TokenizerFile = "tokenizer.json";
    public const string CalibrationFile = "calibration.json";
    public const string LabelsFile = "labels.json";

    private static readonly string[] Inputs = ["subword_ids", "char_ids", "morph_features", "bboxes"];

    private readonly InferenceSession _session;

    private SpatialGraphModel(InferenceSession session, BpeTokenizer tokenizer, float temperature)
    {
        _session = session;
        Tokenizer = tokenizer;
        Temperature = temperature;
    }

    public BpeTokenizer Tokenizer { get; }

    /// <summary>Divisor of the node logits before the softmax (<c>node_temperature</c> of calibration.json; 1 without it).</summary>
    public float Temperature { get; }

    /// <summary>Loads the bundle from <paramref name="directory"/>; throws when a file is missing or does not match this build.</summary>
    public static SpatialGraphModel Load(string directory)
    {
        var modelPath = Path.Combine(directory, ModelFile);
        var tokenizerPath = Path.Combine(directory, TokenizerFile);
        if (!File.Exists(modelPath) || !File.Exists(tokenizerPath))
            throw new FileNotFoundException($"{ModelFile} or {TokenizerFile} not found in {directory}");

        var labelsPath = Path.Combine(directory, LabelsFile);
        if (File.Exists(labelsPath)
            && !JsonSerializer.Deserialize<string[]>(File.ReadAllText(labelsPath))!.SequenceEqual(SpatialGraphDecoder.Labels))
            throw new InvalidOperationException("labels.json does not match this build's role list");

        var temperature = 1f;
        var calibrationPath = Path.Combine(directory, CalibrationFile);
        if (File.Exists(calibrationPath))
        {
            using var calibration = JsonDocument.Parse(File.ReadAllText(calibrationPath));
            temperature = calibration.RootElement.GetProperty("node_temperature").GetSingle();
            if (!(temperature > 0f) || float.IsInfinity(temperature))
                throw new InvalidOperationException("calibration.json: node_temperature must be positive");
        }

        var tokenizer = BpeTokenizer.Load(tokenizerPath);
        InferenceSession? session = null;
        try
        {
            using var options = new SessionOptions { LogSeverityLevel = OrtLoggingLevel.ORT_LOGGING_LEVEL_ERROR };
            session = new InferenceSession(modelPath, options);
            if (!Inputs.All(session.InputMetadata.ContainsKey)
                || !session.OutputMetadata.TryGetValue("node_logits", out var node)
                || !session.OutputMetadata.ContainsKey("link_logits")
                || node.Dimensions.Length != 3 || node.Dimensions[2] != SpatialGraphDecoder.Labels.Count)
                throw new InvalidOperationException("the ONNX model's inputs/outputs do not match this build");
            return new SpatialGraphModel(session, tokenizer, temperature);
        }
        catch (OnnxRuntimeException ex)
        {
            session?.Dispose();
            throw new InvalidOperationException("the ONNX model could not be loaded: " + ex.Message, ex);
        }
        catch (InvalidOperationException)
        {
            session?.Dispose();
            throw;
        }
    }

    /// <summary>Runs the network on one receipt.</summary>
    public SpatialGraphOutput Run(SpatialGraphInput input)
    {
        var n = input.N;
        if (n == 0)
            return new SpatialGraphOutput(0, [], []);
        try
        {
            using var results = _session.Run(
            [
                NamedOnnxValue.CreateFromTensor("subword_ids", new DenseTensor<long>(input.SubwordIds, [1, n, SpatialGraphFeatures.SubwordCount])),
                NamedOnnxValue.CreateFromTensor("char_ids", new DenseTensor<long>(input.CharIds, [1, n, SpatialGraphFeatures.CharCount])),
                NamedOnnxValue.CreateFromTensor("morph_features", new DenseTensor<float>(input.Morph, [1, n, SpatialGraphFeatures.MorphCount])),
                NamedOnnxValue.CreateFromTensor("bboxes", new DenseTensor<float>(input.Boxes, [1, n, SpatialGraphFeatures.BoxCount])),
            ],
            ["node_logits", "link_logits"]);
            var node = results[0].AsTensor<float>();
            var link = results[1].AsTensor<float>();
            if (node.Length != n * SpatialGraphDecoder.Labels.Count || link.Length != (long)n * n)
                throw new InvalidOperationException(string.Create(CultureInfo.InvariantCulture, $"unexpected output sizes {node.Length}/{link.Length} for {n} words"));
            return new SpatialGraphOutput(n, node.ToArray(), link.ToArray());
        }
        catch (OnnxRuntimeException ex)
        {
            throw new InvalidOperationException("ONNX inference failed: " + ex.Message, ex);
        }
    }

    /// <summary>Softmax with temperature over the node logits, then the argmax role, its probability and the link argmax per word.</summary>
    public SpatialGraphPrediction Predict(SpatialGraphOutput output)
    {
        var n = output.N;
        var classes = SpatialGraphDecoder.Labels.Count;
        var nodePred = new int[n];
        var confidence = new float[n];
        var linkPred = new int[n];
        for (var i = 0; i < n; i++)
        {
            var best = 0;
            for (var c = 1; c < classes; c++)
                if (output.NodeLogits[i * classes + c] > output.NodeLogits[i * classes + best])
                    best = c;
            var max = output.NodeLogits[i * classes + best];
            var sum = 0.0;
            for (var c = 0; c < classes; c++)
                sum += Math.Exp((output.NodeLogits[i * classes + c] - max) / Temperature);
            nodePred[i] = best;
            confidence[i] = (float)(1.0 / sum);

            var bestLink = 0;
            for (var j = 1; j < n; j++)
                if (output.LinkLogits[i * n + j] > output.LinkLogits[i * n + bestLink])
                    bestLink = j;
            linkPred[i] = bestLink;
        }

        return new SpatialGraphPrediction(nodePred, confidence, linkPred);
    }

    /// <inheritdoc />
    public void Dispose() => _session.Dispose();
}
