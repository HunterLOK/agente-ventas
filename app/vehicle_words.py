"""Cómo escriben los clientes los carros. Sale de los chats reales (2026).

Para enseñarle una palabra nueva al bot:
  - marca mal escrita            -> MARCAS
  - modelo, si ya se sabe marca  -> MODELOS
  - modelo que no se confunde    -> SIN_MARCA
  - modelo mal escrito, claro    -> _ESCRITO
  - palabra común que NO es carro-> COMUNES
Los modelos bien escritos están en vehicle_catalog.py.
Todo va en minúsculas y sin acentos. Agrega también el caso en pruebas/.
"""
from __future__ import annotations

import re

from app import vehicle_catalog

MARCAS = {
    "mersedes": "Mercedes", "mersedez": "Mercedes", "mercede": "Mercedes",
    "merzedes": "Mercedes", "bnw": "BMW", "polche": "Porsche", "porche": "Porsche",
    "lincond": "Lincoln", "biuk": "Buick", "hiundai": "Hyundai", "hyuday": "Hyundai",
    "tollina": "Toyota", "untollata": "Toyota", "untoyota": "Toyota", "ltoyota": "Toyota",
    "toyoto": "Toyota", "vosvawen": "Volkswagen", "bolswagen": "Volkswagen",
    "hoda": "Honda", "hond": "Honda", "gymsy": "GMC", "dadge": "Dodge",
    "doged": "Dodge", "donge": "Dodge", "dodger": "Dodge", "chuy": "Chevrolet",
    "chevrole": "Chevrolet", "chenvrbole": "Chevrolet", "cadidac": "Cadillac",
    "misubichi": "Mitsubishi", "infinity": "Infiniti", "creislest": "Chrysler",
    "mercury": "Mercury", "mercurio": "Mercury", "isuzu": "Isuzu", "fiat": "Fiat",
    "plymouth": "Plymouth", "oldsmobile": "Oldsmobile", "rivian": "Rivian",
    "saab": "Saab", "smart": "Smart", "alfa romeo": "Alfa Romeo",
}
# correcto -> como lo escriben
for _marca, _formas in {
    "Toyota": "toyouta toyora tayota toyta toyotas tolloa tollola toyoda toyotta tollot toyotaa tuyota",
    "Honda": "hunda jondas honnda hodna",
    "Nissan": "nizan nisson nissam nissn nizzan nisaan nissans nisian",
    "Ford": "fords foord",
    "Chevrolet": "chevey chevis chevys chebi chebrole chevrolt chevroleth cheverolet cherole cheurolet chefrolet "
                 "chivrolet xevrolet chrevrolet chevrolett chhevrolet chevr chevrolets cheverlet chebrolett chevroler chevolet",
    "Dodge": "dodege dodje dogde doche dodgue doch",
    "Jeep": "jepp jip jiip yeep jeeep yipp jeeps yepp",
    "Hyundai": "hundai jiundai yundai hyndia hyundia hiundi hyundau hyundy hyunda hyundaí jyundai jiunday yunday hyunadi",
    "Mercedes": "mercedes-benz mercedez-benz mercedes-bens merceds mersede mercedess",
    "Volkswagen": "bolkswagen volswagen voltswagen volkswaguen wolsvagen volkwagen volksvagen bolsvagen vokswagen volswaguen "
                  "wolswagen volkswagens volks vosvagen bosvagen",
    "BMW": "beamer bimmer bemeuve vmw",
    "Mitsubishi": "mitsubisie mitsubishy mitsubitchi misubishi mitsuvishi mitzubishi mitsubshi mitsubisi mitsibishi",
    "Lexus": "lexusss lexuss leksus lecsus lexsus", "Acura": "akura acuras", "Cadillac": "cadilak cadillak cadilack cadillacs caddy",
    "Pontiac": "pontiak pontiacs", "Volvo": "volbo", "Isuzu": "isusu izuzu isuzo", "Buick": "buic biuik biurik buicks biuck",
    "Lincoln": "lincol linkon linconl linconln linkoln", "Audi": "awdi", "Mazda": "mazdas maszda mazta madza",
    "Subaru": "suburu subarus zubaru subar", "Chrysler": "crhysler craisler craysler kraisler chraisler crayler chysler chrysle chryslers cryslers",
    "GMC": "gms jimsi yimsi gmcs", "Jaguar": "yaguar jajuar yajuar", "Kia": "kias", "Scion": "cison scions",
    "Infiniti": "infinitis infiniry", "Suzuki": "zusuki suzuquis", "Tesla": "teslas", "Hummer": "jummer hammer",
}.items():
    MARCAS.update(dict.fromkeys(_formas.split(), _marca))

