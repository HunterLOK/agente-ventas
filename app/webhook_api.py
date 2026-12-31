from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Lock

from fastapi import APIRouter, BackgroundTasks, Query, Request, Response

from .db import append_history, get_lead, upsert_lead
from .dbstore import HIST_LOCK
from .flow import (
    answer_after_schedule,
    ensure_reply,
    hora_offer,
    is_hora_command,
    muted_year_offer,
    muted_zip_offer,
    schedule_already_out,
)
from .messenger import iter_messenger_events, parse_event_message, send_message, send_typing, user_name, verify_signature
from .zip_watch import hydrate_lead_from_thread, offer_zip_from_inbox
from . import cierre, legacy, oferta

log = logging.getLogger("agente.webhook")
router = APIRouter()
_executor = ThreadPoolExecutor(max_workers=4)
_pending: dict[str, dict] = {}
_seq: dict[str, int] = defaultdict(int)
_lock = Lock()
DEBOUNCE = 4.0
# Echo de la app lleva este id. Un mensaje de la página sin este id lo escribió una persona.
_OUR_APP_ID = os.getenv("META_APP_ID", "2307182960053761")


@router.get("/webhook")
def verify(
    hub_mode: str = Query(None, alias="hub.mode"),
    hub_challenge: str = Query(None, alias="hub.challenge"),
    hub_verify_token: str = Query(None, alias="hub.verify_token"),
):
    if hub_mode == "subscribe" and hub_verify_token == os.getenv("VERIFY_TOKEN"):
        return Response(content=hub_challenge, media_type="text/plain")
    return Response(status_code=403)


def _claim_mid(mid: str) -> bool:
    """True si este message id es nuevo. Facebook reintenta el mismo mid cuando
    el webhook respondió 403; sin esto el cliente recibiría la misma respuesta
    decenas de veces."""
    mid = (mid or "").strip()
    if not mid:
        return True
    now = datetime.utcnow()
    with legacy.db() as c:
        c.execute(
            """CREATE TABLE IF NOT EXISTS webhook_seen (
                mid TEXT PRIMARY KEY,
                seen_at TEXT
            )"""
        )
        cur = c.execute(
            "INSERT OR IGNORE INTO webhook_seen (mid, seen_at) VALUES (?, ?)",
            (mid, now.isoformat(timespec="seconds")),
        )
        c.execute(
            "DELETE FROM webhook_seen WHERE seen_at < ?",
            ((now - timedelta(days=2)).isoformat(timespec="seconds"),),
        )
        return cur.rowcount == 1


def _ya_tiene_precio(psid: str) -> bool:
    """Los horarios ya salieron. Ahí sí el dueño puede seguir el chat solo."""
    lead = get_lead(psid) or {}
    if legacy._hours_shown(lead):
        return True
    for item in legacy.history(psid):
        if (item.get("role") or "") in ("assistant", "agent") and oferta.es_oferta(item.get("content") or ""):
            return True
    return False


def _debe_callarse(psid: str) -> bool:
    """Cierre de verdad. Un 'hola' del dueño no entra aquí."""
    lead = get_lead(psid) or {}
    if (lead.get("work_order") or "").strip():
        return True
    err = str(lead.get("slots_error") or "")
    if err.startswith(("repetido", "telefono_y_vin", "slot_con_telefono", "hard_rule", "hora_dueno", "horario_enviado")):
        return True
    return err == "vidrio_trasero"


def _is_page_auto(text: str) -> bool:
    """Saludo o aviso de la página. No lo escribió el dueño en la bandeja."""
    folded = (text or "").strip().lower()
    if not folded:
        return False
    for src, dst in (("á", "a"), ("é", "e"), ("í", "i"), ("ó", "o"), ("ú", "u"), ("ñ", "n")):
        folded = folded.replace(src, dst)
    needles = (
        "queriamos saber si tienes alguna pregunta",
        "como podemos ayudarte",
        "respondio un anuncio",
        "responded to an ad",
    )
    return any(n in folded for n in needles)


def _fold_msg(text: str) -> str:
    folded = (text or "").strip().lower()
    for src, dst in (("á", "a"), ("é", "e"), ("í", "i"), ("ó", "o"), ("ú", "u"), ("ü", "u"), ("ñ", "n")):
        folded = folded.replace(src, dst)
    folded = folded.replace("'", "")
    folded = re.sub(r"[^a-z0-9]+", " ", folded)
    return re.sub(r"\s+", " ", folded).strip()


# Si esta frase sale desde la bandeja, es el guion del carro, no una toma del dueño.
_SCRIPTED_VEHICLE = {
    "que ano marca y modelo es tu vehiculo",
    "whats the year make and model of your vehicle",
    "que marca modelo y ano es tu vehiculo",
    "claro te ayudo por aqui que marca modelo y ano es tu vehiculo",
    "sure ill help you right here whats the make model and year",
    "dime la marca modelo y ano de tu vehiculo y te saco el precio",
    "tell me the make model and year and ill get you the price",
    "perfecto cual es la marca modelo y ano de tu carro",
    "perfect whats the make model and year of your car",
}


