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
def _tok(text, x, label="O", item_id=None):
    return {"text": text, "x": x, "label": label, "item_id": item_id}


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


def _pick_locale(rng: random.Random) -> str:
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


def _compose(rng, lang, region, split, ss, st, maxc, wrap, max_lines):
    """One printed product: returns (lines[list[list[str]]], entry, ean|None, is_weighable).
    Retries until the PRINTED words satisfy the vocab split, falling back to the bare head."""
    pool = _pool(lang, region, split, ss)
    cats = [c for c in pool if pool[c]]
    if not cats:
        pool = _pool(lang, region, "all", ss)
        cats = [c for c in pool if pool[c]]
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
                split_seed: int = 0) -> dict:
    """Clean receipt as rows of tokens + metadata. No noise."""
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


# ---------------------------------------------------------------- noise
def _is_amount(t: str) -> bool:
    return any(c.isdigit() for c in t) and not t.endswith("%") and ":" not in t and "/" not in t and "-" not in t[1:]


def _split_pos(t: str):
    """Index just after the last decimal separator of an amount like '0.99' / '12,50' / '1.2345'."""
    for i in range(len(t) - 2, 0, -1):
        if t[i] in ".," and t[i + 1:].isdigit() and t[:i].replace(",", "").replace(".", "").lstrip("-$S/£").isdigit():
            return i + 1
    return None


def apply_noise(rng: random.Random, doc: dict, noise: float) -> list[dict]:
    """Flatten rows to word dicts with boxes and inject OCR errors. noise in [0,1]; 0 = clean."""
    words = []
    for r, row in enumerate(doc["rows"]):
        for t in row:
            w = {"text": t["text"], "label": t["label"], "row": r,
                 "box": [t["x"], r * RH + 10, t["x"] + len(t["text"]) * CW, r * RH + 32]}
            if t["item_id"] is not None:
                w["item_id"] = t["item_id"]
            words.append(w)
    if noise > 0:
        words = _chars(rng, words, noise)
        words = _glue(rng, words, doc, noise)
        words = _split(rng, words, noise)
        _geometry(rng, words, noise)
    for w in words:
        w["box"] = [int(round(v)) for v in w["box"]]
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
                and rng.random() < 0.35 * noise):
            p = nxt["text"]
            glued = w["text"] + (p[1:] if p.startswith(("0.", "0,")) else p)
            out.append({**w, "text": glued, "box": [w["box"][0], w["box"][1], nxt["box"][2], nxt["box"][3]]})
            i += 2
            continue
        out.append(w)
        i += 1
    return out


def _split(rng, words, noise):
    out = []
    for w in words:
        t = w["text"]
        k = _split_pos(t) if _is_amount(t) else None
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


def _geometry(rng, words, noise):
    th = math.radians(rng.uniform(-3, 3) * noise)
    c, s = math.cos(th), math.sin(th)
    cx, cy = W / 2, max(w["box"][3] for w in words) / 2
    for w in words:
        x0, y0, x1, y1 = w["box"]
        pts = [(c * (x - cx) - s * (y - cy) + cx, s * (x - cx) + c * (y - cy) + cy) for x in (x0, x1) for y in (y0, y1)]
        jx, jy = rng.uniform(-2, 2) * noise, rng.uniform(-2, 2) * noise
        w["box"] = [min(p[0] for p in pts) + jx, min(p[1] for p in pts) + jy,
                    max(p[0] for p in pts) + jx, max(p[1] for p in pts) + jy]


# ---------------------------------------------------------------- public API
def generate(i: int, seed: int = 0, noise: float = 0.3, hard: bool = False, vocab_split: str = "all",
             split_seed: int = 0) -> dict:
    if vocab_split not in ("all", "train", "dev"):
        raise ValueError(f"vocab_split must be all|train|dev, got {vocab_split!r}")
    rng = random.Random(seed * 1_000_003 + i)
    code = _pick_locale(rng)
    d = build_clean(rng, code, hard, vocab_split, split_seed)
    if hard:
        noise = min(1.0, noise + 0.25)
    words = apply_noise(rng, d, noise)
    ys = [w["box"][3] for w in words]
    gt = {"MERCHANT": d["merchant"], "DATE": d["date"], "TOTAL": d["total"], "TAX": d["tax"]}
    return {
        "id": f"synth_{seed}_{i:06d}", "source": "synth", "locale": code, "lang": LOCALES[code]["lang"],
        "image": None, "image_sha256": None, "width": W, "height": max(ys) + 20, "noise": noise,
        "words": words, "ground_truth": gt, "fields_available": [k for k, v in gt.items() if v],
        "line_items": d["items"], "sub_total": d["sub_total"], "accounting": d["accounting"],
    }


def reconciles(doc: dict) -> bool:
    a = doc["accounting"]
    items = sum((Decimal(it["price_num"]) for it in doc["line_items"]), Decimal(0))
    tax = Decimal(0) if a["tax_included"] else Decimal(a["tax"])
    return items - Decimal(a["discount"]) + tax + Decimal(a["tip"]) == Decimal(a["total"])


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
    ap.add_argument("--progress-every", type=int, default=5000)
    a = ap.parse_args()
    out = Path(a.out) / "labels"
    out.mkdir(parents=True, exist_ok=True)
    for i in range(a.n):
        d = generate(i, a.seed, a.noise, a.hard, a.vocab_split, a.split_seed)
        (out / f"{d['id']}.json").write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
        if a.progress_every and (i + 1) % a.progress_every == 0:
            print(f"synth: {i + 1}/{a.n}", flush=True)
    print(f"synth: {a.n} docs -> {out} (vocab_split={a.vocab_split}, hard={a.hard})", flush=True)


if __name__ == "__main__":
    main()