# Modelos mal escritos que no pueden ser otra palabra. Se corrigen antes de leer.
_ESCRITO: dict[str, str] = {}
for _bien, _formas in {
    "camry": "camrri camrry camrie kamri kamry camryy cramry canrry camrys", "corolla": "corollo corrolla korolla corolas corollas corolla's",
    "tacoma": "tacomas takoma tacona tocoma tacomma tecoma", "tundra": "tundras tumdra tundar tondra tandra tumbra",
    "sienna": "sieanna siennna syena siennas", "4runner": "forruner forruner fourunner 4runer forrunner fourruner foruner 4runners 4runnner runner4",
    "highlander": "jailander jilander hylander highlandar haylander highlader highlnder hilandar", "sequoia": "sequoya secoya sekoya secuoya sequoias",
    "prius": "priuss prios pryus", "yaris": "yariz yarys", "avalon": "abalon avalom avalons", "rav4": "rav4s rab4 raf4 rav-four ravfour",
    "tercel": "tersel tersell", "celica": "zelica",
    "civic": "civick civc sibic civig siviq civics civix sivik cyvic", "accord": "akord akkord accor accort acort acuord accorde accords accrod",
    "odyssey": "odissei odisei odisy odicey oddysey oddisey odyssy odysey odisay odisse odyssei odyssee",
    "crv": "cerreve cerebe cerevi siarvi siarbi cervi", "ridgeline": "raidgeline ridgline rigeline",
    "altima": "altimas altma altyma haltima altimma antima", "sentra": "sentras cenrta sentrra",
    "pathfinder": "pathfainder patfainder pathfider pathfander patfinder patfander pathfainer", "murano": "muranos",
    "frontier": "frontiers frontiel fronteir frontie", "maxima": "maximas maxmia",
    "explorer": "exploret esplorer exploler xplorer explorrer esplore explorers explored", "escape": "escapee escapes",
    "mustang": "mustan mostan mustag mostang mustand", "expedition": "expediton expedishon spedishon espedishon expeditions expecition expedicion",
    "f150": "f15o f1500 f-1500", "bronco": "broncos", "thunderbird": "tunderbird thunderbir",
    "silverado": "silveraldo silverrado silveralo silverados chilverado silvarado silverato cilverado siverado silberao silveredo "
                 "selverado silvrado silverada silbrado sylverado silveradoo chevisilverado chevisilberado",
    "tahoe": "tajoe tajou tahoes taohe thaoe", "suburban": "suburvan subarban suburba zuburban sububan suburbans suburbam",
    "equinox": "quinos ekinox equinos ekinos iquinox equinoxx equinoc equnox equinoxs", "malibu": "malivu malibus malibou", "impala": "inpala impalas",
    "traverse": "trabers traver travers trabelse", "trailblazer": "trailbleizer treilblazer trail-blazer trailblaizer",
    "camaro": "camaros kamaro", "corvette": "corbet corvet corvett corvettes", "cruze": "cruzes",
    "charger": "charyer charller carger", "challenger": "chalenger chalanger challanger chalenyer chalenger's", "durango": "durangos",
    "grand caravan": "carabana", "journey": "yorney yurni jurnei jorni jurny",
    "cherokee": "cheroqui cheroky cherokke cheroke cherroke cheroquee sherokee xeroki cheroquis cherokees",
    "grand cherokee": "grancheroqui grancheroki granchero grancherokee grandcherokee",
    "wrangler": "wranglet ranglers rengler wrangel wranger wranglers wrangle", "compass": "compaz",
    "elantra": "elantras elanta elanttra helantra alantra elandra elantre", "sonata": "sonatas zonata", "tucson": "tucsson tukson tocson tuscon tucsons",
    "sorento": "sorrento sorenta sorentos", "sportage": "esportage sportash esportach sportages", "optima": "optimas",
    "yukon": "yukom yucon llucon yokon", "acadia": "akadia acadias",
    "jetta": "yetta jetas getta jettas gettas", "passat": "pasat passats passatt", "tiguan": "tiguam", "beetle": "vocho bocho bettle beatle",
    "escalade": "escaleid escaleit scalade eskalade escalades esclade", "pacifica": "pasifica pacifika",
    "outlander": "autlander outlender outlnder", "forester": "forrester foresters", "outback": "autback outbak outbalck",
    "econoline": "econolines", "sebring": "cebring zebring", "avenger": "avengers abenger",
}.items():
    _ESCRITO.update(dict.fromkeys(_formas.replace("'", "").split(), _bien))
