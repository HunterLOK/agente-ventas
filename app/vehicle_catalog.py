"""Modelos vendidos en Estados Unidos, por marca. Bien escritos.

Las formas mal escritas van en vehicle_words.py. Aquí solo se agrega un modelo
que falte. No hace falta poner guiones de más: "cr-v", "crv" y "cr v" son igual.
"""
from __future__ import annotations

import re

_LISTA = {
    "Acura": "CL|CSX|ILX|Integra|Legend|MDX|NSX|RDX|RL|RLX|RSX|TL|TLX|TSX|Vigor|ZDX|ADX",
    "Alfa Romeo": "Giulia|Stelvio|Tonale|4C",
    "Audi": "A3|A4|A5|A6|A7|A8|Q3|Q4|Q5|Q7|Q8|S3|S4|S5|S6|S7|S8|SQ5|SQ7|SQ8|RS3|RS5|RS6|RS7|TT|R8|Allroad|E-tron",
    "BMW": "X1|X2|X3|X4|X5|X6|X7|XM|Z3|Z4|Z8|M2|M3|M4|M5|M6|M8|i3|i4|i5|i7|i8|iX",
    "Buick": "Cascada|Century|Electra|Enclave|Encore|Encore GX|Envision|Envista|LaCrosse|LeSabre|Lucerne|Park Avenue|Rainier|Regal|Rendezvous|Riviera|Roadmaster|Skylark|Terraza|Verano",
    "Cadillac": "ATS|Brougham|Catera|CT4|CT5|CT6|CTS|DeVille|DTS|Eldorado|ELR|Escalade|Escalade ESV|Escalade EXT|Fleetwood|Lyriq|Optiq|Seville|SRX|STS|XLR|XT4|XT5|XT6|XTS",
    "Chevrolet": "Apache|Astro|Avalanche|Aveo|Beretta|Blazer|Bolt|C10|K10|C1500|K1500|C2500|K2500|Camaro|Caprice|Captiva|Cavalier|Celebrity|Chevelle|Chevette|Cheyenne|City Express|Cobalt|Colorado|Corsica|Corvette|Cruze|El Camino|Equinox|Express|HHR|Impala|Kodiak|Lumina|Malibu|Metro|Monte Carlo|Nova|Prizm|S10|Silverado|Sonic|Spark|SSR|Suburban|Tahoe|Tracker|Trailblazer|Traverse|Trax|Uplander|Venture|Volt",
    "Chrysler": "200|300|300C|300M|Aspen|Cirrus|Concorde|Crossfire|Imperial|LeBaron|LHS|New Yorker|Pacifica|PT Cruiser|Sebring|Town & Country|Voyager",
    "Dodge": "Avenger|Caliber|Caravan|Challenger|Charger|Dakota|Dart|Durango|Grand Caravan|Hornet|Intrepid|Journey|Magnum|Neon|Nitro|Ramcharger|Shadow|Spirit|Stealth|Stratus|Viper",
    "Fiat": "124 Spider|500|500L|500X|500e",
    "Ford": "Aerostar|Aspire|Bronco|Bronco Sport|C-Max|Contour|Crown Victoria|E150|E250|E350|E450|Econoline|EcoSport|Edge|Escape|Escort|Excursion|Expedition|Explorer|Explorer Sport Trac|F-100|F-150|F-250|F-350|F-450|F-550|F-650|Fairlane|Falcon|Fiesta|Five Hundred|Flex|Focus|Freestar|Freestyle|Fusion|Galaxie|Maverick|Mustang|Mustang Mach-E|Probe|Ranger|Taurus|Taurus X|Tempo|Thunderbird|Transit|Transit Connect|Windstar",
    "Genesis": "G70|G80|G90|GV60|GV70|GV80",
    "GMC": "Acadia|Canyon|Envoy|Hummer EV|Jimmy|Safari|Savana|Sierra|Sonoma|Syclone|Terrain|TopKick|Yukon|Yukon XL",
    "Honda": "Accord|Civic|Clarity|CR-V|CR-Z|Crosstour|CRX|Del Sol|Element|Fit|HR-V|Insight|Odyssey|Passport|Pilot|Prelude|Prologue|Ridgeline|S2000",
    "Hummer": "H1|H2|H3",
    "Hyundai": "Accent|Azera|Elantra|Entourage|Equus|Excel|Genesis|Genesis Coupe|Ioniq|Ioniq 5|Ioniq 6|Kona|Nexo|Palisade|Santa Cruz|Santa Fe|Scoupe|Sonata|Tiburon|Tucson|Veloster|Venue|Veracruz|XG300|XG350",
    "Infiniti": "EX35|EX37|FX35|FX37|FX45|FX50|G20|G25|G35|G37|I30|I35|J30|JX35|M30|M35|M37|M45|M56|Q40|Q45|Q50|Q60|Q70|QX30|QX4|QX50|QX55|QX56|QX60|QX70|QX80",
    "Isuzu": "Amigo|Ascender|Axiom|Hombre|i-280|i-290|i-350|i-370|NPR|NQR|Rodeo|Trooper|VehiCROSS",
    "Jaguar": "E-Pace|F-Pace|F-Type|I-Pace|S-Type|X-Type|XE|XF|XJ|XJ6|XJ8|XJR|XK|XK8|XKR",
    "Jeep": "Cherokee|CJ5|CJ7|Comanche|Commander|Compass|Gladiator|Grand Cherokee|Grand Cherokee L|Grand Wagoneer|Liberty|Patriot|Renegade|Wagoneer|Wrangler|Wrangler Unlimited",
    "Kia": "Amanti|Borrego|Cadenza|Carnival|EV6|EV9|Forte|K4|K5|K900|Magentis|Niro|Optima|Rio|Rondo|Sedona|Seltos|Sephia|Sorento|Soul|Spectra|Sportage|Stinger|Telluride",
    "Land Rover": "Defender|Discovery|Discovery Sport|Freelander|LR2|LR3|LR4|Range Rover|Range Rover Evoque|Range Rover Sport|Range Rover Velar",
    "Lexus": "CT 200h|ES 250|ES 300|ES 300h|ES 330|ES 350|GS 300|GS 350|GS 400|GS 430|GS 450h|GX 460|GX 470|GX 550|HS 250h|IS 200t|IS 250|IS 300|IS 350|IS 500|LC 500|LS 400|LS 430|LS 460|LS 500|LX 450|LX 470|LX 570|LX 600|NX 200t|NX 250|NX 300|NX 350|RC 300|RC 350|RX 300|RX 330|RX 350|RX 400h|RX 450h|RX 500h|RZ 450e|SC 300|SC 400|SC 430|TX 350|TX 500h|UX 200|UX 250h",
    "Lincoln": "Aviator|Blackwood|Continental|Corsair|LS|Mark LT|Mark VII|Mark VIII|MKC|MKS|MKT|MKX|MKZ|Nautilus|Navigator|Navigator L|Town Car|Zephyr",
    "Mazda": "323|626|929|B2200|B2300|B2500|B3000|B4000|CX-3|CX-30|CX-5|CX-50|CX-7|CX-70|CX-9|CX-90|Mazda2|Mazda3|Mazda5|Mazda6|Mazdaspeed3|Millenia|MPV|MX-3|MX-30|MX-5|MX-6|Navajo|Protege|Protege5|RX-7|RX-8|Tribute",
    "Mercury": "Cougar|Grand Marquis|Marauder|Mariner|Milan|Montego|Monterey|Mountaineer|Mystique|Sable|Topaz|Tracer|Villager",
    "Mini": "Clubman|Cooper|Countryman|Paceman",
    "Mitsubishi": "3000GT|Diamante|Eclipse|Eclipse Cross|Endeavor|Expo|Galant|i-MiEV|Lancer|Mighty Max|Mirage|Mirage G4|Montero|Montero Sport|Outlander|Outlander Sport|Raider",
    "Nissan": "200SX|240SX|280Z|300ZX|350Z|370Z|Altima|Ariya|Armada|Cube|Frontier|GT-R|Hardbody|Juke|Kicks|Leaf|Maxima|Murano|NV1500|NV200|NV2500|NV3500|Pathfinder|Pulsar|Quest|Rogue|Rogue Sport|Sentra|Stanza|Titan|Titan XD|Tsuru|Versa|Versa Note|Xterra|March",
    "Oldsmobile": "Achieva|Alero|Aurora|Bravada|Cutlass|Cutlass Ciera|Cutlass Supreme|Delta 88|Eighty-Eight|Intrigue|Silhouette",
    "Plymouth": "Acclaim|Breeze|Grand Voyager|Neon|Prowler|Voyager",
    "Pontiac": "Aztek|Bonneville|Fiero|Firebird|G3|G5|G6|G8|Grand Am|Grand Prix|GTO|Montana|Solstice|Sunbird|Sunfire|Torrent|Trans Am|Trans Sport|Vibe",
    "Porsche": "718|911|918|928|944|Boxster|Cayenne|Cayman|Macan|Panamera|Taycan",
    "Ram": "1500|2500|3500|4500|5500|C/V|ProMaster|ProMaster 1500|ProMaster 2500|ProMaster 3500|ProMaster City",
    "Rivian": "R1S|R1T",
    "Saab": "9-2X|9-3|9-4X|9-5|9-7X|900|9000",
    "Saturn": "Astra|Aura|Ion|L200|L300|Outlook|Relay|SC1|SC2|Sky|SL1|SL2|Vue",
    "Scion": "FR-S|iA|iM|iQ|tC|xA|xB|xD",
    "Smart": "Fortwo",
    "Subaru": "Ascent|B9 Tribeca|Baja|BRZ|Crosstrek|Forester|Impreza|Legacy|Loyale|Outback|Solterra|SVX|Tribeca|WRX|WRX STI|XV Crosstrek",
    "Suzuki": "Aerio|Equator|Esteem|Forenza|Grand Vitara|Kizashi|Reno|Samurai|Sidekick|Swift|SX4|Verona|Vitara|X-90|XL7|XL-7",
    "Tesla": "Cybertruck|Model 3|Model S|Model X|Model Y",
    "Toyota": "4Runner|Avalon|bZ4X|C-HR|Camry|Celica|Corolla|Corolla Cross|Corona|Cressida|Crown|Crown Signia|Echo|FJ Cruiser|GR86|Grand Highlander|Highlander|Hilux|Land Cruiser|Matrix|Mirai|MR2|Paseo|Previa|Prius|Prius C|Prius Prime|Prius V|RAV4|Sequoia|Sienna|Solara|Supra|T100|Tacoma|Tercel|Tundra|Venza|Yaris",
    "Volkswagen": "Arteon|Atlas|Atlas Cross Sport|Beetle|Cabrio|CC|Corrado|Eos|Eurovan|Fox|GLI|Golf|GTI|ID.4|ID.Buzz|Jetta|Passat|Phaeton|Rabbit|Routan|Scirocco|Taos|Tiguan|Touareg|Vanagon",
    "Volvo": "240|740|850|940|960|C30|C40|C70|EX30|EX90|S40|S60|S70|S80|S90|V40|V50|V60|V70|V90|XC40|XC60|XC70|XC90",
}

