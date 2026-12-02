"""Procedural receipt generator (stdlib only) + PP-OCRv5-style noise injector.

Emits the processed schema used by the converters (<out>/labels/<id>.json):
  words: [{text, box[x0,y0,x1,y1], label (BIO over MERCHANT/DATE/TOTAL/TAX), row, item_id?}]
  ground_truth: {MERCHANT, DATE (ISO), TOTAL, TAX} as strings, fields_available
  line_items: [{name, qty, unit_price, price, kind, rows:[row ids], n_rows, price_num}]
  sub_total: {subtotal, discount, tax, tip}       (printed strings)
  accounting: canonical decimals {subtotal, discount, tax, tax_included, tip, total}
Accounting identity (exact, by construction, Decimal arithmetic):
  sum(line prices) - discount + (tax if not tax_included else 0) + tip == total
  (item-level discount lines are line items with kind="discount" and a negative price_num)

Deterministic: doc i depends only on (seed, i, noise, hard, vocab_split, split_seed), never on --n.
Layout families: 'receipt' (narrow thermal strip, above) and 'invoice' (A4-like / wide table pages: company header,
Bill To / Ship To / meta blocks, a header+columns TABLE in varied orders, right-aligned totals block, terms footer,
signature scribbles, Ecuador-style FACTURA with RUC lines). `generate(layouts=...)`: receipt | invoice | mixed (default,
INVOICE_SHARE of the docs are invoices). Both families can be rendered "OCR-style" (see `_ocr_style`): phrase-level boxes,
truncated words, merged neighbours, token DROPOUT (recall 60-95%), phone-photo rotation/keystone/jitter. The ground
truth (GT line_items / accounting / ground_truth) is ALWAYS the complete page: words the OCR dropped are missing from
`words` but still in the GT, so the evaluator penalises them. Per-doc `ocr` holds the info and `ocr_recall_ceiling`
(share of GT items whose price/qty/name boxes all survived = upper bound of line-item recall for ANY model).
Locales: EC (SRI: 2-row items, 4-decimal unit prices, IVA 15%), CO, MX, CL, PE, ES (es);
         US, UK, CA (en).

Product vocabulary (v2): a programmatic lexicon per language (heads x modifiers x sizes x brands, see
`lexicon()`), nine categories (supermarket, fresh, pharmacy, home, menu, hardware, apparel, electronics, bakery,
fuel/convenience, services) plus regional heads (Ecuador/SRI, LatAm, Spain, US, UK, CA). Rendered with printer
style variations (uppercase thermal, accents dropped, abbreviations, truncation, EAN/alnum SKU codes, digits/%).

Vocabulary hold-out (`vocab_split`): every product HEAD word (first word of a head, e.g. QUESO) is assigned to
'train' or 'dev' by a seeded hash (exactly ~15% dev). generate(..., vocab_split='train') only prints products whose
head is in the train set, 'dev' only dev heads, 'all' (default) everything. Every printed product name contains
its head word, and head words / modifiers / brands are disjoint sets, hence train and dev product NAMES are
disjoint by construction (guarded again per printed name, see _name_ok).
"""
from __future__ import annotations

import argparse
import functools
import hashlib
import json
import math
import random
import re
import unicodedata
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

W, CW, RH = 400, 9, 30  # page width, char width, row pitch (px)
RIGHT = 385

# dp = money decimals, udp = unit-price decimals
LOCALES = {
    "EC": dict(lang="es", dp=2, udp=4, dec=".", thou=",", sym="$", rates=[Decimal("0.15")], incl=False,
               tax="IVA", idl="RUC", digits=13, dfmt="dmy", two_row=0.7, w=3, region="ec"),
    "CO": dict(lang="es", dp=0, udp=0, dec=",", thou=".", sym="$", rates=[Decimal("0.19")], incl=True,
               tax="IVA", idl="NIT", digits=9, dfmt="dmy", two_row=0.0, w=1, region="latam"),
    "MX": dict(lang="es", dp=2, udp=2, dec=".", thou=",", sym="$", rates=[Decimal("0.16")], incl=True,
               tax="IVA", idl="RFC", digits=12, dfmt="dmy", two_row=0.0, w=1, region="latam"),
    "CL": dict(lang="es", dp=0, udp=0, dec=",", thou=".", sym="$", rates=[Decimal("0.19")], incl=True,
               tax="IVA", idl="RUT", digits=8, dfmt="dmy", two_row=0.0, w=1, region="latam"),
    "PE": dict(lang="es", dp=2, udp=2, dec=".", thou=",", sym="S/", rates=[Decimal("0.18")], incl=False,
               tax="IGV", idl="RUC", digits=11, dfmt="dmy", two_row=0.0, w=1, region="latam"),
    "ES": dict(lang="es", dp=2, udp=2, dec=",", thou=".", sym="", rates=[Decimal("0.21"), Decimal("0.10")],
               incl=True, tax="IVA", idl="NIF", digits=8, dfmt="dmy", two_row=0.0, w=1, region="es"),
    "US": dict(lang="en", dp=2, udp=2, dec=".", thou=",", sym="$",
               rates=[Decimal("0.06"), Decimal("0.07"), Decimal("0.0825"), Decimal("0.0975")], incl=False,
               tax="TAX", idl="", digits=0, dfmt="mdy", two_row=0.0, w=1, region="us"),
    "UK": dict(lang="en", dp=2, udp=2, dec=".", thou=",", sym="£", rates=[Decimal("0.20")], incl=True,
               tax="VAT", idl="VAT NO", digits=9, dfmt="dmy", two_row=0.0, w=1, region="uk"),
    "CA": dict(lang="en", dp=2, udp=2, dec=".", thou=",", sym="$", rates=[Decimal("0.05"), Decimal("0.13")],
               incl=False, tax="GST", idl="", digits=0, dfmt="ymd", two_row=0.0, w=1, region="ca"),
}
LOCALE_KEYS = sorted(LOCALES)

SHOP_ES = ["SUPERMAXI", "MEDICITY", "TUTI", "LA FAVORITA", "FARMACIA SANA", "TIENDA DON PEPE", "PANADERIA LUNA",
           "MERCADO CENTRAL", "COMISARIATO SUR", "BODEGA NORTE", "ABARROTES LA ESQUINA", "DROGUERIA VIDA"]
SHOP_EN = ["FRESH MART", "CORNER STORE", "BLUE DINER", "GREEN GROCER", "CITY PHARMACY", "MAPLE CAFE",
           "OAK MARKET", "HARBOR DELI", "PRIME FOODS", "SUNRISE BAKERY", "RIVER HARDWARE", "METRO WINE"]
SHOP_TYPE_ES = ["SUPERMERCADO", "FARMACIA", "FERRETERIA", "PANADERIA", "RESTAURANTE", "TIENDA", "DROGUERIA",
                "MINIMARKET", "LIBRERIA", "GASOLINERA", "CAFETERIA", "BODEGA", "ALMACEN", "BOUTIQUE"]
SHOP_TYPE_EN = ["MARKET", "PHARMACY", "HARDWARE", "BAKERY", "GRILL", "STORE", "DELI", "CAFE", "BOOKS", "FUEL",
                "KITCHEN", "OUTLET", "SUPPLY", "BOUTIQUE"]
SUFFIX = ["S.A.", "CIA. LTDA.", "S.A.S.", "LTDA", "INC", "LTD", "CO", ""]
STREETS_ES = ["AV. AMAZONAS", "CALLE 10", "CARRERA 7", "AV. REFORMA", "CALLE MAYOR", "AV. LIBERTAD",
              "AV. 6 DE DICIEMBRE", "JR. LIMA", "PASEO DEL PRADO", "AV. SIMON BOLIVAR"]
STREETS_EN = ["MAIN ST", "HIGH ST", "OAK AVE", "KING ST W", "ELM RD", "BROADWAY", "STATION RD", "MAPLE DR"]

L = {  # label text per language
    "es": dict(qty="CANT", desc="DESCRIPCION", unit="P.UNIT", tot="TOTAL", sub="SUBTOTAL", disc="DESCUENTO",
               tip="PROPINA", total="TOTAL", cash="EFECTIVO", change="CAMBIO", date="FECHA:", kg="KG"),
    "en": dict(qty="QTY", desc="ITEM", unit="PRICE", tot="AMT", sub="SUBTOTAL", disc="DISCOUNT",
               tip="TIP", total="TOTAL", cash="CASH", change="CHANGE", date="DATE:", kg="KG"),
}

# ---------------------------------------------------------------- product lexicon data
# Head spec: "HEAD" | "HEAD=ABBR" (single word heads only) ; trailing "*" = sold by weight.
# The FIRST word of a head is its split key.  Words may carry accents (printers/OCR often drop them).


def _L(s: str) -> list[str]:
    return [x.strip() for x in s.split(",") if x.strip()]