_ESCRITO_RE = re.compile(r"(?<![a-z0-9])(" + "|".join(sorted(map(re.escape, _ESCRITO), key=len, reverse=True)) + r")(?![a-z0-9])")

_MES = (r"(?:enero|febrero|marzo|abril|mayo|junio|julio|agosto|se?p?ti?e[nm]\w*|octu\w*|novi\w*|dici\w*|nov|dec|sept?|oct|"
        r"jan\w*|feb\w*|march|april|june|july|august)")
_DIA = r"(?:lunes|martes?|mi\w?r\w?coles|jue[vb]es|[vb]iernes|s[abv]+ados?|domingo|(?:mon|tues|wednes|thurs|fri|satur|sun)day|dia)"
# Horas, fechas, teléfonos y códigos postales. Un "12 pm" no es un carro 2012.
_NO_ES_ANO = [re.compile(p) for p in (
    r"(?<![a-z\d])\(?\d{3}\)?[ .\-]*\d{3}[ .\-]*\d{4}(?!\d)",
    rf"\b{_DIA}\s+(?:el\s+|d\s*)?\d{{1,2}}(?:[\s/.\-]+\d{{1,2}})?(?!\d)",
    rf"(?<!\d)\d{{1,2}}\s*(?:de|del)?\s+{_MES}\b", rf"\b{_MES}\s+\d{{1,2}}(?!\d)",
    r"(?<!\d)\d{1,2}\s*[:;]\s*\d{2}(?!\d)", r"(?<!\d)\d{1,2}\s*(?:am|pm|a\.m|p\.m|hrs?|horas?|min\w*|dias?|times|veces|anos de|dolares|semanas?|millas|mil millas)\b",
    r"\b(?:a\s*las?|ah las|como las|son las|despues de las|antes de las|hasta las|after|at)\s+\d{1,2}(?:\s+\d{2})?(?!\d)",
    r"\b(?:de|entre)\s+(?:las?\s+)?\d{1,2}\s+(?:a|y)\s+(?:las?\s+)?\d{1,2}(?!\d)",
    r"(?<![\d.,\-])(?!(?:19|20)0\d\d)\d{5}(?!\d)",
    r"(?<!\d)\d{1,2}\s*[.:]\s*\d{2}\s*(?:am|pm|a)\b",
    r"\b\w*po[sz]\w*l\s+\d{2,3}[\s.]+\d{2,3}(?!\d)",
)]
_NUMEROS = {
    "uno": 1, "un": 1, "dos": 2, "tres": 3, "cuatro": 4, "cinco": 5, "seis": 6, "sees": 6, "sies": 6, "siete": 7, "ciete": 7, "ocho": 8, "nueve": 9,
    "nuebe": 9, "diez": 10, "dies": 10, "once": 11, "onse": 11, "doce": 12, "dose": 12, "trece": 13, "trese": 13, "catorce": 14, "catorse": 14,
    "quince": 15, "quinse": 15, "dieciseis": 16, "diesiseis": 16, "diciseis": 16, "diecisiete": 17, "diesisiete": 17, "disesite": 17, "disisiete": 17,
    "dieciocho": 18, "diesiocho": 18, "disiocho": 18, "diecinueve": 19, "diesinueve": 19, "disinueve": 19, "veinte": 20, "beinte": 20,
    "veintiuno": 21, "veintidos": 22, "veintitres": 23, "veinticuatro": 24, "veinticinco": 25, "veintiseis": 26,
}
_NUM_RE = "|".join(sorted(_NUMEROS, key=len, reverse=True))
_DECENAS = {"setenta": 70, "ochenta": 80, "noventa": 90, "nobenta": 90}
_INGLES = {"ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17,
           "eighteen": 18, "nineteen": 19, "twenty": 20, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
           "eight": 8, "nine": 9}
_UNIDAD = r"(?:\s+y?\s*(uno|dos|tres|cuatro|cinco|seis|siete|ocho|nueve))?"
_PEGADAS = ("toyota", "nissan", "nisan", "honda", "hyundai", "yundai", "chevrolet", "chevy", "chevi", "ford", "mazda", "dodge", "lexus", "acura", "jeep", "for")


