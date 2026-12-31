"""
Extraccion robusta de codigo postal desde el texto del cliente.

Problema que resuelve: 17 de 68 leads dieron el auto pero NUNCA quedo grabado
el zip, asi que jamas vieron horarios. El extractor viejo era
`re.search(r"\\b(\\d{5})\\b")` y ademas solo se ejecutaba cuando el mensaje se
clasificaba como "direccion", de modo que se perdian casos muy comunes:

    "29349."                  -> puntuacion pegada
    "29349-1234"              -> ZIP+4
    "2 9 3 4 9"               -> digitos separados
    "2015 Toyota Tundra 29349"-> venia junto con el auto y se descartaba
    "vivo en Gaffney SC"      -> ciudad/estado, sin zip

Aca solo se extrae/resuelve el zip. No se decide nada del flujo.
"""
from __future__ import annotations

import logging
import re
import unicodedata
from datetime import date
from urllib.parse import quote

log = logging.getLogger("zip_norm")

# Rango real de ZIPs USA (00501 Holtsville NY es el mas bajo en uso).
_ZIP_MIN = 500
_ZIP_MAX = 99950

# Un año (1900-2099) nunca es un zip, y un telefono tampoco.
_YEAR_RE = re.compile(r"^(19|20)\d{2}$")
# "20014" junto a un carro es 2014, no un código postal.
_YEAR_TYPO_RE = re.compile(r"^(19|20)0(\d{2})$")
_CAR_HINT_RE = re.compile(
    r"\b(nissan|nnisa|nissa|nisan|frontier|fronter|toyota|corola|carolla|corolla|"
    r"honda|ford|chevrolet|chevy|hyundai|hinday|dodge|jeep|kia|gmc|bmw|audi|"
    r"subaru|subaro|volkswagen|mazda|cadillac|buick|chrysler|crailer|acura|acuria|acurra|infiniti|lexus|"
    r"mercedes|modelo|marca|carro|vehiculo|auto|expedition|expedision|equinox|einox|"
    r"taurus|tauros|odyssey|odysee|compass|captiva|yukon|elantra|elentra)\b"
)

# Estados USA: abreviatura -> nombre (para armar la query de geocoding).
US_STATES: dict[str, str] = {
    "al": "Alabama", "ak": "Alaska", "az": "Arizona", "ar": "Arkansas",
    "ca": "California", "co": "Colorado", "ct": "Connecticut", "de": "Delaware",
    "fl": "Florida", "ga": "Georgia", "hi": "Hawaii", "id": "Idaho",
    "il": "Illinois", "in": "Indiana", "ia": "Iowa", "ks": "Kansas",
    "ky": "Kentucky", "la": "Louisiana", "me": "Maine", "md": "Maryland",
    "ma": "Massachusetts", "mi": "Michigan", "mn": "Minnesota",
    "ms": "Mississippi", "mo": "Missouri", "mt": "Montana", "ne": "Nebraska",
    "nv": "Nevada", "nh": "New Hampshire", "nj": "New Jersey",
    "nm": "New Mexico", "ny": "New York", "nc": "North Carolina",
    "nd": "North Dakota", "oh": "Ohio", "ok": "Oklahoma", "or": "Oregon",
    "pa": "Pennsylvania", "ri": "Rhode Island", "sc": "South Carolina",
    "sd": "South Dakota", "tn": "Tennessee", "tx": "Texas", "ut": "Utah",
    "vt": "Vermont", "va": "Virginia", "wa": "Washington",
    "wv": "West Virginia", "wi": "Wisconsin", "wy": "Wyoming",
    "dc": "District of Columbia",
}

# Como los hispanohablantes nombran los estados donde opera el negocio.
_STATE_ES = {
    "carolina del sur": "sc",
    "carolina del norte": "nc",
    "georgia": "ga",
    "tennessee": "tn",
    "tenesi": "tn",
    "florida": "fl",
    "texas": "tx",
    "tejas": "tx",
    "virginia": "va",
    "nueva york": "ny",
    "california": "ca",
    "carolina sur": "sc",
    "carolina norte": "nc",
}