def _is_scripted_vehicle_ask(text: str) -> bool:
    return _fold_msg(text) in _SCRIPTED_VEHICLE


def _standby_customer(psid: str, text: str) -> None:
    """La bandeja tiene el chat. Si ya salieron los horarios, solo un teléfono confirma."""
    text = (text or "").strip()
    try:
        if text:
            append_history(psid, "user", text)
            found = legacy.extract_vehicle_from_text(text) or {}
            zipcode = (legacy._extract_zip(text) or "").strip()
            if found.get("year") and found.get("make") and found.get("model") and re.fullmatch(r"\d{5}", zipcode):
                legacy.claim_thread(psid)
        if answer_after_schedule(psid, text):
            if schedule_already_out(psid):
                upsert_lead(psid, bot_muted="1", stage="agente", slots_error="horario_enviado")
            return
        offer_zip_from_inbox(psid)
    except Exception:
        log.exception("standby %s", psid)


def _drop_unsent(psid: str, reply: str) -> None:
    """Si Facebook rechazó el envío, esa pregunta no cuenta como hecha."""
    with HIST_LOCK:
        _drop_last_reply(psid, reply)


def _drop_last_reply(psid: str, reply: str) -> None:
    h = legacy.history(psid)
    if not h:
        return
    last = h[-1]
    if last.get("role") == "assistant" and (last.get("content") or "").strip() == (reply or "").strip():
        h.pop()
        fields = {"history": json.dumps(h, ensure_ascii=False)}
        if oferta.es_oferta(reply or ""):
            fields["bot_muted"] = "0"
            fields["stage"] = "calificando"
            fields["slots_error"] = ""
        upsert_lead(psid, **fields)


def _handle(psid: str, text: str, images: list[str]) -> None:
    try:
        # Si escribe, Facebook vuelve a aceptar un envío. Se intenta una vez.
        legacy.clear_outside_window(psid)
        lead0 = get_lead(psid)
        if str((lead0 or {}).get("slots_error") or "") == "no_disponible":
            upsert_lead(psid, slots_error="", bot_muted="0")
            lead0 = get_lead(psid)
        if schedule_already_out(psid) or (legacy.is_bot_muted(lead0) and _debe_callarse(psid)):
            log.info("IN cerrado %s | %s", psid, (text or "")[:80])
            note = (text or "").strip() or ("[foto]" if images else "")
            if note:
                append_history(psid, "user", note)
            if schedule_already_out(psid):
                answer_after_schedule(psid, note)
                upsert_lead(psid, bot_muted="1", stage="agente", slots_error="horario_enviado")
            return
        if legacy.is_bot_muted(lead0):
            stage = "eligiendo" if _ya_tiene_precio(psid) else "nuevo"
            err = str(lead0.get("slots_error") or "")
            fields = {"bot_muted": "0", "stage": stage}
            if err in ("humano_escribio", ""):
                fields["slots_error"] = ""
            upsert_lead(psid, **fields)
            log.info("el bot sigue psid=%s", psid)
        log.info("IN  %s | %s", psid, text or f"[{len(images)} img]")
        if text and cierre.conversar_sin_horarios(psid, text, anotar=True):
            return
        if not schedule_already_out(psid):
            hydrate_lead_from_thread(psid)
            ready = get_lead(psid) or {}
            if (
                legacy._has_vehicle(ready)
                and legacy._lead_zip(ready)
                and not legacy._hours_shown(ready)
                and offer_zip_from_inbox(psid)
            ):
                log.info("cotizado desde el hilo psid=%s", psid)
                return
            if legacy.outside_window(psid):
                log.info("sin entrega psid=%s", psid)
                return
        send_typing(psid, True)
        if not get_lead(psid).get("name"):
            n = user_name(psid)
            if n:
                upsert_lead(psid, name=n)
        reply = ensure_reply(psid, text, images)
        send_typing(psid, False)
        if reply and legacy.outgoing_is_repeat(psid, reply):
            _drop_unsent(psid, reply)
            legacy._mute_for_human(psid, reason="repetido")
            log.info("repetido, apagado psid=%s", psid)
            return
        if reply and str(reply).strip():
            if send_message(psid, reply):
                log.info("OUT %s | %s", psid, str(reply)[:180].replace("\n", " / "))
                cierre.tras_oferta(psid, reply)
            else:
                _drop_unsent(psid, reply)
                log.info("OUT fail %s | Facebook no acepto el envio", psid)
        else:
            log.info("OUT %s | (silencio)", psid)
    except Exception:
        send_typing(psid, False)
        log.exception("handle")
        try:
            if not legacy.is_bot_muted(get_lead(psid)):
                msg = legacy.handoff_to_human(psid, reason="handle_exception")
                send_message(psid, msg)
        except Exception:
            pass


async def _flush(psid: str, seq: int) -> None:
    await asyncio.sleep(DEBOUNCE)
    with _lock:
        if _seq[psid] != seq:
            return
        bucket = _pending.pop(psid, None)
    if not bucket:
        return
    texts = [t for t in bucket.get("texts", []) if t]
    images = bucket.get("images", [])
    combined = " | ".join(texts) if len(texts) > 1 else (texts[0] if texts else "")
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(_executor, _handle, psid, combined, images)