def _anos_en_letras(low: str) -> str:
    """'dos mil siete' -> 2007, 'dosmil 15' -> 2015, 'noventa y ocho' -> 1998."""
    low = re.sub(r"\b(?:dos|doz|des|2)\s*\.?\s*mil\s*(?:y\s*)?\.?\s*(\d{1,2})(?!\d)", lambda m: f"20{int(m.group(1)):02d}", low)
    low = re.sub(rf"\b(?:dos|doz|des|2)\s*\.?\s*mil\s*(?:y\s*)?\.?\s*({_NUM_RE})\b(?!\s*(?:carros|trocas|vidrios|parabrisas|cientos|dolares))",
                 lambda m: f"20{_NUMEROS[m.group(1)]:02d}", low)
    low = re.sub(rf"\b(?:ano|modelo|del?|mil\s+novecientos)\s+({'|'.join(_DECENAS)}){_UNIDAD}\b",
                 lambda m: f" 19{_DECENAS[m.group(1)] + _NUMEROS.get(m.group(2) or '', 0)} ", low)
    low = re.sub(rf"\b({'|'.join(_DECENAS)})\s+y\s*(uno|dos|tres|cuatro|cinco|seis|siete|ocho|nueve)\b(?!\s*(?:dolar|peso|mil|minuto))",
                 lambda m: f" 19{_DECENAS[m.group(1)] + _NUMEROS[m.group(2)]} ", low)
    low = re.sub(r"\befe\s*-?\s*([12345]50)\b", r"f\1", low)
    nums = "|".join(sorted(_INGLES, key=len, reverse=True))
    low = re.sub(rf"\btwo\s+thousand\s*(?:and\s+)?({nums})\b", lambda m: f"20{_INGLES[m.group(1)]:02d}", low)
    return re.sub(r"\btwenty\s+(ten|eleven|twelve|\w+teen|twenty)\b", lambda m: f"20{_INGLES.get(m.group(1), 20):02d}", low)


def _despegar(low: str) -> str:
    """'nissanrogue2013' -> 'nissan rogue 2013'."""
    low = re.sub(r"(?<=[a-z])\.+|\.+(?=[a-z])", " ", low)
    low = re.sub(r"(?<!\d)((?:19|20)\d{2})(?=[a-z]{3,})", r"\1 ", low)
    low = re.sub(r"(?<=[a-z]{3})((?:19|20)\d{2})(?!\d)", r" \1 ", low)
    low = re.sub(r"\b(f\s*-?\s*[12345]50|mazda\s*[2356])((?:19|20)\d{2})(?!\d)", r"\1 \2", low)
    low = re.sub(r"\b(4?run+er|audi|honda|toyota|nissan|ford|chevy)(\d{2})(?!\d)", r"\1 \2 ", low)

    def separar(match: re.Match) -> str:
        palabra = match.group(0)
        for marca in _PEGADAS:
            pos = palabra.find(marca)
            if pos < 0 or pos > 7:
                continue
            resto = palabra[pos + len(marca):]
            resto = _ESCRITO.get(resto, resto)
            if len(resto) >= 4 and vehicle_catalog.es_de(resto, "ford" if marca == "for" else ""):
                return f"{'ford' if marca == 'for' else marca} {resto}"
        return palabra

    return re.sub(r"\b[a-z]{7,}\b", separar, low)


def normalizar(low: str) -> str:
    """Deja el texto listo para leer: años en número, palabras separadas y bien
    escritas, y sin fechas, horas, teléfonos ni códigos postales."""
    low = _anos_en_letras(low)
    # "20 22", "200 7", "2 0. 15" y "2o15" son años partidos.
    low = re.sub(r"(?<!\d)2\s*[0o]\s*[.\s]\s*([012]\d)(?!\s*\d|\s*[:/])", r"20\1", low)
    low = re.sub(r"(?<!\d)2o\s*([012]\d)(?!\d)", r"20\1", low)
    low = re.sub(r"(?<!\d)200\s+(\d)(?!\s*\d)", r"200\1", low)
    low = _despegar(low)
    low = re.sub(r"\b([aq][3-8])\s*(?:cuat|quat)\w+", r"\1 quattro", low)
    for patron in _NO_ES_ANO:
        low = patron.sub(" ", low)
    low = _ESCRITO_RE.sub(lambda m: _ESCRITO[m.group(1)], low)
    return re.sub(r"\s+", " ", low).strip()


