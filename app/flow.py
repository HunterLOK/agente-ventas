from __future__ import annotations

import json
import re
from datetime import datetime

from . import cierre
from . import legacy, oferta
from . import llm
from . import rules
from .db import append_history, get_lead, note, upsert_lead
from .nlu import (
    analyze_client_message,
    client_accepts_taller_manana,
    detect_service_pref,
    interpret_slot_request,
    parse_when_intent,
)
from .safelite_client import safelite_same_windshield, safelite_shop_slots, safelite_zip


def _chatter_while_waiting_vin(text: str, analysis: dict) -> bool:
    """Ya se pidió el VIN. Un 'al ratito' o un ok no es otra pregunta."""
    if analysis.get("is_price") or analysis.get("is_payment") or analysis.get("is_opt_out"):
        return False
    if analysis.get("is_vehicle") or analysis.get("is_schedule") or analysis.get("is_address"):
        return False
    if analysis.get("is_refuse_address"):
        return False
    if legacy._faq_extra_detectar(text or ""):
        return False
    if legacy._is_non_windshield_glass(text or ""):
        return False
    return True


def _slot_request_explicit(text: str, analysis: dict) -> bool:
    if analysis.get("is_schedule"):
        return True
    if parse_when_intent(text or "").get("has_when"):
        return True
    return bool(re.search(r"(?i)\b(horario|horarios|que dia|qu[eé] d[ií]a|disponib|today|tomorrow|hoy|mañana|manana|asap)\b", text or ""))


def _load_slot_cache(lead: dict) -> list[dict]:
    return rules.cached_slots(lead)


def _should_refresh_slot_cache(lead: dict, user_text: str, analysis: dict) -> bool:
    if not _load_slot_cache(lead):
        return True
    if rules.schedule_question_after_stale_cache(lead, user_text, analysis):
        return True
    return False


_LIVE_CHAT_RE = re.compile(
    r"(hay alguien.*(chate|chat|hablar|escribir)|"
    r"con quien pueda chate|"
    r"puedo chatear|"
    r"alguien (ahi|por ahi|en linea)|"
    r"is there anyone|can i chat with|anyone i can (chat|talk))"
)


def _assistant_replied(psid: str) -> bool:
    return any((item.get("role") or "") == "assistant" for item in legacy.history(psid))


def _is_brand_new(psid: str, lead: dict) -> bool:
    """Chat nuevo: el bot todavía no le ha contestado y no hay horarios."""
    if legacy.is_bot_muted(lead) or lead.get("work_order"):
        return False
    if legacy._hours_shown(lead):
        return False
    return not _assistant_replied(psid)


def _is_live_chat_opener(text: str) -> bool:
    """Quiere seguir por el chat. Se pide el carro y no se pasa a un humano."""
    return bool(_LIVE_CHAT_RE.search(legacy._norm_es(text or "")))


_FLOW_OPENER_RE = re.compile(
    r"informacion del negocio|sobre el anuncio|"
    r"more information about (?:the |your )?(?:business|ad)|"
    r"more info about (?:the |your )?(?:business|ad)"
)


def _is_flow_opener(text: str) -> bool:
    """Hola, o el botón de más información. Persona nueva: entra al flujo."""
    low = legacy._norm_es(text or "")
    low = re.sub(r"[¿?¡!.,]", " ", low)
    low = re.sub(r"\s+", " ", low).strip()
    if re.fullmatch(
        r"(hola+|hey+|hi+|hello|buenas(?: dias| tardes| noches)?|buenos dias|que tal|saludos)",
        low,
    ):
        return True
    return bool(_FLOW_OPENER_RE.search(low))


def _emit_capture(psid: str, lead: dict, user_text: str) -> str:
    """Manda el unico paso que toca. Si ya salio, no dice otra frase."""
    ask = legacy.next_capture(lead, user_text)
    reply = rules.scrub_client_reply(ask, lead) if (ask or "").strip() else ""
    append_history(psid, "user", user_text or "[foto]")
    if (reply or "").strip():
        append_history(psid, "assistant", reply)
    return reply or ""


def _textos_cliente(psid: str, user_text: str) -> str:
    """Este mensaje y los anteriores del cliente. La ciudad a veces va en otro globo."""
    parts = [(user_text or "").strip()]
    for item in legacy.history(psid):
        if (item.get("role") or "") != "user":
            continue
        content = (item.get("content") or "").strip()
        if content and content not in parts:
            parts.append(content)
    return "\n".join(p for p in parts if p)


_NO_FRENTE_RE = re.compile(
    r"\b(traser\w*|atr[aá]s|detr[aá]s|medall[oó]n|lateral|ventanilla|de lado|"
    r"techo|sunroof|panor[aá]m\w*|moonroof|rear|back glass|side window)\b",
    re.I,
)
_SI_FRENTE_RE = re.compile(r"\b(frente|delantero|front)\b", re.I)


def _vidrio_no_frente(text: str) -> bool:
    """Atrás, techo o lateral. 'Parabrisas de atrás' tampoco es el de enfrente."""
    if _SI_FRENTE_RE.search(text or ""):
        return False
    return bool(_NO_FRENTE_RE.search(text or ""))


def _rechazo_vidrio(psid: str, user_text: str) -> str:
    """No se cotiza como parabrisas. Se avisa una vez y se calla."""
    lead = get_lead(psid) or {}
    lang = legacy._client_lang(lead, user_text, psid=psid)
    reply = legacy._t(
        lang,
        "Eso no es parabrisas de frente — te lo ve un agente en un momento y te cotiza bien.",
        "That's not a front windshield — an agent will check and quote you properly in a moment.",
    )
    reply = rules.scrub_client_reply(reply, lead)
    append_history(psid, "user", user_text or "[foto]")
    append_history(psid, "assistant", reply)
    legacy._mute_for_human(psid, reason="vidrio_trasero")
    return reply