# Palabras que indican que el numero NO es un zip.
# Palabras que nunca son una ciudad (evita "todo ok" -> Todo, Oklahoma).
_CITY_STOPWORDS = {
    "todo", "esta", "este", "esto", "eso", "muy", "bien", "mal", "gracias",
    "hola", "buenas", "bueno", "buena", "claro", "listo", "dale", "vale",
    "perfecto", "ahora", "aqui", "alla", "casa", "trabajo", "carro", "auto",
    "que", "para", "porque", "cuando", "donde", "como", "pero", "tambien",
    "thanks", "thank", "yes", "yeah", "okay", "sure", "home", "work", "car",
    "estado", "state",
}

# Si solo dice el estado, el zip de la capital alcanza para cotizar la zona.
_STATE_CAPITAL = {
    "al": "Montgomery", "ak": "Anchorage", "az": "Phoenix", "ar": "Little Rock",
    "ca": "Sacramento", "co": "Denver", "ct": "Hartford", "de": "Dover",
    "fl": "Tallahassee", "ga": "Atlanta", "hi": "Honolulu", "id": "Boise",
    "il": "Springfield", "in": "Indianapolis", "ia": "Des Moines", "ks": "Topeka",
    "ky": "Frankfort", "la": "Baton Rouge", "me": "Augusta", "md": "Annapolis",
    "ma": "Boston", "mi": "Lansing", "mn": "Saint Paul", "ms": "Jackson",
    "mo": "Jefferson City", "mt": "Helena", "ne": "Lincoln", "nv": "Carson City",
    "nh": "Concord", "nj": "Trenton", "nm": "Santa Fe", "ny": "Albany",
    "nc": "Raleigh", "nd": "Bismarck", "oh": "Columbus", "ok": "Oklahoma City",
    "or": "Salem", "pa": "Harrisburg", "ri": "Providence", "sc": "Columbia",
    "sd": "Pierre", "tn": "Nashville", "tx": "Austin", "ut": "Salt Lake City",
    "vt": "Montpelier", "va": "Richmond", "wa": "Olympia", "wv": "Charleston",
    "wi": "Madison", "wy": "Cheyenne", "dc": "Washington",
}

_NOT_ZIP_CTX = re.compile(
    r"(?i)(\$|d[oó]lar|dolares|pesos|precio|cuesta|cobran|millas|miles|"
    r"tel[eé]fono|celular|whatsapp|phone)"
)

# Un VIN trae rachas de 5 dígitos (16529 dentro de 19XFA16529E015815).
# Eso no es un código postal. I, O y Q no existen en un VIN.
_VIN_CHARS = "A-HJ-NPR-Z0-9"
# Sin espacios: "de es19XFA..." son dos palabras. El espacio no pega el "de".
_VIN_SOLID = re.compile(rf"(?i)[{_VIN_CHARS}]{{17,32}}")
_VIN_SPACED = re.compile(rf"(?i)[{_VIN_CHARS}]+(?:[\s\-]+[{_VIN_CHARS}]+){{2,}}")
_VIN_WEIGHTS = (8, 7, 6, 5, 4, 3, 2, 10, 0, 9, 8, 7, 6, 5, 4, 3, 2)
_VIN_VALUE = {str(i): i for i in range(10)}
_VIN_VALUE.update({
    "A": 1, "B": 2, "C": 3, "D": 4, "E": 5, "F": 6, "G": 7, "H": 8,
    "J": 1, "K": 2, "L": 3, "M": 4, "N": 5, "P": 7, "R": 9,
    "S": 2, "T": 3, "U": 4, "V": 5, "W": 6, "X": 7, "Y": 8, "Z": 9,
})
# "es19XFA..." / "vin19XFA..." — el prefijo es palabra, el VIN va pegado.
_VIN_GLUE = {
    "ES", "EL", "DE", "UN", "MI", "LA", "LO", "DEL", "VIN", "NUM", "NO",
    "SER", "SERIE", "NUMERO", "NOMERO", "NRO", "SN",
}