def ano_incompleto(low: str) -> str:
    """'versa 215' es 2015 y 'corolla 2913' es 2013. Solo con el carro ya claro.
    210 no: es un precio que se dice mucho."""
    texto = re.sub(r"(?:\$|cuesta|precio|vale|cobran?|son|por)\s*\d+|\d+\s*(?:\$|dolares|pesos)", " ", low)
    hit = re.search(r"(?<!\d)2(1[1-9]|2[1-6])(?!\d)", texto) or re.search(r"(?<!\d)29([012]\d)(?!\d)", texto)
    return f"20{hit.group(1)}" if hit else ""

_RAV4 = r"rav\s*4|rave?\s*4?|rava\s*4?|rva|ra[np]\s*(?:4|cuatro)|rav\s+cuatro|r\s*\.?\s*4"
_MERCEDES = r"(cla|cls|clk|gla|glb|glc|gle|glk|gls|gl|ml|slk|sl|c|e|s|g)\s*-?\s*(\d{3})"

# Marca -> (patrón, modelo). El primero que aparece en la lista gana.
MODELOS: dict[str, tuple[tuple[str, str], ...]] = {
    "toyota": (
        (_RAV4, "RAV4"), (r"c\s*-?\s*hr", "C-HR"), (r"4\s*rr?on+er", "4Runner"),
        (r"high?light(?:ed|er)|haylan?der|failander", "Highlander"),
        (r"[cs]elica", "Celica"), (r"supra", "Supra"), (r"terc(?:el|er)", "Tercel"),
        (r"hilux", "Hilux"), (r"t\s*-?\s*100", "T100"), (r"m[iu]rai", "Mirai"),
        (r"solara", "Solara"), (r"previa", "Previa"), (r"echo", "Echo"),
        (r"land\s*cruiser", "Land Cruiser"), (r"fj\s*cruiser", "FJ Cruiser"),
        (r"canrr?i|cambri|camary|camri|carry", "Camry"), (r"coroya|corlla|corrola", "Corolla"),
    ),
    "honda": (
        (r"c\s*r\s*-?\s*v|cv\s*-?\s*r|crc", "CR-V"), (r"h\s*-?\s*r\s*-?\s*v", "HR-V"),
        (r"acc|acol|acora|acor", "Accord"), (r"odyzy|hodissey|odyeey|ddyssey", "Odyssey"),
        (r"redgilene|ridgelin", "Ridgeline"), (r"insight|(?<=hond )inside|(?<=honda )inside", "Insight"),
        (r"element", "Element"), (r"prelude", "Prelude"), (r"pailot|pailo|(?<!del )(?<!lado )piloto", "Pilot"),
        (r"civil|civik|sivic|cibic", "Civic"),
    ),
    "nissan": (
        (r"n\s*v\s*-?\s*(200|1500|2500|3500)", r"NV\1"), (r"hard\s*body", "Hardbody"),
        (r"juke", "Juke"), (r"kinkis|kiks", "Kicks"), (r"([23][057]0)\s*z", r"\1Z"),
        (r"ariya", "Ariya"), (r"roger", "Rogue"),
    ),
    "ford": (
        (r"es\s+cape|scapea?|eacape", "Escape"), (r"fuco|focu", "Focus"),
        (r"tranct|trancit|transi|transt", "Transit"), (r"edg", "Edge"),
        (r"win[ds]*tar", "Windstar"), (r"freestar", "Freestar"),
        (r"f\s*100\s+50", "F-150"), (r"f\s*-?\s*100", "F-100"),
        (r"rangercita|ranguer", "Ranger"), (r"econolen|econolain|ecoline", "Econoline"),
        (r"c\s*-?\s*max", "C-Max"), (r"five\s+hundred", "Five Hundred"),
        (r"(?<=ford )1500", "F-150"), (r"tauro", "Taurus"), (r"raptor|lobo", "F-150"),
    ),
    "chevrolet": (
        (r"silverware|silverdo|cilverado|chev\w+\s+alvarado", "Silverado"), (r"chev\w+\s+pala", "Impala"),
        (r"aveo", "Aveo"), (r"cheyenne", "Cheyenne"), (r"apache", "Apache"),
        (r"s\s*-?\s*10", "S10"), (r"hhr", "HHR"), (r"uplander", "Uplander"),
        (r"cavalier", "Cavalier"), (r"lumina", "Lumina"), (r"caprice", "Caprice"),
        (r"tracker", "Tracker"), (r"monte\s*carlo", "Monte Carlo"),
        (r"tequino", "Equinox"), (r"(?:chev\w+|troca)\s+(1500|2500|3500)", r"Silverado \1"),
    ),
    "gmc": (
        (r"sonoma", "Sonoma"), (r"jimmy", "Jimmy"), (r"safari", "Safari"),
        (r"terreno|terran", "Terrain"), (r"(?:gmc|gymsy)\s+cierra", "Sierra"),
        (r"gmc\s+(1500|2500|3500)", r"Sierra \1"),
    ),
    "dodge": (
        (r"dakota", "Dakota"), (r"cali[bv]er", "Caliber"), (r"neon", "Neon"),
        (r"jarny|jounery", "Journey"), (r"stratus", "Stratus"), (r"intrepid", "Intrepid"),
        (r"pro\s*master", "ProMaster"), (r"magnum", "Magnum"), (r"hornet", "Hornet"), (r"viper", "Viper"),
    ),
    "ram": ((r"pro\s*master", "ProMaster"),),
    "chrysler": (
        (r"t[ao]wconty|tomcontry", "Town & Country"), (r"neon", "Neon"),
        (r"sebring", "Sebring"), (r"aspen", "Aspen"), (r"concorde", "Concorde"),
    ),
    "jeep": ((r"jeep\s+(?:lar[ea]do|ladero)", "Grand Cherokee"), (r"jeep\s+campos", "Compass"), (r"gladiador", "Gladiator")),
    "hyundai": (
        (r"venue", "Venue"), (r"entourage", "Entourage"), (r"geni?ses|genesis", "Genesis"),
        (r"santa\s+cruz", "Santa Cruz"), (r"sant[ae]?\s+fe?", "Santa Fe"),
        (r"vera\s*cruz", "Veracruz"), (r"azera", "Azera"), (r"tiburon", "Tiburon"),
        (r"ioniq\s*([56])", r"Ioniq \1"), (r"ioniq", "Ioniq"),
    ),
    "kia": (
        (r"niro", "Niro"), (r"borrego", "Borrego"), (r"spectra", "Spectra"),
        (r"amant[ei]", "Amanti"), (r"sool|sol", "Soul"), (r"[uo]ltima", "Optima"),
        (r"seltos", "Seltos"), (r"carnival", "Carnival"), (r"cadenza", "Cadenza"),
        (r"kia\s+port|s?portage", "Sportage"),
    ),
    "mazda": (
        (r"(?:mazda|modelo)\s*([36])(?!\s*(?:puertas|doors|mil|pm|am|de\s+la))", r"Mazda\1"),
        (r"tribute", "Tribute"), (r"protege", "Protege"), (r"miata|mx\s*-?\s*5", "MX-5"),
        (r"mpv", "MPV"),
    ),
    "subaru": ((r"wrx", "WRX"), (r"tribeca", "Tribeca"), (r"brz", "BRZ"), (r"baja", "Baja")),
    "volkswagen": (
        (r"beetle|escarabajo", "Beetle"), (r"gti", "GTI"), (r"taos", "Taos"),
        (r"touareg", "Touareg"), (r"arteon", "Arteon"),
    ),
    "mercedes": ((_MERCEDES, r"\1\2"), (r"sprinter", "Sprinter"), (r"metris", "Metris")),
    "lexus": (
        (r"(is|es|gs|ls|rx|gx|lx|nx|ux|tx|rz|ct|rc|lc)\s*-?\s*(200|250|300|330|350|400|430|450|460|470|500|570|600)", r"\1 \2"),
        (r"(gx|rx|nx|ux|tx|lx|gs|rz)", r"\1"),
    ),
    "infiniti": ((r"(qx|fx|ex|jx|q|g|m)\s*-?\s*(\d{2})", r"\1\2"),),
    "acura": (
        (r"(tl|cl|rsx|ilx|zdx|nsx)", r"\1"), (r"integra", "Integra"), (r"legend", "Legend"),
    ),
    "cadillac": ((r"debille", "DeVille"), (r"escaley", "Escalade")),
    "lincoln": (
        (r"(mk[cstxz])", r"\1"), (r"navig\w+", "Navigator"), (r"tonw\s+car|town\s*car", "Town Car"),
        (r"nautilus", "Nautilus"), (r"corsair", "Corsair"),
    ),
    "mitsubishi": (
        (r"[ae]nde?avou?r", "Endeavor"), (r"orlando", "Outlander"), (r"galant", "Galant"),
        (r"montero", "Montero"),
    ),
    "buick": (
        (r"le\s*sabre", "LeSabre"), (r"century", "Century"), (r"raini(?:er)?", "Rainier"),
        (r"lucerne", "Lucerne"), (r"verano", "Verano"), (r"park\s+avenue", "Park Avenue"),
        (r"unclave", "Enclave"),
    ),
    "saturn": ((r"vue", "Vue"), (r"ion", "Ion"), (r"aura", "Aura"), (r"outlook", "Outlook")),
    "mercury": (
        (r"grand?\s*marquis|marquis", "Grand Marquis"), (r"mercur\w+\s+monterey", "Monterey"),
        (r"milan", "Milan"), (r"mariner", "Mariner"), (r"mountaineer", "Mountaineer"),
        (r"sable", "Sable"), (r"villager", "Villager"),
    ),
    "scion": ((r"scion\s+(?:ai|ia)", "iA"), (r"(x[abd])", r"\1"), (r"fr\s*-?\s*s", "FR-S")),
    "mini": ((r"countrym[ae]n", "Countryman"), (r"cooper", "Cooper")),
    "porsche": ((r"cayenne", "Cayenne"), (r"macan", "Macan"), (r"panamera", "Panamera")),
    "tesla": tuple((rf"modelo?\s*{x}", f"Model {x.upper()}") for x in "3ysx"),
    "land rover": ((r"discovery", "Discovery"), (r"defender", "Defender"), (r"freelander", "Freelander")),
    "pontiac": (
        (r"grand\s*prix", "Grand Prix"), (r"grand\s*am", "Grand Am"), (r"torrent", "Torrent"),
        (r"montana", "Montana"), (r"sunfire", "Sunfire"), (r"aztek", "Aztek"),
    ),
    "suzuki": ((r"grand\s*vitara", "Grand Vitara"), (r"aerio", "Aerio"), (r"forenza", "Forenza")),
    "fiat": ((r"(?:fiat\s+)(500[lx]?)", r"\1"),),
}