# Estos nombres también son palabras, lugares, versiones o números. Sin la marca
# escrita, no alcanzan para decir que es un carro.
_NECESITAN_MARCA = set("""
200 300 323 500 626 718 850 86 900 911 918 928 929 940 944 960 9000 1500 2500 3500 4500 5500 240 740
cheyenne accent acclaim achieva amigo apache ascender ascent aspen aspire astra atlas aura aurora baja beetle blazer bolt
borrego breeze cabrio canyon caprice carnival cascada cc celebrity century challenger charger cirrus clarity
colorado comanche commander compass concorde continental contour corona corsair corsica cougar crossfire crown cube cl cv
dart defender diamante discovery echo eclipse edge electra element envoy enclave encore eos equator escape escort esteem ex excel
expo explorer express falcon fiesta firebird fit flex focus fox freestyle frontier fusion galaxie genesis gladiator golf
hombre hornet ia im imperial insight integra intrigue ion iq ix journey juke k5 k4 kicks kodiak kona lancer leaf legacy legend
liberty ls lx magnum march mariner mark maverick metro milan mirage montana monterey montego murano nautilus navigator neon
nexo nitro nova optima outlook pacifica paceman palisade passport pathfinder patriot pilot previa probe prologue
quest rabbit raider rainier ranger rebel regal relay reno renegade rio riviera rl rodeo rogue safari savana seltos sable
sentra seville shadow sierra sky solstice sonic soul spark spectra spirit stealth stinger stanza swift tahoe tc tempo terrain
titan tl topaz tracer tracker transit traverse tribute trooper tt venture venue verano verona vibe victory viper volt voyager
vue xa xb xd xe xf xj xk xm yukon zephyr x1 x2 g3 g5 g6 g8 h1 h2 c10 i3 i4 i5 i7 i8 m2 m3 m4 m5 m6 m8 s3 s4 s5 s6 s7 s8 lhs sts

""".split())