def _hard_handoff_reply(lead: dict, text: str) -> str | None:
    low = legacy._norm_es(text or "")
    lang = legacy._client_lang(lead, text, psid=lead.get("psid"))

    # APRENDIZAJE #2 — techo/sunroof/panorámico no es parabrisas.
    if re.search(r"\b(techo|sunroof|panoram|panor[aá]mico|moonroof)\b", low):
        return legacy._t(
            lang,
            "Eso no es parabrisas de frente. Te atiende un agente en un momento para cotizarlo bien.",
            "That isn't a front windshield. An agent will jump in shortly to quote it correctly.",
        )

    # trasero multipieza o atrás de cabina se escala.
    if (
        re.search(r"\b(traser|rear|back|atras de la cabina|behind the cab|sliding rear)\b", low)
        and re.search(r"\b(3 piezas|tres piezas|3 piece|three piece|sliding|ventana)\b", low)
    ):
        return legacy._t(
            lang,
            "Ese vidrio trasero se lo paso a un agente para revisarlo bien y seguir contigo.",
            "That rear glass needs an agent to review it properly and continue with you.",
        )
    return None


def _write_slot_preference_block(lead: dict) -> None:
    note("")
    note("=" * 50)
    note(f"PREFERENCIA CLIENTE (cierre manual)  {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    note(f"Cliente : {lead.get('name') or '-'} | psid {lead.get('psid') or '-'}")
    note(f"Tel     : {lead.get('client_phone') or lead.get('phone') or '-'}")
    note(f"Auto    : {(lead.get('year') or '').strip()} {(lead.get('make') or '').strip()} {(lead.get('model') or '').strip()}".strip())
    note(f"ZIP     : {lead.get('zip') or '-'}")
    note(f"Modo    : {(lead.get('service_mode') or 'domicilio').upper()}")
    note(f"Pref    : {lead.get('slot_date') or '-'}  {lead.get('slot_time') or '-'}")
    note(f"Slot ID : {lead.get('slot_id') or '-'}")
    note("Notas   : falta telefono y direccion")
    note("=" * 50)


def _mute_after_slots(psid: str, mode: str, options: list[dict]) -> None:
    """Horarios enviados. El bot se apaga para esta persona. Abajo solo quedó el teléfono."""
    upsert_lead(psid, bot_muted="1", stage="agente", slots_error="horario_enviado")
    lead = get_lead(psid)
    note("")
    note("=" * 50)
    note(f"HORARIOS ENVIADOS  {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    note(f"Cliente : {lead.get('name') or '-'} | psid {psid}")
    note(f"Tel     : {lead.get('client_phone') or lead.get('phone') or '-'}")
    note(f"Auto    : {(lead.get('year') or '').strip()} {(lead.get('make') or '').strip()} {(lead.get('model') or '').strip()}".strip())
    note(f"ZIP     : {lead.get('zip') or '-'}")
    note(f"Modo    : {(mode or 'domicilio').upper()}")
    note(f"Opciones: {len(options)}")
    note("Notas   : sigue telefono y direccion, una vez cada uno.")
    note("=" * 50)


def _save_slot_choice(psid: str, chosen: dict, service_mode: str) -> str:
    """
    Cliente eligio dia/hora. Se anota para el humano, pero el bot NO se calla:
    sigue disponible hasta que llegue el telefono.
    """
    legacy._save_slot_choice(psid, chosen)
    upsert_lead(psid, confirm_pending="", stage="cerrando", service_mode=service_mode)
    lead = get_lead(psid)
    _write_slot_preference_block(lead)
    if legacy._has_client_phone(lead) and legacy._has_vin_photo(lead):
        legacy._mute_for_human(psid, reason="slot_con_telefono_y_vin")
        return rules.scrub_client_reply(legacy._close_for_human(lead), lead)
    return rules.scrub_client_reply(rules.note_slot_for_human(lead), lead)


def _shop_fallback(psid: str, lead: dict, user_text: str) -> str | None:
    """Sin horarios a domicilio → intenta taller/sucursal antes de rendirse."""
    reply = legacy._shop_fallback_reply(psid, lead, user_text)
    if not reply:
        return None
    return reply


def _close_if_ready(psid: str, reply: str) -> str:
    """El horario sale solo. No se le pega otra frase."""
    return reply


def _zip_already_sent(psid: str, lead: dict, zipcode: str) -> bool:
    """True solo si ese ZIP ya salió con el texto largo de horarios.

    El precio solo no cuenta. Que el cliente lo haya escrito, o que esté
    guardado, tampoco. Aunque el dueño haya pedido el código, faltan los horarios.
    """
    for item in legacy.history(psid):
        if (item.get("role") or "") not in ("assistant", "agent"):
            continue
        text = item.get("content") or ""
        if not re.search(rf"(?<!\d){re.escape(zipcode)}(?!\d)", text):
            continue
        if oferta.es_oferta(text):
            return True
    return False


def muted_zip_offer(psid: str, text: str) -> str:
    """Aunque el dueño haya escrito, un ZIP de 5 dígitos manda precio y horarios.

    El texto largo de horarios va junto al precio. Sin teléfono y sin VIN.
    No importa cuándo llegó el código.
    """
    lead = get_lead(psid) or {}
    if not legacy.is_bot_muted(lead):
        return ""
    z = (legacy._extract_zip(text or "") or "").strip()
    if not z or not re.fullmatch(r"\d{5}", z):
        return ""
    if not re.search(rf"(?<!\d){re.escape(z)}(?!\d)", text or ""):
        return ""
    year = str(lead.get("year") or "")
    if year and z.startswith(year):
        return ""
    if _zip_already_sent(psid, lead, z):
        return ""
    lead = _remember_person(psid, lead)
    if not legacy._has_vehicle(lead):
        return ""
    prior_error = str(lead.get("slots_error") or "")
    upsert_lead(
        psid,
        zip=z,
        service_mode="domicilio",
        quoted_price="",
        slots_json="",
        slots_fetched_at="",
        slot_id="",
        slot_date="",
        slot_time="",
        slots_error=prior_error,
    )
    return _muted_schedule_text(psid, prior_error)


def _asked_year(psid: str) -> bool:
    for item in reversed(legacy.history(psid)):
        if (item.get("role") or "") != "assistant":
            continue
        text = item.get("content") or ""
        return "¿De qué año es" in text or "What year is " in text
    return False


def _year_in_reply(text: str) -> str:
    """Año en la respuesta a '¿De qué año es tu ...?'. 3500 y un ZIP no cuentan."""
    found = legacy.extract_vehicle_from_text(text or "") or {}
    if found.get("year"):
        return str(found["year"])
    low = legacy._norm_es(text or "")
    low = re.sub(r"[¿?¡!]", " ", low)
    low = re.sub(r"\s+", " ", low).strip().strip(".")
    match = re.fullmatch(
        r"(?:es|del|de|ano|year|modelo)?\s*(\d{4}|\d{2}|\d{1,2}\s*[,.]\s*\d{2,3})",
        low,
    )
    if not match:
        return ""
    token = re.sub(r"\s+", "", match.group(1))
    year = None
    if re.fullmatch(r"\d{4}", token):
        year = int(token)
    elif re.fullmatch(r"\d{2}", token):
        number = int(token)
        year = legacy._two_digit_year(number)
    else:
        parts = re.split(r"[,.]", token)
        if len(parts) == 2:
            left, right = parts
            if len(left) == 1 and len(right) == 3:
                year = int(left + right)
            elif len(left) == 2 and len(right) == 2 and left in {"19", "20"}:
                year = int(left + right)
    if year is None or not legacy._year_ok(year):
        return ""
    return str(year)


def muted_year_offer(psid: str, text: str) -> str:
    """Faltaba el año y el cliente lo manda. Precio y horarios, el chat sigue mudo."""
    lead = get_lead(psid) or {}
    if not legacy.is_bot_muted(lead) or lead.get("year"):
        return ""
    if not ((lead.get("make") or "").strip() and (lead.get("model") or "").strip() and legacy._lead_zip(lead)):
        return ""
    if not _asked_year(psid):
        return ""
    year = _year_in_reply(text or "")
    if not year or year == str(lead.get("model") or "").strip():
        return ""
    prior_error = str(lead.get("slots_error") or "")
    changed = legacy._year_change_fields(lead, year)
    if changed:
        upsert_lead(psid, **changed)
        lead = get_lead(psid) or lead
    if not safelite_same_windshield(year, lead.get("make") or "", lead.get("model") or "", legacy._lead_zip(lead)):
        _finish_muted(psid, prior_error)
        return ""
    return _muted_schedule_text(psid, prior_error)


_HORA_RE = re.compile(r"(?i)^!hora(?:\s*[.!?]+)?$")
_MUTED_FOOTER_RE = re.compile(
    r"\n+\s*(?:¡?\s*ya queda tu cita!?\s*)?"
    r"(?:Envíeme su número de teléfono|Respóndame con su número|Send me your number|Déjame tu número|"
    r"Para cerrar la cita|¿Me compartes tu número|Pásame tu teléfono|"
    r"Envíeme una foto clara del VIN|Send me a clear photo of the VIN|"
    r"¡?\s*ya queda tu cita)[\s\S]*$",
    re.I,
)


def is_hora_command(text: str) -> bool:
    """El dueño escribió !hora en la bandeja. No es un mensaje del cliente."""
    return bool(_HORA_RE.match((text or "").strip()))


def _finish_muted(psid: str, prior_error: str) -> None:
    has_agent = any((item.get("role") or "") == "agent" for item in legacy.history(psid))
    err = "humano_escribio" if has_agent else (prior_error or "")
    upsert_lead(psid, bot_muted="1", stage="agente", slots_error=err)


def _muted_schedule_text(psid: str, prior_error: str = "", with_phone: bool = False) -> str:
    """Precio y horarios. Persona nueva: el teléfono va debajo y el chat sigue.
    Si el dueño ya escribió, with_phone queda falso: sin teléfono y muteado.
    """
    lead = get_lead(psid) or {}
    if not str(prior_error):
        prior_error = str(lead.get("slots_error") or "")

    def _stop(clear_zip: bool = False) -> str:
        if with_phone:
            return ""
        if clear_zip:
            upsert_lead(psid, zip="", quoted_price="")
        _finish_muted(psid, prior_error)
        return ""

    if not legacy.quote_price(lead=lead, psid=psid):
        return _stop(clear_zip=True)
    options, _err = legacy.ensure_slots_for_lead(psid, get_lead(psid), force=True)
    mode = "domicilio"
    lead = get_lead(psid) or {}
    if not options:
        shop: list = []
        try:
            shop = safelite_shop_slots(lead, days=14) or []
        except Exception:
            shop = []
        if not shop:
            return legacy._sin_cupo_con_precio(psid, get_lead(psid) or lead) or ""
        upsert_lead(
            psid,
            service_mode="sucursal",
            quoted_price="",
            slots_json=json.dumps(shop, ensure_ascii=False),
            slots_fetched_at=datetime.utcnow().isoformat(),
            slots_error=prior_error,
        )
        lead = get_lead(psid) or {}
        if not legacy.quote_price(lead=lead, psid=psid):
            upsert_lead(psid, service_mode="domicilio", quoted_price="")
            return _stop()
        options = shop
        mode = "sucursal"
        lead = get_lead(psid) or {}
    raw = rules.format_slots_message(options, mode, user_text="", lead=lead)
    raw = (raw or "").strip()
    if not with_phone:
        raw = _MUTED_FOOTER_RE.sub("", raw).strip()
    if "$" not in raw or not oferta.es_oferta(raw):
        return _stop()
    if re.search(r"\bvin\b|safelite", raw, re.I):
        return "" if with_phone else _stop()
    if not with_phone:
        _finish_muted(psid, prior_error)
    return raw


def _exact_vehicle_zip(psid: str) -> tuple[str, str, str, str] | None:
    """Año, marca, modelo y zip escritos en el chat. Sin adivinar un modelo parecido."""
    lines: list[str] = []
    for item in legacy.history(psid):
        role = item.get("role") or ""
        content = (item.get("content") or "").strip()
        if role not in ("user", "agent") or not content or is_hora_command(content):
            continue
        lines.append(content)
    if not lines:
        return None
    vehicle: dict = {}
    for content in reversed(lines):
        found = legacy.extract_vehicle_from_text(content, exact_only=True) or {}
        if found.get("year") and found.get("make") and found.get("model"):
            vehicle = found
            break
    if not (vehicle.get("year") and vehicle.get("make") and vehicle.get("model")):
        vehicle = legacy.extract_vehicle_from_text(" \n ".join(lines), exact_only=True) or {}
    year = str(vehicle.get("year") or "").strip()
    make = str(vehicle.get("make") or "").strip()
    model = str(vehicle.get("model") or "").strip()
    if not (year and make and model):
        return None
    zipcode = ""
    for content in reversed(lines):
        z = (legacy._extract_zip(content) or "").strip()
        if not re.fullmatch(r"\d{5}", z):
            continue
        if not re.search(rf"(?<!\d){re.escape(z)}(?!\d)", content):
            continue
        if z.startswith(year):
            continue
        zipcode = z
        break
    if not zipcode:
        return None
    return year, make, model, zipcode


def hora_offer(psid: str) -> str:
    """!hora del dueño: si el chat ya tiene marca, modelo y zip, manda precio y horarios."""
    found = _exact_vehicle_zip(psid)
    if not found:
        lead = get_lead(psid) or {}
        _finish_muted(psid, str(lead.get("slots_error") or ""))
        return ""
    year, make, model, zipcode = found
    lead = get_lead(psid) or {}
    if _zip_already_sent(psid, lead, zipcode):
        _finish_muted(psid, str(lead.get("slots_error") or "humano_escribio"))
        return ""
    prior_error = str(lead.get("slots_error") or "")
    upsert_lead(
        psid,
        year=year,
        make=make,
        model=model,
        zip=zipcode,
        service_mode="domicilio",
        quoted_price="",
        slots_json="",
        slots_fetched_at="",
        slot_id="",
        slot_date="",
        slot_time="",
        slots_error=prior_error,
    )
    return _muted_schedule_text(psid, prior_error)


def _show_mobile_slots(psid: str, lead: dict, user_text: str, analysis: dict, refresh: bool = False) -> str:
    options = _load_slot_cache(lead)
    slots_err = None
    if refresh or not options:
        options, slots_err = legacy.ensure_slots_for_lead(psid, lead, force=True)
        lead = get_lead(psid)
    if not options:
        # Sin ventanas a domicilio no se abandona el lead: si el taller tiene
        # huecos se ofrecen esos antes de mandar el "alguien te atiende".
        fallback = _shop_fallback(psid, lead, user_text)
        if fallback:
            if "$" in fallback and oferta.es_oferta(fallback):
                _mute_after_slots(psid, "sucursal", [])
            return _close_if_ready(psid, fallback)
        return legacy._sin_horarios_reply(psid, lead, slots_err)
    pitch = rules.taller_offer_for_message(lead, options)
    reply = rules.format_slots_message(
        options,
        "domicilio",
        offer_taller=bool(pitch.get("offer_taller")),
        taller_days_earlier=pitch.get("taller_days_earlier") or 0,
        taller_first_label=pitch.get("taller_first_label") or "",
        user_text=user_text or "",
        lead=lead,
    )
    if "$" not in (reply or ""):
        return rules.scrub_client_reply(
            reply or legacy._reply_price_short(lead, user_text),
            lead,
        )
    upsert_lead(psid, stage="calificando")
    _mute_after_slots(psid, "domicilio", options)
    return _close_if_ready(psid, rules.scrub_client_reply(reply, lead))


def _show_shop_slots(psid: str, lead: dict, user_text: str, analysis: dict, refresh: bool = False) -> str:
    options = _load_slot_cache(lead)
    if refresh or not options:
        options = safelite_shop_slots(lead, days=14)
    if not options:
        return legacy.handoff_to_human(psid, reason="shop_slots_empty")
    upsert_lead(
        psid,
        service_mode="sucursal",
        slots_json=json.dumps(options, ensure_ascii=False),
        slots_fetched_at=datetime.utcnow().isoformat(),
        slots_error="",
        stage="calificando",
    )
    lead = get_lead(psid)
    reply = rules.format_slots_message(options, "sucursal", user_text=user_text or "", lead=lead)
    if "$" not in (reply or ""):
        return rules.scrub_client_reply(
            reply or legacy._reply_price_short(lead, user_text),
            lead,
        )
    reply = rules.scrub_client_reply(reply, lead)
    _mute_after_slots(psid, "sucursal", options)
    return _close_if_ready(psid, reply)


def _pick_from_available_slots(psid: str, lead: dict, user_text: str) -> str | None:
    mode = (lead.get("service_mode") or "domicilio").lower()
    if mode == "sucursal":
        options = _load_slot_cache(lead) or safelite_shop_slots(lead, days=14)
        if not options:
            return legacy.handoff_to_human(psid, reason="shop_slots_choice_empty")
        result = interpret_slot_request(user_text or "", options, lead=lead)
        if result.get("status") == "matched" and result.get("slot"):
            return _save_slot_choice(psid, result["slot"], "sucursal")
        if result.get("message"):
            return rules.scrub_client_reply(
                legacy.attach_schedule_price(result["message"], lead, user_text),
                lead,
            )
        return None

    options = _load_slot_cache(lead)
    if not options and _slot_request_explicit(user_text, analyze_client_message(user_text or "", lead)):
        options, _err = legacy.ensure_slots_for_lead(psid, lead, force=True)
        lead = get_lead(psid)
    if not options:
        return None
    result = interpret_slot_request(user_text or "", options, lead=lead)
    if result.get("status") == "matched" and result.get("slot"):
        return _save_slot_choice(psid, result["slot"], "domicilio")
    if result.get("message"):
        return rules.scrub_client_reply(
            legacy.attach_schedule_price(result["message"], lead, user_text),
            lead,
        )
    if result.get("status") == "no_intent" and re.search(r"\b(lo mas pronto|lo antes|primer hueco|el primero|cuando sea)\b", legacy._norm_es(user_text or "")):
        return _save_slot_choice(psid, options[0], "domicilio")
    return None


def _remember_person(psid: str, lead: dict) -> dict:
    """Completa auto, ZIP y teléfono solo con los mensajes de ESTA persona."""
    latest_year = ""
    for item in legacy.history(psid):
        if (item.get("role") or "") != "user":
            continue
        said = (item.get("content") or "").strip()
        if not said:
            continue
        found = legacy.extract_vehicle_from_text(said) or {}
        if found.get("year"):
            latest_year = str(found["year"])
    changed = legacy._year_change_fields(lead, latest_year)
    if changed:
        upsert_lead(psid, **changed)
        lead = get_lead(psid)
    if legacy._has_vehicle(lead) and legacy._lead_zip(lead) and (lead.get("client_phone") or lead.get("phone")):
        return lead
    updates: dict[str, str] = {}
    for item in legacy.history(psid):
        if (item.get("role") or "") != "user":
            continue
        text = (item.get("content") or "").strip()
        if not text:
            continue
        current = {**lead, **updates}
        analysis = analyze_client_message(text, current)
        if not legacy._has_vehicle(current):
            vehicle = analysis.get("vehicle") or legacy.extract_vehicle_from_text(text) or {}
            if vehicle:
                merged = legacy._complete_vehicle_fields(current, vehicle)
                for key in ("year", "make", "model"):
                    val = (merged.get(key) or "").strip()
                    if val:
                        updates[key] = val
                current = {**lead, **updates}
        if not legacy._lead_zip(current):
            z = (analysis.get("zip") or legacy._extract_zip(text) or "").strip()
            year = str(updates.get("year") or lead.get("year") or "")
            said = bool(re.search(rf"(?<!\d){re.escape(z)}(?!\d)", text)) if z else False
            if z and re.fullmatch(r"\d{5}", z) and said and not (year and z.startswith(year)):
                updates["zip"] = z
        if not (lead.get("client_phone") or lead.get("phone") or updates.get("phone")):
            phone = (analysis.get("phone") or "").strip()
            if phone and not legacy._looks_like_vin(text):
                updates["phone"] = phone
                updates["client_phone"] = phone
    if not legacy._has_vehicle({**lead, **updates}):
        blob = " ".join(
            (item.get("content") or "").strip()
            for item in legacy.history(psid)
            if (item.get("role") or "") == "user" and (item.get("content") or "").strip()
        )
        vehicle = legacy.extract_vehicle_from_text(blob) if blob else {}
        if vehicle:
            merged = legacy._complete_vehicle_fields({**lead, **updates}, vehicle)
            for key in ("year", "make", "model"):
                val = (merged.get(key) or "").strip()
                if val:
                    updates[key] = val
    # Un ZIP guardado que la persona nunca escribió (2019 + "4 cilindros" → 20194) no cuenta.
    stored_zip = (lead.get("zip") or "").strip()
    year = str(updates.get("year") or lead.get("year") or "")
    if stored_zip and year and stored_zip.startswith(year) and not updates.get("zip"):
        said_zip = any(
            (item.get("role") == "user") and re.search(rf"(?<!\d){re.escape(stored_zip)}(?!\d)", item.get("content") or "")
            for item in legacy.history(psid)
        )
        if not said_zip:
            updates["zip"] = ""
    if updates:
        upsert_lead(psid, **updates)
        return get_lead(psid)
    return lead


def _reply_when_silent(lead: dict, text: str) -> str:
    """El flujo no dijo nada. Igual se contesta: nadie se queda sin mensaje."""
    lead = lead or {}
    lang = legacy._client_lang(lead, text, psid=lead.get("psid"))
    if legacy._client_wants_out(text or ""):
        return legacy._t(
            lang,
            "Listo, sin problema. Cuando quieras me escribes.",
            "All good. Message me whenever you want.",
        )
    if legacy._hours_shown(lead):
        return ""
    nxt = legacy.next_capture(lead, text)
    if (nxt or "").strip():
        return nxt
    if not legacy._has_vehicle(lead):
        year = str(lead.get("year") or "").strip()
        if year and not legacy._lead_zip(lead) and not legacy.capture_said(lead, "zip"):
            return legacy._zip_ask(lead, text)
        if not legacy.capture_said(lead, "vehicle"):
            return legacy._vehicle_ask(lead, text)
        return ""
    if not legacy._lead_zip(lead):
        if legacy.capture_said(lead, "zip"):
            return ""
        return legacy._zip_ask(lead, text)
    return ""


def _drop_last_assistant(psid: str, reply: str) -> None:
    """Quita la pregunta que el flujo acaba de guardar, si se va a cambiar."""
    if not (reply or "").strip():
        return
    hist = legacy.history(psid)
    if not hist:
        return
    last = hist[-1]
    if last.get("role") == "assistant" and (last.get("content") or "").strip() == reply.strip():
        hist.pop()
        upsert_lead(psid, history=json.dumps(hist, ensure_ascii=False))


def _store_assistant(psid: str, text: str, reply: str) -> None:
    hist = legacy.history(psid)
    last = hist[-1] if hist else {}
    if (last.get("role") or "") != "user" and (text or "").strip():
        append_history(psid, "user", text)
    append_history(psid, "assistant", reply)


def _can_give_price(lead: dict) -> bool:
    return bool(
        legacy._has_vehicle(lead)
        and legacy._lead_zip(lead)
        and not legacy._hours_shown(lead)
        and not (lead.get("work_order") or "").strip()
    )


def _keep_reply(text: str, reply: str) -> bool:
    """Una despedida, un vidrio que no es parabrisas o la lista real no se cambian."""
    if legacy._client_wants_out(text or ""):
        return True
    body = reply or ""
    if oferta.es_oferta(body) and "$" in body:
        return True
    if "no hay cupo" in body.lower() and "$" in body:
        return True
    if re.search(r"(?i)cu[aá]l de estos es tu|which of these is your", body):
        return True
    if re.search(
        r"(?i)no es parabrisas|isn't a front windshield|sin problema|all good|"
        r"te atiende alguien|an agent will",
        body,
    ):
        return True
    return False


def _advance_known_car(psid: str, text: str, lead: dict) -> str:
    """Hay carro y falta el codigo: se dice el auto una vez. Nunca se vuelve a pedir el vehiculo."""
    if not legacy._has_vehicle(lead) or legacy._lead_zip(lead):
        return ""
    nxt = (
        legacy._zip_for_known_car(lead, text)
        if not legacy._zip_already_named_car(lead)
        else legacy._car_saved_line(lead, text)
    )
    if not nxt:
        return ""
    previos = legacy._hist_texts(lead, "assistant")
    if any(legacy._muy_parecido(legacy._norm_cmp(nxt), legacy._norm_cmp(p)) for p in previos):
        return ""
    _store_assistant(psid, text, nxt)
    return nxt


def _give_instead_of_loop(psid: str, text: str, reply: str) -> str:
    """Si ya se puede cotizar, se manda el precio. La misma pregunta no sale dos veces."""
    lead = get_lead(psid) or {}
    if legacy.is_bot_muted(lead) or _keep_reply(text, reply):
        return reply or ""
    if not (reply or "").strip() and not (text or "").strip():
        return ""
    # "Ya queda tu cita" antes de los horarios fue lo que casi pierde a Helberth.
    fake_appointment = bool(
        re.search(r"(?i)ya queda tu cita|appointment is almost set", reply or "")
    ) and not legacy._hours_shown(lead)
    # La primera pregunta del carro si sale. La segunda, o una con el auto ya anotado, no.
    vehicle_loop = legacy._tema_de_reply(reply or "") == "vehicle" and (
        legacy._has_vehicle(lead) or legacy._question_already_sent(lead, reply)
    )
    phone_before_price = (
        legacy._tema_de_reply(reply or "") == "phone"
        and not legacy._hours_shown(lead)
        and legacy._has_vehicle(lead)
    )
    if fake_appointment or vehicle_loop or phone_before_price:
        _drop_last_assistant(psid, reply)
        if _can_give_price(lead):
            reply = ""
        else:
            nxt = _advance_known_car(psid, text, get_lead(psid) or lead)
            if nxt:
                return nxt
            # La mentira ya se quitó. Si falta un dato, se pide ese una vez.
            reply = ""
    repeat = legacy._question_already_sent(lead, reply)
    bare_price = "$" in (reply or "") and not oferta.es_oferta(reply or "")
    asking = bool(legacy._tema_de_reply(reply or ""))
    if _can_give_price(lead) and (repeat or asking or bare_price or not (reply or "").strip()):
        shown = _show_mobile_slots(psid, get_lead(psid) or lead, text, {}, refresh=True) or ""
        if oferta.es_oferta(shown) and "$" in shown:
            _drop_last_assistant(psid, reply)
            _store_assistant(psid, text, shown)
            legacy.log.info("OUT precio %s | %s", psid, shown[:160].replace("\n", " / "))
            return shown
        if re.search(r"(?i)te atiende alguien|an agent will", shown):
            _drop_last_assistant(psid, reply)
            _store_assistant(psid, text, shown)
            return shown
        if repeat:
            _drop_last_assistant(psid, reply)
            legacy._mute_for_human(psid, reason="repetido")
            legacy.log.info("repetido apagado %s", psid)
            return ""
        return reply or ""
    if repeat:
        _drop_last_assistant(psid, reply)
        legacy._mute_for_human(psid, reason="repetido")
        legacy.log.info("repetido apagado %s", psid)
        return ""
    if (reply or "").strip():
        return reply
    if not (text or "").strip():
        return ""
    nxt = _advance_known_car(psid, text, get_lead(psid) or {})
    if nxt:
        return nxt
    extra = _reply_when_silent(get_lead(psid) or {}, text)
    if not (extra or "").strip() or legacy._question_already_sent(get_lead(psid) or {}, extra):
        return ""
    extra = rules.scrub_client_reply(extra, get_lead(psid) or {})
    if not (extra or "").strip():
        return ""
    _store_assistant(psid, text, extra)
    legacy.log.info("OUT forzado %s | %s", psid, extra[:160].replace("\n", " / "))
    return extra


def _message_is_five_digits(text: str) -> str:
    """El mensaje es un ZIP de 5 dígitos. Una dirección o un teléfono no entran."""
    raw = (text or "").strip()
    if not raw or re.search(r"[A-Za-z]", raw):
        return ""
    digits = re.sub(r"\D", "", raw)
    if not re.fullmatch(r"\d{5}", digits):
        return ""
    z = (legacy._extract_zip(raw) or "").strip()
    if z != digits:
        return ""
    if not re.search(rf"(?<!\d){re.escape(z)}(?!\d)", raw):
        return ""
    return z


def answer_after_schedule(psid: str, text: str) -> bool:
    """True si los horarios ya salieron. Lo que sigue vive en cierre.py."""
    if not schedule_already_out(psid):
        return cierre.conversar_sin_horarios(psid, text)
    cierre.responder(psid, text)
    return True


def schedule_already_out(psid: str) -> bool:
    """Ya salió el texto largo de horarios. El bot no vuelve a escribir."""
    lead = get_lead(psid) or {}
    if str(lead.get("slots_error") or "").startswith("horario_enviado"):
        return True
    for item in legacy.history(psid):
        if (item.get("role") or "") not in ("assistant", "agent"):
            continue
        if oferta.es_oferta(item.get("content") or ""):
            return True
    return False


def _only_phone_under_schedule(psid: str, reply: str) -> str:
    """La oferta sale limpia. El teléfono va en el mensaje siguiente (cierre.py)."""
    original = reply or ""
    body = original.strip()
    if not oferta.es_oferta(body) or "$" not in body:
        return original
    body = re.sub(r"(?im)^[^\n]*(?:foto clara del vin|photo of the vin)[^\n]*\n?", "", body)
    body = re.sub(r"(?im)^[^\n]*(?:ya tengo tu n[uú]mero|i have your number)[^\n]*\n?", "", body)
    body = re.sub(r"\n{3,}", "\n\n", body).strip()
    lead = get_lead(psid) or {}
    if legacy._has_client_phone(lead):
        body = re.sub(r"(?im)^[^\n]*(?:n[uú]mero de tel[eé]fono|your number)[^\n]*\n?", "", body)
        body = re.sub(r"\n{3,}", "\n\n", body).strip()
    hist = legacy.history(psid)
    if hist and hist[-1].get("role") == "assistant":
        prev = (hist[-1].get("content") or "").strip()
        if prev in (original.strip(), body):
            hist[-1]["content"] = body
            upsert_lead(psid, history=json.dumps(hist, ensure_ascii=False))
    upsert_lead(psid, bot_muted="1", stage="agente", slots_error="horario_enviado")
    return body


def _zip_always_horarios(psid: str, text: str, reply: str) -> str:
    """Un mensaje de 5 dígitos sale con precio y horarios. No se queda en silencio.

    Si los horarios ya salieron, no se manda otra vez.
    Si no hay cupo, se dice el precio y que no hay cupo. No se inventan horas.
    """
    if schedule_already_out(psid):
        return ""
    z = _message_is_five_digits(text)
    if not z:
        return ""
    body = reply or ""
    if z in body and (oferta.es_oferta(body) or "no hay cupo" in body.lower()):
        return ""
    lead = _remember_person(psid, get_lead(psid) or {})
    year = str(lead.get("year") or "")
    if year and z.startswith(year):
        return ""
    if _zip_already_sent(psid, lead, z):
        return ""
    if not legacy._has_vehicle(lead):
        return ""
    if (lead.get("work_order") or "").strip():
        return ""
    if str(lead.get("slots_error") or "") == "vidrio_trasero":
        return ""
    blob = _textos_cliente(psid, text)
    if (
        re.search(r"\b(traser\w*|atr[aá]s|medall[oó]n|rear|back glass)\b", blob or "", re.I)
        and not re.search(r"\b(frente|delantero|windshield|front|lateral|de lado|side window|techo|sunroof)\b", blob or "", re.I)
    ):
        return ""
    if legacy._lead_zip(lead) != z:
        upsert_lead(
            psid,
            zip=z,
            service_mode="domicilio",
            quoted_price="",
            slots_json="",
            slots_fetched_at="",
            slot_id="",
            slot_date="",
            slot_time="",
        )
        lead = get_lead(psid) or lead
    shown = _show_mobile_slots(psid, lead, text, {}, refresh=True) or ""
    ok = "$" in shown and (oferta.es_oferta(shown) or "no hay cupo" in shown.lower())
    if not ok and not re.search(r"(?i)cu[aá]l de estos es tu|which of these is your", shown):
        return ""
    _drop_last_assistant(psid, body)
    _store_assistant(psid, text, shown)
    legacy.log.info("OUT zip %s | %s", psid, shown[:160].replace("\n", " / "))
    return shown


def ensure_reply(psid: str, text: str, image_urls: list[str] | None = None) -> str:
    """Contesta hasta el horario. Después de ese mensaje, no hay otra respuesta."""
    if schedule_already_out(psid):
        return ""
    reply = run_agent(psid, text, image_urls)
    reply = _give_instead_of_loop(psid, text or "", reply or "")
    forced = _zip_always_horarios(psid, text or "", reply or "")
    return _only_phone_under_schedule(psid, forced or reply)


def run_agent(psid: str, text: str, image_urls: list[str] | None = None) -> str:
    upsert_lead(psid)
    lead = get_lead(psid)
    user_text = (text or "").strip()
    if image_urls:
        user_text = (user_text + " [el cliente envio foto del cristal]").strip()

    if legacy.is_bot_muted(lead):
        if user_text:
            append_history(psid, "user", user_text or "[foto]")
        return ""

    if _vidrio_no_frente(_textos_cliente(psid, user_text)):
        # El de atrás se cotiza. Lateral y techo siguen con el agente.
        blob = _textos_cliente(psid, user_text)
        if not re.search(r"\b(traser\w*|atr[aá]s|medall[oó]n|rear|back glass)\b", blob or "", re.I):
            return _rechazo_vidrio(psid, user_text)
        if re.search(r"\b(lateral|de lado|side window|techo|sunroof|panor[aá]m\w*|moonroof)\b", blob or "", re.I):
            return _rechazo_vidrio(psid, user_text)
        return ""

    lead = legacy._clear_garbage_address(psid, lead)
    lead = _remember_person(psid, lead)
    fixed = legacy._complete_vehicle_fields(lead)
    if fixed.get("make") and not (lead.get("make") or "").strip():
        upsert_lead(psid, make=fixed["make"])
        lead = get_lead(psid)

    analysis = analyze_client_message(user_text or text or "", lead)
    hard = _hard_handoff_reply({**lead, "psid": psid}, user_text)
    if hard:
        reply = rules.scrub_client_reply(hard, lead)
        append_history(psid, "user", user_text or "[foto]")
        append_history(psid, "assistant", reply)
        legacy._mute_for_human(psid, reason="vidrio_trasero")
        return reply

    if analysis.get("is_opt_out") and not lead.get("work_order"):
        lang = legacy._client_lang(lead, user_text, psid=psid)
        reply = legacy._t(lang, "Listo, sin problema. Cuando quieras me escribes.", "All good, no problem. Message me whenever you want.")
        upsert_lead(psid, stage="perdido")
        append_history(psid, "user", user_text or "[foto]")
        append_history(psid, "assistant", reply)
        return reply

    pref = detect_service_pref(user_text or "")
    if pref:
        upsert_lead(psid, service_mode=pref)
        lead = get_lead(psid)
    elif client_accepts_taller_manana(user_text or "", lead):
        upsert_lead(psid, service_mode="sucursal")
        lead = get_lead(psid)

    vehicle = analysis.get("vehicle") or {}
    if analysis.get("is_vehicle") and vehicle:
        updates = {}
        merged = legacy._complete_vehicle_fields(lead, vehicle)
        for key in ("year", "make", "model"):
            val = (merged.get(key) or "").strip()
            if val:
                updates[key] = val
        updates.update(legacy._year_change_fields(lead, updates.get("year") or ""))
        if updates:
            upsert_lead(psid, **updates)
            lead = get_lead(psid)

    if analysis.get("is_phone") and analysis.get("phone"):
        # El número se guarda. No se pide el VIN ni se contesta por encima del horario.
        upsert_lead(psid, phone=analysis["phone"], client_phone=analysis["phone"])
        lead = get_lead(psid)

    # El ZIP se busca en CUALQUIER mensaje, no solo en los que el analizador
    # marca como direccion: la gente lo manda suelto, pegado al auto, con
    # puntuacion o corrigiendo uno anterior. Un código que la zona no atiende
    # no se guarda: se corrige con la ciudad o el estado que escribió.
    z = analysis.get("zip") or legacy._extract_zip(user_text)
    if z:
        try:
            info = safelite_zip(z)
        except Exception:
            info = None
        # None = no se pudo consultar. Solo se descarta si el sitio dijo que no.
        sirve = info is None or bool(info.get("isServiceable"))
        if not sirve:
            z = ""
            analysis = {**analysis, "zip": ""}
    if z:
        prev_z = legacy._lead_zip(lead)
        fields = {"zip": z}
        if prev_z and prev_z != z:
            # ZIP corregido → todo lo calculado con el anterior no sirve
            fields.update({
                "slots_json": "",
                "slots_fetched_at": "",
                "slot_id": "",
                "slot_date": "",
                "slot_time": "",
                "slots_error": "",
                "city": "",
                "state": "",
            })
        upsert_lead(psid, **fields)
        lead = get_lead(psid)
        if not (lead.get("city") and lead.get("state")):
            try:
                zinfo = safelite_zip(z) or {}
            except Exception:
                zinfo = {}
            if zinfo:
                upsert_lead(psid, city=lead.get("city") or zinfo.get("city") or "", state=lead.get("state") or zinfo.get("state") or "")
                lead = get_lead(psid)

    # "People in collagedale Tennessee" o "vivo en Mississippi" no traen 5 dígitos.
    # Se mira este mensaje y los anteriores del cliente.
    if not legacy._lead_zip(lead):
        lead = legacy._capture_zip(psid, lead, analysis, _textos_cliente(psid, user_text))

    # Foto o VIN escrito. No es telefono. Cierra solo si el numero ya esta.
    bare = re.sub(r"\[el cliente envio foto del cristal\]", "", user_text, flags=re.I).strip()
    vin_now = bool(image_urls) or legacy._looks_like_vin(bare or user_text)
    if vin_now and not legacy._has_vin_photo(lead):
        upsert_lead(psid, vin_photo="1")
        note(
            f"[{datetime.now().strftime('%Y-%m-%d %H:%M')}] VIN "
            f"psid={psid} zip={lead.get('zip') or '-'}"
        )
        lead = get_lead(psid)
    if vin_now:
        schedules = legacy._hours_shown(lead)
        also_vehicle = bool(analysis.get("is_vehicle"))
        also_zip = bool(analysis.get("zip") or legacy._extract_zip(bare))
        if not (legacy._has_client_phone(lead) and schedules) and not also_vehicle and not also_zip:
            if schedules:
                ask = ""
                if not legacy._has_client_phone(lead) and not legacy.capture_said(lead, "phone"):
                    ask = legacy._phone_ask(lead, user_text)
                reply = rules.scrub_client_reply(ask, lead) if ask else ""
            elif not legacy._has_vehicle(lead):
                reply = rules.scrub_client_reply(legacy.next_capture(lead, user_text), lead)
            else:
                reply = None
            if reply is not None:
                append_history(psid, "user", user_text or "[foto]")
                if (reply or "").strip():
                    append_history(psid, "assistant", reply)
                return reply or ""

    # El VIN ya se pidió. "Al ratito" y el mismo ZIP no vuelven a disparar la pregunta.
    if (
        legacy._has_client_phone(lead)
        and not legacy._has_vin_photo(lead)
        and legacy._vin_ask_already_sent(lead)
        and not legacy._looks_like_vin(user_text or "")
        and not (analysis.get("zip") or "")
        and _chatter_while_waiting_vin(user_text, analysis)
    ):
        append_history(psid, "user", user_text or "[foto]")
        return ""

    # Chat nuevo: hola o cualquier cosa. Siempre el paso normal, una vez.
    if not legacy._has_vehicle(lead) and (
        _is_brand_new(psid, lead)
        or _is_live_chat_opener(user_text)
        or _is_flow_opener(user_text)
        or not _assistant_replied(psid)
    ):
        reply = _emit_capture(psid, lead, user_text)
        if (reply or "").strip():
            return reply
        if not _assistant_replied(psid) and not legacy._hours_shown(lead):
            ask = rules.scrub_client_reply(legacy._vehicle_ask(lead, user_text), lead)
            if (ask or "").strip():
                append_history(psid, "assistant", ask)
            return ask or ""
        return reply or ""

    # El carro ya se pidio y no entro. Sigue la escalera, sin otra frase del carro.
    # Si la escalera ya termino, una pregunta real (precio, pago) todavia se contesta.
    if not legacy._has_vehicle(lead) and legacy.capture_said(lead, "vehicle"):
        ask = legacy.next_capture(lead, user_text)
        if (ask or "").strip():
            return _emit_capture(psid, lead, user_text)

    faq = rules.reply_like_human({**lead, "psid": psid}, user_text, analysis)
    faq_kind = legacy._faq_extra_detectar(user_text)
    # "Precio" con auto y ZIP: el monto va con los horarios, no una frase suelta.
    price_needs_slots = (
        (analysis.get("is_price") or analysis.get("primary") == "price")
        and legacy._has_vehicle(lead)
        and legacy._lead_zip(lead)
        and not legacy._hours_shown(lead)
    )
    if faq and not price_needs_slots and (
        analysis.get("primary") in {"payment", "price", "later", "greeting"}
        or analysis.get("is_payment")
        or analysis.get("is_later")
        or analysis.get("is_greeting")
        or rules.is_non_windshield_glass(user_text)
        or bool(faq_kind)
    ):
        reply = rules.scrub_client_reply(faq, lead)
        if not (reply or "").strip() and faq_kind == "ubicacion":
            reply = legacy._t(
                legacy._client_lang(lead, user_text, psid=psid),
                "Vamos a domicilio — nosotros llegamos a ti, no tienes que mover el carro.",
                "We come to you — mobile service, you don't have to move the car.",
            )
        if (reply or "").strip():
            append_history(psid, "user", user_text or "[foto]")
            append_history(psid, "assistant", reply)
            return reply

    if legacy._slots_ready(lead) and not lead.get("slot_id"):
        picked = _pick_from_available_slots(psid, lead, user_text)
        if picked:
            append_history(psid, "user", user_text or "[foto]")
            append_history(psid, "assistant", picked)
            return picked

    if not legacy._has_vehicle(lead) or not legacy._lead_zip(lead):
        return _emit_capture(psid, lead, user_text)

    if legacy._slots_ready(lead) and not lead.get("slot_id"):
        mode = (lead.get("service_mode") or "domicilio").lower()
        should_show = rules.should_show_full_slots(lead, user_text, analysis)
        z_msg = (analysis.get("zip") or "").strip()
        repeating_zip = (
            bool(z_msg)
            and z_msg == legacy._lead_zip(lead)
            and _zip_already_sent(psid, lead, z_msg)
            and not analysis.get("is_schedule")
            and not rules.client_explicitly_wants_more_slots(user_text, analysis)
        )
        if should_show and not repeating_zip:
            refresh = _should_refresh_slot_cache(lead, user_text, analysis)
            reply = (
                _show_shop_slots(psid, lead, user_text, analysis, refresh=refresh)
                if mode == "sucursal"
                else _show_mobile_slots(psid, lead, user_text, analysis, refresh=refresh)
            )
            append_history(psid, "user", user_text or "[foto]")
            append_history(psid, "assistant", reply)
            return reply
        reply = rules.scrub_client_reply(rules.short_slots_cta({**lead, "psid": psid}, user_text), lead)
        append_history(psid, "user", user_text or "[foto]")
        if (reply or "").strip():
            append_history(psid, "assistant", reply)
        return reply or ""

    action = {
        "goal": "keep moving toward real slots",
        "reply": rules.rule_fallback_reply({**lead, "psid": psid}, user_text, analysis),
        "cta": "one question max",
    }
    reply = llm.draft_reply({**lead, "psid": psid}, user_text, action)
    reply = rules.scrub_client_reply(reply or action["reply"], lead)
    append_history(psid, "user", user_text or "[foto]")
    if (reply or "").strip():
        append_history(psid, "assistant", reply)
    return reply or ""
