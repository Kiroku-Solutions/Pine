using System.Text;
using System.Text.Json;
using System.Text.RegularExpressions;

namespace Pine.Infrastructure.Ai.Extraction.SpatialGraph;

/// <summary>
/// The BPE tokenizer of Pine-SpatialGraphFormer, read from the HuggingFace <c>tokenizer.json</c> that
/// <c>research/phase2/train_tokenizer.py</c> writes. Only what that file uses is implemented: NFKC + lowercase
/// normalizer, <c>Whitespace</c> then <c>Digits(individual_digits)</c> pre-tokenizer, and a plain BPE model with an
/// <c>[UNK]</c> token. Anything else is refused at load time so an unsupported tokenizer can never silently produce
/// different ids than the model was trained on.
/// </summary>
/// <remarks>
/// Known, accepted differences from the Rust implementation: <c>\w</c> and lowercasing follow .NET's Unicode tables, and
/// the literal text "[PAD]"/"[UNK]" inside a word is not treated as a special token. None applies to Latin receipt text.
/// </remarks>
internal sealed partial class BpeTokenizer
{
    private readonly Dictionary<string, int> _vocab;
    private readonly Dictionary<(int, int), (int Rank, int Id)> _merges;
    private readonly int _unk;

    private BpeTokenizer(Dictionary<string, int> vocab, Dictionary<(int, int), (int, int)> merges, int unk)
    {
        _vocab = vocab;
        _merges = merges;
        _unk = unk;
    }

    // Rust-regex \w: alphabetic, marks, decimal and letter numbers, connector punctuation.
    [GeneratedRegex(@"[\p{L}\p{M}\p{Nd}\p{Nl}\p{Pc}]+|[^\p{L}\p{M}\p{Nd}\p{Nl}\p{Pc}\s]+", RegexOptions.CultureInvariant)]
    private static partial Regex WhitespacePreTokenizer();

    /// <summary>Loads and validates <c>tokenizer.json</c>.</summary>
    /// <exception cref="InvalidOperationException">The file describes a tokenizer this class does not implement.</exception>
    public static BpeTokenizer Load(string path)
    {
        using var doc = JsonDocument.Parse(File.ReadAllText(path));
        var root = doc.RootElement;
        RequireNormalizer(root.GetProperty("normalizer"));
        RequirePreTokenizer(root.GetProperty("pre_tokenizer"));

        var model = root.GetProperty("model");
        if (model.GetProperty("type").GetString() != "BPE"
            || model.GetProperty("dropout").ValueKind != JsonValueKind.Null
            || model.GetProperty("continuing_subword_prefix").ValueKind != JsonValueKind.Null
            || model.GetProperty("end_of_word_suffix").ValueKind != JsonValueKind.Null
            || model.GetProperty("byte_fallback").GetBoolean()
            || model.GetProperty("fuse_unk").GetBoolean())
            throw new InvalidOperationException("tokenizer.json: only a plain BPE model without prefix, suffix, dropout, byte fallback or unk fusing is supported");

        var vocab = new Dictionary<string, int>(StringComparer.Ordinal);
        foreach (var p in model.GetProperty("vocab").EnumerateObject())
            vocab[p.Name] = p.Value.GetInt32();
        var unkToken = model.GetProperty("unk_token").GetString() ?? throw new InvalidOperationException("tokenizer.json: no unk_token");
        var unk = vocab[unkToken];

        var merges = new Dictionary<(int, int), (int, int)>();
        var rank = 0;
        foreach (var m in model.GetProperty("merges").EnumerateArray())
        {
            string a, b;
            if (m.ValueKind == JsonValueKind.Array)
            {
                a = m[0].GetString()!;
                b = m[1].GetString()!;
            }
            else
            {
                var parts = m.GetString()!.Split(' ');
                a = parts[0];
                b = parts[1];
            }

            merges[(vocab[a], vocab[b])] = (rank++, vocab[a + b]);
        }

        return new BpeTokenizer(vocab, merges, unk);
    }

    private static void RequireNormalizer(JsonElement n)
    {
        var types = n.GetProperty("type").GetString() == "Sequence"
            ? n.GetProperty("normalizers").EnumerateArray().Select(x => x.GetProperty("type").GetString()).ToArray()
            : [n.GetProperty("type").GetString()];
        if (!types.SequenceEqual(["NFKC", "Lowercase"]))
            throw new InvalidOperationException("tokenizer.json: normalizer must be NFKC then Lowercase");
    }

    private static void RequirePreTokenizer(JsonElement p)
    {
        var steps = p.GetProperty("type").GetString() == "Sequence" ? p.GetProperty("pretokenizers").EnumerateArray().ToArray() : [p];
        if (steps.Length != 2
            || steps[0].GetProperty("type").GetString() != "Whitespace"
            || steps[1].GetProperty("type").GetString() != "Digits"
            || !steps[1].GetProperty("individual_digits").GetBoolean())
            throw new InvalidOperationException("tokenizer.json: pre-tokenizer must be Whitespace then Digits(individual_digits)");
    }

    /// <summary>Token ids of <paramref name="text"/> (no special tokens, not truncated).</summary>
    public int[] Encode(string text)
    {
        var ids = new List<int>();
        foreach (var piece in PreTokenize(Normalize(text)))
            EncodePiece(piece, ids);
        return [.. ids];
    }

    private static string Normalize(string text)
    {
        if (text.All(c => c < 0x80))
            return text.ToLowerInvariant();
        try
        {
            text = text.Normalize(NormalizationForm.FormKC);
        }
        catch (PlatformNotSupportedException)
        {
            // No ICU (invariant globalization): skip NFKC, Latin receipt text is NFKC-stable anyway.
        }
        catch (ArgumentException)
        {
            // Not valid Unicode: lowercase it as is.
        }

        // Rust's char::to_lowercase maps U+0130 to "i" + U+0307; .NET's invariant lowercase leaves it alone.
        return text.Replace("İ", "i̇", StringComparison.Ordinal).ToLowerInvariant();
    }

    private static IEnumerable<string> PreTokenize(string text)
    {
        foreach (Match match in WhitespacePreTokenizer().Matches(text))
        {
            // Digits(individual_digits): every numeric code point is its own piece, runs of the rest stay together.
            var run = new StringBuilder();
            foreach (var rune in match.Value.EnumerateRunes())
            {
                if (Rune.IsNumber(rune))
                {
                    if (run.Length > 0)
                    {
                        yield return run.ToString();
                        run.Clear();
                    }

                    yield return rune.ToString();
                }
                else
                {
                    run.Append(rune.ToString());
                }
            }

            if (run.Length > 0)
                yield return run.ToString();
        }
    }

    private void EncodePiece(string piece, List<int> output)
    {
        var symbols = new List<int>();
        foreach (var rune in piece.EnumerateRunes())
            symbols.Add(_vocab.TryGetValue(rune.ToString(), out var id) ? id : _unk);

        while (symbols.Count > 1)
        {
            var bestRank = int.MaxValue;
            var bestAt = -1;
            for (var i = 0; i + 1 < symbols.Count; i++)
            {
                if (_merges.TryGetValue((symbols[i], symbols[i + 1]), out var m) && m.Rank < bestRank)
                {
                    bestRank = m.Rank;
                    bestAt = i;
                }
            }

            if (bestAt < 0)
                break;
            symbols[bestAt] = _merges[(symbols[bestAt], symbols[bestAt + 1])].Id;
            symbols.RemoveAt(bestAt + 1);
        }

        output.AddRange(symbols);
    }
}
