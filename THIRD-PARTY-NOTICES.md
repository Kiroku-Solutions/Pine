# Third-Party Notices

Pine uses the third-party components below. Each remains under its own license. Package licenses were read from the package `.nuspec` (or the `LICENSE` file shipped in the package) in the local NuGet cache; entries marked "unverified" could not be confirmed locally.

## PP-OCRv5 / PaddleOCR (Apache-2.0)

Pine's OCR uses the PP-OCRv5 text detection, text recognition, and character dictionary models from PaddleOCR (PaddlePaddle authors, Baidu), licensed under the Apache License, Version 2.0 (https://www.apache.org/licenses/LICENSE-2.0). The weights are consumed through the Sdcb.PaddleOCR packages listed below, and the ONNX conversion of the detection weights is redistributed by RapidOCR (Apache-2.0), as recorded in `docs/65-Onnx-Ocr-Design.md`. Modifications, if any, are described there. Copyright remains with the original authors.

## NuGet packages (from Directory.Packages.props)

| Package | Version | SPDX license |
|---|---|---|
| Avalonia | 12.0.5 | MIT |
| Avalonia.Android | 12.0.5 | MIT |
| Avalonia.Desktop | 12.0.5 | MIT |
| Avalonia.Fonts.Inter | 12.0.5 | MIT |
| Avalonia.Headless | 12.0.5 | MIT |
| Avalonia.iOS | 12.0.5 | unverified |
| Avalonia.Skia | 12.0.5 | MIT |
| SkiaSharp | 3.119.4 | MIT |
| Avalonia.Themes.Fluent | 12.0.5 | MIT |
| CommunityToolkit.Mvvm | 8.4.2 | MIT |
| FluentAvaloniaUI | 3.0.1 | MIT |
| Xamarin.AndroidX.Core.SplashScreen | 1.0.1.1 | MIT AND Apache-2.0 |
| System.Security.Cryptography.ProtectedData | 10.0.11 | MIT |
| Microsoft.EntityFrameworkCore.Design | 10.0.11 | MIT |
| Microsoft.EntityFrameworkCore.Sqlite.Core | 10.0.11 | MIT |
| SQLitePCLRaw.bundle_e_sqlcipher | 2.1.11 | Apache-2.0 |
| MediatR | 12.5.0 | Apache-2.0 |
| Microsoft.Extensions.Configuration | 10.0.11 | MIT |
| Microsoft.Extensions.Configuration.Binder | 10.0.11 | MIT |
| Microsoft.Extensions.Configuration.EnvironmentVariables | 10.0.11 | MIT |
| Microsoft.Extensions.Configuration.Json | 10.0.11 | MIT |
| Microsoft.Extensions.DependencyInjection | 10.0.11 | MIT |
| Microsoft.Extensions.DependencyInjection.Abstractions | 10.0.11 | MIT |
| Microsoft.Extensions.Hosting.Abstractions | 10.0.11 | MIT |
| Microsoft.Extensions.Logging | 10.0.11 | MIT |
| Microsoft.Extensions.Logging.Abstractions | 10.0.11 | MIT |
| Microsoft.Extensions.Options | 10.0.11 | MIT |
| Konscious.Security.Cryptography.Argon2 | 1.3.1 | MIT |
| CsvHelper | 33.0.1 | MS-PL OR Apache-2.0 |
| ExcelDataReader | 3.7.0 | MIT |
| ExcelDataReader.DataSet | 3.7.0 | MIT |
| Microsoft.ML | 5.0.0 | MIT |
| Microsoft.ML.FastTree | 5.0.0 | MIT |
| Microsoft.ML.OnnxRuntime | 1.29.0 | MIT (LICENSE file in package) |
| Microsoft.ML.Tokenizers | 2.0.0 | MIT |
| OpenCvSharp4 | 4.13.0.20260627 | Apache-2.0 |
| OpenCvSharp4.runtime.win | 4.13.0.20260627 | Apache-2.0 |
| Sdcb.PaddleInference | 3.3.1 | Apache-2.0 |
| Sdcb.PaddleInference.runtime.win64.mkl | 3.3.1.70 | Apache-2.0 |
| Sdcb.PaddleOCR | 3.3.1 | Apache-2.0 |
| Sdcb.PaddleOCR.Models.Local | 3.3.1 | Apache-2.0 |
| Sdcb.PaddleOCR.Models.LocalV5 | 3.3.1 | Apache-2.0 |
| Bogus | 35.6.5 | MIT (LICENSE file in package) |
| coverlet.collector | 6.0.4 | MIT |
| FluentAssertions | 7.2.0 | Apache-2.0 |
| Microsoft.Extensions.TimeProvider.Testing | 10.9.0 | MIT |
| Microsoft.NET.Test.Sdk | 17.14.1 | MIT |
| NetArchTest.Rules | 1.3.2 | unverified |
| NSubstitute | 5.3.0 | BSD-3-Clause |
| xunit | 2.9.3 | Apache-2.0 |
| xunit.runner.visualstudio | 3.1.4 | Apache-2.0 |
