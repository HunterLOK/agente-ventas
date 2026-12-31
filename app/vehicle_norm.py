"""
Normalizador de marca/modelo contra el catalogo real de Safelite.

Problema que resuelve: los clientes escriben el auto a mano ("Hinday Accent",
"Honda Civil", "CX--5", "Rav", "F550") y `safelite_vehicle` recibe ese texto
crudo, no encuentra el vehiculo y el lead muere con slots_error='vehicle_fail'.

Aca solo se resuelve la CAPA 1 (normalizacion + fuzzy contra el catalogo).
La desambiguacion conversacional (capa 2) usara la lista `candidates` que
devuelve `normalize_vehicle`.

Endpoints usados (mismos headers que safelite.py):
  GET /vehicle/api/v1/vehicle/Makes/{year}          -> ["Acura", "Audi", ...]
  GET /vehicle/api/v1/vehicle/Models/{year}/{make}  -> ["Accord", "CR-V", ...]
"""
from __future__ import annotations

import difflib
import logging
import re
import unicodedata
from urllib.parse import quote

from app.safelite import SAFELITE, _sx

log = logging.getLogger("vehicle_norm")

# Confianza devuelta por normalize_vehicle
EXACT = "exact"
FUZZY = "fuzzy"
AMBIGUOUS = "ambiguous"
NONE = "none"

# Cuantos candidatos como maximo devolvemos para la capa 2
MAX_CANDIDATES = 8
# Umbral de difflib. Deliberadamente alto: preferimos 'ambiguous' antes que
# mandar al cliente a un vehiculo equivocado.
FUZZY_CUTOFF = 0.78