_FRASES_COMUNES = {"five hundred", "park avenue", "city express", "del sol", "trans sport", "santa cruz", "crown victoria"}


def _clave(nombre: str) -> str:
    return re.sub(r"[^a-z0-9]", "", nombre.lower())


def _patron(nombre: str) -> str:
    """'CR-V' acepta crv, cr-v y cr v. 'F-150' acepta f150."""
    trozos = re.findall(r"[a-z]+|\d+", nombre.lower())
    return r"[\s\-.]*".join(trozos)


# marca en minúsculas -> [(patrón, modelo)], los nombres largos primero
MODELOS = {
    marca.lower(): [
        (re.compile(rf"(?<![a-z0-9]){_patron(m)}(?![a-z0-9])"), m)
        for m in sorted(lista.split("|"), key=lambda x: -len(_clave(x)))
    ]
    for marca, lista in _LISTA.items()
}
_DUENOS: dict[str, set[str]] = {}
for _marca, _lista in _LISTA.items():
    for _m in _lista.split("|"):
        _DUENOS.setdefault(_clave(_m), set()).add(_marca)
_NOMBRE = {(marca, _clave(m)): m for marca, lista in _LISTA.items() for m in lista.split("|")}


def marca_de(modelo: str) -> str:
    """Marca de un modelo bien escrito, si solo una lo hace."""
    clave = _clave(modelo or "")
    duenos = _DUENOS.get(clave, set())
    # 1500 sirve para Ram y para Dodge: lo decide quien lee el año.
    return next(iter(duenos)) if len(duenos) == 1 and not clave.isdigit() else ""


