"""
Agente de ventas Messenger + reserva Safelite.
Un solo archivo: chatea, pide solo lo necesario, agenda y guarda en citas.txt
"""
from __future__ import annotations

import os
import re
import json
import hmac
import hashlib
import base64
import sqlite3
import logging
import time
import difflib
from datetime import date, timedelta, datetime
from pathlib import Path
from contextlib import contextmanager
import httpx
from dotenv import load_dotenv

from app.safelite import (
    safelite_zip,
    safelite_vehicle,
    safelite_parts,
    safelite_slots,
    safelite_shop_slots,
    safelite_book,
    safelite_quote,
    flatten_slots,
    heritage_offer,
)

from app.vehicle_norm import normalize_vehicle
from app.zip_norm import extract_zip as zip_extract, find_vin, resolve_zip, strip_vin_text
from app.vehicle_norm import MAKE_ALIASES as _MAKE_ALIASES
from app.vehicle_norm import _strip_accents
from app.vehicle_words import (
    COMUNES as _COMUNES,
    MARCAS as _MARCAS_RARAS,
    carro_sin_marca as _carro_sin_marca,
    ano_incompleto as _ano_incompleto,
    es_aviso as _es_aviso,
    modelo_raro as _modelo_raro,
    normalizar as _normalizar_carro,
    puede_ser_modelo as _puede_ser_modelo,
)
from app import oferta, vehicle_catalog
from app.faq_extra import detectar as _faq_extra_detectar
from app.vehicle_disambig import (
    candidatos_mostrados as _veh_candidatos_mostrados,
    parse_respuesta as _veh_parse_respuesta,
    pregunta as _veh_pregunta,
)
from app.slot_choice import (
    MAX_OPCIONES as SLOT_MAX_OPCIONES,
    es_flexible as _es_flexible,
    es_afirmacion as _es_afirmacion,
    opciones_mostradas as _opciones_mostradas,
    parse_natural as _slot_parse_natural,
    lista_numerada as _lista_numerada,
    parse_choice as _parse_num_choice,
    ventanas_unicas as _ventanas_unicas,
)
from app.llm_extract import (
    extract_location as llm_extract_location,
    extract_vehicle as llm_extract_vehicle,
)

from app.paths import base_dir as _base_dir, data_dir as _data_dir

# El .env vive en la carpeta del programa.
load_dotenv(_base_dir() / ".env")
load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
# app.log tenia el PAGE_ACCESS_TOKEN en texto plano (va en la query string de
# la Graph API). Se instala despues de load_dotenv para conocer los valores.
from app.log_filter import instalar as _instalar_filtro_secretos  # noqa: E402

_instalar_filtro_secretos()
log = logging.getLogger("agente")

BASE = _base_dir()
DATA = _data_dir()
DB = DATA / "leads.db"
CITAS = DATA / "citas.txt"  # notepad de citas activas / log
CITAS_DONE = DATA / "citas_finalizadas.txt"  # archivo aparte de citas terminadas
NM_FILE = DATA / "nm.txt"       # telefonos para la web (1 por linea)
EMAIL_FILE = DATA / "email.txt" # emails para la web (1 por linea)

GRAPH = "https://graph.facebook.com/v21.0"

PRECIO = os.getenv("PRECIO", "210")
NEGOCIO = os.getenv("NEGOCIO_NOMBRE", "Parabrisas solution")


# ---------------------------------------------------------------------------
# DB minima: vive en dbstore.py; se importa de vuelta para no tocar a nadie
# ---------------------------------------------------------------------------
from .dbstore import (  # noqa: E402,F401
    _LEAD_COLS,
    append_hist,
    assign_pool,
    bind_pool_work_order,
    db,
    free_pool_for_lead,
    get_lead,
    get_setting,
    history,
    init_db,
    is_real_messenger_psid,
    list_leads,
    note,
    parse_utc,
    pool_status,
    set_setting,
    sync_pool_files,
    upsert_lead,
)


def messenger_status() -> dict:
    tok = _token()
    if not tok:
        return {"ok": False, "pagina": None, "error": "PAGE_ACCESS_TOKEN vacio"}
    try:
        # debug_token es la forma confiable (no exige pages_read_engagement)
        r = httpx.get(
            f"{GRAPH}/debug_token",
            params=_graph_params(input_token=tok),
            timeout=12,
            trust_env=False,
        )
        # si falla por appsecret_proof, reintenta sin (token-only)
        if r.status_code >= 400 and "appsecret_proof" in r.text:
            r = httpx.get(
                f"{GRAPH}/debug_token",
                params={"input_token": tok, "access_token": tok},
                timeout=12,
                trust_env=False,
            )
        data = (r.json() or {}).get("data") or {}
        if data.get("is_valid") and data.get("type") == "PAGE":
            scopes = data.get("scopes") or []
            ok_msg = "pages_messaging" in scopes
            return {
                "ok": ok_msg,
                "pagina": f"Page {data.get('profile_id')}",
                "page_id": data.get("profile_id"),
                "scopes": scopes,
                "error": None if ok_msg else "Falta pages_messaging",
            }
        # fallback /me
        r2 = httpx.get(f"{GRAPH}/me", params=_graph_params(fields="id,name"), timeout=12, trust_env=False)
        if r2.status_code == 200:
            j = r2.json()
            return {"ok": True, "pagina": j.get("name"), "page_id": j.get("id")}
        err = (r.json() if r.status_code >= 400 else r2.json())
        return {"ok": False, "pagina": None, "error": str(err)[:160]}
    except Exception as e:
        return {"ok": False, "pagina": None, "error": str(e)}
# ---------------------------------------------------------------------------
# Messenger (Graph API + appsecret_proof si Meta lo exige)
# ---------------------------------------------------------------------------
def _token() -> str:
    return (os.getenv("PAGE_ACCESS_TOKEN") or "").strip()


def _app_secret() -> str:
    return (os.getenv("APP_SECRET") or "").strip()


def _graph_params(**extra) -> dict:
    """Params para Graph. Si hay APP_SECRET, manda appsecret_proof (Meta 'Require App Secret')."""
    tok = _token()
    params = {"access_token": tok}
    secret = _app_secret()
    if secret and tok:
        params["appsecret_proof"] = hmac.new(
            secret.encode("utf-8"),
            tok.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
    params.update({k: v for k, v in extra.items() if v is not None})
    return params


# Facebook 551 / 1545041: no se le puede escribir (no está disponible). No se reintenta cada 20s.
_outside_window: set[str] = set()


def outside_window(psid: str) -> bool:
    return str(psid) in _outside_window


def clear_outside_window(psid: str) -> None:
    _outside_window.discard(str(psid))


def note_closed_window(psid: str, body: str) -> None:
    if "1545041" in (body or "") or "(#551)" in (body or ""):
        _outside_window.add(str(psid))


def _quote_text(text: str) -> bool:
    """Precio con horarios, o precio y sin cupo. Eso es lo que toma el chat."""
    low = (text or "").lower()
    return "$" in (text or "") and (oferta.es_oferta(low) or "no hay cupo" in low)


INBOX_APP_ID = "263902037430900"


def release_to_inbox(psid: str) -> bool:
    """Devuelve el chat a la bandeja después del horario, para que la IA de Meta no siga."""
    if not re.fullmatch(r"\d{5,}", str(psid)):
        return False
    try:
        r = httpx.post(
            f"{GRAPH}/me/pass_thread_control",
            params=_graph_params(),
            json={
                "recipient": {"id": str(psid)},
                "target_app_id": INBOX_APP_ID,
                "metadata": "horario_enviado",
            },
            timeout=20,
            trust_env=False,
        )
    except Exception:
        log.exception("pass inbox %s", psid)
        return False
    if r.status_code < 400:
        log.info("pass inbox ok psid=%s", psid)
        return True
    log.info("pass inbox fail psid=%s %s", psid, r.text[:180])
    return False


def claim_thread(psid: str) -> bool:
    """Pide el chat que tiene la IA de Meta, para poder mandar el horario."""
    if not re.fullmatch(r"\d{5,}", str(psid)):
        return False
    body = {"recipient": {"id": str(psid)}, "metadata": "horario"}
    for edge in ("take_thread_control", "request_thread_control"):
        try:
            r = httpx.post(
                f"{GRAPH}/me/{edge}",
                params=_graph_params(),
                json=body,
                timeout=20,
                trust_env=False,
            )
        except Exception:
            log.exception("thread %s", edge)
            continue
        if r.status_code < 400:
            log.info("thread %s ok psid=%s", edge, psid)
            return True
        err = {}
        try:
            err = (r.json() or {}).get("error") or {}
        except Exception:
            err = {}
        log.info(
            "thread %s fail psid=%s code=%s sub=%s",
            edge,
            psid,
            err.get("code"),
            err.get("error_subcode"),
        )
    return False


def _post_msg(psid: str, text: str) -> httpx.Response:
    return httpx.post(
        f"{GRAPH}/me/messages",
        params=_graph_params(),
        json={
            "recipient": {"id": str(psid)},
            "messaging_type": "RESPONSE",
            "message": {"text": text[:1900]},
        },
        timeout=20,
        trust_env=False,
    )


def _other_app_owns(response: httpx.Response) -> bool:
    try:
        err = (response.json() or {}).get("error") or {}
    except Exception:
        return False
    return err.get("error_subcode") == 2018300 or (
        err.get("code") == 10 and "controlando" in str(err.get("message") or "").lower()
    )


def send_msg(psid: str, text: str, *, _retry: bool = True) -> bool:
    text = oferta.sobrio(text)
    if not text:
        return False
    # Solo PSIDs reales de Messenger (evita test_local)
    if not re.fullmatch(r"\d{5,}", str(psid)):
        log.info("send skip non-messenger psid=%s", psid)
        return False
    try:
        # El horario le quita el chat a la IA de Meta y sale de una vez.
        if _retry and _quote_text(text):
            claim_thread(psid)
        r = _post_msg(psid, text)
        if r.status_code < 400:
            # El chat se queda aquí hasta que llegue el teléfono.
            # Soltarlo enseguida deja el "ok" en la bandeja y Facebook no deja contestar.
            return True
        if _retry and _other_app_owns(r):
            claim_thread(psid)
            return send_msg(psid, text, _retry=False)
        log.error("send fail %s %s", psid, r.text[:300])
        note_closed_window(psid, r.text or "")
        return False
    except Exception as e:
        log.error("send exc %s", e)
        return False


def typing(psid: str, on: bool = True):
    if not re.fullmatch(r"\d{5,}", str(psid)):
        return
    try:
        httpx.post(
            f"{GRAPH}/me/messages",
            params=_graph_params(),
            json={
                "recipient": {"id": str(psid)},
                "sender_action": "typing_on" if on else "typing_off",
            },
            timeout=10,
            trust_env=False,
        )
    except Exception:
        pass


def user_name(psid: str) -> str | None:
    if not re.fullmatch(r"\d{5,}", str(psid)):
        return None
    try:
        r = httpx.get(
            f"{GRAPH}/{psid}",
            params=_graph_params(fields="first_name"),
            timeout=10,
            trust_env=False,
        )
        if r.status_code >= 400:
            return None
        return r.json().get("first_name")
    except Exception:
        return None


def parse_signed_request(signed_request: str, secret: str) -> dict | None:
    """Decodifica signed_request de Meta (data deletion / login)."""
    try:
        encoded_sig, payload = signed_request.split(".", 1)
        def b64(s: str) -> bytes:
            s += "=" * (-len(s) % 4)
            return base64.urlsafe_b64decode(s.encode("utf-8"))
        sig = b64(encoded_sig)
        data = json.loads(b64(payload))
        expected = hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).digest()
        if not hmac.compare_digest(sig, expected):
            return None
        return data
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Validacion de direccion (Google Maps + fallbacks) — sin dir buena, la API
# de slots/book no agarra bien la ruta. Safelite API vive en safelite.py
# ---------------------------------------------------------------------------
def _maps_api_key() -> str:
    return (
        os.getenv("GOOGLE_MAPS_API_KEY")
        or os.getenv("GOOGLE_GEOCODING_API_KEY")
        or os.getenv("GOOGLE_API_KEY")
        or ""
    ).strip()


def _compose_address_query(lead: dict, extra: str = "") -> str:
    parts = []
    if extra and extra.strip():
        parts.append(extra.strip())
    for k in ("address", "city", "state", "zip"):
        v = (lead.get(k) or "").strip()
        if v and v not in " ".join(parts):
            parts.append(v)
    q = ", ".join(parts)
    if q and "usa" not in q.lower() and "united states" not in q.lower():
        q = q + ", USA"
    return q


def _geocode_google(query: str) -> dict | None:
    key = _maps_api_key()
    if not key or not query:
        return None
    try:
        r = httpx.get(
            "https://maps.googleapis.com/maps/api/geocode/json",
            params={
                "address": query,
                "key": key,
                "components": "country:US",
                "language": "en",
            },
            timeout=15,
            trust_env=False,
        )
        if r.status_code != 200:
            log.warning("google geocode http %s %s", r.status_code, r.text[:200])
            return None
        data = r.json() or {}
        status = data.get("status")
        if status != "OK" or not data.get("results"):
            log.info("google geocode status=%s query=%r", status, query[:80])
            return None
        best = data["results"][0]
        comps = {c["types"][0]: c for c in best.get("address_components") or [] if c.get("types")}
        # index by all types
        by_type: dict[str, dict] = {}
        for c in best.get("address_components") or []:
            for t in c.get("types") or []:
                by_type[t] = c

        def comp(*types, short=False):
            for t in types:
                if t in by_type:
                    return (by_type[t].get("short_name") if short else by_type[t].get("long_name")) or ""
            return ""

        street_num = comp("street_number")
        route = comp("route")
        street = f"{street_num} {route}".strip() if (street_num or route) else ""
        city = (
            comp("locality")
            or comp("sublocality")
            or comp("neighborhood")
            or comp("administrative_area_level_2")
        )
        state = comp("administrative_area_level_1", short=True)
        zipc = comp("postal_code")
        loc = (best.get("geometry") or {}).get("location") or {}
        loc_type = (best.get("geometry") or {}).get("location_type") or ""
        partial = bool(best.get("partial_match"))
        # PRECISION: necesitamos calle+numero real para Safelite mobile
        precise = bool(street_num and route and zipc) and loc_type in (
            "ROOFTOP",
            "RANGE_INTERPOLATED",
            "GEOMETRIC_CENTER",
        )
        if not street_num:
            precise = False
        return {
            "provider": "google",
            "formatted": best.get("formatted_address") or query,
            "address": street or (best.get("formatted_address") or "").split(",")[0],
            "city": city,
            "state": state,
            "zip": zipc,
            "lat": str(loc.get("lat") or ""),
            "lng": str(loc.get("lng") or ""),
            "location_type": loc_type,
            "partial_match": partial,
            "precise": precise and not partial,
            "place_id": best.get("place_id") or "",
        }
    except Exception:
        log.exception("google geocode")
        return None


def _geocode_census(query: str) -> dict | None:
    """Fallback gratis USA (Census Bureau) — sin API key."""
    if not query:
        return None
    try:
        r = httpx.get(
            "https://geocoding.geo.census.gov/geocoder/locations/onelineaddress",
            params={
                "address": query,
                "benchmark": "Public_AR_Current",
                "format": "json",
            },
            timeout=15,
            trust_env=False,
        )
        if r.status_code != 200:
            return None
        matches = (
            ((r.json() or {}).get("result") or {}).get("addressMatches") or []
        )
        if not matches:
            return None
        m = matches[0]
        comps = m.get("addressComponents") or {}
        matched = (m.get("matchedAddress") or "").strip()
        # matchedAddress ya trae "7219 HEIRLOOM LN, INMAN, SC, 29349" — usar eso
        street = matched.split(",")[0].strip() if matched else ""
        if not street:
            name = " ".join(
                x for x in [
                    comps.get("preDirection") or "",
                    comps.get("streetName") or "",
                    comps.get("suffixType") or "",
                    comps.get("suffixDirection") or "",
                ]
                if x
            ).strip()
            # NO uses fromAddress/toAddress solos: son rangos, no el numero exacto
            street = name
        coords = m.get("coordinates") or {}
        zipc = (comps.get("zip") or "")[:5]
        has_num = bool(re.search(r"^\d{1,6}\b", street))
        return {
            "provider": "census",
            "formatted": matched or query,
            "address": street,
            "city": comps.get("city") or "",
            "state": comps.get("state") or "",
            "zip": zipc,
            "lat": str(coords.get("y") or ""),
            "lng": str(coords.get("x") or ""),
            "location_type": "census",
            "partial_match": False,
            "precise": bool(has_num and street and zipc),
            "place_id": "",
        }
    except Exception:
        log.exception("census geocode")
        return None


def _geocode_nominatim(query: str) -> dict | None:
    """Fallback OSM (rate-limit amable)."""
    if not query:
        return None
    try:
        r = httpx.get(
            "https://nominatim.openstreetmap.org/search",
            params={
                "q": query,
                "format": "json",
                "addressdetails": 1,
                "limit": 1,
                "countrycodes": "us",
            },
            headers={"User-Agent": "agente-ventas-parabrisas/1.0"},
            timeout=15,
            trust_env=False,
        )
        if r.status_code != 200 or not r.json():
            return None
        best = r.json()[0]
        a = best.get("address") or {}
        num = a.get("house_number") or ""
        road = a.get("road") or a.get("pedestrian") or ""
        street = f"{num} {road}".strip()
        city = a.get("city") or a.get("town") or a.get("village") or a.get("hamlet") or ""
        state = a.get("state") or ""
        # state short if possible
        zipc = (a.get("postcode") or "")[:5]
        return {
            "provider": "nominatim",
            "formatted": best.get("display_name") or query,
            "address": street or (best.get("display_name") or "").split(",")[0],
            "city": city,
            "state": state,
            "zip": zipc,
            "lat": str(best.get("lat") or ""),
            "lng": str(best.get("lon") or ""),
            "location_type": best.get("type") or "",
            "partial_match": False,
            "precise": bool(num and road and zipc),
            "place_id": str(best.get("place_id") or ""),
        }
    except Exception:
        log.exception("nominatim geocode")
        return None


def geocode_address(query: str) -> dict | None:
    """Geocodifica direccion USA.

    Orden:
    1) Google Geocoding si hay GOOGLE_MAPS_API_KEY (mas preciso; free tier de Google)
    2) Census USA (gratis, sin key)
    3) OpenStreetMap Nominatim (gratis, sin key)

    Prefiere resultados precise=True; si solo hay parcial, usa el mejor.
    """
    q = (query or "").strip()
    if not q:
        return None

    providers = []
    if _maps_api_key():
        providers.append(_geocode_google)
    providers.extend((_geocode_census, _geocode_nominatim))

    best_partial = None
    for fn in providers:
        hit = fn(q)
        if not hit or not (hit.get("zip") or hit.get("address")):
            continue
        if hit.get("precise"):
            log.info(
                "geocode ok provider=%s precise=True q=%r → %s",
                hit.get("provider"),
                q[:70],
                (hit.get("formatted") or "")[:90],
            )
            return hit
        if best_partial is None:
            best_partial = hit

    if best_partial:
        log.info(
            "geocode ok provider=%s precise=False q=%r → %s",
            best_partial.get("provider"),
            q[:70],
            (best_partial.get("formatted") or "")[:90],
        )
        return best_partial

    log.info("geocode fail q=%r", q[:80])
    return None


def is_bot_muted(lead: dict | None) -> bool:
    """Si True, el bot NO debe contestar mas (paso a agente humano)."""
    if not lead:
        return False
    if str(lead.get("bot_muted") or "").strip() in ("1", "true", "yes", "si", "sí"):
        return True
    stage = (lead.get("stage") or "").strip().lower()
    return stage in ("agente", "handoff", "humano", "humano_pendiente")


def handoff_to_human(psid: str, reason: str = "") -> str:
    """
    Un solo mensaje de cortesia y silencia el bot para ese lead.
    El humano contesta desde la bandeja de la pagina.
    """
    msg = "Con gusto. Dame un momento, te atiende alguien de aquí."
    note_txt = (
        f"[{datetime.now().isoformat()}] HANDOFF humano psid={psid} "
        f"reason={reason or '-'} — bot silenciado"
    )
    note(note_txt)
    prev = get_lead(psid) or {}
    admin = (prev.get("admin_note") or "").strip()
    admin2 = (admin + "\n" if admin else "") + note_txt
    upsert_lead(
        psid,
        stage="agente",
        bot_muted="1",
        slots_error=(reason or prev.get("slots_error") or "")[:200],
        admin_note=admin2[:2000],
    )
    log.warning("HANDOFF psid=%s reason=%s", psid, reason)
    return msg


def validate_and_normalize_address(psid: str, lead: dict, raw_hint: str = "") -> dict:
    """
    Valida la direccion del lead en mapas y la normaliza para Safelite.

    return: {
      status: 'ok' | 'need_more' | 'fail' | 'empty',
      gaps: [...],
      client_hint: str,   # que pedirle al cliente (simple)
      geo: dict|None,
    }
    """
    lead = lead or {}
    # si ya esta ok y no cambio la dir, reusar
    if (lead.get("address_verified") or "") == "ok" and lead.get("zip") and lead.get("address"):
        if not raw_hint or raw_hint.strip().lower() in (lead.get("address") or "").lower():
            return {"status": "ok", "gaps": [], "client_hint": "", "geo": None}

    # sin material de direccion
    gaps0 = _address_gaps(lead)
    has_any = bool(
        (lead.get("address") or "").strip()
        or (lead.get("zip") or "").strip()
        or (lead.get("city") or "").strip()
        or (raw_hint or "").strip()
    )
    if not has_any:
        return {
            "status": "empty",
            "gaps": [],
            "client_hint": "me pasas tu direccion?",
            "geo": None,
        }

    # si falta calle/numero obvio, no gastes geocode todavia
    addr = (lead.get("address") or raw_hint or "").strip()
    if not re.search(r"\d{1,6}", addr) and not (lead.get("zip") and len(addr) > 10):
        return {
            "status": "need_more",
            "gaps": ["calle_y_numero"],
            "client_hint": "me pasas la calle con el numero?",
            "geo": None,
        }

    query = _compose_address_query(lead, raw_hint)
    geo = geocode_address(query)
    # reintento solo con address+zip si fallo
    if not geo and lead.get("address") and lead.get("zip"):
        geo = geocode_address(f"{lead.get('address')}, {lead.get('zip')}, USA")
    # tercer intento: solo el texto crudo del cliente
    if not geo and (raw_hint or "").strip():
        geo = geocode_address(f"{raw_hint.strip()}, USA")

    if not geo:
        upsert_lead(psid, address_verified="fail")
        return {
            "status": "fail",
            "gaps": ["direccion"],
            # corto: no spamear listas largas
            "client_hint": "no me quedo clara la direccion, me la pasas de nuevo? calle y codigo postal",
            "geo": None,
        }

    # aplicar normalizacion
    street = (geo.get("address") or "").strip()
    city = (geo.get("city") or lead.get("city") or "").strip()
    state = (geo.get("state") or lead.get("state") or "").strip()
    zipc = (geo.get("zip") or lead.get("zip") or "").strip()[:5]
    precise = bool(geo.get("precise"))

    # state a 2 letras si viene largo
    if state and len(state) > 2:
        # si es nombre largo de census/nominatim, dejalo; Safelite prefiere 2 letras
        pass

    fields = {
        "address": street or (lead.get("address") or ""),
        "city": city,
        "state": state,
        "zip": zipc,
        "lat": geo.get("lat") or "",
        "lng": geo.get("lng") or "",
        "address_formatted": geo.get("formatted") or "",
        "address_verified": "ok" if precise and zipc else "partial",
    }
    upsert_lead(psid, **fields)

    if not precise or not zipc:
        # pedi solo lo que falte
        g = []
        if not re.search(r"\d{1,6}", street or ""):
            g.append("calle_y_numero")
        if not zipc:
            g.append("zip")
        # Siempre pedirle al cliente que aclare (optar por direccion clara)
        if "calle_y_numero" in g and "zip" in g:
            hint = "casi, me falta la calle con numero y tu codigo postal"
        elif "calle_y_numero" in g:
            hint = "casi, me falta la calle con el numero"
        elif "zip" in g:
            hint = "casi, me falta tu codigo postal"
        else:
            hint = "me la pasas de nuevo un poco mas clara?"
        return {
            "status": "need_more",
            "gaps": g or ["direccion"],
            "client_hint": hint,
            "geo": geo,
        }

    # chequear que el ZIP sea servible en Safelite (si falla, aun asi dejamos dir ok)
    zinfo = safelite_zip(zipc)
    if zinfo is not None and zinfo.get("isServiceable") is False:
        return {
            "status": "ok",
            "gaps": [],
            "client_hint": "",
            "geo": geo,
            "safelite_unserviceable": True,
        }

    note(
        f"[{datetime.now().strftime('%Y-%m-%d %H:%M')}] DIR OK via {geo.get('provider')} "
        f"psid={psid} → {fields.get('address')}, {city} {state} {zipc}"
    )
    return {"status": "ok", "gaps": [], "client_hint": "", "geo": geo}



# ---------------------------------------------------------------------------
# Precios + vendedor cerrador
# ---------------------------------------------------------------------------
PRECIO_AUTO = 210   # precio al cliente (siempre 210, sin $)
PRECIO_GRANDE = 210  # mismo precio — no saltar a 260

# Clientes con precio fijo de $210. Vacío en esta copia: se agregan sus PSID.
_PRECIO_FIJO_PSIDS: set[str] = set()
_PRECIO_FIJO_NAME_RE = re.compile(r"(?!)")  # sin nombres: no coincide con nadie


def _is_large_vehicle(make: str = "", model: str = "", text: str = "") -> bool:
    blob = f"{make} {model} {text}".lower()
    keys = [
        "jeepeta", "jeep", "suv", "pickup", "truck", "camioneta", "van",
        "minivan", "4x4", "suburban", "tahoe", "expedition", "sequoia",
        "armada", "yukon", "escalade", "navigator", "highlander", "pilot",
        "4runner", "pathfinder", "explorer", "traverse", "durango", "grand cherokee",
        "wrangler", "bronco", "tahoe", "silverado", "f-150", "f150", "f250",
        "f-250", "ram ", "tundra", "titan", "ranger", "colorado", "canyon",
        "odyssey", "sienna", "carnival", "transit", "sprinter", "grande",
    ]
    return any(k in blob for k in keys)


def _is_precio_fijo_lead(lead: dict | None = None, psid: str | None = None) -> bool:
    """Cliente con precio fijo: $210 siempre."""
    lead = lead or {}
    pid = str(psid or lead.get("psid") or "").strip()
    if pid and pid in _PRECIO_FIJO_PSIDS:
        return True
    blob = " ".join(
        str(lead.get(k) or "") for k in ("name", "admin_note", "history")
    )
    # history es JSON; igual buscamos el nombre
    if _PRECIO_FIJO_NAME_RE.search(lead.get("name") or ""):
        return True
    # match por nombre en historial
    try:
        hist = lead.get("history") or "[]"
        if isinstance(hist, str) and _PRECIO_FIJO_NAME_RE.search(hist[:2000]):
            return True
    except Exception:
        pass
    return False


def _parse_price_int(val) -> int | None:
    if val is None or val == "":
        return None
    try:
        n = int(re.sub(r"[^\d]", "", str(val)) or "0")
        return n if 100 <= n <= 5000 else None
    except Exception:
        return None


def _parse_price_amount(val) -> float | None:
    """Monto en dolares. Acepta 369.44, 210 y 'safelite:369.44'."""
    if val is None or val == "":
        return None
    match = re.search(r"\d+(?:\.\d{1,2})?", str(val).replace(",", ""))
    if not match:
        return None
    try:
        number = round(float(match.group(0)), 2)
    except ValueError:
        return None
    if 50 <= number <= 5000:
        return number
    return None


def _fmt_money(amount: float | int) -> str:
    number = round(float(amount), 2)
    if abs(number - round(number)) < 0.001:
        return str(int(round(number)))
    return f"{number:.2f}"


def _locked_safelite_price(lead: dict | None) -> float | None:
    raw = str((lead or {}).get("quoted_price") or "")
    if not raw.startswith("safelite:"):
        return None
    return _parse_price_amount(raw.split(":", 1)[1])


def _lock_safelite_price(psid: str | None, price: float, lead: dict | None = None) -> None:
    """Guarda el total de Safelite. Pisa el 210 plano si ya estaba."""
    lead = lead or {}
    shown = _fmt_money(price)
    lead["quoted_price"] = f"safelite:{shown}"
    if not psid:
        return
    try:
        upsert_lead(psid, quoted_price=f"safelite:{shown}")
    except Exception:
        log.exception("lock_safelite_price")


def _quote_safelite_total(
    year: str | int,
    make: str,
    model: str,
    zipcode: str,
    lead: dict,
) -> float | None:
    mode = "Inshop" if (lead.get("service_mode") or "").lower() == "sucursal" else "Mobile"
    blob = ""
    hist = lead.get("history")
    if isinstance(hist, str):
        try:
            hist = json.loads(hist or "[]")
        except Exception:
            hist = []
    if isinstance(hist, list):
        blob = " ".join(
            str(item.get("content") or "")
            for item in hist
            if (item.get("role") or "") == "user"
        )
    recal = bool(re.search(r"\b(sensor|calibr\w*|adas)\b", blob, re.I))
    def _once() -> float | None:
        try:
            result = safelite_quote(year, make, model, zipcode, appointment=mode, recal=recal)
            if result.get("error") == "vehicle":
                norm = normalize_vehicle(year, make, model)
                n_make, n_model = norm.get("make"), norm.get("model")
                if n_make and n_model and (n_make, n_model) != (make, model):
                    result = safelite_quote(
                        year, n_make, n_model, zipcode, appointment=mode, recal=recal
                    )
        except Exception:
            log.exception("safelite_quote")
            return None
        if not result.get("ok"):
            log.warning("safelite_quote sin precio: %s", result.get("error"))
            return None
        return _parse_price_amount(result.get("total"))

    # Un 403 de CloudFront no puede dejar el chat sin precio. Un reintento.
    price = _once()
    if price is None:
        time.sleep(1.2)
        price = _once()
    return price


def _local_model_alias(model: str) -> str:
    """Alias escrito tal cual (R4, 3.5 RL). No adivina un modelo parecido."""
    low = _norm_es(model or "")
    if not low:
        return model or ""
    low = re.sub(r"\b3\s*\.?\s*5\s*rl\b", "rl", low)
    low = re.sub(r"\br[\s\-]*4\b", "rav4", low)
    compact = re.sub(r"[^a-z0-9]+", "", low)
    return _MODEL_FIX.get(low) or _MODEL_FIX.get(compact) or (model or "")


def quote_price(
    year: str | int | None = None,
    make: str = "",
    model: str = "",
    text: str = "",
    lead: dict | None = None,
    psid: str | None = None,
) -> float | None:
    """
    Precio al cliente: el total que devuelve safelite_quote.
    Ese total ya es el 65% (safelite._customer_price). No se vuelve a calcular aqui.
    Sin año, marca, modelo y ZIP, o si la API no responde, no hay precio.
    """
    lead = lead or {}
    pid = psid or lead.get("psid")
    locked = _locked_safelite_price(lead)
    if locked is not None:
        return locked

    quote_year = year or lead.get("year")
    quote_make = (make or lead.get("make") or "").strip()
    quote_model = (model or lead.get("model") or "").strip()
    # R4 guardado no cotiza. El alias exacto (R4 → RAV4) sí; un parecido no cambia el auto.
    aliased = _local_model_alias(quote_model)
    if aliased and aliased != quote_model:
        quote_model = aliased
        lead["model"] = quote_model
        if pid:
            try:
                upsert_lead(pid, model=quote_model)
            except Exception:
                log.exception("alias modelo")
    zipcode = _lead_zip(lead)
    if quote_year and quote_make and quote_model and zipcode:
        live = _quote_safelite_total(quote_year, quote_make, quote_model, zipcode, lead)
        if live:
            shown = live
            _lock_safelite_price(pid, shown, lead)
            return shown
    return None


def _is_english_text(text: str) -> bool:
    """
    True solo si el mensaje esta CLARAMENTE en ingles.

    El idioma principal del negocio es el espanol: ante la duda se responde en
    espanol. Por eso no cuentan palabras ambiguas (no, ok, car, sensor, model,
    total, no son senal de ingles) y hace falta mas de una senal real.
    """
    t = (text or "").strip()
    if not t:
        return False
    low = t.lower()
    # español fuerte gana
    if re.search(
        r"[áéíóúñ¿¡]|"
        r"\b(hola|buenas|cu[aá]nto|cuanto|precio|parabrisas|direcci[oó]n|d[oó]nde|"
        r"gracias|porfa|necesito|quiero|carro|camioneta|jeepeta|domicilio|"
        r"usted|ustedes|ma[nñ]ana|hoy|semana|cita|agendar|ubicad)\b",
        low,
    ):
        return False
    en_hits = len(
        re.findall(
            r"\b(hi|hello|hey|how much|price|cost|windshield|windscreen|address|"
            r"please|thanks|thank you|looking for|need|can you|where are|"
            r"located|available|appointment|schedule|replace|cracked|"
            r"warranty|tomorrow|today|week|"
            r"vehicle|truck|year|my name is|i'?m|i am|do you|"
            r"would|could|the|for|with|what|when|your|you)\b",
            low,
        )
    )
    # hace falta senal clara de ingles (2+ palabras) para dejar el espanol
    if en_hits >= 2:
        return True
    # saludo/pregunta corta que solo puede ser ingles
    if re.fullmatch(r"(hi|hello|hey|how much|thanks|thank you)[.!? ]*", low):
        return True
    return False


def _client_lang(lead: dict | None = None, text: str = "", psid: str | None = None) -> str:
    """
    Idioma de respuesta: 'en' o 'es'.

    El idioma principal es SIEMPRE el espanol. Solo se cambia a ingles cuando
    el cliente escribe claramente en ingles (mensaje actual, o su historial).
    """
    lead = lead or {}
    if text and _is_english_text(text):
        return "en"
    if text and re.search(
        r"[áéíóúñ¿¡]|\b(hola|cuanto|precio|parabrisas|direcci|gracias|necesito)\b",
        (text or "").lower(),
    ):
        return "es"
    # historial user
    samples = []
    try:
        pid = psid or lead.get("psid")
        hist = lead.get("history")
        if isinstance(hist, str):
            hist = json.loads(hist or "[]")
        if isinstance(hist, list):
            for m in hist:
                if (m.get("role") or "") == "user":
                    samples.append(m.get("content") or "")
        if pid and not samples:
            for m in history(pid)[-8:]:
                if (m.get("role") or "") == "user":
                    samples.append(m.get("content") or "")
    except Exception:
        pass
    recent = samples[-4:]
    en_n = sum(1 for s in recent if _is_english_text(s))
    es_n = sum(
        1
        for s in recent
        if re.search(
            r"[áéíóúñ¿¡]|\b(hola|cuanto|precio|parabrisas|direcci|gracias|necesito|carro)\b",
            (s or "").lower(),
        )
    )
    # Un solo mensaje claro en ingles basta. "2017 taho" despues no lo borra.
    if en_n >= 1 and es_n == 0:
        return "en"
    if en_n > es_n and en_n >= 2:
        return "en"
    return "es"


