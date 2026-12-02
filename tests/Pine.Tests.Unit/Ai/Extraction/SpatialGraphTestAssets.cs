using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Text.Json;
using Pine.Core.Ai;
using Xunit;

namespace Pine.Tests.Unit.Ai.Extraction;

/// <summary>
/// Finds the optional, uncommitted Pine-SpatialGraphFormer bundle (model_int8.onnx, tokenizer.json, calibration.json):
/// <c>PINE_SPATIALGRAPH_MODEL_DIR</c>, then research/checkpoints/pine_spatialgraphformer, then the Colab download folder.
/// </summary>
internal static class SpatialGraphTestAssets
{
    public const string ModelDirectoryEnvironmentVariable = "PINE_SPATIALGRAPH_MODEL_DIR";

    public static readonly string FixturePath =
        Path.Combine(AppContext.BaseDirectory, "Ai", "Extraction", "Fixtures", "spatialgraph_parity.json");

    public static string? ModelDirectory()
    {
        var candidates = new List<string>();
        if (Environment.GetEnvironmentVariable(ModelDirectoryEnvironmentVariable) is { Length: > 0 } fromEnvironment)
            candidates.Add(fromEnvironment);
        for (var dir = new DirectoryInfo(AppContext.BaseDirectory); dir is not null; dir = dir.Parent)
        {
            var research = Path.Combine(dir.FullName, "research");
            if (!Directory.Exists(research))
                continue;
            candidates.Add(Path.Combine(research, "checkpoints", "pine_spatialgraphformer"));
            candidates.Add(Path.Combine(research, "colab", "pine_spatialgraphformer_models (2)"));
            candidates.Add(Path.Combine(research, "colab", "pine_spatialgraphformer_models"));
            break;
        }

        return candidates.FirstOrDefault(d => File.Exists(Path.Combine(d, "model_int8.onnx")) && File.Exists(Path.Combine(d, "tokenizer.json")));
    }

    public static JsonDocument LoadFixture() => JsonDocument.Parse(File.ReadAllText(FixturePath));

    public static IEnumerable<JsonElement> Cases(JsonDocument fixture) => fixture.RootElement.GetProperty("cases").EnumerateArray();

    public static OcrWord ToWord(JsonElement w) => new()
    {
        Text = w.GetProperty("text").GetString()!,
        Confidence = w.GetProperty("conf").GetSingle(),
        BoundingBox = new BoundingBox
        {
            X = w.GetProperty("x").GetSingle(),
            Y = w.GetProperty("y").GetSingle(),
            Width = w.GetProperty("w").GetSingle(),
            Height = w.GetProperty("h").GetSingle(),
        },
    };

    public static List<OcrWord> Words(JsonElement c) => c.GetProperty("words").EnumerateArray().Select(ToWord).ToList();
}

/// <summary>A fact reported as skipped (not passed) when the optional model bundle is absent.</summary>
internal sealed class RequiresSpatialGraphModelFactAttribute : FactAttribute
{
    public RequiresSpatialGraphModelFactAttribute()
    {
        if (SpatialGraphTestAssets.ModelDirectory() is null)
        {
            Skip = "Pine-SpatialGraphFormer bundle (model_int8.onnx + tokenizer.json) not found. Copy it to "
                 + $"research/checkpoints/pine_spatialgraphformer/ or set {SpatialGraphTestAssets.ModelDirectoryEnvironmentVariable}.";
        }
    }
}
