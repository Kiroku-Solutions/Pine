using System.Globalization;
using System.Linq;
using System.Text;
using FluentAssertions;
using Pine.Core.Ai;
using Pine.Core.Transactions;
using Pine.Infrastructure.Ai.Extraction;
using Xunit;
using Xunit.Abstractions;

namespace Pine.Tests.Unit.Ai.SpanishReceipts;

/// <summary>
/// Field accuracy of the heuristic extractor on the synthetic Spanish corpus (plus the East Repair invoice that
/// reproduced the address-as-item and tax-as-item defects). The corpus is hand-written transcripts, not photos.
/// </summary>
public class SpanishReceiptExtractionTests(ITestOutputHelper output)
{
    private static string Key(string? s) =>
        new((s ?? string.Empty).Where(char.IsLetterOrDigit).Select(char.ToLowerInvariant).ToArray());

    private static ReceiptExtractionResult Run(SpanishReceiptFixture f) => new HeuristicFieldExtractor().ExtractFields(f.ToWords());

    private static decimal? TaxOf(ReceiptExtractionResult r) =>
        r.TaxAmount ?? (r.LineItems is { Count: > 0 } items && items.Any(i => i.Kind == LineItemKind.Tax)
            ? items.Where(i => i.Kind == LineItemKind.Tax).Sum(i => i.TotalPrice)
            : null);

    [Theory]
    [MemberData(nameof(SpanishReceiptCorpus.Names), MemberType = typeof(SpanishReceiptCorpus))]
    public void Merchant_is_read(string name)
    {
        var f = SpanishReceiptCorpus.Get(name);
        Key(Run(f).Merchant).Should().Be(Key(f.Merchant));
    }

    [Theory]
    [MemberData(nameof(SpanishReceiptCorpus.Names), MemberType = typeof(SpanishReceiptCorpus))]
    public void Date_is_read(string name)
    {
        var f = SpanishReceiptCorpus.Get(name);
        Run(f).Date?.ToString("yyyy-MM-dd", CultureInfo.InvariantCulture).Should().Be(f.Date);
    }

    [Theory]
    [MemberData(nameof(SpanishReceiptCorpus.Names), MemberType = typeof(SpanishReceiptCorpus))]
    public void Total_is_read(string name)
    {
        var f = SpanishReceiptCorpus.Get(name);
        Run(f).TotalAmount.Should().Be(f.Total);
    }

    [Theory]
    [MemberData(nameof(SpanishReceiptCorpus.Names), MemberType = typeof(SpanishReceiptCorpus))]
    public void Tax_is_read_when_printed(string name)
    {
        var f = SpanishReceiptCorpus.Get(name);
        if (f.Tax is null)
        {
            return;
        }

        TaxOf(Run(f)).Should().Be(f.Tax);
    }

    [Theory]
    [MemberData(nameof(SpanishReceiptCorpus.Names), MemberType = typeof(SpanishReceiptCorpus))]
    public void Tax_bases_addresses_and_totals_are_never_line_items(string name)
    {
        var f = SpanishReceiptCorpus.Get(name);
        var products = (Run(f).LineItems ?? []).Where(i => i.Kind == LineItemKind.Product).ToList();
        foreach (var item in products)
        {
            item.Description.ToUpperInvariant().Should().NotContainAny("TARIFA", "BASE", "SUBTOTAL", "IVA", "IGV", "TAX", "TOTAL", "PROPINA", "NY ", "MA ");
            item.TotalPrice.Should().BeLessThan(f.Total + 0.01m, "no item can cost more than the whole receipt");
        }
    }

    [Fact]
    public void East_repair_invoice_has_three_items_that_add_up_to_the_subtotal()
    {
        var r = Run(SpanishReceiptCorpus.Get("us-east-repair-invoice"));
        var products = r.LineItems!.Where(i => i.Kind == LineItemKind.Product).ToList();
        products.Should().HaveCount(3);
        products.Sum(i => i.TotalPrice).Should().Be(145.00m);
        r.DateIsAmbiguous.Should().BeFalse("Due Date 26/02/2019 proves the receipt is day-first");
    }