def _t(lang: str, es: str, en: str) -> str:
    return en if (lang or "es").startswith("en") else es


def price_line(year=None, make="", model="", text="", lead: dict | None = None, psid: str | None = None, lang: str | None = None) -> str:
    """Precio al cliente como en el chat: '315$'. El numero ya es el 65% de la API."""
    lead = lead or {}
    quoted = quote_price(year, make, model, text, lead=lead, psid=psid)
    if quoted is None:
        return ""
    return f"{_fmt_money(quoted)}$"


def _offer_header(lead: dict | None = None, text: str = "") -> str:
    """'Chevrolet Captiva Sport 2014 · código postal 29576' y abajo '315$'."""
    lead = lead or {}
    lang = _client_lang(lead, text, psid=lead.get("psid"))
    title = _vehicle_label(lead)
    z = _lead_zip(lead)
    lines: list[str] = []
    if title and z:
        lines.append(
            f"{title} · ZIP {z}" if (lang or "es").startswith("en")
            else f"{title} · código postal {z}"
        )
    elif title:
        lines.append(title)
    tag = price_line(
        lead.get("year"), lead.get("make") or "", lead.get("model") or "",
        text, lead=lead, psid=lead.get("psid"), lang=lang,
    )
    if tag:
        lines.append(tag)
    return "\n".join(lines)


def _has_client_phone(lead: dict | None) -> bool:
    lead = lead or {}
    return bool((lead.get("client_phone") or lead.get("phone") or "").strip())


def _has_vin_photo(lead: dict | None) -> bool:
    return str((lead or {}).get("vin_photo") or "") == "1"


def _vehicle_ask(lead: dict | None = None, text: str = "") -> str:
    lang = _client_lang(lead, text, psid=(lead or {}).get("psid"))
    return _t(
        lang,
        "Con gusto te ayudo. ¿Qué año, marca y modelo es tu vehículo?",
        "Happy to help. What's the year, make and model of your vehicle?",
    )


def _zip_ask(lead: dict | None = None, text: str = "") -> str:
    """Sin monto: el numero sale despues, con el codigo postal."""
    lang = _client_lang(lead, text, psid=(lead or {}).get("psid"))
    return _t(
        lang,
        "Perfecto, ya casi. Envíeme su código postal para revisar disponibilidad.\n\n¿Cuál es tu código postal?",
        "Perfect, almost there. Send me your ZIP code so I can check availability.\n\nWhat's your ZIP code?",
    )


def _phone_ask(lead: dict | None = None, text: str = "") -> str:
    lang = _client_lang(lead, text, psid=(lead or {}).get("psid"))
    # Con los horarios ya enviados, el teléfono lo pide cierre.py, una vez.
    if _hours_shown(lead):
        return ""
    return _t(
        lang,
        "Con gusto sigo contigo. Envíeme su número de teléfono y lo dejamos listo.",
        "Happy to keep going. Send me your number and we'll line it up.",
    )


def _close_for_human(lead: dict | None = None, text: str = "") -> str:
    lang = _client_lang(lead, text, psid=(lead or {}).get("psid"))
    return _t(
        lang,
        "Perfecto. Ya tengo tu número. Un agente te escribe en breve para confirmar.",
        "Perfect. I have your number. An agent will message you shortly to confirm.",
    )


def _schedule_footer(lead: dict | None = None, text: str = "") -> str:
    """Despues de los horarios: telefono una vez, o la foto si el telefono ya se pidio."""
    return after_schedule_once(lead, text)


def attach_schedule_price(message: str, lead: dict | None = None, text: str = "") -> str:
    """Encabezado con el auto y el 315$. El pie pide el telefono, no el VIN junto."""
    msg = (message or "").strip()
    header = _offer_header(lead, text)
    first = header.split("\n", 1)[0] if header else ""
    if header and first and first not in msg:
        msg = f"{header}\n{msg}" if msg else header
    # La notificacion del celular muestra solo la primera linea. El precio va ahi.
    first_line = msg.split("\n", 1)[0] if msg else ""
    if re.search(r"Horarios en|Open times in", msg, re.I) and "$" not in first_line:
        hook = _schedule_notify_line(msg, lead, text)
        if hook and hook not in msg:
            msg = hook + "\n" + msg
    if re.search(r"Horarios en|Open times in", msg, re.I):
        return msg
    if re.search(r"(número de teléfono|foto del VIN|leave me your number|photo of the VIN)", msg, re.I):
        return msg
    if re.search(r"¿[^?\n]{0,120}\?\s*$", msg):
        return msg
    footer = _schedule_footer(lead, text)
    if footer and footer not in msg:
        msg = msg.rstrip() + "\n\n" + footer
    return msg


def _notify_price(msg: str) -> str:
    """El monto que ya va en el mensaje, para ponerlo en la primera linea."""
    found = re.search(r"(\d{2,4})\$|\$\s*(\d{2,4})", msg or "")
    if not found:
        return ""
    return f"{found.group(1) or found.group(2)}$"


def _schedule_notify_line(msg: str, lead: dict | None, text: str) -> str:
    """Lo que se lee en la notificacion. El precio va primero, y siempre en positivo."""
    lang = _client_lang(lead, text, psid=(lead or {}).get("psid"))
    price = _notify_price(msg)
    if re.search(r"Horarios en taller", msg or "", re.I):
        if price:
            return _t(
                lang,
                f"{price}. El servicio con instalación incluida. Hay cupo en el taller.",
                f"It's {price}. The shop has openings.",
            )
        return _t(
            lang,
            "Sí hay cupo en el taller. Tú lo llevas y te lo instalamos ahí. Dime cuál te queda.",
            "Yes, the shop has openings. You drop it off and we install it there. Tell me which time works.",
        )
    if price:
        return _t(
            lang,
            f"{price}. El servicio con instalación incluida. Hay cupo para ir a tu lugar.",
            f"It's {price}. We can come to you.",
        )
    return _t(
        lang,
        "Sí hay cupo para ir a tu lugar. Abajo va lo más pronto. Dime cuál te queda.",
        "Yes, we can come to you. The soonest times are below. Tell me which one works.",
    )


def _fmt_price_num(p: int | str | float | None) -> str:
    """Solo el numero, sin $."""
    number = _parse_price_amount(p)
    if number is None:
        return ""
    return _fmt_money(number)


def _hist_texts(lead: dict | None, role: str = "assistant") -> list[str]:
    lead = lead or {}
    try:
        hist = lead.get("history")
        if isinstance(hist, str):
            hist = json.loads(hist or "[]")
        if not isinstance(hist, list):
            return []
        out = []
        for m in hist:
            if (m.get("role") or "").lower() != role:
                continue
            t = (m.get("content") or m.get("text") or "").strip()
            if t:
                out.append(t)
        return out
    except Exception:
        return []


def _times_asked(lead: dict | None, kind: str) -> int:
    """Cuantas veces el bot ya pidio zip / calle / auto / tel (para no hostigar)."""
    pats = {
        "zip": re.compile(
            r"(?i)(\bzip\b|c[oó]digo postal|postal code|tu zip|pasas (el |tu )?zip|"
            r"send (your )?zip|me pasas tu zip)",
        ),
        "address": re.compile(
            r"(?i)(direcci[oó]n|calle con n[uú]mero|calle y zip|me pasas tu dir|dame tu dir|"
            r"street and zip|send (street|your address)|"
            r"your address|what('?s| is) your address|donde te visitamos)",
        ),
        "vehicle": re.compile(
            r"(?i)(qu[eé]\s+carro|a[nñ]o,?\s*marca|marca y modelo|qu[eé]\s+auto|"
            r"modelo de (tu )?vehic|year,? make|what('?s| is) the car|"
            r"make and model|year make model)",
        ),
        "phone": re.compile(
            r"(?i)(tel[eé]fono|tu n[uú]mero|nombre y tel|name and phone|phone number)",
        ),
    }
    pat = pats.get(kind)
    if not pat:
        return 0
    return sum(1 for t in _hist_texts(lead, "assistant") if pat.search(t))


def _already_asked(lead: dict | None, kind: str, max_times: int = 1) -> bool:
    """True si ya pedimos ese dato >= max_times veces → no volver a hostigar."""
    return _times_asked(lead, kind) >= max_times


def _has_vehicle(lead: dict | None) -> bool:
    lead = _complete_vehicle_fields(lead or {})
    return bool(lead.get("year") and lead.get("make") and lead.get("model"))


def _vehicle_label(lead: dict | None) -> str:
    lead = _complete_vehicle_fields(lead or {})
    parts = [str(lead.get("make") or "").strip(), str(lead.get("model") or "").strip(), str(lead.get("year") or "").strip()]
    return " ".join(p for p in parts if p).strip()


def _has_address_ok(lead: dict | None) -> bool:
    lead = lead or {}
    return (lead.get("address_verified") or "") == "ok"


def _lead_zip(lead: dict | None) -> str:
    """ZIP de 5 digitos del lead (campo zip o extraido de address)."""
    lead = lead or {}
    z = (lead.get("zip") or "").strip()
    if re.fullmatch(r"\d{5}", z):
        return z
    z2 = _extract_zip(lead.get("address") or "") or _extract_zip(z)
    return z2 if z2 and re.fullmatch(r"\d{5}", z2) else ""


def _slots_ready(lead: dict | None) -> bool:
    """Auto + ZIP = listo para consultar horarios LIVE (NO hace falta calle)."""
    lead = lead or {}
    return bool(_has_vehicle(lead) and _lead_zip(lead))


def _street_ready(lead: dict | None) -> bool:
    """Calle real (para domicilio al cerrar). No bloquea ver horarios."""
    lead = lead or {}
    if _has_address_ok(lead):
        return True
    addr = (lead.get("address") or "").strip()
    return bool(addr and _looks_like_address(addr))


# Un paso, una vez. La frase nueva no cuenta si el historial ya pidio lo mismo
# con otras palabras (pasame el carro, otro codigo postal, otro telefono).
_MODELO_ASK_RE = re.compile(
    r"(?i)(qu[eé]\s+modelo(?!\s+y\s+a)|what model(?!\s+and)|dime el modelo|con el modelo|modelo del )"
)
_ANO_ASK_RE = re.compile(
    r"(?i)(de qu[eé]\s+a[nñ]o es|what year is (?:it|your)|con el a[nñ]o del|a[nñ]o del )"
)
_MODELO_ANO_ASK_RE = re.compile(r"(?i)(qu[eé]\s+modelo\s+y\s+a[nñ]o|what model and year)")
_VEHICLE_ASK_RE = re.compile(
    r"(?i)(a[nñ]o,?\s*marca|marca,?\s*modelo\s*y\s*a[nñ]o|marca\s+y\s+modelo|"
    r"marca\s+y\s+a[nñ]o|year,?\s*make|make and model|make, model and year|"
    r"qu[eé]\s+(?:carro|auto|veh[ií]culo)\b|p[aá]same el carro|con el carro|"
    r"dime la marca|what year, make)"
)
_ZIP_ASK_RE = re.compile(
    r"(?i)(env[ií]e(?:me)? su c[oó]digo postal|cu[aá]l es tu c[oó]digo postal|"
    r"c[oó]digo postal para |me (?:dices|pasas|das) tu c[oó]digo postal|"
    r"cuando me digas tu c[oó]digo postal|tu c[oó]digo postal|"
    r"ciudad o c[oó]digo postal|c[oó]digo postal\?|send me your zip|what(?:'s| is) your zip|"
    r"postal code\b|zip code\b|pases el zip|pasas tu zip|dame tu zip|"
    r"agentes disponibles|tenemos agentes|"
    r"check availability|check if we have agents|revisar disponibilidad)"
)
_PHONE_ASK_RE = re.compile(
    r"(?i)(n[uú]mero de tel[eé]fono|tu tel[eé]fono|your number|phone number|"
    r"leave me your number|p[aá]same tu tel[eé]fono|compartes tu n[uú]mero)"
)
_VIN_ASK_MARK_RE = re.compile(r"(?i)(foto clara del vin|photo of the vin|foto del vin)")
_CLOSE_MARK_RE = re.compile(r"(?i)(ya tengo tu n[uú]mero|i have your number)")
_ASK_RES = (
    ("modelo_ano", _MODELO_ANO_ASK_RE),
    ("modelo", _MODELO_ASK_RE),
    ("ano", _ANO_ASK_RE),
    ("vehicle", _VEHICLE_ASK_RE),
    ("vin", _VIN_ASK_MARK_RE),
    ("phone", _PHONE_ASK_RE),
    ("zip", _ZIP_ASK_RE),
    ("close", _CLOSE_MARK_RE),
)


def _lines_of(raw) -> list[str]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "[]")
        except Exception:
            return []
    if not isinstance(raw, list):
        return []
    out = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        if (item.get("role") or "").lower() not in ("assistant", "agent"):
            continue
        text = (item.get("content") or item.get("text") or "").strip()
        if text:
            out.append(text)
    return out


def _capture_lines(lead: dict | None) -> list[str]:
    lead = lead or {}
    embedded = _lines_of(lead.get("history"))
    pid = str(lead.get("psid") or "")
    stored: list[str] = []
    if pid:
        try:
            stored = _lines_of(get_lead(pid).get("history"))
        except Exception:
            stored = []
    return stored if len(stored) >= len(embedded) else embedded


def _ask_step(text: str) -> str | None:
    """Que paso del flujo pide este texto. El bloque de horarios no es un paso."""
    if re.search(r"Horarios en|Open times in", text or ""):
        return None
    for step, pat in _ASK_RES:
        if pat.search(text or ""):
            return step
    return None


def capture_said(lead: dict | None, step: str) -> bool:
    """True si ese paso ya salio, aunque la frase fuera otra."""
    pat = dict(_ASK_RES).get(step)
    if not pat:
        return False
    return any(pat.search(line) for line in _capture_lines(lead))


def _capture_done(lead: dict | None, step: str) -> bool:
    lead = lead or {}
    if step in ("vehicle", "modelo"):
        return _has_vehicle(lead) if step == "vehicle" else bool((lead.get("model") or "").strip())
    if step == "modelo_ano":
        return bool((lead.get("model") or "").strip() or str(lead.get("year") or "").strip())
    if step == "ano":
        return bool((lead.get("year") or "").strip())
    if step == "zip":
        return bool(_lead_zip(lead))
    if step == "phone":
        return _has_client_phone(lead)
    if step == "vin":
        return _has_vin_photo(lead)
    return False


def _agents_zip_ask(lead: dict | None, text: str = "") -> str:
    """El carro no entro. El codigo es para saber si hay agentes en su zona."""
    lang = _client_lang(lead, text, psid=(lead or {}).get("psid"))
    return _t(
        lang,
        "Sí te ubicamos. Envíeme su código postal para saber si tenemos agentes disponibles por su zona.",
        "Yes, we can look up your area. Send me your ZIP code so I can see if we have agents available.",
    )


def _zip_for_known_car(lead: dict | None, text: str = "") -> str:
    """El carro ya entro. El codigo se pide una vez, diciendo cual auto es."""
    lead = lead or {}
    lang = _client_lang(lead, text, psid=lead.get("psid"))
    label = _vehicle_label(lead)
    if not label:
        return _zip_ask(lead, text)
    return _t(
        lang,
        f"Listo, tu {label}. Envíeme su código postal y te mando el precio y los horarios.",
        f"Got it, your {label}. Send me your ZIP code and I'll send the price and the times.",
    )


def _zip_already_named_car(lead: dict | None) -> bool:
    """True si ya pedimos el codigo diciendo el auto. El pedido de antes no cuenta."""
    label = (_vehicle_label(lead) or "").strip().lower()
    if not label:
        return False
    return any(
        label in (line or "").lower() and _tema_de_reply(line) == "zip"
        for line in _capture_lines(lead)
    )


def _car_saved_line(lead: dict | None, text: str = "") -> str:
    """Sin pregunta. No vuelve a pedir el carro."""
    lead = lead or {}
    lang = _client_lang(lead, text, psid=lead.get("psid"))
    label = _vehicle_label(lead)
    if not label:
        return ""
    return _t(
        lang,
        f"Listo, tu {label} ya quedó anotado.",
        f"Got it, your {label} is saved.",
    )


def _hours_shown(lead: dict | None) -> bool:
    """True cuando los horarios ya salieron. La foto del VIN no se pide antes."""
    lead = lead or {}
    if (lead.get("slots_json") or "").strip() not in ("", "[]"):
        return True
    return _already_showed_slots(lead)


def _asked_make_model_for_year(lead: dict | None, year: str) -> bool:
    """La pregunta generica del carro no cuenta. Esta es la del año que ya tenemos."""
    year = str(year or "").strip()
    if not year:
        return False
    pat = re.compile(
        rf"(?i)(marca y modelo es el {re.escape(year)}|make and model of the {re.escape(year)})"
    )
    return any(pat.search(line) for line in _capture_lines(lead))


def falta_del_carro(lead: dict | None, text: str = "") -> str:
    """Pregunta solo por lo que falta del carro, nombrando lo que ya dijo. Vacío si ya se preguntó."""
    lead = _complete_vehicle_fields(lead or {})
    lang = _client_lang(lead, text, psid=lead.get("psid"))
    year = str(lead.get("year") or "").strip()
    make = (lead.get("make") or "").strip()
    model = (lead.get("model") or "").strip()
    if year and not make and not model and not _asked_make_model_for_year(lead, year):
        return _t(lang, f"¿Qué marca y modelo es el {year}?", f"What's the make and model of the {year}?")
    if make and not model and not year and not capture_said(lead, "modelo_ano") and not capture_said(lead, "modelo"):
        return _t(lang, f"¿Qué modelo y año es tu {make}?", f"What model and year is your {make}?")
    if make and not model and not capture_said(lead, "modelo"):
        known = " ".join(part for part in (make, year) if part)
        if year:
            return _t(lang, f"¿Qué modelo es tu {known}?", f"What model is your {year} {make}?")
    if model and not year and not capture_said(lead, "ano"):
        known = " ".join(part for part in (make, model) if part)
        return _t(lang, f"¿De qué año es tu {known}?", f"What year is your {known}?")
    return ""


def next_capture(lead: dict | None = None, text: str = "") -> str:
    """
    Carro, o el pedazo que falta, una vez.
    Si el carro no entro: codigo postal, para saber si hay agentes en su zona.
    Si no entro ni el carro ni el codigo: el telefono, una vez. Puede ser antes de los horarios.
    La foto del VIN no sale aqui.
    Con el carro completo, el codigo es el de disponibilidad, tambien una vez.
    """
    lead = _complete_vehicle_fields(lead or {})
    lang = _client_lang(lead, text, psid=lead.get("psid"))
    year = str(lead.get("year") or "").strip()
    make = (lead.get("make") or "").strip()
    model = (lead.get("model") or "").strip()
    full = bool(year and make and model)

    if not full:
        falta = falta_del_carro(lead, text)
        if falta:
            return falta
        if not (year or make or model) and not capture_said(lead, "vehicle"):
            return _vehicle_ask(lead, text)
        if not _lead_zip(lead) and not capture_said(lead, "zip"):
            if _walking_away(text):
                return ""
            return _agents_zip_ask(lead, text)
        # El telefono antes de los horarios solo si no llego NADA del carro.
        # "2017 taho" no es una cita lista.
        if (
            not (year or make or model)
            and not _lead_zip(lead)
            and not _has_client_phone(lead)
            and not capture_said(lead, "phone")
        ):
            return _phone_ask(lead, text)
        return ""

    # El "codigo para ver agentes" salio antes de entender el carro.
    # "2017 taho" no puede caer en silencio ni en otra pregunta del vehiculo.
    if not _lead_zip(lead) and not _zip_already_named_car(lead):
        if _walking_away(text):
            return ""
        return _zip_for_known_car(lead, text)
    return ""


def after_schedule_once(lead: dict | None = None, text: str = "") -> str:
    """El teléfono va una sola vez, dentro del mensaje de horarios. Después, nada."""
    return ""


def _drop_repeated_capture(lead: dict | None, reply: str) -> str:
    """Quita de la respuesta un paso que ya se pidio o que ya tenemos. No lo cambia por otra frase."""
    if not reply or not isinstance(lead, dict):
        return reply or ""
    if not re.search(r"Horarios en|Open times in", reply) and not _hours_shown(lead):
        reply = "\n\n".join(
            part
            for part in re.split(r"\n\s*\n", reply)
            if _ask_step(part) != "vin"
        ).strip()
        if not reply:
            return ""
    if re.search(r"Horarios en|Open times in", reply):
        cleaned = re.sub(
            r"(?im)^[^\n]*(?:foto clara del vin|photo of the vin)[^\n]*\n?",
            "",
            reply,
        )
        cleaned = re.sub(
            r"(?im)^[^\n]*(?:ya tengo tu n[uú]mero|i have your number)[^\n]*\n?",
            "",
            cleaned,
        )
        if _has_client_phone(lead):
            cleaned = re.sub(
                r"(?im)^[^\n]*(?:n[uú]mero de tel[eé]fono|your number)[^\n]*\n?",
                "",
                cleaned,
            )
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
        return cleaned.strip()
    parts = re.split(r"(\n\s*\n)", reply)
    kept: list[str] = []
    for part in parts:
        step = _ask_step(part)
        if step and (capture_said(lead, step) or _capture_done(lead, step)):
            # El codigo generico salio antes de entender el carro.
            # El primero que dice el auto si se manda. El segundo no.
            label = (_vehicle_label(lead) or "").strip().lower()
            if (
                step == "zip"
                and not _lead_zip(lead)
                and label
                and label in (part or "").lower()
                and not _zip_already_named_car(lead)
            ):
                kept.append(part)
                continue
            continue
        kept.append(part)
    text = re.sub(r"\n{3,}", "\n\n", "".join(kept)).strip()
    return text


def _next_missing_ask(lead: dict | None = None, force_blocker: bool = False, text: str = "") -> str:
    """El paso que falta, una vez. force_blocker no autoriza una segunda frase."""
    lead = _complete_vehicle_fields(lead or {})
    if _has_vehicle(lead) and _lead_zip(lead):
        if (lead.get("slots_json") or "").strip() or _already_showed_slots(lead):
            return after_schedule_once(lead, text) or ""
        return ""
    return next_capture(lead, text)


def _blocker_need(lead: dict | None, need: str, text: str = "") -> str:
    """Solo cuando de verdad no se puede continuar sin ese dato."""
    lang = _client_lang(lead, text, psid=(lead or {}).get("psid"))
    if need in ("zip", "address", "street"):
        # NUNCA pedir calle — solo ZIP para horarios
        return _zip_ask(lead, text)
    if need == "vehicle":
        return _vehicle_ask(lead, text)
    if need == "phone":
        return _t(
            lang,
            "Un agente te escribe en un momento para confirmar.",
            "An agent will message you shortly to confirm.",
        )
    return _t(lang, "Necesito ese dato para continuar.", "I need that to continue.")


def _rule_fallback_reply(lead: dict | None, text: str = "", analysis: dict | None = None) -> str:
    """
    Si el LLM falla (429, etc.): responder con reglas de negocio.
    Flujo: auto → precio YA + zip → horarios (otro paso) → humano.
    """
    lead = _complete_vehicle_fields(lead or {})
    analysis = analysis or {}
    text = text or ""
    lang = _client_lang(lead, text, psid=lead.get("psid"))

    if analysis.get("is_opt_out") or _client_wants_out(text):
        return _t(lang, "Listo, sin problema. Cuando quieras me escribes.",
                  "All good. Message me whenever you want.")

    if analysis.get("is_price") or analysis.get("primary") == "price":
        return _reply_price_short(lead, text)

    if analysis.get("is_vehicle") and _has_vehicle(lead):
        return _reply_vehicle_short(lead, text)

    if _has_vehicle(lead) and not _lead_zip(lead):
        return next_capture(lead, text)

    if analysis.get("is_address") or re.fullmatch(r"\s*\d{5}\s*", text):
        if _has_vehicle(lead) and _lead_zip(lead):
            return _t(lang, "Dame un segundo, te busco horarios.", "One sec, pulling times.")
        if not _has_vehicle(lead):
            return _next_missing_ask(lead, text=text)

    return _next_missing_ask(lead, text=text)


def _reply_price_short(lead: dict | None = None, text: str = "") -> str:
    """
    PRECIO YA. Sin vueltas.
    1) Siempre suelta el numero primero.
    2) Luego 1 sola cosa suave (carro o zip) SI falta — no interrogatorio.
    """
    lead = lead or {}
    lang = _client_lang(lead, text, psid=lead.get("psid"))
    low = _norm_es(text or "")
    y, mk, md = lead.get("year"), lead.get("make") or "", lead.get("model") or ""
    has_live = bool(y and mk and md and _lead_zip(lead)) or _locked_safelite_price(lead) is not None
    pl = price_line(y, mk, md, text, lead=lead, psid=lead.get("psid"), lang=lang) if has_live else ""

    # confirmacion "nada mas?"
    if pl and (re.search(r"\b(nada mas|nada más|solo eso|fijo)\b", low) or (
        re.search(r"\$\s*\d{2,4}", text or "") and re.search(r"\?", text or "")
    )):
        base = _t(lang, f"Sí, {pl}. Nada más.", f"Yes, {pl}. That's it.")
        if _already_showed_slots(lead):
            return base + _soft_day_cta(lead, lang)
        nxt = next_capture(lead, text)
        return (base + "\n\n" + nxt).strip() if nxt else base

    # con auto conocido
    if y and mk and md:
        if not _lead_zip(lead):
            return next_capture(lead, text)
        if not pl:
            return _t(
                lang,
                f"Ya anoté tu {mk} {md} {y}. En un momento te confirmo el total.",
                f"Got your {y} {mk} {md}. I'll confirm the total for you in a moment.",
            )
        base = _t(
            lang,
            f"Para tu {mk} {md} {y} queda en {pl} con instalacion.",
            f"For your {y} {mk} {md} it's {pl} with installation.",
        )
        if _already_showed_slots(lead):
            return base + _soft_day_cta(lead, lang)
        return base

    # SIN auto: no se inventa un monto. El paso que toque, una vez.
    return next_capture(lead, text)


def _reply_vehicle_short(lead: dict, text: str = "") -> str:
    """Cliente dio el auto → precio YA + zip si falta (sin rodeos)."""
    lead = _complete_vehicle_fields(lead)
    lang = _client_lang(lead, text, psid=lead.get("psid"))
    y, mk, md = lead.get("year"), lead.get("make") or "", lead.get("model") or ""
    if not (y and mk and md) or not _lead_zip(lead):
        return next_capture(lead, text)
    pl = price_line(y, mk, md, text, lead=lead, psid=lead.get("psid"), lang=lang)
    if pl:
        return _t(
            lang,
            f"Ok, {mk} {md} {y}. Queda en {pl} con instalacion.",
            f"Got it, {y} {mk} {md}. It's {pl} with installation.",
        )
    return _t(lang, f"Ok, {mk} {md} {y}.", f"Got it, {y} {mk} {md}.")


def _reply_greeting_short(lead: dict | None = None, text: str = "") -> str:
    lead = lead or {}
    lang = _client_lang(lead, text, psid=lead.get("psid"))
    nxt = next_capture(lead, text)
    if nxt:
        return nxt
    if _has_vehicle(lead):
        return _t(
            lang,
            f"Hola, ¿en qué te ayudo con tu {_vehicle_label(lead)}?",
            f"Hi — how can I help with your {_vehicle_label(lead)}?",
        )
    return ""


def _reply_location_short(lead: dict | None = None, text: str = "") -> str:
    """¿En qué ciudad es? Solo el código, para que contesten fácil."""
    lead = lead or {}
    lang = _client_lang(lead, text, psid=lead.get("psid"))
    if _already_showed_slots(lead):
        nxt = after_schedule_once(lead, text)
        return nxt or ""
    if _lead_zip(lead):
        return next_capture(lead, text) or ""
    return _t(
        lang,
        "Tenemos sucursales en muchos lugares. Envíame tu código postal de 5 dígitos para saber si tenemos agentes por tu zona.",
        "We have shops in a lot of places. Send me your 5-digit ZIP code so I can see if we have agents in your area.",
    )


def _strip_reask_known(reply: str, lead: dict | None = None) -> str:
    """Si ya sabemos auto/dir/tel, quita o reescribe frases que lo vuelven a pedir."""
    lead = lead or {}
    t = (reply or "").strip()
    if not t:
        return t

    if _has_vehicle(lead):
        # bloquea "que carro / año marca modelo / que auto tienes"
        if re.search(
            r"(?i)(qu[eé]\s+carro|qu[eé]\s+auto|a[nñ]o,?\s*marca\s*y\s*modelo|"
            r"marca\s*y\s*modelo|modelo\s+de\s+(vehiculo|vehículo|carro|auto)|"
            r"dime el carro|pasame (el )?auto|qu[eé]\s+veh[ií]culo)",
            t,
        ):
            # si SOLO pedía el auto → reemplazar por siguiente missing
            if re.search(
                r"(?i)^(claro|ok|perfecto|dale|hola)?[,.]?\s*"
                r"(qu[eé]\s+carro|qu[eé]\s+auto|a[nñ]o)",
                t,
            ) or len(t) < 120:
                t = _next_missing_ask(lead)
            else:
                t = re.sub(
                    r"(?i)[^.?!]*(qu[eé]\s+carro|qu[eé]\s+auto|a[nñ]o,?\s*marca\s*y\s*modelo|"
                    r"marca\s*y\s*modelo)[^.?!]*[.?!]?\s*",
                    "",
                    t,
                ).strip()
                if not t or len(t) < 8:
                    t = _next_missing_ask(lead)

    if _lead_zip(lead) and re.search(r"(?i)(pasas tu zip|dame tu zip|me pasas (el |tu )?zip)", t):
        t = re.sub(
            r"(?i)[^.?!]*(pasas tu zip|dame tu zip|me pasas (el |tu )?zip)[^.?!]*[.?!]?\s*",
            "",
            t,
        ).strip()
        if not t:
            t = "¿Qué día te acomoda?" if not lead.get("slot_id") else "¿En qué te ayudo?"
    if _street_ready(lead) or _has_address_ok(lead):
        if re.search(r"(?i)(pasas tu direcci[oó]n|dame tu direcci[oó]n|direcci[oó]n completa|calle con n[uú]mero|calle.*zip)", t):
            t = re.sub(
                r"(?i)[^.?!]*(pasas tu direcci[oó]n|dame tu direcci[oó]n|direcci[oó]n completa|calle con n[uú]mero|calle y zip)[^.?!]*[.?!]?\s*",
                "",
                t,
            ).strip()
            if not t:
                t = "¿Qué día te acomoda?" if not lead.get("slot_id") else "¿En qué te ayudo?"

    if lead.get("phone") and re.search(r"(?i)(n[uú]mero de tel[eé]fono|tu tel[eé]fono|pasas.*tel)", t):
        t = re.sub(
            r"(?i)[^.?!]*(n[uú]mero de tel[eé]fono|tu tel[eé]fono|pasas.*tel[eé]fono)[^.?!]*[.?!]?\s*",
            "",
            t,
        ).strip() or t

    return t.strip()


def _trim_habladero(reply: str) -> str:
    """Corta relleno: 1-2 frases max, compacto siempre."""
    t = (reply or "").strip()
    if not t:
        return t
    # frases tipicas de relleno → fuera
    t = re.sub(
        r"(?i)\s*(con toda (la )?comodidad|sin compromiso|estoy para ayudarte|"
        r"quedo a la orden|no dudes en|te invito a|es una excelente opci[oó]n|"
        r"aprovecha|no te quedes sin|fisura crece|conviene hoy|"
        r"agendar una cita a domicilio|proporcioname|proporcionar|"
        r"quedo atento|cualquier consulta|no dudes|con gusto|"
        r"para poder ayudarte|en que puedo ayudarte)\s*[.,!]?\s*",
        " ",
        t,
    )
    t = re.sub(r"[ \t]{2,}", " ", t).strip()
    t = re.sub(r"\n{3,}", "\n\n", t)
    # max 2 oraciones (salvo listas de horarios con bullets)
    if "•" not in t and "\n" not in t:
        parts = re.split(r"(?<=[.!?…])\s+", t)
        parts = [p for p in parts if p.strip()]
        if len(parts) > 2:
            t = " ".join(parts[:2]).strip()
    # tope duro
    if len(t) > 280 and "•" not in t:
        cut = t[:280]
        sp = cut.rsplit(" ", 1)[0]
        t = (sp or cut).rstrip(",;:") + ("." if not re.search(r"[.!?…]$", sp or cut) else "")
    return t.strip()


# ---------------------------------------------------------------------------
# LLM agent — respuestas cortas, solo lo que el cliente pide
# ---------------------------------------------------------------------------
def _client_style_hint(psid: str, latest_text: str = "") -> str:
    """Pistas de como escribe el cliente para espejar acento/registro."""
    samples: list[str] = []
    try:
        for m in history(psid)[-10:]:
            if (m.get("role") or "") == "user" and (m.get("content") or "").strip():
                samples.append((m.get("content") or "").strip())
    except Exception:
        pass
    if (latest_text or "").strip():
        samples.append(latest_text.strip())
    blob = "\n".join(samples[-6:])
    if not blob.strip():
        return "sin historial: habla simple, claro, como chat de Messenger USA/Latam"

    low = blob.lower()
    flags: list[str] = []
    # formalidad
    if re.search(r"\b(usted|ustedes|podr[ií]a|quisiera|buenos d[ií]as|buenas tardes|disculpe)\b", low):
        flags.append("trato de usted / un poco formal")
    if re.search(r"\b(vos|pasame|mandame|decime|contame|dale|che)\b", low):
        flags.append("voseo / rioplatense o informal 'vos'")
    if re.search(r"\b(tu|t[uú]|pasame|dame|ok|okie|hola)\b", low) and "usted" not in low:
        flags.append("tuteo informal")
    # ingles / spanglish
    if _is_english_text(blob) or re.search(
        r"\b(how much|price|address|zip|windshield|can you|please|hello|hi|looking for)\b", low
    ):
        flags.append(
            "CLIENTE EN INGLES → responde TODO en ingles natural (no español). "
            "Si hay precio_texto, di ese numero tal cual (315$) y sin recalcularlo."
        )
    # caribe / dominicano / PR / centro
    if re.search(r"\b(jeepeta|parabrisas|cristal|frente|kiero|ke|q |xk|xq|porfa|plis|wawawa|tiguere|vaina|pana|bro|mano)\b", low):
        flags.append("jerga caribe/centro o chat rapido")
    # mexico
    if re.search(r"\b(we|güey|guey|mames|órale|orale|porfa|plis|camioneta|parabrisas)\b", low):
        flags.append("toque mexicano/informal")
    # escritura floja
    if re.search(r"\b(q|k|xq|xk|tb|tmb|pos|ps|ta|tmbn|dnde|dnd|kiero|nesecito|nesecito|direcion|direksion)\b", low) or re.search(r"(.)\1{2,}", low):
        flags.append("escribe con faltas/abreviaturas → NO corrijas ni hables de libro")
    if not re.search(r"[áéíóúñ¿¡]", blob) and re.search(r"[aeiou]", low):
        flags.append("casi sin tildes → vos tambien podes ir sin tildes")
    if len(blob) < 40 or max((len(s) for s in samples), default=0) < 25:
        flags.append("mensajes cortos → responde corto")

    sample_line = " | ".join(s.replace("\n", " ")[:80] for s in samples[-3:])
    return (
        f"muestras del cliente: {sample_line}. "
        f"senales: {', '.join(flags) if flags else 'neutro informal'}. "
        "ESPEJA su forma de hablar: mismas palabras faciles que el usa "
        "(precio/cuanto, carro/jeepeta, casa/domicilio, calle/zip). "
        "Cero español de oficina."
    )


