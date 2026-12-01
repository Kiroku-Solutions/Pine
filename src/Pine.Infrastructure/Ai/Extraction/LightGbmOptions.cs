namespace Pine.Infrastructure.Ai.Extraction;

/// <summary>
/// Where the optional LightGBM receipt-extraction models live (research/phase1 output). Off until a directory is set:
/// with no models the scan pipeline is exactly the heuristic one.
/// </summary>
/// <remarks>
/// The directory holds <c>role_classifier.onnx</c>, <c>lgbm_meta.json</c> and, optionally, <c>pair_linker.onnx</c>.
/// Only paths and the on/off switch are options; thresholds and the feature layout describe the trained model and
/// live in <c>lgbm_meta.json</c> / <see cref="LineFeatureExtractor"/> (TD-118).
/// </remarks>
public sealed class LightGbmOptions
{
    /// <summary>Directory with the exported models. <c>null</c> or empty disables the extractor.</summary>
    public string? ModelDirectory { get; set; }

    /// <summary>Switch to turn the extractor off without forgetting the path. Default on.</summary>
    public bool Enabled { get; set; } = true;

    /// <summary>True when the extractor should be registered and tried.</summary>
    public bool IsConfigured => Enabled && !string.IsNullOrWhiteSpace(ModelDirectory);
}