def vin_check_digit_ok(vin: str) -> bool:
    """Dígito de control ISO. Sirve para no confundir un VIN pegado con otra cosa."""
    vin = (vin or "").upper()
    if not re.fullmatch(rf"[{_VIN_CHARS}]{{17}}", vin):
        return False
    if not re.search(r"[A-Z]", vin) or not re.search(r"\d", vin):
        return False
    total = sum(_VIN_VALUE[ch] * weight for ch, weight in zip(vin, _VIN_WEIGHTS))
    rest = total % 11
    expect = "X" if rest == 10 else str(rest)
    return vin[8] == expect


def _glued_vin(compact: str) -> str:
    """17 caracteres al final de 'es' + VIN, o al principio si lo que sobra son letras."""
    extra = len(compact) - 17
    if not (1 <= extra <= 15):
        return ""
    prefix, body = compact[:extra], compact[extra:]
    if prefix.isalpha() and (vin_check_digit_ok(body) or prefix in _VIN_GLUE):
        return body
    head, suffix = compact[:17], compact[17:]
    if suffix.isalpha() and (vin_check_digit_ok(head) or suffix in _VIN_GLUE):
        return head
    return ""


def _vin_has_letter_after_digit(compact: str) -> bool:
    """'BMW' + dígitos no es un VIN. El VIN trae una letra después de un número."""
    return bool(re.search(r"\d[A-Z]", compact or ""))


def find_vin(text: str | None) -> str:
    """VIN de 17, también pegado a 'es' o 'numero' y con espacios."""
    raw = re.sub(r"\[[^\]]*\]", " ", str(text or ""))
    for match in _VIN_SOLID.finditer(raw):
        compact = match.group(0).upper()
        if len(compact) == 17 and re.search(r"[A-Z]", compact) and re.search(r"\d", compact):
            return compact
        hit = _glued_vin(compact)
        if hit:
            return hit
    for match in _VIN_SPACED.finditer(raw):
        compact = re.sub(r"[\s\-]", "", match.group(0)).upper()
        if (
            len(compact) == 17
            and vin_check_digit_ok(compact)
            and _vin_has_letter_after_digit(compact)
        ):
            return compact
        if 18 <= len(compact) <= 32:
            hit = _glued_vin(compact)
            if hit and vin_check_digit_ok(hit):
                return hit
    return ""


def strip_vin_text(text: str | None) -> str:
    """Quita el VIN del texto para que sus dígitos no se lean como ZIP ni teléfono."""
    raw = str(text or "")
    for _ in range(3):
        vin = find_vin(raw)
        if not vin:
            break
        pattern = r"[\s\-]*".join(re.escape(ch) for ch in vin)
        cleaned = re.sub(pattern, " ", raw, count=1, flags=re.I)
        if cleaned == raw:
            break
        raw = cleaned
    return raw