# ---------------------------------------------------------------------------
# Normalizacion de texto
# ---------------------------------------------------------------------------
def _strip_accents(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def clean_text(text: str | None) -> str:
    """Minusculas, sin acentos, guiones/espacios repetidos colapsados."""
    s = _strip_accents(str(text or "")).lower()
    s = s.replace("_", " ")
    s = re.sub(r"-{2,}", "-", s)
    s = re.sub(r"\s*-\s*", "-", s)
    s = re.sub(r"\s+", " ", s)
    return s.strip(" -")


def key(text: str | None) -> str:
    """Clave de comparacion: solo alfanumericos. 'CX--5' y 'cx 5' -> 'cx5'."""
    return re.sub(r"[^a-z0-9]", "", clean_text(text))


# ---------------------------------------------------------------------------
# Alias
# ---------------------------------------------------------------------------
# Marcas mal escritas por hispanohablantes. Clave = key() del texto del cliente.
# Valor = texto a buscar en el catalogo (puede ser lista de intentos).
MAKE_ALIASES: dict[str, str | list[str]] = {
    "hinday": "hyundai",
    "hunday": "hyundai",
    "hyunday": "hyundai",
    "hiunday": "hyundai",
    "jundai": "hyundai",
    "chevy": "chevrolet",
    "chebrolet": "chevrolet",
    "chevrolete": "chevrolet",
    "chevorlet": "chevrolet",
    "shevrolet": "chevrolet",
    "mercedes": "mercedes benz",
    "mercedez": "mercedes benz",
    "mercedesbenz": "mercedes benz",
    "mercedezbenz": "mercedes benz",
    "benz": "mercedes benz",
    "vw": "volkswagen",
    "volkswagon": "volkswagen",
    "wolkswagen": "volkswagen",
    "bolsvaguen": "volkswagen",
    "toyot": "toyota",
    "tollota": "toyota",
    "honada": "honda",
    "jonda": "honda",
    "nisan": "nissan",
    "nissa": "nissan",
    "nnisa": "nissan",
    "nisssan": "nissan",
    "mitsubichi": "mitsubishi",
    "mazada": "mazda",
    "masda": "mazda",
    "fordd": "ford",
    "dodgee": "dodge",
    "dodch": "dodge",
    "doge": "dodge",
    "ramm": "ram",
    "ram": ["ram", "dodge"],
    "gmc": "gmc",
    "jeap": "jeep",
    "yip": "jeep",
    "kya": "kia",
    "bmv": "bmw",
    "audy": "audi",
    "subarú": "subaru",
    "subaro": "subaru",
    "subru": "subaru",
    "folsvagen": "volkswagen",
    "crailer": "chrysler",
    "crysler": "chrysler",
    "crisler": "chrysler",
    "cryler": "chrysler",
    "chrisler": "chrysler",
    "toyoya": "toyota",
    "toyata": "toyota",
    "toyotta": "toyota",
    "chevi": "chevrolet",
    "cheby": "chevrolet",
    "shevy": "chevrolet",
    "hyndai": "hyundai",
    "hynday": "hyundai",
    "volsvagen": "volkswagen",
    "lezus": "lexus",
    "cadilac": "cadillac",
    "lincon": "lincoln",
    "landrover": "land rover",
    "rangerover": "land rover",
    "infinit": "infiniti",
    "infinite": "infiniti",
    "buik": "buick",
    "acuria": "acura",
    "acurra": "acura",
}

# Modelos mal escritos, validos para cualquier marca.
MODEL_ALIASES: dict[str, str | list[str]] = {
    "civil": "civic",
    "cibic": "civic",
    "sivic": "civic",
    "civi": "civic",
    "espres": "express",
    "expres": "express",
    "cvr": "cr-v",
    "crv": "cr-v",
    "cverre": "cr-v",
    "srv": "cr-v",
    "sereve": "cr-v",
    "hrv": "hr-v",
    "brv": "br-v",
    "cx": ["cx-", "cx"],
    "cx5": "cx-5",
    "cx7": "cx-7",
    "cx9": "cx-9",
    "cx3": "cx-3",
    "cx30": "cx-30",
    "mx5": "mx-5",
    "rav": "rav4",
    "rab4": "rav4",
    "rav 4": "rav4",
    "redford": "rav4",
    "ravford": "rav4",
    "ravfor": "rav4",
    "rafor": "rav4",
    "r4": "rav4",
    "rl": "3.5rl",
    "35rl": "3.5rl",
    "acent": "accent",
    "corola": "corolla",
    "carolla": "corolla",
    "korola": "corolla",
    "camri": "camry",
    "hailander": "highlander",
    "hilander": "highlander",
    "highlender": "highlander",
    "higlander": "highlander",
    "hailandar": "highlander",
    "tacoma": ["tacoma", "tacoma pickup"],
    "tundra": ["tundra", "tundra pickup"],
    "ranger": ["ranger", "ranger pickup"],
    "caravan": ["caravan", "grand caravan"],
    "granecaravan": "grand caravan",
    "esplorer": "explorer",
    "expedision": "expedition",
    "expidicion": "expedition",
    "espedicion": "expedition",
    "tauros": "taurus",
    "taurs": "taurus",
    "odysee": "odyssey",
    "odisee": "odyssey",
    "odisey": "odyssey",
    "einox": "equinox",
    "equinix": "equinox",
    "compas": "compass",
    "captiba": "captiva",
    "kaptiva": "captiva",
    "elentra": "elantra",
    "lentra": "elantra",
    "siena": "sienna",
    "tuczon": "tucson",
    "tuson": "tucson",
    "cheroki": "cherokee",
    "rangler": "wrangler",
    "komander": "commander",
    "comander": "commander",
    "comandante": "commander",
    "yukonxl": "yukon xl",
    "sentra": "sentra",
    "xterra": "xterra",
    "exterra": "xterra",
    "x-terra": "xterra",
    "altima": "altima",
    "versa": "versa",
    "sonata": "sonata",
    "jeta": "jetta",
    "yeta": "jetta",
    "escap": "escape",
    "sierra": ["sierra", "sierra pickup"],
    "envoque": "range rover evoque",
    "evoque": "range rover evoque",
}

# Series de camionetas: 'f550' -> 'F Series F550', '3500' -> 'Pickup 3500'.
_FORD_F_SERIES = re.compile(r"^f\s*-?\s*(1[05]0|[2-9]50)$")

# Alias de modelo dependientes de la marca (key(make) -> {key(model): intentos}).
# Las "familias": nombres comerciales que el catalogo de Safelite parte en
# variantes (Silverado -> Pickup C1500/K1500..., E300 -> E Class). Sin estos
# alias el lead moria en vehicle_fail aunque el auto existiera.
MODEL_ALIASES_BY_MAKE: dict[str, dict[str, str | list[str]]] = {
    "chevrolet": {
        # Silverado no existe antes de 1999: el catalogo usa Pickup C/K 1500...
        "silverado": ["silverado", "pickup c", "pickup k"],
        "cheyenne": ["silverado", "pickup c", "pickup k"],
        "silverado1500": ["silverado 1500", "pickup c1500", "pickup k1500"],
        "silverado2500": ["silverado 2500", "pickup c2500", "pickup k2500"],
        "silverado3500": ["silverado 3500", "pickup c3500", "pickup k3500"],
        "colorado": ["colorado", "colorado pickup"],
        "s10": ["s10", "s10 pickup"],
        "tahoe": ["tahoe", "tahoe utility"],
        "suburban": ["suburban", "suburban c", "suburban k"],
        "express": ["express", "express van"],
        "equinox": ["equinox"],
        "captiva": ["captiva sport", "captiva"],
    },
    "gmc": {
        "sierra": ["sierra", "pickup c", "pickup k"],
        "sierra1500": ["sierra 1500", "pickup c1500", "pickup k1500"],
        "sierra2500": ["sierra 2500", "pickup c2500", "pickup k2500"],
        "sierra3500": ["sierra 3500", "pickup c3500", "pickup k3500"],
        "canyon": ["canyon", "canyon pickup"],
        "savana": ["savana", "savana van"],
        "yukon": ["yukon", "yukon utility"],
        "yukonxl": ["yukon xl", "yukon"],
    },
    "dodge": {
        "ram": ["pickup", "ram"],
        "ram1500": "pickup 1500",
        "ram2500": "pickup 2500",
        "ram3500": "pickup 3500",
        "pickup1500": "pickup 1500",
        "pickup2500": "pickup 2500",
        "pickup3500": "pickup 3500",
        "ramvan": ["ram van", "van"],
        "ramcharger": ["ramcharger"],
        "caravan": ["caravan", "grand caravan"],
        "grandcaravan": ["grand caravan", "caravan"],
        "durango": ["durango", "durango utility"],
        "journey": ["journey"],
    },
    "ram": {
        "1500": "pickup 1500",
        "2500": "pickup 2500",
        "3500": "pickup 3500",
        "ram1500": "pickup 1500",
        "ram2500": "pickup 2500",
        "ram3500": "pickup 3500",
        "promaster": ["promaster", "promaster van"],
    },
    "ford": {
        # F150/F250... el catalogo los guarda como "F Series F150"
        "f150": ["f series f150", "f-150"],
        "f250": ["f series f250", "f-250"],
        "f350": ["f series f350", "f-350"],
        "f450": ["f series f450", "f-450"],
        "f550": ["f series f550", "f-550"],
        "f650": ["f series f650", "f-650"],
        "f750": ["f series f750", "f-750"],
        "f100": ["f series f100", "f-100"],
        "superduty": ["f series", "super duty"],
        "fseries": ["f series"],
        "econoline": ["econoline", "e series", "club wagon"],
        "e150": ["econoline e150", "e series e150"],
        "e250": ["econoline e250", "e series e250", "econoline"],
        "e350": ["econoline e350", "e series e350"],
        "transit": ["transit", "transit connect", "transit van"],
        "explorer": ["explorer", "explorer utility"],
        "escape": ["escape", "escape utility"],
        "expedition": ["expedition", "expedition utility"],
        "taurus": ["taurus"],
        "ranger": ["ranger", "ranger pickup"],
        "bronco": ["bronco", "bronco sport", "bronco utility"],
    },
    "mercedesbenz": {
        # e300 / c250 / s550 -> el catalogo usa clases
        "e300": ["e class", "e300"],
        "e350": ["e class", "e350"],
        "e320": ["e class", "e320"],
        "c250": ["c class", "c250"],
        "c300": ["c class", "c300"],
        "c350": ["c class", "c350"],
        "s550": ["s class", "s550"],
        "s500": ["s class", "s500"],
        "gla250": ["gla class", "gla"],
        "glc300": ["glc class", "glc"],
        "gle350": ["gle class", "gle"],
        "ml350": ["ml class", "m class"],
        "sprinter": ["sprinter", "sprinter van"],
    },
    "bmw": {
        "328i": ["3 series", "328i"],
        "330i": ["3 series", "330i"],
        "335i": ["3 series", "335i"],
        "528i": ["5 series", "528i"],
        "535i": ["5 series", "535i"],
        "x3": ["x3", "x3 utility"],
        "x5": ["x5", "x5 utility"],
    },
    "toyota": {
        "tacoma": ["tacoma", "tacoma pickup"],
        "tundra": ["tundra", "tundra pickup"],
        "hilux": ["hilux", "pickup"],
        "rav4": ["rav4", "rav 4"],
        "4runner": ["4runner", "four runner"],
        "prius": ["prius", "prius c", "prius v"],
        "highlander": ["highlander", "highlander utility"],
    },
    "nissan": {
        "frontier": ["frontier", "frontier pickup"],
        "xterra": ["xterra"],
        "titan": ["titan", "titan pickup"],
        "nv200": ["nv200", "nv 200"],
        "pathfinder": ["pathfinder", "pathfinder utility"],
        "quest": ["quest us only", "quest"],
        # El D21 / Hardbody de los 90 está en el catálogo como 850 Pickup.
        "d21": ["850 pickup", "pickup"],
        "hardbody": ["850 pickup", "pickup"],
    },
    "honda": {
        "crv": ["cr-v", "crv"],
        "hrv": ["hr-v", "hrv"],
        "ridgeline": ["ridgeline", "ridgeline pickup"],
        "odyssey": ["odyssey", "odyssey van"],
    },
    "jeep": {
        "wrangler": ["wrangler", "wrangler unlimited"],
        "cherokee": ["cherokee", "grand cherokee"],
        "grandcherokee": ["grand cherokee", "cherokee"],
    },
    "hyundai": {
        "santafe": ["santa fe", "santa fe sport"],
        "tucson": ["tucson", "tucson utility"],
    },
    "mazda": {
        "cx5": ["cx-5", "cx5"],
        "cx7": ["cx-7", "cx7"],
        "cx9": ["cx-9", "cx9"],
        "cx3": ["cx-3", "cx3"],
        "cx30": ["cx-30", "cx30"],
        "b2300": ["b series", "b2300"],
        "b3000": ["b series", "b3000"],
    },
    "chrysler": {
        "towncountry": ["town & country", "town and country"],
        "town": ["town & country", "town and country"],
    },
    "volkswagen": {
        "jetta": ["jetta", "jetta sedan"],
        "golf": ["golf", "golf gti", "rabbit"],
    },
    "landrover": {
        "evoque": "range rover evoque",
        "envoque": "range rover evoque",
        "range rover evoque": "range rover evoque",
        "range rover sport": "range rover sport",
        "range rover": "range rover",
    },
}


def _alias_attempts(raw: str, table: dict[str, str | list[str]]) -> list[str]:
    val = table.get(key(raw))
    if val is None:
        return []
    return [val] if isinstance(val, str) else list(val)


# Las tablas se escriben legibles ("mercedes-benz", "grand caravan") pero la
# busqueda usa key(); se normalizan una sola vez al importar el modulo.
MODEL_ALIASES = {key(k): v for k, v in MODEL_ALIASES.items()}
MODEL_ALIASES_BY_MAKE = {
    key(mk): {key(k): v for k, v in tabla.items()}
    for mk, tabla in MODEL_ALIASES_BY_MAKE.items()
}
MAKE_ALIASES = {key(k): v for k, v in MAKE_ALIASES.items()}


def _model_alias_attempts(make: str, model: str) -> list[str]:
    attempts: list[str] = []
    by_make = MODEL_ALIASES_BY_MAKE.get(key(make), {})
    attempts += _alias_attempts(model, by_make)
    attempts += _alias_attempts(model, MODEL_ALIASES)
    k = key(model)
    m = _FORD_F_SERIES.match(clean_text(model).replace("-", ""))
    if m:
        attempts.append(f"f series f{m.group(1)}")
        attempts.append(f"f-{m.group(1)}")
    clase = re.fullmatch(r"([a-z]{1,3})\d{3}", k)
    if clase and key(make).startswith("mercedes"):
        attempts.append(f"{clase.group(1)} class")
    if re.fullmatch(r"[1-9][05]00", k):
        attempts.append(f"pickup {k}")
    # dedup preservando orden
    return list(dict.fromkeys(a for a in attempts if a))


# ---------------------------------------------------------------------------
# Catalogo Safelite (cacheado en memoria)
# ---------------------------------------------------------------------------
_makes_cache: dict[str, list[str]] = {}
_models_cache: dict[tuple[str, str], list[str]] = {}


def _get_list(url: str) -> list[str]:
    with _sx(timeout=20) as c:
        r = c.get(url)
        if r.status_code != 200:
            return []
        data = r.json() or []
    out: list[str] = []
    for item in data:
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, dict):
            v = item.get("make") or item.get("model") or item.get("name")
            if v:
                out.append(str(v))
    return out


