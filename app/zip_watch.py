"""Si el webhook no vio el código, igual salen precio y horarios.

Revisa los chats cada 2 minutos. Con año, marca, modelo y código postal
manda el precio y los horarios. El teléfono va una sola vez en ese mensaje.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone

from . import cierre, legacy, oferta
from app.safelite import _heritage_paused, heritage_offer
from .safelite_client import heritage_priced_offers
from .thread_store import KEEP_MUTED, PAGE_ID, _get

log = logging.getLogger("agente.zipwatch")

LOOKBACK = timedelta(hours=6)
_CHECK_SECONDS = 120
_MAX_SENDS = 3
_QUOTE_LOCK = "consultando"
_QUOTE_LOCK_FOR = timedelta(minutes=4)
_started = False
_busy_guard = threading.Lock()
_busy_psids: set[str] = set()
_ZIP_ASKED_RE = re.compile(r"c[oó]digo postal|postal code|zip code|agentes disponibles", re.I)
_REAR_RE = re.compile(
    r"\b(traser\w*|atr[aá]s|medall[oó]n|lateral|de lado|rear|back glass|side window|ch[oó]fer|conductor)\b",
    re.I,
)
_BACK_RE = re.compile(
    r"\b(traser\w*|atr[aá]s|medall[oó]n|rear|back glass)\b|vidriodeatr[aá]s|vidrio\s*de\s*atr[aá]s",
    re.I,
)
_SIDE_RE = re.compile(
    r"\b(lateral|de lado|side window|techo|sunroof|ch[oó]fer|conductor)\b",
    re.I,
)
_FRONT_RE = re.compile(r"\b(frente|delantero|parabrisas|windshield|front)\b", re.I)
_SEAL_RE = re.compile(
    r"pegamento|sellar|sellador|uretano|entra(?:n|le)?\s+(?:el\s+)?agua|filtr\w+|gotea|gotera",
    re.I,
)
_PROBE_MODEL = {
    "volkswagen": "Jetta",
    "honda": "Civic",
    "toyota": "Camry",
    "ford": "Focus",
    "chevrolet": "Malibu",
    "nissan": "Altima",
    "hyundai": "Elantra",
    "kia": "Forte",
    "jeep": "Cherokee",
    "dodge": "Charger",
    "bmw": "328i",
    "gmc": "Sierra",
    "ram": "1500",
}


def _parse_time(raw: str | None) -> datetime | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00").replace("+0000", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def pending_zip(messages: list[dict], page_id: str, now: datetime) -> str:
    """ZIP reciente del cliente que todavía no tiene 'Horarios en'."""
    newest = ""
    newest_at = None
    covered: set[str] = set()
    for msg in messages or []:
        who = str((msg.get("from") or {}).get("id") or "")
        text = msg.get("message") or ""
        when = _parse_time(msg.get("created_time"))
        if who == str(page_id):
            if oferta.es_oferta(text):
                for token in text.replace("\n", " ").split():
                    digits = "".join(ch for ch in token if ch.isdigit())
                    if len(digits) == 5:
                        covered.add(digits)
            continue
        if when is None or now - when > LOOKBACK:
            continue
        z = (legacy._extract_zip(text) or "").strip()
        if not z or len(z) != 5:
            continue
        if newest_at is None or when > newest_at:
            newest = z
            newest_at = when
    if not newest or newest in covered:
        return ""
    for msg in messages or []:
        who = str((msg.get("from") or {}).get("id") or "")
        text = msg.get("message") or ""
        if who == str(page_id) and newest in text and oferta.es_oferta(text):
            return ""
    return newest


def _zip_already_questioned(psid: str, zipcode: str) -> bool:
    """Ese código ya se pidió de nuevo. No se repite el mensaje."""
    for item in legacy.history(psid):
        if (item.get("role") or "") not in ("assistant", "agent"):
            continue
        text = (item.get("content") or "").lower()
        if zipcode in text and ("lo confirmo" in text or "no existe" in text):
            return True
    return False


def _invalid_zip(psid: str, cust: dict, vehicle: dict, zipcode: str) -> bool:
    """El código no existe. Se dice una vez y no se vuelve a cotizar ese mismo."""
    legacy.upsert_lead(
        psid,
        name=(cust.get("name") or "").strip(),
        year=str(vehicle.get("year") or ""),
        make=str(vehicle.get("make") or ""),
        model=str(vehicle.get("model") or ""),
        zip="",
        slots_error=f"zip_invalido:{zipcode}",
        slots_fetched_at=datetime.now(timezone.utc).isoformat(),
        bot_muted="0",
        stage="calificando",
    )
    if _zip_already_questioned(psid, zipcode):
        log.info("zip watch zip invalido ya pedido psid=%s zip=%s", psid, zipcode)
        return False
    lead = dict(legacy.get_lead(psid) or {})
    lead["zip"] = zipcode
    text = legacy._pedir_zip_otra_vez(psid, lead)
    legacy.upsert_lead(psid, zip="", slots_error=f"zip_invalido:{zipcode}")
    if not (text or "").strip():
        return False
    if not legacy.send_msg(psid, text):
        log.info("zip watch zip invalido no salio psid=%s zip=%s", psid, zipcode)
        if legacy.outside_window(psid):
            legacy.upsert_lead(psid, slots_error="no_disponible")
        return False
    legacy.append_hist(psid, "assistant", text)
    log.info("zip watch zip invalido psid=%s zip=%s", psid, zipcode)
    return True


def _history_has_schedule(psid: str, zipcode: str) -> bool:
    for item in legacy.history(psid):
        if (item.get("role") or "") not in ("assistant", "agent"):
            continue
        text = item.get("content") or ""
        if zipcode in text and oferta.es_oferta(text):
            return True
    return False


def _confirmed_vehicle(messages: list[dict], page_id: str) -> dict:
    """La página preguntó '¿es Optima?' y el cliente dijo que sí. Ese es el carro."""
    ordered = list(reversed(messages or []))
    out: dict = {}
    prev_page = ""
    for msg in ordered:
        who = str((msg.get("from") or {}).get("id") or "")
        text = (msg.get("message") or "").strip()
        if who == str(page_id):
            prev_page = text
            continue
        if not text or not prev_page or not legacy._es_afirmacion(text):
            prev_page = ""
            continue
        if not re.search(r"(parece|confirmas|\bes\b|\?)", prev_page, re.I):
            prev_page = ""
            continue
        found = legacy.extract_vehicle_from_text(prev_page) or {}
        if found.get("make") and found.get("model"):
            for key in ("year", "make", "model"):
                if found.get(key):
                    out[key] = str(found[key]).strip()
        prev_page = ""
    return out


def _page_stated_vehicle(messages: list[dict], page_id: str) -> dict:
    """La página ya dijo 'ya tengo 2012 Kia Optima' o 'Ford del 2002'. Eso llena el hueco."""
    best: dict = {}
    for msg in messages or []:
        if str((msg.get("from") or {}).get("id") or "") != str(page_id):
            continue
        text = (msg.get("message") or "").strip()
        if not re.search(
            r"ya tengo|ya est[aá]n|ya esta|tengo tu|tengo el|veo que es",
            text,
            re.I,
        ):
            continue
        found = legacy.extract_vehicle_from_text(text) or {}
        # "Por ejemplo Ranger, F-150" es una lista, no el carro del cliente.
        if re.search(r"por ejemplo|\?", text, re.I):
            found.pop("model", None)
        for key in ("year", "make", "model"):
            if found.get(key) and not best.get(key):
                best[key] = str(found[key]).strip()
    return best


def _clave(texto) -> str:
    return re.sub(r"[^a-z0-9]", "", str(texto or "").lower())


def _mismo_modelo(a, b) -> bool:
    """"Civi" y "Civic", o "Cherokee" y "Grand Cherokee", son el mismo carro mejor escrito."""
    a, b = _clave(a), _clave(b)
    return bool(a and b) and (a in b or b in a)


def _otro_carro(antes: dict, ahora: dict) -> bool:
    if not (antes.get("model") and ahora.get("make") and ahora.get("model")):
        return False
    if not _mismo_modelo(antes["model"], ahora["model"]):
        return True
    return bool(antes.get("year") and ahora.get("year") and antes["year"] != ahora["year"])


def _ultimo_carro(messages: list[dict], page_id: str) -> tuple[list[dict], bool]:
    """Los mensajes desde que el cliente nombró su último carro, y si antes habló de otro."""
    hilo = list(messages or [])  # del más nuevo al más viejo
    actual: dict = {}
    corte = len(hilo)
    for i in range(len(hilo) - 1, -1, -1):
        if str((hilo[i].get("from") or {}).get("id") or "") == str(page_id):
            continue
        dicho = legacy.extract_vehicle_from_text(hilo[i].get("message") or "", hint=actual) or {}
        if _otro_carro(actual, dicho):
            corte, actual = i + 1, dict(dicho)
        else:
            actual.update({k: dicho[k] for k in ("year", "make", "model") if dicho.get(k) and not actual.get(k)})
    return hilo[:corte], corte < len(hilo)


def _mensajes_del_pedido(messages: list[dict], page_id: str) -> list[dict]:
    """Lo del carro actual, más lo dicho hasta 6 horas antes ("es el vidrio de atrás")."""
    tramo, hubo_otro = _ultimo_carro(messages, page_id)
    inicio = _parse_time(tramo[-1].get("created_time")) if hubo_otro and tramo else None
    if not inicio:
        return tramo
    return [m for m in messages if (cuando := _parse_time(m.get("created_time"))) and cuando >= inicio - LOOKBACK]


def _vehicle(psid: str, messages: list[dict], page_id: str) -> dict:
    messages, hubo_otro = _ultimo_carro(messages, page_id)
    lead = legacy.get_lead(psid) or {}
    vehicle = {
        "year": str(lead.get("year") or "").strip(),
        "make": (lead.get("make") or "").strip(),
        "model": (lead.get("model") or "").strip(),
    }
    texts = []
    for msg in reversed(messages or []):
        who = str((msg.get("from") or {}).get("id") or "")
        if who == str(page_id):
            continue
        text = (msg.get("message") or "").strip()
        if text:
            texts.append(text)
    found = legacy.extract_vehicle_from_text("\n".join(texts)) or {}
    # La ficha guarda el carro de antes: su año no es el del carro nuevo.
    if found.get("model") and vehicle["model"] and not _mismo_modelo(found["model"], vehicle["model"]):
        vehicle = {"year": "", "make": "", "model": ""}
    elif hubo_otro and not found.get("year"):
        vehicle["year"] = ""
    # Lo que el cliente escribió gana sobre un modelo guardado de una lista de ejemplos.
    if found.get("model"):
        vehicle["model"] = str(found["model"]).strip()
        if found.get("make"):
            vehicle["make"] = str(found["make"]).strip()
        if found.get("year"):
            vehicle["year"] = str(found["year"]).strip()
    confirmed = _confirmed_vehicle(messages, page_id)
    stated = _page_stated_vehicle(messages, page_id)
    for key in ("year", "make", "model"):
        if not vehicle[key] and found.get(key):
            vehicle[key] = str(found[key]).strip()
        if not vehicle[key] and confirmed.get(key):
            vehicle[key] = str(confirmed[key]).strip()
        if not vehicle[key] and stated.get(key):
            vehicle[key] = str(stated[key]).strip()
    return _model_for_quote(vehicle, texts)


def _customer_lines(messages: list[dict], page_id: str, now: datetime) -> list[str]:
    lines = []
    for msg in messages or []:
        who = str((msg.get("from") or {}).get("id") or "")
        if who == str(page_id):
            continue
        when = _parse_time(msg.get("created_time"))
        if when is None or now - when > LOOKBACK:
            continue
        text = (msg.get("message") or "").strip()
        if text:
            lines.append(text)
    return lines


def _page_asked_zip(messages: list[dict], page_id: str) -> bool:
    for msg in messages or []:
        who = str((msg.get("from") or {}).get("id") or "")
        if who == str(page_id) and _ZIP_ASKED_RE.search(msg.get("message") or ""):
            return True
    return False


def _history_asked_zip(psid: str) -> bool:
    for item in legacy.history(psid):
        if (item.get("role") or "") not in ("assistant", "agent"):
            continue
        if _ZIP_ASKED_RE.search(item.get("content") or ""):
            return True
    return False


def _history_has_any_schedule(psid: str) -> bool:
    for item in legacy.history(psid):
        if (item.get("role") or "") not in ("assistant", "agent"):
            continue
        if oferta.es_oferta(item.get("content") or ""):
            return True
    return False


def _has_schedule(messages: list[dict], page_id: str) -> bool:
    for msg in messages or []:
        who = str((msg.get("from") or {}).get("id") or "")
        if who == str(page_id) and oferta.es_oferta(msg.get("message") or ""):
            return True
    return False


def _model_for_quote(vehicle: dict, texts: list[str]) -> dict:
    blob = " ".join(texts).lower()
    make = (vehicle.get("make") or "").lower()
    model = (vehicle.get("model") or "").lower()
    if make == "kia" and model == "forte" and re.search(r"\b(coupe|koup)\b", blob):
        vehicle = dict(vehicle)
        vehicle["model"] = "Forte Koup"
    # "Trokita de paila" y luego Explorer es la Explorer con batea, no la SUV ni una F-150.
    if (
        make == "ford"
        and "explorer" in model
        and "sport trac" not in model
        and re.search(r"paila|trokit|troquit|troka", blob)
    ):
        vehicle = dict(vehicle)
        vehicle["model"] = "Explorer Sport Trac"
    return vehicle


def _rear_only(blob: str) -> bool:
    return bool(_REAR_RE.search(blob or "") and not _FRONT_RE.search(blob or ""))


def _back_glass(blob: str) -> bool:
    """Vidrio de atrás, sin lateral ni techo. Ese sí se cotiza."""
    text = blob or ""
    return bool(_BACK_RE.search(text) and not _FRONT_RE.search(text) and not _SIDE_RE.search(text))


def _tell_rear(psid: str, name: str = "") -> bool:
    """Vidrio lateral o de techo. Se avisa una vez, y solo si el horario no salió."""
    held = legacy.get_lead(psid) or {}
    err = str(held.get("slots_error") or "")
    if err == "vidrio_trasero" or err.startswith("horario_enviado"):
        return False
    if _owner_locked(held) or _history_has_any_schedule(psid):
        return False
    for item in legacy.history(psid):
        if (item.get("role") or "") not in ("assistant", "agent"):
            continue
        content = item.get("content") or ""
        if oferta.es_oferta(content) or "no es parabrisas de frente" in content.lower():
            return False
    text = "Eso no es parabrisas de frente — te lo ve un agente en un momento y te cotiza bien."
    if name:
        legacy.upsert_lead(psid, name=name)
    legacy.claim_thread(psid)
    if not legacy.send_msg(psid, text):
        log.info("zip watch no dijo trasero psid=%s", psid)
        return False
    legacy.release_to_inbox(psid)
    legacy.append_hist(psid, "assistant", text)
    legacy._mute_for_human(psid, reason="vidrio_trasero")
    log.info("zip watch vidrio trasero psid=%s", psid)
    return True


def _owner_locked(lead: dict) -> bool:
    """Cierre de verdad. Una consulta cortada no cuenta."""
    err = str((lead or {}).get("slots_error") or "")
    if (lead or {}).get("work_order"):
        return True
    if err in ("vidrio_trasero", "sin_ventanas_dicho", "no_disponible"):
        return True
    if err.startswith((
        "repetido", "telefono_y_vin", "slot_con_telefono", "no_disponibilidad",
        "horario_enviado", "zip_invalido",
    )):
        return True
    return err.startswith("hora_dueno") and str((lead or {}).get("bot_muted") or "") == "1"


def _quote_busy(lead: dict, moment: datetime) -> bool:
    """La consulta de Safelite sigue viva. A los 4 minutos se vuelve a intentar."""
    if str((lead or {}).get("slots_error") or "") != _QUOTE_LOCK:
        return False
    started = _parse_time((lead or {}).get("slots_fetched_at"))
    if started is None:
        return False
    return moment - started < _QUOTE_LOCK_FOR


def _nadie_espera(messages: list[dict], page_id: str) -> bool:
    """Lo último lo escribió la página, o el cliente dijo que no."""
    con_hora = [(_parse_time(m.get("created_time")), m) for m in messages or []]
    con_hora = [par for par in con_hora if par[0]]
    if not con_hora:
        return False
    ultimo = max(con_hora, key=lambda par: par[0])[1]
    de_la_pagina = str((ultimo.get("from") or {}).get("id") or "") == str(page_id)
    return de_la_pagina or legacy._client_wants_out(ultimo.get("message") or "")


def _ask_for_missing_zips(convs: list[dict], moment: datetime) -> int:
    """Si ya dijo año, marca y modelo y no hay código, pide solo el código."""
    asked = 0
    for conv in convs:
        if asked >= _MAX_SENDS:
            break
        updated = _parse_time(conv.get("updated_time"))
        if updated and moment - updated > LOOKBACK:
            break
        parts = ((conv.get("participants") or {}).get("data")) or []
        cust = next((p for p in parts if str(p.get("id")) != str(PAGE_ID)), None)
        if not cust:
            continue
        psid = str(cust.get("id"))
        if psid in KEEP_MUTED or not legacy.is_real_messenger_psid(psid):
            continue
        held = legacy.get_lead(psid) or {}
        if _owner_locked(held) or _quote_busy(held, moment):
            continue
        messages = ((conv.get("messages") or {}).get("data")) or []
        if pending_zip(messages, PAGE_ID, moment) or _has_schedule(messages, PAGE_ID):
            continue
        if _page_asked_zip(messages, PAGE_ID) or _history_asked_zip(psid):
            continue
        if _history_has_any_schedule(psid):
            continue
        lines = _customer_lines(messages, PAGE_ID, moment)
        if not lines or _nadie_espera(messages, PAGE_ID):
            continue
        blob = "\n".join(lines)
        if _rear_only(blob) and not _back_glass(blob):
            _tell_rear(psid, (cust.get("name") or "").strip())
            continue
        found = legacy.extract_vehicle_from_text(blob) or {}
        if not (found.get("year") and found.get("make") and found.get("model")):
            continue
        vehicle = _model_for_quote(
            {"year": str(found["year"]), "make": found["make"], "model": found["model"]},
            lines,
        )
        text = legacy._zip_ask({"psid": psid}, blob)
        if "código postal" not in (text or "").lower() and "postal code" not in (text or "").lower():
            continue
        legacy.upsert_lead(
            psid,
            name=(cust.get("name") or "").strip(),
            year=vehicle["year"],
            make=vehicle["make"],
            model=vehicle["model"],
        )
        if not legacy.send_msg(psid, text):
            log.info("zip watch no pidio codigo psid=%s", psid)
            continue
        legacy.append_hist(psid, "user", blob)
        legacy.append_hist(psid, "assistant", text)
        asked += 1
        log.info("zip watch pidio codigo psid=%s %s %s %s", psid, vehicle["year"], vehicle["make"], vehicle["model"])
    return asked


def _style_name(style: str) -> str:
    low = (style or "").lower()
    for word, label in (
        ("hatch", "hatch"),
        ("sedan", "sedan"),
        ("coupe", "coupe"),
        ("utility", "utility"),
        ("wagon", "wagon"),
        ("van", "van"),
        ("convertible", "convertible"),
    ):
        if word in low:
            return label
    return (style or "").strip().lower()


def _shown_slots(offers: list[dict]) -> tuple[list[dict], str]:
    """Los huecos que van en el mensaje. Domicilio primero."""
    mobile: list[dict] = []
    shop: list[dict] = []
    for item in offers:
        if item.get("mobile") and not mobile:
            mobile = list(item["mobile"])
        if item.get("shop") and not shop:
            shop = list(item["shop"])
    if mobile:
        return mobile, "domicilio"
    return shop, "sucursal"


def _schedule_from_offers(offers: list[dict], zipcode: str, lang: str = "es") -> str:
    """Precio de cada versión y los horarios de la misma consulta. Sin inventar huecos."""
    grouped: list[dict] = []
    for item in offers:
        name = _style_name(str(item.get("style") or ""))
        price = int(item.get("price") or 0)
        if price <= 0:
            continue
        bucket = next((row for row in grouped if row["price"] == price), None)
        if bucket is None:
            grouped.append({"price": price, "names": [name] if name else []})
        elif name and name not in bucket["names"]:
            bucket["names"].append(name)
    if not grouped:
        return ""
    options, mode = _shown_slots(offers)
    return oferta.texto(
        [(row["price"], row["names"]) for row in grouped], options, zipcode,
        taller=mode != "domicilio", lang=lang,
    )


def _seal_text(offers: list[dict], zipcode: str, lang: str = "es") -> str:
    """Pegamento: el vidrio se queda. Salen los horarios, sin precio de parabrisas nuevo."""
    options, mode = _shown_slots(offers)
    inicio = legacy._t(
        lang,
        "Tu vidrio se queda. Lo sellamos para que no entre agua.",
        "You keep your glass. We reseal it so no water gets in.",
    )
    return oferta.texto([], options, zipcode, taller=mode != "domicilio", lang=lang, inicio=inicio)


def _send_seal(psid: str, name: str, vehicle: dict, zipcode: str, moment: datetime) -> bool:
    if _heritage_paused():
        log.info("zip watch pausa sello psid=%s", psid)
        return False
    before = legacy.get_lead(psid) or {}
    if _owner_locked(before) or _quote_busy(before, moment):
        return False
    make_key = str(vehicle.get("make") or "").strip().lower()
    model = str(vehicle.get("model") or "").strip() or _PROBE_MODEL.get(make_key, "")
    year = str(vehicle.get("year") or "").strip()
    if not (year and make_key and model):
        return False
    legacy.upsert_lead(psid, slots_error=_QUOTE_LOCK, slots_fetched_at=moment.isoformat())
    legacy.claim_thread(psid)
    try:
        offers = heritage_priced_offers(year, vehicle["make"], model, zipcode)
    except Exception:
        log.exception("zip watch sello %s", psid)
        legacy.upsert_lead(psid, slots_error="")
        return False
    text = _seal_text(offers, zipcode, legacy._client_lang(legacy.get_lead(psid), "", psid=psid))
    if not oferta.es_oferta(text) and "no hay cupo" not in text.lower():
        legacy.upsert_lead(psid, slots_error="")
        return False
    options, mode = _shown_slots(offers)
    legacy.upsert_lead(
        psid,
        name=name,
        year=year,
        make=vehicle["make"],
        model=str(vehicle.get("model") or ""),
        zip=zipcode,
        service_mode=mode or "domicilio",
        slots_json=json.dumps(options, ensure_ascii=False) if options else "",
        slots_fetched_at=datetime.now(timezone.utc).isoformat(),
    )
    legacy.claim_thread(psid)
    if not legacy.send_msg(psid, text):
        log.info("zip watch sello no salio psid=%s", psid)
        legacy.upsert_lead(psid, slots_error="")
        return False
    legacy.append_hist(psid, "assistant", text)
    legacy.upsert_lead(psid, bot_muted="1", stage="agente", slots_error="horario_enviado")
    cierre.tras_oferta(psid, text)
    log.info("zip watch sello psid=%s zip=%s", psid, zipcode)
    return True


def _send_priced(psid: str, cust: dict, vehicle: dict, zipcode: str, back: bool, moment: datetime) -> bool:
    """Una consulta y el mensaje. Sin volver a cotizar por otro camino."""
    if _heritage_paused():
        log.info("zip watch pausa psid=%s", psid)
        return False
    legacy.upsert_lead(
        psid,
        slots_error=_QUOTE_LOCK,
        slots_fetched_at=moment.isoformat(),
    )
    legacy.claim_thread(psid)
    log.info(
        "zip watch consulta %s %s %s %s zip=%s",
        psid,
        vehicle["year"],
        vehicle["make"],
        vehicle["model"],
        zipcode,
    )
    try:
        offers = heritage_priced_offers(
            vehicle["year"], vehicle["make"], vehicle["model"], zipcode,
            "back" if back else "windshield",
        )
    except Exception:
        log.exception("zip watch consulta %s", psid)
        legacy.upsert_lead(psid, slots_error="")
        return False
    if not offers and "sport trac" in str(vehicle.get("model") or "").lower():
        log.info("zip watch sport trac vacio psid=%s", psid)
        try:
            offers = heritage_priced_offers(
                vehicle["year"], vehicle["make"], "Explorer", zipcode,
                "back" if back else "windshield",
            )
        except Exception:
            log.exception("zip watch explorer %s", psid)
            offers = []
        if offers:
            vehicle = dict(vehicle)
            vehicle["model"] = "Explorer"
    if not offers:
        peeked = {}
        try:
            peeked = heritage_offer(
                vehicle["year"], vehicle["make"], vehicle["model"], zipcode,
                "back" if back else "windshield",
            )
        except Exception:
            log.exception("zip watch zip %s", psid)
        if peeked.get("invalidZip"):
            return _invalid_zip(psid, cust, vehicle, zipcode)
        log.info("zip watch sin consulta psid=%s zip=%s", psid, zipcode)
        legacy.upsert_lead(psid, slots_error="")
        return False
    legacy.upsert_lead(
        psid,
        name=(cust.get("name") or "").strip(),
        year=vehicle["year"],
        make=vehicle["make"],
        model=vehicle["model"],
        zip=zipcode,
        service_mode="domicilio",
        quoted_price="",
        slots_json="",
        slot_id="",
        slot_date="",
        slot_time="",
        slots_error=_QUOTE_LOCK,
    )
    text = _schedule_from_offers(offers, zipcode, legacy._client_lang(legacy.get_lead(psid), "", psid=psid))
    if back and "$" in text and oferta.es_oferta(text):
        text = legacy._t(legacy._client_lang(legacy.get_lead(psid), "", psid=psid), "Vidrio de atrás: ", "Back glass: ") + text
    low = (text or "").lower()
    ready = (
        "$" in (text or "")
        and zipcode in (text or "")
        and "vin" not in low
        and "safelite" not in low
        and (oferta.es_oferta(low) or "no hay cupo" in low)
    )
    if not ready:
        legacy.upsert_lead(psid, slots_error="")
        return False
    options, mode = _shown_slots(offers)
    if options:
        legacy.upsert_lead(
            psid,
            slots_json=json.dumps(options, ensure_ascii=False),
            slots_fetched_at=datetime.now(timezone.utc).isoformat(),
            service_mode=mode,
        )
    if _history_has_schedule(psid, zipcode):
        legacy.upsert_lead(psid, bot_muted="1", stage="agente", slots_error="horario_enviado")
        log.info("zip watch ya estaba psid=%s zip=%s", psid, zipcode)
        return False
    fresh = legacy.get_lead(psid) or {}
    if str(fresh.get("slots_error") or "").startswith("horario_enviado"):
        # Mientras se cotizaba, el precio ya salio por el otro camino (el flujo
        # del webhook). No se manda dos veces el mismo precio al cliente.
        legacy.upsert_lead(psid, bot_muted="1", stage="agente", slots_error="horario_enviado")
        log.info("zip watch ya salio por otro camino psid=%s zip=%s", psid, zipcode)
        return False
    if not legacy.send_msg(psid, text):
        log.info("zip watch no salio psid=%s zip=%s", psid, zipcode)
        # 551: Facebook no entrega. No se vuelve a cotizar cada 20 segundos.
        if legacy.outside_window(psid):
            legacy.upsert_lead(psid, slots_error="no_disponible")
        else:
            legacy.upsert_lead(psid, slots_error="")
        return False
    if oferta.es_oferta(low):
        prices = {int(item.get("price") or 0) for item in offers if int(item.get("price") or 0) > 0}
        fields = {"bot_muted": "1", "stage": "agente", "slots_error": "horario_enviado"}
        if len(prices) == 1:
            fields["quoted_price"] = f"safelite:{next(iter(prices))}"
        legacy.upsert_lead(psid, **fields)
    else:
        legacy.upsert_lead(psid, bot_muted="0", stage="calificando", slots_error="sin_ventanas_dicho")
    legacy.append_hist(psid, "user", zipcode)
    legacy.append_hist(psid, "assistant", text)
    cierre.tras_oferta(psid, text)
    log.info("zip watch horario psid=%s zip=%s", psid, zipcode)
    return True


def _offer_conv(conv: dict, moment: datetime) -> bool:
    """Si el hilo tiene código y auto, toma el chat y manda precio y horarios."""
    parts = ((conv.get("participants") or {}).get("data")) or []
    cust = next((p for p in parts if str(p.get("id")) != str(PAGE_ID)), None)
    if not cust:
        return False
    psid = str(cust.get("id"))
    if psid in KEEP_MUTED or not legacy.is_real_messenger_psid(psid):
        return False
    if legacy.outside_window(psid):
        return False
    messages = ((conv.get("messages") or {}).get("data")) or []
    if _has_schedule(messages, PAGE_ID) or _history_has_any_schedule(psid):
        return False
    blob = "\n".join(
        (m.get("message") or "")
        for m in _mensajes_del_pedido(messages, PAGE_ID)
        if str((m.get("from") or {}).get("id") or "") != str(PAGE_ID)
    )
    back = _back_glass(blob)
    if _rear_only(blob) and not back:
        _tell_rear(psid, (cust.get("name") or "").strip())
        return False
    zipcode = pending_zip(messages, PAGE_ID, moment)
    if not zipcode or _history_has_schedule(psid, zipcode):
        return False
    vehicle = _vehicle(psid, messages, PAGE_ID)
    if _SEAL_RE.search(blob) and vehicle.get("year") and vehicle.get("make"):
        return _send_seal(psid, (cust.get("name") or "").strip(), vehicle, zipcode, moment)
    if not (vehicle["year"] and vehicle["make"] and vehicle["model"]):
        log.info(
            "zip watch falta psid=%s %s %s %s zip=%s",
            psid,
            vehicle.get("year") or "-",
            vehicle.get("make") or "-",
            vehicle.get("model") or "-",
            zipcode,
        )
        return False
    before = legacy.get_lead(psid) or {}
    err = str(before.get("slots_error") or "")
    if err.startswith("zip_invalido:"):
        bad = err.split(":", 1)[1].strip()
        if zipcode and zipcode != bad:
            legacy.upsert_lead(psid, slots_error="", zip=zipcode)
            before = legacy.get_lead(psid) or before
            before["slots_error"] = ""
    if _owner_locked(before) or _quote_busy(before, moment):
        log.info("zip watch cerrado psid=%s %s", psid, before.get("slots_error") or "ocupado")
        return False
    # Meta no alcanza a decir "desde $210" ni "anotado" mientras sale el precio.
    legacy.claim_thread(psid)
    with _busy_guard:
        if psid in _busy_psids:
            return False
        _busy_psids.add(psid)
    try:
        return _send_priced(psid, cust, vehicle, zipcode, back, moment)
    finally:
        with _busy_guard:
            _busy_psids.discard(psid)


def hydrate_lead_from_thread(psid: str) -> None:
    """Si el lead no tiene el carro o el código, los saca del hilo antes de preguntar."""
    if not legacy.is_real_messenger_psid(psid):
        return
    lead = legacy.get_lead(psid) or {}
    if legacy._has_vehicle(lead) and legacy._lead_zip(lead) and (lead.get("model") or "").strip():
        # Igual se relee el hilo: un F-150 guardado de una lista no pisa lo que el cliente dijo.
        pass
    try:
        data = _get(
            f"/me/conversations?user_id={psid}&fields=updated_time,participants,"
            "messages.limit(30){message,from,created_time}"
        )
    except Exception:
        log.exception("hidratar %s", psid)
        return
    if data.get("error") or not (data.get("data") or []):
        return
    conv = data["data"][0]
    messages = ((conv.get("messages") or {}).get("data")) or []
    parts = ((conv.get("participants") or {}).get("data")) or []
    cust = next((p for p in parts if str(p.get("id")) != str(PAGE_ID)), None)
    vehicle = _vehicle(psid, messages, PAGE_ID)
    zipcode = ""
    newest_at = None
    for msg in messages:
        if str((msg.get("from") or {}).get("id") or "") == str(PAGE_ID):
            continue
        z = (legacy._extract_zip(msg.get("message") or "") or "").strip()
        when = _parse_time(msg.get("created_time"))
        if re.fullmatch(r"\d{5}", z) and (newest_at is None or (when and when >= newest_at)):
            zipcode = z
            newest_at = when or newest_at
    fields = {}
    for key in ("year", "make", "model"):
        val = str(vehicle.get(key) or "").strip()
        # Carro nuevo sin año: se borra el año viejo para que el bot lo pregunte.
        if (val or vehicle.get("model")) and val != str(lead.get(key) or "").strip():
            fields[key] = val
    if zipcode and zipcode != (legacy._lead_zip(lead) or ""):
        fields["zip"] = zipcode
    name = ((cust or {}).get("name") or "").strip()
    if name and not (lead.get("name") or "").strip():
        fields["name"] = name
    if fields:
        legacy.upsert_lead(psid, **fields)
        log.info(
            "hidratar %s %s %s %s zip=%s",
            psid,
            fields.get("year") or lead.get("year") or "-",
            fields.get("make") or lead.get("make") or "-",
            fields.get("model") or lead.get("model") or "-",
            fields.get("zip") or legacy._lead_zip(lead) or "-",
        )


def offer_zip_from_inbox(psid: str) -> bool:
    """El cliente mandó un código. Se toma el chat y salen los horarios."""
    if not legacy.is_real_messenger_psid(psid):
        return False
    try:
        data = _get(
            f"/me/conversations?user_id={psid}&fields=updated_time,participants,"
            "messages.limit(30){message,from,created_time}"
        )
    except Exception:
        log.exception("zip ahora %s", psid)
        return False
    if data.get("error"):
        err = data["error"]
        log.warning("zip ahora graph %s %s", err.get("code"), err.get("error_subcode"))
        return False
    convs = data.get("data") or []
    if not convs:
        return False
    return _offer_conv(convs[0], datetime.now(timezone.utc))


def catch_missed_zips(now: datetime | None = None) -> int:
    """Manda precio y horarios de los ZIP que el webhook no contestó."""
    moment = now or datetime.now(timezone.utc)
    try:
        data = _get(
            "/me/conversations?fields=updated_time,participants,"
            "messages.limit(30){message,from,created_time}&limit=20"
        )
    except Exception:
        log.exception("zip watch graph")
        return 0
    if data.get("error"):
        err = data["error"]
        log.warning("zip watch graph %s %s", err.get("code"), err.get("error_subcode"))
        return 0
    convs = data.get("data") or []
    log.info("zip watch ciclo %s", len(convs))
    sent = 0
    for conv in convs:
        if sent >= _MAX_SENDS:
            break
        updated = _parse_time(conv.get("updated_time"))
        if updated and moment - updated > LOOKBACK:
            break
        if _offer_conv(conv, moment):
            sent += 1
    sent += _ask_for_missing_zips(convs, moment)
    return sent


def _loop() -> None:
    while True:
        try:
            catch_missed_zips()
        except Exception:
            log.exception("zip watch")
        time.sleep(_CHECK_SECONDS)


def start_zip_watch() -> None:
    global _started
    if _started:
        return
    _started = True
    log.info("zip watch cada %s s", _CHECK_SECONDS)
    threading.Thread(target=_loop, name="zip-watch", daemon=True).start()
