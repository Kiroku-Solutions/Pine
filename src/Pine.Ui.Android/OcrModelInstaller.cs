using System;
using System.IO;
using System.Linq;
using Android.Content;
using Android.Content.Res;

namespace Pine.Ui.Android;

/// <summary>
/// Extracts compressed ONNX OCR, YOLO, and optional bundled LayoutLMv3 models from the APK's assets to a real
/// directory once per APK install/update: ONNX Runtime loads from a file path, and an asset is not one (docs/65
/// section 7). A stamp file recording the APK's <c>LastUpdateTime</c> skips extraction on subsequent launches.
/// </summary>
internal static class OcrModelInstaller
{
    private const string StampFileName = ".apk-stamp";
    private static readonly string[] OcrAndYoloFiles = ["det.onnx", "rec.onnx", "dict_latin_v5.txt", "yolo-receipt-nano.onnx"];
    private static readonly string[] LayoutLmFiles = ["model.onnx", "tokenizer.json"];

    /// <summary>Installs the OCR and YOLO models and returns the directory that holds them.</summary>
    internal static string Install(Context context)
    {
        var target = Path.Combine(context.FilesDir!.AbsolutePath, "ocr-models");
        Directory.CreateDirectory(target);

        var stamp = GetApkStamp(context);
        if (IsUpToDate(target, stamp, OcrAndYoloFiles))
        {
            return target;
        }

        var assets = context.Assets!;
        foreach (var name in OcrAndYoloFiles)
        {
            var assetName = (name.StartsWith("yolo", StringComparison.Ordinal) ? "yolo/" : "ocr/") + name;
            ExtractAsset(assets, assetName, Path.Combine(target, name));
        }

        WriteStamp(target, stamp);
        return target;
    }

    /// <summary>True when the APK contains the bundled LayoutLMv3 model and tokenizer assets.</summary>
    internal static bool HasBundledLayoutLm(Context context)
    {
        try
        {
            var entries = context.Assets?.List("layoutlm");
            return entries is not null
                && entries.Contains("model.onnx", StringComparer.Ordinal)
                && entries.Contains("tokenizer.json", StringComparer.Ordinal);
        }
        catch (Exception)
        {
            return false;
        }
    }

    /// <summary>Returns the target file path for the bundled LayoutLMv3 model under app files.</summary>
    internal static string GetBundledLayoutLmTargetPath(Context context) =>
        Path.Combine(context.FilesDir!.AbsolutePath, "layoutlm", "model.onnx");

    /// <summary>
    /// Installs the bundled LayoutLMv3 model and tokenizer to <c>FilesDir/layoutlm/</c> if missing or from an older
    /// APK, returning the path to <c>model.onnx</c> (or <see langword="null"/> when not bundled in the APK).
    /// </summary>
    internal static string? InstallLayoutLm(Context context)
    {
        if (!HasBundledLayoutLm(context))
        {
            return null;
        }

        var target = Path.Combine(context.FilesDir!.AbsolutePath, "layoutlm");
        Directory.CreateDirectory(target);

        var stamp = GetApkStamp(context);
        if (IsUpToDate(target, stamp, LayoutLmFiles))
        {
            return Path.Combine(target, "model.onnx");
        }

        var assets = context.Assets!;
        foreach (var name in LayoutLmFiles)
        {
            ExtractAsset(assets, "layoutlm/" + name, Path.Combine(target, name));
        }

        WriteStamp(target, stamp);
        return Path.Combine(target, "model.onnx");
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