# Sin marca escrita: (patrón, marca, modelo). Solo lo que no puede ser otra cosa.
SIN_MARCA: tuple[tuple[str, str, str], ...] = (
    (r"[cs]elica", "Toyota", "Celica"), (r"cvr|cv\s*-\s*r", "Honda", "CR-V"),
    (r"4\s*rr?on+er|rruner", "Toyota", "4Runner"),
    (r"pro\s*master", "Ram", "ProMaster"), (r"grand?\s*marquis", "Mercury", "Grand Marquis"),
    (r"(cla|gla|glc|gle|glk|slk|clk)\s*-?\s*(\d{3})", "Mercedes", r"\1\2"),
    (r"(?:doge?\s+)?ran\s*(1500|2500|3500)", "Ram", r"\1"),
    (r"for[dt]?\s*,?\s*(150|250|350)", "Ford", r"F-\1"), (r"fort\.?\s*1550", "Ford", "F-150"),
    (r"for\s+es\s+cape", "Ford", "Escape"), (r"for\s+fuco", "Ford", "Focus"),
    (r"fort?\s+tra(?:nsi?t?)?", "Ford", "Transit"), (r"manda\s+([36])", "Mazda", r"Mazda\1"),
    (r"mustangs?", "Ford", "Mustang"), (r"carry\s+(?:19|20)\d\d", "Toyota", "Camry"),
    (r"beetle", "Volkswagen", "Beetle"), (r"raptor|(?:la|una|ford) lobo", "Ford", "F-150"),
    (r"modelo\s+echo", "Toyota", "Echo"), (r"cayenne", "Porsche", "Cayenne"), (r"soni[x]?", "Chevrolet", "Sonic"),
    (r"troca\s+(?:del?\s+)?(?:\d{4}\s+)?(?:ano\s+)?alvarado", "Chevrolet", "Silverado"),
)