CATS = {
    "es": {
        "super": dict(w=28, sizes=_L("500G,1KG,2KG,250G,1L,2L,3L,750ML,500ML,355ML,1.5L,X6,X12,X4,12OZ,16OZ,1LB,200G,"
                                     "400G,900G,125G,330ML,946ML,5KG,X24,1.25L"),
                      mods=_L("INTEGRAL=INTEG.,LIGHT,DESCREMADA=DESCR.,ENTERA,DESLACTOSADA=DESLACT.,ORGÁNICO=ORG.,"
                              "NATURAL=NAT.,FRESCO,MADURO,VERDE,BLANCO,NEGRO,MOLIDO,2%,0%,3EN1,FAMILIAR=FAM.,GRANDE,"
                              "MEDIANO,PEQUEÑO,ECONÓMICO,PREMIUM,CLÁSICO,SELECTO,CRIOLLO,AHUMADO,CONGELADO=CONG.,"
                              "DULCE,PICANTE,ENRIQUECIDO=ENRIQ.,VITAMINIZADO,50%,CERO,MINI,JUMBO,TRADICIONAL=TRAD.,"
                              "SELECCIÓN,GOURMET,AL VACÍO,SIN GLUTEN,SIN LACTOSA,EXTRA,SUAVE,FUERTE,TOSTADO"),
                      heads=_L("ARROZ*=ARR,LECHE=LCH,PAN=PAN,QUESO=QSO,POLLO,CARNE MOLIDA*,CEBOLLA*,TOMATE*,ACEITE,"
                               "AZÚCAR=AZUC,HUEVOS=HVOS,GASEOSA=GAS.,AGUA,CAFÉ,ATÚN,FIDEOS,PAPAS*,YOGURT=YOG,"
                               "GALLETAS=GALL.,SAL,HARINA,MANTEQUILLA=MANT.,JUGO,CERVEZA=CERV.,LENTEJAS,FRÉJOL,MAÍZ,"
                               "AVENA,CEREAL,JAMÓN=JAM,SALCHICHA,MORTADELA,MARGARINA,MAYONESA,KÉTCHUP,MOSTAZA,"
                               "VINAGRE,SALSA SOYA,PLÁTANO*,BANANO*,MANZANA*,NARANJA*,LIMÓN*,FRESA*,UVAS*,PERA*,PIÑA*,"
                               "MANGO*,AGUACATE*,ZANAHORIA*,LECHUGA*,PEPINO*,PIMIENTO*,AJO*,BRÓCOLI*,COLIFLOR*,"
                               "ESPINACA*,PESCADO*,CAMARÓN*,CALAMAR*,TOCINO*,LOMO*,COSTILLA*,CHULETA*,BISTEC*,"
                               "HELADO,GELATINA,FLAN,CHOCOLATE=CHOC.,CARAMELOS,CHICLES,NACHOS,MANÍ,ALMENDRAS,"
                               "MERMELADA,MIEL,ENERGIZANTE,TÉ,AGUARDIENTE,VINO,RON,WHISKY,VODKA,TEQUILA,CREMA DE LECHE,"
                               "ATOL,SARDINAS,CHAMPIÑONES,ARVEJAS,CHOCLO,REMOLACHA*,PEREJIL,CILANTRO,ORÉGANO,CANELA,"
                               "COMINO,PIMIENTA,ESPAGUETI,MACARRONES,TALLARINES,POLVO HORNEAR,LEVADURA,GRANOLA,PASAS,"
                               "COCO,SANDÍA*,MELÓN*,PAPAYA*,KIWI*,DURAZNO*,CEREZAS*,ARÁNDANOS,NUECES,PISTACHOS,"
                               "TORTILLAS,TOSTADAS,CHIFLES,PALOMITAS,COLA,LIMONADA,KÉFIR,REQUESÓN,RICOTA,MOZZARELLA,"
                               "PARMESANO,GOUDA,CHEDDAR")),
        "pharma": dict(w=7, sizes=_L("500MG,400MG,20TAB,X10,120ML,100ML,30CAP,50G,X20,10MG,850MG,1G,60ML,X30,200ML"),
                       mods=_L("GENÉRICO=GEN.,FORTE,PEDIÁTRICO,ADULTOS,JARABE,TABLETAS,CÁPSULAS,GOTAS,CREMA,GEL,"
                               "EFERVESCENTE,MASTICABLE,SIN AZÚCAR,NOCHE,DÍA,PLUS,MAX,NIÑOS,BEBÉ"),
                       heads=_L("PARACETAMOL=PARAC.,IBUPROFENO=IBUPR.,AMOXICILINA,ASPIRINA,VITAMINA,ALCOHOL,"
                                "ALGODÓN,GASAS,CURITAS,JERINGA,TERMÓMETRO,MASCARILLA,ANTIBACTERIAL,JARABE TOS,"
                                "PASTILLAS,PROTECTOR SOLAR,REPELENTE,PAÑALES,TOALLAS HIGIÉNICAS,CEPILLO DENTAL,"
                                "PASTA DENTAL,ENJUAGUE BUCAL,DESODORANTE,LOSARTÁN,OMEPRAZOL,LORATADINA,DICLOFENACO,"
                                "SUERO ORAL,ANTIGRIPAL,COLIRIO,VENDAS,ELECTROLITOS,ZINC,CALCIO,OMEGA,MULTIVITAMÍNICO,"
                                "METFORMINA,ATORVASTATINA,LEVOTIROXINA,AZITROMICINA,CIPROFLOXACINO,CLOTRIMAZOL,"
                                "HIDROCORTISONA,BUSCAPINA,DIPIRONA,NAPROXENO,PROBIÓTICO,COLÁGENO,CREMA FACIAL,"
                                "AGUA OXIGENADA,YODO,TENSIÓMETRO,GLUCÓMETRO,TIRAS REACTIVAS,PRESERVATIVOS,"
                                "ANTICONCEPTIVO,TEST EMBARAZO,LENTES")),
        "home": dict(w=8, sizes=_L("500ML,1L,2L,3L,X6,X12,X4,750G,1KG,2KG,900ML,X100,X50,250ML,4L"),
                     mods=_L("LIQUIDO,EN POLVO,SUAVE,FRESCO,LIMÓN,LAVANDA,ULTRA,CONCENTRADO=CONC.,FAMILIAR,"
                             "HIPOALERGÉNICO,ANTIBACTERIAL,DOBLE HOJA,TRIPLE HOJA,BIODEGRADABLE=BIODEG.,PREMIUM,"
                             "ECONÓMICO,GRANDE,MEDIANO,MULTIUSO,PERFUMADO"),
                     heads=_L("JABÓN=JAB,SHAMPOO=SHAM.,ACONDICIONADOR,DETERGENTE=DET.,SUAVIZANTE,LIMPIADOR,CLORO,"
                              "ESPONJA,ESCOBA,TRAPEADOR,FUNDAS,SERVILLETAS,PAPEL HIGIÉNICO,PAPEL TOALLA,"
                              "BOLSAS BASURA,DESINFECTANTE,LAVAVAJILLAS,AMBIENTADOR,VELAS,FÓSFOROS,PILAS,FOCO,"
                              "JABÓN LÍQUIDO,ESTROPAJO,GUANTES LATEX,RECOGEDOR,BALDE,PERCHAS,GANCHOS,BOMBILLO,"
                              "INSECTICIDA,QUITAMANCHAS,BLANQUEADOR,LIMPIAVIDRIOS,CEPILLO,ESCURRIDOR,PAPEL ALUMINIO,"
                              "FILM,TAPERS,VASOS PLÁSTICOS,PLATOS DESECHABLES,CUCHARAS DESECHABLES,CARBÓN,ENCENDEDOR,"
                              "CREMA CORPORAL,LOCIÓN,GEL CABELLO,TINTE,RASTRILLOS,ESPUMA AFEITAR,TOALLITAS,"
                              "HILO DENTAL,COTONETES,ALMOHADA,SÁBANAS,TOALLA DUCHA")),
        "menu": dict(w=14, sizes=_L("GRANDE,MEDIANO,PEQUEÑO,PERSONAL,FAMILIAR,X2,X4,1/2,XL,JUMBO,250G,300G,500ML,1L"),
                     mods=_L("DE POLLO,DE CARNE,DE CAMARÓN,VEGETARIANO,ESPECIAL,DE LA CASA,MIXTO,CON PAPAS,"
                             "A LA PARRILLA,FRITO,AL AJILLO,CASERO,PICANTE,SUPREMA,CLÁSICA,COMBO,EJECUTIVO=EJEC.,"
                             "DEL DÍA,BBQ,CON QUESO,DOBLE,SENCILLO,LIGHT,MARINERA"),
                     heads=_L("HAMBURGUESA=HAMB.,PIZZA,TACOS,BURRITO,QUESADILLA,ALITAS,SOPA,CALDO,SANDWICH,"
                              "PERRO CALIENTE,LASAÑA,FILETE,PARRILLADA,ALMUERZO,DESAYUNO,COMBO,CEVICHE,ENSALADA,"
                              "BANDEJA,CAZUELA,TORTILLA ESPAÑOLA,PAELLA,TAPAS,BOCADILLO,CHURRASCO,MILANESA,"
                              "ASADO,CHORIPÁN,NUGGETS,WRAP,SUSHI,ROLL,NIGIRI,RAMEN,FAJITAS,ENCHILADAS,NACHOS CON QUESO,"
                              "POSTRE,TIRAMISÚ,CHEESECAKE,BROWNIE,CAFÉ AMERICANO,CAPUCHINO,LATTE,EXPRESO,"
                              "LIMONADA FRAPPE,BATIDO,MALTEADA,CÓCTEL,MARGARITA,MOJITO,CAIPIRINHA,SANGRÍA,"
                              "PICADA,CROQUETAS,PATACONES,LOMITO,CHICHARRÓN,FRITADA,HORNADO,GUATITA,LOCRO,"
                              "ENCEBOLLADO,SECO,CAZUELA MARINERA,ARROZ MARINERO,SOPA AZTECA,POZOLE,MONDONGO,"
                              "SANCOCHO,AJIACO,BANDEJA PAISA,PABELLÓN,CHAUFA,LOMO SALTADO,TALLARÍN SALTADO")),
        "hardware": dict(w=6, sizes=_L("1/2\",3/4\",10MM,2M,5M,1GAL,1/4GL,X100,X50,8MM,3M,25KG,50KG,1L,4L,X10"),
                         mods=_L("GALVANIZADO,INOXIDABLE,PVC,ACERO,PLÁSTICO,NEGRO,BLANCO,ROJO,GRUESO,FINO,"
                                 "INDUSTRIAL,DOMÉSTICO,PROFESIONAL,RESISTENTE,ADHESIVO,LED,15W,40W,AUTOROSCANTE"),
                         heads=_L("MARTILLO,CLAVOS,TORNILLOS,CINTA,PINTURA,BROCHA,CEMENTO,ALAMBRE,TUBO,CODO,LLAVE,"
                                  "CANDADO,CABLE ELÉCTRICO,INTERRUPTOR,EXTENSIÓN,SILICONA,PEGAMENTO,LIJA,"
                                  "DISCO CORTE,GUANTES,CINTA MÉTRICA,NIVEL,PALA,TALADRO,BROCAS,ALICATE,DESTORNILLADOR,"
                                  "SIERRA,SERRUCHO,RODILLO,THINNER,BARNIZ,MASILLA,YESO,ARENA,LADRILLO,TEJA,PLANCHA,"
                                  "MANGUERA,REGADERA,GRIFO,SIFÓN,TAPÓN,TEFLÓN,ABRAZADERA,BISAGRA,CERRADURA,PICAPORTE,"
                                  "ESCUADRA,FLEXÓMETRO,CARRETILLA,PICO,AZADÓN,TIJERAS PODAR,FUNDA CEMENTO")),
        "apparel": dict(w=5, sizes=_L("S,M,L,XL,XXL,UNI,XS,CH,GDE"),
                        mods=_L("ALGODÓN,DEPORTIVA,CASUAL,NEGRO,AZUL,ROJO,BLANCO,GRIS,MANGA LARGA,MANGA CORTA,"
                                "SLIM,CLÁSICO,INVIERNO,VERANO,KIDS,DAMA,CABALLERO=CAB.,UNISEX,ESTAMPADO,LISO"),
                        heads=_L("CAMISETA,PANTALÓN,JEAN,BLUSA,VESTIDO,CHAQUETA,ZAPATOS,ZAPATILLAS,MEDIAS,BOXER,"
                                 "SUDADERA,GORRA,CINTURÓN,BUFANDA,SANDALIAS,BOLSO,MOCHILA,FALDA,SHORT,POLERA,"
                                 "ABRIGO,CHOMPA,BUZO,LEGGINS,BRASIER,PIJAMA,CORBATA,CAMISA,SOMBRERO,GUANTES INVIERNO,"
                                 "CALCETINES,CHANCLAS,BOTAS,MOCASINES,TENIS,JOGGER,OVEROL,TRAJE,CHALECO,PONCHO")),
        "electronics": dict(w=4, sizes=_L("1M,2M,64GB,128GB,5V,20W,10000MAH,32GB,256GB,USB-C,3M,X2,15W,65W"),
                            mods=_L("NEGRO,BLANCO,INALÁMBRICO,RÁPIDO,PORTÁTIL,BLUETOOTH,ORIGINAL,UNIVERSAL,"
                                    "PREMIUM,GAMER,HD,4K,RECARGABLE,TRENZADO,MAGNÉTICO"),
                            heads=_L("CARGADOR,AUDÍFONOS,MOUSE,TECLADO,MEMORIA,PARLANTE,BATERÍA,FUNDA CELULAR,"
                                     "PROTECTOR PANTALLA,MONITOR,LAPTOP,ROUTER,ADAPTADOR,SMARTWATCH,POWERBANK,WEBCAM,"
                                     "TABLET,IMPRESORA,TINTA,TÓNER,DISCO DURO,PENDRIVE,HUB USB,SOPORTE,TRÍPODE,CÁMARA,"
                                     "CONSOLA,CONTROL REMOTO,DIADEMA,MICRÓFONO,SWITCH,CABLE HDMI,CABLE USB,TELEVISOR,"
                                     "RADIO,LINTERNA,CALCULADORA,AURICULARES")),
        "bakery": dict(w=7, sizes=_L("X6,X12,500G,UNIDAD,X4,250G,X3,1KG,X10"),
                       mods=_L("INTEGRAL=INTEG.,DE DULCE,DE SAL,RELLENO,DE CHOCOLATE,GLASEADO,FRESCO,ARTESANAL=ARTES.,"
                               "DE MANTEQUILLA,CON AJONJOLÍ,GRANDE,PEQUEÑO,MINI,DE MAÍZ,DE YUCA,TIERNO,CRUJIENTE"),
                       heads=_L("CROISSANT,EMPANADA,PASTEL,TORTA,DONA,PAN FRANCÉS,PAN DE YEMA,PAN DE MOLDE,BAGUETTE,"
                                "CIABATTA,BRIOCHE,CUPCAKE,MUFFIN,GALLETA CASERA,ALFAJOR,CHURROS,MEDIALUNAS,PANDEBONO,"
                                "ROSCA,BIZCOCHO,PIONONO,TARTALETA,MILHOJAS,ECLAIR,PASTELITO,ROLES,ENROLLADO,"
                                "HOJALDRE,TRENZA,BUÑUELO,HOGAZA,POLVORÓN,ROSQUILLA,CANASTILLA,EMPANADITA,"
                                "PAN DE CHOCLO,PAN DE ALMIDÓN,PAN DE AGUA")),
        "fuel": dict(w=5, sizes=_L("GAL,5GAL,10GAL,15GAL,20L,500ML,1L,12OZ,16OZ,X2"),
                     mods=_L("EXTRA,SÚPER,PREMIUM,REGULAR,GRANDE,MEDIANO,CALIENTE,FRÍO,SIN AZÚCAR,CON GAS,SIN GAS,"
                             "15W40,20W50,10W30,SINTÉTICO,MINERAL"),
                     heads=_L("GASOLINA,DIÉSEL,ECOPAÍS,GLP,HOT DOG,CAFÉ SOLO,AGUA EMBOTELLADA,SNACK,BARRA ENERGÉTICA,"
                              "LUBRICANTE,REFRIGERANTE,ADITIVO,LIMPIAPARABRISAS,AMBIENTADOR AUTO,PRESTONE,"
                              "FILTRO,ESCOBILLAS,CIGARRILLOS,ENCENDEDOR GAS,PERIÓDICO,REVISTA,RECARGA SALDO,"
                              "TARJETA REGALO,HIELO,TAMAL,EMPANADA DE VIENTO,SALCHIPAPA,GOLOSINAS,CHICLE MENTA")),
        "services": dict(w=6, sizes=_L("1H,30MIN,X1,MES,DÍA,X2,1KG,UNIDAD,PAR,PAG,HOJA"),
                         mods=_L("BÁSICO,COMPLETO,EXPRESS,PREMIUM,ESTÁNDAR,DOMICILIO,A4,COLOR,B/N,ANUAL,MENSUAL,"
                                 "ADICIONAL,URGENTE,GENERAL,ESPECIALIZADO"),
                         heads=_L("CORTE CABELLO,MANICURE,PEDICURE,LAVADO AUTO,PLANCHADO,INTERNET,PARQUEO,"
                                  "ESTACIONAMIENTO,FOTOCOPIA,IMPRESIÓN,ANILLADO,TAXI,CONSULTA,REVISIÓN,MANTENIMIENTO,"
                                  "INSTALACIÓN,REPARACIÓN,ALQUILER,TINTORERÍA,LAVANDERÍA,MASAJE,DEPILACIÓN,TRÁMITE,"
                                  "PEAJE,GRÚA,CERRAJERÍA,AFINAMIENTO,ALINEACIÓN,ENTRADA CINE,BOLETO,MEMBRESÍA,CLASE,"
                                  "CURSO,TUTORÍA,PLOTEO,LAMINADO,ESCANEO,TRADUCCIÓN,NOTARIZACIÓN")),
    },
    "en": {
        "super": dict(w=28, sizes=_L("500G,1KG,2KG,250G,1L,2L,12OZ,16OZ,1LB,2LB,5LB,32OZ,64OZ,6PK,12PK,24PK,1GAL,1/2GAL,"
                                     "18CT,12CT,8OZ,10.5OZ,15OZ,20OZ,750ML,355ML"),
                      mods=_L("WHOLE WHEAT=WHL WHT,LOW FAT,SKIM,ORGANIC=ORG,NATURAL=NAT,FRESH,RIPE,GREEN,WHITE,BROWN,"
                              "GROUND,2%,0%,3IN1,FAMILY,LARGE,MEDIUM,SMALL,VALUE,PREMIUM,CLASSIC=CLSC,SELECT,SMOKED,"
                              "FROZEN=FRZ,SWEET,SPICY,ENRICHED,FORTIFIED,50%,ZERO,MINI,JUMBO,TRADITIONAL,GOURMET,"
                              "GLUTEN FREE,LACTOSE FREE,EXTRA,MILD,BOLD,ROASTED,SALTED,UNSALTED,CRUNCHY,CREAMY,"
                              "ITALIAN,MEXICAN,HONEY,SUGAR FREE,LITE"),
                      heads=_L("MILK=MLK,BREAD,EGGS,CHEESE=CHS,CHICKEN=CHKN,BEEF*,ONION*,TOMATO*,OIL,SUGAR,RICE*,"
                               "SODA,WATER,COFFEE=COF,TUNA,PASTA,POTATO*,YOGURT=YOG,COOKIES=CKS,SALT,FLOUR,BUTTER=BTR,"
                               "JUICE=JCE,BEER,LENTILS,BEANS,CORN,OATMEAL,CEREAL=CRL,HAM,SAUSAGE,BOLOGNA,MARGARINE,"
                               "MAYONNAISE=MAYO,KETCHUP,MUSTARD,VINEGAR,SOY SAUCE,BANANA*,APPLE*,ORANGE*,LEMON*,"
                               "STRAWBERRY*,GRAPES*,PEAR*,PINEAPPLE*,MANGO*,AVOCADO*,CARROT*,LETTUCE*,CUCUMBER*,"
                               "PEPPER*,GARLIC*,BROCCOLI*,CAULIFLOWER*,SPINACH*,FISH*,SHRIMP*,SQUID*,BACON*,PORK*,"
                               "RIBS*,STEAK*,ICE CREAM,GELATIN,PUDDING,CANDY,GUM,CHIPS,NUTS,ALMONDS,JAM,SYRUP,"
                               "ENERGY DRINK,TEA,VODKA,WINE,RUM,WHISKEY,TEQUILA,GIN,CREAM,SARDINES,MUSHROOMS,PEAS,"
                               "BEETS*,PARSLEY,CILANTRO,OREGANO,CINNAMON,CUMIN,PAPRIKA,SPAGHETTI,MACARONI,NOODLES,"
                               "BAKING POWDER,YEAST,GRANOLA,RAISINS,COCONUT,WATERMELON*,MELON*,PAPAYA*,KIWI*,PEACH*,"
                               "CHERRIES*,BLUEBERRIES,WALNUTS,PISTACHIOS,TORTILLAS,CRACKERS,POPCORN,LEMONADE,KEFIR,"
                               "COTTAGE CHEESE,RICOTTA,MOZZARELLA,PARMESAN,GOUDA,CHEDDAR,BAGELS,PRETZELS,HUMMUS,SALSA,"
                               "PICKLES,OLIVES,TOFU,HOTDOGS,TURKEY*,LAMB*,SALMON*,COD*,CRAB*,LOBSTER*,CELERY*,"
                               "CABBAGE*,ZUCCHINI*,SQUASH*,PUMPKIN*,RADISH*,KALE*,ASPARAGUS*,EGGPLANT*")),
        "pharma": dict(w=7, sizes=_L("500MG,200MG,100CT,50CT,30CT,8OZ,4OZ,120ML,1OZ,20CT,10MG,325MG,60CT,2OZ,12HR"),
                       mods=_L("GENERIC=GEN,EXTRA STRENGTH,CHILDRENS,ADULT,SYRUP,TABLETS,CAPSULES,DROPS,CREAM,GEL,"
                               "CHEWABLE,SUGAR FREE,NIGHT,DAY,PLUS,MAX,KIDS,INFANT,NASAL,COLD FLU"),
                       heads=_L("ACETAMINOPHEN=ACETAM,IBUPROFEN=IBUPRO,AMOXICILLIN,ASPIRIN,VITAMIN,RUBBING ALCOHOL,"
                                "COTTON BALLS,GAUZE,BANDAGES,SYRINGE,THERMOMETER,FACE MASK,SANITIZER,COUGH SYRUP,"
                                "LOZENGES,SUNSCREEN,BUG SPRAY,DIAPERS,PADS,TOOTHBRUSH,TOOTHPASTE,MOUTHWASH,DEODORANT,"
                                "LOSARTAN,OMEPRAZOLE,LORATADINE,DICLOFENAC,ELECTROLYTE,ANTACID,EYE DROPS,ZINC,CALCIUM,"
                                "OMEGA3,MULTIVITAMIN,METFORMIN,ATORVASTATIN,AZITHROMYCIN,CLOTRIMAZOL,HYDROCORTISONE,"
                                "PROBIOTIC,COLLAGEN,FACE CREAM,PEROXIDE,IODINE,BLOOD PRESSURE MONITOR,GLUCOSE STRIPS,"
                                "CONDOMS,PREGNANCY TEST,CONTACT SOLUTION,LIP BALM,ALLERGY RELIEF,MELATONIN,FLOSS,"
                                "BAND AID,EPSOM,HEATING PAD,COLD PACK")),
        "home": dict(w=8, sizes=_L("16OZ,32OZ,64OZ,100OZ,6CT,12CT,24CT,1LB,5LB,18CT,48CT,2PK,4PK,30CT,100CT"),
                     mods=_L("LIQUID,POWDER,GENTLE,FRESH,LEMON,LAVENDER,ULTRA,CONCENTRATED,FAMILY,HYPOALLERGENIC,"
                             "ANTIBACTERIAL,DOUBLE ROLL,MEGA ROLL,BIODEGRADABLE,PREMIUM,VALUE,LARGE,MEDIUM,"
                             "ALL PURPOSE,SCENTED,UNSCENTED"),
                     heads=_L("SOAP=SP,SHAMPOO=SHMP,CONDITIONER,LAUNDRY DETERGENT,FABRIC SOFTENER,CLEANER,BLEACH,"
                              "SPONGE,BROOM,MOP,TRASH BAGS,NAPKINS,TOILET PAPER=TP,PAPER TOWELS,DISINFECTANT,"
                              "DISH SOAP,AIR FRESHENER,CANDLES,MATCHES,BATTERIES,LIGHT BULB,HAND SOAP,SCOURING PAD,"
                              "DUSTPAN,BUCKET,HANGERS,CLOTHESPINS,INSECTICIDE,STAIN REMOVER,GLASS CLEANER,SCRUB BRUSH,"
                              "SQUEEGEE,ALUMINUM FOIL,PLASTIC WRAP,FOOD STORAGE,CUPS,PAPER PLATES,PLASTIC FORKS,"
                              "CHARCOAL,LIGHTER,BODY LOTION,HAIR GEL,HAIR DYE,RAZORS,SHAVING CREAM,WIPES,COTTON SWABS,"
                              "PILLOW,SHEETS,BATH TOWEL,DRYER SHEETS,FLOOR CLEANER,DRAIN OPENER")),
        "menu": dict(w=14, sizes=_L("LARGE,MEDIUM,SMALL,REGULAR,FAMILY,X2,X4,HALF,XL,JUMBO,12OZ,16OZ,20OZ,6PC,10PC,"
                                    "SIDE,DOUBLE"),
                     mods=_L("CHICKEN,BEEF,SHRIMP,VEGGIE,SPECIAL,HOUSE,MIXED,WITH FRIES,GRILLED,FRIED,GARLIC,"
                             "HOMEMADE,SPICY,SUPREME,CLASSIC,COMBO,LUNCH,OF THE DAY,BBQ,CHEESY,DOUBLE,SINGLE,LITE,"
                             "BUFFALO,TERIYAKI,CAJUN,HONEY MUSTARD,RANCH"),
                     heads=_L("BURGER,PIZZA,TACOS,BURRITO,QUESADILLA,WINGS,SOUP,BROTH,SANDWICH,HOT DOG,LASAGNA,"
                              "FILET,PLATTER,LUNCH SPECIAL,BREAKFAST,CEVICHE,CAESAR SALAD,GARDEN SALAD,BOWL,CASSEROLE,"
                              "PAELLA,TAPAS,PANINI,BRISKET,CUTLET,ROAST,SLIDERS,NUGGETS,WRAP,SUSHI ROLL,NIGIRI,"
                              "RAMEN,FAJITAS,ENCHILADAS,DESSERT,TIRAMISU,CHEESECAKE,BROWNIE,AMERICANO,CAPPUCCINO,"
                              "LATTE,ESPRESSO,FRAPPE,SMOOTHIE,MILKSHAKE,COCKTAIL,MARGARITA,MOJITO,SANGRIA,"
                              "APPETIZER,FRIES,ONION RINGS,MOZZARELLA STICKS,NACHOS SUPREME,POUTINE,FISH AND CHIPS,"
                              "CLUB SANDWICH,PHILLY,MEATBALL SUB,PANCAKES,WAFFLES,OMELETTE,FRENCH TOAST,BAGEL SANDWICH,"
                              "PASTA PRIMAVERA,CARBONARA,ALFREDO,PAD THAI,CURRY,KEBAB,GYRO,FALAFEL,PITA,POKE")),
        "hardware": dict(w=6, sizes=_L("1/2\",3/4\",10MM,6FT,10FT,1GAL,1QT,X100,X50,8MM,25LB,50LB,1/4\",5/16\",12FT"),
                         mods=_L("GALVANIZED,STAINLESS,PVC,STEEL,PLASTIC,BLACK,WHITE,RED,HEAVY DUTY,FINE,"
                                 "INDUSTRIAL,HOUSEHOLD,PROFESSIONAL,ADHESIVE,LED,60W,40W,SELF TAPPING,EXTERIOR,INTERIOR"),
                         heads=_L("HAMMER,NAILS,SCREWS,DUCT TAPE,PAINT,PAINT BRUSH,CEMENT,WIRE,PIPE,ELBOW,WRENCH,"
                                  "PADLOCK,ELECTRICAL CABLE,SWITCH PLATE,EXTENSION CORD,CAULK,GLUE,SANDPAPER,"
                                  "CUTTING DISC,WORK GLOVES,TAPE MEASURE,LEVEL,SHOVEL,DRILL,DRILL BITS,PLIERS,"
                                  "SCREWDRIVER,SAW,ROLLER,THINNER,VARNISH,PUTTY,PLASTER,SAND,BRICK,ROOF TILE,"
                                  "GARDEN HOSE,SPRINKLER,FAUCET,TRAP,STOPPER,PLUMBER TAPE,CLAMP,HINGE,DOOR LOCK,"
                                  "DOORKNOB,SQUARE,WHEELBARROW,PICKAXE,HOE,PRUNING SHEARS,CONCRETE MIX,ZIP TIES,"
                                  "WASHERS,BOLTS,NUTS HARDWARE,ANCHORS,CAULKING GUN,UTILITY KNIFE,STAPLES")),
        "apparel": dict(w=5, sizes=_L("S,M,L,XL,XXL,OS,XS,SM,LG,2T,3T"),
                        mods=_L("COTTON,SPORT,CASUAL,BLACK,BLUE,RED,WHITE,GRAY,LONG SLEEVE,SHORT SLEEVE,SLIM,"
                                "CLASSIC,WINTER,SUMMER,KIDS,WOMENS,MENS,UNISEX,PRINTED,SOLID"),
                        heads=_L("T-SHIRT,PANTS,JEANS,BLOUSE,DRESS,JACKET,SHOES,SNEAKERS,SOCKS,BOXERS,HOODIE,CAP,"
                                 "BELT,SCARF,SANDALS,HANDBAG,BACKPACK,SKIRT,SHORTS,POLO,COAT,SWEATER,TRACKSUIT,LEGGINGS,"
                                 "BRA,PAJAMAS,TIE,SHIRT,HAT,GLOVES WINTER,FLIP FLOPS,BOOTS,LOAFERS,JOGGERS,OVERALLS,"
                                 "SUIT,VEST,PONCHO,UNDERWEAR,TANK TOP")),
        "electronics": dict(w=4, sizes=_L("3FT,6FT,64GB,128GB,5V,20W,10000MAH,32GB,256GB,USB-C,10FT,2PK,15W,65W"),
                            mods=_L("BLACK,WHITE,WIRELESS,FAST,PORTABLE,BLUETOOTH,ORIGINAL,UNIVERSAL,PREMIUM,GAMING,"
                                    "HD,4K,RECHARGEABLE,BRAIDED,MAGNETIC"),
                            heads=_L("CHARGER,HEADPHONES,MOUSE PAD,KEYBOARD,MEMORY CARD,SPEAKER,BATTERY PACK,PHONE CASE,"
                                     "SCREEN PROTECTOR,MONITOR,LAPTOP,ROUTER,ADAPTER,SMARTWATCH,POWER BANK,WEBCAM,"
                                     "TABLET,PRINTER,INK CARTRIDGE,TONER,HARD DRIVE,FLASH DRIVE,USB HUB,PHONE STAND,"
                                     "TRIPOD,CAMERA,GAME CONSOLE,REMOTE,HEADSET,MICROPHONE,NETWORK SWITCH,HDMI CABLE,"
                                     "USB CABLE,TELEVISION,RADIO,FLASHLIGHT,CALCULATOR,EARBUDS")),
        "bakery": dict(w=7, sizes=_L("6PK,12PK,1LB,EACH,4PK,3PK,2LB,10PK,HALF DOZ,DOZ"),
                       mods=_L("WHOLE GRAIN,SWEET,SAVORY,FILLED,CHOCOLATE,GLAZED,FRESH,ARTISAN,BUTTER,SESAME,LARGE,"
                               "SMALL,MINI,CORN,CASSAVA,SOFT,CRUSTY"),
                       heads=_L("CROISSANT,TURNOVER,PIE,CAKE,DONUT,FRENCH LOAF,SOURDOUGH,SANDWICH LOAF,BAGUETTE,"
                                "CIABATTA,BRIOCHE,CUPCAKE,MUFFIN,HOMEMADE COOKIE,ALFAJOR,CHURROS,CRESCENT ROLL,"
                                "DANISH,SCONE,BISCOTTI,BROWNIES,TART,MILLE FEUILLE,ECLAIR,PASTRY,ROLLS,CINNAMON ROLL,"
                                "PUFF PASTRY,BRAID,FRITTER,FOCACCIA,SHORTBREAD,BUNS,PITA BREAD,RYE LOAF,MACAROON")),
        "fuel": dict(w=5, sizes=_L("GAL,5GAL,10GAL,15GAL,20L,500ML,1L,12OZ,16OZ,2PK,20OZ,1QT"),
                     mods=_L("UNLEADED,SUPER,PREMIUM,REGULAR,LARGE,MEDIUM,HOT,COLD,SUGAR FREE,SPARKLING,STILL,"
                             "5W30,10W30,10W40,SYNTHETIC,MINERAL"),
                     heads=_L("GASOLINE,DIESEL,PROPANE,CORN DOG,BLACK COFFEE,BOTTLED WATER,SNACK,PROTEIN BAR,"
                              "MOTOR OIL,ANTIFREEZE,FUEL ADDITIVE,WIPER FLUID,CAR FRESHENER,AIR FILTER,WIPER BLADES,"
                              "CIGARETTES,LIGHTER FLUID,NEWSPAPER,MAGAZINE,PHONE TOPUP,GIFT CARD,ICE BAG,TAMALES,"
                              "BEEF JERKY,SLUSH,CAR WASH,LOTTERY,SUNFLOWER SEEDS,TRAIL MIX,GUM MINT")),
        "services": dict(w=6, sizes=_L("1HR,30MIN,X1,MONTH,DAY,X2,UNIT,PAIR,PAGE,SHEET"),
                         mods=_L("BASIC,FULL,EXPRESS,PREMIUM,STANDARD,DELIVERY,A4,COLOR,B/W,ANNUAL,MONTHLY,"
                                 "ADDITIONAL,RUSH,GENERAL,SPECIALIST"),
                         heads=_L("HAIRCUT,MANICURE,PEDICURE,CAR WASH SERVICE,DRY CLEANING,WIFI,PARKING,VALET,"
                                  "PHOTOCOPY,PRINTING,BINDING,CAB FARE,CONSULTATION,INSPECTION,MAINTENANCE,"
                                  "INSTALLATION,REPAIR,RENTAL,LAUNDRY,MASSAGE,WAXING,PERMIT FEE,TOLL,TOWING,LOCKSMITH,"
                                  "TUNEUP,ALIGNMENT,MOVIE TICKET,ADMISSION,MEMBERSHIP,CLASS,LESSON,TUTORING,"
                                  "LAMINATING,SCANNING,TRANSLATION,NOTARY,SHIPPING LABEL,POSTAGE")),
    },
}