def _strip_accents(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def _norm(text: str | None) -> str:
    return re.sub(r"\s+", " ", _strip_accents(str(text or "")).lower()).strip()


def _valid_zip(z: str) -> bool:
    if not re.fullmatch(r"\d{5}", z or ""):
        return False
    if _YEAR_RE.match(z):
        return False
    return _ZIP_MIN <= int(z) <= _ZIP_MAX


def _year_typed_with_extra_zero(cand: str, text: str) -> bool:
    """20014 al lado de un carro es el año 2014. Un zip solo, como 20001, se queda."""
    m = _YEAR_TYPO_RE.fullmatch(cand or "")
    if not m:
        return False
    year = int(m.group(1) + m.group(2))
    if not (1985 <= year <= date.today().year + 1):
        return False
    raw = str(text or "")
    if re.search(r"(?<!\d)(?:19|20)\d{2}(?!\d)", raw):
        return False
    return bool(_CAR_HINT_RE.search(_norm(raw)))


def extract_zip(text: str | None) -> str:
    """
    Devuelve el zip de 5 digitos encontrado en el texto, o "".

    Tolera puntuacion pegada, ZIP+4 y digitos separados por espacios.
    Rechaza años, telefonos y numeros con contexto de dinero.
    """
    raw = strip_vin_text(text)
    if not raw.strip():
        return ""

    t = _norm(raw)

    # ZIP+4: 29349-1234 -> 29349
    m = re.search(r"(?<!\d)(\d{5})-\d{4}(?!\d)", t)
    if m and _valid_zip(m.group(1)):
        return m.group(1)

    # caso normal: 5 digitos aislados por cualquier separador no numerico
    for cand in re.findall(r"(?<!\d)(\d{5})(?!\d)", t):
        if not _valid_zip(cand) or _year_typed_with_extra_zero(cand, raw):
            continue
        # descartar si el numero viene rodeado de contexto de dinero/telefono
        i = t.find(cand)
        ctx = t[max(0, i - 25): i + len(cand) + 15]
        if _NOT_ZIP_CTX.search(ctx):
            continue
        return cand

    # digitos separados: "2 9 3 4 9" / "2-9-3-4-9" / "29 349"
    m = re.search(r"(?<!\d)(\d[\s\-]){4}\d(?!\d)", t)
    if m:
        cand = re.sub(r"\D", "", m.group(0))
        if _valid_zip(cand) and not _year_typed_with_extra_zero(cand, raw):
            return cand
    # "4 2011" (toyota R4 2011) no es un zip. Un año pegado en el tramo se descarta.
    for m in re.finditer(r"(?<!\d)(\d[\d\s\-]{3,8}\d)(?!\d)", t):
        span = m.group(1)
        if re.search(r"(?:19|20)\d{2}", span):
            continue
        cand = re.sub(r"\D", "", span)
        if len(cand) == 5 and _valid_zip(cand) and not _year_typed_with_extra_zero(cand, raw) and not _NOT_ZIP_CTX.search(t):
            return cand

    return ""


def extract_city_state(text: str | None) -> tuple[str, str]:
    """
    Detecta 'ciudad, estado' en el mensaje. Devuelve (ciudad, abrev_estado).

    Reconoce 'Gaffney SC', 'vivo en charlotte nc', 'Spartanburg, Carolina del Sur'.
    Si no encuentra estado devuelve ("", "").
    """
    t = _norm(text)
    if not t:
        return "", ""

    # "people in collagedale", "vivo en charlotte", "i live in manson"
    t = _strip_place_filler(t)
    t = t.replace(",", " , ")

    state = ""
    # estado escrito en español / nombre completo
    for name, abbr in _STATE_ES.items():
        if re.search(rf"\b{re.escape(name)}\b", t):
            state = abbr
            t = re.sub(rf"\b{re.escape(name)}\b", " ", t)
            break
    if not state:
        for abbr, full in US_STATES.items():
            if re.search(rf"\b{re.escape(full.lower())}\b", t):
                state = abbr
                t = re.sub(rf"\b{re.escape(full.lower())}\b", " ", t)
                break
    city_from_pair = ""
    if not state:
        # 'gaffney sc' o 'indianapolis in'. 'todo ok' no es Oklahoma.
        for m in re.finditer(r"\b([a-z]{4,})\s+([a-z]{2})\b", t):
            abbr = m.group(2)
            if abbr not in US_STATES or abbr == "de" or m.group(1) in _CITY_STOPWORDS:
                continue
            state = abbr
            city_from_pair = m.group(1)
            t = t[: m.start()] + " " + t[m.end() :]
            break
    if not state:
        cleaned = t.replace(",", " ").strip()
        if len(cleaned.split()) <= 4:
            m = re.search(r"\b([a-z]{2})\b\s*$", cleaned)
            if m and m.group(1) in US_STATES and m.group(1) not in {"ok", "de"}:
                state = m.group(1)
                t = t[: m.start()]

    if not state:
        return "", ""
    if city_from_pair and city_from_pair not in _CITY_STOPWORDS:
        return city_from_pair.title(), state

    t = re.sub(r"\b(codigo|postal|zip|zipcode)\b", " ", t)
    t = re.sub(r"\d+", " ", t)
    city = re.sub(r"[^a-z\s]", " ", t)
    city = re.sub(r"\s+", " ", city).strip()
    city = _strip_place_filler(city)
    # descartar restos de chat
    city = re.sub(
        r"^(hola|buenas|buenos dias|gracias|ok|si|sí|no|mi|el|la|zip|codigo postal)\s+",
        "",
        city,
    ).strip()
    if len(city) < 3 or city in _CITY_STOPWORDS:
        if city_from_pair and city_from_pair not in _CITY_STOPWORDS:
            return city_from_pair.title(), state
        return "", state
    return city.title(), state


def _strip_place_filler(text: str) -> str:
    """Quita 'people in', 'vivo en', 'i live in'. La ciudad se queda."""
    t = (text or "").strip()
    lead = re.compile(
        r"^(?:(?:yo|i|we|im)\s+)?"
        r"(?:people|personas|gente|vivo|vivimos|estoy|estamos|resido|"
        r"live|living|quedo|queda|soy|es|me\s+queda)\s+"
        r"(?:en|in|por|de|from|cerca\s+de|near)?\s*"
    )
    short = re.compile(r"^(?:en|in|de|from|near|por)\s+")
    for _ in range(3):
        nxt = lead.sub("", t).strip()
        nxt = short.sub("", nxt).strip()
        if nxt == t:
            break
        t = nxt
    return t


def _state_abbr(name: str) -> str:
    raw = _norm(name)
    if raw in US_STATES:
        return raw
    if raw in _STATE_ES:
        return _STATE_ES[raw]
    for abbr, full in US_STATES.items():
        if full.lower() == raw:
            return abbr
    return ""


def _photon_place(city: str, state: str) -> dict:
    """Corrige 'collagedale' a Collegedale. Photon aguanta la falta de ortografía."""
    if not city:
        return {}
    import httpx

    query = f"{city} {US_STATES.get(state, state)}".strip()
    url = "https://photon.komoot.io/api/"
    try:
        with httpx.Client(timeout=12, trust_env=False) as client:
            resp = client.get(
                url,
                params={"q": query, "limit": 5, "lang": "en"},
                headers={"User-Agent": "AgenteVentas/1.0", "Accept": "application/json"},
            )
        if resp.status_code != 200:
            return {}
        features = (resp.json() or {}).get("features") or []
    except Exception:
        log.exception("photon %r", query)
        return {}
    picked = None
    for feat in features:
        props = feat.get("properties") or {}
        if (props.get("countrycode") or "").upper() != "US":
            continue
        st = _state_abbr(props.get("state") or "")
        if state and st and st != state:
            continue
        if (props.get("osm_key") or "") == "place":
            picked = props
            break
        if picked is None and props.get("name"):
            picked = props
    if not picked:
        return {}
    name = (picked.get("name") or "").strip()
    st = _state_abbr(picked.get("state") or "") or state
    if not name:
        return {}
    return {"city": name, "state": st}


def _zips_de_ciudad(city: str, state: str) -> list[str]:
    """
    Zips de una ciudad USA via api.zippopotam.us (gratis, sin key).

    Nominatim devuelve el centroide sin codigo postal para ciudades grandes
    ("Charlotte NC" -> sin zip), asi que este es el resolver primario.
    """
    if not (city and state):
        return []
    import httpx

    url = f"https://api.zippopotam.us/us/{state.lower()}/{quote(city.lower())}"
    try:
        with httpx.Client(timeout=12, trust_env=False) as c:
            r = c.get(url, headers={"Accept": "application/json"})
        if r.status_code != 200:
            return []
        data = r.json() or {}
    except Exception:
        log.exception("zippopotam %r", url)
        return []
    out = []
    for place in data.get("places") or []:
        z = str(place.get("post code") or "").strip()
        if _valid_zip(z):
            out.append(z)
    return out


def _zip_close(typed: str, candidate: str) -> bool:
    """64241 y 46241 son el mismo código con dos dígitos cambiados de lugar."""
    if not (typed and candidate) or typed == candidate:
        return typed == candidate
    if sorted(typed) == sorted(candidate):
        return True
    return sum(a != b for a, b in zip(typed, candidate)) == 1


def resolve_zip(text: str | None, geocoder=None, validator=None, city_lookup=None) -> dict:
    """
    Resuelve el zip del mensaje.

    1) zip explicito en el texto.
    2) si no hay, 'ciudad estado' -> catalogo de zips de la ciudad -> geocoder.

    El zip por ciudad es APROXIMADO (source='city'): sirve para poder mostrar
    horarios de la zona; la direccion exacta se confirma despues.

    `geocoder`, `validator` (safelite_zip) y `city_lookup` se inyectan para
    poder testear sin red.

    Devuelve {'zip','source','city','state'} con source en 'text'|'city'|''.
    """
    out = {"zip": "", "source": "", "city": "", "state": ""}
    # El carro y la ciudad llegan en globos distintos. Juntos, la ciudad
    # se traga la frase del auto y no sale el código.
    lines = [ln.strip() for ln in re.split(r"[\n|]+", str(text or "")) if ln.strip()]
    if len(lines) > 1:
        hits = []
        for ln in lines:
            hit = resolve_zip(ln, geocoder=geocoder, validator=validator, city_lookup=city_lookup)
            if hit.get("zip"):
                hits.append(hit)
        if hits:
            hits.sort(key=lambda h: (0 if h.get("source") == "text" else 1, len(h.get("city") or "")))
            return hits[0]

    def _accepts(candidate: str) -> bool:
        if not candidate:
            return False
        if validator is None:
            return True
        try:
            return bool(validator(candidate))
        except Exception:
            log.exception("resolve_zip validate %s", candidate)
            return False

    z = extract_zip(text)
    typed_bad = ""
    if z and not _accepts(z):
        typed_bad = z
        z = ""
    if z:
        out.update(zip=z, source="text")
        return out

    city, state = extract_city_state(text)
    if not city and state:
        city = _STATE_CAPITAL.get(state, "")
    out["city"], out["state"] = city, state
    if not (city and state):
        return out

    lookup = city_lookup if city_lookup is not None else _zips_de_ciudad

    def _take(cands: list[str], place: str) -> str:
        valid = [c for c in cands if _valid_zip(c)]
        if typed_bad:
            for cand in valid:
                if _zip_close(typed_bad, cand) and _accepts(cand):
                    return cand
        for cand in valid:
            if _accepts(cand):
                return cand
        return "" if validator is not None else (valid[0] if valid else "")

    try:
        candidates = lookup(city, state) or []
    except Exception:
        log.exception("resolve_zip city_lookup %s %s", city, state)
        candidates = []
    chosen = _take(candidates, city)
    if not chosen and city_lookup is None:
        fixed = _photon_place(city, state)
        if fixed.get("city"):
            city = fixed["city"]
            state = fixed.get("state") or state
            out["city"], out["state"] = city, state
            try:
                candidates = lookup(city, state) or []
            except Exception:
                log.exception("resolve_zip city_lookup %s %s", city, state)
                candidates = []
            chosen = _take(candidates, city)
    if chosen:
        out.update(zip=chosen, source="city")
        log.info("resolve_zip por ciudad %s %s -> %s", city, state, chosen)
        return out

    # respaldo: geocoding libre
    if geocoder is None:
        from .legacy import geocode_address as geocoder  # import tardio: evita ciclo

    query = f"{city}, {US_STATES.get(state, state).title()}, USA"
    try:
        hit = geocoder(query) or {}
    except Exception:
        log.exception("resolve_zip geocode %r", query)
        return out

    z = extract_zip(hit.get("zip") or "")
    if z and _valid_zip(z):
        out.update(zip=z, source="city")
        if hit.get("city"):
            out["city"] = hit["city"]
        if hit.get("state"):
            abbr = _state_abbr(hit["state"])
            if abbr:
                out["state"] = abbr
        log.info("resolve_zip por geocoder %r -> %s", query, z)
    return out