# Se parecen a un modelo pero son español o inglés de todos los días.
# "estar" salía como Spark, "hacen" como Accent y "carolina" como Corolla.
COMUNES = set("""
ablar rama ramas cascadia aalas alas savannah vibes vibe simon acento acero adelante ahora alguna alla allan alon amboy anden angel anyone arias aria arthur
atlanta atravez avance avenida cada cama camara camaras camera cambiarlo cambiar cambio cancel cancelar cancelen
carolina carry central centro cerra charge charged charges cierra ciesta claros cobra cobran company compania contesta
country cuadra cuarto cuatro cubre cuenta cuentas cuesta cuestan dado daria day desde desee dice dijo dise disponibilidad
done donde duarte edition encontre encontrar encuentra encuentran enviar envios equipo eres espera esperando esperar espere
espino esposa estar estara estare estaria estarias esten esto extra fecha field first flores foreste fort fuera funcione funsione hacen
hacer hacerlo hacia hare hiciera hiciste home horas iowa jorge labor lantera lanta lento libre llanta llantas llego
llevar lomande lona long lugar madre madri maldonado mandar mano mando manana marco mariana mariano marko mas maximo merced
midle montana morales mountain necesita nesito neon norte nueva ofrecen onda orden ortega otro pala park parte pasame pasar
patricio pena perdon pides piloto podes podra poner ponga pongan ponen portage precios primo pueden puerto pusieron quiere
rato regalo remplazar renteria reno repair reparan reparar request rio roger sante santa santo saul sele sentir ser
siento silver sirve sita sonar soto speak spring suena sonic1 tampa tarde tarjeta tendra tendran tendria tengan tenia tercer texas
tiempo titulo toda todavia tomas tomo town trabajo trae traen traer trailer tratar turbo ubicacion utah vendra vendran
vendria venga vengan ventas ventura verda verdad verde viene vienen victor visa vista vive viven worcester yamada year
""".split())

