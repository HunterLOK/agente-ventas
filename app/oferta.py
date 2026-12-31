"""Todo lo que lee el cliente desde el precio hasta el cierre. Se edita aquí.

Orden:
  1. texto()          precio y pocos horarios
  2. pedir_telefono() un mensaje aparte, cálido
  3. pedir_direccion() solo si mandó el teléfono
  4. silencio

Tono: sin emojis, sin signos de exclamación y sin "muchas gracias".

OJO: los títulos "Horarios en" y "Open times in", con el código postal al
lado, son la señal de que la oferta ya salió. Si cambian, cambia es_oferta().
"""
from __future__ import annotations

import random
import re
from datetime import datetime

# Desde qué precio al cliente se invita a conversar. "Más de 400" no incluye 400.
NEGOCIAR_DESDE = 500

# En los chats, con listas de 4 o menos dejó el teléfono el 29%. Con más, el 17%.
MAX_HORARIOS = 4

_SENAL = re.compile(r"horarios en|open times in", re.I)
_DIAS = ("Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo")
_MESES = ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio",
          "agosto", "septiembre", "octubre", "noviembre", "diciembre")
_DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

TELEFONO = {
    "es": (
        "Ya casi lo tienes. Mándame tu número de teléfono y el horario que prefieres, y te llamamos para confirmarlo.",
        "A qué número de teléfono te llamamos para confirmar tu horario?",
        "Con gusto te atendemos. Déjame tu número de teléfono y te llamamos para confirmar el horario que más te guste.",
    ),
    "en": (
        "You're almost there. Send me your phone number and the time you like, and we'll call you to confirm.",
        "One step away from a clear new view. What phone number can we call to confirm your time?",
        "We'd love to help. Leave me your phone number and we'll call you to confirm the time you like best.",
    ),
}
DIRECCION = {
    "es": "Perfecto. Solo falta la dirección completa donde haremos el servicio: calle, número y ciudad. Con eso te llamamos para confirmar.",
    "en": "Perfect. Last thing: the full address where we'll do the service (street, number and city). Then we'll call you to confirm.",
}
CIERRE = {
    "es": "Perfecto, en un momento te confirmo",
    "en": "Perfect, we have everything. We'll call you to confirm your time.",
}

# Precio alto: segunda línea del mismo mensaje. Una invitación, sin rogar.
ESPECIAL = {
    "es": "Tu vehículo es un caso especial. Si lo necesitas, el precio lo podemos negociar.",
    "en": "Your vehicle is a special case. If you need to, we can talk about the price.",
}
# Si acepta la invitación, una línea y lo atiende una persona.
CONVERSAR = {
    "es": "Claro que sí. ahora te llamo",
    "en": "Of course. Tell me the budget you have in mind and someone from our team will reply here.",
}

# Recordatorios antes de los horarios. Sale uno al azar, según lo que falte.
RECORDATORIOS = {
    "carro": {
        "es": ("¿Sigues por aquí? Con el año, la marca y el modelo te busco el precio.",
               "Te ayudo con gusto. ¿Qué carro es? Año, marca y modelo.",
               "Tu precio sale en un momento. Solo dime año, marca y modelo."),
        "en": ("Still there? With the year, make and model I'll get your price.",
               "Happy to help. Which car is it? Year, make and model.",
               "Your price takes just a moment. Tell me the year, make and model."),
    },
    "zip": {
        "es": ("Ya casi. Con tu código postal te mando el precio y los horarios.",
               "Solo me falta tu código postal para darte el precio.",
               "¿Me compartes tu código postal? Así veo qué día podemos ir."),
        "en": ("Almost there. With your ZIP code I'll send the price and times.",
               "I just need your ZIP code to give you the price.",
               "Could you share your ZIP code? Then I can see which day we can come."),
    },
}
_RECORDATORIOS_TODOS = {t for g in RECORDATORIOS.values() for v in g.values() for t in v} | {"holaa"}

_PIDE_TELEFONO = re.compile(r"n[uú]mero de tel[eé]fono|(?:your|what) phone number|your number", re.I)
_PIDE_DIRECCION = re.compile(r"direcci[oó]n completa|full address", re.I)


def es_oferta(mensaje: str | None) -> bool:
    """¿Este mensaje es el de los horarios?"""
    return bool(_SENAL.search(mensaje or ""))


def invita_a_negociar(mensaje: str | None) -> bool:
    return any(t in (mensaje or "") for t in ESPECIAL.values())


_REGATEA = re.compile(
    r"\b(car[oa]s?|car[ií]simo|(?:es|muy|est[aá]|demasiado) (?:mucho|alto|elevado)|mucho dinero|(?:lo|por|en|algo) menos|descuento|rebaj\w*|negoci\w*|conversa\w*|hablar|platicar|presupuesto|"
    r"mejor precio|m[aá]s barato|bajar\w*|[uú]ltimo precio|too much|expensive|discount|lower|cheaper|"
    r"negotiat\w*|best price|budget|talk about|deal)\b", re.I)


def quiere_negociar(texto: str | None) -> bool:
    return bool(_REGATEA.search(texto or ""))


