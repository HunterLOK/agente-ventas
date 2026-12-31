"""Un solo recordatorio, y solo si de verdad ayuda.

Sale cuando se cumple todo:
  - el bot preguntó el carro o el código postal, y nadie contestó en 30 min
  - los horarios todavía no han salido
  - esa persona nunca ha recibido otro recordatorio
  - no dijo que lo piensa, que es caro o que no quiere
  - la pregunta es posterior al arranque: los chats viejos no se tocan
  - es de día en Estados Unidos
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import datetime, timedelta

from . import legacy, oferta
from .dbstore import parse_utc

log = logging.getLogger("agente.nudge")

ESPERA = timedelta(minutes=30)
LIMITE = timedelta(hours=16)  # Facebook cierra a las 24 h del último mensaje del cliente
_CHECK_SECONDS = 120
_arranque = datetime.utcnow()
_started = False
_NO_INSISTIR = re.compile(
    r"\b(no\s+gracias|gracias|thanks?|thank you|luego|despu[eé]s|ma[nñ]ana|pienso|pensar\w*|aviso|avisar\w*|caro|"
    r"mucho|otro lugar|ya no|no quiero|no me interesa|no puedo|later|expensive|not interested|stop|molest\w*|d[eé]jame)\b",
    re.I,
)


def _de_dia(now: datetime) -> bool:
    """De 8am en California a 8pm en Nueva York."""
    return now.hour >= 16 or now.hour < 1


def _due(psid: str, history: list, lead: dict, now: datetime) -> bool:
    if not legacy.is_real_messenger_psid(psid) or legacy.is_bot_muted(lead) or not _de_dia(now):
        return False
    if not history or legacy._hours_shown(lead) or any(oferta.es_oferta(m.get("content")) for m in history):
        return False
    if any(m.get("role") != "user" and oferta.es_recordatorio(m.get("content")) for m in history):
        return False
    ultimo = history[-1]
    if ultimo.get("role") != "assistant" or "?" not in (ultimo.get("content") or "") and not legacy._ask_step(ultimo.get("content") or ""):
        return False
    asked = parse_utc(ultimo.get("at"))
    if not asked or asked < _arranque or not ESPERA <= now - asked <= LIMITE:
        return False
    dicho = next((m.get("content") or "" for m in reversed(history) if m.get("role") == "user"), "")
    return bool(dicho) and not _NO_INSISTIR.search(dicho) and not legacy._client_wants_out(dicho)


def _texto(psid: str, lead: dict) -> str:
    if not legacy._has_vehicle(lead):
        falta = "carro"
    elif not legacy._lead_zip(lead):
        falta = "zip"
    else:
        return ""
    return oferta.recordatorio(falta, legacy._client_lang(lead, "", psid=psid))


def send_due_nudges(now: datetime | None = None) -> int:
    now = now or datetime.utcnow()
    with legacy.db() as c:
        psids = [row["psid"] for row in c.execute(
            "SELECT psid FROM leads WHERE updated_at >= ?", ((now - timedelta(days=2)).isoformat(),)
        )]
    sent = 0
    for psid in psids:
        lead = legacy.get_lead(psid) or {}
        try:
            hist = json.loads(lead.get("history") or "[]")
        except ValueError:
            continue
        if not _due(psid, hist, lead, now) or legacy.outside_window(psid):
            continue
        texto = _texto(psid, lead)
        if texto and legacy.send_msg(psid, texto):
            legacy.append_hist(psid, "assistant", texto)
            sent += 1
            log.info("recordatorio psid=%s", psid)
    return sent


def _loop() -> None:
    while True:
        try:
            send_due_nudges()
        except Exception:
            log.exception("nudge")
        time.sleep(_CHECK_SECONDS)


def start_vehicle_nudges() -> None:
    global _started
    if _started:
        return
    _started = True
    threading.Thread(target=_loop, name="vehicle-nudge", daemon=True).start()