# Regional extra heads (cat, heads); only printed on receipts of that region, but part of the lexicon.
REGIONAL = {
    "es": {
        "ec": [("super", "CHIFLES=CHIF.,PLÁTANO MADURO*,YUCA*,MOTE,CANGUIL,MORTIÑO,NARANJILLA,BABACO*,TAXO*,CHOCHOS,"
                         "HABAS*,MELLOCOS*,ARROZ DE CEBADA,AGUA DE COCO,COLADA MORADA,AGUARDIENTE ZHUMIR,PILSENER,"
                         "CLUB VERDE,FRUTILLA*,MORA*,GUANÁBANA*,TOMATE DE ÁRBOL*,AJÍ,ACHIOTE,PANELA,LOJANO,QUESILLO,"
                         "QUESO DE HOJA,CAMOTE*,ZAPALLO*,ZAMBO*,LIMÓN SUTIL*,CHOCOLATE AROMA,VERDE*,"
                         "MAQUECHI,COLA NEGRA"),
               ("menu", "BOLÓN,TIGRILLO,CORVICHE,MENESTRÓN,YAHUARLOCRO,CUY ASADO,LLAPINGACHOS,EMPANADA DE VERDE,"
                        "FRITADA ESPECIAL,HORNADO PAISA,MOTE PILLO,SECO DE CHIVO,ENCOCADO,TRIPA MISHKI,"
                        "CHAULAFAN,SALCHIPAPAS,CANGREJADA,PICANTERÍA,COLADA DE AVENA,HELADO DE PAILA"),
               ("bakery", "PAN DE VERDE,PAN DE SAL,ENROLLADOS DE GUAYABA,HUMITAS,QUIMBOLITOS,PASTEL DE YUCA,"
                          "EMPANADAS DE MORLOCO,TORTILLAS DE TIESTO,BIZCOCHOS DE AZÚCAR,DULCE DE LECHE")],
        "latam": [("super", "AREPA,FRIJOLES,PALTA*,CHILE*,TORTILLA DE MAÍZ,PAPAYA PERUANA*,PANELA BLOQUE,QUINUA,"
                            "CHOCLO PERUANO,CAMOTE AMARILLO*,AJÍ AMARILLO,ROCOTO*,LÚCUMA*,CHIRIMOYA*,COCADA,"
                            "DULCE DE LECHE,MANJAR,TAMARINDO,MAMEY*,JÍCAMA*,NOPALES*,HUITLACOCHE,CHILE POBLANO*"),
                   ("menu", "TAMALES,POZOLE ROJO,BIRRIA,CARNITAS,AL PASTOR,TORTA AHOGADA,CAUSA LIMEÑA,ANTICUCHOS,"
                            "SALTADO,CHICHARRÓN DE POTA,PISCO SOUR,CAZUELA DE MARISCOS,EMPANADAS CHILENAS,"
                            "COMPLETO,CHURRASCO PALTA,PASTEL DE CHOCLO,PORotos GRANADOS".replace("PORotos", "POROTOS"))],
        "es": [("super", "TORTILLA PATATAS,JAMÓN SERRANO,CHORIZO,SOBRASADA,TURRÓN,POLVORONES,ACEITE OLIVA,ACEITUNAS,"
                         "PIMENTÓN,QUESO MANCHEGO,LOMO EMBUCHADO,MORCILLA,ALBÓNDIGAS,GAZPACHO,SALMOREJO,CAVA,"
                         "HORCHATA,PATATAS,GAMBAS,MEJILLONES,BACALAO,PULPO,PIMIENTOS PADRÓN,ALCACHOFAS"),
                ("menu", "BOCATA,MENÚ DEL DÍA,RACIÓN,PINCHO,CAÑA,CROQUETAS CASERAS,CALAMARES ROMANA,TORTILLA SANDWICH,"
                         "CALDERETA,FABADA,COCIDO,PISTO,CHURROS CON CHOCOLATE,CAFÉ CON LECHE,CORTADO,CARAJILLO")],
    },
    "en": {
        "us": [("super", "GRITS,COLLARD GREENS*,BBQ SAUCE,PEANUT BUTTER,JELLY,MAC AND CHEESE,CORN DOGS,POP TARTS,"
                         "ENGLISH MUFFINS,HASH BROWNS,CREAM CHEESE,HALF AND HALF,TWINKIES,PRETZEL CRISPS,"
                         "GATORADE,ROOT BEER,GINGER ALE,KOOL AID,SPAM,CHEEZ,TATER TOTS,SLOPPY JOE,TOASTER STRUDEL"),
               ("menu", "COBB SALAD,CHILI DOG,PHILLY CHEESESTEAK,CLAM CHOWDER,MEATLOAF,BISCUITS AND GRAVY,"
                        "HUSH PUPPIES,CORNBREAD,JAMBALAYA,GUMBO,TEXAS TOAST,SMORES,BANANA SPLIT,SUNDAE")],
        "uk": [("super", "CRISPS,BISCUITS,CRUMPETS,MARMITE,SQUASH,TEA BAGS,BAKED BEANS,PORK PIES,BANGERS,"
                         "CLOTTED CREAM,SCOTCH EGGS,HOBNOBS,DIGESTIVES,SHERBET,CORDIAL,CHIPOLATAS,GAMMON,"
                         "BLACK PUDDING,KIPPERS,CHUTNEY,PICCALILLI,GRAVY GRANULES,BOVRIL,LUCOZADE,RIBENA"),
               ("menu", "SUNDAY ROAST,BANGERS AND MASH,CHIPS,SHEPHERDS PIE,YORKSHIRE PUDDING,TOAD IN THE HOLE,"
                        "BUBBLE AND SQUEAK,FULL ENGLISH,PLOUGHMANS,SCAMPI,CORNISH PASTY,EETON MESS,TREACLE TART")],
        "ca": [("super", "MAPLE SYRUP,BUTTER TARTS,NANAIMO BARS,KETCHUP CHIPS,CALEDONIAN,TIM TAMS,COFFEE CREAM,"
                         "BACK BACON,COTTAGE ROLL,PEAMEAL,CESAR MIX,BEAVERTAILS,CHEESE CURDS,TOURTIERE,"
                         "SASKATOON BERRIES,CANADA DRY,SMARTIES,TWO FOUR,ROOT BEERZ"),
               ("menu", "POUTINE CLASSIC,SMOKED MEAT,BEAVERTAIL PASTRY,BACON ON A BUN,DONAIR,PEROGIES,TOURTIERE PIE,"
                        "TIMBITS,DOUBLE DOUBLE,BUTTER CHICKEN,PIEROGI,CAESAR DRINK")],
    },
}

_STOP = {"DE", "DEL", "LA", "EL", "LOS", "LAS", "CON", "SIN", "Y", "AL", "A", "EN", "UN", "UNA", "PARA", "POR", "O",
         "THE", "AND", "OF", "WITH", "IN", "ON", "FOR", "TO", "N", "A LA"}
DEV_FRACTION = 0.15