_ESTADO = (r"(?:al|ak|az|ar|ca|co|ct|fl|ga|ia|id|il|ks|ky|md|mi|mn|mo|ms|mt|nc|nd|ne|nh|nj|nm|nv|ny|oh|ok|or|pa|"
           r"ri|sc|sd|tn|tx|ut|va|vt|wa|wi|wv|wy|alabama|arizona|arkansas|california|colorado|florida|georgia|idaho|illinois|"
           r"indiana|iowa|kansas|kentucky|maine|maryland|michigan|minnesota|missouri|montana|nebraska|nevada|ohio|oklahoma|"
           r"oregon|texas|utah|virginia|washington|wisconsin|wyoming|carolina|city|county)")
_MARCA_CIUDAD = {"lincoln", "pontiac", "plymouth", "mercury"}


def es_lugar(low: str, modelo: str) -> bool:
    """El nombre también es una ciudad y el texto la usa como ciudad."""
    if _clave(modelo) not in _NECESITAN_MARCA | _MARCA_CIUDAD:
        return False
    nombre = _patron(modelo)
    return bool(re.search(rf"\b{nombre}[\s,]+{_ESTADO}\b", low) or re.search(rf"\b(?:estoy|vivo|vivimos|estamos|city of)\b.{{0,12}}\ben\s+{nombre}\b", low))


