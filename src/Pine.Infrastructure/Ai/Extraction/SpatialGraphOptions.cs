namespace Pine.Infrastructure.Ai.Extraction;

/// <summary>
/// Where the optional Pine-SpatialGraphFormer receipt-extraction model lives (research/phase2 output). With no model
/// present the scan pipeline is exactly the heuristic one.
/// </summary>
/// <remarks>
/// The directory holds <c>model_int8.onnx</c>, <c>tokenizer.json</c> and <c>calibration.json</c> (optionally <c>labels.json</c>).
/// Only the path and the on/off switch are options; the calibration temperature describes the trained model and lives in
/// <c>calibration.json</c> (TD-118).
/// </remarks>
public sealed class SpatialGraphOptions
{
    /// <summary>The default folder: <c>Assets/Ai/spatialgraph</c> beside the application.</summary>
    public static string DefaultDirectory { get; } = Path.Combine(AppContext.BaseDirectory, "Assets", "Ai", "spatialgraph");

    /// <summary>Directory with the exported model. <c>null</c> or empty means <see cref="DefaultDirectory"/>.</summary>
    public string? ModelDirectory { get; set; }

    /// <summary>Switch to turn the extractor off without forgetting the path. Default on.</summary>
    public bool Enabled { get; set; } = true;

    /// <summary>The directory to try: the configured one, else the default one.</summary>
    public string ResolvedDirectory => string.IsNullOrWhiteSpace(ModelDirectory) ? DefaultDirectory : ModelDirectory;

    /// <summary>True when the extractor should be registered: enabled and the model file is present in <see cref="ResolvedDirectory"/>.</summary>
    public bool IsConfigured => Enabled && File.Exists(Path.Combine(ResolvedDirectory, "model_int8.onnx"));
}