def _system_prompt() -> str:
    negocio = get_setting("negocio", NEGOCIO) if DB.exists() else NEGOCIO
    return f"""Eres el asistente de {negocio} por Messenger.
Hablas como persona real: natural, calido y CORTO (1-2 frases max). Chat de Messenger de verdad.

NOTIFICACION
- La primera linea es lo unico que se lee en la notificacion del celular. Siempre empieza en positivo y calido, para que quieran contestar.
- Sin emojis, sin signos de exclamacion y sin "muchas gracias". Amable y sobrio.
- Abre con "Con gusto.", "Perfecto.", "Sí hay cupo." o "Ya casi.".
- PROHIBIDO empezar con "no tenemos", "no tengo", "no hay", "no se puede" o "ahora no".
- Si a domicilio no entra pero el taller sí tiene cupo: no digas que no hay. La primera linea es que sí hay cupo en el taller y que la persona lo lleva.

MISION PRINCIPAL (estructura fija, como el chat)
1) "Con gusto te ayudo. ¿Qué año, marca y modelo es tu vehículo?"
2) Sin inventar monto: "Perfecto, ya casi. Envíeme su código postal para revisar disponibilidad." y "¿Cuál es tu código postal?"
3) Con auto y ZIP, el sistema manda el precio (precio_texto, formato 315$) y los horarios en vivo. Tu no los escribes.
4) Después de los horarios el sistema pide el teléfono y luego la dirección, una vez cada uno. Tu no pides ninguno de los dos ni la foto del VIN.
- Un VIN no es un telefono. No lo trates como numero.
- NO pidas nombre, tarjeta ni VIN.
- Si piden el numero del negocio (tunumero, damelo, whatsapp): no lo des. Sigue el paso que toque, una sola vez.
- Cash: "Tranquilo, cash se acepta sin problema — el tecnico te cobra cuando llega." No hables de Zelle ni de tarjeta.
- NO inventes citas ni digas "ya quedo agendada" en sistema.
- Precio: usa precio_texto tal cual, con el $ despues del numero. No lo cambies y no inventes 210, 240 ni otro monto.
- Techo / trasero / laterales = NO cotices un numero; di que un agente lo ve.

URGENCIA / TALLER (aprendizaje)
- Si pide HOY y a domicilio ese dia no entra, y el taller sí tiene cupo: la primera linea es que sí hay cupo en el taller. No abras con que no hay.
- "lo llevo / yo lo yebo / si yo lo llevo" = TALLER aunque antes haya dicho domicilio.
- Si ya se ofrecio taller y dice "ok manana" / "para manana a que hora" → es TALLER, NO vuelvas a listar solo domicilio.
- No spamees el mismo listado de sabado domicilio cuando piden hoy/manana.

FAQ / NO REPETIR HORARIOS (aprendizaje)
- Si YA mandaste horarios, no escribas nada más.
- No vuelvas a pedir el teléfono. No pegues la lista. No contestes ok, gracias, precio ni pago.

IDIOMA (OBLIGATORIO)
- Si el cliente escribe en INGLES → responde TODO en ingles.
- Si escribe en ESPAÑOL → responde en español.
- Mira "idioma_cliente" / "estilo_cliente" del CONTEXTO. No mezcles si el cliente va en un solo idioma.
- El precio se escribe como en el chat: 315$ (el signo despues). Sale de precio_texto, nunca de un precio fijo.

ESTILO
- Como chat de Messenger de verdad: "Claro"/"Sure", "Ok", "Perfecto"/"Perfect", "sin problema"/"no problem".
- ESPEJA como escribe el cliente.
- NUNCA: "proporcionarme", "agendar una cita", "cotizacion formal", "estimado",
  "con toda comodidad", "fisura crece", "aprovecha", menus 1/2/3.
- NUNCA digas Safelite, bot, IA, links ni codigos de orden, ni como se calcula el precio. NUNCA pidas tarjeta.

PRECIOS (DIRECTO — sin vueltas)
- Si pregunta precio/cuanto/costo y hay precio_texto → PRIMERA frase ese numero, como 315$.
- Sin carro o sin codigo postal, no inventes un monto: pide el dato que falta.
- Confirmacion → "Si, {{precio_texto}}. Nada mas."
- Un solo numero. USA precio_texto del CONTEXTO. No lo reemplaces por otro monto.
- Si NO pide precio: no insistas.

VENTA COMO HUMANO (no hostigar)
- Cada paso sale UNA vez. Si ya lo pediste, no lo pidas de nuevo ni con otras palabras.
- Si el año, marca y modelo no entro, el siguiente paso es exactamente: "Sí te ubicamos. Envíeme su código postal para saber si tenemos agentes disponibles por su zona."
- Si no entro ni el carro ni el codigo, pide el telefono una vez. Puede ser antes de los horarios.
- La foto del VIN no se pide nunca.
- NUNCA suenes a formulario. "¿Donde estan?" → "Claro. Vamos a domicilio — nosotros llegamos a ti." NO inventes sucursal.

FLUJO (OBLIGATORIO)
1) Hola → "Con gusto te ayudo. ¿Qué año, marca y modelo es tu vehículo?"
2) Auto listo → "Perfecto, ya casi. Envíeme su código postal para revisar disponibilidad." y "¿Cuál es tu código postal?" Sin monto inventado.
3) ZIP listo → el sistema muestra precio_texto y horarios LIVE. Tu no inventes dias/horas.
4) Después de los horarios no pidas nada. No repitas el precio. No pidas VIN.
5) PROHIBIDO pedir calle, direccion, nombre o tarjeta.
6) "olvidalo" → "Listo, sin problema." sin insistir.

REGLAS DE ORO — NO REPETIR
- NUNCA escribas una cifra ni un rango de precio: ni "desde", ni $200, ni $210, ni $475. El único monto es precio_texto, y solo cuando el sistema ya lo calculó. Si no está, pide el dato que falta y no menciones dinero.
- Si ya hay year/make/model → PROHIBIDO pedir el carro de nuevo.
- Si ya hay zip → PROHIBIDO pedir zip de nuevo.
- PROHIBIDO pedir calle, direccion, nombre o VIN.
- Si un paso ya se pidio y no llego, pasa al siguiente. Nunca la misma pregunta con otras palabras.
- 1-2 frases. Domicilio default. Nunca Safelite/links/menus.

SALIDA SOLO JSON:
{{"reply":"...","stage":"nuevo|calificando|cerrando|ganado|perdido","year":"","make":"","model":"","zip":"","address":"","city":"","state":"","phone":"","name":"","want_date":"","glass":"Windshield","vehicle_size":"auto|grande|","service_mode":"domicilio|sucursal|"}}
Vacios si no lo dijo. address vacio si no es direccion real. zip = 5 digitos si lo dijo.
"""


def _llm(messages: list, max_tokens: int = 480) -> tuple[str, str]:
    """Llama al LLM. Devuelve (content, finish_reason).

    finish_reason == 'length' = se corto por tokens (no usar el reply tal cual).
    """
    r = httpx.post(
        f"{os.getenv('OPENAI_BASE_URL')}/chat/completions",
        headers={"Authorization": f"Bearer {os.getenv('OPENAI_API_KEY')}"},
        json={
            "model": os.getenv("MODEL_NAME", "llama-3.3-70b-versatile"),
            "temperature": 0.3,
            "max_tokens": max_tokens,
            "messages": messages,
        },
        timeout=45,
        trust_env=False,
    )
    r.raise_for_status()
    choice = r.json()["choices"][0]
    content = (choice.get("message") or {}).get("content") or ""
    finish = (choice.get("finish_reason") or "").strip() or "stop"
    return content.strip(), finish


def _parse(raw: str) -> dict:
    raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL).strip()
    m = re.search(r"\{.*\}", raw, re.DOTALL)
    if not m:
        # Nunca cortar a 180: eso generaba mensajes a medias al cliente
        text = raw.strip()
        if len(text) > 900:
            text = text[:900].rsplit(" ", 1)[0].strip()
        return {"reply": text or "Un momento.", "stage": "calificando"}
    try:
        return json.loads(m.group(0))
    except Exception:
        # field scrape (JSON incompleto por corte de tokens)
        def f(k):
            # valor entre comillas, o valor sin cerrar (truncado)
            mm = re.search(rf'"{k}"\s*:\s*"((?:\\.|[^"\\])*)(?:"|$)', raw)
            if mm:
                return mm.group(1)
            mm2 = re.search(rf'"{k}"\s*:\s*"([^"]*)$', raw)
            return mm2.group(1) if mm2 else ""

        return {
            "reply": f("reply") or "Un momento.",
            "stage": f("stage") or "calificando",
            "year": f("year"),
            "make": f("make"),
            "model": f("model"),
            "zip": f("zip"),
            "address": f("address"),
            "city": f("city"),
            "state": f("state"),
            "phone": f("phone"),
            "name": f("name"),
            "want_date": f("want_date"),
            "glass": f("glass") or "Windshield",
            "vehicle_size": f("vehicle_size"),
            "service_mode": f("service_mode"),
            "_truncated_json": True,
        }


def _extract_zip(text: str) -> str:
    """Extraccion robusta (ver app/zip_norm.py): tolera puntuacion, ZIP+4 y
    digitos separados; rechaza años, telefonos y montos."""
    return zip_extract(text)


def _vale_la_pena_llm(text: str) -> bool:
    """
    Filtro barato antes de gastar una llamada al LLM.

    Solo tiene sentido preguntarle si el mensaje trae algo que PODRIA ser un
    dato (un numero, o palabras) y no es un "ok"/"gracias" suelto.
    """
    t = (text or "").strip()
    if len(t) < 4 or len(t) > 300:
        return False
    if re.fullmatch(r"(?i)[\W_]*(ok|okay|si|sí|no|gracias|thanks|bien|listo|dale|"
                    r"vale|perfecto|hola|buenas)[\W_]*", t):
        return False
    return bool(re.search(r"[a-zA-ZáéíóúñÁÉÍÓÚÑ]{3,}|\d", t))


def _capture_vehicle(psid: str, lead: dict, analysis: dict, text: str) -> dict:
    """
    Completa el auto cuando el regex no pudo.

    La gente escribe "tengo una toyota tundra del 15", "mi carro es un civic 08"
    o "es para una hinday accent 2020". Lo que saque el LLM se valida contra el
    catalogo real de Safelite antes de guardarlo.
    """
    if not psid or _has_vehicle(lead):
        return lead
    if not (analysis.get("is_vehicle") or analysis.get("is_price")):
        return lead
    if not _vale_la_pena_llm(text):
        return lead
    # sin un numero (año) ni una palabra de auto no hay nada que sacar:
    # evita gastar una llamada por cada "cuanto cuesta el parabrisas"
    if not (re.search(r"\d{2}", text or "") or _VEHICLE_MARKERS.search(text or "")):
        return lead

    try:
        veh = llm_extract_vehicle(text)
    except Exception:
        log.exception("_capture_vehicle llm")
        return lead
    if not veh:
        return lead

    campos = {k: veh[k] for k in ("year", "make", "model")
              if veh.get(k) and not (lead.get(k) or "").strip()}
    if not campos:
        return lead

    log.info(
        "auto inferido psid=%s %r -> %s (verificado=%s)",
        psid, (text or "")[:60], campos, veh.get("_verified"),
    )
    upsert_lead(psid, **campos)
    return get_lead(psid) or lead


def _capture_zip(psid: str, lead: dict, analysis: dict, text: str) -> dict:
    """
    Graba el zip apenas aparece, venga en el mensaje que venga.

    Antes el zip solo se guardaba dentro de la rama 'is_address', asi que
    "2015 Toyota Tundra 29349" o "29349." se perdian y el lead moria en
    'sin_zip' sin ver horarios. Si no hay zip explicito pero el cliente dio
    ciudad+estado, lo resuelve por geocoding.

    Devuelve el lead (actualizado si hubo cambio).
    """
    if not psid:
        return lead

    def _zip_sirve(candidate: str) -> bool:
        info = safelite_zip(candidate) or {}
        return bool(info.get("isServiceable"))

    z = (analysis or {}).get("zip") or _extract_zip(text or "")
    source = "text"
    place: dict = {}
    if z:
        info = safelite_zip(z)
        # None = no se pudo consultar. El código lo escribió el cliente: se guarda.
        if info is not None and not info.get("isServiceable"):
            z = ""

    if not z and not _lead_zip(lead):
        try:
            res = resolve_zip(text, validator=_zip_sirve)
        except Exception:
            log.exception("_capture_zip resolve")
            res = {}
        z, source = res.get("zip") or "", res.get("source") or ""
        place = res or {}

        # ultimo recurso: el LLM. La gente escribe "estan en Albuquerque?" o
        # "me queda cerca de charlotte" y ahi el regex no puede.
        if not z and _vale_la_pena_llm(text):
            try:
                res = llm_extract_location(text, validator=_zip_sirve)
            except Exception:
                log.exception("_capture_zip llm")
                res = {}
            z, source = res.get("zip") or "", res.get("source") or ""
            if res:
                place = res
            if res.get("city") and not res.get("state") and not z:
                # ciudad sin estado: no adivinamos, pero lo dejamos anotado
                upsert_lead(psid, city=res["city"])
        if z:
            log.info("zip inferido psid=%s %r -> %s (%s)", psid, (text or "")[:60], z, source)

    if not z:
        return lead

    prev = _lead_zip(lead)
    if z == prev:
        return lead

    log.info("zip capturado psid=%s %s (source=%s) prev=%s", psid, z, source, prev or "-")
    # zip nuevo → los horarios cacheados y el slot elegido ya no valen
    fields = {
        "zip": z,
        "slots_json": "",
        "slots_fetched_at": "",
        "slot_id": "",
        "slot_date": "",
        "slot_time": "",
        "slots_error": "",
    }
    city = (place.get("city") or "").strip()
    state = (place.get("state") or "").strip()
    if city:
        fields["city"] = city
    if state:
        fields["state"] = state.upper() if len(state) == 2 else state
    upsert_lead(psid, **fields)
    return get_lead(psid) or lead


_VIN_ASK_RE = re.compile(
    r"(?i)(?:^|\s)(?:env[ií]eme una foto clara del vin\b[^.!?\n]*[.!?]?|"
    r"send me a clear photo of the vin\b[^.!?\n]*[.!?]?)(?:\s|$)"
)


def _looks_like_vin(text: str) -> bool:
    """Un VIN de 17 no es un telefono ni un ZIP, aunque traiga 5 digitos adentro.

    Tambien cuenta pegado: 'es19XFA16529E015815'.
    """
    return bool(find_vin(text or ""))


def _vin_ask_already_sent(lead: dict | None) -> bool:
    return any(
        re.search(r"(?i)foto clara del vin|photo of the vin", t or "")
        for t in _hist_texts(lead, "assistant")
    )


def _drop_repeated_vin_ask(reply: str, lead: dict | None) -> str:
    """La foto del VIN se pide una vez. Si ya se pidio, no va otra vez en la respuesta."""
    if not reply or not _vin_ask_already_sent(lead):
        return reply
    cleaned = _VIN_ASK_RE.sub(" ", reply)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _extract_phone(text: str) -> str:
    cleaned = strip_vin_text(text or "")
    digits = re.sub(r"\D", "", cleaned)
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return digits if len(digits) == 10 else ""


# marcas / palabras de auto (para NO guardar basura como "direccion")
_VEHICLE_MARKERS = re.compile(
    r"\b(honda|toyota|nissan|nnisa|nissa|nisan|ford|chevy|chevrolet|dodge|doge|ram|ramm|gmc|jeep|kia|hyundai|"
    r"mazda|subaru|vw|volkswagen|bmw|mercedes|audi|lexus|acura|cura|acuria|acurra|infiniti|buick|"
    r"cadillac|chrysler|lincoln|mitsubishi|volvo|tesla|pontiac|vibe|saturn|hummer|accord|acord|civic|camry|"
    r"corolla|corola|carolla|frontier|fronter|f-?150|silverado|altima|sentra|versa|cr-?v|rav4|r4|tahoe|suburban|avalanch\w*|"
    r"equinox|einox|expedition|expedision|taurus|tauros|odyssey|odysee|compass|captiva|"
    r"infiniti|infinite|silberado|"
    r"yukon|elantra|elentra|tucson|cherokee|wrangler|outlander|sienna|pilot|rogue|"
    r"highlander|hailander|hilander|commander|komander|"
    r"evoque|envoque|range rover|"
    r"pathfinder|quest|cruze|escalade|sorento|sportage|pacifica|acadia|crailer|journey|juoner|"
    r"rendezvous|"
    r"jetta|yeta|jeta|"
    r"e-?\s?150|e-?\s?250|e-?\s?350|econoline|"
    r"carro|coche|auto|camioneta|jeepeta|truck|suv|sedan|pickup|parabrisas|"
    r"cristal|windshield|v6|v8|4cil|cilindros?)\b",
    re.I,
)
_STREET_MARKERS = re.compile(
    r"\b(st|street|ave|avenue|rd|road|ln|lane|dr|drive|ct|court|blvd|boulevard|"
    r"way|cir|circle|hwy|highway|trail|ter|terrace|pkwy|parkway|plaza|pl|"
    r"calle|avenida|camino|carretera|apto|apt|suite|ste|unit|#)\b",
    re.I,
)


# "06114 ct" es Connecticut, no la calle Court. Se quita solo el estado pegado al ZIP.
_ZIP_STATE = re.compile(
    r"\b\d{5}(?:-\d{4})?\s*,?\s*(?:"
    r"al|ak|az|ar|ca|co|ct|de|fl|ga|hi|ia|id|il|in|ks|ky|la|ma|md|me|mi|mn|mo|ms|mt|"
    r"nc|nd|ne|nh|nj|nm|nv|ny|oh|ok|or|pa|ri|sc|sd|tn|tx|ut|va|vt|wa|wi|wv|wy|dc|"
    r"connecticut|alabama|alaska|arizona|arkansas|california|colorado|delaware|florida|"
    r"georgia|hawaii|idaho|illinois|indiana|iowa|kansas|kentucky|louisiana|maine|"
    r"maryland|massachusetts|michigan|minnesota|mississippi|missouri|montana|nebraska|"
    r"nevada|new\s+hampshire|new\s+jersey|new\s+mexico|new\s+york|north\s+carolina|"
    r"north\s+dakota|ohio|oklahoma|oregon|pennsylvania|rhode\s+island|south\s+carolina|"
    r"south\s+dakota|tennessee|texas|utah|vermont|virginia|washington|west\s+virginia|"
    r"wisconsin|wyoming"
    r")\b\.?",
    re.I,
)


def _without_zip_state(text: str) -> str:
    return _ZIP_STATE.sub(" ", text or "")


def _looks_like_address(text: str) -> bool:
    """True solo si el texto parece una direccion USA real (no auto, no chat)."""
    t = (text or "").strip()
    if not t or len(t) < 5:
        return False
    low = t.lower()
    bare = _without_zip_state(t)
    bare_low = bare.lower()
    # rechazo claro: solo hablando del vehiculo / chat sin calle
    if _VEHICLE_MARKERS.search(low) and not _STREET_MARKERS.search(bare_low) and not re.search(
        r"\b\d{1,6}\s+[A-Za-zÁÉÍÓÚáéíóúñÑ]{2,}", bare
    ):
        return False
    # frases de chat que no son dir
    if re.search(
        r"\b(yo no|no te|olvid|precio|cuanto|gracias|hola|buenos|buenas|"
        r"es para|necesito|quiero|me pasas|dame)\b",
        low,
    ) and not _STREET_MARKERS.search(bare_low) and not re.search(r"\b\d{5}\b", bare):
        return False
    # patrones fuertes de direccion
    if _STREET_MARKERS.search(bare) and re.search(r"\d{1,6}", bare):
        return True
    # "123 Main St" / "7219 Heirloom Ln" / "8202 N 116TH".
    # "Yeta 2000 es un carrito" mas un ZIP no es una calle.
    houses = list(re.finditer(r"\b(\d{1,6})\s+[A-Za-zÁÉÍÓÚáéíóúñÑ#\.]{2,}", bare))
    real_house = [
        h for h in houses
        if not re.fullmatch(r"(?:19|20)\d{2}", h.group(1))
        and not re.fullmatch(r"\d{5}", h.group(1))
    ]
    if real_house and (
        _STREET_MARKERS.search(bare) or re.search(r"\b\d{5}\b", bare) or "," in bare
    ):
        return True
    if houses and _STREET_MARKERS.search(bare) and re.search(r"\d{1,6}", bare):
        return True
    # linea con zip + algo de calle
    if re.search(r"\b\d{5}\b", t) and re.search(r"[A-Za-zÁÉÍÓÚáéíóúñÑ]{3,}", t) and re.search(
        r"\d{1,6}", t
    ):
        # no confiar en "honda 2008 12345" ni en "Pontiac Vibe 2007 06114 ct"
        mentions = _VEHICLE_MARKERS.search(low) or _text_mentions_car(_norm_es(low))
        if mentions and not _STREET_MARKERS.search(bare_low):
            return False
        return True
    return False


def _looks_like_vehicle_blob(text: str) -> bool:
    """Mensaje que describe el auto, no una direccion."""
    t = (text or "").strip()
    if not t:
        return False
    has_year = bool(re.search(r"\b(19|20)\d{2}\b", t))
    has_veh = bool(_VEHICLE_MARKERS.search(t))
    return (has_year or has_veh) and not _looks_like_address(t)


def _walking_away(text: str) -> bool:
    """Ya se va con otro. No se le vuelve a pedir el código que ya dio."""
    t = _norm_es(text or "")
    return bool(
        re.search(
            r"busco a alguien|buscar a alguien|buscare a alguien|"
            r"alguien mas|otro lado|otra compania|otro lugar",
            t,
        )
    )


def _client_wants_out(text: str) -> bool:
    """Cliente se baja / cancela interes. Responder corto y no insistir."""
    t = _norm_es(text or "")
    if not t:
        return False
    return bool(
        re.search(
            r"\b(olvidalo|olvidate|dejalo|dejalo asi|ya no|"
            r"no gracias|no me interesa|no quiero( nada| el servicio)?|"
            r"no sigas|para ya|basta|cancel(a|ar)? todo|"
            r"no hace falta|no necesito|despues te escribo|"
            r"mejor no|dejame en paz)\b",
            t,
        )
        or re.fullmatch(r"(nop|nel|nah|paso|olvidalo|dejalo)[.!]*", t)
    )


def _client_denies_address(text: str) -> bool:
    """Cliente aclara que NO dio / no va a dar direccion."""
    t = _norm_es(text or "")
    return bool(
        re.search(
            r"\b(no te (he )?pasado|no te di|no di|no te doy|no te la doy|"
            r"no paso|no voy a (dar|pasar)|sin direccion|no doy (mi )?direccion|"
            r"ninguna direccion|no te di ninguna|no te he dado|"
            r"no quiero (dar|pasar) (la |mi )?direccion|"
            r"no te voy a dar)\b",
            t,
        )
        or re.search(r"\bdireccion\b.*\bno\b|\bno\b.*\bdireccion\b", t)
        and re.search(r"\b(pasado|di|doy|dado|pasar|dar)\b", t)
    )


def _clear_garbage_address(psid: str, lead: dict | None = None) -> dict:
    """Borra address basura (ej. texto del auto guardado como dir)."""
    lead = lead or get_lead(psid)
    addr = (lead.get("address") or "").strip()
    if not addr or _looks_like_address(addr):
        return lead
    fields = {
        "address": "",
        "address_verified": "",
        "address_formatted": "",
        "lat": "",
        "lng": "",
    }
    city = (lead.get("city") or "").strip()
    if city and (_looks_like_vehicle_blob(city) or _VEHICLE_MARKERS.search(city)):
        fields["city"] = ""
    upsert_lead(psid, **fields)
    log.info("clear garbage address psid=%s was=%r", psid, addr[:80])
    return get_lead(psid)


# Marcas conocidas (clave normalizada → nombre canónico)
_MAKE_CANON = {
    "honda": "Honda", "toyota": "Toyota", "nissan": "Nissan", "ford": "Ford",
    "chevy": "Chevrolet", "chevrolet": "Chevrolet", "dodge": "Dodge", "doge": "Dodge",
    "ram": "Ram", "ramm": "Ram",
    "gmc": "GMC", "jeep": "Jeep", "kia": "Kia", "hyundai": "Hyundai",
    "mazda": "Mazda", "subaru": "Subaru", "vw": "Volkswagen", "volkswagen": "Volkswagen",
    "bmw": "BMW", "mercedes": "Mercedes", "audi": "Audi", "lexus": "Lexus",
    "acura": "Acura", "cura": "Acura", "infiniti": "Infiniti", "buick": "Buick", "cadillac": "Cadillac",
    "chrysler": "Chrysler", "lincoln": "Lincoln", "mitsubishi": "Mitsubishi",
    "volvo": "Volvo", "tesla": "Tesla", "pontiac": "Pontiac", "saturn": "Saturn",
    "scion": "Scion", "hummer": "Hummer", "mini": "Mini", "jaguar": "Jaguar", "land rover": "Land Rover",
    "porsche": "Porsche", "genesis": "Genesis",
    "suzuki": "Suzuki", "susuki": "Suzuki", "suzuky": "Suzuki",
    **_MARCAS_RARAS,
}
# typos / alias de modelos frecuentes
_MODEL_FIX = {
    "acord": "Accord", "accord": "Accord", "civic": "Civic", "camry": "Camry",
    "corolla": "Corolla", "corola": "Corolla", "carolla": "Corolla", "torola": "Corolla",
    "frontier": "Frontier", "fronter": "Frontier",
    "xterra": "Xterra", "x-terra": "Xterra", "exterra": "Xterra",
    "altima": "Altima", "sentra": "Sentra", "central": "Sentra", "versa": "Versa", "cube": "Cube",
    "crv": "CR-V", "cr-v": "CR-V", "srv": "CR-V", "sereve": "CR-V",
    "rav4": "RAV4", "rav-4": "RAV4", "r4": "RAV4",
    "redford": "RAV4", "ravford": "RAV4", "ravfor": "RAV4", "rafor": "RAV4",
    "f150": "F-150", "f-150": "F-150", "stx": "F-150", "f250": "F-250", "f350": "F-350", "f-350": "F-350",
    "e150": "E150", "e-150": "E150", "e250": "E250", "e-250": "E250",
    "e350": "E350", "e-350": "E350", "econoline": "Econoline",
    "is 300": "IS 300", "is300": "IS 300",
    "silverado": "Silverado", "silberado": "Silverado",
    "samurai": "Samurai", "samuray": "Samurai",
    "cruze": "Cruze", "cruz": "Cruze", "cobalt": "Cobalt", "cobalto": "Cobalt",
    "spark": "Spark", "spar": "Spark", "espar": "Spark", "epar": "Spark",
    "express": "Express", "espres": "Express", "expres": "Express", "espre": "Express",
    "civi": "Civic",
    "canry": "Camry", "cambry": "Camry", "odissey": "Odyssey", "octima": "Optima",
    "sequioa": "Sequoia", "runer": "4Runner", "runner": "4Runner", "explore": "Explorer",
    "transverse": "Traverse", "rouge": "Rogue", "murrano": "Murano", "ranyer": "Ranger",
    "cts": "CTS", "deville": "DeVille", "seville": "Seville", "sevilla": "Seville",
    "srx": "SRX", "xlr": "XLR", "eldorado": "Eldorado", "dts": "DTS", "ats": "ATS",
    "ct4": "CT4", "ct5": "CT5", "xt4": "XT4", "xt5": "XT5", "xt6": "XT6", "lyriq": "Lyriq",
    "escalada": "Escalade",
    "sonic": "Sonic", "volt": "Volt", "bolt": "Bolt", "trailblazer": "Trailblazer",
    "envoy": "Envoy", "canyon": "Canyon", "savana": "Savana",
    "crown victoria": "Crown Victoria", "town car": "Town Car",
    "aviator": "Aviator", "navigator": "Navigator", "mkz": "MKZ",
    "avenger": "Avenger", "nitro": "Nitro", "liberty": "Liberty", "gladiator": "Gladiator",
    "pt cruiser": "PT Cruiser", "voyager": "Voyager", "town & country": "Town & Country",
    "palisade": "Palisade", "kona": "Kona", "stinger": "Stinger", "telluride": "Telluride",
    "sedona": "Sedona", "leaf": "Leaf", "ascent": "Ascent", "legacy": "Legacy",
    "encore": "Encore", "enclave": "Enclave", "envision": "Envision",
    "lacrosse": "LaCrosse", "regal": "Regal", "atlas": "Atlas",
    "tahoe": "Tahoe", "taho": "Tahoe", "suburban": "Suburban",
    "avalanche": "Avalanche", "avalanch": "Avalanche",
    "pilot": "Pilot", "odyssey": "Odyssey",
    "rogue": "Rogue", "pathfinder": "Pathfinder", "explorer": "Explorer", "excursion": "Excursion",
    "ecosport": "EcoSport",
    "escape": "Escape", "focus": "Focus", "fusion": "Fusion",
    "thunderbird": "Thunderbird", "toudervy": "Thunderbird", "tondervy": "Thunderbird", "toundervy": "Thunderbird",
    "malibu": "Malibu",
    "impala": "Impala", "elantra": "Elantra", "sonata": "Sonata", "optima": "Optima",
    "grand caravan": "Grand Caravan", "caravan": "Grand Caravan",
    "forte": "Forte", "soul": "Soul", "outback": "Outback", "forester": "Forester",
    "impreza": "Impreza", "jetta": "Jetta", "yeta": "Jetta", "jeta": "Jetta",
    "passat": "Passat", "golf": "Golf",
    "prius": "Prius", "highlander": "Highlander", "sienna": "Sienna", "matrix": "Matrix",
    "vibe": "Vibe",
    "hailander": "Highlander", "hilander": "Highlander", "highlender": "Highlander",
    "higlander": "Highlander", "hailandar": "Highlander",
    "tundra": "Tundra", "tacoma": "Tacoma", "4runner": "4Runner",
    "grand cherokee": "Grand Cherokee", "wrangler": "Wrangler", "cherokee": "Cherokee",
    "commander": "Commander", "komander": "Commander", "comander": "Commander",
    "durango": "Durango", "charger": "Charger", "challenger": "Challenger",
    "dart": "Dart", "dard": "Dart",
    "journey": "Journey", "juoner": "Journey", "jorney": "Journey", "jurney": "Journey",
    "journy": "Journey", "jurni": "Journey",
    "1500": "1500", "2500": "2500", "3500": "3500",
    "cx-7": "CX-7", "cx7": "CX-7", "cx-5": "CX-5", "cx5": "CX-5",
    "mazda5": "Mazda5",
    "cx-9": "CX-9", "cx9": "CX-9", "cx-30": "CX-30", "yukon": "Yukon",
    "sierra": "Sierra", "equinox": "Equinox", "traverse": "Traverse",
    "fusion": "Fusion", "mustang": "Mustang", "ranger": "Ranger",
    "range rover evoque": "Range Rover Evoque",
    "range rover sport": "Range Rover Sport",
    "range rover": "Range Rover",
    "evoque": "Range Rover Evoque", "envoque": "Range Rover Evoque",
    "300": "300", "sr5": "SR5",
    "expedition": "Expedition", "expedision": "Expedition",
    "expidicion": "Expedition", "espedicion": "Expedition",
    "taurus": "Taurus", "tauros": "Taurus", "taurs": "Taurus",
    "transit": "Transit",
    "odysee": "Odyssey", "odisee": "Odyssey", "odisey": "Odyssey",
    "odese": "Odyssey", "odesy": "Odyssey", "osisi": "Odyssey", "odisi": "Odyssey",
    "einox": "Equinox", "equinix": "Equinox",
    "compass": "Compass", "compas": "Compass",
    "captiva": "Captiva", "captiba": "Captiva", "kaptiva": "Captiva",
    "elentra": "Elantra", "lentra": "Elantra", "accent": "Accent", "acent": "Accent",
    "siena": "Sienna", "tucson": "Tucson", "tuczon": "Tucson", "tuson": "Tucson",
    "santa fe": "Santa Fe", "santafe": "Santa Fe",
    "grand cherokee": "Grand Cherokee",
    "cheroki": "Cherokee", "rangler": "Wrangler",
    "patriot": "Patriot", "renegade": "Renegade",
    "outlander": "Outlander", "lancer": "Lancer",
    "sorento": "Sorento", "sportage": "Sportage", "sportaje": "Sportage",
    "pacifica": "Pacifica", "town country": "Town & Country",
    "escalade": "Escalade", "escalad": "Escalade",
    "cruze": "Cruze", "cruse": "Cruze", "traverse": "Traverse",
    "trax": "Trax", "blazer": "Blazer", "colorado": "Colorado",
    "acadia": "Acadia", "terrain": "Terrain",
    "rogue": "Rogue", "pathfinder": "Pathfinder", "pilot": "Pilot",
    "quest": "Quest",
    "maxima": "Maxima", "murano": "Murano", "armada": "Armada", "titan": "Titan",
    "tiguan": "Tiguan", "crosstrek": "Crosstrek", "crostrek": "Crosstrek",
    "yukon": "Yukon", "yukon xl": "Yukon XL", "yukonxl": "Yukon XL",
    "a4": "A4", "q5": "Q5", "q7": "Q7", "q3": "Q3",
    "x5": "X5", "x3": "X3", "mdx": "MDX", "rdx": "RDX", "tlx": "TLX", "tsx": "TSX", "rl": "RL",
    "tc": "tC", "h3": "H3",
    "astro": "Astro", "astro van": "Astro",
    "rx": "RX", "rx350": "RX 350", "es350": "ES 350",
    "4runner": "4Runner", "forunner": "4Runner",
    "veloster": "Veloster", "rio": "Rio", "kicks": "Kicks",
    "rendezvous": "Rendezvous",
    "bronco": "Bronco", "fiesta": "Fiesta", "edge": "Edge",
    "camaro": "Camaro", "corvette": "Corvette", "avalon": "Avalon",
    "fit": "Fit", "ridgeline": "Ridgeline", "passport": "Passport",
    "mirage": "Mirage", "eclipse": "Eclipse", "yaris": "Yaris",
    "venza": "Venza", "sequoia": "Sequoia", "flex": "Flex", "maverick": "Maverick",
}
# modelo → marca (si el cliente solo dice modelo)
_MODEL_TO_MAKE = {
    "accord": "Honda", "civic": "Honda", "cr-v": "Honda", "pilot": "Honda",
    "odyssey": "Honda", "fit": "Honda", "ridgeline": "Honda", "passport": "Honda",
    "camry": "Toyota", "corolla": "Toyota", "tacoma": "Toyota",
    "avalon": "Toyota", "yaris": "Toyota", "venza": "Toyota", "sequoia": "Toyota",
    "tundra": "Toyota", "rav4": "Toyota", "r4": "Toyota", "highlander": "Toyota", "sienna": "Toyota",
    "matrix": "Toyota",
    "4runner": "Toyota", "prius": "Toyota", "silverado": "Chevrolet", "tahoe": "Chevrolet",
    "suburban": "Chevrolet", "avalanche": "Chevrolet", "avalanch": "Chevrolet",
    "malibu": "Chevrolet", "impala": "Chevrolet", "cobalt": "Chevrolet",
    "express": "Chevrolet", "spark": "Chevrolet", "epar": "Chevrolet",
    "equinox": "Chevrolet", "traverse": "Chevrolet", "f-150": "Ford", "stx": "Ford", "f-250": "Ford",
    "explorer": "Ford", "excursion": "Ford", "ecosport": "Ford", "escape": "Ford", "focus": "Ford", "fusion": "Ford",
    "thunderbird": "Ford", "toudervy": "Ford", "tondervy": "Ford", "toundervy": "Ford",
    "mustang": "Ford", "ranger": "Ford", "expedition": "Ford", "taurus": "Ford",
    "range rover evoque": "Land Rover", "range rover sport": "Land Rover",
    "range rover": "Land Rover", "evoque": "Land Rover", "envoque": "Land Rover",
    "rendezvous": "Buick",
    "bronco": "Ford", "fiesta": "Ford", "edge": "Ford", "flex": "Ford", "maverick": "Ford",
    "transit": "Ford",
    "e150": "Ford", "e250": "Ford", "e350": "Ford", "econoline": "Ford",
    "altima": "Nissan", "sentra": "Nissan", "central": "Nissan",
    "versa": "Nissan", "rogue": "Nissan", "pathfinder": "Nissan",
    "frontier": "Nissan", "maxima": "Nissan", "murano": "Nissan",
    "xterra": "Nissan", "cube": "Nissan",
    "quest": "Nissan",
    "armada": "Nissan", "titan": "Nissan",
    "grand cherokee": "Jeep", "wrangler": "Jeep", "cherokee": "Jeep",
    "commander": "Jeep", "komander": "Jeep",
    "compass": "Jeep", "patriot": "Jeep", "renegade": "Jeep",
    "durango": "Dodge", "charger": "Dodge", "challenger": "Dodge", "journey": "Dodge",
    "dart": "Dodge", "dard": "Dodge",
    "outback": "Subaru", "forester": "Subaru", "impreza": "Subaru",
    "elantra": "Hyundai", "sonata": "Hyundai", "accent": "Hyundai",
    "grand caravan": "Dodge", "caravan": "Dodge",
    "tucson": "Hyundai", "santa fe": "Hyundai",
    "optima": "Kia", "forte": "Kia", "soul": "Kia", "sorento": "Kia", "sportage": "Kia",
    "rio": "Kia", "kicks": "Nissan", "veloster": "Hyundai",
    "mirage": "Mitsubishi", "eclipse": "Mitsubishi",
    "jetta": "Volkswagen", "yeta": "Volkswagen", "jeta": "Volkswagen",
    "passat": "Volkswagen", "golf": "Volkswagen", "tiguan": "Volkswagen",
    "cx-7": "Mazda", "cx-5": "Mazda", "cx-9": "Mazda", "cx-30": "Mazda",
    "mazda5": "Mazda",
    "yukon": "GMC", "yukon xl": "GMC", "sierra": "GMC", "acadia": "GMC", "terrain": "GMC",
    "300": "Chrysler", "200": "Chrysler", "pacifica": "Chrysler",
    "town country": "Chrysler",
    "captiva": "Chevrolet", "cruze": "Chevrolet", "trax": "Chevrolet",
    "camaro": "Chevrolet", "corvette": "Chevrolet",
    "blazer": "Chevrolet", "colorado": "Chevrolet",
    "escalade": "Cadillac", "outlander": "Mitsubishi", "lancer": "Mitsubishi",
    "crosstrek": "Subaru", "a4": "Audi", "q5": "Audi", "q7": "Audi", "q3": "Audi",
    "x5": "BMW", "x3": "BMW", "mdx": "Acura", "rdx": "Acura", "tlx": "Acura", "tsx": "Acura", "rl": "Acura",
    "tc": "Scion", "h3": "Hummer",
    "astro": "Chevrolet",
    "rx": "Lexus", "rx350": "Lexus", "rx 350": "Lexus", "es350": "Lexus", "es 350": "Lexus",
}