def safelite_makes(year: str | int) -> list[str]:
    y = str(year).strip()
    if not re.fullmatch(r"\d{4}", y):
        return []
    if y not in _makes_cache:
        try:
            _makes_cache[y] = _get_list(f"{SAFELITE}/vehicle/api/v1/vehicle/Makes/{y}")
        except Exception:
            log.exception("safelite_makes %s", y)
            return []
    return _makes_cache[y]


def safelite_models(year: str | int, make: str) -> list[str]:
    y, mk = str(year).strip(), (make or "").strip()
    if not (re.fullmatch(r"\d{4}", y) and mk):
        return []
    ck = (y, mk.lower())
    if ck not in _models_cache:
        try:
            _models_cache[ck] = _get_list(
                f"{SAFELITE}/vehicle/api/v1/vehicle/Models/{y}/{quote(mk)}"
            )
        except Exception:
            log.exception("safelite_models %s %s", y, mk)
            return []
    return _models_cache[ck]


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------
def _match(raw: str, catalog: list[str], attempts: list[str]) -> tuple[str | None, str, list[str]]:
    """
    Devuelve (valor_catalogo | None, confianza, candidatos).

    Cascada: exacto -> alias exacto -> contencion de substring -> difflib.
    El exacto va PRIMERO para que un alias no reescriba un valor que ya existe
    en el catalogo (ej: Dodge 'Caravan' si existe tal cual en 1998).
    """
    if not catalog:
        return None, NONE, []

    by_key: dict[str, str] = {}
    for c in catalog:
        by_key.setdefault(key(c), c)

    k = key(raw)
    if not k:
        return None, NONE, []
    if k in by_key:
        return by_key[k], EXACT, [by_key[k]]

    for a in attempts:
        ak = key(a)
        if ak and ak in by_key:
            return by_key[ak], EXACT, [by_key[ak]]

    # contencion sobre el texto crudo: 'tundra' -> 'Tundra Pickup',
    # 'f550' -> 'F Series F550', 'silverado' -> las 12 variantes (ambiguo)
    hits = list(dict.fromkeys(
        orig for ck, orig in by_key.items() if k in ck or ck in k
    ))
    if len(hits) == 1:
        return hits[0], FUZZY, hits
    if len(hits) > 1:
        return None, AMBIGUOUS, hits[:MAX_CANDIDATES]

    # union de contenciones de todos los intentos (ej: silverado -> pickup c/k)
    union: list[str] = []
    for probe in [key(a) for a in attempts]:
        if not probe:
            continue
        union += [orig for ck, orig in by_key.items() if probe in ck]
    union = list(dict.fromkeys(union))
    if len(union) == 1:
        return union[0], FUZZY, union
    if len(union) > 1:
        return None, AMBIGUOUS, union[:MAX_CANDIDATES]

    keys = list(by_key.keys())
    for probe in [k] + [key(a) for a in attempts]:
        if not probe:
            continue
        close = difflib.get_close_matches(probe, keys, n=MAX_CANDIDATES, cutoff=FUZZY_CUTOFF)
        if len(close) == 1:
            return by_key[close[0]], FUZZY, [by_key[close[0]]]
        if len(close) > 1:
            return None, AMBIGUOUS, [by_key[c] for c in close]

    # nada: devolvemos lo mas parecido posible para la capa 2
    loose = difflib.get_close_matches(k, keys, n=MAX_CANDIDATES, cutoff=0.45)
    return None, NONE, [by_key[c] for c in loose]