def es_de(modelo: str, marca: str = "") -> bool:
    duenos = _DUENOS.get(_clave(modelo or ""), set())
    return bool(duenos) and (not marca or marca.lower() in {d.lower() for d in duenos})


# Son otro carro, con otro vidrio: "Rogue Sport" no se cotiza como "Rogue".
_OTRO_CARRO = {
    "Rogue Sport", "Outlander Sport", "Montero Sport", "Eclipse Cross", "Mirage G4", "Corolla Cross", "Grand Highlander",
    "Bronco Sport", "Mustang Mach-E", "Transit Connect", "Discovery Sport", "ProMaster City", "Encore GX", "Grand Wagoneer",
    "Atlas Cross Sport", "Genesis Coupe", "Grand Cherokee L", "Crown Signia", "Titan XD", "Prius C", "Prius V", "Prius Prime",
}


def version_exacta(low: str, marca: str, modelo: str) -> str:
    """El nombre completo si el texto lo dice: Rogue + sport -> Rogue Sport."""
    for nombre in _OTRO_CARRO:
        if _clave(modelo) != _clave(nombre) and _clave(modelo) in _clave(nombre) and marca in _DUENOS[_clave(nombre)]:
            if re.search(rf"(?<![a-z0-9]){_patron(nombre)}(?![a-z0-9])", low):
                return nombre
    return modelo


def modelos_en(low: str, marca: str) -> list[str]:
    """Modelos de esa marca que aparecen en el texto, sin repetir ni solapar."""
    hallados: list[str] = []
    ocupado: list[tuple[int, int]] = []
    for patron, nombre in MODELOS.get((marca or "").lower(), ()):
        for hit in patron.finditer(low):
            a, b = hit.span()
            if any(a < y and b > x for x, y in ocupado):
                continue
            ocupado.append((a, b))
            if nombre not in hallados:
                hallados.append(nombre)
    return hallados


def modelo_sin_marca(low: str) -> tuple[str, str]:
    """(marca, modelo) si el texto nombra un solo modelo que no se confunde con nada."""
    hallados = set()
    palabras = re.findall(r"[a-z0-9]+", low)
    for largo in (3, 2, 1):
        for i in range(len(palabras) - largo + 1):
            trozo = palabras[i:i + largo]
            clave = "".join(trozo)
            if len(clave) < 3 or clave in _NECESITAN_MARCA or " ".join(trozo) in _FRASES_COMUNES or clave.isdigit():
                continue
            if largo > 1 and trozo[0].isdigit() and len(trozo[0]) > 1:
                continue
            duenos = _DUENOS.get(clave, set())
            if len(duenos) == 1:
                marca = next(iter(duenos))
                hallados.add((marca, _NOMBRE[(marca, clave)]))
    return next(iter(hallados)) if len(hallados) == 1 else ("", "")


def ambiguo_en(low: str) -> tuple[str, str]:
    """Igual, con los nombres que sí se confunden. Úsese solo si hay un año al lado."""
    hallados = set()
    for palabra in re.findall(r"[a-z][a-z0-9]{3,}", low):
        duenos = _DUENOS.get(palabra, set())
        if palabra in _NECESITAN_MARCA and len(duenos) == 1:
            marca = next(iter(duenos))
            hallados.add((marca, _NOMBRE[(marca, palabra)]))
    return next(iter(hallados)) if len(hallados) == 1 else ("", "")