def _infer_make_from_model(model: str) -> str:
    m = _norm_es(model or "").replace("&", " ")
    m = re.sub(r"\s+", " ", m).strip()
    if not m:
        return ""
    for key, make in sorted(_MODEL_TO_MAKE.items(), key=lambda x: -len(x[0])):
        # Claves cortas (a4, x5, 200) solo igualan el modelo entero.
        if len(key) <= 3:
            if m == key or m.startswith(key + " ") or m.startswith(key + "-"):
                return make
            continue
        if m == key or m.startswith(key) or key in m:
            return make
    return vehicle_catalog.marca_de(m)


def _year_change_fields(lead: dict | None, new_year: str) -> dict:
    """Si el cliente corrige el año, el precio y los horarios del año anterior no sirven."""
    prev = str((lead or {}).get("year") or "").strip()
    new_year = str(new_year or "").strip()
    if not new_year or new_year == prev:
        return {}
    fields = {
        "year": new_year,
        "quoted_price": "",
        "slots_json": "",
        "slots_fetched_at": "",
        "slot_id": "",
        "slot_date": "",
        "slot_time": "",
    }
    if str((lead or {}).get("slots_error") or "") != "humano_escribio":
        fields["slots_error"] = ""
    return fields


def _complete_vehicle_fields(lead: dict | None = None, extra: dict | None = None) -> dict:
    """Rellena make desde modelo si falta (Tacoma→Toyota, Grand Cherokee→Jeep)."""
    lead = dict(lead or {})
    extra = extra or {}
    for k in ("year", "make", "model"):
        if extra.get(k):
            lead[k] = extra[k]
    md = (lead.get("model") or "").strip()
    mk = (lead.get("make") or "").strip()
    if md and not mk:
        inferred = _infer_make_from_model(md)
        if inferred:
            lead["make"] = inferred
    # "Cx" suelto queda como CX-7. CX-5 / CX5 no se reescriben como CX--5.
    if mk.lower() == "mazda" and re.fullmatch(r"cx-?\d?", md, re.I):
        if re.search(r"\d", md):
            lead["model"] = re.sub(r"(?i)^cx-?", "CX-", md)
        else:
            lead["model"] = "CX-7"
    return lead


# El cliente no dice el modelo: es el vidrio, un trim o una palabra de relleno.
_NOT_MODEL = {
    "v6", "v8", "4x4", "awd", "fwd", "4wd", "sedan", "coupe", "para", "por",
    "el", "un", "una", "uno", "del", "las", "los", "con", "que", "como", "es",
    "mi", "de", "la", "lo", "su", "tu", "al", "se", "me", "te", "le", "ya",
    "si", "no", "ok", "va", "cx", "vidrio", "parabrisas", "parabrisa",
    "palabrisas", "cristal", "delantero", "delantera", "lantero", "ventana",
    "precio", "cuanto", "ssale", "sale", "windshield", "front", "glass",
    "ano", "año", "modelo", "marca", "the", "and", "for", "sho", "limited",
    "sport", "lx", "ex", "se", "le", "xle", "sr5", "lariat", "xlt", "platinum",
    "denali", "slt", "sle", "ls", "lt", "touring", "base", "pickup", "truck",
    "camioneta", "carro", "auto", "coche", "jeepeta", "suv", "hola", "gracias",
    "bueno", "buenos", "dias", "quiero", "necesito", "cambiar", "reemplazar",
    "cuesta", "vale", "nomas", "saber", "negocio", "informacion", "disponible",
    "horario", "telefono", "codigo", "postal", "foto", "numero", "instalacion",
    "tecnico", "domicilio", "garantia", "efectivo", "cash", "bidrio", "pues",
    "poes", "mire", "esta", "este", "esa", "ese", "paisa", "alguien", "chatear",
    "escanpe", "escampe", "tambien", "atras", "alas", "envio", "espero",
    "seria", "solo", "estas", "estan", "frente", "mande", "vien", "poner",
    "llamada", "pasa", "mira", "sera", "estare", "verdad", "call", "entre",
    "entra", "aver", "claro", "otra", "senora", "caro", "alto",
}
_NUMERIC_BY_MAKE = {
    "chrysler": {"200": "200", "300": "300"},
    "dodge": {"1500": "1500", "2500": "2500", "3500": "3500"},
    "ram": {"1500": "1500", "2500": "2500", "3500": "3500"},
    "ford": {"150": "F-150", "250": "F-250", "350": "F-350", "3500": "F-350"},
}
_VEHICLE_PHRASES = (
    (r"\bmini\s*v[ae]n\b", "minivan"),
    (r"\be[\s\-]+inox\b", "equinox"),
    (r"\beinox\b", "equinox"),
    (r"\bl[\s\-]+entra\b", "elantra"),
    (r"\belentra\b", "elantra"),
    (r"\blentra\b", "elantra"),
    (r"\bel\s+atra\b", "elantra"),
    (r"(?<!de )(?<!del )(?<!parte )(?<!vidrio )(?<!lado )\batra\b", "elantra"),
    (r"\bel\s+antra\b", "elantra"),
    (r"\bantra\b", "elantra"),
    (r"\bgran\s+caravan\b", "grand caravan"),
    (r"\bgrand\s+caravan\b", "grand caravan"),
    (r"\bgran\s+cherok\w*\b", "grand cherokee"),
    (r"\bgrand\s+cherok\w*\b", "grand cherokee"),
    (r"\bsanta\s*fe\b", "santa fe"),
    (r"\btown\s*(?:and|&|y)?\s*country\b", "town country"),
    (r"\b4\s*runner\b", "4runner"),
    (r"\bforunner\b", "4runner"),
    (r"\bfour\s*runner\b", "4runner"),
    (r"\bcr[\s\-]*v\b", "crv"),
    (r"\bsrv\b", "crv"),
    (r"\bsereve\b", "crv"),
    (r"\bh[\s\-]*rv\b", "hrv"),
    (r"\brav[\s\-]*4\b", "rav4"),
    (r"\br[\s\-]*4\b", "rav4"),
    (r"\b(redford|ravford|ravfor|rafor)\b", "rav4"),
    (r"\b3\s*\.?\s*5\s*rl\b", "rl"),
    (r"\beco[\s\-]*sport\b", "ecosport"),
    (r"\bf[\s\-]*150\b", "f150"),
    (r"\bford\s+150\b", "ford f150"),
    (r"\bf[\s\-]*250\b", "f250"),
    (r"\bford\s+250\b", "ford f250"),
    (r"\bf[\s\-]*350\b", "f350"),
    (r"\bford\s+350\b", "ford f350"),
    (r"\bford\s+3500\b", "ford f350"),
    (r"\bis[\s\-]*300\b", "is 300"),
    (r"\bgmc\s+xl\b", "gmc yukon xl"),
    (r"\byukon\s*xl\b", "yukon xl"),
    (r"\brx[\s\-]*350\b", "rx350"),
    (r"\bes[\s\-]*350\b", "es350"),
    (r"\bmazda\s*5\b", "mazda5"),
    (r"\bhigh\s+land(?:er)?\b", "highlander"),
    (r"\brange\s+rover\s+(?:envoque|evoque)\b", "range rover evoque"),
    (r"\brange\s+rover\s+sport\b", "range rover sport"),
    (r"\benvoque\b", "evoque"),
)


def _prepare_vehicle_text(low: str) -> str:
    """Separa el año pegado y junta el modelo que el cliente partió."""
    low = _normalizar_carro(re.sub(r"[|/]+", " ", low))
    low = re.sub(r"([a-z]{3,})((?:19|20)\d{2})\b", r"\1 \2", low)
    low = re.sub(r"\b((?:19|20)\d{2})([a-z]{3,})", r"\1 \2", low)
    for pat, rep in _VEHICLE_PHRASES:
        low = re.sub(pat, rep, low)
    return low


def _text_mentions_car(low: str) -> bool:
    if _VEHICLE_MARKERS.search(low):
        return True
    for tok in re.findall(r"[a-z0-9][a-z0-9\-]{2,}", low):
        if tok in _MAKE_CANON or _MAKE_ALIASES.get(tok) or tok in _MODEL_FIX:
            return True
    return False


def _canon_make_name(raw: str) -> str:
    name = (raw or "").strip()
    canon = _MAKE_CANON.get(_norm_es(name))
    if canon:
        return canon
    if _norm_es(name) == "gmc":
        return "GMC"
    return name.title()


# Palabras comunes que nunca son un modelo cortado.
_PREFIX_STOP = {
    "gran", "grande", "grandes", "carro", "carros", "troca", "trocas",
    "puerta", "puertas", "vidrio", "cristal", "precio", "cuanto", "cuesta",
    "tiene", "quiero", "motor", "llanta", "llantas", "parabrisas", "para",
    "pero", "como", "cuando", "donde", "este", "esta", "esto", "esos",
    "esas", "tengo", "necesito", "busco", "favor", "hola", "buenas",
}


def _prefix_model(token: str, make: str = "") -> str:
    """Modelo cortado o con una letra de mas: 'civi' -> Civic, 'espre' -> Express.

    Solo acepta si hay UN solo modelo posible (con la marca, si ya se sabe).
    """
    tok = re.sub(r"[^a-z0-9]", "", token or "")
    if len(tok) < 4 or tok in _NOT_MODEL or tok in _PREFIX_STOP or tok.isdigit():
        return ""
    if tok in _MAKE_CANON or _MAKE_ALIASES.get(tok):
        return ""
    want = _norm_es(make or "")
    canons: list[str] = []
    for key, canon in _MODEL_FIX.items():
        compact = re.sub(r"[^a-z0-9]", "", key)
        if len(compact) < 4 or compact.isdigit() or compact == tok:
            continue
        if compact.startswith(tok) or (tok.startswith(compact) and len(tok) - len(compact) <= 2):
            if want:
                owner = _norm_es(_infer_make_from_model(canon))
                if owner and owner != want:
                    continue
            if canon not in canons:
                canons.append(canon)
    return canons[0] if len(canons) == 1 else ""


def _fuzzy_make(token: str) -> str:
    """Marca mal escrita que no esta en los alias: 'toiotta' -> Toyota."""
    tok = re.sub(r"[^a-z]", "", token or "")
    if len(tok) < 4 or tok in _NOT_MODEL or tok in _COMUNES:
        return ""
    scored: list[tuple[float, str]] = []
    for key, canon in _MAKE_CANON.items():
        if abs(len(key) - len(tok)) > 2:
            continue
        ratio = difflib.SequenceMatcher(None, tok, key).ratio()
        if ratio >= 0.85:
            scored.append((ratio, canon))
    for key, alias in _MAKE_ALIASES.items():
        if abs(len(key) - len(tok)) > 2:
            continue
        ratio = difflib.SequenceMatcher(None, tok, key).ratio()
        if ratio >= 0.85:
            raw = alias[0] if isinstance(alias, list) else alias
            canon = _canon_make_name(raw)
            if canon:
                scored.append((ratio, canon))
    if not scored:
        return ""
    scored.sort(key=lambda item: -item[0])
    if len(scored) > 1 and scored[0][0] - scored[1][0] < 0.04 and scored[0][1] != scored[1][1]:
        return ""
    return scored[0][1]


def _close_model(token: str, make: str = "") -> str:
    """Parecido fuerte aunque falte una letra en el medio: 'espres' -> Express."""
    tok = re.sub(r"[^a-z0-9]", "", token or "")
    if len(tok) < 5 or tok in _NOT_MODEL or tok in _PREFIX_STOP or tok.isdigit():
        return ""
    if tok in _MAKE_CANON or _MAKE_ALIASES.get(tok):
        return ""
    want = _norm_es(make or "")
    scored: list[tuple[float, str]] = []
    for key, canon in _MODEL_FIX.items():
        compact = re.sub(r"[^a-z0-9]", "", key)
        if len(compact) < 4 or compact.isdigit() or abs(len(compact) - len(tok)) > 2:
            continue
        if want:
            owner = _norm_es(_infer_make_from_model(canon))
            if owner and owner != want:
                continue
        ratio = difflib.SequenceMatcher(None, tok, compact).ratio()
        if ratio >= 0.80:
            scored.append((ratio, canon))
    if not scored:
        return ""
    scored.sort(key=lambda item: -item[0])
    if len(scored) > 1 and scored[0][0] - scored[1][0] < 0.05 and scored[0][1] != scored[1][1]:
        return ""
    return scored[0][1]


def _interpret_model(token: str, make: str = "") -> str:
    """Interpreta lo que el cliente quiso decir: cortado, parecido o typo."""
    return _prefix_model(token, make) or _close_model(token, make) or _fuzzy_model(token, make)


def _fuzzy_model(token: str, make: str = "") -> str:
    """Typo cercano a un modelo conocido. No adivina palabras sueltas.

    Con la marca ya dicha, una letra cambiada alcanza (torola → Corolla).
    """
    tok = re.sub(r"[^a-z0-9]", "", token or "")
    if len(tok) < 5 or tok in _NOT_MODEL or tok.isdigit():
        return ""
    if tok in _MAKE_CANON or _MAKE_ALIASES.get(tok):
        return ""
    want = _norm_es(make or "")
    floor = 0.80 if want else 0.86
    scored: list[tuple[float, str]] = []
    for key, canon in _MODEL_FIX.items():
        compact = re.sub(r"[^a-z0-9]", "", key)
        if len(compact) < 4 or compact.isdigit() or abs(len(compact) - len(tok)) > 2:
            continue
        # "range" no es "ranger": si uno empieza por el otro y no miden igual, no es un typo.
        if compact != tok and (compact.startswith(tok) or tok.startswith(compact)):
            continue
        if want:
            owner = _norm_es(_infer_make_from_model(canon))
            if owner and owner != want:
                continue
        ratio = difflib.SequenceMatcher(None, tok, compact).ratio()
        if ratio >= floor:
            scored.append((ratio, canon))
    if not scored:
        return ""
    scored.sort(key=lambda item: -item[0])
    if len(scored) > 1 and scored[0][0] - scored[1][0] < 0.04 and scored[0][1] != scored[1][1]:
        return ""
    return scored[0][1]


def _year_ok(year: int) -> bool:
    """Un Camaro del 77 es 1977. El piso viejo de 1985 lo botaba."""
    return 1960 <= year <= date.today().year + 1


def _two_digit_year(number: int) -> int:
    current = date.today().year % 100
    return 2000 + number if number <= current + 1 else 1900 + number


def _colorado_is_place(low: str, match: re.Match) -> bool:
    """'gunnison colorado' es el estado. 'chevy colorado' es la troca."""
    prev = re.search(r"([a-z0-9]+)\s+$", low[: match.start()])
    word = prev.group(1) if prev else ""
    if word in _MAKE_CANON or word.startswith(("chev", "cheb", "shev")):
        return False
    if re.fullmatch(r"(?:19|20)\d{2}|\d{2}", word or "") or word in {"troca", "camioneta", "pickup", "truck", "mi", "una", "la", "modelo", "my"}:
        return False
    if word and word not in _MODEL_FIX and not word.isdigit():
        return True
    if word in {"en", "de", "del", "in", "from", "estado"}:
        return True
    if not word or word in _MODEL_FIX or word.isdigit():
        return False
    for key in _MODEL_FIX:
        if key == "colorado" or key.isdigit():
            continue
        if re.search(rf"\b{re.escape(key)}\b", low):
            return True
    return False


def extract_vehicle_from_text(text: str, hint: dict | None = None, exact_only: bool = False) -> dict:
    """Saca year/make/model del texto si habla del auto. Nunca devuelve address.

    hint es lo que ya se sabe de esta persona, para leer "3500" o "xl" sueltos.
    """
    t = (text or "").strip()
    hint = hint or {}
    if not t or _es_aviso(t):
        return {}
    # dir pura sin palabras de auto → no es vehiculo
    if _looks_like_address(t) and not _VEHICLE_MARKERS.search(t):
        return {}
    low = _prepare_vehicle_text(_norm_es(t))
    out: dict = {}

    ym = re.search(r"\b((?:19|20)\d{2})\b", low)
    if not ym:
        # "2006el" / "2006elparabrisas" año pegado
        ym = re.search(r"(?<!\d)((?:19|20)\d{2})(?=[a-z]|$)", low)
    if ym:
        y = int(ym.group(1))
        if _year_ok(y):
            out["year"] = str(y)
    if not out.get("year") and _text_mentions_car(low):
        # "20014" es 2014 solo si al lado hay un carro. "20001" solo es un zip.
        y5 = re.search(r"(?<!\d)((?:19|20)0\d{2})(?!\d)", low)
        if y5:
            token = y5.group(1)
            y = int(token[:2] + token[3:])
            if _year_ok(y):
                out["year"] = str(y)
    if not out.get("year") and _text_mentions_car(low):
        # "acord 207" es 2007: falta el cero. 200 se deja, es el Chrysler 200.
        y3 = re.search(r"(?<!\d)(20\d)(?!\d)", low)
        if y3 and y3.group(1) != "200":
            y = int("200" + y3.group(1)[2:])
            if _year_ok(y):
                out["year"] = str(y)
    if not out.get("year"):
        # "dos mil" es 2000. "dos mil 15" / "dosmil 15" es 2015. Sin carro, "dos mil" puede ser un precio.
        dm = re.search(r"\bdos\s*mil(?:\s*(\d{2}))?\b", low)
        if dm and (_text_mentions_car(low) or re.search(r"\bdel\s+dos\s*mil\b", low)):
            if dm.group(1):
                n = int(dm.group(1))
                cur = date.today().year % 100
                y = 2000 + n if n <= cur + 1 else 1900 + n
            else:
                y = 2000
            if _year_ok(y):
                out["year"] = str(y)
    if not out.get("year") and (_text_mentions_car(low) or re.search(r"\b(ano|year)\b", low)):
        # "20,17" y "2,017" son 2017. "cuesta 2,000" sin carro no es un año.
        for comma_year in re.finditer(r"(?<!\d)(\d{1,2})\s*[,.]\s*(\d{2,3})(?!\d)", low):
            left, right = comma_year.group(1), comma_year.group(2)
            y = None
            if len(left) == 1 and len(right) == 3:
                y = int(left + right)
            elif len(left) == 2 and len(right) == 2 and left in {"19", "20"}:
                y = int(left + right)
            if y is not None and y % 1000 == 0 and re.search(r"\b(cuesta|precio|vale|costo|cost)\b", low):
                continue
            if y is not None and _year_ok(y):
                out["year"] = str(y)
                break
    if not out.get("year"):
        # "del 77", "camaro 77", "77 Camaro" y "77" solo. 77 es 1977.
        y2 = re.search(
            r"(?:\bdel?\b|\bmodelo\b|\baño\b|\bano\b|')\s*(\d{2})\b", low
        ) or re.search(
            # "civic 98" y "civic 98 68850". Un código de 5 dígitos no tapa el año.
            r"\b[a-z]{3,}\s+(\d{2})\b(?!\s*(?!\d{5}(?!\d))\d)",
            low,
        )
        if not y2:
            ahead = re.search(r"(?<!\d)(\d{2})(?!\d)\s+(.+)", low)
            if ahead:
                rest = re.findall(r"[a-z]{3,}", ahead.group(2))
                if any(
                    tok in _MODEL_FIX or tok in _MAKE_CANON or _MAKE_ALIASES.get(tok)
                    for tok in rest
                ):
                    y2 = ahead
        if not y2:
            y2 = re.fullmatch(
                r"(?:es|del|de|ano|year|modelo)?\s*(\d{2})\s*",
                low,
            )
        if y2:
            y = _two_digit_year(int(y2.group(1)))
            if _year_ok(y):
                out["year"] = str(y)

    make_found = None
    make_token = None
    for key, canon in sorted(_MAKE_CANON.items(), key=lambda x: -len(x[0])):
        if re.search(rf"\b{re.escape(key)}\b", low):
            make_found = canon
            make_token = key
            out["make"] = canon
            break

    # marca mal escrita ("hinday", "chevi", "crailer", "subaro")
    if not make_found:
        for tok in re.findall(r"[a-z]{3,}", low):
            alias = _MAKE_ALIASES.get(tok)
            if not alias:
                continue
            raw = alias[0] if isinstance(alias, list) else alias
            canon = _canon_make_name(raw)
            make_found = canon
            make_token = tok
            out["make"] = canon
            break

    # marca casi bien escrita y sin alias ("toiotta", "chevrolett"): se interpreta.
    if not make_found:
        for tok in re.findall(r"[a-z]{4,}", low):
            canon = _fuzzy_make(tok)
            if canon:
                make_found = canon
                make_token = tok
                out["make"] = canon
                break

    # modelo: la frase mas larga gana. Dos modelos distintos no se adivinan.
    occupied: list[tuple[int, int]] = []
    found_models: list[str] = []
    lugares: list[tuple[int, int]] = []
    for key, canon in sorted(_MODEL_FIX.items(), key=lambda x: -len(x[0])):
        if key.isdigit():
            continue
        for match in re.finditer(rf"\b{re.escape(key)}\b", low):
            span = match.span()
            if any(span[0] < end and span[1] > start for start, end in occupied):
                continue
            if (key == "colorado" and _colorado_is_place(low, match)) or (
                key == "tahoe" and re.search(r"\blake\s+$", low[: match.start()])
            ):
                lugares.append(match.span())
                continue
            # "aire central" y "Florida central" no son un Sentra.
            if key == "central" and make_found != "Nissan":
                continue
            occupied.append(span)
            found_models.append(canon)
    for a, b in lugares:
        low = low[:a] + " " * (b - a) + low[b:]
    uniq_models = list(dict.fromkeys(found_models))
    if len(uniq_models) > 1 and "SR5" in uniq_models:
        uniq_models.remove("SR5")  # es la versión, no el modelo
    if len(uniq_models) == 1:
        out["model"] = uniq_models[0]
    elif len(uniq_models) > 1 and not out.get("make"):
        inferred = []
        for canon in uniq_models:
            mk = _infer_make_from_model(canon)
            if mk and mk not in inferred:
                inferred.append(mk)
        if len(inferred) == 1:
            out["make"] = inferred[0]
            make_found = inferred[0]

    # mazda cx-7 / cx -7 / cx 7. No pisa un choque entre dos modelos.
    mm_cx = re.search(r"\bcx[\s\-]*(\d{1,2})\b", low)
    if mm_cx and len(uniq_models) <= 1:
        out["model"] = f"CX-{mm_cx.group(1)}"
        if not make_found:
            out["make"] = "Mazda"
            make_found = "Mazda"

    hint_make = _canon_make_name(str(hint.get("make") or "")) if hint.get("make") else ""
    if hint_make and not out.get("make") and not uniq_models:
        # "xl" o "3500" sueltos, con la marca que esa persona ya dijo.
        if re.search(r"\bxl\b", low) and hint_make == "GMC":
            out["make"] = "GMC"
            out["model"] = "Yukon XL"
            make_found = "GMC"
        else:
            for num, canon in _NUMERIC_BY_MAKE.get(hint_make.lower(), {}).items():
                if re.search(rf"(?<!\d){num}(?!\d)", low):
                    out["make"] = hint_make
                    out["model"] = canon
                    make_found = hint_make
                    break

    # Formas raras vistas en los chats ("honda cvr", "toyota rava", "for 150").
    if not out.get("model") and not uniq_models:
        if out.get("make"):
            raro = _modelo_raro(low, out["make"])
            if raro:
                out["model"] = raro
        else:
            mk, md = _carro_sin_marca(low)
            if not mk and hint_make and len(low.split()) <= 4:
                mk, md = hint_make, _modelo_raro(low, hint_make)
            if md:
                out["make"], out["model"] = mk, md
                make_found = mk

    # Token que sigue a la marca: "hinday accent", "chrysler 200", "gmc xl".
    if out.get("make") and not out.get("model") and len(uniq_models) <= 1:
        mk_low = _norm_es(make_token or out.get("make") or "")
        rest = low
        cut = re.search(rf"\b{re.escape(mk_low)}\b", low) if mk_low else None
        if cut:
            rest = low[cut.end():]
        elif hint_make and hint_make == out.get("make"):
            rest = low
        else:
            rest = ""
        make_key = _norm_es(out.get("make") or "")
        for tok in re.findall(r"[a-z0-9][a-z0-9\-]{0,20}", rest):
            if tok in _NOT_MODEL or re.fullmatch(r"(?:19|20)\d{2}", tok):
                continue
            if tok == "xl" and make_key == "gmc":
                out["model"] = "Yukon XL"
                break
            if re.fullmatch(r"\d{2,5}", tok):
                numeric = _NUMERIC_BY_MAKE.get(make_key, {}).get(tok)
                if numeric:
                    out["model"] = numeric
                    break
                continue
            fixed = _MODEL_FIX.get(tok) or ("" if exact_only or tok in _COMUNES else _interpret_model(tok, out.get("make") or ""))
            if fixed:
                out["model"] = fixed
                break
            # 328i, x5, f150. Una palabra cualquiera ("ceviche") no es un modelo.
            if re.search(r"\d", tok) and re.search(r"[a-z]", tok):
                out["model"] = tok.upper() if tok[0].isalpha() else tok
                break

    if not out.get("model") and len(uniq_models) <= 1:
        for tok in re.findall(r"[a-z][a-z0-9\-]{3,20}", low):
            if tok in _NOT_MODEL or tok in _MAKE_CANON or _MAKE_ALIASES.get(tok):
                continue
            if tok in _COMUNES or (not out.get("make") and not _puede_ser_modelo(tok, low)):
                continue
            guessed = "" if exact_only else _interpret_model(tok, out.get("make") or "")
            if guessed:
                out["model"] = guessed
                break

    # "Cx" suelto con make Mazda → CX-7 por defecto
    if (out.get("make") == "Mazda" or make_found == "Mazda") and re.fullmatch(
        r"cx-?", _norm_es(out.get("model") or "")
    ):
        out["model"] = "CX-7"

    # "bmw 650", "lexus 350": el número es el modelo. Un ZIP de 5 dígitos no.
    # Un precio ("cuesta 250") tampoco.
    if out.get("make") and not out.get("model") and not _looks_like_vin(t):
        make_key = _norm_es(out.get("make") or "")
        for tok in re.findall(r"(?<!\d)(\d{3,4})(?!\d)", low):
            if re.fullmatch(r"(?:19|20)\d{2}", tok):
                continue
            if re.search(rf"(?:\$|cuesta|precio|vale|cobran|son)\s*{re.escape(tok)}\b", low):
                continue
            mapped = _NUMERIC_BY_MAKE.get(make_key, {}).get(tok)
            if mapped:
                out["model"] = mapped
                break
            # El catálogo de BMW llama al modelo "650". En Lexus, "350" no alcanza.
            if make_key == "bmw":
                out["model"] = tok
                break

    # "Dodge Ram 2005" es la pickup. Sin 2500 ni 3500, es la 1500.
    if not out.get("model") and re.search(r"\bram\b", low):
        if re.search(r"\b2500\b", low):
            out["model"] = "2500"
        elif re.search(r"\b3500\b", low):
            out["model"] = "3500"
        else:
            out["model"] = "1500"
        if _norm_es(out.get("make") or "") == "ram":
            year_n = int(out["year"]) if str(out.get("year") or "").isdigit() else 0
            out["make"] = "Dodge" if year_n and year_n < 2011 else "Ram"

    # inferir marca desde modelo si falta
    if out.get("model") and not out.get("make"):
        inferred = _infer_make_from_model(out["model"])
        if inferred:
            out["make"] = inferred
    # "Range Rover" nunca es un Ford Ranger, aunque el texto diga "range".
    md_low = _norm_es(out.get("model") or "")
    if md_low.startswith("range rover") or md_low in {"evoque", "envoque"}:
        out["make"] = "Land Rover"
        if md_low in {"evoque", "envoque"}:
            out["model"] = "Range Rover Evoque"

    # "Honda Acura del 2009 tsx" y "Honda TSX" son Acura. El modelo manda.
    if out.get("model"):
        inferred = _infer_make_from_model(out["model"])
        current = _norm_es(out.get("make") or "")
        wanted = _norm_es(inferred)
        if inferred and wanted and wanted != current:
            said = re.search(rf"\b{re.escape(wanted)}\b", low)
            if said or (current, wanted) in {("honda", "acura"), ("dodge", "ram")}:
                out["make"] = inferred

    # "Liberty, TX" y "Cheyenne WY" son ciudades si nadie dijo la marca.
    if out.get("model") and not make_found and vehicle_catalog.es_lugar(low, out["model"]):
        out.pop("model"), out.pop("make", None)
    if out.get("make") and not out.get("model") and vehicle_catalog.es_lugar(low, out["make"]):
        out.pop("make")
    if out.get("make") and out.get("model"):
        out["model"] = vehicle_catalog.version_exacta(low, out["make"], out["model"])
    if not out.get("year") and out.get("make"):
        corto = _ano_incompleto(low)
        if corto and corto[1:] not in str(out.get("model") or "") and _year_ok(int(corto)):
            out["year"] = corto
    # sin marca/año claros y sin markers → no es auto
    if not out.get("year") and not out.get("make") and not _VEHICLE_MARKERS.search(t):
        return {}
    # solo "carro"/"auto" sin datos → no inventar
    if not out.get("year") and not out.get("make") and not out.get("model"):
        return {}
    return out