# ---------------------------------------------------------------------------
# API publica
# ---------------------------------------------------------------------------
def normalize_vehicle(year: str | int, make: str, model: str) -> dict:
    """
    Normaliza marca/modelo contra el catalogo real de Safelite para ese anio.

    Devuelve:
      {'make': str|None, 'model': str|None,
       'candidates': [str, ...],          # modelos posibles (capa 2)
       'confidence': 'exact'|'fuzzy'|'ambiguous'|'none',
       'make_confidence': ..., 'make_candidates': [...]}

    'make'/'model' vienen con la grafia EXACTA del catalogo cuando se resuelven.
    """
    result = {
        "make": None,
        "model": None,
        "candidates": [],
        "confidence": NONE,
        "make_confidence": NONE,
        "make_candidates": [],
    }
    y = str(year or "").strip()
    if not re.fullmatch(r"\d{4}", y):
        return result

    makes = safelite_makes(y)
    mk, mk_conf, mk_cands = _match(make, makes, _alias_attempts(make, MAKE_ALIASES))
    result["make_confidence"] = mk_conf
    result["make_candidates"] = mk_cands
    if not mk:
        result["confidence"] = mk_conf if mk_conf == AMBIGUOUS else NONE
        return result
    result["make"] = mk

    models = safelite_models(y, mk)
    md, md_conf, md_cands = _match(model, models, _model_alias_attempts(mk, model))
    result["model"] = md
    result["candidates"] = md_cands
    if md and mk_conf == FUZZY and md_conf == EXACT:
        md_conf = FUZZY
    result["confidence"] = md_conf
    return result