@router.post("/webhook")
async def incoming(request: Request, background_tasks: BackgroundTasks):
    body = await request.body()
    if not verify_signature(body, request.headers.get("x-hub-signature-256"), os.getenv("APP_SECRET")):
        log.warning("webhook firma invalida")
        return Response(status_code=403)
    try:
        data = json.loads(body.decode() or "{}")
    except Exception:
        log.warning("webhook body no JSON")
        return {"status": "ok"}

    page_id = os.getenv("PAGE_ID", "1242553488939622")
    n_msg = 0
    for event in iter_messenger_events(data):
        n_msg += 1
        message = event.get("message") or {}
        sender = (event.get("sender") or {}).get("id")
        if message.get("is_echo"):
            customer = str((event.get("recipient") or {}).get("id") or "")
            app_id = str(message.get("app_id") or "")
            text = (message.get("text") or "").strip()
            # Solo un mensaje tuyo (otra app, no este bot) calla a ESA persona.
            if customer and customer != str(page_id) and app_id and app_id != _OUR_APP_ID:
                if _is_page_auto(text):
                    log.info("eco de la pagina, no calla psid=%s", customer)
                    continue
                if _is_scripted_vehicle_ask(text):
                    # La app no pudo enviarla (Facebook cierra la ventana en
                    # algunos icebreakers). Pegarla en la bandeja sigue el flujo.
                    log.info("eco del guion, flujo sigue psid=%s", customer)
                    hist = legacy.history(customer)
                    last = hist[-1] if hist else {}
                    if text and not (
                        last.get("role") == "assistant" and (last.get("content") or "").strip() == text
                    ):
                        append_history(customer, "assistant", text)
                    with _lock:
                        _pending.pop(customer, None)
                        _seq[customer] += 1
                    continue
                if is_hora_command(text):
                    mid = str(message.get("mid") or "")
                    if mid and not _claim_mid(mid):
                        continue
                    append_history(customer, "agent", text)
                    with _lock:
                        _pending.pop(customer, None)
                        _seq[customer] += 1
                    if not legacy.is_bot_muted(get_lead(customer)):
                        legacy._mute_for_human(customer, reason="hora_dueno")
                    try:
                        reply = hora_offer(customer)
                    except Exception:
                        log.exception("hora")
                        reply = ""
                    upsert_lead(customer, bot_muted="1", stage="agente", slots_error="hora_dueno")
                    if reply and str(reply).strip():
                        if send_message(customer, reply):
                            append_history(customer, "assistant", reply)
                            log.info("OUT hora %s | %s", customer, str(reply)[:180].replace("\n", " / "))
                        else:
                            log.info("OUT hora fail %s", customer)
                    else:
                        log.info("hora sin envio psid=%s", customer)
                    continue
                if text:
                    append_history(customer, "agent", text)
                if _debe_callarse(customer):
                    with _lock:
                        _pending.pop(customer, None)
                        _seq[customer] += 1
                    if not legacy.is_bot_muted(get_lead(customer)):
                        legacy._mute_for_human(customer, reason="humano_escribio")
                        log.info("humano escribio, bot callado psid=%s", customer)
                    continue
                log.info("dueno escribio, el bot sigue psid=%s", customer)
            continue
        if event.get("pass_thread_control") or event.get("take_thread_control"):
            who = str((event.get("sender") or {}).get("id") or "")
            if not who or who == str(page_id):
                who = str((event.get("recipient") or {}).get("id") or "")
            if who and who != str(page_id):
                log.info("handover psid=%s", who)
                background_tasks.add_task(offer_zip_from_inbox, who)
            continue
        if event.get("delivery") or event.get("read") or event.get("reaction"):
            continue
        if not message and not event.get("postback"):
            continue
        psid, text, images = parse_event_message(event)
        if not text and not images:
            continue
        if str(sender) == str(page_id):
            continue
        mid = str(message.get("mid") or "")
        if mid and not _claim_mid(mid):
            log.info("webhook mid ya visto, no se repite")
            continue
        with _lock:
            bucket = _pending.get(psid) or {"texts": [], "images": []}
            if text:
                bucket["texts"].append(text)
            bucket["images"].extend(images)
            _pending[psid] = bucket
            _seq[psid] += 1
            seq = _seq[psid]
        background_tasks.add_task(_flush, psid, seq)

    # La IA de Meta tiene el chat: el código llega por standby, no por messaging.
    for entry in data.get("entry") or []:
        for event in entry.get("standby") or []:
            message = event.get("message") or {}
            if message.get("is_echo"):
                continue
            sender = str((event.get("sender") or {}).get("id") or "")
            if not sender or sender == str(page_id):
                continue
            text = (message.get("text") or "").strip()
            if not text and not message.get("attachments"):
                continue
            mid = str(message.get("mid") or "")
            if mid and not _claim_mid(mid):
                continue
            log.info("standby psid=%s", sender)
            background_tasks.add_task(_standby_customer, sender, text)

    if n_msg == 0:
        log.info("webhook sin messaging: keys=%s", list(data.keys()))
    return {"status": "ok"}
