"""
Preguntas frecuentes que hoy caen en 'chat' generico.

Mirando las conversaciones reales de los 22 leads que nunca dieron el auto, el
patron se repite: el cliente pregunta algo legitimo ("¿donde estan ubicados?",
"¿que garantia tienen?", "¿no vienen a domicilio?", "dame tu telefono") y el bot
contesta "Claro, ¿que carro tienes? Año, marca y modelo." — la misma frase,
palabra por palabra, hasta que el cliente se va.

Un vendedor humano responde la pregunta Y reencauza. Aca solo se DETECTA la
intencion; la redaccion vive en legacy para poder reusar idioma, precio y el
reencauce segun lo que falte (auto -> zip -> horarios).
"""
from __future__ import annotations

import re
import unicodedata


def _norm(text: str | None) -> str:
    s = unicodedata.normalize("NFKD", str(text or ""))
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    return re.sub(r"\s+", " ", s).strip()


# El orden importa: la primera que matchea gana.
_INTENCIONES: list[tuple[str, str]] = [
    # ¿donde estan? / ¿llegan a mi ciudad? — la mas frecuente
    ("ubicacion",
     r"\b(donde\s+(estan|queda|quedan|esta|se\s+encuentran|los\s+ubico)|"
     r"en\s*q(ue)?\s+(ciudad|cuidad|localidad)|"
     r"(que|q)\s+(ciudad|cuidad)\s+(es|estan|quedan|es\s+eso)|"
     r"en\s+[qk]\s*estado|en\s+que\s+estado|estado\s+estan|"
     r"vivo\s+e[n.]?\s+\w+|"
     r"cual\s+es\s+(su|la)\s+(direccion|ubicacion)|"
     r"(estan|estas|esta|hay|tienen|llegan|van|vienen|cubren|dan\s+servicio)\s+"
     r"(aqui|alli|alla|por|en|hasta|hacia|cerca)\b|"
     r"tienen\s+(local|taller|tienda|sucursal)|"
     r"where\s+(are|r)\s+(you|u)\b|your\s+(location|address)|"
     r"what\s+state\b|"
     r"do\s+you\s+(come|serve|cover)\b)"),

    # ¿van a domicilio? / ¿tengo que llevarlo?
    ("domicilio",
     r"\b(a\s+domicilio|van\s+a\s+la\s+casa|vienen\s+a\s+(mi\s+)?(casa|domicilio|trabajo)|"
     r"tengo\s+que\s+(ir|llevar|llevarlo)|hay\s+que\s+llevar|"
     r"lo\s+llevo|se\s+lo\s+llevo|mobile\s+service|do\s+you\s+come\s+to\s+me)\b"),

    # cuanto tarda el trabajo
    ("duracion",
     r"\b(cuanto\s+(tarda|dura|se\s+tarda|demora|tiempo\s+(toma|lleva|tarda))|"
     r"en\s+cuanto\s+tiempo|how\s+long\s+(does|it|will))\b"),

    # ¿lo cubre el seguro?
    ("seguro",
     r"\b(seguro|aseguranza|insurance|deducible|deductible|claim)\b"),

    # ¿lo pueden reparar en vez de cambiar?
    ("reparar",
     r"\b(reparar|reparacion|se\s+puede\s+arreglar|arreglar\s+(el\s+)?(chip|griet\w*|rajadur\w*)|"
     r"chip|rajadur\w*|griet\w*|fisur\w*|repair\s+(it|the\s+chip)|"
     r"solo\s+(un|una)\s+(chip|rajadura|grieta))\b"),

    # dame tu telefono / tunumero / whatsapp — no se suelta el numero del negocio
    ("telefono",
     r"\b(tu\s*(numero|telefono)|tunumero|su\s*(numero|telefono)|numero\s+de\s+(telefono|contacto)|"
     r"me\s+(pasas|das)\s+(un|el|tu)\s+(numero|telefono)|"
     r"puedo\s+llamar|los\s+puedo\s+llamar|hay\s+alguien\s+que\s+(me\s+)?llame|"
     r"quiero\s+hablar\s+con|whats?\s*app|phone\s+number|call\s+(you|me))\b|"
     r"^(damelo|dame\s*lo)[.! ]*$"),

    # ¿es original? ¿que marca de vidrio?
    ("calidad",
     r"\b(original|oem|calidad|que\s+marca\s+de\s+(vidrio|cristal)|"
     r"es\s+nuevo|usado|generico)\b"),

    # ¿que necesitan de mi?
    ("requisitos",
     r"\b(que\s+(necesitan|necesito|se\s+necesita|hace\s+falta|piden)|"
     r"what\s+do\s+you\s+need)\b"),
]

_COMPILADAS = [(k, re.compile(p)) for k, p in _INTENCIONES]


def detectar(text: str | None) -> str | None:
    """Devuelve la clave de intencion o None."""
    t = _norm(text)
    if not t:
        return None
    for clave, rx in _COMPILADAS:
        if rx.search(t):
            return clave
    return None