def _strip_acc(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn")


def _nw(w: str) -> str:
    """Normalised word: accents stripped, upper, edge punctuation removed."""
    return _strip_acc(w).upper().strip(".,:;*()\"'-")


def _words_norm(text: str) -> list[str]:
    return [_nw(w) for w in text.split() if _nw(w)]


def _parse_head(spec: str) -> tuple[str, str | None, bool]:
    wt = spec.endswith("*")
    spec = spec.rstrip("*")
    head, _, abbr = spec.partition("=")
    return head.strip(), (abbr.strip() or None), wt


def _build_lexicon():
    """Returns (entries, keyset, surf2key). entry = dict(lang, cat, head, abbr, wt, region, key)."""
    raw = []
    for lang, cats in CATS.items():
        for cat, cd in cats.items():
            for spec in cd["heads"]:
                raw.append((lang, cat, None, spec))
        for region, lst in REGIONAL[lang].items():
            for cat, heads in lst:
                for spec in _L(heads):
                    raw.append((lang, cat, region, spec))
    keyset = set()
    for lang, cat, region, spec in raw:
        head, _, _ = _parse_head(spec)
        keyset.add(_nw(head.split()[0]))
    entries, seen = [], set()
    for lang, cat, region, spec in raw:
        head, abbr, wt = _parse_head(spec)
        words = head.split()
        key = _nw(words[0])
        if key in _STOP or len(key) < 2:
            continue
        # tail words must not be the key of any other head (would make the name ambiguous across splits)
        if any(_nw(w) in keyset and _nw(w) not in _STOP for w in words[1:]):
            continue
        if (lang, cat, region, head) in seen:
            continue
        seen.add((lang, cat, region, head))
        if abbr and (len(words) > 1 or _nw(abbr) in keyset):
            abbr = None
        entries.append(dict(lang=lang, cat=cat, head=head, abbr=abbr, wt=wt, region=region, key=key))
    surf2key = {}
    for e in entries:
        surf2key[e["key"]] = e["key"]
    for e in entries:
        if e["abbr"]:
            surf2key.setdefault(_nw(e["abbr"]), e["key"])
    return entries, keyset, surf2key


_ENTRIES, _KEYSET, _SURF = _build_lexicon()
_ALLSURF = set(_SURF)


def _clean_variants(specs: list[str]) -> list[tuple[str, str | None]]:
    """(text, abbr|None) for modifiers whose words never coincide with a head word/abbr."""
    out = []
    for s in specs:
        t, _, ab = s.partition("=")
        t = t.strip()
        if any(w in _ALLSURF for w in _words_norm(t) if w not in _STOP):
            continue
        ab = ab.strip() or None
        if ab and any(w in _ALLSURF for w in _words_norm(ab)):
            ab = None
        out.append((t, ab))
    return out


_MODS = {lang: {c: _clean_variants(cd["mods"]) for c, cd in cats.items()} for lang, cats in CATS.items()}
_SIZES = {lang: {c: list(cd["sizes"]) for c, cd in cats.items()} for lang, cats in CATS.items()}
_CATW = {lang: {c: cd["w"] for c, cd in cats.items()} for lang, cats in CATS.items()}

_SYL_A = ["BA", "BE", "BO", "CA", "CO", "DA", "DE", "FA", "GA", "GO", "KA", "KE", "LA", "LE", "LO", "MA", "ME",
          "MO", "NA", "NE", "NO", "PA", "PE", "PO", "RA", "RE", "RO", "SA", "SE", "SO", "TA", "TE", "TO", "VA",
          "VE", "VO", "ZA", "ZE", "ZO", "DI", "FI", "LI", "MI", "NI", "RI", "TI", "VI", "KU", "LU", "MU", "TU"]
_SYL_B = ["X", "N", "L", "R", "S", "M", "NA", "RA", "LA", "TEX", "MAX", "VIA", "RIO", "LUX", "ON", "AR", "OR", "EL"]


def _pseudo_brand(rng: random.Random) -> str:
    for _ in range(20):
        b = "".join(rng.choice(_SYL_A) for _ in range(rng.choice((2, 2, 3)))) + (rng.choice(_SYL_B) if rng.random() < .5 else "")
        if b not in _ALLSURF and b not in _STOP:
            return b
    return "ZORIVA"


_FIXED_BRANDS = []
_r = random.Random(20240229)
while len(_FIXED_BRANDS) < 24:
    _b = _pseudo_brand(_r)
    if _b not in _FIXED_BRANDS:
        _FIXED_BRANDS.append(_b)


@functools.lru_cache(maxsize=None)
def _split_map(split_seed: int) -> dict[str, str]:
    """key word -> 'train'|'dev' (exactly ceil(15%) of the keys are dev, chosen by a seeded hash order)."""
    keys = sorted({e["key"] for e in _ENTRIES}, key=lambda k: hashlib.md5(f"{split_seed}:{k}".encode()).hexdigest())
    n_dev = max(1, math.ceil(DEV_FRACTION * len(keys)))
    return {k: ("dev" if i < n_dev else "train") for i, k in enumerate(keys)}


@functools.lru_cache(maxsize=None)
def _pool(lang: str, region: str | None, split: str, split_seed: int):
    """cat -> [entries] allowed for this lang/region/split (region None = every region)."""
    sm = _split_map(split_seed)
    pool: dict[str, list] = {}
    for e in _ENTRIES:
        if e["lang"] != lang:
            continue
        if e["region"] is not None and region is not None and e["region"] != region:
            continue
        if split != "all" and sm[e["key"]] != split:
            continue
        pool.setdefault(e["cat"], []).append(e)
    return pool


def lexicon(lang: str, split: str = "all", split_seed: int = 0) -> list[str]:
    """Distinct canonical product names of a language ([brand] head [modifier] [size]) for a vocab split."""
    names = set()
    pool = _pool(lang, None, split, split_seed)
    for cat, entries in pool.items():
        mods = [None] + [m for m, _ in _MODS[lang][cat]]
        sizes = [None] + _SIZES[lang][cat][:6]
        for e in entries:
            for m in mods:
                for s in sizes:
                    names.add(" ".join(x for x in (e["head"], m, s) if x))
            for b in _FIXED_BRANDS[:9]:
                names.add(f"{b} {e['head']}")
    return sorted(names)


def head_split(word: str, split_seed: int = 0) -> str | None:
    """'train'|'dev' for a (surface) product head word, None when it is not a head word."""
    k = _SURF.get(_nw(word))
    return _split_map(split_seed)[k] if k else None


def _name_ok(words: list[str], split: str, split_seed: int) -> bool:
    """Printed name contains >=1 head word and (for train/dev) every head word belongs to the split."""
    if split == "all":
        return True
    sm = _split_map(split_seed)
    keys = {_SURF[w] for w in map(_nw, words) if w in _SURF}
    return bool(keys) and all(sm[k] == split for k in keys)


# ---------------------------------------------------------------- money
def quant(x: Decimal, dp: int) -> Decimal:
    return x.quantize(Decimal(1).scaleb(-dp), rounding=ROUND_HALF_UP)


def fmt(x: Decimal, dp: int, loc: dict, sym: bool = False, thou: bool = True) -> str:
    s = f"{abs(quant(x, dp)):.{dp}f}"
    ip, _, fp = s.partition(".")
    if thou and len(ip) > 3:
        ip = f"{int(ip):,}".replace(",", loc["thou"])
    out = ip + (loc["dec"] + fp if dp else "")
    if sym and loc["sym"]:
        out = loc["sym"] + out
    return out


# ---------------------------------------------------------------- tokens
def _tok(text, x, label="O", item_id=None, **extra):
    """Clean token. Invoice tokens carry extra keys: cw (char width px), h (box height px), role (explicit
    node role consumed by phase2/features.derive_targets instead of its row-keyword heuristics)."""
    t = {"text": text, "x": x, "label": label, "item_id": item_id}
    t.update(extra)
    return t


def _right(text, label="O", item_id=None, edge=RIGHT):
    return _tok(text, edge - len(text) * CW, label, item_id)


def _flow(ws, x, item_id=None):
    out = []
    for w in ws:
        out.append(_tok(w, x, "O", item_id))
        x += (len(w) + 1) * CW
    return out


def _center(text):
    return _tok(text, max(5, (W - len(text) * CW) // 2))


_INV_W = {"EC": 3, "US": 3, "UK": 1.5, "CA": 1.5, "ES": 1.5, "MX": 1, "PE": 1, "CO": 0.7, "CL": 0.7}


def _pick_locale(rng: random.Random, layout: str = "receipt") -> str:
    if layout == "invoice":  # English-speaking and Ecuador (FACTURA) invoices are the target domain
        return rng.choices(LOCALE_KEYS, weights=[_INV_W[k] for k in LOCALE_KEYS])[0]
    if layout == "pharmacy":  # mostly Spanish-speaking pharmacies (Ecuador first), some EN
        return rng.choices(LOCALE_KEYS, weights=[_PH_W[k] for k in LOCALE_KEYS])[0]
    return rng.choices(LOCALE_KEYS, weights=[LOCALES[k]["w"] for k in LOCALE_KEYS])[0]


def _date(rng, loc):
    y, m, d = rng.randint(2022, 2026), rng.randint(1, 12), rng.randint(1, 28)
    f = loc["dfmt"]
    printed = {"dmy": f"{d:02d}/{m:02d}/{y}", "mdy": f"{m:02d}/{d:02d}/{y}", "ymd": f"{y}-{m:02d}-{d:02d}"}[f]
    return printed, f"{y:04d}-{m:02d}-{d:02d}"


def _digits(rng, n):
    return "".join(str(rng.randint(0, 9)) for _ in range(n))


# ---------------------------------------------------------------- product name rendering
def _case(rng_style: str, w: str, is_size: bool) -> str:
    if rng_style == "upper":
        return w
    if rng_style == "lower":
        return w.lower()
    return w.lower() if is_size else w[:1].upper() + w[1:].lower()


def _compose(rng, lang, region, split, ss, st, maxc, wrap, max_lines, prefer=None):
    """One printed product: returns (lines[list[list[str]]], entry, ean|None, is_weighable).
    Retries until the PRINTED words satisfy the vocab split, falling back to the bare head."""
    pool = _pool(lang, region, split, ss)
    cats = [c for c in pool if pool[c]]
    if not cats:
        pool = _pool(lang, region, "all", ss)
        cats = [c for c in pool if pool[c]]
    if prefer:  # category bias (pharmacy layout): only the preferred categories that exist in this pool
        cats = [c for c in cats if c in prefer] or cats
    wts = [_CATW[lang][c] for c in cats]
    regional = [e for c in cats for e in pool[c] if e["region"]]
    for _ in range(8):
        if regional and rng.random() < 0.15:  # region-typical products (e.g. Ecuador/SRI)
            e = rng.choice(regional)
            cat = e["cat"]
        else:
            cat = rng.choices(cats, weights=wts)[0]
            e = rng.choice(pool[cat])
        head_w = e["head"].split()
        use_abbr = e["abbr"] and rng.random() < st["abbr"] * 0.6
        if use_abbr:
            head_w = [e["abbr"]]
        parts: list[tuple[str, str]] = [(w, "h") for w in head_w]  # (word, kind) kinds: h head, m mod, s size, b brand
        r = rng.random()
        n_mod = 0 if r < st["p_nomod"] else 1 if r < 0.88 else 2
        mods = _MODS[lang][cat]
        if mods:
            for t, ab in rng.sample(mods, min(n_mod, len(mods))):
                if ab and rng.random() < st["abbr"]:
                    t = ab
                parts += [(w, "m") for w in t.split()]
        if rng.random() < 0.45:
            parts.append((rng.choice(_SIZES[lang][cat]), "s"))
        if rng.random() < 0.30:
            b = rng.choice(_FIXED_BRANDS) if rng.random() < 0.4 else _pseudo_brand(rng)
            if rng.random() < 0.35:
                parts.insert(0, (b, "b"))
            else:
                parts.append((b, "b"))
        if rng.random() < st["p_alnum"]:
            parts.insert(0, (rng.choice("ABCDEFGHKLMNPRSTUVWXZ") + _digits(rng, rng.choice((2, 3, 4))), "c"))
        words = []
        for w, kind in parts:
            if kind == "m" and len(w) >= 7 and rng.random() < st["abbr"] * 0.4 and not w.endswith("."):
                w = w[:rng.choice((4, 5))] + "."
            if st["strip"]:
                w = _strip_acc(w)
            words.append(_case(st["case"], w, kind in ("s", "c")))
        ean = (rng.choice(("786", "786", "740", "750")) + _digits(rng, 10) if lang == "es" and region == "ec"
               else _digits(rng, 13)) if rng.random() < st["p_ean"] else None
        # fit into the printable width: wrap onto extra rows or truncate like a thermal printer
        lines = _fit(words, maxc, wrap, max_lines)
        flat = [w for ln in lines for w in ln]
        # explicit printer cut (middle-of-word truncation) on long names
        if st["p_trunc"] and rng.random() < st["p_trunc"] and len(" ".join(flat)) > 12:
            cut = rng.choice((12, 14, 16, 18, 20))
            s = " ".join(flat)[:cut].rstrip()
            lines = [s.split()]
            flat = lines[0]
        if _name_ok(flat, split, ss):
            return lines, e, ean, e["wt"]
    e = rng.choice(pool[cats[0]])
    w = _strip_acc(e["head"]) if st["strip"] else e["head"]
    lines = _fit([_case(st["case"], x, False) for x in w.split()], maxc, False, 1)
    return lines, e, None, e["wt"]


def _fit(words: list[str], maxc: int, wrap: bool, max_lines: int) -> list[list[str]]:
    lines, cur, n = [], [], 0
    for w in words:
        if len(w) > maxc:
            w = w[:maxc]
        add = len(w) + (1 if cur else 0)
        if cur and n + add > maxc:
            lines.append(cur)
            if not wrap or len(lines) >= max_lines:
                return lines if wrap else lines[:1]
            cur, n = [w], len(w)
        else:
            cur.append(w)
            n += add
    if cur:
        lines.append(cur)
    return lines if wrap else lines[:1]


# ---------------------------------------------------------------- distractor rows
def _distractor(rng, lang, loc, region) -> list[dict]:
    es = lang == "es"
    k = rng.randrange(10)
    if k == 0:
        t = rng.choice(["AHORRA 20% CON TU TARJETA DE SOCIO", "LLEVE 3 PAGUE 2 EN LACTEOS", "OFERTAS DE LA SEMANA",
                        "SORTEO: GANA UN VIAJE PARA 2", "PROMOCION VALIDA HASTA AGOTAR STOCK",
                        "SIGUENOS EN REDES SOCIALES"]) if es else \
            rng.choice(["SAVE 10% ON YOUR NEXT VISIT", "BUY 2 GET 1 FREE ON DAIRY", "WEEKLY SPECIALS INSIDE",
                        "WIN A TRIP FOR TWO - TAKE OUR SURVEY", "OFFER VALID WHILE SUPPLIES LAST",
                        "FOLLOW US ON SOCIAL MEDIA"])
        return [_center(s) for s in _split_center(t)]
    if k == 1:
        pts = rng.randint(1, 900)
        return [_tok("PUNTOS" if es else "POINTS", 20), _tok("GANADOS:" if es else "EARNED:", 20 + 7 * CW),
                _tok(str(pts), 20 + 16 * CW)]
    if k == 2:
        return [_tok("CAJERO:" if es else "CASHIER:", 20),
                _tok(rng.choice(["MARIA", "JUAN", "LUIS", "ANA", "PEDRO", "SOFIA"] if es else
                                ["MIKE", "SARAH", "JOHN", "EMMA", "DAVE", "LISA"]), 20 + 9 * CW),
                _tok("CAJA:" if es else "REG:", 220), _tok(f"{rng.randint(1, 12):02d}", 220 + 6 * CW)]
    if k == 3:
        return [_tok("TEL:", 20), _tok(f"0{rng.randint(2, 9)}-{rng.randint(200, 999)}-{rng.randint(1000, 9999)}", 20 + 5 * CW)]
    if k == 4:
        return [_center(_digits(rng, rng.choice((12, 13))))]
    if k == 5:
        return [_center("GRACIAS POR SU COMPRA" if es else "THANK YOU FOR SHOPPING")]
    if k == 6:
        return [_tok("SOCIO:" if es else "MEMBER:", 20), _tok("****" + _digits(rng, 4), 20 + 7 * CW)]
    if k == 7:
        return [_center("NO SE ACEPTAN DEVOLUCIONES" if es else "NO RETURNS WITHOUT RECEIPT")]
    if k == 8:
        no = f"{rng.randint(1, 9):03d}-{rng.randint(1, 9):03d}-{_digits(rng, 9)}"
        return [_tok("FACTURA:" if es else "INVOICE:", 20), _tok(no, 20 + 9 * CW)]
    return [_center("VUELVA PRONTO" if es else "PLEASE COME AGAIN")]


def _split_center(text: str) -> list[str]:
    if len(text) <= 36:
        return [text]
    ws = text.split()
    mid = len(ws) // 2
    return [" ".join(ws[:mid]), " ".join(ws[mid:])]


# ---------------------------------------------------------------- document
def _doc_style(rng, loc, hard: bool) -> dict:
    two_row = rng.random() < loc["two_row"]
    es = loc["lang"] == "es"
    qty_pos = "before" if two_row else rng.choices(["before", "after", "none"], weights=[5, 2.5, 1.5])[0]
    unit_col = True if two_row else (False if qty_pos == "none" else rng.random() < (0.7 if es else 0.3))
    st = dict(two_row=two_row, qty_pos=qty_pos, unit_col=unit_col,
              strip=rng.random() < 0.5, case=rng.choices(["upper", "title", "lower"], weights=[85, 11, 4])[0],
              abbr=rng.choice([0.05, 0.2, 0.4]) if not hard else rng.choice([0.2, 0.4, 0.6]),
              p_nomod=rng.choice([0.25, 0.4, 0.6]), p_alnum=rng.choice([0, 0, 0.06, 0.2]),
              p_ean=rng.choice([0, 0, 0.08, 0.25]), p_trunc=rng.choice([0, 0, 0.1, 0.25]) if not hard else 0.3,
              wrap_p=0.8 if hard else rng.choice([0.0, 0.3, 0.6]),
              p_weight=0.18 if hard else rng.choice([0, 0.05, 0.12]),
              p_idisc=0.2 if hard else rng.choice([0, 0.06, 0.12]),
              p_distract=0.5 if hard else rng.choice([0.05, 0.15, 0.3]),
              p_between=0.12 if hard else 0.03, col_header=rng.random() < 0.7, hard=hard)
    return st


def _name_cols(st) -> tuple[int, int, int]:
    """(name x0, qty x or edge, max name chars) for the single-row layout."""
    unit = st["unit_col"]
    if st["qty_pos"] == "before":
        return 60, 10, 17 if unit else 26
    if st["qty_pos"] == "after":
        return 10, 195 if unit else 290, 17 if unit else 27
    return 10, 0, 22 if unit else 32


def build_clean(rng: random.Random, code: str, hard: bool = False, vocab_split: str = "all",
                split_seed: int = 0, item_layout: str = "above") -> dict:
    """Clean receipt as rows of tokens + metadata. No noise. item_layout='below' = the 'values-then-name' pharmacy
    ticket (numbers row first, name row under it, wide page, column header, staggered totals): see build_pharmacy."""
    if item_layout == "below":
        return build_pharmacy(rng, code, hard, vocab_split, split_seed)
    loc = LOCALES[code]
    lang, lab, dp, udp, region = loc["lang"], L[loc["lang"]], loc["dp"], loc["udp"], loc["region"]
    st = _doc_style(rng, loc, hard)
    rows: list[list[dict]] = []
    items: list[dict] = []

    def add(toks):
        rows.append(toks)
        return len(rows) - 1

    def maybe_distract(p, n=1):
        for _ in range(n):
            if rng.random() < p:
                add(_distractor(rng, lang, loc, region))

    # header
    if rng.random() < 0.55:
        shop = rng.choice(SHOP_ES if lang == "es" else SHOP_EN)
    else:
        typ = rng.choice(SHOP_TYPE_ES if lang == "es" else SHOP_TYPE_EN)
        shop = f"{typ} {_pseudo_brand(rng)}" if rng.random() < 0.5 else f"{_pseudo_brand(rng)} {typ}"
    suf = rng.choice(SUFFIX)
    mwords = (shop + (" " + suf if suf else "")).split()
    if hard:
        maybe_distract(0.4)
    x = 20
    toks = []
    for k, w in enumerate(mwords):
        toks.append(_tok(w, x, ("B-" if k == 0 else "I-") + "MERCHANT"))
        x += (len(w) + 1) * CW
    add(toks)
    st_ = rng.choice(STREETS_ES if lang == "es" else STREETS_EN)
    add(_flow(st_.split() + [str(rng.randint(1, 999))], 20))
    if loc["idl"]:
        add(_flow([loc["idl"] + ":", _digits(rng, loc["digits"])], 20))
    maybe_distract(st["p_distract"], 2 if hard else 1)
    dprinted, diso = _date(rng, loc)
    add([_tok(lab["date"], 20), _tok(dprinted, 20 + (len(lab["date"]) + 1) * CW, "B-DATE"),
         _tok(f"{rng.randint(7, 21):02d}:{rng.randint(0, 59):02d}", 20 + (len(lab["date"]) + 13) * CW)])

    # item column layout
    qp, unit_col, two_row = st["qty_pos"], st["unit_col"], st["two_row"]
    x0, qx, maxc = _name_cols(st)
    if st["col_header"]:
        hdr = []
        if qp == "before":
            hdr += [_tok(lab["qty"], 10), _tok(lab["desc"], 60)]
        elif qp == "after":
            hdr += [_tok(lab["desc"], 10), _right(lab["qty"], edge=qx)]
        else:
            hdr += [_tok(lab["desc"], 10)]
        if unit_col:
            hdr.append(_right(lab["unit"], edge=290))
        hdr.append(_right(lab["tot"]))
        add(hdr)

    n_items = rng.randint(3, 14) if hard else rng.randint(1, 10)
    subtotal = Decimal(0)
    wt_label = "LB" if code == "US" else lab["kg"]
    for _ in range(n_items):
        wrap = rng.random() < st["wrap_p"]
        n_name_max = 36 if two_row else maxc
        lines, ent, ean, weighable = _compose(rng, lang, region, vocab_split, split_seed, st,
                                              n_name_max, wrap, 3)
        name_words = [w for ln in lines for w in ln]
        name = " ".join(name_words)
        is_wt = weighable and not two_row and rng.random() < st["p_weight"]
        if is_wt:
            qty = Decimal(rng.randint(80, 3500)) / 1000
            qty_s = f"{qty:.3f}"
            unit = quant(Decimal(rng.randint(60, 2500)) / 100, udp) if udp else Decimal(rng.randint(2, 200) * 100)
            price = quant(qty * unit, dp)
            if price <= 0:
                qty, price = Decimal(1), unit
                is_wt = False
        if not is_wt:
            qty_i = 1 if qp == "none" else rng.choice([1, 1, 1, 2, 2, 3, 4, 6])
            qty = Decimal(qty_i)
            qty_s = str(qty_i)
            if udp == 0:
                unit = Decimal(rng.randint(2, 400) * 50)
            else:
                unit = Decimal(rng.randint(20, 99) if rng.random() < 0.08 else rng.randint(100, 6000)) / 100
                if udp == 4:  # SRI: 4-decimal unit prices
                    unit += Decimal(rng.randint(0, 99)) / 10000
                unit = quant(unit, udp)
            price = quant(qty * unit, dp)
        idx = len(items)
        udisp = fmt(unit, udp, loc, thou=False) if udp == 4 else fmt(unit, udp, loc)
        pdisp = fmt(price, dp, loc)
        subtotal += price
        if ean and not two_row:
            add([_center(ean)])
        maybe_between = rng.random() < st["p_between"]
        if maybe_between:
            add(_distractor(rng, lang, loc, region))

        rws: list[int] = []
        if two_row:  # SRI style: description row(s), then qty / unit / total row
            for ln in lines:
                rws.append(add(_flow(ln, 60, item_id=idx)))
            rws.append(add([_tok(qty_s, 10, item_id=idx), _right(udisp, item_id=idx, edge=290),
                            _right(pdisp, item_id=idx)]))
            g_unit, g_qty = udisp, qty_s
        elif is_wt:
            price_first = rng.random() < 0.5
            for k, ln in enumerate(lines):
                toks = _flow(ln, x0, item_id=idx)
                if k == 0 and price_first:
                    toks.append(_right(pdisp, item_id=idx))
                rws.append(add(toks))
            wtoks = [_tok(qty_s, x0, item_id=idx), _tok(wt_label, x0 + (len(qty_s) + 1) * CW),
                     _tok("x", x0 + (len(qty_s) + len(wt_label) + 2) * CW),
                     _tok(udisp, x0 + (len(qty_s) + len(wt_label) + 4) * CW, item_id=idx)]
            if not price_first:
                wtoks.append(_right(pdisp, item_id=idx))
            rws.append(add(wtoks))
            g_unit, g_qty = udisp, qty_s
        else:
            price_first = rng.random() < 0.55 or len(lines) == 1
            num_row = 0 if price_first else len(lines) - 1
            for k, ln in enumerate(lines):
                toks = _flow(ln, x0, item_id=idx)
                if k == num_row:
                    if qp == "before":
                        toks.insert(0, _tok(qty_s, qx, item_id=idx))
                    elif qp == "after":
                        toks.append(_right(qty_s, item_id=idx, edge=qx))
                    if unit_col:
                        toks.append(_right(udisp, item_id=idx, edge=290))
                    toks.append(_right(pdisp, item_id=idx))
                rws.append(add(toks))
            g_unit = udisp if unit_col else None
            g_qty = qty_s if qp != "none" else None
        items.append({"name": name, "qty": g_qty, "unit_price": g_unit, "price": pdisp, "kind": "product",
                      "rows": rws, "n_rows": len(rws), "price_num": str(price)})

        # discount line right under the item (its own line item, negative amount)
        if rng.random() < st["p_idisc"] and price >= (Decimal(2) if dp == 0 else Decimal("0.50")):
            d = quant(price * Decimal(rng.randint(5, 30)) / 100, dp)
            if d > 0 and d < price:
                didx = len(items)
                dn = rng.choice(["DTO PROMO", "OFERTA", "PROMOCION", "AHORRO CLUB", "REBAJA"] if lang == "es" else
                                ["PROMO", "COUPON", "MEMBER SAVINGS", "SALE", "MFR COUPON"])
                dd = "-" + fmt(d, dp, loc)
                r = add(_flow(dn.split(), x0, item_id=didx) +
                        [_right(dd, item_id=didx)])
                items.append({"name": dn, "qty": None, "unit_price": None, "price": dd, "kind": "discount",
                              "rows": [r], "n_rows": 1, "price_num": str(-d)})
                subtotal -= d

    # totals (Decimal-exact)
    discount = quant(subtotal * Decimal(rng.randint(5, 15)) / 100, dp) if rng.random() < 0.25 else Decimal(0)
    base = subtotal - discount
    rate = rng.choice(loc["rates"])
    tip = quant(base * Decimal("0.15"), dp) if (code in ("US", "CA") and rng.random() < 0.3) else Decimal(0)
    if loc["incl"]:
        total = base + tip
        tax = quant(base * rate / (1 + rate), dp)
    else:
        tax = quant(base * rate, dp)
        total = base + tax + tip
    rpct = f"{(rate * 100).normalize():f}%"
    sub_total = {"subtotal": fmt(subtotal, dp, loc), "tax": fmt(tax, dp, loc)}
    add([_tok(lab["sub"], 190), _right(sub_total["subtotal"])])
    if discount:
        sub_total["discount"] = fmt(discount, dp, loc)
        add([_tok(lab["disc"], 190), _right("-" + sub_total["discount"])])
    taxname = loc["tax"] + (" INCL" if loc["incl"] and lang == "en" else "")
    add([_tok(taxname, 190), _tok(rpct, 190 + (len(taxname) + 1) * CW), _right(sub_total["tax"], "B-TAX")])
    if tip:
        sub_total["tip"] = fmt(tip, dp, loc)
        add([_tok(lab["tip"], 190), _right(sub_total["tip"])])
    tot_s = fmt(total, dp, loc)
    add([_tok(lab["total"], 190), _right(tot_s, "B-TOTAL")])
    given = total + quant(Decimal(rng.randint(0, 20)) * (Decimal(1) if dp == 0 else Decimal("0.5")), dp)
    add([_tok(lab["cash"], 190), _right(fmt(given, dp, loc))])
    add([_tok(lab["change"], 190), _right(fmt(given - total, dp, loc))])
    maybe_distract(min(1.0, st["p_distract"] * 2), 3 if hard else 2)
    if rng.random() < (0.9 if hard else 0.4):
        add([_center("GRACIAS POR SU COMPRA" if lang == "es" else "THANK YOU FOR SHOPPING")])

    return dict(code=code, rows=rows, items=items, sub_total=sub_total, merchant=" ".join(mwords), date=diso,
                total=tot_s, tax=sub_total["tax"],
                accounting=dict(subtotal=str(subtotal), discount=str(discount), tax=str(tax),
                                tax_included=loc["incl"], tip=str(tip), total=str(total)))


# ---------------------------------------------------------------- pharmacy 'values-then-name' layout
# Real Ecuadorian pharmacy ticket (wide page ~2300 px): column header CANT | PVP UNI | DSCTO | TOTAL spread over the page,
# every item = a NUMBERS row (qty, unit price, discount column, line total; 4 decimals) and the NAME row BELOW it, then a totals
# block whose right-aligned values sit 0.3-0.5 row higher/lower than their labels. Coordinates are page pixels (PW ~ 2300).
PHARMACY_SHARE = 0.15  # share of the thermal-receipt docs (receipt + photographed receipt) of layouts='mixed'
_PH_W = {"EC": 5, "PE": 1.5, "MX": 1.5, "ES": 1.5, "CO": 1, "CL": 1, "US": 0.7, "UK": 0.3, "CA": 0.3}
_PH = {
    "es": dict(hdr=[("CANT", "PVP UNI", "DSCTO", "TOTAL"), ("CANT", "P.UNIT", "DESC", "TOTAL"),
                    ("CANT", "PRECIO", "DSCTO", "VALOR"), ("CANT", "PVP", "DTO", "TOTAL"), ("CANT", "P.V.P", "DSCTO", "V.TOTAL")],
               sub=["SUBTOTAL:", "SUBTOTAL"], base=["TARIFA {r}%:", "SUBTOTAL {r}%:", "BASE {r}%:", "TARIFA {r}%"],
               tax=["{r}% {t}", "{t} {r}%:", "{t} {r}%"], total=["TOTAL USD:", "TOTAL:", "TOTAL A PAGAR:", "TOTAL"],
               cash=["EFECTIVO"], change=["VUELTO", "CAMBIO"], card=["TARJETA CREDITO", "TARJETA DEBITO", "TARJETA"],
               lines=["DETALLE DOCUMENTO ELECTRONICO", "*** DOCUMENTO SIN VALOR TRIBUTARIO ***",
                      "GRAN CONTRIBUYENTE RESOLUCION {n}", "OBLIGADO A LLEVAR CONTABILIDAD: NO"],
               doc="DOC.:", cust="CI:", thanks="GRACIAS POR SU COMPRA", typ=["FARMACIA", "FARMACIAS", "DROGUERIA", "BOTICA"]),
    "en": dict(hdr=[("QTY", "PRICE", "DISC", "TOTAL"), ("QTY", "UNIT PRICE", "DISC", "AMOUNT"), ("QTY", "EACH", "SAVINGS", "TOTAL")],
               sub=["SUBTOTAL:", "SUBTOTAL"], base=["TAXABLE {r}%:", "SUBTOTAL {r}%:", "NET {r}%:"],
               tax=["{r}% {t}", "{t} {r}%:"], total=["TOTAL:", "TOTAL DUE:", "TOTAL USD:"],
               cash=["CASH"], change=["CHANGE"], card=["CREDIT CARD", "DEBIT CARD", "CARD"],
               lines=["ITEMIZED RECEIPT", "*** NOT A TAX INVOICE ***", "CUSTOMER COPY"],
               doc="TRANS:", cust="ID:", thanks="THANK YOU FOR SHOPPING", typ=["PHARMACY", "DRUGSTORE", "DRUG MART"]),
}


def build_pharmacy(rng: random.Random, code: str, hard: bool = False, vocab_split: str = "all",
                   split_seed: int = 0) -> dict:
    """Pharmacy ticket, item_layout='below'. Same contract as build_clean plus page geometry (ys, rhs, bh, page_w) and
    `item_layout`/`total_row`. Item numbers carry explicit node roles (the DSCTO column is ITEM_DISCOUNT even when it is
    0.0000, so it can never be mistaken for the item total); name-row words carry the item_id of their numbers row."""
    loc = LOCALES[code]
    lang, region = loc["lang"], loc["region"]
    P = _PH[lang]
    dec = "," if (code in ("ES", "CL", "CO") and rng.random() < 0.35) else "."
    ploc = dict(loc, dec=dec, thou="", sym="")

    def money(x):
        return fmt(x, 4, ploc, thou=False)

    PW = rng.choice([2000, 2300, 2300, 2500])
    cw = PW * rng.uniform(0.0142, 0.0155)
    bh = 1.9 * cw
    XL = 0.05 * PW + rng.uniform(-0.006, 0.006) * PW
    XR = 0.955 * PW + rng.uniform(-0.008, 0.008) * PW        # right edge of the item-total column
    XV = min(0.975 * PW, XR + rng.uniform(0.0, 0.02) * PW)   # right edge of the totals value column
    X_UNIT = 0.315 * PW + rng.uniform(-0.012, 0.012) * PW
    X_DISC = 0.585 * PW + rng.uniform(-0.012, 0.012) * PW
    left_cols = rng.random() < 0.7                           # unit / discount cells left- (else right-) aligned
    EDGE_UNIT, EDGE_DISC = X_UNIT + 0.1 * PW, X_DISC + 0.1 * PW
    jit = PW / 2300 * 5
    rows: list[list[dict]] = []
    ys: list[float] = []
    rhs: list[float] = []
    cur = [0.03 * PW]

    def add(toks, rh=None, gap=0.0):
        rh = max(rh or bh, bh)
        cur[0] += gap * bh
        ys.append(cur[0])
        rhs.append(rh)
        rows.append(toks)
        cur[0] += rh * 0.95
        return len(rows) - 1

    def tk(text, x, label="O", item_id=None, role=None, cwm=1.0, hm=1.0, dy=0.0):
        t = {"text": text, "x": x, "label": label, "item_id": item_id, "cw": cw * cwm, "h": bh * hm}
        if role is not None:
            t["role"] = role
        elif label == "O" and item_id is None:
            t["role"] = "O"
        if dy:
            t["dy"] = dy
        return t

    def width(text, cwm=1.0):
        return len(text) * cw * cwm

    def flow(text, x, label="O", item_id=None, role=None, cwm=1.0, hm=1.0):
        out = []
        for k, w in enumerate(text.split()):
            lab = (("B-" if k == 0 else "I-") + "MERCHANT") if label == "MERCHANT" else label
            out.append(tk(w, x, lab, item_id, role, cwm, hm))
            x += (len(w) + 1) * cw * cwm
        return out

    def center(text, **kw):
        return flow(text, max(0.02 * PW, (PW - width(text, kw.get("cwm", 1.0))) / 2), **kw)

    st = _doc_style(rng, loc, hard)
    st.update(case="upper", p_trunc=0, p_ean=0,
              abbr=rng.choice([0.2, 0.4, 0.6]))
    # ---- header block
    if rng.random() < 0.3:
        shop = rng.choice(SHOP_ES if lang == "es" else SHOP_EN)
    else:
        typ = rng.choice(P["typ"])
        shop = f"{typ} {_pseudo_brand(rng)}" if rng.random() < 0.5 else f"{_pseudo_brand(rng)} {typ}"
    suf = rng.choice(SUFFIX)
    if rng.random() < 0.4:
        shop = shop.title()
    mwords = (shop + (" " + suf if suf else "")).split()
    add(center(" ".join(mwords), label="MERCHANT", cwm=1.5, hm=1.5), rh=bh * 1.5, gap=rng.choice([0, 0.5, 2.0]))
    city = rng.choice(_CITY[code]).split(",")[0].split(" ")[0].upper()
    st_ = rng.choice(STREETS_ES if lang == "es" else STREETS_EN)
    add(center(f"{shop.upper()} {city}"), gap=0.8)
    add(flow(f"{st_} {rng.randint(1, 999)} TEL: {rng.randint(2, 9)}-{rng.randint(100, 999)}{rng.randint(1000, 9999)}", XL))
    if loc["idl"]:
        add(center(f"{suf or 'CIA. LTDA'} {loc['idl']} {_digits(rng, loc['digits'])}"))
    for ln in rng.sample(P["lines"], rng.randint(1, len(P["lines"]))):
        add(center(ln.format(n=rng.randint(100, 999))))
    dprinted, diso = _date(rng, loc)
    if lang == "es" and rng.random() < 0.6:
        dprinted = diso.replace("-", "/")
    docno = f"{rng.randint(1, 999):03d}-{rng.randint(100, 999):03d}-{_digits(rng, 9)}"
    x = XL
    toks = []
    for w, lab in ((P["doc"], "O"), (docno, "O"), (city + ",", "O"), (dprinted, "B-DATE"),
                   (f"{rng.randint(7, 21):02d}:{rng.randint(0, 59):02d}:{rng.randint(0, 59):02d}", "O")):
        toks.append(tk(w, x, lab))
        x += (len(w) + 1) * cw
    add(toks)
    add(flow(f"{P['cust']} {_digits(rng, 10)} " + rng.choice(["CONSUMIDOR FINAL", "MEDICINA PARA EL PAIS", "CLIENTE GENERAL"]), XL))
    # ---- column header
    has_dscto = rng.random() < 0.85
    if rng.random() < 0.85:
        h = rng.choice(P["hdr"])
        toks = [tk(h[0], XL), tk(h[1], X_UNIT if left_cols else EDGE_UNIT - width(h[1]))]
        if has_dscto:
            toks.append(tk(h[2], X_DISC if left_cols else EDGE_DISC - width(h[2])))
        toks.append(tk(h[3], XR - width(h[3])))
        add(toks, gap=1.2)
    # ---- items: numbers row first, then the name row
    items: list[dict] = []
    n_items = rng.randint(3, 12) if hard else rng.randint(2, 9)
    p_disc = rng.choice([0, 0, 0.1]) if has_dscto else 0
    packs = ["CAJ", "FCO", "BLT", "SOB", "TUB", "AMP", "UND"] if lang == "es" else ["BTL", "BX", "PK", "TUB"]
    prices: list[Decimal] = []
    for idx in range(n_items):
        prefer = ("pharma",) if rng.random() < 0.8 else ("super", "home")
        for _try in range(6):  # a bare number-like word ('10', '3L') would be read as a quantity by the text heuristics
            lines, _ent, _ean, _wt = _compose(rng, lang, region, vocab_split, split_seed, st, 30, False, 1, prefer=prefer)
            words = [w for ln in lines for w in ln]
            if not any(re.fullmatch(r"[\d.,$-]*\d[\d.,$-]*[OoIl]?", w) or re.fullmatch(r"\d+[Ll]", w) for w in words):
                break
        if rng.random() < 0.6:
            words.append(f"{rng.choice(packs)}*{rng.choice([1, 2, 3, 5, 6, 10, 12, 14, 15, 20, 24, 28, 30, 50, 60, 100, 102])}")
        name = " ".join(words)
        tail = re.search(r"(\d[\d.,]*)$", name)
        tail = tail.group(1) if tail and len(tail.group(1)) >= 2 else None
        qty = rng.choices([1, 2, 3, 4, 5, 6, 10, 12, 15, 20, 24, 30], weights=[6, 6, 5, 4, 3, 3, 4, 5, 2, 2, 1, 1])[0]
        for _ in range(30):  # a trailing pack number must not look like the tail of a printed amount
            b = Decimal(rng.randint(8, 300) if rng.random() < 0.65 else rng.randint(300, 2500)) / 100
            unit = quant(b if rng.random() < 0.5 else max(Decimal("0.01"), b + Decimal(rng.randint(-60, 60)) / 10000), 4)
            price = quant(qty * unit, 4)
            disc = Decimal(0)
            if p_disc and rng.random() < p_disc:
                disc = quant(price * Decimal(rng.randint(5, 30)) / 100, 4)
                price -= disc
            if not tail or not (money(unit).endswith(tail) or money(price).endswith(tail) or money(disc).endswith(tail)):
                break
        prices.append(price)
        us, ds, ps = money(unit), money(disc), money(price)
        toks = [tk(str(qty), XL + rng.uniform(-jit, jit), item_id=idx, role="ITEM_QTY"),
                tk(us, X_UNIT + rng.uniform(-jit, jit) if left_cols else EDGE_UNIT - width(us), item_id=idx,
                   role="ITEM_UNIT_PRICE")]
        if has_dscto:
            toks.append(tk(ds, X_DISC + rng.uniform(-jit, jit) if left_cols else EDGE_DISC - width(ds), item_id=idx,
                           role="ITEM_DISCOUNT"))
        toks.append(tk(ps, XR - width(ps) + rng.uniform(-jit, jit), item_id=idx, role="ITEM_TOTAL"))
        r_num = add(toks)
        r_name = add(flow(name, XL + rng.uniform(-jit, jit), item_id=idx))
        items.append({"name": name, "qty": str(qty), "unit_price": us, "price": ps, "kind": "product",
                      "rows": [r_num, r_name], "n_rows": 2, "price_num": str(price)})
    # ---- totals (Decimal-exact)
    subtotal = sum(prices, Decimal(0))
    rate = rng.choice(loc["rates"])
    if loc["incl"]:
        base0, base15 = Decimal(0), subtotal
        total, tax = subtotal, quant(subtotal * rate / (1 + rate), 4)
    else:
        taxed = [False] * len(prices) if rng.random() < 0.5 else [rng.random() < 0.4 for _ in prices]
        base15 = sum((p for p, t in zip(prices, taxed) if t), Decimal(0))
        base0 = subtotal - base15
        tax = quant(base15 * rate, 4)
        total = subtotal + tax
    rpct = f"{(rate * 100).normalize():f}"
    tname = loc["tax"] + (" INCL" if loc["incl"] and lang == "en" else "")
    tot_s, tax_s = money(total), money(tax)
    ents = [(rng.choice(P["sub"]), money(subtotal), dict(role="SUBTOTAL"))]
    bl = rng.choice(P["base"])
    if not loc["incl"]:
        ents.append((bl.format(r="0"), money(base0), dict(role="TAX_BASE")))
    ents.append((bl.format(r=rpct), money(base15), dict(role="TAX_BASE")))
    ents.append((rng.choice(P["tax"]).format(r=rpct, t=tname), tax_s, dict(label="B-TAX")))
    ents.append((rng.choice(P["total"]), tot_s, dict(label="B-TOTAL")))
    given = total + quant(Decimal(rng.randint(0, 20)) * Decimal("0.5"), 4)
    if rng.random() < 0.55:
        ents.append((rng.choice(P["cash"]), money(given), dict(role="PAYMENT_CHANGE")))
        ents.append((rng.choice(P["change"]), money(given - total), dict(role="PAYMENT_CHANGE")))
    else:
        ents.append((rng.choice(P["card"]), tot_s, dict(role="PAYMENT_CHANGE")))
        if rng.random() < 0.4:
            ents.append((rng.choice(P["change"]), money(Decimal(0)), dict(role="PAYMENT_CHANGE")))
    stagger = rng.random() < 0.85
    sign, frac = rng.choice([-1, 1]), rng.uniform(0.3, 0.5)
    drift = sign * rng.uniform(0, 0.04) * bh
    total_row = -1
    for k, (lab, val, kw) in enumerate(ents):
        dy = (sign * frac * bh + k * drift + rng.uniform(-0.05, 0.05) * bh) if stagger else rng.uniform(-0.05, 0.05) * bh
        toks = flow(lab, XL)
        toks.append(tk(val, XV - width(val), dy=dy, **kw))
        r = add(toks, gap=1.2 if k == 0 else 0.0)
        if kw.get("label") == "B-TOTAL":
            total_row = r
    if rng.random() < 0.4:
        add(center(P["thanks"]), gap=0.6)
    sub_total = {"subtotal": money(subtotal), "tax": tax_s}
    return dict(code=code, rows=rows, items=items, sub_total=sub_total, merchant=" ".join(mwords), date=diso,
                total=tot_s, tax=tax_s, ys=ys, rhs=rhs, bh=bh, page_w=PW, item_layout="below", total_row=total_row,
                accounting=dict(subtotal=str(subtotal), discount="0", tax=str(tax), tax_included=loc["incl"], tip="0",
                                total=str(total)))


_DIGIT_CONF = {"0": "8", "8": "0", "1": "7", "7": "1"}
_TYPO_SUB = {"R": "F", "O": "Q", "L": "I", "U": "V", "N": "H", "E": "F", "C": "G", "A": "4", "S": "5"}
_DEC_AMT = re.compile(r"^\d+[.,]\d{2,4}$")


def _pharm_noise(rng, words, doc, noise):
    """OCR defects of the pharmacy ticket (only item_layout='below', only noise > 0): 0<->8 / 1<->7 digit misreads, a decimal
    point read as a space ('5 2800'), header/label typos and glued label words, '*' lost / O-for-0 in pack notation, and the
    page cut off below the TOTAL row (the payment lines are missing). Roles / labels stay the clean ones."""
    out = []
    for w in words:
        t, role = w["text"], w.get("role")
        value = (role in ("ITEM_UNIT_PRICE", "ITEM_TOTAL", "ITEM_DISCOUNT", "SUBTOTAL", "TAX_BASE", "PAYMENT_CHANGE")
                 or w["label"] in ("B-TOTAL", "B-TAX"))
        if value and _DEC_AMT.match(t):
            p = (0.12 if role in ("ITEM_UNIT_PRICE", "ITEM_DISCOUNT") else 0.05) * noise
            if rng.random() < p:
                pos = [i for i, c in enumerate(t) if c in _DIGIT_CONF and (i > 0 or c != "0")]
                easy = [i for i in pos if t[i] in "08"]
                if pos:  # 0<->8 is the common slip, 1<->7 the occasional one
                    i = rng.choice(easy if (easy and rng.random() < 0.75) else pos)
                    t = t[:i] + _DIGIT_CONF[t[i]] + t[i + 1:]
            if role in ("ITEM_UNIT_PRICE", "ITEM_TOTAL") and rng.random() < 0.04 * noise:
                t = re.sub(r"[.,]", " ", t, count=1)
        elif role == "O" and w.get("item_id") is None and w["label"] == "O":
            core = t.rstrip(":")
            if core.isalpha() and len(core) >= 4 and rng.random() < 0.10 * noise:
                i = rng.randrange(1, len(core) - 1)
                core = core[:i] + (_TYPO_SUB.get(core[i], "") if rng.random() < 0.4 else "") + core[i + 1:]
                t = core + t[len(t.rstrip(":")):]
            elif re.fullmatch(r"\d+%:?", t) and rng.random() < 0.04 * noise:
                t = t.replace("5", "6", 1)
        elif w.get("item_id") is not None and "role" not in w and w["label"] == "O":
            n = t
            if "*" in n and rng.random() < 0.25 * noise:
                n = n.replace("*", "", 1)
            if any(c in n for c in "60") and any(c.isalpha() for c in n) and rng.random() < 0.10 * noise:
                n = n.replace("6", "B", 1) if "6" in n else n.replace("0", "O", 1)
            if n != t:
                t, w = n, {**w, "role": "ITEM_DESC"}  # corrupted pack words keep their name role (no text heuristics)
        out.append({**w, "text": t} if t != w["text"] else w)
    # glued label words ('TOTAL' + 'USD:' -> 'TOTALUSD:'): same row, both plain label words
    glued = []
    for w in out:
        p = glued[-1] if glued else None
        if (p and p["row"] == w["row"] and p.get("role") == "O" and w.get("role") == "O" and p["label"] == "O"
                and w["label"] == "O" and p["text"].isalpha() and not any(c.isdigit() for c in w["text"])
                and rng.random() < 0.08 * noise):
            glued[-1] = {**p, "text": p["text"] + w["text"],
                         "box": [p["box"][0], min(p["box"][1], w["box"][1]), w["box"][2], max(p["box"][3], w["box"][3])]}
        else:
            glued.append(w)
    out = glued
    tr = doc.get("total_row", -1)
    last = max((w["row"] for w in out), default=0)
    if tr >= 0 and last > tr and rng.random() < min(0.5, 0.6 * noise):
        cut = rng.randint(tr, last - 1)
        out = [w for w in out if w["row"] <= cut]
    return out


# ---------------------------------------------------------------- invoice / table layout family
INVOICE_SHARE = 0.45   # default mix: 45% invoice / 45% thermal receipt / 10% 'photographed receipt' (receipt + forced OCR-style)
HYBRID_SHARE = 0.10
LAYOUT_MODES = ("receipt", "invoice", "mixed", "pharmacy")

INV = {
    "en": dict(
        title=["INVOICE", "Invoice", "TAX INVOICE", "SALES INVOICE", "INVOICE"],
        bill=["Bill To", "BILL TO", "Billed To", "Customer", "Sold To"], ship=["Ship To", "SHIP TO", "Deliver To"],
        no=["Invoice #", "Invoice No.", "Invoice Number", "INVOICE NO", "Inv #"],
        date=["Invoice Date", "Date", "DATE", "Issue Date"], po=["P.O.#", "PO Number", "P.O. No.", "Order No."],
        due=["Due Date", "Payment Due", "DUE DATE", "Due"],
        qty=["QTY", "Qty", "Quantity", "QTY."], desc=["DESCRIPTION", "Description", "ITEM", "Item", "Details"],
        unit=["UNIT PRICE", "Unit Price", "Price", "Rate", "PRICE"], amt=["AMOUNT", "Amount", "Total", "LINE TOTAL"],
        code=["SKU", "CODE", "Item #", "REF."],
        sub=["Subtotal", "SUBTOTAL", "Sub Total", "Sub-total"], disc=["Discount", "DISCOUNT", "Less Discount"],
        ship_fee=["Shipping", "Shipping & Handling", "Freight", "Delivery"],
        total=["TOTAL", "Total", "Total Due", "Balance Due", "Amount Due", "TOTAL DUE"],
        terms_h=["Terms & Conditions", "TERMS", "Payment Terms", "Notes"],
        terms=["Payment is due within {n} days of the invoice date.", "Please make checks payable to {co}.",
               "A late fee of 1.5% per month applies to overdue balances.", "Thank you for your business!",
               "Bank transfer: Acct {a10} Routing {a9}", "Goods remain the property of {co} until paid in full.",
               "Questions about this invoice? Call {ph}"],
        sig=["Authorized Signature", "Signature", "Signed by", "Received by"], paid=["PAID", "Paid in full"],
        tel="Tel:", web="www."),
    "es": dict(
        title=["FACTURA", "Factura", "FACTURA DE VENTA", "FACTURA", "Factura"],
        bill=["Facturar a", "FACTURAR A", "Cliente", "Datos del cliente"], ship=["Enviar a", "Dirección de envío", "ENVIAR A"],
        no=["Nº factura", "Factura Nº", "No. Factura", "N° de factura", "Factura No."],
        date=["Fecha", "Fecha de emisión", "FECHA", "Emisión"], po=["Orden de compra", "O/C", "Pedido", "Nº pedido"],
        due=["Vencimiento", "Fecha de vencimiento", "Vence", "VENCIMIENTO"],
        qty=["CANT.", "Cantidad", "CANT", "Cant."], desc=["DESCRIPCIÓN", "Descripción", "DETALLE", "CONCEPTO"],
        unit=["P. UNIT.", "Precio unit.", "PRECIO UNITARIO", "P.UNIT", "Precio"], amt=["IMPORTE", "VALOR", "TOTAL", "Valor total"],
        code=["CÓDIGO", "COD.", "Ref.", "SKU"],
        sub=["Subtotal", "SUBTOTAL", "Subtotal sin impuestos", "Base imponible"], disc=["Descuento", "DESCUENTO", "Dto."],
        ship_fee=["Envío", "Flete", "Transporte", "Gastos de envío"],
        total=["TOTAL", "Total a pagar", "VALOR TOTAL", "Importe total", "Saldo"],
        terms_h=["Condiciones de pago", "TÉRMINOS Y CONDICIONES", "Observaciones", "Notas"],
        terms=["Condiciones de pago: {n} días fecha factura.", "Favor emitir cheque a nombre de {co}.",
               "Recargo del 2% mensual por mora.", "Gracias por su preferencia", "Transferir a la cuenta {a10} Banco del Pacífico",
               "Esta factura constituye título ejecutivo.", "Consultas: {ph}"],
        sig=["Firma autorizada", "Firma", "Recibí conforme", "Recibido por"], paid=["PAGADO", "CANCELADO"],
        tel="Telf:", web="www."),
}
_FIRST = {"en": ["John", "Mary", "James", "Linda", "Robert", "Susan", "Michael", "Karen", "David", "Emma", "Peter", "Grace"],
          "es": ["Carlos", "María", "José", "Ana", "Luis", "Sofía", "Pedro", "Lucía", "Andrés", "Carmen", "Diego", "Valeria"]}
_LAST = {"en": ["Smith", "Johnson", "Brown", "Taylor", "Miller", "Davis", "Wilson", "Clark", "Walker", "Young"],
         "es": ["García", "Rodríguez", "López", "Martínez", "Pérez", "Gómez", "Torres", "Vargas", "Jiménez", "Mora"]}
_CO_NOUN = {"en": ["Repair", "Supplies", "Consulting", "Design", "Logistics", "Studio", "Systems", "Hardware", "Foods",
                   "Services", "Trading", "Motors", "Partners", "Labs"],
            "es": ["Repuestos", "Suministros", "Consultores", "Diseño", "Logística", "Estudio", "Sistemas", "Ferretería",
                   "Alimentos", "Servicios", "Comercial", "Motors", "Asociados", "Importadora"]}
_CO_SUF = {"en": ["Inc.", "LLC", "Ltd.", "Co.", "Corp.", ""], "es": ["S.A.", "Cía. Ltda.", "S.A.S.", "S.L.", "Ltda.", ""]}
_CITY = {"US": ["New York, NY 12210", "Austin, TX 78701", "Chicago, IL 60601", "Denver, CO 80202", "Miami, FL 33101"],
         "CA": ["Toronto, ON M5V 2T6", "Vancouver, BC V6B 1A1", "Calgary, AB T2P 1J9"],
         "UK": ["London EC1A 1BB", "Leeds LS1 4AP", "Bristol BS1 5TR"],
         "EC": ["Quito, Pichincha", "Guayaquil, Guayas", "Cuenca, Azuay", "Ambato, Tungurahua"],
         "CO": ["Bogotá D.C.", "Medellín, Antioquia", "Cali, Valle"], "MX": ["Ciudad de México", "Guadalajara, Jal.", "Monterrey, N.L."],
         "CL": ["Santiago, Chile", "Valparaíso", "Concepción"], "PE": ["Lima, Perú", "Arequipa", "Trujillo"],
         "ES": ["Madrid 28013", "Barcelona 08001", "Valencia 46002", "Sevilla 41001"]}
_SIGLET = "abcdefghjklmnoprstuvyzABCDEGHJKLMNPRSTW"


def _person(rng, lang):
    return f"{rng.choice(_FIRST[lang])} {rng.choice(_LAST[lang])}"


def _company(rng, lang):
    r = rng.random()
    if r < 0.35:
        base = f"{_pseudo_brand(rng).title()} {rng.choice(_CO_NOUN[lang])}"
    elif r < 0.6:
        base = f"{rng.choice(_LAST[lang])} {rng.choice(_CO_NOUN[lang])}"
    else:
        base = f"{rng.choice(['East', 'West', 'North', 'Central', 'Prime', 'Royal', 'Global', 'Andes', 'Pacific', 'Delta'])} {rng.choice(_CO_NOUN[lang])}"
    suf = rng.choice(_CO_SUF[lang])
    base = (base + " " + suf).strip()
    return base.upper() if rng.random() < 0.3 else base


def _scribble(rng):
    return "".join(rng.choice(_SIGLET) for _ in range(rng.randint(3, 8))) + rng.choice(["", "", ".", "~", "/"])


def build_invoice(rng: random.Random, code: str, hard: bool = False, vocab_split: str = "all",
                  split_seed: int = 0) -> dict:
    """Invoice / table page. Same return contract as build_clean plus page geometry (ys, rhs, bh, page_w, page_h)."""
    import datetime as _dt
    loc = LOCALES[code]
    lang, dp, region = loc["lang"], loc["dp"], loc["region"]
    T = INV[lang]
    es = lang == "es"
    # ---- number format and currency presentation
    dec, thou = loc["dec"], loc["thou"]
    if dp > 0:
        r = rng.random()
        if r >= 0.65:
            dec, thou = (".", ",") if r < 0.8 else (",", ".") if r < 0.95 else (".", "")
    csym = rng.choices([loc["sym"], "$", "€", ""], weights=[40, 12, 13, 35])[0]
    sym_style = "none" if not csym else rng.choices(["cells", "totals", "split"], weights=[2, 4, 2])[0]
    iloc = dict(loc, dec=dec, thou=thou, sym=csym)
    udp = 4 if (loc["udp"] == 4 and rng.random() < 0.3) else (0 if loc["udp"] == 0 else 2)

    def money(x, d=dp, sym=False):
        return fmt(x, d, iloc, sym=sym and bool(csym))

    # ---- page geometry: width PW, target aspect (w/h) 0.7-1.4, font shrinks so the content fits the aspect
    PW = rng.choice([640, 800, 800, 960, 1100])
    aspect = rng.uniform(0.7, 1.4)
    st = _doc_style(rng, loc, hard)
    st["case"] = rng.choices(["upper", "title", "lower"], weights=[35, 50, 15])[0]
    n_items = rng.randint(3, 14) if hard else rng.randint(1, 10)
    est_rows = 32 + 1.4 * n_items
    cw = max(PW * 0.0058, min(PW * rng.uniform(0.0088, 0.0125), PW / (aspect * est_rows * 1.45 * 2.3)))
    bh = 2.3 * cw
    L, R = 0.05 * PW, 0.95 * PW
    U = R - L
    rows: list[list[dict]] = []
    ys: list[float] = []
    rhs: list[float] = []
    cur = [0.04 * PW]

    def add(toks, rh=None, gap=0.0):
        rh = max(rh or bh, bh)
        cur[0] += gap * bh * 1.45
        ys.append(cur[0])
        rhs.append(rh)
        rows.append(toks)
        cur[0] += rh * 1.45
        return len(rows) - 1

    def tk(text, x, label="O", item_id=None, role=None, cwm=1.0, hm=1.0):
        t = {"text": text, "x": x, "label": label, "item_id": item_id, "cw": cw * cwm, "h": bh * hm}
        if role is not None:
            t["role"] = role
        elif label == "O" and item_id is None:
            t["role"] = "O"
        return t

    def flow(text, x, label="O", role=None, cwm=1.0, hm=1.0, item_id=None):
        out = []
        for k, w in enumerate(text.split()):
            lab = ("B-" if k == 0 else "I-") + "MERCHANT" if label == "MERCHANT" else label
            out.append(tk(w, x, lab, item_id, role, cwm, hm))
            x += (len(w) + 1) * cw * cwm
        return out

    def width(text, cwm=1.0):
        return len(text) * cw * cwm

    def at(text, x0, x1, align, **kw):
        """Flow `text` inside [x0, x1] (left / right / center aligned)."""
        cwm = kw.get("cwm", 1.0)
        w = width(text, cwm)
        x = x0 if align == "left" else x1 - w if align == "right" else (x0 + x1 - w) / 2
        return flow(text, x, **kw)

    def fit(text, maxw):
        ws = text.split()
        while len(ws) > 1 and width(" ".join(ws)) > maxw:
            ws.pop()
        return " ".join(ws)

    items: list[dict] = []
    # ---- data
    company = _company(rng, lang)
    street = f"{rng.randint(1, 9999)} {rng.choice(STREETS_ES if es else STREETS_EN).title()}"
    city = rng.choice(_CITY[code])
    phone = f"{rng.randint(200, 999)}-{rng.randint(100, 999)}-{rng.randint(1000, 9999)}"
    email = f"{rng.choice(['info', 'ventas', 'sales', 'billing', 'hello'])}@{_pseudo_brand(rng).lower()}.{rng.choice(['com', 'ec', 'net', 'co'])}"
    d0 = _dt.date(rng.randint(2022, 2026), rng.randint(1, 12), rng.randint(1, 28))
    d1 = d0 + _dt.timedelta(days=rng.choice([7, 15, 30, 30, 45, 60]))
    f = loc["dfmt"]

    def dfm(d):
        return {"dmy": f"{d.day:02d}/{d.month:02d}/{d.year}", "mdy": f"{d.month:02d}/{d.day:02d}/{d.year}",
                "ymd": f"{d.year}-{d.month:02d}-{d.day:02d}"}[f]

    diso = f"{d0.year:04d}-{d0.month:02d}-{d0.day:02d}"
    ec_style = code == "EC" and rng.random() < 0.65
    if ec_style:
        inv_no = f"{rng.randint(1, 9):03d}-{rng.randint(1, 9):03d}-{_digits(rng, 9)}"
    else:
        inv_no = rng.choice([f"{rng.choice(['US', 'INV', 'FA', 'F'])}-{rng.randint(1, 999):03d}", str(rng.randint(1000, 99999)),
                             f"INV-{d0.year}-{rng.randint(1, 999):04d}", f"{rng.randint(1, 9999)}/{d0.year}"])
    po_no = rng.choice([f"{rng.randint(100, 9999)}/{d0.year}", f"PO-{rng.randint(1000, 99999)}", str(rng.randint(10000, 999999))])

    # ---- header: company + title
    title = T["title"][0] if ec_style else rng.choice(T["title"])
    hv = rng.choices(["split", "title_left", "center"], weights=[6, 2, 2])[0]
    ccm = rng.choice([1.0, 1.0, 1.3, 1.6])
    tcm = rng.choice([1.6, 2.0, 2.4])
    contact = [f"{street}", city]
    if loc["idl"] and (ec_style or rng.random() < 0.5):
        contact.append(f"{loc['idl']}: {_digits(rng, loc['digits'])}" + ("001" if ec_style and loc["digits"] == 13 else ""))
    if rng.random() < 0.6:
        contact.append(f"{T['tel']} {phone}")
    if rng.random() < 0.4:
        contact.append(email)
    if rng.random() < 0.25:
        contact.append(f"{T['web']}{_pseudo_brand(rng).lower()}.com")
    if hv == "split":
        add(flow(company, L, "MERCHANT", cwm=ccm) + at(title, L, R, "right", cwm=tcm, hm=tcm), rh=bh * max(ccm, tcm))
        ha = "left"
    elif hv == "title_left":
        add(at(title, L, R, "left", cwm=tcm, hm=tcm), rh=bh * tcm)
        add(at(company, L, R, "right", label="MERCHANT", cwm=ccm), rh=bh * ccm)
        ha = "right"
    else:
        add(at(title, L, R, "center", cwm=tcm, hm=tcm), rh=bh * tcm)
        add(at(company, L, R, "center", label="MERCHANT", cwm=ccm), rh=bh * ccm)
        ha = "center"
    for ln in contact:
        add(at(ln, L, R, ha))
    if ec_style:
        add(flow(f"{'FACTURA No.'} {inv_no}", L))
        add(flow("NÚMERO DE AUTORIZACIÓN", L))
        add(flow(_digits(rng, 49), L))
        add(flow("AMBIENTE: PRODUCCIÓN   EMISIÓN: NORMAL", L))

    # ---- meta + bill/ship band
    bill_lines = [rng.choice(T["bill"]), _person(rng, lang)]
    if rng.random() < 0.5:
        bill_lines.append(_company(rng, lang))
    bill_lines += [f"{rng.randint(1, 9999)} {rng.choice(STREETS_ES if es else STREETS_EN).title()}", rng.choice(_CITY[code])]
    if ec_style:
        bill_lines.append("RUC/CI: " + _digits(rng, rng.choice((10, 13))))
    has_ship = rng.random() < 0.55
    ship_lines = [rng.choice(T["ship"]), _person(rng, lang),
                  f"{rng.randint(1, 9999)} {rng.choice(STREETS_ES if es else STREETS_EN).title()}", rng.choice(_CITY[code])] if has_ship else []
    meta = []  # (label, value, label_of_value)
    if not ec_style:
        meta.append((rng.choice(T["no"]), inv_no, "O"))
    meta.append((rng.choice(T["date"]), dfm(d0), "B-DATE"))
    if rng.random() < 0.6:
        meta.append((rng.choice(T["po"]), po_no, "O"))
    if rng.random() < 0.8:
        meta.append((rng.choice(T["due"]), dfm(d1), "O"))
    if rng.random() < 0.3:
        meta.insert(0, meta.pop())  # rotate: not always 'invoice #' first
    meta_pos = rng.choices(["right", "stack"], weights=[7, 3])[0]
    if meta_pos == "stack":
        lx, vx = L, L + 0.2 * U
        for k, (lb, vl, lv) in enumerate(meta):
            add(flow(lb, lx) + flow(vl, vx, lv), gap=0.8 if k == 0 else 0.0)
    x_ship = L + 0.30 * U
    x_meta = L + 0.64 * U
    val_right = rng.random() < 0.6
    nb = max(len(bill_lines), len(ship_lines), len(meta) if meta_pos == "right" else 0)
    for k in range(nb):
        toks = []
        if k < len(bill_lines):
            toks += flow(fit(bill_lines[k], 0.28 * U), L)
        if k < len(ship_lines):
            toks += flow(fit(ship_lines[k], 0.30 * U), x_ship)
        if meta_pos == "right" and k < len(meta):
            lb, vl, lv = meta[k]
            toks += flow(lb, x_meta)
            toks += at(vl, x_meta + 0.2 * U, R, "right", label=lv) if val_right else flow(vl, x_meta + 0.2 * U, lv)
        add(toks, gap=1.0 if k == 0 else 0.0)

    # ---- table columns
    has_qty, has_unit, has_code = rng.random() < 0.85, rng.random() < 0.8, rng.random() < 0.15
    order = rng.choices([["qty", "desc", "unit", "amt"], ["desc", "qty", "unit", "amt"], ["desc", "unit", "qty", "amt"],
                         ["qty", "desc", "amt", "unit"]], weights=[4, 2.5, 1, 0.5])[0]
    order = [c for c in order if (c != "qty" or has_qty) and (c != "unit" or has_unit)]
    if has_code:
        order = ["code"] + order
    wfrac = {"qty": 0.09, "unit": 0.18, "amt": 0.18, "code": 0.12}
    wd = U * (1 - sum(wfrac[c] for c in order if c != "desc"))
    reg, x = {}, L
    for c in order:
        w = wd if c == "desc" else U * wfrac[c]
        reg[c] = (x, x + w)
        x += w
    pad = 0.5 * cw
    num_align = "right" if rng.random() < 0.8 else "left"
    qty_align = rng.choice(["right", "center", "left"])
    hdr_same = rng.random() < 0.75
    hdr_txt = {c: rng.choice(T[c]) for c in ("qty", "desc", "unit", "amt", "code")}

    def calign(c):
        return "left" if c in ("desc", "code") else (qty_align if c == "qty" else num_align)

    def cell(c, text, **kw):
        x0, x1 = reg[c]
        return at(text, x0 + pad, x1 - pad, calign(c), **kw)

    hdr = []
    for c in order:
        x0, x1 = reg[c]
        al = calign(c) if hdr_same else "center"
        hdr += at(hdr_txt[c], x0 + pad, x1 - pad, al)
    add(hdr, gap=1.0)

    # ---- items
    maxc = max(12, min(48, int((reg["desc"][1] - reg["desc"][0] - 2 * pad) / cw) - 1))
    wrap_p = 0.6 if hard else 0.35
    ipg = rng.choice([0.0, 0.0, 0.25, 0.6])
    cells_sym = sym_style == "cells"
    subtotal = Decimal(0)
    for _ in range(n_items):
        wrap = rng.random() < wrap_p
        lines, ent, ean, weighable = _compose(rng, lang, region, vocab_split, split_seed, st, maxc, wrap, 3)
        name = " ".join(w for ln in lines for w in ln)
        r = rng.random()
        if not has_qty and not has_unit:
            qty_i = 1
        elif r < 0.78:
            qty_i = rng.choice([1, 1, 2, 2, 3, 4, 5, 6, 10, 12])
        elif r < 0.9:
            qty_i = Decimal(rng.choice(["0.5", "1.5", "2.5", "3.5", "7.5"]))
        else:
            qty_i = rng.choice([20, 24, 50, 100])
        if not has_qty:
            qty_i = 1
        qty = Decimal(qty_i)
        if dp == 0:
            unit = Decimal(rng.randint(2, 2000) * 500)
        else:
            lo, hi = rng.choice([(100, 3000), (500, 20000), (2000, 150000)])
            unit = Decimal(rng.randint(lo, hi)) / 100
            if udp == 4:
                unit += Decimal(rng.randint(0, 99)) / 10000
            unit = quant(unit, udp)
        price = quant(qty * unit, dp)
        idx = len(items)
        qty_s = f"{qty:f}".replace(".", dec) if qty != qty.to_integral_value() else str(int(qty))
        udisp, pdisp = money(unit, udp, cells_sym), money(price, dp, cells_sym)
        subtotal += price
        num_row = 0 if (rng.random() < 0.85 or len(lines) == 1) else len(lines) - 1
        rws = []
        for k, ln in enumerate(lines):
            toks = flow(" ".join(ln), reg["desc"][0] + pad, item_id=idx)
            if k == num_row:
                if has_code:
                    toks += cell("code", rng.choice("ABCDEFGHKLMNPRSTUVWXZ") + _digits(rng, rng.choice((3, 4, 5))))
                if has_qty:
                    toks += cell("qty", qty_s, item_id=idx)
                if has_unit:
                    toks += cell("unit", udisp, item_id=idx)
                toks += cell("amt", pdisp, item_id=idx)
            rws.append(add(toks, gap=ipg if k == 0 else 0.0))
        items.append({"name": name, "qty": qty_s if has_qty else None, "unit_price": udisp if has_unit else None,
                      "price": pdisp, "kind": "product", "rows": rws, "n_rows": len(rws), "price_num": str(price)})

    # ---- totals (Decimal-exact, tax exclusive: items - discount + tax + delivery == total)
    discount = quant(subtotal * Decimal(rng.randint(5, 15)) / 100, dp) if rng.random() < 0.25 else Decimal(0)
    base = subtotal - discount
    delivery = (quant(Decimal(rng.randint(5, 60)), dp) if dp else Decimal(rng.randint(2, 40) * 500)) if rng.random() < 0.3 else Decimal(0)
    rates = list(loc["rates"]) + [Decimal(x) for x in (["0.15", "0.12", "0.21", "0.16"] if es else ["0.0625", "0.20", "0.08", "0.10"])]
    rate = rng.choice(rates)
    tax = quant(base * rate, dp)
    total = base + tax + delivery
    rpct = f"{(rate * 100).normalize():f}%"
    taxname = (loc["tax"] if es or loc["tax"] != "TAX" else rng.choice(["Sales Tax", "Tax"])) if not ec_style else "IVA"
    tsplit = sym_style == "split"
    tsym = sym_style in ("totals", "cells")
    vedge = reg["amt"][1] - pad if order[-1] == "amt" else R
    lab_left = rng.random() < 0.6
    lab_x = vedge - 0.42 * U
    big = rng.random() < 0.4

    def trow(label, val, vlabel="O", vrole=None, minus=False, cwm=1.0, hm=1.0, gap=0.0, pct=None):
        s = money(val, dp, tsym)
        s = ("-" + s) if minus else s
        toks = []
        lt = label
        w_lab = width(lt + (" " + pct if pct else ""), cwm)
        lx = lab_x if lab_left else vedge - 0.2 * U - w_lab
        toks += flow(lt, lx, cwm=cwm, hm=hm)
        if pct:
            toks += flow(pct, lx + width(lt + " ", cwm), cwm=cwm, hm=hm)
        if tsplit and not minus:
            vt = money(val, dp, False)
            toks += [tk(vt, vedge - width(vt, cwm), vlabel, None, vrole, cwm, hm)]
            toks += [tk(csym, vedge - width(vt, cwm) - (len(csym) + 0.6) * cw * cwm, "O", None, "CURRENCY", cwm, hm)]
            s = vt
        else:
            toks += [tk(s, vedge - width(s, cwm), vlabel, None, vrole, cwm, hm)]
        add(toks, rh=bh * hm, gap=gap)
        return s

    sub_total = {}
    stamp_row = len(rows)
    if ec_style:
        sub_total["subtotal"] = trow("SUBTOTAL SIN IMPUESTOS", subtotal, vrole="SUBTOTAL", gap=0.5)
        trow("SUBTOTAL", base, vrole="TAX_BASE", pct=rpct)
        trow("SUBTOTAL", Decimal(0), vrole="TAX_BASE", pct="0%")
        if discount:
            sub_total["discount"] = trow("DESCUENTO", discount, vrole="DISCOUNT", minus=True)
        if delivery:
            sub_total["delivery"] = trow("ENVIO", delivery, vrole="DELIVERY")
        tax_s = trow("IVA", tax, vlabel="B-TAX", pct=rpct)
        tot_s = trow("VALOR TOTAL", total, vlabel="B-TOTAL", cwm=1.25 if big else 1.0, hm=1.25 if big else 1.0)
    else:
        sub_total["subtotal"] = trow(rng.choice(T["sub"]), subtotal, vrole="SUBTOTAL", gap=0.5)
        if discount:
            sub_total["discount"] = trow(rng.choice(T["disc"]), discount, vrole="DISCOUNT", minus=True)
        if delivery:
            sub_total["delivery"] = trow(rng.choice(T["ship_fee"]), delivery, vrole="DELIVERY")
        tax_s = trow(taxname, tax, vlabel="B-TAX", pct=rpct)
        tot_s = trow(rng.choice(T["total"]), total, vlabel="B-TOTAL", cwm=1.25 if big else 1.0, hm=1.25 if big else 1.0)
    sub_total["tax"] = tax_s
    if rng.random() < 0.25:  # PAID stamp left of the totals block (distractor)
        rows[stamp_row] += flow(rng.choice(T["paid"]), L + 0.05 * U, cwm=1.6, hm=1.6)
        rhs[stamp_row] = max(rhs[stamp_row], bh * 1.6)

    # ---- footer anchored to the bottom of the page: signature scribbles + terms/payment notes
    n_terms = rng.randint(1, 4)
    term_ls = rng.sample(T["terms"], n_terms)
    foot_rows = 1 + 2 + n_terms + 1
    foot_h = foot_rows * bh * 1.45 + 1.2 * bh
    y_foot = max(cur[0] + 1.2 * bh, PW / aspect - 0.04 * PW - foot_h)
    cur[0] = y_foot
    sx = rng.choice([L + 0.03 * U, L + 0.55 * U])
    if rng.random() < 0.75:
        sc = flow(_scribble(rng), sx + 0.03 * U, cwm=1.5, hm=1.6)
        add(sc, rh=bh * 1.6)
        add(flow("_" * 22, sx, cwm=1.0))
        add(flow(rng.choice(T["sig"]), sx))
    else:
        add([], rh=bh)
        add(flow(rng.choice(T["sig"]) + ":", sx) + flow("_" * 20, sx + 0.22 * U))
        add([], rh=bh)
    add(flow(rng.choice(T["terms_h"]), L), gap=0.3)
    for t in term_ls:
        add(flow(t.format(n=rng.choice([7, 15, 30, 45]), co=company, a10=_digits(rng, 10), a9=_digits(rng, 9), ph=phone), L))
    if rng.random() < 0.5:
        add(flow(rng.choice(["Page 1 of 1", "Thank you!"] if not es else ["Pág. 1 de 1", "¡Gracias!"]), L), gap=0.2)
    page_h = cur[0] + 0.04 * PW

    return dict(code=code, rows=rows, items=items, sub_total=sub_total, merchant=company, date=diso, total=tot_s,
                tax=tax_s, ys=ys, rhs=rhs, bh=bh, page_w=PW, page_h=page_h, layout="invoice",
                accounting=dict(subtotal=str(subtotal), discount=str(discount), tax=str(tax), tax_included=False,
                                tip="0", total=str(total), delivery=str(delivery)))


# ---------------------------------------------------------------- noise
def _is_amount(t: str) -> bool:
    return any(c.isdigit() for c in t) and not t.endswith("%") and ":" not in t and "/" not in t and "-" not in t[1:]


def _split_pos(t: str):
    """Index just after the last decimal separator of an amount like '0.99' / '12,50' / '1.2345'."""
    for i in range(len(t) - 2, 0, -1):
        if t[i] in ".," and t[i + 1:].isdigit() and t[:i].replace(",", "").replace(".", "").lstrip("-$S/£").isdigit():
            return i + 1
    return None


def apply_noise(rng: random.Random, doc: dict, noise: float, ocr: dict | None = None) -> list[dict]:
    """Flatten rows to word dicts with boxes and inject OCR errors. noise in [0,1]; 0 = clean.
    `ocr` (from `_ocr_config`) additionally renders the page OCR-style: phrase boxes, truncation, merged neighbours,
    token dropout and phone-photo geometry (its info dict is stored in ocr['info'])."""
    words = []
    ys, rhs = doc.get("ys"), doc.get("rhs")
    pw = doc.get("page_w", W)
    for r, row in enumerate(doc["rows"]):
        for t in row:
            cw = t.get("cw", CW)
            if ys is None:  # receipt strip: fixed pitch
                y0, y1 = r * RH + 10, r * RH + 32
            else:  # invoice page: explicit row tops, tokens vertically centred in their row
                h = t.get("h", doc["bh"])
                y0 = ys[r] + (rhs[r] - h) / 2
                y1 = y0 + h
            w = {"text": t["text"], "label": t["label"], "row": r,
                 "box": [t["x"], y0, t["x"] + len(t["text"]) * cw, y1]}
            if t["item_id"] is not None:
                w["item_id"] = t["item_id"]
            if "role" in t:
                w["role"] = t["role"]
            if t.get("dy"):  # vertically staggered cell (pharmacy totals values)
                w["box"][1] += t["dy"]
                w["box"][3] += t["dy"]
            words.append(w)
    if noise > 0:
        words = _chars(rng, words, noise)
        words = _glue(rng, words, doc, noise)
        words = _split(rng, words, noise, doc)
        if doc.get("item_layout") == "below":
            words = _pharm_noise(rng, words, doc, noise)
    if ocr:
        words = _ocr_style(rng, words, doc, ocr)
    if noise > 0 or ocr:
        _geometry(rng, words, noise, pw)
    if ocr and ocr["photo"] > 0:
        _photo(rng, words, ocr["photo"], pw)
    for w in words:
        w["box"] = [int(round(v)) for v in w["box"]]
        w["box"][2] = max(w["box"][2], w["box"][0] + 1)
        w["box"][3] = max(w["box"][3], w["box"][1] + 1)
    return words


def _chars(rng, words, noise):
    for w in words:
        t = w["text"]
        if t.upper() == "TAX" and rng.random() < 0.5 * noise:
            t = "T4X"
        elif t.isalpha() and w["label"] == "O":
            if "O" in t and rng.random() < 0.2 * noise:
                t = t.replace("O", "0", 1)
            if "I" in t and rng.random() < 0.15 * noise:
                t = t.replace("I", "1", 1)
        elif _is_amount(t) and w["label"] == "O" and "item_id" in w and rng.random() < 0.05 * noise:
            t = t.replace("0", "O", 1)
        w["text"] = t
    return words


def _glue(rng, words, doc, noise):
    """Name's last word + price glued in one box ('CEBO' + '0.30' -> 'CEBO.30'), single-row items only."""
    out, i = [], 0
    while i < len(words):
        w = words[i]
        nxt = words[i + 1] if i + 1 < len(words) else None
        if (nxt and w.get("item_id") is not None and nxt.get("item_id") == w["item_id"] and w["row"] == nxt["row"]
                and w["text"].isalpha() and w["label"] == "O" and _is_amount(nxt["text"])
                and (doc.get("layout") != "invoice" or re.search(r"[.,]\d{2,4}$", nxt["text"]))  # invoices: never glue a qty
                and rng.random() < 0.35 * noise):
            p = nxt["text"]
            glued = w["text"] + (p[1:] if p.startswith(("0.", "0,")) else p)
            out.append({**w, "text": glued, "box": [w["box"][0], w["box"][1], nxt["box"][2], nxt["box"][3]]})
            i += 2
            continue
        out.append(w)
        i += 1
    return out


def _split(rng, words, noise, doc=None):
    inv = bool(doc) and doc.get("layout") == "invoice"
    out = []
    for w in words:
        t = w["text"]
        k = _split_pos(t) if _is_amount(t) else None
        if k and inv and len(t) - k < 2:  # invoices: a decimal quantity ('2.5') is not an amount that gets split
            k = None
        if k and rng.random() < 0.5 * noise:
            x0, y0, x1, y1 = w["box"]
            xm = x0 + (x1 - x0) * k / len(t)
            lab = w["label"]
            lab2 = ("I-" + lab[2:]) if lab != "O" else "O"
            out.append({**w, "text": t[:k], "box": [x0, y0, xm, y1]})
            out.append({**w, "text": t[k:], "box": [xm, y0, x1, y1], "label": lab2})
        else:
            out.append(w)
    return out


def _geometry(rng, words, noise, pw=W):
    th = math.radians(rng.uniform(-3, 3) * noise)
    c, s = math.cos(th), math.sin(th)
    cx, cy = pw / 2, max(w["box"][3] for w in words) / 2
    for w in words:
        x0, y0, x1, y1 = w["box"]
        pts = [(c * (x - cx) - s * (y - cy) + cx, s * (x - cx) + c * (y - cy) + cy) for x in (x0, x1) for y in (y0, y1)]
        jx, jy = rng.uniform(-2, 2) * noise, rng.uniform(-2, 2) * noise
        w["box"] = [min(p[0] for p in pts) + jx, min(p[1] for p in pts) + jy,
                    max(p[0] for p in pts) + jx, max(p[1] for p in pts) + jy]


# ---------------------------------------------------------------- OCR-style rendering (phrase boxes, dropout, photo)
OCR_MODES = ("auto", "off", "on", "nodrop")
_NUMTOK = re.compile(r"^[\d.,\-$]+$")
_AMT = re.compile(r"^[^\d\s]{0,3}-?\d{1,3}([.,]\d{3})*[.,]\d{1,4}$|^[^\d\s]{0,3}-?\d+[.,]\d{1,4}$")
# words that start a row-keyword the feature layer derives a role from (phase2/features._KW): never truncated
_KWPFX = ("SUB", "DES", "TIP", "PRO", "SER", "SVC", "ENV", "DEL", "FLE", "DOM", "EFE", "CAS", "CAM", "CHA", "TAR",
          "CAR", "PAG", "PAI", "TEN", "VIS", "MAS", "DEB", "CRE", "DTO", "AHO", "SAV", "COU", "GRA", "BAS", "TAR",
          "NET", "GRA", "TAX", "IVA", "TOT")


def _ocr_config(rng: random.Random, layout: str, mode: str, noise: float, hard: bool) -> dict | None:
    """Sample the OCR-style knobs of one document (None = classic token-level output). mode: auto (probabilistic,
    only when noise > 0) | off | on (always, with dropout) | nodrop (always, recall 100%)."""
    if mode == "off" or (mode == "auto" and noise <= 0):
        return None
    inv = layout in ("invoice", "pharmacy")  # a photographed pharmacy ticket comes back as phrase boxes like an invoice
    if mode == "auto" and rng.random() >= ((0.95 if hard else 0.85) if layout == "invoice" else (0.6 if hard else 0.45)):
        return None
    phrase = rng.choices([0.0, 0.6, 1.0], weights=[0.2, 0.25, 0.55] if inv else [0.5, 0.2, 0.3])[0]
    if mode in ("on", "nodrop"):
        phrase = rng.choice([0.6, 1.0])
    recall = rng.uniform(0.6, 0.95) if (mode == "on" or (mode == "auto" and rng.random() < 0.75)) else 1.0
    photo = rng.uniform(0.3, 1.0) if (mode != "auto" or rng.random() < 0.7) else 0.0
    return {"phrase": phrase, "nbr": 0.25 if rng.random() < 0.6 else 0.0, "trunc": 0.06, "recall": recall, "photo": photo}


def _mergeable(w: dict) -> bool:
    if w["label"] != "O" and not w["label"].endswith("MERCHANT"):
        return False
    t = w["text"]
    if "role" in w:
        if w["role"] != "O":
            return False
        return w.get("item_id") is None
    if _NUMTOK.match(t) and any(c.isdigit() for c in t):  # amounts / qty / row-keyword numbers keep their own box
        return False
    return not _AMT.match(t)


def _union(a: dict, b: dict) -> dict:
    lab = a["label"]
    if lab.endswith("MERCHANT"):
        lab = "B-MERCHANT"
    return {**a, "text": a["text"] + " " + b["text"], "label": lab,
            "box": [min(a["box"][0], b["box"][0]), min(a["box"][1], b["box"][1]),
                    max(a["box"][2], b["box"][2]), max(a["box"][3], b["box"][3])]}


def _item_part_counts(words, items):
    """Per GT item: name words / price boxes / qty boxes that carry it (text-based, approximate)."""
    cnt = [{"name": 0, "price": 0, "qty": 0} for _ in items]
    for w in words:
        k = w.get("item_id")
        if k is None or not (0 <= k < len(items)):
            continue
        it, t = items[k], w["text"]
        pr, qy = it.get("price") or "", it.get("qty")
        tt = t.replace("O", "0").replace("o", "0")
        if t == pr or (len(tt) >= 2 and _NUMTOK.match(tt) and (pr.endswith(tt) or pr.startswith(tt))):
            cnt[k]["price"] += 1
        elif qy and _NUMTOK.match(tt) and (tt == qy or (tt.isdigit() and len(tt) <= 2)):
            cnt[k]["qty"] += 1
        elif _NUMTOK.match(tt):
            pass  # unit price: not needed by the item matcher
        elif re.search(r"[.,]?\d[\d.,]*$", t) and len(pr) >= 2 and t.endswith(pr[-2:]):
            cnt[k]["name"] += len(t.split())  # glued name+price box counts for both
            cnt[k]["price"] += 1
        else:
            cnt[k]["name"] += len(t.split())  # words, not boxes: phrase merging must not change the count
    return cnt


def _ocr_style(rng, words, doc, cfg):
    items = doc["items"]
    before = _item_part_counts(words, items)
    info = {"phrase_p": cfg["phrase"], "recall_target": round(cfg["recall"], 3), "photo": round(cfg["photo"], 3)}
    n0 = len(words)
    # 1. phrase boxes: adjacent same-row, same-item, same-role words of a flow become one box
    if cfg["phrase"] > 0:
        out = []
        for w in words:
            p = out[-1] if out else None
            if (p and p["row"] == w["row"] and p.get("item_id") == w.get("item_id") and _mergeable(p) and _mergeable(w)
                    and p.get("role") == w.get("role") and p["label"].endswith("MERCHANT") == w["label"].endswith("MERCHANT")
                    and w["box"][0] - p["box"][2] <= 0.8 * (p["box"][3] - p["box"][1])
                    and rng.random() < cfg["phrase"]):
                out[-1] = _union(p, w)
            else:
                out.append(w)
        words = out
    # 2. merged neighbours: header/meta/footer words of different cells fused into one box
    if cfg["nbr"] > 0:
        out = []
        for w in words:
            p = out[-1] if out else None
            if (p and p["row"] == w["row"] and p.get("item_id") is None and w.get("item_id") is None
                    and _mergeable(p) and _mergeable(w) and p.get("role") == w.get("role")
                    and not p["label"].endswith("MERCHANT") and not w["label"].endswith("MERCHANT")
                    and 0 <= w["box"][0] - p["box"][2] <= 3.0 * (p["box"][3] - p["box"][1])
                    and rng.random() < cfg["nbr"]):
                out[-1] = _union(p, w)
            else:
                out.append(w)
        words = out
    n_merged = n0 - len(words)
    # 3. truncated words ('AMOUNT' -> 'AMO'): only header/label words, never keyword-like or item words
    n_tr = 0
    for w in words:
        t = w["text"]
        if (w["label"] == "O" and w.get("item_id") is None and t.isalpha() and len(t) >= 5
                and not t.upper().startswith(_KWPFX) and rng.random() < cfg["trunc"]):
            keep = max(3, int(len(t) * rng.uniform(0.45, 0.8)))
            x0, _, x1, _ = w["box"]
            w["text"] = t[:keep]
            w["box"][2] = x0 + (x1 - x0) * keep / len(t)
            n_tr += 1
    # 4. dropout: every box vanishes with p = 1 - recall (fields at half rate, merchant at a third)
    n_drop = 0
    if cfg["recall"] < 1.0:
        pd = 1.0 - cfg["recall"]
        kept = []
        for w in words:
            lab = w["label"][2:] if w["label"] != "O" else ""
            p = pd * (0.35 if lab == "MERCHANT" else 0.5 if lab in ("TOTAL", "TAX", "DATE") else 1.0)
            if rng.random() < p:
                n_drop += 1
            else:
                kept.append(w)
        if len(kept) < 3:
            kept, n_drop = words, 0
        words = kept
    after = _item_part_counts(words, items)
    ok = 0
    for b, a, it in zip(before, after, items):
        lost = a["name"] < b["name"] or a["price"] < b["price"] or (it.get("qty") not in (None, "") and a["qty"] < b["qty"])
        ok += 0 if lost else 1
    info.update({"n_merged": n_merged, "n_truncated": n_tr, "n_dropped": n_drop,
                 "items_recoverable": ok, "n_items": len(items),
                 "ocr_recall_ceiling": round(ok / len(items), 4) if items else 1.0})
    cfg["info"] = info
    return words


def _photo(rng, words, s, pw):
    """Phone-photo-of-a-screen geometry: rotation, shear, keystone (perspective), anisotropic scaling, and box jitter
    of up to ~15% of the box height. Boxes stay axis-aligned (bounding rectangle of the warped quad)."""
    ph = max(w["box"][3] for w in words)
    cx, cy = pw / 2, ph / 2
    th = math.radians(max(-6.0, min(6.0, rng.gauss(0, 2.2))) * s)
    c, sn = math.cos(th), math.sin(th)
    kx, g, g2 = rng.uniform(-0.05, 0.05) * s, rng.uniform(-0.14, 0.14) * s, rng.uniform(-0.06, 0.06) * s
    for w in words:
        x0, y0, x1, y1 = w["box"]
        h = max(1.0, y1 - y0)
        pts = []
        for x, y in ((x0, y0), (x1, y0), (x0, y1), (x1, y1)):
            f = 1 + g * ((y - cy) / max(1.0, ph))
            xx = cx + (x - cx) * f + kx * (y - cy)
            yy = cy + (y - cy) * (1 + g2 * ((x - cx) / max(1.0, pw)))
            pts.append((c * (xx - cx) - sn * (yy - cy) + cx, sn * (xx - cx) + c * (yy - cy) + cy))
        a, b = rng.uniform(-0.15, 0.15) * h * s, rng.uniform(-0.15, 0.15) * h * s
        d0, d1 = rng.uniform(-0.12, 0.12) * h * s, rng.uniform(-0.12, 0.12) * h * s
        w["box"] = [min(p[0] for p in pts) + a, min(p[1] for p in pts) + d0, max(p[0] for p in pts) + b,
                    max(p[1] for p in pts) + d1]
    mx, my = min(w["box"][0] for w in words), min(w["box"][1] for w in words)
    for w in words:  # translate into the positive quadrant (relative geometry is what the model sees)
        if mx < 2:
            w["box"][0] -= mx - 2
            w["box"][2] -= mx - 2
        if my < 2:
            w["box"][1] -= my - 2
            w["box"][3] -= my - 2


# ---------------------------------------------------------------- public API
def _layout_of(layouts: str, rng: random.Random, share: float, pharmacy_share: float = PHARMACY_SHARE,
               seed: int = 0, i: int = 0) -> tuple[str, bool]:
    """(layout, force_ocr). mixed: `share` invoices, HYBRID_SHARE thermal receipts rendered OCR-style on purpose
    (phrase boxes + dropout + photo geometry), the rest plain thermal receipts; `pharmacy_share` of the thermal docs
    (either kind) become the 'values-then-name' pharmacy layout. That draw uses its own generator keyed by (seed, i), so
    every non-pharmacy document of the mix is exactly what it was before the variant existed."""
    if layouts == "mixed":
        r = rng.random()
        if r < share:
            return "invoice", False
        if random.Random(seed * 7_919_003 + i * 31 + 17).random() < pharmacy_share:
            return "pharmacy", r < share + HYBRID_SHARE
        return "receipt", r < share + HYBRID_SHARE
    if layouts == "pharmacy":
        return "pharmacy", False
    return layouts, False


def generate(i: int, seed: int = 0, noise: float = 0.3, hard: bool = False, vocab_split: str = "all",
             split_seed: int = 0, layouts: str = "mixed", ocr: str = "auto", invoice_share: float = INVOICE_SHARE,
             pharmacy_share: float = PHARMACY_SHARE) -> dict:
    """One document. layouts: receipt | invoice | pharmacy | mixed (invoice_share invoices + HYBRID_SHARE photographed receipts,
    rest thermal receipts; pharmacy_share of the thermal ones are the pharmacy 'values-then-name' layout: doc['item_layout']=='below').
    ocr: auto (OCR-style with some probability when noise > 0) | off | on | nodrop (see `_ocr_config`).
    layouts='receipt', ocr='off' reproduces the pre-invoice generator output bit for bit (plus the layout/ocr keys)."""
    if vocab_split not in ("all", "train", "dev"):
        raise ValueError(f"vocab_split must be all|train|dev, got {vocab_split!r}")
    if layouts not in LAYOUT_MODES:
        raise ValueError(f"layouts must be one of {LAYOUT_MODES}, got {layouts!r}")
    if ocr not in OCR_MODES:
        raise ValueError(f"ocr must be one of {OCR_MODES}, got {ocr!r}")
    rng = random.Random(seed * 1_000_003 + i)
    layout, force_ocr = _layout_of(layouts, rng, invoice_share, pharmacy_share, seed, i)
    code = _pick_locale(rng, layout)
    if layout == "invoice":
        d = build_invoice(rng, code, hard, vocab_split, split_seed)
    elif layout == "pharmacy":
        d = build_clean(rng, code, hard, vocab_split, split_seed, item_layout="below")
    else:
        d = build_clean(rng, code, hard, vocab_split, split_seed)
    if hard:
        noise = min(1.0, noise + 0.25)
    cfg = _ocr_config(rng, layout, "on" if (force_ocr and ocr == "auto" and noise > 0) else ocr, noise, hard)
    words = apply_noise(rng, d, noise, cfg)
    ys = [w["box"][3] for w in words]
    gt = {"MERCHANT": d["merchant"], "DATE": d["date"], "TOTAL": d["total"], "TAX": d["tax"]}
    info = {"on": False, "ocr_recall_ceiling": 1.0}
    if cfg:
        info = {"on": True, **cfg["info"]}
    out = {
        "id": f"synth_{seed}_{i:06d}", "source": "synth", "locale": code, "lang": LOCALES[code]["lang"],
        "image": None, "image_sha256": None,
        "width": max(d.get("page_w", W), max(w["box"][2] for w in words) + 5) if layout in ("invoice", "pharmacy") else W,
        "height": max(ys) + 20, "noise": noise,
        "words": words, "ground_truth": gt, "fields_available": [k for k, v in gt.items() if v],
        "line_items": d["items"], "sub_total": d["sub_total"], "accounting": d["accounting"],
        "layout": "receipt" if layout == "pharmacy" else layout, "ocr": info,
    }
    if layout == "pharmacy":  # thermal receipt whose items read numbers-row-then-name-row (only these docs carry the key)
        out["item_layout"] = "below"
    return out


def ocr_recall_ceiling(docs: list[dict]) -> float | None:
    """Corpus-level upper bound of line-item recall for ANY model: GT items whose price/qty/name boxes all survived
    the OCR dropout / total GT items (docs without OCR info count as fully recoverable)."""
    n = sum(len(d["line_items"]) for d in docs)
    if not n:
        return None
    ok = sum(d.get("ocr", {}).get("items_recoverable", len(d["line_items"])) for d in docs)
    return ok / n


def reconciles(doc: dict) -> bool:
    a = doc["accounting"]
    items = sum((Decimal(it["price_num"]) for it in doc["line_items"]), Decimal(0))
    tax = Decimal(0) if a["tax_included"] else Decimal(a["tax"])
    return (items - Decimal(a["discount"]) + tax + Decimal(a["tip"]) + Decimal(a.get("delivery", "0"))
            == Decimal(a["total"]))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=50000)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--out", required=True)
    ap.add_argument("--noise", type=float, default=0.3, help="0 = clean .. 1 = heavy PP-OCR-style errors")
    ap.add_argument("--hard", action="store_true",
                    help="harder mix: more wrapping/weights/item discounts/distractors, noise +0.25")
    ap.add_argument("--vocab-split", choices=["all", "train", "dev"], default="all",
                    help="product vocabulary hold-out: train and dev product names are disjoint")
    ap.add_argument("--split-seed", type=int, default=0, help="seed of the vocabulary train/dev partition")
    ap.add_argument("--layouts", default="mixed",
                    help="receipt | invoice | mixed (default; --invoice-share of the docs are invoices); a comma list "
                         "containing both receipt and invoice (e.g. receipt,invoice) means mixed")
    ap.add_argument("--invoice-share", type=float, default=INVOICE_SHARE, help="share of invoice docs when mixed")
    ap.add_argument("--pharmacy-share", type=float, default=PHARMACY_SHARE,
                    help="share of the thermal-receipt docs that use the pharmacy 'values-then-name' layout when mixed")
    ap.add_argument("--ocr", choices=OCR_MODES, default="auto",
                    help="OCR-style output (phrase boxes, dropout, truncation, photo geometry): auto = probabilistic "
                         "when noise > 0, off = classic token-level output, on = always, nodrop = always but no dropout")
    ap.add_argument("--progress-every", type=int, default=5000)
    a = ap.parse_args()
    parts = {p.strip() for p in a.layouts.split(",") if p.strip()}
    if not parts or not parts <= set(LAYOUT_MODES):
        ap.error(f"--layouts must be made of {LAYOUT_MODES}, got {a.layouts!r}")
    layouts = "mixed" if ("mixed" in parts or parts == {"receipt", "invoice"}) else next(iter(parts))
    out = Path(a.out) / "labels"
    out.mkdir(parents=True, exist_ok=True)
    for i in range(a.n):
        d = generate(i, a.seed, a.noise, a.hard, a.vocab_split, a.split_seed, layouts, a.ocr, a.invoice_share,
                     a.pharmacy_share)
        (out / f"{d['id']}.json").write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
        if a.progress_every and (i + 1) % a.progress_every == 0:
            print(f"synth: {i + 1}/{a.n}", flush=True)
    print(f"synth: {a.n} docs -> {out} (vocab_split={a.vocab_split}, hard={a.hard}, layouts={layouts}, ocr={a.ocr})",
          flush=True)


if __name__ == "__main__":
    main()