def es_recordatorio(mensaje: str | None) -> bool:
    return (mensaje or "").strip() in _RECORDATORIOS_TODOS


def _hora(hhmm: str) -> str:
    try:
        h, m = (int(x) for x in str(hhmm).split(":")[:2])
    except ValueError:
        return str(hhmm)
    return f"{h % 12 or 12}{f':{m:02d}' if m else ''}{'am' if h < 12 else 'pm'}"


def etiqueta(slot: dict, lang: str = "es") -> str:
    """'Sábado 2 de enero, 12pm a 5pm'"""
    try:
        d = datetime.strptime(str(slot.get("date") or "")[:10], "%Y-%m-%d")
    except ValueError:
        return str(slot.get("label") or "")
    ini, fin = _hora(slot.get("startTime") or ""), _hora(slot.get("endTime") or "")
    if lang == "en":
        return f"{_DAYS[d.weekday()]}, {_MONTHS[d.month - 1]} {d.day}, {ini} to {fin}"
    return f"{_DIAS[d.weekday()]} {d.day} de {_MESES[d.month - 1]}, {ini} a {fin}"


_EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B50\u2B55\uFE0F\u200D]+")
_GRACIAS = re.compile(r"[¡\s]*(?:muchas|mil) gracias(?: por [^.!?\n]*)?[.!,]*|\bthank you (?:so|very) much[.!,]*", re.I)


def sobrio(mensaje: str | None) -> str:
    """Tono de la casa: sin emojis, sin exclamaciones y sin 'muchas gracias'."""
    t = _GRACIAS.sub("", _EMOJI.sub("", mensaje or "")).replace("¡", "")
    t = re.sub(r"!+(?=[.,?])", "", t)
    t = re.sub(r"!+", ".", t)
    return re.sub(r"[ \t]{2,}", " ", re.sub(r"[ \t]+(?=\n|$)", "", t)).strip()


def es_especial(precio) -> bool:
    try:
        return float(precio) > NEGOCIAR_DESDE
    except (TypeError, ValueError):
        return False


def _precio(precios: list[tuple[int, list[str]]], lang: str) -> str:
    linea = _linea_precio(precios, lang)
    if any(es_especial(p) for p, _ in precios):
        return f"{linea}\n{ESPECIAL['en' if lang == 'en' else 'es']}"
    return linea


def _linea_precio(precios: list[tuple[int, list[str]]], lang: str) -> str:
    incluye = "installation included" if lang == "en" else "con instalación incluida"
    if not precios:
        return ""
    if len(precios) == 1:
        return f"{precios[0][0]}$ {incluye}." if lang != "en" else f"{precios[0][0]}$, {incluye}."
    partes = [f"{p}$ ({', '.join(n)})" if n else f"{p}$" for p, n in precios]
    return f"{(' or ' if lang == 'en' else ' o ').join(partes)}, {incluye}."


def texto(precios: list[tuple[int | str, list[str]]], horarios: list[dict], zipcode: str,
          taller: bool = False, lang: str = "es", inicio: str = "") -> str:
    """Precio, título y hasta 4 horarios. Nada más."""
    primera = inicio or _precio(precios, lang)
    vistos: list[dict] = []
    for slot in horarios or []:
        clave = (slot.get("date"), slot.get("startTime"), slot.get("endTime"))
        if clave not in [(s.get("date"), s.get("startTime"), s.get("endTime")) for s in vistos]:
            vistos.append(slot)
        if len(vistos) == MAX_HORARIOS:
            break
    if not vistos:
        return f"{primera}\nEn {zipcode} no hay cupo en estas semanas.".strip()
    if lang == "en":
        titulo = f"Open times in {zipcode}, at our shop:" if taller else f"Open times in {zipcode}, we come to you:"
    else:
        titulo = (f"Horarios en taller ({zipcode}), tú traes el carro:" if taller
                  else f"Horarios en {zipcode}, vamos a tu lugar:")
    lista = "\n".join(f"{i}. {etiqueta(s, lang)}" for i, s in enumerate(vistos, 1))
    return f"{primera}\n\n{titulo}\n{lista}".strip()


def pedir_telefono(lang: str = "es") -> str:
    return random.choice(TELEFONO["en" if lang == "en" else "es"])


def pedir_direccion(lang: str = "es") -> str:
    return DIRECCION["en" if lang == "en" else "es"]


def cierre(lang: str = "es") -> str:
    return CIERRE["en" if lang == "en" else "es"]


def recordatorio(falta: str, lang: str = "es", usados: list[str] | None = None) -> str:
    opciones = RECORDATORIOS[falta]["en" if lang == "en" else "es"]
    libres = [t for t in opciones if t not in (usados or [])]
    return random.choice(libres) if libres else ""


def ya_pidio(historial: list[dict], que: str) -> bool:
    """¿Ya se le pidió 'telefono' o 'direccion' después de la oferta?"""
    patron = _PIDE_TELEFONO if que == "telefono" else _PIDE_DIRECCION
    desde = max((i for i, m in enumerate(historial) if m.get("role") != "user" and es_oferta(m.get("content"))), default=-1)
    return any(
        m.get("role") != "user" and patron.search(m.get("content") or "")
        for m in historial[max(desde, 0):]
    )