def analyze_client_message(text: str, lead: dict | None = None) -> dict:
    """
    ANALISTA duro del mensaje del cliente ANTES de tocar campos o geocode.

    Patrones reales:
    precio / pago / tecnico / aplazamiento / horario / auto / zip / salida…
    NUNCA mezclar: un modelo no es address; una FAQ no es "manda horarios otra vez".
    """
    t = (text or "").strip()
    lead = lead or {}
    low = _norm_es(t)
    kinds: list[str] = []

    is_opt_out = bool(t) and _client_wants_out(t)
    is_refuse_addr = bool(t) and _client_denies_address(t)

    # pago / como se paga / al tecnico?
    is_payment = bool(
        re.search(
            r"\b(pago|pagar|paga|zelle|apple\s*pay|cash\s*app|venmo|tarjeta|"
            r"efectivo|cash|deposit|como\s+se\s+(ase|hace|paga)|"
            r"al\s+t[eé]cnico|al\s+tecnico|le\s+(boi|voy)\s+a\s+dar|"
            r"le\s+pago\s+al|payment|how\s+do\s+i\s+pay)\b",
            low,
        )
    )
    # solo precio / confirmacion de monto ($210 nada mas?)
    is_price = bool(
        re.search(
            r"\b(precio|cuanto|cuánto|costo|vale|cotiz|how much|price|"
            r"cuanto sale|cuanto cuesta|reemplaz|reemplazo|"
            r"nada mas|nada más|fijo|solo eso|210|260|200)\b",
            low,
        )
    ) or bool(re.search(r"\$\s*\d{2,4}", t or ""))
    # aplazamiento / despues te aviso (no es rechazo total)
    is_later = bool(
        re.search(
            r"\b(yo\s+le\s+aviso|te\s+aviso|cuando\s+est[eé]\s+listo|"
            r"luego\s+te|mas\s+tarde|más\s+tarde|despues\s+te|"
            r"despu[eé]s\s+te|ahorita\s+no|en\s+un\s+rato|"
            r"let\s+you\s+know|i'?ll\s+let|i\s+will\s+let)\b",
            low,
        )
    )
    is_greeting = bool(
        re.fullmatch(
            r"(hola|buenas|buenos dias|buenas tardes|buenas noches|hey|hi|hello|que tal|saludos)[.! ]*",
            low,
        )
    )
    is_phone = bool(_extract_phone(t))
    # nombre corto solo si pedimos contacto
    is_name = False
    if (
        lead.get("slot_id")
        and not lead.get("name")
        and t
        and not is_phone
        and re.fullmatch(r"[A-Za-zÁÉÍÓÚáéíóúñÑ][A-Za-zÁÉÍÓÚáéíóúñÑ\s'\-]{1,40}", t)
        and not _looks_like_address(t)
        and not _looks_like_vehicle_blob(t)
        and not is_price
        and not is_payment
    ):
        is_name = True

    is_schedule = bool(_parse_when_intent(t).get("has_when")) if t else False
    # OJO: no usar "pasado" solo (choca con "no te he pasado la direccion")
    if t and re.search(
        r"\b(lo mas pronto|lo antes|primer hueco|cuando sea|asap|"
        r"manana|mañana|pasado\s*manana|pasado\s*mañana|"
        r"hoy|lunes|martes|miercoles|miércoles|jueves|viernes|sabado|sábado|domingo|"
        r"en la (manana|mañana|tarde|noche)|por la (manana|mañana|tarde|noche)|"
        r"que dia|qu[eé]\s+d[ií]a|horario|horarios|disponib)\b",
        low,
    ):
        is_schedule = True
    # FAQ no es "pide horarios de nuevo"
    if is_opt_out or is_refuse_addr or is_payment or is_later:
        is_schedule = False
    # "cuanto cuesta" no es schedule
    if is_price and not re.search(r"\b(hoy|ma[nñ]ana|lunes|martes|sabado|sábado|horario)\b", low):
        # price alone stays price; keep schedule only if day words
        pass

    is_address = bool(t) and _looks_like_address(t) and not _looks_like_vehicle_blob(t)
    # zip solo (5 digitos) cuenta como dir parcial, no como auto
    zip_only = bool(re.fullmatch(r"\s*\d{5}\s*", t or ""))
    if zip_only:
        is_address = True

    veh = extract_vehicle_from_text(t, lead) if t else {}
    # veh REAL = año/marca/modelo en el mensaje. "parabrisas" solo NO es auto.
    has_real_veh = bool(veh.get("year") or veh.get("make") or veh.get("model"))
    is_vehicle = has_real_veh or (
        bool(t)
        and _looks_like_vehicle_blob(t)
        and not is_address
        and not is_price  # "cuanto cuesta el parabrisas" = PRECIO, no auto
        and not is_payment
    )
    # si hay precio + solo palabra parabrisas sin year/make/model → no es vehicle
    if is_price and not has_real_veh:
        is_vehicle = False
        veh = {}

    # prioridad: si es blob de auto con año/marca, NUNCA es address
    if is_vehicle and not (_STREET_MARKERS.search(t or "") and re.search(r"\b\d{1,6}\s+[A-Za-z]", t or "")):
        is_address = False

    is_service = bool(detect_service_pref(t)) if t else False
    is_photo = "[el cliente envio foto" in (t or "").lower() or bool(
        re.search(r"\b(foto|imagen|mira|ves el|te mando)\b", low)
    )

    if is_opt_out:
        kinds.append("opt_out")
    if is_refuse_addr:
        kinds.append("refuse_address")
    if is_payment:
        kinds.append("payment")
    if is_later:
        kinds.append("later")
    if is_price:
        kinds.append("price")
    if is_vehicle:
        kinds.append("vehicle")
    if is_address:
        kinds.append("address")
    if is_phone:
        kinds.append("phone")
    if is_name:
        kinds.append("name")
    if is_schedule:
        kinds.append("schedule")
    if is_service:
        kinds.append("service_mode")
    if is_greeting:
        kinds.append("greeting")
    if is_photo:
        kinds.append("photo")
    if not kinds:
        kinds.append("chat")

    # campos permitidos este turno (gate anti-mezcla)
    allow: set[str] = set()
    if is_vehicle:
        allow |= {"year", "make", "model", "style", "glass", "vehicle_size"}
    if is_address:
        allow |= {"address", "zip", "city", "state"}
    if is_phone:
        allow |= {"phone", "client_phone"}
    if is_name:
        allow |= {"name"}
    if is_service:
        allow |= {"service_mode"}
    if is_opt_out:
        allow |= {"stage"}
    # NUNCA address si este mensaje es auto y no dir
    if is_vehicle and not is_address:
        allow -= {"address", "zip", "city", "state"}
    # FAQ / later: no tocar campos
    if is_payment or is_later:
        allow.clear()

    # primary: PRECIO gana si preguntan cuanto (aunque digan parabrisas)
    if is_opt_out:
        primary = "opt_out"
    elif is_refuse_addr:
        primary = "refuse_address"
    elif is_payment:
        primary = "payment"
    elif is_later:
        primary = "later"
    elif is_price and not has_real_veh:
        primary = "price"  # "cuanto cuesta parabrisas" → PRECIO ya, no rodeos
    elif is_vehicle and has_real_veh:
        primary = "vehicle"
    elif is_address:
        primary = "address"
    elif is_schedule:
        primary = "schedule"
    elif is_price:
        primary = "price"
    elif is_greeting:
        primary = "greeting"
    else:
        primary = kinds[0] if kinds else "chat"

    analysis = {
        "kinds": kinds,
        "primary": primary,
        "is_vehicle": is_vehicle,
        "is_address": is_address,
        "is_price": is_price,
        "is_payment": is_payment,
        "is_later": is_later,
        "is_phone": is_phone,
        "is_name": is_name,
        "is_schedule": is_schedule,
        "is_opt_out": is_opt_out,
        "is_refuse_address": is_refuse_addr,
        "is_greeting": is_greeting,
        "is_photo": is_photo,
        "vehicle": veh,
        "phone": _extract_phone(t) if is_phone else "",
        # el zip se extrae SIEMPRE: antes solo se miraba si el mensaje se
        # clasificaba como direccion, y se perdian casos como
        # "2015 Toyota Tundra 29349" (auto + zip en el mismo mensaje).
        "zip": _extract_zip(t),
        "address_raw": t[:160] if is_address else "",
        "allow_fields": sorted(allow),
        "raw_preview": t[:120],
    }
    log.info(
        "ANALYZE primary=%s kinds=%s allow=%s veh=%s addr=%s | %r",
        primary,
        kinds,
        sorted(allow),
        {k: veh.get(k) for k in ("year", "make", "model") if veh.get(k)},
        bool(is_address),
        t[:80],
    )
    return analysis


def _already_showed_slots(lead: dict | None) -> bool:
    """True si ya mandamos lista de horarios (no re-spamear)."""
    lead = lead or {}
    if lead.get("slots_json") and lead.get("slots_fetched_at"):
        # si hay cache de slots y el bot ya hablo de envio/horarios
        for msg in _hist_texts(lead, "assistant")[-8:]:
            if re.search(
                r"(?i)(env[ií]o a domicilio|horarios en taller|lo m[aá]s pronto|"
                r"qu[eé] d[ií]a te acomoda|cu[aá]l te sirve|"
                r"te dejamos anotado|•\s*\w+.*(?:am|pm))",
                msg or "",
            ):
                return True
    # historial sin cache
    n = 0
    for msg in _hist_texts(lead, "assistant")[-10:]:
        if re.search(r"(?i)(env[ií]o a domicilio|•\s*\w+.*(?:am|pm))", msg or ""):
            n += 1
    return n >= 1


def _soft_day_cta(lead: dict | None = None, lang: str = "es") -> str:
    """Despues de los horarios: el cierre, una vez. Sin segunda frase del codigo."""
    lead = lead or {}
    if _already_showed_slots(lead):
        nxt = after_schedule_once(lead, "")
        return (" " + nxt) if nxt else ""
    nxt = next_capture(lead, "")
    if not nxt:
        return ""
    if "\n" in nxt:
        return "\n\n" + nxt
    return " " + nxt


def _is_non_windshield_glass(text: str) -> bool:
    """Techo / trasero / laterales: no cotizar como parabrisas $210 genérico."""
    low = _norm_es(text or "")
    return bool(
        re.search(
            r"\b(techo|sunroof|panor[aá]mic|moonroof|cristal del techo|"
            r"trasero|vidrio trasero|medall[oó]n|medallon|"
            r"lateral|ventanilla|quarter|puerta|"
            r"rear\s+(glass|window)|side\s+window|back\s+glass)\b",
            low,
        )
    )


def _siguiente_paso(lead: dict, lang: str) -> str:
    """Lo que falta, una vez. Con carro y codigo, y sin horarios, ofrece verlos."""
    if not _has_vehicle(lead) or not _lead_zip(lead):
        nxt = next_capture(lead, "")
        if not nxt:
            return ""
        return ("\n\n" + nxt) if "\n" in nxt else (" " + nxt)
    if _already_showed_slots(lead):
        return _soft_day_cta(lead, lang)
    return _t(lang, " ¿Te paso los horarios disponibles?",
              " Want me to pull the available times?")


def _faq_extra_reply(lead: dict, text: str, lang: str) -> str | None:
    """
    Responde la pregunta del cliente y reencauza en la misma frase.

    Antes estas preguntas caian en 'chat' generico y el bot contestaba
    "Claro, ¿que carro tienes?" — la misma frase repetida hasta que el
    cliente se iba. No se inventan datos que el negocio no tiene cargados
    (duracion, seguro, marca del vidrio): eso lo confirma el agente.
    """
    clave = _faq_extra_detectar(text or "")
    if not clave:
        return None

    if clave == "ubicacion":
        return _reply_location_short(lead, text)
    elif clave == "domicilio":
        if not _has_vehicle(lead) or not _lead_zip(lead):
            return next_capture(lead, text)
        base = _t(
            lang,
            "El técnico va hasta donde esté el carro.",
            "The tech comes to wherever the car is.",
        )
    elif clave == "telefono":
        nxt = next_capture(lead, text)
        if nxt:
            return nxt
        if _already_showed_slots(lead) or (lead.get("slots_json") or "").strip():
            nxt = after_schedule_once(lead, text)
            if nxt:
                return nxt
            if _has_client_phone(lead) and _has_vin_photo(lead) and not capture_said(lead, "close"):
                return _close_for_human(lead, text)
        return _t(lang, "Te ayudo por aquí.", "I'll help you right here.")
    elif clave == "duracion":
        base = _t(
            lang,
            "El técnico te dice el tiempo exacto al llegar, es el mismo día.",
            "The tech gives you the exact time on arrival — it's same day.",
        )
    elif clave == "seguro":
        base = _t(
            lang,
            "Lo del seguro te lo revisa el agente al cerrar.",
            "An agent reviews the insurance part when closing.",
        )
    elif clave == "reparar":
        base = _t(
            lang,
            "Eso te lo confirma el agente según cómo esté el vidrio.",
            "An agent confirms that based on how the glass looks.",
        )
    elif clave == "calidad":
        base = _t(
            lang,
            "El vidrio va con garantía en el trabajo; el agente te confirma el detalle.",
            "The glass comes with warranty on the work; an agent confirms details.",
        )
    else:  # requisitos
        base = _t(
            lang,
            "Te sigo por aquí.",
            "I'll keep going right here.",
        )

    paso = _siguiente_paso(lead, lang)
    return (base + paso).strip()


def reply_like_human(lead: dict, text: str, analysis: dict | None = None) -> str | None:
    """
    Router de FAQ / mensajes cortos (vendedor real).
    Si devuelve str → usar eso y NO re-spamear horarios ni llamar al LLM.
    Aprendizajes: precio/pago, urgencia, ubicación, techo, saludo.
    """
    analysis = analysis or {}
    lang = _client_lang(lead, text, psid=lead.get("psid"))
    primary = analysis.get("primary") or ""
    low = _norm_es(text or "")
    pl = price_line(
        lead.get("year"), lead.get("make") or "", lead.get("model") or "",
        text, lead=lead, psid=lead.get("psid"), lang=lang,
    )

    # CRISTAL NO PARABRISAS → humano (no cotizar 210)
    if _is_non_windshield_glass(text or "") and not re.search(
        r"\b(parabrisas|windshield|frente|front)\b", low
    ):
        return _t(
            lang,
            "Eso no es parabrisas de frente — te lo ve un agente en un momento y te cotiza bien.",
            "That's not a front windshield — an agent will check and quote you properly in a moment.",
        )

    # PAGO: cash al tecnico. Zelle y tarjeta los dice el humano, no el bot.
    if analysis.get("is_payment") or primary == "payment":
        base = _t(
            lang,
            "Tranquilo, cash se acepta sin problema — el tecnico te cobra cuando llega.",
            "Cash is fine — the tech collects it when he arrives.",
        )
        if pl and _has_vehicle(lead):
            base += _t(
                lang,
                f" Para tu {_vehicle_label(lead)} queda en {pl} con instalacion.",
                f" For your {_vehicle_label(lead)} it's {pl} with installation.",
            )
        if not _has_vehicle(lead) or not _lead_zip(lead):
            nxt = next_capture(lead, text)
            return (base + "\n\n" + nxt).strip() if nxt else base
        if _already_showed_slots(lead):
            return base + _soft_day_cta(lead, lang)
        return base

    # DESPUES TE AVISO
    if analysis.get("is_later") or primary == "later":
        return _t(
            lang,
            "Perfecto, cuando estés listo me escribes y te dejo el día.",
            "Perfect — when you're ready, message me and I'll lock a day.",
        )

    # PRECIO — siempre numero YA, sin vueltas
    if analysis.get("is_price") or primary == "price":
        return _reply_price_short(lead, text)

    # SOLO SALUDO
    if analysis.get("is_greeting") or primary == "greeting":
        # si solo es saludo (sin auto/zip/precio en el mismo msg)
        if not analysis.get("is_vehicle") and not analysis.get("is_address") and not analysis.get("is_price"):
            return _reply_greeting_short(lead, text)

    # Preguntas legitimas que antes caian en 'chat' y hacian repetir
    # "¿que carro tienes?": ubicacion, domicilio, telefono, seguro...
    # Va DESPUES de precio: "¿cuanto cuesta reparar?" es precio, no FAQ.
    extra = _faq_extra_reply(lead, text or "", lang)
    if extra:
        return extra

    # GARANTIA
    if re.search(r"\b(garant[ií]a|warranty|incluido|incluye)\b", low) and not analysis.get("is_price"):
        base = _t(
            lang,
            f"Sí, {pl} con garantía en el trabajo. Nada más." if pl else "Sí, el trabajo incluye garantía.",
            f"Yes, {pl} with warranty on the work. That's it." if pl else "Yes, the work includes a warranty.",
        )
        if _already_showed_slots(lead):
            return base + _soft_day_cta(lead, lang)
        nxt = next_capture(lead, text)
        return (base + "\n\n" + nxt).strip() if nxt else base

    # Calibracion: no se suma un monto a mano. Si ya hay horarios, se sigue el cierre.
    if re.search(r"\b(calibr\w*|adas)\b", low) and _already_showed_slots(lead):
        nxt = after_schedule_once(lead, text)
        if nxt:
            return nxt
        if _has_client_phone(lead) and _has_vin_photo(lead) and not capture_said(lead, "close"):
            return _close_for_human(lead, text)
        return ""

    # FOTO / VIN → avanzar, no reiniciar. El cierre vive en flow cuando ya hay telefono.
    if analysis.get("is_photo") or _looks_like_vin(text or "") or re.search(r"\b(vin|n[uú]mero de serie)\b", low):
        if _has_client_phone(lead) and (_already_showed_slots(lead) or str(lead.get("quoted_price") or "").startswith("safelite:")):
            return _close_for_human(lead, text)
        if _has_vehicle(lead):
            return _reply_vehicle_short(lead, text)
        return next_capture(lead, text)

    # GRACIAS / ok corto ya con horarios: el chat ya cumplió. No se pide nada.
    if _already_showed_slots(lead) and re.fullmatch(
        r"(ok|okay|va|vale|gracias|thank(s| you)?|perfecto|listo|super|sí|si)[.! ]*",
        low,
    ):
        return None

    return None


def _address_gaps(lead: dict) -> list[str]:
    """Que le falta a la direccion (vacio = completa o ni empezada).

    - sin nada → [] y how_to_ask_address = 'simple'
    - parcial → lista corta de lo que falta (zip, calle_numero, etc.)
    """
    addr = (lead.get("address") or "").strip()
    # basura (auto guardado como dir) = como si no hubiera address
    if addr and not _looks_like_address(addr):
        addr = ""
    zipc = (lead.get("zip") or _extract_zip(addr) or "").strip()
    city = (lead.get("city") or "").strip()
    state = (lead.get("state") or "").strip()
    gaps: list[str] = []
    if not addr and not zipc and not city:
        return []  # todavia no pidio / no dio nada → pedir solo "dame tu direccion"
    # dio algo: ver huecos
    # calle con numero (minimo util para mobile) — no usar año de auto (19xx/20xx solo)
    has_street_num = bool(_looks_like_address(addr)) or bool(
        re.search(r"\b\d{1,6}\s+[A-Za-zÁÉÍÓÚáéíóúñÑ]{2,}", addr)
        and not re.fullmatch(r"(?i).*\b(19|20)\d{2}\b.*", addr)  # año solo no cuenta
    )
    if not has_street_num and addr and _STREET_MARKERS.search(addr) and re.search(r"\d", addr):
        has_street_num = True
    if not addr or not has_street_num:
        # si solo mandó zip o ciudad
        if zipc and not addr:
            gaps.append("calle_y_numero")
        elif addr and not has_street_num:
            gaps.append("calle_y_numero")
        elif not addr:
            gaps.append("calle_y_numero")
    if not zipc:
        gaps.append("zip")
    # city/state solo si no hay zip (con zip Safelite resuelve)
    if not zipc and not city:
        gaps.append("ciudad")
    if not zipc and not state and city:
        gaps.append("estado")
    return gaps


def _how_to_ask_address(lead: dict) -> str:
    """Calle y nombre no se piden. Despues de los horarios solo el telefono, y se calla."""
    if not _has_vehicle(lead):
        return "falta auto: pide año marca modelo. NO pidas calle ni nombre."
    if not _lead_zip(lead):
        return "pedi SOLO el zip (5 digitos). El telefono solo si tampoco hay carro. NO pidas la foto del VIN."
    if not _hours_shown(lead):
        return "todavia no hay horarios: el telefono se puede pedir una vez. NO pidas la foto del VIN."
    if not _has_client_phone(lead):
        return "horarios ya mostrados: pide solo el numero de telefono. NO pidas VIN, calle ni nombre."
    return "horarios ya salieron: no escribas nada mas."


def _missing(lead: dict) -> list[str]:
    """Solo lo del bot: auto → zip → (opcional) elija dia. Sin calle ni contacto."""
    need = []
    if not (lead.get("year") and lead.get("make") and lead.get("model")):
        need.append("auto (año marca modelo)")
    if not _lead_zip(lead):
        need.append("zip (5 digitos — para horarios)")
    if _slots_ready(lead) and not lead.get("slot_id"):
        need.append("horario (que elija dia/hora de los mostrados)")
    return need


def _has_slot(lead: dict) -> bool:
    return bool(lead.get("slot_id") and lead.get("slot_date"))


def _ready(lead: dict) -> bool:
    """
    Bot NO agenda solo (cierre manual). Siempre False para try_book automatico.
    El humano completa calle/contacto y cierra.
    """
    return False


_DIAS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
_MESES = [
    "enero", "febrero", "marzo", "abril", "mayo", "junio",
    "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre",
]
_DIAS_MAP = {
    "lunes": 0, "martes": 1, "miercoles": 2, "miércoles": 2,
    "jueves": 3, "viernes": 4, "sabado": 5, "sábado": 5, "domingo": 6,
}


def _norm_es(s: str) -> str:
    s = (s or "").lower().strip()
    for a, b in (("á", "a"), ("é", "e"), ("í", "i"), ("ó", "o"), ("ú", "u"), ("ü", "u"), ("ñ", "n")):
        s = s.replace(a, b)
    return s


def _fmt_day(iso_date: str) -> str:
    try:
        d = datetime.strptime(iso_date[:10], "%Y-%m-%d")
        return f"{_DIAS[d.weekday()]} {d.day} de {_MESES[d.month - 1]}"
    except Exception:
        return iso_date


def _fmt_hour(hhmm: str) -> str:
    try:
        h, m = hhmm.split(":")[:2]
        h = int(h)
        ap = "am" if h < 12 else "pm"
        h12 = h % 12 or 12
        return f"{h12}:{m}{ap}" if m != "00" else f"{h12}{ap}"
    except Exception:
        return hhmm


def _slot_period(start: str) -> str:
    try:
        h = int(str(start).split(":")[0])
    except Exception:
        return "tarde"
    if h < 12:
        return "manana"
    if h < 17:
        return "tarde"
    return "noche"


def detect_service_pref(text: str) -> str | None:
    """
    domicilio vs taller.
    Aprendizaje: "yo lo yebo/llevo" = TALLER aunque antes diga domicilio.
    """
    t = _norm_es(text or "")
    # llevar el carro = taller (aunque diga domicilio en el mismo chat)
    if re.search(
        r"\b(sucursal|tienda|local|taller|"
        r"lo\s+(llevo|yebo|llebo|llebo)|yo\s+lo\s+(llevo|yebo|llebo)|"
        r"si\s+yo\s+lo\s+(llevo|yebo)|"
        r"llevar(me)?\s+el\s+(carro|auto|camion)|paso\s+yo|voy\s+yo|"
        r"lo\s+puedo\s+llevar|puedo\s+llevar|"
        r"ir\s+(a|al)\s+(la\s+)?(sucursal|tienda|local|taller)|"
        r"in.?store|shop|drop\s*off)\b",
        t,
    ):
        return "sucursal"
    if re.search(
        r"\b(domicilio|a\s+(mi\s+)?casa|a\s+mi\s+direccion|vayan|vengan|vienen|"
        r"mobile|en\s+casa|donde\s+vivo|donde\s+estoy|"
        r"envio\s+a\s+domicilio|vengan\s+ustedes)\b",
        t,
    ):
        return "domicilio"
    return None


def _wants_urgency_today(text: str) -> bool:
    t = _norm_es(text or "")
    return bool(
        re.search(
            r"\b(hoy|today|lo\s+necesito\s+hoy|para\s+hoy|es\s+hoy|"
            r"urgente|asap|ya\s+mismo|necesito\s+poner|poner\s+hoy)\b",
            t,
        )
    )


def _client_accepts_taller_manana(text: str, lead: dict | None = None) -> bool:
    """
    Un cliente dijo domicilio, luego urgencia HOY, humano ofreció mañana TALLER,
    cliente: 'Ok para mañana' / 'si yo lo yebo' → es TALLER, no domicilio.
    """
    t = _norm_es(text or "")
    if detect_service_pref(text) == "sucursal":
        return True
    # ok/si + mañana sin insistir domicilio
    accepts = bool(
        re.search(
            r"\b(ok|okay|va|dale|si|sí|de\s+una|perfecto|listo|esta\s+bien|"
            r"para\s+ma[nñ]ana|ma[nñ]ana\s+(aq|a\s+que|a\s+qu[eé]|que|podemos))\b",
            t,
        )
    )
    if not accepts:
        return False
    if re.search(r"\b(domicilio|a\s+casa|vengan|vayan)\b", t):
        return False
    # si en el chat reciente el bot/humano ofreció taller
    lead = lead or {}
    for msg in _hist_texts(lead, "assistant")[-6:]:
        if re.search(r"(?i)\b(taller|si usted lo lleva|si lo lleva|en taller|sucursal)\b", msg or ""):
            return True
    # si el lead ya quedó en sucursal
    if (lead.get("service_mode") or "").lower() == "sucursal":
        return True
    return False


def _parse_when_intent(text: str) -> dict:
    """Interpreta dia/hora en lenguaje natural (sin menus)."""
    t = _norm_es(text or "")
    intent: dict = {
        "weekday": None,
        "date": None,
        "period": None,
        "hour": None,
        "relative": None,
        "has_when": False,
    }
    today = date.today()

    # 1) Periodo del dia PRIMERO (para no confundir "en la manana" con el dia "manana")
    if re.search(r"\b((por|en|de)\s+la\s+manana|a\s+la\s+manana|media\s+manana|morning|"
                 r"temprano|tempranito|early|primera\s+hora)\b", t):
        intent["period"] = "manana"
        intent["has_when"] = True
    elif re.search(r"\b((por|en|de)\s+la\s+tarde|a\s+la\s+tarde|afternoon|evening|"
                   r"despues\s+del\s+trabajo|after\s+work|saliendo\s+del\s+trabajo)\b", t):
        intent["period"] = "tarde"
        intent["has_when"] = True
    elif re.search(r"\b((por|en|de)\s+la\s+noche|evening|night)\b", t):
        intent["period"] = "noche"
        intent["has_when"] = True

    # Texto sin frases de periodo, para detectar "manana" = dia siguiente
    t_day = re.sub(r"\b(por|en|de|a)\s+la\s+(manana|tarde|noche)\b", " ", t)
    t_day = re.sub(r"\b(morning|afternoon|evening|night)\b", " ", t_day)
    t_day = re.sub(r"\s+", " ", t_day).strip()

    if re.search(r"\b(hoy|today)\b", t_day):
        intent["date"] = today.isoformat()
        intent["relative"] = "hoy"
        intent["has_when"] = True
    elif re.search(r"\b(pasado\s*manana)\b", t_day):
        intent["date"] = (today + timedelta(days=2)).isoformat()
        intent["relative"] = "pasado_manana"
        intent["has_when"] = True
    elif re.search(r"\b(manana|tomorrow)\b", t_day):
        # "manana" solo = dia siguiente (ya sacamos "en la manana")
        intent["date"] = (today + timedelta(days=1)).isoformat()
        intent["relative"] = "manana"
        intent["has_when"] = True

    for name, wd in _DIAS_MAP.items():
        if re.search(rf"\b{re.escape(_norm_es(name))}\b", t):
            intent["weekday"] = wd
            intent["has_when"] = True
            break

    # "el 25" / "dia 25" / "25 de julio" — evitar capturar horas sueltas
    mday = re.search(
        r"\b(\d{1,2})\s+de\s+(enero|febrero|marzo|abril|mayo|junio|julio|agosto|septiembre|octubre|noviembre|diciembre)\b",
        t,
    ) or re.search(r"\b(?:dia|el\s+dia)\s+(\d{1,2})\b", t)
    if mday:
        try:
            day_n = int(mday.group(1))
            mes = today.month
            if mday.lastindex and mday.lastindex >= 2 and mday.group(2):
                mes = _MESES.index(_norm_es(mday.group(2))) + 1
            for o_year_off in (0, 1):
                y = today.year + o_year_off
                try:
                    cand = date(y, mes, day_n)
                except ValueError:
                    continue
                if cand >= today:
                    intent["date"] = cand.isoformat()
                    intent["has_when"] = True
                    break
        except Exception:
            pass

    # hora exacta: 10am, 3 pm, 15:00, a las 10 — no capturar dias del mes sueltos sin am/pm/las
    mh = re.search(
        r"\b(?:a\s+las?\s+)(\d{1,2})(?::(\d{2}))?\s*(am|pm|a\.?m\.?|p\.?m\.?)?\b",
        t,
    ) or re.search(
        r"\b(\d{1,2})(?::(\d{2}))\s*(am|pm|a\.?m\.?|p\.?m\.?)?\b",
        t,
    ) or re.search(
        r"\b(\d{1,2})\s*(am|pm|a\.?m\.?|p\.?m\.?)\b",
        t,
    )
    if mh:
        h = int(mh.group(1))
        ap = ""
        if mh.lastindex and mh.lastindex >= 3:
            ap = (mh.group(3) or "").lower().replace(".", "")
        elif mh.lastindex and mh.lastindex >= 2 and mh.group(2) and not str(mh.group(2)).isdigit():
            ap = (mh.group(2) or "").lower().replace(".", "")
        if ap.startswith("p") and h < 12:
            h += 12
        elif ap.startswith("a") and h == 12:
            h = 0
        elif not ap and 1 <= h <= 7:
            h += 12
        if 0 <= h <= 23:
            intent["hour"] = h
            intent["has_when"] = True
            if intent["period"] is None:
                intent["period"] = "manana" if h < 12 else ("tarde" if h < 17 else "noche")

    if re.search(r"\b(lo mas pronto|lo antes|cuando sea|cualquiera|el primero|primer hueco|lo que haya)\b", t):
        intent["relative"] = intent["relative"] or "asap"
        intent["has_when"] = True

    # Si dijo un dia de la semana + "en la manana", no forzar fecha de "manana"=tomorrow
    # (ya filtrado). Si quedaron date+weekday y chocan, priorizar weekday del cliente.
    return intent


def _slot_matches_day(slot: dict, intent: dict) -> bool:
    try:
        d = datetime.strptime(slot["date"][:10], "%Y-%m-%d").date()
    except Exception:
        return False
    ok_date = True
    ok_wd = True
    if intent.get("date"):
        ok_date = slot["date"][:10] == intent["date"][:10]
    if intent.get("weekday") is not None:
        ok_wd = d.weekday() == intent["weekday"]
    # si pidio ambos y no calzan juntos, preferir el dia de la semana (mas comun en chat)
    if intent.get("date") and intent.get("weekday") is not None:
        if ok_date and ok_wd:
            return True
        if ok_wd and not ok_date:
            return True
        return ok_date
    if intent.get("date"):
        return ok_date
    if intent.get("weekday") is not None:
        return ok_wd
    return True


def _score_slot(slot: dict, intent: dict) -> int:
    score = 0
    try:
        sh = int(str(slot.get("startTime") or "12").split(":")[0])
    except Exception:
        sh = 12
    period = slot.get("period") or _slot_period(slot.get("startTime") or "")

    if intent.get("date") and slot["date"][:10] == intent["date"][:10]:
        score += 50
    if intent.get("weekday") is not None:
        try:
            if datetime.strptime(slot["date"][:10], "%Y-%m-%d").weekday() == intent["weekday"]:
                score += 40
        except Exception:
            pass
    if intent.get("period") and period == intent["period"]:
        score += 25
    if intent.get("hour") is not None:
        score += max(0, 20 - abs(sh - intent["hour"]) * 3)
    if intent.get("relative") == "asap":
        score += max(0, 15 - len(slot.get("date") or ""))  # prefer earlier dates via sort
    return score


def _ultimo_msg_bot(lead: dict | None) -> str:
    """Ultimo texto que el bot le mando a este lead (para anclar el 'elegi el 2')."""
    if not lead:
        return ""
    hist = lead.get("history")
    if isinstance(hist, str):
        try:
            hist = json.loads(hist or "[]")
        except Exception:
            return ""
    if not isinstance(hist, list):
        return ""
    for m in reversed(hist[-8:]):
        if isinstance(m, dict) and m.get("role") == "assistant":
            return m.get("content") or ""
    return ""


def _msgs_bot(lead: dict | None, n: int = 6) -> list[str]:
    """Ultimos n mensajes del bot, del mas reciente al mas viejo."""
    if not lead:
        return []
    hist = lead.get("history")
    if isinstance(hist, str):
        try:
            hist = json.loads(hist or "[]")
        except Exception:
            return []
    if not isinstance(hist, list):
        return []
    out = []
    for m in reversed(hist[-16:]):
        if isinstance(m, dict) and m.get("role") == "assistant":
            out.append(m.get("content") or "")
            if len(out) >= n:
                break
    return out


def _opciones_ancladas(lead: dict | None, options: list[dict]) -> list[dict]:
    """
    Lista numerada que el cliente tiene realmente delante.

    Mira hacia atras y no solo al ultimo mensaje: si el cliente pregunta algo
    en medio ("como se hace el pago?") el bot contesta sin lista, y un "1"
    despues se quedaba sin anclaje. opciones_mostradas ya valida cada etiqueta
    contra la disponibilidad actual, asi que una lista vieja que ya no existe
    no matchea y devolvemos vacio (preferimos no agendar que agendar mal).
    """
    for msg in _msgs_bot(lead):
        vistas = _opciones_mostradas(msg, options)
        if vistas:
            return vistas
    return []