# Palabras que dicen que se habla de un carro aunque la marca no venga.
_CONTEXTO = re.compile(
    r"\b(?:19|20)\d{2}\b|\b(?:carro|troca|camioneta|coche|van|truck|car|parabris\w*|para\s*bris\w*|"
    r"palabris\w*|vidrio|bidrio|cristal|windshield|modelo|for|ford)\b"
)
# Avisos que Facebook mete en el chat. Traen nombres, no carros.
_AVISO = re.compile(r"(?i)^\s*(?:puedes llamar a|tienes una llamada perdida de|you can call|you missed a call)\b")


def es_aviso(texto: str) -> bool:
    return bool(_AVISO.match(texto or ""))


def _expandir(match: re.Match, modelo: str) -> str:
    return match.expand(modelo).upper() if "\\" in modelo and not re.search(r"[A-Za-z]{3}", modelo) else match.expand(modelo)


def modelo_raro(low: str, marca: str) -> str:
    """Modelo escrito raro, con la marca ya conocida."""
    texto = re.sub(r"[.,_]+(?=\D|$)", " ", low)
    clave = (marca or "").lower().replace(" benz", "").replace("-benz", "")
    for patron, modelo in MODELOS.get(clave, ()):
        match = re.search(rf"(?<![a-z0-9])(?:{patron})(?![a-z0-9])", texto)
        if match:
            return _expandir(match, modelo)
    del_catalogo = vehicle_catalog.modelos_en(texto, clave)
    if len(del_catalogo) == 1 and not re.search(rf"(?:\$|cuesta|precio|vale|cobran|son)\s*{re.escape(del_catalogo[0].lower())}\b", texto):
        return del_catalogo[0]
    # Las pickups viejas se vendían sin nombre. Hoy siempre lo tienen.
    year = re.search(r"\b(?:19)?(\d{2})\b", texto)
    if clave in ("toyota", "nissan") and re.search(r"\b(?:pick\s*up|pikup)\b", texto):
        if re.search(r"\b19[789]\d\b", texto) or (year and 70 <= int(year.group(1)) <= 97):
            return "Pickup" if clave == "toyota" else "Hardbody"
    return ""


def carro_sin_marca(low: str) -> tuple[str, str]:
    """(marca, modelo) cuando la marca no viene o viene irreconocible."""
    texto = re.sub(r"[.,_]+(?=\D|$)", " ", low)
    if not _CONTEXTO.search(texto) and len(texto.split()) > 4:
        return "", ""
    for patron, marca, modelo in SIN_MARCA:
        match = re.search(rf"(?<![a-z0-9])(?:{patron})(?![a-z0-9])", texto)
        if match:
            return marca, _expandir(match, modelo)
    seguro = vehicle_catalog.modelo_sin_marca(texto)
    if seguro[1] or not re.search(r"\b(?:19|20)\d{2}\b", texto):
        return seguro
    return vehicle_catalog.ambiguo_en(texto)


def puede_ser_modelo(palabra: str, low: str) -> bool:
    """¿Vale la pena adivinar esta palabra, si nadie dijo la marca?"""
    if palabra in COMUNES:
        return False
    return bool(_CONTEXTO.search(low)) or len(low.split()) <= 3
