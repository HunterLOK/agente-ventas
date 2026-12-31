"""Después de los horarios: teléfono, dirección y silencio.

Cada dato se pide una sola vez. Si el cliente no lo da o habla de otra cosa,
el bot guarda lo que sirva y no contesta. Nadie insiste.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime

from . import legacy, oferta
from .db import append_history, get_lead, note, upsert_lead
from .slot_choice import es_afirmacion
from .zip_norm import strip_vin_text

log = logging.getLogger("agente.cierre")
_TELEFONO = re.compile(r"(?<!\d)(?:\+?1[\s.\-]*)?\(?\d{3}\)?[\s.\-]*\d{3}[\s.\-]*\d{4}(?!\d)")


def _mandar(psid: str, mensaje: str) -> bool:
    legacy.claim_thread(psid)
    if not legacy.send_msg(psid, mensaje):
        log.info("cierre no salio psid=%s", psid)
        return False
    append_history(psid, "assistant", mensaje)
    return True


def _oferta_enviada(psid: str) -> str:
    return next((m["content"] for m in reversed(legacy.history(psid))
                 if m.get("role") != "user" and oferta.es_oferta(m.get("content"))), "")


def _idioma(psid: str, lead: dict) -> str:
    """El mismo de la oferta: una dirección suelta no dice en qué idioma habla."""
    enviada = _oferta_enviada(psid)
    if enviada:
        return "en" if "open times" in enviada.lower() else "es"
    return legacy._client_lang(lead, "", psid=psid)


def _en_taller(lead: dict) -> bool:
    return str(lead.get("service_mode") or "").lower() == "sucursal"


def tras_oferta(psid: str, enviado: str) -> None:
    """La oferta acaba de salir. Se pide el teléfono, aparte. Si ya está, la dirección."""
    if not oferta.es_oferta(enviado):
        return
    lead = get_lead(psid) or {}
    if legacy._has_client_phone(lead):
        _pedir_direccion(psid, lead)
    elif not oferta.ya_pidio(legacy.history(psid), "telefono"):
        _mandar(psid, oferta.pedir_telefono(_idioma(psid, lead)))


def _pedir_direccion(psid: str, lead: dict) -> None:
    historial = legacy.history(psid)
    if _en_taller(lead) or (lead.get("address") or "").strip():
        if not any((m.get("content") or "").strip() in oferta.CIERRE.values() for m in historial):
            _mandar(psid, oferta.cierre(_idioma(psid, lead)))
        _anotar(psid)
        legacy.release_to_inbox(psid)
    elif not oferta.ya_pidio(historial, "direccion"):
        _mandar(psid, oferta.pedir_direccion(_idioma(psid, lead)))


def _direccion(texto: str, pedida: bool) -> str:
    """La dirección que escribió, o vacío. Si ya se pidió, se acepta sin 'street'."""
    limpio = re.sub(r"\s+", " ", texto.replace(" | ", ", ")).strip()
    if legacy._looks_like_vin(limpio):
        return ""
    if legacy._looks_like_address(limpio):
        return limpio[:200]
    if pedida and re.search(r"(?<!\d)\d{1,6}\s+(?:[nsew]\.?\s+)?[a-záéíóúñ]{3,}", limpio, re.I):
        if not re.search(r"\b(?:am|pm|a las|de la|d[ií]as?|horas?|minutos?|d[oó]lares?|enero|febrero|marzo|abril|mayo|"
                         r"junio|julio|agosto|septiembre|octubre|noviembre|diciembre)\b", limpio, re.I):
            return limpio[:200]
    return ""


def responder(psid: str, texto: str) -> None:
    """Mensaje del cliente con los horarios ya enviados."""
    texto = (texto or "").strip()
    if not texto:
        return
    lead = get_lead(psid) or {}
    pedida = oferta.ya_pidio(legacy.history(psid), "direccion")
    hallado = _TELEFONO.search(strip_vin_text(texto))
    telefono = re.sub(r"\D", "", hallado.group(0))[-10:] if hallado else (legacy._extract_phone(texto) or "")
    resto = _TELEFONO.sub(" ", texto).strip(" ,|") if hallado else ("" if telefono else texto)
    direccion = _direccion(resto, pedida)

    if direccion:
        upsert_lead(psid, address=direccion)
    else:
        # "1" o "el sábado": se guarda para quien confirma. Un "ok" no elige nada.
        try:
            opciones = json.loads(lead.get("slots_json") or "[]")
        except ValueError:
            opciones = []
        elige = opciones and resto and not es_afirmacion(resto)
        hit = legacy.interpret_slot_request(resto, opciones, lead) if elige else {}
        if hit.get("status") == "matched" and hit.get("slot"):
            legacy._save_slot_choice(psid, hit["slot"])
    if telefono:
        upsert_lead(psid, phone=telefono, client_phone=telefono)
        _pedir_direccion(psid, get_lead(psid) or {})
    elif not direccion and oferta.quiere_negociar(texto) and oferta.invita_a_negociar(_oferta_enviada(psid)):
        _conversar(psid, lead, texto)
    elif direccion and legacy._has_client_phone(lead):
        # Llegó lo último. Silencio.
        _anotar(psid)
        legacy.release_to_inbox(psid)


def _conversar(psid: str, lead: dict, texto: str) -> None:
    """Se le invitó a conversar el precio y aceptó. Una línea, una vez, y sigue una persona."""
    if any((m.get("content") or "").strip() in oferta.CONVERSAR.values() for m in legacy.history(psid)):
        return
    if _mandar(psid, oferta.CONVERSAR[_idioma(psid, lead)]):
        note("")
        note(f"QUIERE CONVERSAR EL PRECIO  {datetime.now().strftime('%Y-%m-%d %H:%M')}")
        note(f"Cliente   : {lead.get('name') or '-'} | psid {psid}")
        note(f"Dijo      : {texto[:200]}")
    legacy.release_to_inbox(psid)


def conversar_sin_horarios(psid: str, texto: str, anotar: bool = False) -> bool:
    """Precio alto enviado sin cupo: si quiere conversarlo, vale la misma invitación."""
    invitado = any(m.get("role") != "user" and oferta.invita_a_negociar(m.get("content")) for m in legacy.history(psid))
    if not (invitado and oferta.quiere_negociar(texto)) or legacy._extract_zip(texto):
        return False
    if anotar:
        append_history(psid, "user", texto)
    _conversar(psid, get_lead(psid) or {}, texto)
    return True


def _anotar(psid: str) -> None:
    """Ficha para quien llama, en data/citas.txt."""
    lead = get_lead(psid) or {}
    dato = lambda k: str(lead.get(k) or "").strip() or "-"  # noqa: E731
    note("")
    note(f"LISTO PARA LLAMAR  {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    note(f"Cliente   : {dato('name')} | {dato('client_phone')}")
    note(f"Dirección : {'lleva el carro al taller' if _en_taller(lead) else dato('address')}")
    note(f"Carro     : {dato('year')} {dato('make')} {dato('model')} | {dato('zip')}")
    precios = re.findall(r"\d+\$", _oferta_enviada(psid))
    note(f"Precio    : {' o '.join(precios) or 'sin precio'}")
    note(f"Horario   : {dato('slot_date')} {dato('slot_time')}" if lead.get("slot_id") else "Horario   : preguntar cuál prefiere")