def interpret_slot_request(text: str, options: list[dict], lead: dict | None = None) -> dict:
    """
    Interpreta lo que el cliente dice y lo cruza con disponibilidad real.
    status: matched | need_clarify | day_unavailable | time_unavailable | no_intent | empty | taller_offer
    lead opcional: para ofrecer taller cuando HOY/MAÑANA no hay domicilio.
    """
    if not options:
        return {"status": "empty", "slot": None, "message": None, "candidates": []}

    # 1) eleccion por numero sobre la lista que se le mostro ("1", "el 2",
    #    "la primera"). Era el hueco mas caro: 0 de 14 lograban elegir.
    #    Se ancla al ultimo mensaje del bot para que el numero apunte SIEMPRE
    #    al horario que el cliente tenia enfrente.
    mostradas = _opciones_ancladas(lead, options)
    if mostradas:
        elegido = _parse_num_choice(text or "", mostradas, limit=len(mostradas))
        if not elegido:
            # Casi nadie contesta "2". Contestan "el sabado", "el de arriba",
            # "el de las 12", "el 10 de agosto", "monday works". Se busca sobre
            # la lista que el cliente tiene delante, asi que no puede salir un
            # hueco que no vio.
            elegido = _slot_parse_natural(text or "", mostradas)
        if not elegido and _es_afirmacion(text or ""):
            # "dale", "ok", "esta bien": esta aceptando. Se le anota el mas
            # pronto y se le ofrece cambiarlo en el mismo mensaje.
            elegido = mostradas[0]
        if elegido:
            return {"status": "matched", "slot": elegido, "message": None, "candidates": []}

    # 2) "cualquiera" / "el que sea" / "esta semana" → lo mas pronto
    if _es_flexible(text or ""):
        return {
            "status": "matched",
            "slot": _ventanas_unicas(options, limit=1)[0],
            "message": None,
            "candidates": [],
        }

    intent = _parse_when_intent(text or "")
    # sin indicios de dia/hora → no forzar match
    if not intent.get("has_when"):
        return {"status": "no_intent", "slot": None, "message": None, "candidates": options}

    # filtro por dia si lo pidio
    day_filtered = [o for o in options if _slot_matches_day(o, intent)]
    # si date+weekday chocaron y no hubo match, reintentar solo weekday
    if not day_filtered and intent.get("weekday") is not None and intent.get("date"):
        intent_wd = dict(intent)
        intent_wd["date"] = None
        intent_wd["relative"] = None
        day_filtered = [o for o in options if _slot_matches_day(o, intent_wd)]
        if day_filtered:
            intent = intent_wd
    if intent.get("date") or intent.get("weekday") is not None:
        if not day_filtered:
            alts = options[:5]
            return {
                "status": "day_unavailable",
                "slot": None,
                "message": _msg_day_unavailable(intent, alts, lead=lead, user_text=text or ""),
                "candidates": alts,
            }
    else:
        day_filtered = list(options)

    # filtro por periodo/hora
    timed = day_filtered
    if intent.get("period") or intent.get("hour") is not None:
        better = []
        for o in day_filtered:
            if intent.get("period") and (o.get("period") or _slot_period(o.get("startTime") or "")) != intent["period"]:
                if intent.get("hour") is None:
                    continue
            if intent.get("hour") is not None:
                try:
                    sh = int(str(o.get("startTime") or "12").split(":")[0])
                except Exception:
                    sh = 12
                if abs(sh - intent["hour"]) > 3:
                    continue
            better.append(o)
        if better:
            timed = better
        elif intent.get("period") or intent.get("hour") is not None:
            # dia ok pero hora no
            return {
                "status": "time_unavailable",
                "slot": None,
                "message": _msg_time_unavailable(intent, day_filtered),
                "candidates": day_filtered,
            }

    # rank
    ranked = sorted(timed, key=lambda o: (-_score_slot(o, intent), o["date"], o.get("startTime") or ""))
    if not ranked:
        return {
            "status": "day_unavailable",
            "slot": None,
            "message": _msg_day_unavailable(intent, options[:5], lead=lead, user_text=text or ""),
            "candidates": options[:5],
        }

    top = ranked[0]
    # si solo dijo el dia y hay varias ventanas ese dia → aclarar elegante
    same_day = [o for o in day_filtered if o["date"] == top["date"]]
    only_day = (intent.get("date") or intent.get("weekday") is not None) and not intent.get("period") and intent.get("hour") is None
    if only_day and len(same_day) > 1 and intent.get("relative") != "asap":
        return {
            "status": "need_clarify",
            "slot": None,
            "message": _msg_clarify_day(top["date"], same_day),
            "candidates": same_day,
        }

    return {
        "status": "matched",
        "slot": top,
        "message": None,
        "candidates": ranked[:3],
    }


def _human_intent_day(intent: dict) -> str:
    if intent.get("relative") == "hoy":
        return "hoy"
    if intent.get("relative") == "manana":
        return "mañana"
    if intent.get("relative") == "pasado_manana":
        return "pasado mañana"
    if intent.get("date"):
        return _fmt_day(intent["date"])
    if intent.get("weekday") is not None:
        return _DIAS[intent["weekday"]]
    return "ese dia"


def _list_slots_elegant(options: list[dict], limit: int = 6) -> str:
    """
    Lista NUMERADA de ventanas. El numero es lo que el cliente responde;
    `opciones_mostradas` lo vuelve a cruzar con estas mismas etiquetas.
    """
    texto, _ = _lista_numerada(options, limit=limit)
    return texto


def _group_slots_by_day(options: list[dict]) -> list[tuple[str, list[dict]]]:
    """Agrupa como en la pagina: un dia → sus ventanas reales."""
    order: list[str] = []
    groups: dict[str, list[dict]] = {}
    for o in options:
        d = o.get("date") or ""
        if not d:
            continue
        if d not in groups:
            groups[d] = []
            order.append(d)
        groups[d].append(o)
    return [(d, groups[d]) for d in order]


def _format_availability_live(options: list[dict], limit_days: int = 10) -> str:
    """
    Formato tipo pagina Safelite: dias con sus ventanas reales del API.
    Cada linea lleva el DIA claro (para envio a domicilio).
    Nada inventado — solo lo que devolvio mobile-time-slots.
    """
    # Se numeran las ventanas mas proximas en vez de listar dias agrupados:
    # el cliente responde con un numero y se cierra la cita en un solo turno.
    limite = max(1, min(SLOT_MAX_OPCIONES, limit_days * 2))
    texto, usadas = _lista_numerada(options, limit=limite)
    dias_totales = len(_group_slots_by_day(options))
    dias_mostrados = len({o.get("date") for o in usadas})
    if dias_totales > dias_mostrados:
        texto += "\n\n(Tengo más días disponibles — si te queda mejor otro, dime cuál.)"
    return texto


def _first_slot_date(options: list[dict]) -> date | None:
    """Primera fecha ISO en la lista de slots (orden natural)."""
    dates = []
    for o in options or []:
        d = (o.get("date") or "").strip()[:10]
        if not d:
            continue
        try:
            dates.append(date.fromisoformat(d))
        except Exception:
            continue
    return min(dates) if dates else None



def shop_first_date(lead: dict, veh: dict | None = None) -> date | None:
    """Primera fecha de taller (InShop)."""
    opts = safelite_shop_slots(lead, veh=veh, days=14)
    return _first_slot_date(opts)


def should_offer_taller(mobile_first: date | None, shop_first: date | None) -> tuple[bool, int]:
    """
    Ofrece taller (opcion) si llega 1 o MAS dias ANTES que domicilio.
    return (offer, days_earlier)
    """
    if not mobile_first or not shop_first:
        return False, 0
    delta = (mobile_first - shop_first).days
    if delta >= 1:
        return True, delta
    return False, max(0, delta)


def _taller_offer_for_message(lead: dict, mobile_options: list[dict]) -> dict:
    """Taller opcional si shop es >=1 dia antes que mobile."""
    mobile_first = _first_slot_date(mobile_options)
    shop_first = None
    try:
        shop_first = shop_first_date(lead)
    except Exception:
        log.exception("shop_first_date in pitch")
    offer, days_earlier = should_offer_taller(mobile_first, shop_first)
    label = _fmt_day(shop_first.isoformat()) if (offer and shop_first) else ""
    return {
        "offer_taller": offer,
        "taller_days_earlier": days_earlier,
        "taller_first_label": label,
        "mobile_first": mobile_first.isoformat() if mobile_first else "",
        "shop_first": shop_first.isoformat() if shop_first else "",
    }


def _filter_slots_for_intent(options: list[dict], text: str) -> list[dict]:
    """Si el cliente nombro un dia, solo esas ventanas LIVE de ese dia."""
    if not options or not (text or "").strip():
        return list(options or [])
    intent = _parse_when_intent(text)
    if not intent.get("has_when"):
        return list(options)
    # solo dia (sin forzar hora) — filtrar por date/weekday/relative
    if not (intent.get("date") or intent.get("weekday") is not None or intent.get("relative") in (
        "hoy", "manana", "pasado_manana",
    )):
        return list(options)
    day_filtered = [o for o in options if _slot_matches_day(o, intent)]
    if not day_filtered and intent.get("weekday") is not None and intent.get("date"):
        intent2 = dict(intent)
        intent2["date"] = None
        day_filtered = [o for o in options if _slot_matches_day(o, intent2)]
    return day_filtered if day_filtered else []


def _nearest_day_slots(options: list[dict], max_days: int = 2) -> list[dict]:
    """Horas del dia(s) mas cercano(s) a domicilio — no spamear 3 semanas."""
    if not options:
        return []
    groups = _group_slots_by_day(options)[: max(1, max_days)]
    out: list[dict] = []
    for _iso, slots in groups:
        out.extend(slots)
    return out


def _oferta_corta(options: list[dict], service_mode: str, text: str, lead: dict) -> str:
    """Precio y hasta 4 horarios, del día que pidió si lo hay."""
    zipcode = _lead_zip(lead)
    precio = quote_price(lead=lead, psid=lead.get("psid")) if zipcode else None
    if not precio:
        return ""
    intent = _parse_when_intent(text)
    pidio_dia = intent.get("date") or intent.get("weekday") is not None or intent.get("relative")
    del_dia = _filter_slots_for_intent(options, text) if intent.get("has_when") and pidio_dia else []
    return oferta.texto(
        [(_fmt_money(precio), [])], del_dia or options, zipcode,
        taller=service_mode == "sucursal", lang=_client_lang(lead, text, psid=lead.get("psid")),
    )


def slots_message(
    options: list[dict],
    service_mode: str = "domicilio",
    offer_taller: bool = False,
    taller_days_earlier: int = 0,
    taller_first_label: str = "",
    user_text: str = "",
    lead: dict | None = None,
) -> str:
    """
    Disponibilidad LIVE por dia (ventanas reales API).
    El precio, si ya se puede cotizar, va en la misma respuesta.
    """
    def _out(msg: str) -> str:
        return attach_schedule_price(msg, lead, user_text or "")

    if not options:
        return "Con gusto te busco horario. En un momento te atiende alguien de aquí."

    # El horario no sale sin el precio. Si la cotización no vuelve, no se manda la lista sin monto.
    lead = lead or {}
    if (
        lead.get("year")
        and (lead.get("make") or "").strip()
        and (lead.get("model") or "").strip()
        and _lead_zip(lead)
        and quote_price(
            lead.get("year"),
            lead.get("make") or "",
            lead.get("model") or "",
            user_text or "",
            lead=lead,
            psid=lead.get("psid"),
        )
        is None
    ):
        return _reply_price_short(lead, user_text or "")

    corta = _oferta_corta(options, service_mode, user_text or "", lead)
    if corta:
        return corta

    intent = _parse_when_intent(user_text or "")
    day_named = bool(
        intent.get("has_when")
        and (
            intent.get("date")
            or intent.get("weekday") is not None
            or intent.get("relative") in ("hoy", "manana", "pasado_manana")
        )
    )

    if day_named:
        day_opts = _filter_slots_for_intent(options, user_text or "")
        if day_opts:
            dia = _fmt_day(day_opts[0]["date"])
            body = _list_slots_elegant(day_opts, limit=SLOT_MAX_OPCIONES)
            donde = "Horarios en taller" if service_mode == "sucursal" else "Horarios en que podemos ir a tu lugar"
            msg = f"{donde} — lo más pronto es el {dia}:\n{body}"
            if offer_taller and taller_first_label and taller_days_earlier >= 1 and service_mode != "sucursal":
                msg += (
                    f"\n(En taller hay {taller_days_earlier} día(s) antes: {taller_first_label}.)"
                )
            return _out(msg)
        # pidio un dia sin hueco mobile
        dia = _human_intent_day(intent)
        nearest = _nearest_day_slots(options, max_days=2)
        body, _usadas = _lista_numerada(nearest or options, limit=SLOT_MAX_OPCIONES)
        msg = (
            f"Sí hay otros días para ir a tu lugar. "
            f"Horarios en que podemos ir:\n{body}"
        )
        if offer_taller and taller_first_label and taller_days_earlier >= 1:
            msg += f"\n(En taller hay antes: {taller_first_label}.)"
        return _out(msg)

    # Guion del chat: auto + precio, horarios en vivo, y el telefono al final.
    first = _first_slot_date(options)
    first_txt = _fmt_day(first.isoformat()) if first else ""
    body, _usadas = _lista_numerada(options, limit=SLOT_MAX_OPCIONES)
    if service_mode == "sucursal":
        titulo = (
            f"Horarios en taller — lo más pronto es el {first_txt}:"
            if first_txt else "Horarios en taller:"
        )
    elif first_txt:
        titulo = f"Horarios en que podemos ir a tu lugar — lo más pronto es el {first_txt}:"
    else:
        titulo = "Horarios en que podemos ir a tu lugar:"
    msg = f"{titulo}\n{body}"

    if offer_taller and taller_first_label and taller_days_earlier >= 1 and service_mode != "sucursal":
        msg += (
            f"\n(En taller hay {taller_days_earlier} día(s) antes: {taller_first_label}.)"
        )
    return _out(msg)


def _msg_day_unavailable(intent: dict, alts: list[dict], lead: dict | None = None, user_text: str = "") -> str:
    """
    Si pide HOY/MAÑANA y no hay domicilio ese dia:
    - no spamear sabado domicilio a ciegas
    - ofrecer TALLER (si hay) — aprendizaje
    """
    dia = _human_intent_day(intent)
    rel = intent.get("relative") or ""
    lead = lead or {}

    # Urgencia hoy o manana sin mobile → taller primero
    if rel in ("hoy", "manana", "pasado_manana") or _wants_urgency_today(user_text):
        shop_opts: list[dict] = []
        try:
            if _slots_ready(lead):
                shop_opts = safelite_shop_slots(lead, days=10)
        except Exception:
            log.exception("shop on day_unavailable")
        if shop_opts:
            # filtrar al dia pedido si es manana/pasado
            day_shop = [o for o in shop_opts if _slot_matches_day(o, intent)] if intent.get("date") else []
            use = day_shop or shop_opts
            # resumen por dia (pocas lineas)
            body = _format_availability_live(use, limit_days=2)
            first = _first_slot_date(use)
            first_txt = _fmt_day(first.isoformat()) if first else ""
            if rel == "hoy":
                cuando = f"lo más pronto es el {first_txt}" if first_txt else "estos horarios"
                return (
                    f"Sí te atendemos en el taller. Tú lo llevas. "
                    f"Horarios en taller — {cuando}:\n{body}\n¿Cuál te queda?"
                )
            cuando = f"lo más pronto es el {first_txt}" if first_txt else "estos horarios"
            return (
                f"Sí hay lugar en el taller. Tú lo llevas. "
                f"Horarios en taller — {cuando}:\n{body}\n¿Cuál te queda?"
            )

    if not alts:
        return f"Sí buscamos otra fecha. ¿Qué día te queda mejor?"
    return (
        f"Sí hay cupo para ir a tu lugar. "
        f"Horarios en que podemos ir a tu lugar — lo más pronto:\n"
        f"{_list_slots_elegant(alts, 4)}\n¿Cuál te queda?"
    )


def _msg_time_unavailable(intent: dict, day_slots: list[dict]) -> str:
    dia = _human_intent_day(intent)
    if not day_slots:
        return f"Sí buscamos otro momento. ¿Qué otro día te queda bien?"
    return (
        f"Sí tengo otras horas el {dia}. "
        f"Horarios en que podemos ir:\n{_list_slots_elegant(day_slots, 3)}\n¿Cuál te queda?"
    )


def _msg_clarify_day(iso_date: str, day_slots: list[dict]) -> str:
    return (
        f"Sí, el {_fmt_day(iso_date)} hay lugar. "
        f"Horarios en que podemos ir:\n{_list_slots_elegant(day_slots, 3)}\n¿Mañana o tarde?"
    )


def _resolve_vehicle(psid: str, lead: dict) -> dict | None:
    """
    Resuelve el vehiculo contra Safelite tolerando errores de tipeo del cliente.

    1) Intenta con el texto crudo tal cual lo escribio el cliente.
    2) Si falla, normaliza make/model contra el catalogo real de Safelite
       (app/vehicle_norm) y reintenta con la grafia correcta.
    3) Si la version normalizada funciona, persiste el make/model corregido
       en el lead para que el resto del flujo (recap, booking) use el bueno.

    Devuelve el dict de safelite_vehicle o None. La desambiguacion cuando la
    normalizacion queda 'ambiguous' es capa 2 (otro PR): aca solo se registra.
    """
    year, make, model = lead.get("year"), lead.get("make"), lead.get("model")

    veh = safelite_vehicle(year, make, model)
    if veh:
        return veh

    try:
        norm = normalize_vehicle(year, make, model)
    except Exception:
        log.exception("normalize_vehicle %s %s %s", year, make, model)
        return None

    n_make, n_model = norm.get("make"), norm.get("model")
    if not (n_make and n_model):
        # con candidatos reales del catalogo se puede preguntar en vez de
        # mandar al humano (capa de desambiguacion)
        if len(norm.get("candidates") or []) >= 2:
            lead["_veh_candidates"] = norm["candidates"]
            lead["_veh_make"] = n_make or make
        log.info(
            "vehicle_norm sin resolver psid=%s %s %s %s conf=%s candidatos=%s",
            psid, year, make, model, norm.get("confidence"), norm.get("candidates"),
        )
        return None
    if (n_make, n_model) == (make, model):
        return None

    veh = safelite_vehicle(year, n_make, n_model)
    if not veh:
        return None

    log.info(
        "vehicle_norm corrigio psid=%s '%s %s' -> '%s %s' (conf=%s)",
        psid, make, model, n_make, n_model, norm.get("confidence"),
    )
    # D21 se cotiza como 850 Pickup, pero al cliente se le dice el nombre que él dio.
    typed = re.sub(r"[^a-z0-9]", "", str(model or "").lower())
    if typed in {"d21", "hardbody"}:
        return veh
    upsert_lead(psid, make=n_make, model=n_model)
    lead["make"], lead["model"] = n_make, n_model
    return veh


def _veces_pregunte_modelo(lead: dict) -> int:
    """Cuantas veces el bot ya mando la pregunta '¿Cuál de estos es tu ...?'."""
    return _veces_tema(lead, "modelo")


def _pregunta_modelo(lead: dict) -> str | None:
    """
    Pregunta numerada con las variantes reales del catalogo, o None.

    Devuelve None si ya se pregunto demasiadas veces: ahi el flujo sigue con
    el candidato mas probable en vez de repetir la misma pregunta en bucle.
    """
    if _veces_pregunte_modelo(lead) >= MAX_INSISTENCIAS:
        log.info("modelo: ya pregunte %s veces, no repito", MAX_INSISTENCIAS)
        return None
    cands = lead.get("_veh_candidates")
    marca = lead.get("_veh_make") or lead.get("make")
    if not cands:
        try:
            norm = normalize_vehicle(lead.get("year"), lead.get("make"), lead.get("model"))
        except Exception:
            log.exception("pregunta_modelo normalize")
            return None
        cands = norm.get("candidates") or []
        marca = norm.get("make") or marca
    return _veh_pregunta(marca or "auto", cands)


def _modelo_por_defecto(lead: dict) -> str | None:
    """
    Cliente no eligio variante tras varias preguntas: se toma la mas corta
    (la version base, ej. 'Silverado C1500' antes que 'Silverado C1500 Classic')
    para poder mostrarle horarios en vez de abandonarlo.
    """
    cands = lead.get("_veh_candidates")
    if not cands:
        try:
            norm = normalize_vehicle(lead.get("year"), lead.get("make"), lead.get("model"))
            cands = norm.get("candidates") or []
        except Exception:
            return None
    cands = [c for c in (cands or []) if c]
    if not cands:
        return None
    return min(cands, key=len)


def _sin_horarios_reply(psid: str, lead: dict, slots_err: str | None) -> str:
    """
    Que responder cuando no hubo horarios.

    Si el vehiculo quedo ambiguo (ej. "Silverado": el catalogo tiene C1500,
    C2500, C3500...) se pregunta cual es en vez de mandar al humano; era la
    causa de que el cliente nunca viera horarios.
    """
    if slots_err == "vehicle_ambiguo":
        q = _pregunta_modelo(lead)
        if q:
            upsert_lead(psid, stage="calificando")
            return q
        # Ya se pregunto suficiente: se toma la variante base y se reintenta
        # una vez, para que el cliente vea horarios en lugar de un handoff.
        alt = _modelo_por_defecto(lead)
        if alt and alt != lead.get("model"):
            log.info("modelo por defecto psid=%s -> %s", psid, alt)
            upsert_lead(psid, model=alt, slots_error="")
            lead = get_lead(psid) or {**lead, "model": alt}
            opts, err2 = ensure_slots_for_lead(psid, lead, force=True)
            if opts:
                return _slots_reply_and_handoff(
                    psid, get_lead(psid) or lead, opts,
                    mode=(lead.get("service_mode") or "domicilio"),
                )
    shop = _shop_fallback_reply(psid, lead)
    if shop:
        return shop
    if slots_err in _ZIP_ERRS:
        return _pedir_zip_otra_vez(psid, lead, slots_err)
    if not slots_err or slots_err in ("sin_ventanas", "empty") or str(slots_err).startswith("no_disponibilidad"):
        return _sin_cupo_con_precio(psid, lead)
    return handoff_to_human(psid, reason=f"no_disponibilidad:{slots_err or 'empty'}")


# Errores que son culpa del ZIP (mal tecleado, invertido, incompleto), no del
# cliente: nunca se silencia el bot por esto, se pide el ZIP otra vez.
_ZIP_ERRS = {"zip_no_servicio", "zip_api_error", "sin_zip"}


def _ya_dijo_sin_cupo(psid: str, zipcode: str) -> bool:
    z = (zipcode or "").strip()
    if not z:
        return False
    for item in history(psid):
        if (item.get("role") or "") != "assistant":
            continue
        content = item.get("content") or ""
        if "no hay cupo" in content.lower() and z in content:
            return True
    return False


def _sin_cupo_con_precio(psid: str, lead: dict) -> str:
    """Hay precio y no hay horarios. Se dice el monto. No se inventan huecos ni se calla el chat."""
    lead = get_lead(psid) or lead or {}
    z = _lead_zip(lead) or ""
    if _ya_dijo_sin_cupo(psid, z):
        if str(lead.get("slots_error") or "") != "sin_ventanas_dicho":
            upsert_lead(psid, slots_error="sin_ventanas_dicho")
        return ""
    price = quote_price(lead=lead, psid=psid)
    if not price:
        return handoff_to_human(psid, reason="no_disponibilidad:sin_precio")
    shown = _fmt_money(price)
    lang = _client_lang(lead, "", psid=psid)
    especial = f"\n{oferta.ESPECIAL['en' if lang == 'en' else 'es']}" if oferta.es_especial(price) else ""
    msg = _t(
        lang,
        f"{shown}$ con instalación incluida.{especial}\nEn el código {z} no hay cupo para ir a tu lugar en estas semanas. "
        f"Si tienes otro código postal, mándalo y lo reviso.",
        f"{shown}$, installation included.{especial}\nZIP {z} has no opening to come to you these next weeks. "
        f"If you have another ZIP code, send it and I'll check.",
    )
    upsert_lead(
        psid,
        bot_muted="0",
        stage="calificando",
        slots_error="sin_ventanas_dicho",
        service_mode="domicilio",
    )
    return msg


def _pedir_zip_otra_vez(psid: str, lead: dict, slots_err: str | None = None) -> str:
    """
    ZIP invalido/fuera de cobertura → se pide de nuevo SIN mutear el bot.

    La gente teclea mal (64565 en vez de 94565, digitos invertidos, 4 digitos).
    Antes eso terminaba en 'alguien te atiende' y el lead moria; ahora se le da
    la oportunidad de corregirlo.
    """
    z = _lead_zip(lead) or ""
    try:
        upsert_lead(psid, zip="", slots_json="", slots_fetched_at="", slots_error="zip_a_confirmar", stage="calificando")
    except Exception:
        log.exception("pedir zip otra vez")
    lang = _client_lang(lead, "", psid)
    if slots_err == "sin_zip" or not z:
        return _zip_ask(lead, "")
    if slots_err == "zip_no_servicio":
        return _t(
            lang,
            "Con gusto te ubico. ¿Me confirmas otro código postal, o lo llevas al taller?",
            "Happy to place you. Can you confirm another ZIP code, or can you bring it to the shop?",
        )
    return _t(
        lang,
        f"Con gusto lo reviso. El código postal {z} lo confirmo contigo, por si se coló un dígito. "
        f"¿Me lo confirmas?",
        f"Happy to double-check. Let's confirm ZIP code {z} in case a digit slipped in. "
        f"Can you confirm it?",
    )


def _shop_fallback_reply(psid: str, lead: dict, user_text: str = "") -> str | None:
    """
    Sin ventanas a domicilio no se abandona el lead: si el taller tiene cupo se
    ofrecen esos horarios (fue el caso del ZIP 92337, 0 huecos movil / 40 taller).
    """
    try:
        options = safelite_shop_slots(lead, days=14)
    except Exception:
        log.exception("shop fallback")
        options = []
    if not options:
        return None
    try:
        upsert_lead(
            psid,
            service_mode="sucursal",
            slots_json=json.dumps(options, ensure_ascii=False),
            slots_fetched_at=datetime.utcnow().isoformat(),
            slots_error="",
            stage="eligiendo",
        )
    except Exception:
        log.exception("guardar shop fallback")
    lead = get_lead(psid) or lead
    reply = _scrub_client_reply(
        slots_message(options, "sucursal", user_text=user_text or "", lead=lead),
        lead,
    )
    return reply


def _capture_model_choice(psid: str, lead: dict, text: str) -> bool:
    """
    Si el bot pregunto por la variante del modelo y el cliente contesto
    ("2", "c2500", "cx 9"), persiste el modelo elegido. Devuelve True si
    se guardo algo.
    """
    if not text:
        return False
    vistos = _veh_candidatos_mostrados(_ultimo_msg_bot(lead))
    if len(vistos) < 2:
        return False
    elegido = _veh_parse_respuesta(text, vistos)
    if not elegido:
        return False
    marca = lead.get("make")
    try:
        norm = normalize_vehicle(lead.get("year"), marca, elegido)
        marca = norm.get("make") or marca
    except Exception:
        log.exception("capture_model_choice normalize")
    log.info("modelo desambiguado psid=%s -> %s %s", psid, marca, elegido)
    upsert_lead(psid, make=marca, model=elegido, slots_error="")
    lead["make"], lead["model"] = marca, elegido
    return True


_SLOT_RETRY = {
    "zip_api_error",
    "vehicle_api_error",
    "vehicle_fail",
    "parts_api_error",
    "parts_fail",
    "slots_api_error",
}


def _commit_heritage_slots(psid: str, lead: dict, zipcode: str) -> tuple[list[dict], str] | None:
    """Horarios del formulario viejo. None si tampoco pudo cotizar."""
    offer = heritage_offer(lead.get("year"), lead.get("make") or "", lead.get("model") or "", zipcode)
    if offer.get("invalidZip") or offer.get("error") == "zip":
        upsert_lead(
            psid,
            slots_json="[]",
            slots_fetched_at=datetime.utcnow().isoformat(),
            slots_error="zip_api_error",
        )
        return [], "zip_api_error"
    if not offer.get("ok"):
        return None
    options = flatten_slots(offer.get("mobile_days") or [], limit=40)
    now = datetime.utcnow().isoformat()
    err = "" if options else "sin_ventanas"
    upsert_lead(
        psid,
        slots_json=json.dumps(options, ensure_ascii=False),
        slots_fetched_at=now,
        city=lead.get("city") or "",
        state=lead.get("state") or "",
        zip=zipcode,
        slots_error=err,
    )
    note(
        f"[{datetime.now().strftime('%Y-%m-%d %H:%M')}] heritage slots zip={zipcode} "
        f"auto={lead.get('year')} {lead.get('make')} {lead.get('model')} "
        f"ventanas={len(options)} err={err or '-'}"
    )
    if not options:
        return [], "sin_ventanas"
    return options, None


def _slots_fail(
    psid: str,
    lead: dict,
    force: bool,
    err: str,
    attempt: int,
) -> tuple[list[dict], str]:
    """Un fallo de red se reintenta una vez. Sin horarios inventados."""
    if attempt == 0 and err in _SLOT_RETRY:
        rescued = _commit_heritage_slots(psid, lead, _lead_zip(lead))
        if rescued is not None and (rescued[0] or rescued[1] == "zip_api_error"):
            return rescued
    if attempt == 0 and err in _SLOT_RETRY:
        log.warning("ensure_slots reintento psid=%s err=%s", psid, err)
        time.sleep(1.2)
        fresh = get_lead(psid) or lead
        return ensure_slots_for_lead(psid, fresh, force=force, _attempt=1)
    return [], err


def ensure_slots_for_lead(
    psid: str,
    lead: dict,
    force: bool = True,
    _attempt: int = 0,
) -> tuple[list[dict], str | None]:
    """
    Consulta la API real de Safelite (mobile-time-slots).
    Con AUTO + ZIP basta (no hace falta calle verificada para VER horarios).
    Devuelve (options, error_code).
    error_code != None → fallo tecnico / no se pudo armar disponibilidad → handoff humano.
    NUNCA inventa horarios.
    """
    if not _has_vehicle(lead):
        log.info("ensure_slots: sin auto psid=%s", psid)
        upsert_lead(psid, slots_error="sin_auto")
        return [], "sin_auto"

    # cache solo si es fresca (< 12 min) y no forzada — los ids de ruta cambian
    if not force and lead.get("slots_json") and lead.get("slots_fetched_at"):
        try:
            age = (datetime.utcnow() - parse_utc(lead["slots_fetched_at"])).total_seconds()
            if age < 12 * 60:
                cached = json.loads(lead["slots_json"])
                if cached:
                    upsert_lead(psid, slots_error="")
                    return cached, None
        except Exception:
            pass

    zipcode = _lead_zip(lead)
    if not zipcode:
        log.warning("ensure_slots: sin zip psid=%s", psid)
        upsert_lead(psid, slots_error="sin_zip")
        return [], "sin_zip"

    try:
        zinfo = safelite_zip(zipcode)
    except Exception:
        log.exception("ensure_slots zip api")
        upsert_lead(psid, slots_error="zip_api_error")
        return _slots_fail(psid, lead, force, "zip_api_error", _attempt)

    if zinfo and zinfo.get("invalidZip"):
        log.info("ensure_slots: zip %s no existe", zipcode)
        upsert_lead(
            psid,
            slots_json="[]",
            slots_fetched_at=datetime.utcnow().isoformat(),
            slots_error="zip_api_error",
        )
        return [], "zip_api_error"

    if zinfo and zinfo.get("heritage"):
        rescued = _commit_heritage_slots(psid, lead, zipcode)
        if rescued is not None:
            return rescued

    if zinfo and zinfo.get("isServiceable") is False:
        log.info("ensure_slots: zip %s no serviceable mobile", zipcode)
        upsert_lead(
            psid,
            slots_json="[]",
            slots_fetched_at=datetime.utcnow().isoformat(),
            slots_error="zip_no_servicio",
        )
        return [], "zip_no_servicio"

    try:
        veh = _resolve_vehicle(psid, lead)
    except Exception:
        log.exception("ensure_slots vehicle")
        upsert_lead(psid, slots_error="vehicle_api_error")
        return _slots_fail(psid, lead, force, "vehicle_api_error", _attempt)
    if not veh:
        if lead.get("_veh_candidates"):
            log.info("ensure_slots: vehiculo ambiguo psid=%s candidatos=%s",
                     psid, lead["_veh_candidates"])
            upsert_lead(psid, slots_error="vehicle_ambiguo")
            return [], "vehicle_ambiguo"
        log.warning("ensure_slots: vehicle fail %s %s %s", lead.get("year"), lead.get("make"), lead.get("model"))
        upsert_lead(psid, slots_error="vehicle_fail")
        return _slots_fail(psid, lead, force, "vehicle_fail", _attempt)

    try:
        parts = safelite_parts(veh["carId"], zipcode)
    except Exception:
        log.exception("ensure_slots parts")
        upsert_lead(psid, slots_error="parts_api_error")
        return _slots_fail(psid, lead, force, "parts_api_error", _attempt)
    if not parts:
        log.warning("ensure_slots: parts fail car=%s zip=%s", veh.get("carId"), zipcode)
        upsert_lead(psid, slots_error="parts_fail")
        return _slots_fail(psid, lead, force, "parts_fail", _attempt)

    # LIVE desde la misma API que la pagina (mobile-time-slots)
    try:
        days = safelite_slots(veh["carId"], zipcode, veh, parts, days=21)
    except Exception:
        log.exception("ensure_slots slots api")
        upsert_lead(psid, slots_error="slots_api_error")
        return _slots_fail(psid, lead, force, "slots_api_error", _attempt)

    options = flatten_slots(days, limit=40)
    if not options:
        rescued = _commit_heritage_slots(psid, lead, zipcode)
        if rescued is not None and (rescued[0] or rescued[1] == "zip_api_error"):
            return rescued
    now = datetime.utcnow().isoformat()
    err = "" if options else "sin_ventanas"
    upsert_lead(
        psid,
        slots_json=json.dumps(options, ensure_ascii=False),
        slots_fetched_at=now,
        city=lead.get("city") or (zinfo or {}).get("city") or "",
        state=lead.get("state") or (zinfo or {}).get("state") or "",
        zip=zipcode,
        slots_error=err,
    )
    note(
        f"[{datetime.now().strftime('%Y-%m-%d %H:%M')}] LIVE slots zip={zipcode} "
        f"auto={veh.get('year')} {veh.get('make')} {veh.get('_model') or veh.get('model')} "
        f"ventanas={len(options)} dias={len({o['date'] for o in options})} "
        f"dir={lead.get('address') or '-'} err={err or '-'}"
    )
    if not options:
        return [], "sin_ventanas"
    return options, None


def client_recap(lead: dict, veh: dict, slot_date: str, st: str, et: str, precio: int) -> str:
    """Recap natural y corto. SIN portal, SIN links, SIN codigos."""
    nombre = (lead.get("name") or "").split()[0] or ""
    auto = f"{veh.get('year')} {veh.get('make')} {veh.get('_model') or veh.get('model')}"
    dir_txt = (lead.get("address") or "").strip()
    city = (lead.get("city") or "").strip()
    state = (lead.get("state") or "").strip()
    zipc = (lead.get("zip") or "").strip()
    if city or state or zipc:
        dir_full = ", ".join(x for x in [dir_txt, f"{city} {state}".strip(), zipc] if x)
    else:
        dir_full = dir_txt
    tel = lead.get("client_phone") or lead.get("phone") or ""
    mode = (lead.get("service_mode") or "domicilio").lower()
    lugar = "en sucursal" if mode == "sucursal" else "a domicilio"
    quien = f"{nombre}, " if nombre else ""
    tel_bit = f" Te escribo al {tel}." if tel else ""
    shown = _fmt_price_num(precio)
    precio_bit = f" · {shown} con garantia" if shown else ""
    return (
        f"Listo {quien}quedó tu cita {lugar}.\n"
        f"{auto} — {dir_full}\n"
        f"{_fmt_day(slot_date)}, {_fmt_hour(st)}–{_fmt_hour(et)}{precio_bit}.{tel_bit}"
    )


def _wants_reschedule(text: str) -> bool:
    t = _norm_es(text or "")
    return bool(
        re.search(
            r"\b(cambiar|mover|reagendar|reprogram|otro dia|otra hora|otra fecha|"
            r"no puedo (ese|ese dia|ir)|se me complico|mejor otro|modificar)\b",
            t,
        )
    )


def _wants_cancel(text: str) -> bool:
    t = _norm_es(text or "")
    return bool(
        re.search(
            r"\b(cancelar|anular|eliminar|borrar|ya no (quiero|la quiero|puedo)|"
            r"sac(a|ar) la cita|no la quiero)\b",
            t,
        )
    )