    [Fact]
    public void Ecuadorian_two_row_four_decimal_pharmacy_receipt_extracts_all_products_and_total()
    {
        static OcrWord W(string text, float x, float y, float w = 120f) => new()
        {
            Text = text,
            Confidence = 0.96f,
            BoundingBox = new BoundingBox { X = x, Y = y, Width = w, Height = 24f },
        };

        // Mirrors a real Ecuadorian SRI thermal invoice (Farmacias Medicity):
        // CANT | PVP UNI | DSCTO | TOTAL header, 4-decimal prices on row 1, description on row 2.
        var words = new List<OcrWord>
        {
            W("Farmacias Medicity", 150, 40, 400),
            W("FARMACIAS MEDICITY QUITO QUITENO LIBRE", 100, 90, 500),
            W("DOC.: 212-500-000055165 QUITO, 2026/11/24 13:45:00", 80, 140, 520),
            W("CANT", 40, 220, 70), W("PVP UNI", 220, 220, 100), W("DSCTO", 430, 220, 90), W("TOTAL", 650, 220, 90),
            W("12", 40, 270, 40), W("0.5900", 220, 270, 90), W("0.0000", 430, 270, 90), W("7.0800", 650, 270, 90),
            W("DOLORGESIC CAP BLD 600MG CAJ*20", 40, 310, 420),
            W("12", 40, 360, 40), W("0.4400", 220, 360, 90), W("0.0000", 430, 360, 90), W("5.2800", 650, 360, 90),
            W("LEMONFLU TAB REC 1G CAJ*20", 40, 400, 380),
            W("10", 40, 450, 40), W("0.5882", 220, 450, 90), W("0.0000", 430, 450, 90), W("5.8820", 650, 450, 90),
            W("SINGRIPAL TAB CAJ*102(PRO)", 40, 490, 380),
            W("SUBTOTAL", 40, 560, 140), W("18.2420", 650, 560, 100),
            W("TARIFA 0%", 40, 600, 140), W("18.2420", 650, 600, 100),
            W("TARIFA 15%", 40, 640, 140), W("0.0000", 650, 640, 100),
            W("TOTAL", 40, 700, 100), W("18.24", 650, 700, 90),
        };

        var extractor = new Pine.Infrastructure.Ai.Extraction.HeuristicFieldExtractor();
        var r = extractor.ExtractFields(words);

        r.Merchant.Should().Be("Farmacias Medicity");
        r.TotalAmount.Should().Be(18.2420m);
        var products = r.LineItems!.Where(i => i.Kind == LineItemKind.Product).ToList();
        products.Should().HaveCount(3);
        products[0].Description.Should().Be("DOLORGESIC CAP BLD 600MG CAJ*20");
        products[0].Quantity.Should().Be(12m);
        products[0].UnitPrice.Should().Be(0.5900m);
        products[0].TotalPrice.Should().Be(7.0800m);
        products[1].Description.Should().Be("LEMONFLU TAB REC 1G CAJ*20");
        products[1].TotalPrice.Should().Be(5.2800m);
        products[2].Description.Should().Be("SINGRIPAL TAB CAJ*102(PRO)");
        products[2].Quantity.Should().Be(10m);
        products[2].TotalPrice.Should().Be(5.8820m);
    }

    [Fact]
    public void Split_table_header_with_lone_TOTAL_column_does_not_close_product_zone()
    {
        static OcrWord W(string text, float x, float y, float w = 120f) => new()
        {
            Text = text,
            Confidence = 0.95f,
            BoundingBox = new BoundingBox { X = x, Y = y, Width = w, Height = 24f },
        };

        // Slight tilt pushes the rightmost "TOTAL" column header onto the next Y cluster below "CANT PVP UNI DSCTO".
        var words = new List<OcrWord>
        {
            W("Farmacias Medicity", 150, 40, 400),
            W("CANT", 40, 220, 70), W("PVP UNI", 220, 220, 100), W("DSCTO", 430, 222, 90),
            W("TOTAL", 650, 250, 90),
            W("12", 40, 300, 40), W("0.5900", 220, 302, 90), W("0.0000", 430, 304, 90), W("7.0800", 650, 306, 90),
            W("DOLORGESIC CAP BLD 600MG CAJ*20", 40, 345, 420),
            W("SUBTOTAL", 40, 440, 140), W("7.0800", 650, 440, 100),
            W("TOTAL", 40, 500, 100), W("7.08", 650, 500, 90),
        };

        var r = new Pine.Infrastructure.Ai.Extraction.HeuristicFieldExtractor().ExtractFields(words);
        r.LineItems!.Where(i => i.Kind == LineItemKind.Product).Should().ContainSingle(i =>
            i.Description == "DOLORGESIC CAP BLD 600MG CAJ*20" && i.TotalPrice == 7.0800m);
    }

    [Fact]
    public void Scoreboard()
    {
        int merchant = 0, date = 0, total = 0, tax = 0, taxDocs = 0;
        var sb = new StringBuilder();
        foreach (var f in SpanishReceiptCorpus.All)
        {
            var r = Run(f);
            var m = Key(r.Merchant) == Key(f.Merchant);
            var d = r.Date?.ToString("yyyy-MM-dd", CultureInfo.InvariantCulture) == f.Date;
            var t = r.TotalAmount == f.Total;
            merchant += m ? 1 : 0;
            date += d ? 1 : 0;
            total += t ? 1 : 0;
            if (f.Tax is not null)
            {
                taxDocs++;
                tax += TaxOf(r) == f.Tax ? 1 : 0;
            }

            sb.AppendLine(CultureInfo.InvariantCulture, $"{f.Name,-34} merchant={(m ? "ok" : "X")} date={(d ? "ok" : "X")} total={(t ? "ok" : "X " + r.TotalAmount)} tax={TaxOf(r)}");
        }

        var n = SpanishReceiptCorpus.All.Length;
        output.WriteLine(sb.ToString());
        output.WriteLine($"SCOREBOARD docs={n} merchant={merchant}/{n} date={date}/{n} total={total}/{n} tax={tax}/{taxDocs}");
    }
}
