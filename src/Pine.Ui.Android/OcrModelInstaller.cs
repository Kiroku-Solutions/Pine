using System;
using System.IO;
using Android.Content;
using Android.Content.Res;

namespace Pine.Ui.Android;

/// <summary>
/// Extracts compressed ONNX OCR models from the APK's assets to a real
/// directory once per APK install/update: ONNX Runtime loads from a file path, and an asset is not one (docs/65
/// section 7). A stamp file recording the APK's <c>LastUpdateTime</c> skips extraction on subsequent launches.
/// </summary>
internal static class OcrModelInstaller
{
    private const string StampFileName = ".apk-stamp";
    private static readonly string[] OcrFiles = ["det.onnx", "rec.onnx", "dict_latin_v5.txt"];
    private static readonly string[] SpatialGraphFiles = ["model_int8.onnx", "tokenizer.json", "calibration.json"];

    /// <summary>Installs the OCR models and returns the directory that holds them.</summary>
    internal static string Install(Context context)
    {
        var target = Path.Combine(context.FilesDir!.AbsolutePath, "ocr-models");
        Directory.CreateDirectory(target);

        var stamp = GetApkStamp(context);
        if (IsUpToDate(target, stamp, OcrFiles))
        {
            return target;
        }

        var assets = context.Assets!;
        foreach (var name in OcrFiles)
        {
            ExtractAsset(assets, "ocr/" + name, Path.Combine(target, name));
        }

        WriteStamp(target, stamp);
        return target;
    }

    /// <summary>
    /// Installs the optional Pine-SpatialGraphFormer receipt-extraction model the same way. Returns the directory, or
    /// <see langword="null"/> when this APK was built without the model (the heuristic extractor then runs).
    /// </summary>
    internal static string? InstallSpatialGraph(Context context)
    {
        var assets = context.Assets!;
        var present = assets.List("spatialgraph") ?? [];
        if (!SpatialGraphFiles.All(present.Contains))
        {
            return null;
        }

        var target = Path.Combine(context.FilesDir!.AbsolutePath, "spatialgraph-models");
        Directory.CreateDirectory(target);
        var stamp = GetApkStamp(context);
        if (IsUpToDate(target, stamp, SpatialGraphFiles))
        {
            return target;
        }

        foreach (var name in SpatialGraphFiles)
        {
            ExtractAsset(assets, "spatialgraph/" + name, Path.Combine(target, name));
        }

        WriteStamp(target, stamp);
        return target;
    }

    private static void ExtractAsset(AssetManager assets, string assetName, string destination)
    {
        var temporary = destination + ".tmp";
        using (var input = assets.Open(assetName))
        using (var output = File.Create(temporary))
        {
            input.CopyTo(output, bufferSize: 81920);
        }

        File.Move(temporary, destination, overwrite: true);
    }

    private static bool IsUpToDate(string directory, string expectedStamp, string[] expectedFiles)
    {
        var stampPath = Path.Combine(directory, StampFileName);
        if (!File.Exists(stampPath))
        {
            return false;
        }

        try
        {
            var current = File.ReadAllText(stampPath).Trim();
            if (!string.Equals(current, expectedStamp, StringComparison.Ordinal))
            {
                return false;
            }
        }
        catch (IOException)
        {
            return false;
        }

        foreach (var file in expectedFiles)
        {
            var path = Path.Combine(directory, file);
            if (!File.Exists(path) || new FileInfo(path).Length <= 0)
            {
                return false;
            }
        }

        return true;
    }

    private static void WriteStamp(string directory, string stamp)
    {
        try
        {
            File.WriteAllText(Path.Combine(directory, StampFileName), stamp);
        }
        catch (IOException)
        {
            // Non-fatal: worst case next launch extracts once more.
        }
    }

    private static string GetApkStamp(Context context)
    {
        try
        {
#pragma warning disable CA1422 // SupportedOSPlatformVersion is 24; GetPackageInfo(string, PackageInfoFlags) works on API 24+.
            var info = context.PackageManager?.GetPackageInfo(context.PackageName!, 0);
#pragma warning restore CA1422
            if (info is not null)
            {
                return string.Create(System.Globalization.CultureInfo.InvariantCulture, $"{info.LastUpdateTime}");
            }
        }
        catch (Exception)
        {
            // Fallback below.
        }

        return "v1";
    }
}