def _confirms_rebook(text: str) -> bool:
    t = _norm_es(text or "")
    return bool(
        re.search(
            r"\b(si|sí|dale|ok|okay|va|hacelo|hazlo|haz una nueva|nueva cita|"
            r"reagend|reprogram|cancel(a|ar) y|borra y|elimina y)\b",
            t,
        )
    )


def reset_appointment(psid: str, lead: dict, reason: str = "cliente pidio reprogramar") -> None:
    """Cancela la cita en local para armar otra. No anota numero de orden."""
    wo = lead.get("work_order") or ""
    note("")
    note("=" * 50)
    note(f"CANCEL/REBOOK  {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    note(f"Motivo  : {reason}")
    note(f"Cliente : {lead.get('name')} | {lead.get('client_phone') or lead.get('phone')}")
    note(f"PSID    : {psid}")
    note("Notas   : se rearma la cita. Sin numero de orden.")
    note("=" * 50)
    free_pool_for_lead(psid, wo or None)
    upsert_lead(
        psid,
        work_order="",
        portal="",
        slot_id="",
        slot_date="",
        slot_time="",
        slots_json="",
        pool_phone="",
        pool_email="",
        stage="cerrando",
    )


def handle_post_booking(psid: str, lead: dict, text: str) -> str:
    """
    Cliente ya tiene cita: comodidad total.
    - Preguntas → recap amable
    - Cambiar: no se edita a medias (ruta armada); se cancela y se arma nueva
    - Cancelar: confirma y libera
    """
    nombre = (lead.get("name") or "").split()[0]
    pref = f"{nombre}, " if nombre else ""
    when = ""
    if lead.get("slot_date"):
        st, et = (lead.get("slot_time") or "12:00-17:00").split("-", 1)
        when = f" el {_fmt_day(lead['slot_date'])}, {_fmt_hour(st)} – {_fmt_hour(et)}"
    mode = "a domicilio" if (lead.get("service_mode") or "domicilio") != "sucursal" else "en sucursal"

    # Confirmacion de rebook/cancel tras haber ofrecido
    hist = history(psid)
    last_bot = ""
    for m in reversed(hist[-6:]):
        if m.get("role") == "assistant":
            last_bot = m.get("content") or ""
            break
    offered = bool(
        re.search(r"cancelar esta y armar|armar una nueva|dejamos sin efecto", last_bot, re.I)
    )

    if offered and _confirms_rebook(text):
        reset_appointment(psid, lead, reason=text[:120])
        lead2 = get_lead(psid)
        # ofrecer de nuevo disponibilidad LIVE
        try:
            options, slots_err = ensure_slots_for_lead(psid, lead2, force=True)
        except Exception:
            options, slots_err = [], "exception"
        if options:
            pitch = _taller_offer_for_message(lead2, options)
            return (
                f"{pref}listo, cita nueva:\n"
                + slots_message(
                    options,
                    "domicilio",
                    offer_taller=pitch["offer_taller"],
                    taller_days_earlier=pitch["taller_days_earlier"],
                    taller_first_label=pitch["taller_first_label"],
                    user_text=text or "",
                    lead=lead2,
                )
            )
        # sin disponibilidad por error → humano y mute
        return handoff_to_human(psid, reason=f"rebook_sin_slots:{slots_err or 'empty'}")

    if _wants_cancel(text) and not _wants_reschedule(text):
        return f"{pref}sin problema. ¿Cancelamos la visita{when}?"

    if _wants_reschedule(text) or _wants_cancel(text):
        return f"{pref}ok, ¿cancelo esta{when} y te busco otra fecha?"

    # pregunta general post-cita
    if re.search(r"\b(cuando|a que hora|que dia|direccion|donde|precio|cuanto)\b", _norm_es(text or "")):
        precio = quote_price(
            lead.get("year"), lead.get("make") or "", lead.get("model") or "",
            lead=lead, psid=lead.get("psid"),
        )
        shown = _fmt_price_num(precio)
        precio_bit = f", {shown} con garantia" if shown else ""
        return f"{pref}tu cita sigue confirmada{when} {mode}{precio_bit}."

    return f"{pref}tu cita ya está confirmada{when} {mode}. Cualquier cosa me escribes."


def try_book(psid: str, lead: dict, want_date: str = "") -> str | None:
    """
    Agenda REAL en Safelite (equivalente a Continue en
    https://www.safelite.com/fmg/schedule):
      save-session/fmg → load-session → submit-order (submitAfterSave=True)

    Solo llamar DESPUES de que el cliente confirmo (confirm_pending → SI).
    Pool nm/email para la web; el cliente no ve Safelite ni links.
    """
    if lead.get("work_order"):
        return None
    if not _ready(lead):
        return None
    if not lead.get("slot_id") or not lead.get("slot_date"):
        return None

    zipcode = lead.get("zip") or _extract_zip(lead.get("address") or "")
    if not zipcode:
        return "Me falta el zip."

    z = safelite_zip(zipcode)
    if not z or not z.get("isServiceable"):
        return "Ese zip no cubre. ¿Otro zip?"

    if not lead.get("city"):
        upsert_lead(psid, city=z.get("city"), state=z.get("state"), zip=zipcode)
        lead = get_lead(psid)

    veh = safelite_vehicle(lead["year"], lead["make"], lead["model"])
    if not veh:
        return "No me cuadra el auto. ¿Año, marca y modelo?"

    parts = safelite_parts(veh["carId"], zipcode)
    if not parts:
        return "Se me trabo. Dame un momento."

    slot = {
        "id": lead["slot_id"],
        "startTime": (lead.get("slot_time") or "12:00-17:00").split("-")[0],
        "endTime": (lead.get("slot_time") or "12:00-17:00").split("-")[-1],
    }
    try:
        for o in json.loads(lead.get("slots_json") or "[]"):
            if o.get("id") == lead["slot_id"]:
                slot = {"id": o["id"], "startTime": o["startTime"], "endTime": o["endTime"]}
                break
    except Exception:
        pass

    pool_phone = lead.get("pool_phone") or assign_pool("phone", psid)
    pool_email = lead.get("pool_email") or assign_pool("email", psid)
    if not pool_phone or not pool_email:
        return "Dame 1 min y te dejo apartado."
    upsert_lead(psid, pool_phone=pool_phone, pool_email=pool_email)
    lead = get_lead(psid)

    try:
        booking = safelite_book(lead, veh, parts, slot, lead["slot_date"])
    except Exception as e:
        log.exception("book fail")
        free_pool_for_lead(psid)
        upsert_lead(psid, pool_phone="", pool_email="")
        note(f"[{datetime.now().isoformat()}] ERROR booking psid={psid}: {e}")
        return "Se me corto. Dame un momento."

    portal = booking.get("portal") or ""
    wo = booking.get("work_order") or ""
    bind_pool_work_order(psid, wo)
    precio = quote_price(
        lead.get("year"), lead.get("make") or "", lead.get("model") or "",
        lead=lead, psid=psid or lead.get("psid"),
    )
    slot_date = lead["slot_date"]
    st, et = slot["startTime"], slot["endTime"]

    upsert_lead(
        psid,
        stage="ganado",
        slot_time=f"{st}-{et}",
        work_order=wo,
        portal=portal,
        zip=zipcode,
        booked_at=datetime.now().isoformat(timespec="seconds"),
        finished_at="",
        confirm_pending="",
    )

    note("")
    note("=" * 50)
    note(f"CITA REAL (Safelite submit-order / Continue)  {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    note(f"Cliente : {lead.get('name')} | tel cliente {lead.get('client_phone') or lead.get('phone') or '-'}")
    note(f"Pool WEB: nm {pool_phone} | email {pool_email}")
    note(f"Auto    : {veh.get('year')} {veh.get('make')} {veh.get('_model') or veh.get('model')} ({veh.get('_style')})")
    note(f"Precio  : ${precio}")
    note(f"Cristal : Parabrisas (Windshield)")
    note(f"Dir     : {lead.get('address') or ''} {lead.get('city') or ''} {lead.get('state') or ''} {zipcode}")
    note(f"API     : save-session/fmg → load-session → submit-order (como fmg/schedule Continue)")
    modo = (lead.get("service_mode") or "domicilio").upper()
    note(f"Cuando  : {slot_date}  {st}-{et}  {modo}")
    note(f"PSID    : {psid}")
    note("Notas   : sin numero de orden.")
    note("=" * 50)

    return client_recap(lead, veh, slot_date, st, et, precio)


def note_finalizada(lead: dict, reason: str = "admin finalizo") -> None:
    """Guarda el cliente finalizado en apartado SEPARADO (citas_finalizadas.txt)."""
    if not CITAS_DONE.exists():
        CITAS_DONE.write_text(
            "CITAS FINALIZADAS — aparte de las activas\n"
            "Cada bloque = trabajo terminado (no vuelve a la agenda del dia).\n\n",
            encoding="utf-8",
        )
    with open(CITAS_DONE, "a", encoding="utf-8") as f:
        def w(s=""):
            f.write(s + "\n")
        w("")
        w("=" * 50)
        w(f"FINALIZADA  {datetime.now().strftime('%Y-%m-%d %H:%M')}")
        w(f"Motivo  : {reason}")
        w(f"Cliente : {lead.get('name') or '-'} | tel {lead.get('client_phone') or lead.get('phone') or '-'}")
        w(f"Auto    : {lead.get('year') or ''} {lead.get('make') or ''} {lead.get('model') or ''}".strip())
        w(f"Dir     : {lead.get('address') or ''} {lead.get('city') or ''} {lead.get('state') or ''} {lead.get('zip') or ''}".strip())
        w(f"Cuando  : {lead.get('slot_date') or '-'}  {lead.get('slot_time') or '-'}  {(lead.get('service_mode') or 'domicilio').upper()}")
        w(f"PSID    : {lead.get('psid') or '-'}")
        w("=" * 50)
    note(f"[{datetime.now().strftime('%Y-%m-%d %H:%M')}] FINALIZADA → citas_finalizadas.txt psid={lead.get('psid')}")



_VARIANTES_REPE = (
    "",
    "",
    "",
)

# ---------------------------------------------------------------------------
# Anti-bucle general
# ---------------------------------------------------------------------------
# El bot se trababa pidiendo lo mismo hasta que el cliente se iba. La regla:
# insistir dos veces es ayudar, a la tercera hay que CAMBIAR DE ANGULO — nunca
# repetir la misma pregunta ni despedir al cliente con "alguien te atendera".
MAX_INSISTENCIAS = 1

_TEMAS_PREGUNTA: tuple[tuple[str, re.Pattern[str]], ...] = (
    # el modelo va primero: su pregunta tambien menciona la marca
    ("modelo_ano", _MODELO_ANO_ASK_RE),
    ("modelo", re.compile(r"(?i)(cu[aá]l de estos es tu|which of these is your|qu[eé]\s+modelo|what model)")),
    # "¿De qué año es?" no es la misma pregunta que año, marca y modelo.
    ("ano", re.compile(r"(?i)(de qu[eé]\s+a[nñ]o|what year is (?:it|your))")),
    (
        "zip",
        re.compile(
            r"(?i)(\bzip\b|c[oó]digo postal|postal code|en qu[eé] ciudad|what city)",
        ),
    ),
    (
        "vehicle",
        re.compile(
            r"(?i)(qu[eé]\s+(carro|auto|veh[ií]culo)|a[nñ]o,?\s*marca|marca y modelo|"
            r"marca de tu (carro|auto)|p[aá]same el carro|con el carro|dime la marca|"
            r"year,? make|make and model|make of your car)",
        ),
    ),
    (
        "slot",
        re.compile(
            r"(?i)(qu[eé]\s+d[ií]a te (acomoda|queda|sirve)|cu[aá]l (te sirve|prefieres)|"
            r"cualquiera de esos horarios|which (day|one) works|any of those times)",
        ),
    ),
    (
        "phone",
        re.compile(
            r"(?i)(n[uú]mero de tel[eé]fono|tu tel[eé]fono|your number|leave me your number)",
        ),
    ),
    (
        "vin",
        re.compile(r"(?i)(foto clara del vin|photo of the vin|foto del vin)"),
    ),
)


def _tema_de_reply(texto: str) -> str | None:
    """Clasifica que dato esta pidiendo un mensaje del bot.

    El bloque de precio y horarios no es una pregunta, aunque mencione el
    código postal. Si se contara, el bot volvería a pedir el ZIP.
    """
    t = (texto or "").strip()
    if not t:
        return None
    if re.search(r"Horarios en|Open times in|\d{2,4}\$", t):
        return None
    for tema, pat in _TEMAS_PREGUNTA:
        if pat.search(t):
            return tema
    return None


def _pide_telefono(texto: str) -> bool:
    return bool(re.search(r"(?i)n[uú]mero de tel[eé]fono|tu tel[eé]fono|your number", texto or ""))


def _veces_tema(lead: dict | None, tema: str) -> int:
    """Cuantas veces el bot ya le preguntó ESO a esta persona."""
    textos = _hist_texts(lead, "assistant")
    if tema == "phone":
        return sum(1 for t in textos if _pide_telefono(t))
    return sum(1 for t in textos if _tema_de_reply(t) == tema)


def _norm_cmp(texto: str) -> str:
    """Texto normalizado para comparar mensajes (sin prefijos, signos ni tildes)."""
    t = (texto or "").strip()
    for v in _VARIANTES_REPE:
        if t.startswith(v):
            t = t[len(v):].strip()
    t = _strip_accents(t).lower()
    t = re.sub(r"[^a-z0-9\s]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def _muy_parecido(a: str, b: str) -> bool:
    """True si dos mensajes dicen practicamente lo mismo."""
    if not a or not b:
        return False
    if a == b:
        return True
    return difflib.SequenceMatcher(None, a, b).ratio() >= 0.88


def outgoing_is_repeat(psid: str, reply: str) -> bool:
    """True si ese mismo texto ya salió antes. La copia recién guardada no cuenta."""
    reply = (reply or "").strip()
    if not reply:
        return False
    previos = _hist_texts(get_lead(psid) or {}, "assistant")
    norm = _norm_cmp(reply)
    idxs = [i for i, prev in enumerate(previos) if _muy_parecido(_norm_cmp(prev), norm)]
    if not idxs:
        return False
    if idxs == [len(previos) - 1]:
        return False
    return True


def _question_already_sent(lead: dict | None, reply: str) -> bool:
    """True si esa pregunta ya salio. El precio con horarios no es pregunta."""
    reply = (reply or "").strip()
    if not reply or not isinstance(lead, dict):
        return False
    if re.search(r"Horarios en|Open times in", reply) and "$" in reply:
        return False
    previos = _hist_texts(lead, "assistant")
    if previos and _muy_parecido(_norm_cmp(previos[-1]), _norm_cmp(reply)):
        previos = previos[:-1]
    if any(_muy_parecido(_norm_cmp(reply), _norm_cmp(p)) for p in previos):
        return True
    tema = _tema_de_reply(reply)
    if not tema:
        return False
    # El primer codigo que nombra el auto no es el mismo pedido generico de antes.
    label = (_vehicle_label(lead) or "").strip().lower()
    if tema == "zip" and label and label in reply.lower():
        named = any(
            label in (p or "").lower() and _tema_de_reply(p) == "zip" for p in previos
        )
        if not named:
            return False
    veces = sum(1 for p in previos if _tema_de_reply(p) == tema)
    return veces >= MAX_INSISTENCIAS


def _anti_bucle(lead: dict, reply: str) -> str:
    """
    Guard general: ningun tema se pregunta mas de MAX_INSISTENCIAS veces y
    ningun texto se manda dos veces igual. Aplica a zip, auto, modelo, dia —
    a cualquier pregunta, no solo a una.
    """
    if not reply or not isinstance(lead, dict):
        return reply

    if re.search(r"Horarios en|Open times in", reply) and "$" in reply:
        return reply
    tema = _tema_de_reply(reply)
    # La ubicación se contesta aunque el zip ya se haya pedido.
    if tema == "zip" and re.search(
        r"(?i)(domicilio|llegamos|vamos hasta|we come to you)",
        reply,
    ):
        return reply
    if _question_already_sent(lead, reply):
        log.info("anti_bucle: ya preguntado, silencio")
        return ""
    return reply


def _evitar_repetir(lead: dict, reply: str) -> str:
    """Compatibilidad: el anti-bucle general cubre este caso."""
    return _anti_bucle(lead, reply)


def _scrub_client_reply(reply: str, lead: dict | None = None) -> str:
    """Cinturon: nunca links ni Safelite; el precio queda como 315$; no re-pedir datos ya sabidos."""
    reply = oferta.sobrio(reply)
    reply = re.sub(r"https?://\S+", "", reply or "", flags=re.I)
    reply = re.sub(r"\bSafelite\b", "", reply, flags=re.I)
    # De dónde sale el precio no se le cuenta al cliente.
    reply = re.sub(r"[^.!?\n]*\b65\s*(?:%|por\s*ciento|percent)[^.!?\n]*[.!?]?", "", reply, flags=re.I)
    # El chat muestra el precio como 315$ (el signo va despues).
    reply = re.sub(r"~?\s*\$\s*(\d{2,4})\s*(?:USD|usd|us\$)?", r"\1$", reply)
    reply = re.sub(r"\b(\d{2,4})\s*\$", r"\1$", reply)
    reply = re.sub(r"\b(\d{2,4})\s*USD\b", r"\1$", reply, flags=re.I)
    # Las listas numeradas ahora son deliberadas: el cliente responde con el
    # numero y se cierra la cita en un turno. Antes se convertian en viñetas
    # ("suavizar menus") y por eso no habia forma de elegir. Solo se limpia
    # el prefijo "Opcion N:" que si suena a robot.
    reply = re.sub(r"(?im)^\s*opci[oó]n\s*(\d+)\s*[:.)-]\s*", r"\1. ", reply)
    reply = re.sub(r"(?i)\bopci[oó]n\s*(\d+)\b(?=[^)\n]*$)", r"\1", reply)
    reply = re.sub(r"[ \t]{2,}", " ", reply)
    reply = re.sub(r"\n{3,}", "\n\n", reply)
    reply = reply.strip()
    if lead is not None:
        reply = _strip_reask_known(reply, lead)
        reply = _drop_repeated_vin_ask(reply, lead)
        # NUNCA pedir calle ni nombre. Si eso era todo el mensaje, sigue el paso que toca.
        if re.search(
            r"(?i)(pasas tu direcci[oó]n|dame tu direcci[oó]n|direcci[oó]n completa|"
            r"calle con n[uú]mero|calle y zip|me pasas (la |tu )?calle|"
            r"nombre y tel[eé]fono)",
            reply,
        ):
            reply = re.sub(
                r"(?i)[^.?!]*(pasas tu direcci[oó]n|dame tu direcci[oó]n|"
                r"direcci[oó]n completa|calle con n[uú]mero|calle y zip|"
                r"me pasas (la |tu )?calle|nombre y tel[eé]fono)[^.?!]*[.?!]?\s*",
                "",
                reply,
            ).strip()
            if not reply or len(reply) < 8:
                if _has_slot(lead):
                    reply = _note_slot_for_human(lead)
                elif (lead.get("slots_json") or "").strip() or _already_showed_slots(lead):
                    reply = after_schedule_once(lead)
                else:
                    reply = next_capture(lead)
        reply = _drop_repeated_capture(lead, reply)
        reply = _evitar_repetir(lead, reply)
    return reply.strip()


def _looks_truncated(text: str) -> bool:
    """Detecta reply cortado a mitad (ej. '¿Cuál es tu call')."""
    t = (text or "").strip()
    if not t:
        return True
    # pregunta/exclamacion abierta sin cerrar
    if re.search(r"[¿¡]\s*$", t):
        return True
    # abrio ¿ o ¡ y nunca cerro con ? o !
    if t.count("¿") > t.count("?") or t.count("¡") > t.count("!"):
        return True
    # termina en conector / palabra a medias típica de corte
    if re.search(
        r"\b("
        r"call|calle|dire|direcc|direcci[oó]n?|nom|nomb|telef|tel[eé]f|"
        r"cu[aá]l|como|c[oó]mo|para|con|por|del|los|las|una|uno|tu|su|mi|"
        r"el|la|de|en|a|y|o|si|s[ií]|que|qu[eé]|me|te|le|al|es|un|"
        r"agenda|agendar|podr[ií]as|podrias|dame|pasame|pasás|pasas"
        r")\s*$",
        t,
        re.I,
    ):
        # "si" / "ok" solos al final de frase cortas pueden ser validos
        if re.fullmatch(r"(?i)(ok|si|sí|no|ya|listo|perfecto|gracias)[.!?…]*", t):
            return False
        # si la frase es larga y termina en conector → casi seguro truncado
        if len(t) > 25:
            return True
    # termina sin puntuacion y la ultima "palabra" parece muñon (3-4 letras raras)
    # (antes el regex de fin estaba roto y marcaba "…casa?" como truncado)
    if not re.search(r"[.!?…)]\s*$", t) and len(t) > 60:
        last = re.findall(r"\S+", t)
        if last:
            w = re.sub(r"[^\wáéíóúñÁÉÍÓÚÑ]", "", last[-1])
            # muñones tipicos: call, dire, nom, tel, cal, cuan…
            if w and len(w) <= 4 and w.lower() not in {
                "ok", "si", "sí", "no", "ya", "hoy", "pm", "am", "zip", "usa",
                "sc", "nm", "tx", "ca", "fl", "ny", "az", "co", "va", "nc",
                "dia", "día", "mes", "año", "auto", "suv", "ram", "casa",
            }:
                return True
    return False


def _repair_truncated_reply(reply: str, lead: dict | None = None) -> str:
    """Si el texto vino cortado, deja solo oraciones completas o un fallback seguro."""
    t = (reply or "").strip()
    # recorta hasta la ultima oracion completa
    ends = list(re.finditer(r"[.!?…](?:\s+|$)", t))
    if ends:
        base = t[: ends[-1].end()].strip()
        # si la ultima oracion completa ya es util, usala
        if len(base) >= 35 and not _looks_truncated(base):
            return base
        # si quedo corta, intenta penultima
        if len(ends) >= 2:
            base2 = t[: ends[-2].end()].strip()
            if len(base2) >= 35 and not _looks_truncated(base2):
                return base2

    lead = lead or {}
    missing = []
    if not (lead.get("year") and lead.get("make") and lead.get("model")):
        missing.append("año marca y modelo del auto")
    if not (lead.get("address") or lead.get("zip")):
        missing.append("tu direccion")
    elif _address_gaps(lead):
        g = _address_gaps(lead)[0]
        labels = {
            "calle_y_numero": "la calle con el numero",
            "zip": "el zip",
            "ciudad": "la ciudad",
            "estado": "el estado",
        }
        missing.append(labels.get(g, "tu direccion"))
    if missing:
        return f"Se me corto. ¿{' y '.join(missing)}?"
    if not lead.get("name") or not lead.get("phone"):
        return "Se me corto. ¿Nombre y teléfono?"
    return "Se me corto. Mándame de nuevo."


def _ensure_complete_reply(reply: str, lead: dict | None = None, truncated_flag: bool = False) -> str:
    """Nunca mandar al cliente un mensaje a medias; siempre compacto. No re-pide datos ya sabidos."""
    reply = _scrub_client_reply(reply, lead)
    if truncated_flag or _looks_truncated(reply):
        log.warning("reply truncado detectado → repair | was=%r", (reply or "")[:140])
        fixed = _repair_truncated_reply(reply, lead)
        return _trim_habladero(_scrub_client_reply(fixed, lead))
    return _trim_habladero(reply)


def lock_offered_slot(psid: str) -> bool:
    """El teléfono confirma el horario que se mandó. Si no eligió otro, queda el primero."""
    lead = get_lead(psid) or {}
    if str(lead.get("slot_id") or "").strip():
        return False
    raw = str(lead.get("slots_json") or "").strip()
    if not raw or raw == "[]":
        return False
    try:
        options = json.loads(raw)
    except Exception:
        return False
    if not isinstance(options, list) or not options:
        return False
    chosen = options[0] or {}
    if not chosen.get("id") or not chosen.get("date") or not chosen.get("startTime"):
        return False
    _save_slot_choice(psid, chosen)
    log.info("telefono confirma horario psid=%s %s %s", psid, chosen.get("date"), chosen.get("startTime"))
    return True


def _save_slot_choice(psid: str, chosen: dict) -> None:
    upsert_lead(
        psid,
        slot_id=str(chosen["id"]),
        slot_date=chosen["date"],
        slot_time=f"{chosen['startTime']}-{chosen['endTime']}",
        stage="cerrando",
    )


def _note_slot_for_human(lead: dict, text: str = "") -> str:
    """Cliente eligio dia. Se anota y se pide el telefono, o el VIN si ya lo dio."""
    lang = _client_lang(lead, text, psid=lead.get("psid"))
    tag = price_line(
        lead.get("year"), lead.get("make") or "", lead.get("model") or "",
        text, lead=lead, psid=lead.get("psid"), lang=lang,
    )
    precio_es = f" Queda en {tag} con instalacion." if tag else ""
    precio_en = f" It's {tag} with installation." if tag else ""
    noted = _t(
        lang,
        f"Anoté tu preferencia.{precio_es}",
        f"I noted your preference.{precio_en}",
    )
    if _has_client_phone(lead) and _has_vin_photo(lead):
        if capture_said(lead, "close"):
            return noted
        return _close_for_human(lead, text)
    nxt = after_schedule_once(lead, text)
    return (noted + "\n\n" + nxt).strip() if nxt else noted


def _client_confirms_continue(text: str) -> bool:
    """SI / Continue — el cliente confirma el recap (equiv. Continue en fmg/schedule)."""
    t = _norm_es(text or "")
    if not t:
        return False
    if re.search(
        r"\b(no|nop|nel|cancel|otro dia|otra hora|cambiar|espera|mejor no|ahorita no)\b",
        t,
    ):
        return False
    return bool(
        re.search(
            r"\b(si|sí|dale|ok|okay|va|de una|confirmo|confirmalo|confirmá|"
            r"confirma|listo|hacelo|hazlo|adelante|continue|continuar|"
            r"agendalo|agéndalo|dejalo|déjalo|perfecto|va que va|claro que si|"
            r"claro que sí|yes|yep|sure)\b",
            t,
        )
    ) or re.fullmatch(r"(si|sí|ok|dale|va|yes)[.! ]*", t or "")


def _client_rejects_confirm(text: str) -> bool:
    t = _norm_es(text or "")
    return bool(
        re.search(
            r"\b(no|nop|nel|cancel|otro dia|otra hora|otra fecha|cambiar|"
            r"no confirmo|espera|mejor no|ahorita no|todavia no)\b",
            t,
        )
    )


def _booking_recap_lines(lead: dict) -> str:
    """Recap estilo review de schedule (sin decir Safelite ni links)."""
    auto = f"{lead.get('make') or ''} {lead.get('model') or ''} {lead.get('year') or ''}".strip()
    dir_txt = (lead.get("address_formatted") or lead.get("address") or "").strip()
    city = (lead.get("city") or "").strip()
    state = (lead.get("state") or "").strip()
    zipc = (lead.get("zip") or "").strip()
    if city or state or zipc:
        dir_full = ", ".join(x for x in [dir_txt, f"{city} {state}".strip(), zipc] if x)
    else:
        dir_full = dir_txt
    day = _fmt_day(lead.get("slot_date") or "")
    st, et = (lead.get("slot_time") or "12:00-17:00").split("-", 1)
    ventana = f"{_fmt_hour(st)}–{_fmt_hour(et)}"
    mode = (lead.get("service_mode") or "domicilio").lower()
    lugar = "en taller" if mode == "sucursal" else "a domicilio"
    p = quote_price(
        lead.get("year"), lead.get("make") or "", lead.get("model") or "",
        lead=lead, psid=lead.get("psid"),
    )
    nombre = (lead.get("name") or "").strip()
    tel = (lead.get("client_phone") or lead.get("phone") or "").strip()
    lines = [
        f"• Auto: {auto}" if auto else None,
        f"• Dónde: {dir_full} ({lugar})" if dir_full else f"• Servicio: {lugar}",
        f"• Cuándo: {day}, {ventana}",
        f"• {_fmt_price_num(p)} con garantia" if _fmt_price_num(p) else None,
    ]
    if nombre or tel:
        lines.append(f"• Contacto: {nombre}{' · ' + tel if tel else ''}".strip())
    return "\n".join(x for x in lines if x)


def _ask_confirm_schedule(psid: str, lead: dict) -> str:
    """
    Pantalla de confirmacion (como review antes de Continue en fmg/schedule).
    Aun NO se llama submit-order. Solo al SI del cliente.
    """
    upsert_lead(psid, confirm_pending="1", stage="confirmando")
    recap = _booking_recap_lines(lead)
    return (
        f"Antes de dejarlo fijo, ¿confirmas?\n{recap}\n"
        "Responde SÍ para confirmar o dime si quieres otro día."
    )


def _mute_for_human(psid: str, reason: str = "") -> None:
    """Silencia el bot sin cambiar el mensaje al cliente (cierre manual)."""
    note_txt = (
        f"[{datetime.now().isoformat()}] HANDOFF humano psid={psid} "
        f"reason={reason or '-'} — bot silenciado"
    )
    note(note_txt)
    prev = get_lead(psid) or {}
    admin = (prev.get("admin_note") or "").strip()
    admin2 = (admin + "\n" if admin else "") + note_txt
    upsert_lead(
        psid,
        stage="agente",
        bot_muted="1",
        slots_error=(reason or prev.get("slots_error") or "")[:200],
        admin_note=admin2[:2000],
    )
    log.warning("MUTE human psid=%s reason=%s", psid, reason)


def _slots_reply_and_handoff(
    psid: str,
    lead: dict,
    options: list[dict],
    mode: str = "domicilio",
    pitch: dict | None = None,
    user_text: str = "",
) -> str:
    """Muestra horarios LIVE por dia y pasa a humano (alguien te atiende)."""
    pitch = pitch or {}
    offer_t = bool(pitch.get("offer_taller") and mode != "sucursal")
    reply = slots_message(
        options,
        mode if mode == "sucursal" else "domicilio",
        offer_taller=offer_t,
        taller_days_earlier=pitch.get("taller_days_earlier") or 0,
        taller_first_label=pitch.get("taller_first_label") or "",
        user_text=user_text or "",
        lead=lead,
    )
    reply = _scrub_client_reply(reply, lead)
    # Los horarios son el ULTIMO mensaje del bot. Apenas se envian se silencia y
    # el humano responde todo lo demas (eleccion, calle, telefono, cierre).
    try:
        upsert_lead(psid, stage="eligiendo", slots_error="")
        note(
            f"[{datetime.now().strftime('%Y-%m-%d %H:%M')}] HORARIOS MOSTRADOS "
            f"psid={psid} zip={_lead_zip(lead)} "
            f"auto={lead.get('year')} {lead.get('make')} {lead.get('model')} "
            f"— bot sigue activo hasta que llegue el telefono"
        )
    except Exception:
        log.exception("marcar eligiendo")
    return reply


def _apply_slot_and_continue(psid: str, lead: dict, chosen: dict, user_text: str) -> str:
    """
    Cliente eligio hueco LIVE → lo anotamos y pasamos a humano.
    NO pedimos calle/tel. NO submit automatico (cierre manual).
    """
    _save_slot_choice(psid, chosen)
    upsert_lead(psid, confirm_pending="", stage="cerrando")
    lead = get_lead(psid)
    st, et = (lead.get("slot_time") or "12:00-17:00").split("-", 1)
    note(
        f"[{datetime.now().strftime('%Y-%m-%d %H:%M')}] PREF HORARIO (manual) "
        f"psid={psid} zip={_lead_zip(lead)} auto={lead.get('year')} {lead.get('make')} {lead.get('model')} "
        f"dia={lead.get('slot_date')} {st}-{et} — humano cierra (calle/tel)"
    )
    reply = _scrub_client_reply(_note_slot_for_human(lead, user_text), lead)
    return reply


def _execute_confirmed_book(psid: str, lead: dict) -> str:
    """Cliente dijo SI → submit-order real en Safelite (Continue)."""
    try:
        booked = try_book(psid, lead)
    except Exception as e:
        log.exception("try_book after confirm")
        note(f"[{datetime.now().isoformat()}] try_book confirm error psid={psid}: {e}")
        upsert_lead(psid, confirm_pending="")
        return handoff_to_human(psid, reason=f"try_book_confirm:{e}")
    if not booked:
        upsert_lead(psid, confirm_pending="")
        return handoff_to_human(psid, reason="try_book_confirm:empty")
    upsert_lead(psid, confirm_pending="")
    log.info("BOOKED via client Continue/SI psid=%s wo_path=submit-order", psid)
    return _scrub_client_reply(booked, get_lead(psid))


def run_agent(psid: str, text: str, image_urls: list | None = None) -> str:
    upsert_lead(psid)
    lead = get_lead(psid)
    user_text = text or ""
    if image_urls:
        user_text = (user_text + " [el cliente envio foto del cristal]").strip()

    # Ya paso a humano → silencio total (no contestar mas)
    if is_bot_muted(lead):
        log.info("bot muted psid=%s stage=%s — skip", psid, lead.get("stage"))
        if user_text:
            append_hist(psid, "user", user_text or "[foto]")
        return ""

    # limpia basura vieja (auto guardado como "address")
    lead = _clear_garbage_address(psid, lead)
    # completar make desde model si falta (persistir)
    fixed0 = _complete_vehicle_fields(lead)
    if fixed0.get("make") and not (lead.get("make") or "").strip():
        upsert_lead(psid, make=fixed0["make"])
        lead = get_lead(psid)
    if fixed0.get("model") and (lead.get("model") or "") != fixed0.get("model"):
        # normalizar CX-7 etc.
        if re.search(r"(?i)^cx", fixed0.get("model") or ""):
            upsert_lead(psid, model=fixed0["model"], make=fixed0.get("make") or lead.get("make") or "")
            lead = get_lead(psid)

    # ========== CONFIRMAR = Continue en safelite.com/fmg/schedule ==========
    # Solo con SI del cliente se hace submit-order (cita REAL). Nunca antes.
    if (
        (lead.get("confirm_pending") or "") == "1"
        and _ready(lead)
        and not lead.get("work_order")
        and (user_text or "").strip()
    ):
        if _client_confirms_continue(user_text):
            reply = _execute_confirmed_book(psid, lead)
            append_hist(psid, "user", user_text or "[foto]")
            append_hist(psid, "assistant", reply)
            return reply
        if _client_rejects_confirm(user_text) or _wants_reschedule(user_text):
            # liberar slot elegido; pedir otro dia (sin submit)
            upsert_lead(
                psid,
                confirm_pending="",
                slot_id="",
                slot_date="",
                slot_time="",
                stage="calificando",
            )
            reply = "Ok, no lo dejo fijo. ¿Qué otro día o hora te sirve?"
            append_hist(psid, "user", user_text or "[foto]")
            append_hist(psid, "assistant", reply)
            return reply
        # mensaje ambiguo → re-mostrar recap, sin agendar
        reply = _ask_confirm_schedule(psid, lead)
        append_hist(psid, "user", user_text or "[foto]")
        append_hist(psid, "assistant", reply)
        return reply

    # ========== ANALISTA (antes de LLM / geocode / slots) ==========
    analysis = analyze_client_message(user_text or text or "", lead)
    allow = set(analysis.get("allow_fields") or [])
    addr_input_this_turn = False

    # Capturar auto y zip vengan como vengan (auto+zip juntos, "29349.",
    # "del 15", ciudad sin zip). El LLM solo entra si el regex no pudo.
    if not analysis.get("is_opt_out"):
        _msg = user_text or text or ""
        # si el bot habia preguntado "¿Silverado C1500 o C2500?", esto lo resuelve
        if _capture_model_choice(psid, lead, _msg):
            lead = get_lead(psid)
        lead = _capture_zip(psid, lead, analysis, _msg)
        lead = _capture_vehicle(psid, lead, analysis, _msg)

    # Cliente se va / no quiere → 1 frase corta, sin insistir
    if analysis.get("is_opt_out") and not lead.get("work_order"):
        lang = _client_lang(lead, user_text, psid=psid)
        reply = _t(
            lang,
            "Listo, sin problema. Cuando quieras me escribes.",
            "All good, no problem. Message me whenever you want.",
        )
        upsert_lead(psid, stage="perdido")
        lead = _clear_garbage_address(psid, get_lead(psid))
        append_hist(psid, "user", user_text or "[foto]")
        append_hist(psid, "assistant", reply)
        return reply

    # ========== ROUTER FAQ (antes del LLM) — respuestas super limpias ==========
    # Cristal no-parabrisas, pago, precio, saludo, te aviso, garantia, foto...
    is_price_turn = (
        analysis.get("primary") == "price"
        or analysis.get("is_price")
        or (
            re.search(
                r"(?i)\b(cuanto|cuánto|precio|costo|how much|price|vale|cotiz|reemplaz)\b",
                user_text or "",
            )
            and not analysis.get("is_vehicle")
            and not analysis.get("is_address")
            and not analysis.get("is_schedule")
            and not analysis.get("is_payment")
        )
    )
    is_faq_turn = (
        analysis.get("primary") in ("payment", "price", "later", "greeting")
        or is_price_turn
        or analysis.get("is_greeting")
        or analysis.get("is_payment")
        or analysis.get("is_later")
        or _is_non_windshield_glass(user_text or "")
        or re.search(r"(?i)\b(garant[ií]a|warranty|zelle|cash\s*app|apple\s*pay)\b", user_text or "")
        or bool(_faq_extra_detectar(user_text or ""))
    )
    if not lead.get("work_order") and is_faq_turn:
        if is_price_turn and analysis.get("primary") not in ("payment", "later"):
            analysis = {**analysis, "primary": "price", "is_price": True}
        # saludo solo si no trae auto/zip en el mismo mensaje
        if analysis.get("is_greeting") and not analysis.get("is_vehicle") and not analysis.get("is_address"):
            analysis = {**analysis, "primary": "greeting"}
        human = reply_like_human({**lead, "psid": psid}, user_text or text or "", analysis)
        if human:
            reply = _scrub_client_reply(human, lead)
            append_hist(psid, "user", user_text or "[foto]")
            append_hist(psid, "assistant", reply)
            return reply

    # Cliente aclara que NO dio / no da direccion → no hostigar; sigue la venta
    if analysis.get("is_refuse_address") and not lead.get("work_order"):
        lead = _clear_garbage_address(psid, lead)
        lang = _client_lang(lead, user_text, psid=psid)
        if _has_vehicle(lead):
            pl = price_line(
                lead.get("year"), lead.get("make") or "", lead.get("model") or "",
                lead=lead, psid=psid, lang=lang,
            )
            reply = _t(
                lang,
                f"Ok, sin problema. Queda en {pl}. Cuando quieras lo agendamos." if pl else "Ok, sin problema. Cuando quieras lo agendamos.",
                f"Ok, no problem. It's {pl}. We can book whenever you're ready." if pl else "Ok, no problem. We can book whenever you're ready.",
            )
        else:
            reply = _t(
                lang,
                "Ok, sin problema. Pasame año, marca, modelo y codigo postal y te digo el total.",
                "Ok, no problem. Send the year, make, model and ZIP and I'll give you the total.",
            )
        append_hist(psid, "user", user_text or "[foto]")
        append_hist(psid, "assistant", reply)
        return reply

    # ¿Dónde están / ubicación? → domicilio + avanza (no inventar tienda)
    if re.search(
        r"(?i)\b(donde est[aá]n|d[oó]nde est[aá]n|ubicad|localiz|en qu[eé] ciudad est|"
        r"tienen (local|sucursal|tienda)|where (are you|located))\b",
        user_text or "",
    ) and not lead.get("work_order"):
        # no es el unico tema si tambien manda auto/dir; si es chat de ubicacion, corto
        if not analysis.get("is_address") and not (
            analysis.get("is_vehicle") and lead.get("year") and lead.get("make") and lead.get("model")
            and analysis.get("primary") == "vehicle"
        ):
            reply = _scrub_client_reply(_reply_location_short(lead, user_text), lead)
            append_hist(psid, "user", user_text or "[foto]")
            append_hist(psid, "assistant", reply)
            return reply

    # preferencia domicilio / sucursal (solo si el analista lo vio)
    pref = detect_service_pref(text or "")
    if pref and "service_mode" in allow:
        upsert_lead(psid, service_mode=pref)
        lead = get_lead(psid)

    # Extrae SOLO lo que el analista clasifico (gate anti-mezcla)
    if analysis.get("is_vehicle") and analysis.get("vehicle"):
        vf = {}
        for k in ("year", "make", "model"):
            v = (analysis["vehicle"].get(k) or "").strip()
            if v and k in allow:
                vf[k] = v
        if vf:
            # completar make desde modelo (Tacoma→Toyota, etc.)
            merged = _complete_vehicle_fields(lead, vf)
            for k in ("year", "make", "model"):
                if merged.get(k) and not lead.get(k):
                    vf[k] = merged[k]
                elif merged.get(k) and k == "make" and not (lead.get("make") or "").strip():
                    vf[k] = merged[k]
            if not vf.get("make") and merged.get("make"):
                vf["make"] = merged["make"]
            upsert_lead(psid, **{k: v for k, v in vf.items() if v})
            lead = get_lead(psid)
            # segunda pasada por si el lead ya tenia model sin make
            fixed = _complete_vehicle_fields(lead)
            if fixed.get("make") and not (lead.get("make") or "").strip():
                upsert_lead(psid, make=fixed["make"])
                lead = get_lead(psid)
            log.info("vehicle locked from analyzer psid=%s %s", psid, vf)
            # Respuesta inmediata al auto (sin LLM): precio + zip o horarios
            if _has_vehicle(lead) and not lead.get("work_order"):
                if _lead_zip(lead):
                    # dejar que el bloque de slots LIVE conteste con horarios
                    pass
                else:
                    reply = _scrub_client_reply(
                        _reply_vehicle_short(lead, user_text or text or ""), lead
                    )
                    append_hist(psid, "user", user_text or "[foto]")
                    append_hist(psid, "assistant", reply)
                    return reply

    if analysis.get("is_phone") and analysis.get("phone"):
        upsert_lead(psid, phone=analysis["phone"], client_phone=analysis["phone"])
        lead = get_lead(psid)

    # ========== RESPUESTAS CORTAS (sin LLM, sin labia) ==========
    # (precio ya salio arriba en FAQ — no duplicar)

    # Dio el auto (y aun no hay ZIP para horarios) → pedir SOLO zip. Si ya hay zip, sigue a slots.
    if (
        analysis.get("is_vehicle")
        and not analysis.get("is_address")
        and not analysis.get("is_schedule")
        and not lead.get("work_order")
        and lead.get("year")
        and lead.get("make")
        and lead.get("model")
        and not _slots_ready(lead)
    ):
        reply = _reply_vehicle_short(lead, user_text)
        append_hist(psid, "user", user_text or "[foto]")
        append_hist(psid, "assistant", reply)
        return reply

    # Solo saludo → 1 linea (si ya hay auto, no lo pide de nuevo)
    if analysis.get("primary") == "greeting" and not lead.get("work_order"):
        reply = _reply_greeting_short(lead, user_text)
        append_hist(psid, "user", user_text or "[foto]")
        append_hist(psid, "assistant", reply)
        return reply

    if analysis.get("is_address"):
        z = analysis.get("zip") or _extract_zip(text or "")
        if z:
            # siempre guardar zip (incluso si ya habia uno distinto: cliente cambia zona)
            prev_z = _lead_zip(lead)
            if z != prev_z:
                upsert_lead(
                    psid,
                    zip=z,
                    slots_json="",
                    slots_fetched_at="",
                    slot_id="" if z != prev_z else (lead.get("slot_id") or ""),
                    slot_date="" if z != prev_z else (lead.get("slot_date") or ""),
                    slot_time="" if z != prev_z else (lead.get("slot_time") or ""),
                )
            elif not lead.get("zip"):
                upsert_lead(psid, zip=z)
            addr_input_this_turn = True
        if analysis.get("address_raw") and _looks_like_address(analysis["address_raw"]):
            prev = (lead.get("address") or "").strip().lower()
            new_a = analysis["address_raw"].strip()[:160]
            if new_a.lower() != prev:
                upsert_lead(
                    psid,
                    address=new_a,
                    address_verified="",
                    address_formatted="",
                    lat="",
                    lng="",
                    slots_json="",
                    slots_fetched_at="",
                    slot_id="",
                    slot_date="",
                    slot_time="",
                )
                addr_input_this_turn = True
            elif not lead.get("address"):
                upsert_lead(psid, address=new_a)
                addr_input_this_turn = True
        lead = get_lead(psid)
        # FAST PATH: auto + zip (sin calle) → ir YA a horarios LIVE, sin LLM de relleno
        if (
            _slots_ready(lead)
            and not _has_slot(lead)
            and not lead.get("work_order")
            and not (analysis.get("address_raw") and _looks_like_address(analysis.get("address_raw") or ""))
        ):
            try:
                zc = _lead_zip(lead)
                zinfo = safelite_zip(zc) or {}
                if zinfo:
                    upsert_lead(
                        psid,
                        city=lead.get("city") or zinfo.get("city") or "",
                        state=lead.get("state") or zinfo.get("state") or "",
                    )
                    lead = get_lead(psid)
            except Exception:
                log.exception("fast zip city/state")
            try:
                options, slots_err = ensure_slots_for_lead(psid, lead, force=True)
                lead = get_lead(psid)
            except Exception:
                log.exception("fast path slots")
                options, slots_err = [], "exception"
            if not options:
                reply = _sin_horarios_reply(psid, lead, slots_err)
                append_hist(psid, "user", user_text or "[foto]")
                append_hist(psid, "assistant", reply)
                return reply
            pref_now = detect_service_pref(text or "")
            if pref_now == "sucursal":
                upsert_lead(psid, service_mode="sucursal")
                mode = "sucursal"
            else:
                upsert_lead(psid, service_mode=lead.get("service_mode") or "domicilio")
                mode = lead.get("service_mode") or "domicilio"
            pitch = _taller_offer_for_message(lead, options)
            reply = _slots_reply_and_handoff(
                psid, lead, options, mode=mode if mode == "sucursal" else "domicilio",
                pitch=pitch, user_text=text or user_text or "",
            )
            append_hist(psid, "user", user_text or "[foto]")
            append_hist(psid, "assistant", reply)
            return reply
    # si el mensaje es AUTO y no dir → prohibido tocar address este turno
    if analysis.get("is_vehicle") and not analysis.get("is_address"):
        addr_input_this_turn = False

    # already booked — comodidad: recap / cambio / cancel + nueva
    if lead.get("work_order"):
        reply = _scrub_client_reply(handle_post_booking(psid, lead, text or ""))
        append_hist(psid, "user", user_text or "[foto]")
        append_hist(psid, "assistant", reply)
        return reply

    # Quiere dia/horario pero falta ZIP (o auto) → bloquear solo con lo minimo
    wants_when = bool(
        analysis.get("is_schedule")
        or _parse_when_intent(user_text or "").get("has_when")
        or re.search(
            r"(?i)\b(que dia|qu[eé] d[ií]a|horario|disponib|esta semana|ma[nñ]ana|"
            r"hoy|asap|lo mas pronto|cuando pueden|agenda)\b",
            user_text or "",
        )
    )
    if (
        wants_when
        and not _slots_ready(lead)
        and not lead.get("work_order")
        and not analysis.get("is_address")
    ):
        need = "vehicle" if not _has_vehicle(lead) else "zip"
        reply = _scrub_client_reply(_blocker_need(lead, need, text=user_text), lead)
        append_hist(psid, "user", user_text or "[foto]")
        append_hist(psid, "assistant", reply)
        return reply

    # Preferencia taller: "lo llevo/yebo" o OK mañana tras oferta de taller
    pref_now = detect_service_pref(user_text or "")
    if pref_now == "sucursal" or _client_accepts_taller_manana(user_text or "", lead):
        upsert_lead(psid, service_mode="sucursal")
        lead = get_lead(psid)
        pref_now = "sucursal"
    elif pref_now == "domicilio":
        upsert_lead(psid, service_mode="domicilio")
        lead = get_lead(psid)

    # --- Interpretar dia/hora vs disponibilidad LIVE de Safelite ---
    if _slots_ready(lead) and not _has_slot(lead):
        options = []
        mode_now = (lead.get("service_mode") or "domicilio").lower()
        # TALLER: consultar shop-time-slots (no re-spam domicilio)
        if mode_now == "sucursal" or pref_now == "sucursal":
            try:
                shop_opts = safelite_shop_slots(lead, days=14)
            except Exception:
                log.exception("shop slots choice")
                shop_opts = []
            if shop_opts:
                intent = _parse_when_intent(text or "")
                day_shop = [o for o in shop_opts if _slot_matches_day(o, intent)] if intent.get("has_when") else shop_opts
                use = day_shop or shop_opts
                # si pide hora/dia y hay match → anotar
                result = interpret_slot_request(text or "", use, lead=lead)
                if result["status"] == "matched" and result.get("slot"):
                    upsert_lead(psid, service_mode="sucursal")
                    reply = _apply_slot_and_continue(psid, get_lead(psid), result["slot"], user_text)
                    append_hist(psid, "user", user_text or "[foto]")
                    append_hist(psid, "assistant", reply)
                    return reply
                body = _format_availability_live(use, limit_days=2)
                first = _first_slot_date(use)
                first_txt = _fmt_day(first.isoformat()) if first else ""
                if intent.get("relative") == "manana" and day_shop:
                    reply = (
                        f"Sí, mañana hay lugar en el taller. Tú lo llevas. "
                        f"Horarios en taller:\n{body}\n¿Cuál te queda?"
                    )
                elif first_txt:
                    reply = (
                        f"Sí hay cupo en el taller. Tú lo llevas. "
                        f"Horarios en taller — lo más pronto es el {first_txt}:\n{body}\n¿Cuál te queda?"
                    )
                else:
                    reply = (
                        f"Sí hay cupo en el taller. Tú lo llevas. "
                        f"Horarios en taller:\n{body}\n¿Cuál te queda?"
                    )
                reply = _scrub_client_reply(reply, lead)
                append_hist(psid, "user", user_text or "[foto]")
                append_hist(psid, "assistant", reply)
                return reply

        # cache fresca si el cliente esta eligiendo; si no hay, se refresca abajo
        if lead.get("slots_json"):
            try:
                options = json.loads(lead["slots_json"])
            except Exception:
                options = []
        # si el cliente esta pidiendo un dia/hora y no hay cache, ir LIVE ya
        if (not options) and text and _parse_when_intent(text).get("has_when"):
            try:
                options, slots_err = ensure_slots_for_lead(psid, lead, force=True)
                lead = get_lead(psid)
                if not options and slots_err:
                    reply = handoff_to_human(psid, reason=f"choice_slots:{slots_err}")
                    append_hist(psid, "user", user_text or "[foto]")
                    append_hist(psid, "assistant", reply)
                    return reply
            except Exception:
                log.exception("live slots on choice")
                reply = handoff_to_human(psid, reason="choice_slots:exception")
                append_hist(psid, "user", user_text or "[foto]")
                append_hist(psid, "assistant", reply)
                return reply
        if options:
            result = interpret_slot_request(text or "", options, lead=lead)
            if result["status"] == "matched" and result.get("slot"):
                reply = _apply_slot_and_continue(psid, lead, result["slot"], user_text)
                append_hist(psid, "user", user_text or "[foto]")
                append_hist(psid, "assistant", reply)
                return reply
            if result["status"] in ("day_unavailable", "time_unavailable", "need_clarify") and result.get("message"):
                # si ofreció taller en el mensaje, marcar mode
                if re.search(r"(?i)\btaller\b", result.get("message") or ""):
                    # no forzar mute; cliente puede elegir
                    pass
                reply = _scrub_client_reply(
                    attach_schedule_price(result["message"], lead, user_text),
                    lead,
                )
                append_hist(psid, "user", user_text or "[foto]")
                append_hist(psid, "assistant", reply)
                return reply
            # "asap" / lo mas pronto → primer hueco REAL del API
            if result["status"] == "no_intent" and re.search(
                r"\b(lo mas pronto|lo antes|primer hueco|el primero|cuando sea)\b",
                _norm_es(text or ""),
            ):
                reply = _apply_slot_and_continue(psid, lead, options[0], user_text)
                append_hist(psid, "user", user_text or "[foto]")
                append_hist(psid, "assistant", reply)
                return reply

    # asegurar psid en lead para bloquear precio
    if psid and not lead.get("psid"):
        lead = {**lead, "psid": psid}
    precio_sug = quote_price(
        lead.get("year"), lead.get("make") or "", lead.get("model") or "", text or "",
        lead=lead, psid=psid,
    )
    mode = lead.get("service_mode") or "domicilio"
    addr_gaps = _address_gaps(lead)
    how_addr = _how_to_ask_address(lead)
    style_hint = _client_style_hint(psid, user_text)
    lang = _client_lang(lead, user_text, psid=psid)
    ctx = {
        "name": lead.get("name"),
        "phone": lead.get("phone"),
        "year": lead.get("year"),
        "make": lead.get("make"),
        "model": lead.get("model"),
        "zip": lead.get("zip"),
        "address": lead.get("address"),
        "city": lead.get("city"),
        "state": lead.get("state"),
        "missing": _missing(lead),
        "address_gaps": addr_gaps,
        "how_to_ask_address": how_addr,
        "address_verified": lead.get("address_verified") or "",
        "address_formatted": lead.get("address_formatted") or "",
        "idioma_cliente": lang,
        "reply_language": "english" if lang == "en" else "spanish",
        "estilo_cliente": style_hint,
        "analisis_mensaje": {
            "primary": analysis.get("primary"),
            "kinds": analysis.get("kinds"),
            "es_auto": analysis.get("is_vehicle"),
            "es_direccion": analysis.get("is_address"),
            "es_precio": analysis.get("is_price"),
            "vehiculo_detectado": analysis.get("vehicle") or {},
            "campos_permitidos": analysis.get("allow_fields") or [],
        },
        "core_ready": _slots_ready(lead),
        "slots_ready": _slots_ready(lead),
        "zip_listo": bool(_lead_zip(lead)),
        "calle_lista": _street_ready(lead),
        "tiene_horario": _has_slot(lead),
        "esperando_horario": _slots_ready(lead) and not _has_slot(lead),
        "service_mode": mode,
        "ya_agendado": bool(lead.get("work_order")),
        "precio_sugerido": precio_sug,
        "precio_texto": price_line(
            lead.get("year"), lead.get("make") or "", lead.get("model") or "", text or "",
            lead=lead, psid=psid, lang=lang,
        ),
        "precios_regla": (
            "PRECIO: usa precio_texto tal cual, con el $ despues del numero (315$). "
            "No lo recalcules ni expliques de donde sale. "
            "Si precio_texto esta vacio, no inventes un monto. "
            "Sin auto o sin codigo postal no hay precio."
        ),
        "ya_pedi_dir": _already_asked(lead, "address"),
        "ya_pedi_zip": _already_asked(lead, "zip") or _already_asked(lead, "address"),
        "ya_pedi_auto": _already_asked(lead, "vehicle"),
        "slot_date": lead.get("slot_date"),
        "slot_time": lead.get("slot_time"),
        "offer_taller": False,
        "regla": (
            f"IDIOMA OBLIGATORIO del reply: {'ENGLISH' if lang == 'en' else 'SPANISH'}. "
            "Natural 1-2 frases. MISION: auto+ZIP → horarios LIVE. NADA MAS. "
            "Si falta zip y hay auto: pide SOLO el zip, pero SIEMPRE llamalo "
            "'codigo postal' (nunca 'zip') y explica para que sirve: para ver si "
            "llegamos hasta donde esta y pasarle los horarios disponibles. "
            "PROHIBIDO pedir calle, direccion, nombre o telefono. Cierre manual del humano. "
            "Si ya_pedi_auto=true y no hay auto: NO repitas 'que carro tienes'. "
            "Si es_auto: no trates el msg como direccion. "
            "olvidalo → ok no problem. HORARIOS solo API. Nunca Safelite/links/menus."
        ),
    }

    messages = [
        {"role": "system", "content": _system_prompt()},
        {
            "role": "system",
            "content": "CONTEXTO LEAD (no lo repitas): " + json.dumps(ctx, ensure_ascii=False),
        },
        {
            "role": "system",
            "content": (
                "ANALISIS DEL ULTIMO MENSAJE (OBLIGATORIO): "
                + json.dumps(
                    {
                        "primary": analysis.get("primary"),
                        "kinds": analysis.get("kinds"),
                        "es_auto": analysis.get("is_vehicle"),
                        "es_direccion": analysis.get("is_address"),
                        "vehiculo": analysis.get("vehicle") or {},
                        "regla": (
                            "Si es_auto y no es_direccion: year/make/model si aplica, "
                            "address/city/state/zip SIEMPRE vacios. No digas que la direccion esta mal."
                        ),
                    },
                    ensure_ascii=False,
                )
            ),
        },
        {
            "role": "system",
            "content": "ESTILO DEL CLIENTE (espeja esto en el reply): " + style_hint,
        },
    ]
    for m in history(psid)[-12:]:
        messages.append({"role": m["role"], "content": m["content"]})
    messages.append({"role": "user", "content": user_text or "Hola"})

    llm_truncated = False
    try:
        raw, finish = _llm(messages, max_tokens=480)
        if finish == "length":
            log.warning("llm finish_reason=length → reintento con mas tokens")
            raw2, finish2 = _llm(messages, max_tokens=700)
            raw, finish = raw2, finish2
            llm_truncated = finish == "length"
        data = _parse(raw)
        if data.pop("_truncated_json", False):
            llm_truncated = True
        # reply del JSON tambien puede venir a medias aunque finish sea stop
        if _looks_truncated((data.get("reply") or "").strip()):
            llm_truncated = True
    except Exception as e:
        log.exception("llm")
        # sin LLM: regla de negocio (precio / zip / next missing) — no "Un momento"
        fb = _rule_fallback_reply(lead, user_text or text or "", analysis)
        data = {"reply": fb, "stage": "calificando"}
        llm_truncated = False

    fields = {}
    # no pisar year/make si el mensaje es solo sobre dia/hora
    when_only = (
        (analysis.get("is_schedule") or _parse_when_intent(text or "").get("has_when"))
        and _slots_ready(lead)
        and not analysis.get("is_vehicle")
    )
    # gate: solo campos que el ANALISTA permite este turno (+ stage)
    # si el LLM inventa address con mensaje de auto → se tira
    for k in ("year", "make", "model", "zip", "address", "city", "state", "phone", "name", "glass"):
        if when_only and k in ("year", "make", "model"):
            continue
        v = (data.get(k) or "").strip()
        if not v:
            continue
        # GATE DURO por tipo de mensaje
        if analysis.get("is_vehicle") and not analysis.get("is_address") and k in (
            "address", "zip", "city", "state",
        ):
            log.info("BLOCK llm field %s (msg is vehicle) psid=%s val=%r", k, psid, v[:60])
            continue
        if analysis.get("is_address") is False and k == "address":
            # sin señal de dir en el mensaje, no aceptar address del LLM
            if not _looks_like_address(v):
                log.info("BLOCK llm address (no address signal) psid=%s val=%r", psid, v[:60])
                continue
        if k == "phone":
            v = _extract_phone(v) or v
        if k == "zip":
            v = _extract_zip(v) or v
            if analysis.get("is_vehicle") and not analysis.get("is_address"):
                continue
        if k == "address":
            if not _looks_like_address(v) or _looks_like_vehicle_blob(v):
                log.info("llm address basura ignorada psid=%s val=%r", psid, v[:80])
                continue
        if k in ("city", "state") and _looks_like_vehicle_blob(v):
            continue
        # si el analista ya saco year/make/model, no dejar que LLM pise con basura
        if k in ("year", "make", "model") and analysis.get("vehicle", {}).get(k):
            # preferir el del analista
            v = analysis["vehicle"][k]
        fields[k] = v
    if fields.get("phone"):
        fields["client_phone"] = fields["phone"]
    sm = (data.get("service_mode") or "").strip().lower()
    if sm in ("domicilio", "sucursal"):
        fields["service_mode"] = sm
    vs = (data.get("vehicle_size") or "").strip().lower()
    if vs == "grande" or _is_large_vehicle(
        fields.get("make") or lead.get("make") or "",
        fields.get("model") or lead.get("model") or "",
        user_text,
    ):
        if not (fields.get("style") or lead.get("style")):
            fields["style"] = "grande"
    # cliente se va: respetar stage perdido del LLM sin forzar dir
    stage_now = (data.get("stage") or "").strip().lower()
    if stage_now == "perdido" or analysis.get("is_opt_out"):
        fields["stage"] = "perdido"
    elif data.get("stage") and data.get("stage") != "ganado":
        fields["stage"] = data["stage"]
    elif data.get("stage") == "cerrando":
        fields["stage"] = "cerrando"
    if fields:
        # si el LLM trae address/zip/city/state reales → revalidar
        addr_keys = {"address", "zip", "city", "state"}
        if addr_keys & set(fields.keys()) and analysis.get("is_address"):
            fields["address_verified"] = ""
            fields.setdefault("slots_json", "")
            addr_input_this_turn = True
        elif addr_keys & set(fields.keys()) and not analysis.get("is_address"):
            # tirar keys de dir si el mensaje no era dir
            for ak in list(addr_keys):
                fields.pop(ak, None)
            fields.pop("address_verified", None)
        if fields:
            upsert_lead(psid, **fields)
    lead = get_lead(psid)
    lead = _clear_garbage_address(psid, lead)

    # stage perdido del LLM → usar reply corto del LLM, no forzar direccion
    if (lead.get("stage") or "").strip().lower() == "perdido" and not lead.get("work_order"):
        reply = (data.get("reply") or "Listo, sin problema. Cualquier cosa me escribes.").strip()
        reply = _scrub_client_reply(reply)
        # si el LLM se puso pesado pidiendo dir, achicar
        if re.search(r"direcci[oó]n|calle|zip", reply, re.I) and (
            analysis.get("is_opt_out") or _client_wants_out(user_text or "")
        ):
            reply = "Listo, sin problema. Cualquier cosa me escribes."
        append_hist(psid, "user", user_text or "[foto]")
        append_hist(psid, "assistant", reply)
        return reply

    booked_msg = None
    mode = lead.get("service_mode") or "domicilio"

    # 0) Bot NO valida ni pide calle. Solo ZIP → horarios. (Calle = humano a mano.)
    has_auto = bool(lead.get("year") and lead.get("make") and lead.get("model"))
    if _lead_zip(lead) and has_auto and not lead.get("work_order"):
        zc = _lead_zip(lead)
        try:
            if not (lead.get("city") and lead.get("state")):
                zinfo = safelite_zip(zc) or {}
                if zinfo:
                    upsert_lead(
                        psid,
                        zip=zc,
                        city=lead.get("city") or zinfo.get("city") or "",
                        state=lead.get("state") or zinfo.get("state") or "",
                    )
                    lead = get_lead(psid)
        except Exception:
            log.exception("zip city/state fill")
    # si el cliente manda basura como "address", limpiar sin hostigar
    raw_addr = (lead.get("address") or "").strip()
    if raw_addr and not _looks_like_address(raw_addr):
        lead = _clear_garbage_address(psid, lead)

    # 1) Auto + ZIP → horarios LIVE SOLO cuando toca (no spamear en cada FAQ).
    #    Aprendizaje: precio/pago/"te aviso" NO re-envian la lista.
    if _slots_ready(lead) and not _has_slot(lead) and not lead.get("work_order"):
        already = _already_showed_slots(lead)
        just_got_zip = bool(
            analysis.get("is_address")
            and _lead_zip(lead)
            and not already
        )
        asks_again = bool(
            re.search(
                r"(?i)\b(horario|horarios|disponib|que dias|qu[eé] d[ií]as|"
                r"otra vez los dias|mandame los|env[ií]ame horarios)\b",
                user_text or "",
            )
        )
        wants_slots_list = (
            just_got_zip
            or (not already)
            or bool(analysis.get("is_schedule"))
            or asks_again
        )
        # FAQ / later / payment / pure price confirm → NO lista
        if analysis.get("primary") in ("payment", "later", "price", "opt_out", "refuse_address"):
            if already and not analysis.get("is_schedule"):
                wants_slots_list = False

        if not wants_slots_list and already:
            # ya vio horarios: respuesta corta humana, sin re-listar
            human = reply_like_human({**lead, "psid": psid}, user_text or text or "", analysis)
            if human:
                reply = _scrub_client_reply(human, lead)
            else:
                lang = _client_lang(lead, user_text, psid=psid)
                reply = _t(
                    lang,
                    "¿Qué día te acomoda de los que te pasé?",
                    "Which of the days I sent works for you?",
                )
            append_hist(psid, "user", user_text or "[foto]")
            append_hist(psid, "assistant", reply)
            return reply

        if wants_slots_list:
            slots_err = None
            try:
                options, slots_err = ensure_slots_for_lead(psid, lead, force=True)
                lead = get_lead(psid)
            except Exception:
                log.exception("ensure_slots LIVE")
                options, slots_err = [], "exception"

            if not options:
                reply = _sin_horarios_reply(psid, lead, slots_err)
                append_hist(psid, "user", user_text or "[foto]")
                append_hist(psid, "assistant", reply)
                return reply

            # re-interpretar por si el mensaje de este turno ya trae dia/hora + datos
            if options and text:
                result = interpret_slot_request(text, options, lead=lead)
                if result["status"] == "matched" and result.get("slot"):
                    reply = _apply_slot_and_continue(psid, lead, result["slot"], user_text)
                    append_hist(psid, "user", user_text or "[foto]")
                    append_hist(psid, "assistant", reply)
                    return reply
                if result["status"] in ("day_unavailable", "time_unavailable", "need_clarify") and result.get("message"):
                    reply = _scrub_client_reply(result["message"], lead)
                    append_hist(psid, "user", user_text or "[foto]")
                    append_hist(psid, "assistant", reply)
                    return reply

            pref_now = detect_service_pref(text or "")
            if pref_now == "sucursal":
                upsert_lead(psid, service_mode="sucursal")
                mode = "sucursal"
            elif pref_now == "domicilio" or (lead.get("service_mode") or "") != "sucursal":
                if pref_now == "domicilio" or not lead.get("service_mode"):
                    upsert_lead(psid, service_mode="domicilio")
                mode = lead.get("service_mode") or "domicilio"
                if pref_now == "domicilio":
                    mode = "domicilio"
                    upsert_lead(psid, service_mode="domicilio")
            pitch = _taller_offer_for_message(lead, options)
            if pitch.get("offer_taller"):
                log.info(
                    "offer_taller psid=%s mobile=%s shop=%s days_earlier=%s mode=%s",
                    psid, pitch.get("mobile_first"), pitch.get("shop_first"),
                    pitch.get("taller_days_earlier"), mode,
                )
            reply = _slots_reply_and_handoff(
                psid, lead, options,
                mode=mode if mode == "sucursal" else "domicilio",
                pitch=pitch, user_text=text or user_text or "",
            )
            append_hist(psid, "user", user_text or "[foto]")
            append_hist(psid, "assistant", reply)
            return reply

    # 2) Ya eligio horario → bot no pide nada mas (cierre manual del humano)
    if _has_slot(lead) and not lead.get("work_order"):
        reply = _scrub_client_reply(_note_slot_for_human(lead, user_text), lead)
        append_hist(psid, "user", user_text or "[foto]")
        append_hist(psid, "assistant", reply)
        return reply

    # 3) Bot NO hace submit automatico (_ready siempre False). Cierre manual.
    booked_msg = None
    if False and _ready(lead) and not lead.get("work_order"):
        if (lead.get("confirm_pending") or "") == "1" and _client_confirms_continue(user_text):
            reply = _execute_confirmed_book(psid, lead)
            append_hist(psid, "user", user_text or "[foto]")
            append_hist(psid, "assistant", reply)
            return reply
        if (lead.get("confirm_pending") or "") != "1":
            reply = _scrub_client_reply(_ask_confirm_schedule(psid, lead), lead)
            append_hist(psid, "user", user_text or "[foto]")
            append_hist(psid, "assistant", reply)
            return reply
        # confirm_pending=1 pero mensaje no es SI claro → re-mostrar
        reply = _scrub_client_reply(_ask_confirm_schedule(psid, lead), lead)
        append_hist(psid, "user", user_text or "[foto]")
        append_hist(psid, "assistant", reply)
        return reply

    reply = (data.get("reply") or "¿En qué te ayudo?").strip()

    # si el LLM dio vueltas con precio sin numero → fuerza precio directo
    if analysis.get("is_price") or re.search(
        r"(?i)\b(cuanto|cuánto|precio|how much|costo)\b", user_text or ""
    ):
        if not re.search(r"\b(2\d{2}|1\d{2})\b", reply or "") or re.search(
            r"(?i)(qu[eé]\s+carro|a[nñ]o,?\s*marca).{0,40}(precio|cuanto|costo)",
            reply or "",
        ):
            # precio primero, no "dime el carro" sin precio
            reply = _reply_price_short(lead, user_text)

    # Si el LLM pidio auto/dir ya sabidos → limpia. Si quedo vacio, next missing.
    reply = _ensure_complete_reply(reply, lead, truncated_flag=llm_truncated)
    reply = _strip_reask_known(reply, lead)
    if not (reply or "").strip():
        reply = _next_missing_ask(lead)
    # defensa final: con auto ya sabido, NUNCA "qué carro tienes"
    if _has_vehicle(lead) and re.search(
        r"(?i)(qu[eé]\s+carro|a[nñ]o,?\s*marca\s*y\s*modelo)", reply or ""
    ):
        reply = _next_missing_ask(lead)
    reply = _trim_habladero(reply)
    append_hist(psid, "user", user_text or "[foto]")
    append_hist(psid, "assistant", reply)
    return reply
