"""
Cliente Safelite (digitalapi.safelite.io) — solo API de safelite.com.

Mismos endpoints que usa www.safelite.com/fmg/schedule:

  GET  /location/api/v1/location/zip/{zip}
  GET  /vehicle/api/v1/vehicle/Styles/{year}/{make}/{model}
  GET  /vehicle/api/v1/vehicle/lookup/{year}/{make}/{model}/{style}
  POST /parts/api/v1/parts/parts-or-questions
  POST /parts/api/v1/parts/parts
  POST /schedule/api/v1/schedule/mobile-time-slots   (domicilio)
  POST /schedule/api/v1/schedule/shop-time-slots     (taller)
  POST /order/api/v1/order/save-session/fmg
  POST /order/api/v1/order/load-session
  POST /order/api/v1/order/submit-order

Uso desde bot:
  from app.safelite import safelite_zip, safelite_vehicle, safelite_parts
  from app.safelite import safelite_slots, safelite_shop_slots, safelite_book, flatten_slots

CLI de prueba:
  python -m app.safelite zip 29349
  python -m app.safelite vehicle 2006 Honda CR-V
  python -m app.safelite slots 2006 Honda CR-V 29349
  python -m app.safelite shop 2006 Honda CR-V 29349
  python -m app.safelite price 2018 Honda CR-V 29349
  python -m app.safelite price 2018 Honda CR-V 29349 shop
"""
from __future__ import annotations

import json
import logging
import os
import re
import sys
import threading
import time
from datetime import date, datetime, timedelta
from html import unescape
from typing import Any
from urllib.parse import quote

import httpx

from app.precio_comun import MAXIMO_COMUN, es_comun, menciona_camara

try:
    from curl_cffi.requests import Session as _CurlSession
except ImportError:  # el host sin el paquete sigue por httpx; Docker lo trae
    _CurlSession = None

log = logging.getLogger("safelite")

# digitalapi responde 403 de CloudFront desde esta red. Un rato no se reintenta.
_digital_down_until = 0.0
# FixMyGlass manda a Bailout con IPBlock si se consulta seguido. Hay que parar.
_heritage_down_until = 0.0


def _mark_digital_blocked() -> None:
    global _digital_down_until
    _digital_down_until = time.time() + 15 * 60


def _digital_blocked() -> bool:
    return time.time() < _digital_down_until


def _mark_heritage_blocked() -> None:
    global _heritage_down_until
    _heritage_down_until = time.time() + 8 * 60


def _heritage_paused() -> bool:
    # data/safelite.hold para la consulta mientras el sitio tiene la IP bloqueada.
    if os.path.exists("/app/data/safelite.hold"):
        return True
    return time.time() < _heritage_down_until


def _heritage_block_kind(html: str, url: str) -> str:
    body = html or ""
    if '"br": "IPBlock"' in body or '"br":"IPBlock"' in body:
        return "ip"
    if "Bailout" in (url or ""):
        return "bailout"
    return ""

# ---------------------------------------------------------------------------
# Constantes (mismo flujo cash / FixMyGlass que la web)
# ---------------------------------------------------------------------------
SAFELITE = "https://digitalapi.safelite.io"
CASH_PARENT = "167132"
CASH_BILL = "87291"
APP_NAME = "FixMyGlassNextGen"
PORTAL_BASE = "https://myaccount.safelite.com/portal/index.html"
ORIGIN = "https://www.safelite.com"
REFERER = "https://www.safelite.com/fmg/schedule"

_MESES = [
    "enero", "febrero", "marzo", "abril", "mayo", "junio",
    "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre",
]
_DIAS = [
    "lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo",
]


# ---------------------------------------------------------------------------
# HTTP client
# ---------------------------------------------------------------------------
def _proxy() -> str | None:
    """Proxy fijo de las consultas: SAFELITE_PROXY en .env, como host:puerto:usuario:clave."""
    crudo = (os.getenv("SAFELITE_PROXY") or "").strip()
    if not crudo or "://" in crudo:
        return crudo or None
    partes = crudo.split(":", 3)
    if len(partes) == 4:
        host, puerto, usuario, clave = partes
        return f"http://{quote(usuario, safe='')}:{quote(clave, safe='')}@{host}:{puerto}"
    if len(partes) == 2:
        return f"http://{crudo}"
    # Sin salir por otro lado en silencio: mejor que se note.
    raise ValueError("SAFELITE_PROXY debe ser host:puerto:usuario:clave")


def _chrome():
    return _CurlSession(impersonate="chrome", trust_env=False, proxy=_proxy())


class _SafeliteHttp:
    """Huella TLS de Chrome.

    CloudFront devuelve 403 al httpx de la imagen Docker (OpenSSL 3) aunque
    la IP publica sea la misma del Mac. La impersonacion de Chrome pasa.
    """

    def __init__(self, timeout: float = 45) -> None:
        self._timeout = timeout
        self._headers = {
            "Accept": "application/json",
            "Origin": ORIGIN,
            "Referer": REFERER,
            "Content-Type": "application/json",
            "X-Application-Name": APP_NAME,
        }
        self._session = _chrome()

    def __enter__(self) -> "_SafeliteHttp":
        return self

    def __exit__(self, *_exc: object) -> bool:
        self.close()
        return False

    def close(self) -> None:
        try:
            self._session.close()
        except Exception:
            pass

    def get(self, url: str, headers: dict | None = None, **kwargs: Any):
        return self._send("GET", url, headers=headers, **kwargs)

    def post(self, url: str, headers: dict | None = None, **kwargs: Any):
        return self._send("POST", url, headers=headers, **kwargs)

    def _send(self, method: str, url: str, headers: dict | None = None, **kwargs: Any):
        merged = dict(self._headers)
        if headers:
            merged.update(headers)
        timeout = kwargs.pop("timeout", self._timeout)
        last = None
        for attempt in range(3):
            last = self._session.request(
                method,
                url,
                headers=merged,
                timeout=timeout,
                **kwargs,
            )
            code = last.status_code
            body = (getattr(last, "text", None) or "")[:500].lower()
            if code == 403 and ("cloudfront" in body or "request blocked" in body):
                _mark_digital_blocked()
                return last
            if code not in (403, 429, 503) or attempt == 2:
                return last
            if code == 403 and "cloudfront" not in body and "request blocked" not in body:
                return last
            time.sleep(0.7 * (attempt + 1))
        return last


def _sx(timeout: float = 45):
    """Cliente HTTP. En Docker usa Chrome; sin curl_cffi, httpx del host."""
    if _CurlSession is not None:
        return _SafeliteHttp(timeout)
    log.warning("safelite sin curl_cffi; httpx puede recibir 403 de CloudFront")
    return httpx.Client(
        timeout=timeout,
        trust_env=False,
        proxy=_proxy(),
        headers={
            "User-Agent": "Mozilla/5.0",
            "Accept": "application/json",
            "Origin": ORIGIN,
            "Referer": REFERER,
            "Content-Type": "application/json",
            "X-Application-Name": APP_NAME,
        },
    )


def portal_url(work_order_id: str, token: str) -> str:
    if not work_order_id or not token:
        return ""
    return f"{PORTAL_BASE}?woid={work_order_id}&token={token}"


# ---------------------------------------------------------------------------
# ZIP / ubicación
# ---------------------------------------------------------------------------
def safelite_zip(zipcode: str) -> dict | None:
    """GET location/zip — ciudad, state, provider, isServiceable."""
    z = re.sub(r"\D", "", str(zipcode or ""))[:5]
    if len(z) != 5:
        return None
    if not _digital_blocked():
        try:
            with _sx() as c:
                r = c.get(f"{SAFELITE}/location/api/v1/location/zip/{z}")
        except Exception:
            # Un corte de red no puede tumbar la respuesta al cliente.
            log.exception("zip %s", z)
            return None
        if r.status_code == 200:
            try:
                return r.json()
            except Exception:
                return None
    return _heritage_zip(z)


# ---------------------------------------------------------------------------
# Vehículo
# ---------------------------------------------------------------------------
def _model_alts(model: str) -> list[str]:
    m = (model or "").strip()
    alts = [m, m.upper(), m.title()]
    if re.search(r"cr[\s\-]?v", m, re.I):
        alts += ["CR-V", "CRV", "Cr-v"]
    if re.search(r"f[\s\-]?150", m, re.I):
        alts += ["F Series F150", "F-150", "F150"]
    if re.search(r"f[\s\-]?250", m, re.I):
        alts += ["F Series F250", "F-250", "F250"]
    if re.search(r"f[\s\-]?350", m, re.I):
        alts += ["F Series F350", "F-350", "F350"]
    if re.search(r"cx[\s\-]?5", m, re.I):
        alts += ["CX-5", "CX5"]
    if re.search(r"cx[\s\-]?9", m, re.I):
        alts += ["CX-9", "CX9"]
    if re.search(r"\brangers?\b", m, re.I):
        alts += ["Ranger Pickup", "Ranger"]
    if re.search(r"\bquests?\b", m, re.I):
        alts += ["Quest US Only", "Quest"]
    compact = re.sub(r"[^a-z0-9]", "", m.lower())
    if compact in {"1500", "2500", "3500"}:
        # El catálogo no tiene "3500". Es "Pickup 3500".
        alts = [f"Pickup {compact}", f"Ram {compact}"] + alts
    if compact == "r4":
        alts += ["RAV4"]
    if compact in {"rl", "35rl"}:
        # 2000 el catálogo se llama 3.5rl. Años siguientes usan RL.
        alts += ["3.5rl", "RL", "3.5 RL"]
    if compact in {"tacoma", "tacomapickup"}:
        alts += ["Tacoma Pickup", "TACOMA PICKUP"]
    if compact in {"t100", "t100pickup"}:
        alts += ["T100 Pickup", "T100 PICKUP"]
    if compact in {"3", "mazda3"}:
        alts += ["3", "Mazda3", "Mazda 3"]
    if compact in {"e150", "e250", "e350"}:
        num = compact[1:]
        # 2007 el catálogo solo dice Econoline. Otros años parten E150/E250/E350.
        alts += [f"Econoline E{num}", f"E-Series E{num}", "Econoline"]
    return list(dict.fromkeys(a for a in alts if a))


def _pickup_makes(year: str, make: str, model: str) -> list[str]:
    """1500/2500/3500: desde 2011 el catálogo es Ram. Antes es Dodge."""
    mk = (make or "").strip()
    compact = re.sub(r"[^a-z0-9]", "", (model or "").lower())
    # "2003 Ford 3500" es una F-350, no un Dodge ni un Ram.
    if mk.lower() in {"ford", "chevrolet", "gmc", "chevy"}:
        return [mk] if mk else []
    if compact not in {
        "1500", "2500", "3500",
        "pickup1500", "pickup2500", "pickup3500",
        "ram1500", "ram2500", "ram3500",
    }:
        return [mk] if mk else []
    try:
        y = int(str(year).strip())
    except ValueError:
        y = 0
    ordered = ["Ram", "Dodge", mk] if y >= 2011 else ["Dodge", "Ram", mk]
    return list(dict.fromkeys(a for a in ordered if a))


def _find_styles(year: str | int, make: str, model: str) -> tuple[str, str, list]:
    """Marca, modelo de catálogo y estilos. Lista vacía si ese año no existe."""
    y = str(year).strip()
    if not (y and (make or "").strip() and (model or "").strip()):
        return "", "", []
    if _digital_blocked():
        return "", "", []
    with _sx() as client:
        for mk in _pickup_makes(y, make, model):
            for alt in _model_alts(model):
                response = client.get(
                    f"{SAFELITE}/vehicle/api/v1/vehicle/Styles/{y}/{quote(mk)}/{quote(alt)}"
                )
                if response.status_code == 403:
                    return "", "", []
                if response.status_code == 200 and response.json():
                    return mk, alt, list(response.json())
    return "", "", []


def safelite_vehicle(year: str | int, make: str, model: str) -> dict | None:
    """
    Resuelve carId + style (prefiere 4 door si hay).
    Devuelve el JSON de lookup + claves _style y _model.
    """
    y = str(year).strip()
    mk, md, styles = _find_styles(y, make, model)
    if not styles:
        return None
    with _sx() as c:

        def style_name(s: Any) -> str:
            return s if isinstance(s, str) else str(s.get("style") or s.get("name") or s)

        ranked = sorted(
            styles,
            key=lambda s: (
                0 if "4 door" in style_name(s).lower() else 1,
                0
                if "sedan" in style_name(s).lower() or "utility" in style_name(s).lower()
                else 1,
                style_name(s),
            ),
        )
        style = style_name(ranked[0])
        path = "/".join(quote(p, safe="") for p in [y, mk, md, str(style)])
        r2 = c.get(f"{SAFELITE}/vehicle/api/v1/vehicle/lookup/{path}")
        if r2.status_code != 200:
            return None
        data = r2.json()
        data["_style"] = style
        data["_model"] = md
        data["_make"] = mk
        return data


def safelite_same_windshield(year: str | int, make: str, model: str, zipcode: str) -> bool:
    """True si todas las cabinas de ese año usan el mismo parabrisas."""
    mk, md, styles = _find_styles(year, make, model)
    if not styles:
        offer = heritage_offer(year, make, model, zipcode)
        return bool(offer.get("ok") and offer.get("same"))
    if len(styles) == 1:
        return True
    z = re.sub(r"\D", "", str(zipcode or ""))[:5]
    if len(z) != 5:
        return False
    chosen: set[str] = set()
    y = str(year).strip()
    for item in styles:
        name = item if isinstance(item, str) else str(item.get("style") or item.get("name") or item)
        path = "/".join(quote(part, safe="") for part in [y, mk, md, name])
        with _sx() as client:
            lookup = client.get(f"{SAFELITE}/vehicle/api/v1/vehicle/lookup/{path}")
        if lookup.status_code != 200:
            return False
        car_id = str((lookup.json() or {}).get("carId") or "")
        if not car_id:
            return False
        parts, preferred = _windshield_parts(car_id, z)
        glass = _choose_windshield(parts, preferred, False, False) or {}
        number = str(glass.get("partNumber") or "")
        if not number:
            return False
        chosen.add(number)
    return len(chosen) == 1


# ---------------------------------------------------------------------------
# Parts (parabrisas / ADAS questions)
# ---------------------------------------------------------------------------
def _walk_part_questions(part_questions: list) -> list:
    """Responde el arbol de preguntas (prefiere No) y devuelve answerResults."""
    if not part_questions:
        return []
    by_seq = {q.get("questionSequence"): q for q in part_questions}
    seq = min(by_seq.keys()) if by_seq else None
    answers: list = []
    seen: set = set()
    while seq is not None and seq not in seen and seq in by_seq:
        seen.add(seq)
        q = by_seq[seq]
        opts = q.get("answers") or []
        pick = None
        for a in opts:
            if (a.get("answerText") or "").strip().lower() in ("no", "n"):
                pick = a
                break
        if not pick:
            for a in opts:
                if a.get("answerResult"):
                    pick = a
                    break
        if not pick and opts:
            pick = opts[0]
        if not pick:
            break
        answers.append(
            {
                "questionSequence": q.get("questionSequence"),
                "answerText": pick.get("answerText"),
                "answerResult": pick.get("answerResult") or "",
                "problemQuestionId": pick.get("problemQuestionId"),
            }
        )
        if pick.get("answerResult"):
            break
        seq = pick.get("nextQuestionSequence")
    return answers


def _normalize_glass_parts(data: dict) -> list:
    glass_parts = []
    for item in data.get("partsOrQuestions") or data.get("glassPieceParts") or []:
        gp = item.get("glassPiece") or {"location": "Windshield", "name": "Single"}
        parts_list = item.get("parts") or []
        if not parts_list and item.get("partNumber"):
            parts_list = [item]
        for p in parts_list:
            if not p:
                continue
            glass_parts.append(
                {
                    "partNumber": p.get("safelitePartNumber")
                    or p.get("basePartNumber")
                    or p.get("partNumber"),
                    "basePartNumber": p.get("basePartNumber") or p.get("partNumber"),
                    "partType": p.get("partType") or "GLASS",
                    "location": gp.get("location") or "Windshield",
                    "name": gp.get("name") or "Single",
                    "color": p.get("color"),
                    "requiresRecalibration": bool(p.get("requiresRecalibration", False)),
                    "isChildPart": False,
                    "childParts": [
                        {
                            "partNumber": ch.get("safelitePartNumber") or ch.get("partNumber"),
                            "basePartNumber": ch.get("partNumber"),
                            "partType": ch.get("partType"),
                            "isChildPart": True,
                        }
                        for ch in (p.get("childParts") or [])
                    ],
                }
            )
    return [g for g in glass_parts if g.get("partNumber")]


def safelite_parts(car_id: str, zipcode: str) -> list:
    """Obtiene piezas; si hay preguntas ADAS, responde No y pide /parts."""
    with _sx() as c:
        base = {
            "carId": car_id,
            "glassPieces": [{"location": "Windshield", "name": "Single"}],
            "zip": zipcode,
            "vin": "",
            "referralSeqNumber": "",
            "parentAccountNumber": CASH_PARENT,
        }
        data = None
        for st in ("Install", "Replace"):
            payload = {**base, "serviceType": st}
            r = c.post(f"{SAFELITE}/parts/api/v1/parts/parts-or-questions", json=payload)
            if r.status_code == 200:
                data = r.json()
                break
        if not data:
            log.error("parts-or-questions fail car=%s zip=%s", car_id, zipcode)
            return []

        glass_parts = _normalize_glass_parts(data)
        if glass_parts:
            return glass_parts

        for item in data.get("partsOrQuestions") or []:
            qs = item.get("partQuestions") or []
            if not qs:
                continue
            answers = _walk_part_questions(qs)
            if not answers:
                continue
            part_num = ""
            for a in reversed(answers):
                if a.get("answerResult"):
                    part_num = a["answerResult"]
                    break
            for st in ("Install", "Replace"):
                payload = {
                    **base,
                    "serviceType": st,
                    "answerResults": answers,
                    "glassPieces": [{"location": "Windshield", "name": "Single"}],
                }
                r = c.post(f"{SAFELITE}/parts/api/v1/parts/parts", json=payload)
                if r.status_code == 200:
                    glass_parts = _normalize_glass_parts(r.json())
                    if glass_parts:
                        return glass_parts
                    gpp = r.json().get("glassPieceParts") or r.json().get("parts") or []
                    if gpp:
                        return _normalize_glass_parts({"partsOrQuestions": gpp})
                if part_num:
                    return [
                        {
                            "partNumber": part_num,
                            "basePartNumber": part_num,
                            "partType": "GLASS",
                            "location": "Windshield",
                            "name": "Single",
                            "color": None,
                            "requiresRecalibration": False,
                            "isChildPart": False,
                            "childParts": [],
                        }
                    ]
        log.error("parts unresolved for %s", car_id)
        return []


def _line_items(glass_parts: list) -> list:
    out = []
    for gp in glass_parts:
        out.append(
            {
                "partNumber": gp["partNumber"],
                "basePartNumber": gp.get("basePartNumber"),
                "location": gp.get("location"),
                "name": gp.get("name"),
                "color": gp.get("color"),
                "partType": gp.get("partType"),
                "requiresRecalibration": gp.get("requiresRecalibration"),
            }
        )
        for ch in gp.get("childParts") or []:
            out.append(
                {
                    "partNumber": ch["partNumber"],
                    "basePartNumber": ch.get("basePartNumber"),
                    "location": gp.get("location"),
                    "name": gp.get("name"),
                    "partType": ch.get("partType"),
                }
            )
    return out


# ---------------------------------------------------------------------------
# Helpers de formato de slots
# ---------------------------------------------------------------------------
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


def _clean_days_payload(days_list: list) -> list[dict]:
    """Normaliza respuesta days/timeSlots del API."""
    clean = []
    for d in days_list or []:
        slots = d.get("timeSlots") or d.get("TimeSlots") or []
        if not slots:
            continue
        clean.append(
            {
                "date": d.get("date") or d.get("Date"),
                "timeSlots": [
                    {
                        "id": s.get("id") or s.get("routeCode") or s.get("Id"),
                        "startTime": s.get("startTime") or s.get("StartTime"),
                        "endTime": s.get("endTime") or s.get("EndTime"),
                    }
                    for s in slots
                    if (s.get("id") or s.get("routeCode") or s.get("Id"))
                    and (s.get("startTime") or s.get("StartTime"))
                ],
            }
        )
    return clean


def flatten_slots(days: list, limit: int = 40) -> list[dict]:
    """Aplana huecos del API a lista plana [{date, id, startTime, endTime, ...}]."""
    out = []
    for d in days or []:
        iso = d.get("date") or ""
        for s in d.get("timeSlots") or []:
            st, et = s.get("startTime") or "", s.get("endTime") or ""
            sid = s.get("id") or ""
            if not iso or not sid or not st:
                continue
            out.append(
                {
                    "date": iso,
                    "id": sid,
                    "startTime": st,
                    "endTime": et,
                    "period": _slot_period(st),
                    "label": f"{_fmt_day(iso)}, de {_fmt_hour(st)} a {_fmt_hour(et)}",
                    "source": "safelite_live",
                }
            )
            if len(out) >= limit:
                return out
    return out


# ---------------------------------------------------------------------------
# Disponibilidad DOMICILIO (mobile-time-slots)
# ---------------------------------------------------------------------------
def safelite_slots(
    car_id: str,
    zipcode: str,
    vehicle: dict,
    glass_parts: list,
    days: int = 21,
) -> list:
    """
    Disponibilidad REAL a domicilio (mobile-time-slots).
    Misma API que www.safelite.com al elegir dia/hora mobile.
    Devuelve: [{date, timeSlots:[{id, startTime, endTime}]}]
    """
    start = (date.today() + timedelta(days=1)).isoformat()
    end = (date.today() + timedelta(days=max(7, days))).isoformat()
    body = {
        "startDate": start,
        "endDate": end,
        "applicationName": APP_NAME,
        "parentAccountNumber": CASH_PARENT,
        "carId": car_id,
        "lineItems": _line_items(glass_parts),
        "glassPieces": [{"location": "Windshield", "name": "Single"}],
        "eon": "0",
        "billToAccountNumber": CASH_BILL,
        "coverage": {"status": "Unknown", "deductible": 0.0, "additionalAuthFlag": "N"},
        "partSelection": {
            "hasAnsweredPartQuestions": False,
            "hasAnsweredMoldingQuestions": False,
            "hasAnsweredCapabilityQuestions": False,
            "hasManuallySelectedParts": False,
        },
        "vehicle": {
            "year": vehicle.get("year"),
            "make": vehicle.get("make"),
            "model": vehicle.get("_model") or vehicle.get("model"),
            "style": vehicle.get("_style") or vehicle.get("style"),
            "vin": "",
        },
        "zipCode": zipcode,
    }
    with _sx() as c:
        r = c.post(f"{SAFELITE}/schedule/api/v1/schedule/mobile-time-slots", json=body)
        if r.status_code != 200:
            log.error("slots API %s %s", r.status_code, r.text[:300])
            return []
        data = r.json() or {}
        days_list = data.get("days") or data.get("Days") or []
        clean = _clean_days_payload(days_list)
        total = sum(len(d["timeSlots"]) for d in clean)
        log.info(
            "SAFELITE LIVE mobile zip=%s car=%s days=%s windows=%s range=%s..%s",
            zipcode,
            car_id,
            len(clean),
            total,
            start,
            end,
        )
        return clean


# ---------------------------------------------------------------------------
# Disponibilidad TALLER (shop-time-slots / InShop)
# ---------------------------------------------------------------------------
def safelite_shop_slots(
    lead: dict | None = None,
    veh: dict | None = None,
    days: int = 14,
    *,
    zipcode: str | None = None,
    year: str | int | None = None,
    make: str | None = None,
    model: str | None = None,
) -> list[dict]:
    """
    Ventanas LIVE de TALLER (InShop). Lista aplanada (flatten_slots).

    Podes pasar lead={year,make,model,zip,address} o zipcode+year+make+model.
    """
    lead = lead or {}
    zipc = (
        (zipcode or "").strip()
        or re.sub(r"\D", "", str(lead.get("zip") or ""))[:5]
        or (re.search(r"\b(\d{5})\b", lead.get("address") or "") or [None, ""])[1]
    )
    if not zipc or len(str(zipc)) != 5:
        return []
    zipc = str(zipc)[:5]

    y = year if year is not None else lead.get("year")
    mk = (make if make is not None else lead.get("make") or "") or ""
    md = (model if model is not None else lead.get("model") or "") or ""

    try:
        zinfo = safelite_zip(zipc) or {}
        if zinfo.get("invalidZip"):
            return []
        if zinfo.get("heritage") or _digital_blocked() or not zinfo:
            offer = heritage_offer(y, mk, md, zipc)
            return flatten_slots(offer.get("shop_days") or [], limit=40)
        provider = str(zinfo.get("providerNumber") or zinfo.get("zipCodeCtu") or "").strip()
        if not provider:
            return []
        if not veh:
            veh = safelite_vehicle(y, mk, md)
        if not veh:
            return []
        parts = safelite_parts(veh["carId"], zipc)
        if not parts:
            return []
        start = (date.today() + timedelta(days=1)).isoformat()
        end = (date.today() + timedelta(days=max(7, days))).isoformat()
        body = {
            "startDate": start,
            "endDate": end,
            "applicationName": APP_NAME,
            "parentAccountNumber": CASH_PARENT,
            "billToAccountNumber": CASH_BILL,
            "carId": veh["carId"],
            "ProviderNumber": provider,
            "providerNumber": provider,
            "ShopAppointmentType": "InShop",
            "shopAppointmentType": "InShop",
            "lineItems": _line_items(parts),
            "glassPieces": [{"location": "Windshield", "name": "Single"}],
            "eon": "0",
            "coverage": {"status": "Unknown", "deductible": 0.0, "additionalAuthFlag": "N"},
            "partSelection": {
                "hasAnsweredPartQuestions": False,
                "hasAnsweredMoldingQuestions": False,
                "hasAnsweredCapabilityQuestions": False,
                "hasManuallySelectedParts": False,
            },
            "vehicle": {
                "year": veh.get("year"),
                "make": veh.get("make"),
                "model": veh.get("_model") or veh.get("model"),
                "style": veh.get("_style") or veh.get("style"),
                "vin": "",
            },
            "zipCode": zipc,
        }
        with _sx() as c:
            r = c.post(f"{SAFELITE}/schedule/api/v1/schedule/shop-time-slots", json=body)
            if r.status_code != 200:
                log.error("shop slots API %s %s", r.status_code, (r.text or "")[:200])
                if _digital_blocked():
                    offer = heritage_offer(y, mk, md, zipc)
                    return flatten_slots(offer.get("shop_days") or [], limit=40)
                return []
            days_list = (r.json() or {}).get("days") or []
        return flatten_slots(_clean_days_payload(days_list), limit=40)
    except Exception:
        log.exception("safelite_shop_slots")
        return []


# ---------------------------------------------------------------------------
# Pipeline completo: zip → vehicle → parts → mobile slots (un solo call)
# ---------------------------------------------------------------------------
def fetch_availability(
    year: str | int,
    make: str,
    model: str,
    zipcode: str,
    days: int = 21,
) -> dict:
    """
    Flujo completo de disponibilidad a domicilio (lo que hace la web).

    return: {
      ok, zip_info, vehicle, parts, days (raw), options (flatten), error
    }
    """
    z = re.sub(r"\D", "", str(zipcode))[:5]
    out: dict[str, Any] = {
        "ok": False,
        "zip_info": None,
        "vehicle": None,
        "parts": [],
        "days": [],
        "options": [],
        "error": "",
    }
    zinfo = safelite_zip(z)
    out["zip_info"] = zinfo
    if zinfo is None:
        out["error"] = "zip_api_error"
        return out
    if zinfo.get("isServiceable") is False:
        out["error"] = "zip_no_servicio"
        return out

    veh = safelite_vehicle(year, make, model)
    out["vehicle"] = veh
    if not veh:
        out["error"] = "vehicle_fail"
        return out

    parts = safelite_parts(veh["carId"], z)
    out["parts"] = parts
    if not parts:
        out["error"] = "parts_fail"
        return out

    days_raw = safelite_slots(veh["carId"], z, veh, parts, days=days)
    out["days"] = days_raw
    options = flatten_slots(days_raw, limit=40)
    out["options"] = options
    if not options:
        out["error"] = "sin_ventanas"
        return out
    out["ok"] = True
    return out


# ---------------------------------------------------------------------------
# Booking: save-session/fmg → load-session → submit-order  (= Continue en web)
# ---------------------------------------------------------------------------
def safelite_book(
    lead: dict,
    vehicle: dict,
    glass_parts: list,
    slot: dict,
    slot_date: str,
) -> dict:
    """
    Agenda real en Safelite.

    lead necesita: zip, address, city?, state?, name?,
                   pool_phone o phone, pool_email o email
    slot: {id, startTime, endTime}
    """
    zipcode = lead["zip"]
    zip_info = safelite_zip(zipcode) or {}
    name = (lead.get("name") or "Customer Service").strip()
    parts = name.split(None, 1)
    first, last = parts[0], (parts[1] if len(parts) > 1 else "Customer")
    # pool para la web; no el numero real del cliente si se puede
    phone = re.sub(r"\D", "", lead.get("pool_phone") or lead.get("phone") or "")
    email = (lead.get("pool_email") or lead.get("email") or f"citas.{phone or 'user'}@gmail.com").strip()
    address = lead.get("address") or ""
    city = lead.get("city") or zip_info.get("city") or ""
    state = lead.get("state") or zip_info.get("state") or ""

    base_order = {
        "vehicle": {
            "carId": vehicle["carId"],
            "year": int(vehicle["year"]),
            "make": vehicle["make"],
            "model": vehicle.get("_model") or vehicle["model"],
            "style": vehicle.get("_style") or vehicle.get("style"),
            "vin": None,
            "vehicleSubType": vehicle.get("vehicleSubType"),
            "vehicleSpecialClass": None,
            "isBigTruck": bool(vehicle.get("isBigTruck")),
            "canSafeliteService": True,
            "vinRequired": False,
            "registration": {
                "firstName": first,
                "lastName": last,
                "streetAddress": address,
                "city": city,
                "state": state,
                "zipCode": zipcode,
                "licensePlateNumber": None,
            },
        },
        "customer": {
            "emailAddress": email,
            "firstName": first,
            "lastName": last,
            "isSmsOptIn": True,
            "phoneNumber": phone,
            "address": {
                "streetAddress": address,
                "streetAddress2": None,
                "city": city,
                "state": state,
                "zipCode": zipcode,
            },
        },
        "damage": {
            "numberOfChips": 0,
            "glassToReplace": [{"location": "Windshield", "name": "Single"}],
            "isRepair": False,
            "partQuestionAnswers": None,
            "moldingQuestionAnswers": None,
            "capabilityQuestionAnswers": None,
            "installOemGlass": False,
            "dateOfLoss": None,
            "damageCause": None,
        },
        "lineItems": {
            "glassParts": glass_parts,
            "supportingItems": [],
            "vaps": [],
            "serverData": "",
            "promos": [],
        },
        "payment": {
            "InsuranceCoverage": {"isVerified": False, "claimNumber": None},
            "isInsurance": False,
            "parentAccountNumber": CASH_PARENT,
            "billToAccountNumber": CASH_BILL,
            "isClaimAndCoverage": False,
            "canScheduleOnline": True,
            "isManagedAccount": False,
            "inactivePromos": None,
            "isCreditCard": False,
            "isPaypal": False,
            "isAfterPay": False,
            "isApplePay": False,
            "paypalToken": None,
            "nextGenSettledAmount": 0,
            "ccToken": {
                "subscriptionId": None,
                "expMonth": None,
                "expYear": None,
                "cardType": None,
                "billToPostalCode": None,
                "billToFirstName": None,
                "billToLastName": None,
                "referenceNumber": None,
                "authCode": None,
                "transactionId": None,
                "transReferenceNumber": None,
                "lastFour": None,
            },
        },
        "policy": {
            "isItac": False,
            "isNoComp": False,
            "currentDeductible": 0,
            "originalDeductible": 0,
            "policyNumber": None,
        },
        "serviceLocation": {
            "streetAddress": address,
            "streetAddress2": None,
            "city": city,
            "state": state,
            "zipCode": zipcode,
            "zipCodeCtu": zip_info.get("zipCodeCtu") or "",
            "appointmentType": "Mobile",
            "isVehicleProtected": "true",
            "provider": {
                "providerNumber": zip_info.get("providerNumber") or "01501",
                "address": {
                    "streetAddress": None,
                    "city": city,
                    "state": state,
                    "zipCode": zipcode,
                    "zipCodeCtu": zip_info.get("zipCodeCtu") or "",
                },
            },
            "techNotes": (
                f"Windshield {vehicle.get('year')} {vehicle.get('make')} "
                f"{vehicle.get('model')}. Phone {phone}"
            ),
        },
        "schedule": {
            "date": slot_date,
            "startTime": slot["startTime"],
            "endTime": slot["endTime"],
            "routeCode": slot["id"],
            "jobMaxMinutes": "120",
            "jobMinMinutes": "60",
        },
        "referralCorrelationId": None,
        "referralDate": None,
        "referralNumber": None,
        "referralSequenceNumber": None,
        "eon": None,
        "createUnscheduledStatusWorkOrderForPIA": False,
        "lockToken": None,
        "isRecalAckOptIn": False,
        "isMSRFeeApplicable": False,
        "isMSRFeeCoveredByInsurance": False,
        "cashPriceSubTotal": "0",
    }

    save_payload = {
        "submitAfterSave": False,
        "userAgent": "Mozilla/5.0",
        "applicationUser": {
            "crmCustomerId": None,
            "experiments": [],
            "lastPage": "confirmation",
            "pageData": {},
            "savedSessionId": None,
            "affiliateCookies": None,
        },
        "order": base_order,
    }

    with _sx() as c:
        r = c.post(f"{SAFELITE}/order/api/v1/order/save-session/fmg", json=save_payload)
        if r.status_code != 200:
            raise RuntimeError(f"save-session {r.status_code}: {r.text[:300]}")
        sess = r.json()

        ref_date = (sess.get("referralDate") or "")[:10]
        r2 = c.post(
            f"{SAFELITE}/order/api/v1/order/load-session",
            json={
                "savedSessionId": sess["savedSessionId"],
                "referralNumber": str(sess["referralNumber"]),
                "referralDate": ref_date,
                "parentAccountNumber": str(sess.get("parentAccountNumber") or CASH_PARENT),
                "referralCorrelationId": sess.get("referralCorrelationId"),
            },
        )
        if r2.status_code != 200:
            raise RuntimeError(f"load-session {r2.status_code}: {r2.text[:300]}")
        loaded = r2.json()
        order = loaded.get("order") or base_order

        order["schedule"] = {
            "date": slot_date,
            "startTime": slot["startTime"],
            "endTime": slot["endTime"],
            "routeCode": slot["id"],
            "jobMaxMinutes": "120",
            "jobMinMinutes": "60",
        }
        order.setdefault("customer", {})
        order["customer"]["phoneNumber"] = phone
        order["customer"]["firstName"] = first
        order["customer"]["lastName"] = last
        order["customer"]["isSmsOptIn"] = True
        order["customer"].setdefault("address", {})
        order["customer"]["address"].update(
            {
                "streetAddress": address,
                "city": city,
                "state": state,
                "zipCode": zipcode,
            }
        )
        order.setdefault("serviceLocation", {})
        order["serviceLocation"].update(
            {
                "streetAddress": address,
                "city": city,
                "state": state,
                "zipCode": zipcode,
                "appointmentType": "Mobile",
            }
        )
        if isinstance(order["serviceLocation"].get("isVehicleProtected"), bool):
            order["serviceLocation"]["isVehicleProtected"] = (
                "true" if order["serviceLocation"]["isVehicleProtected"] else "false"
            )

        submit = {
            "submitAfterSave": True,
            "userAgent": "Mozilla/5.0",
            "applicationUser": {
                "crmCustomerId": str(sess.get("crmCustomerId") or ""),
                "experiments": [],
                "lastPage": "confirmation",
                "pageData": (loaded.get("applicationUser") or {}).get("pageData") or {},
                "savedSessionId": str(sess.get("savedSessionId") or ""),
                "affiliateCookies": None,
            },
            "order": order,
        }
        r3 = c.post(f"{SAFELITE}/order/api/v1/order/submit-order", json=submit)
        if r3.status_code != 200:
            raise RuntimeError(f"submit {r3.status_code}: {r3.text[:400]}")
        result = r3.json()

    woid = result.get("workOrderId") or ""
    token = result.get("customerPortalLoginToken") or ""

    return {
        "work_order": result.get("workOrderNumber") or "",
        "work_order_id": woid,
        "status": result.get("workOrderStatus") or "",
        "eon": result.get("eon") or "",
        "referral": result.get("referralNumber") or "",
        "portal": portal_url(woid, token),
        "slot_date": slot_date,
        "slot_start": slot["startTime"],
        "slot_end": slot["endTime"],
        "raw": result,
    }


# ---------------------------------------------------------------------------
# Precio final (vidrio + clips + fees + tax). No confirma la cita.
# ---------------------------------------------------------------------------
def _provider_number(zip_info: dict | None) -> str:
    info = zip_info or {}
    provider = str(info.get("providerNumber") or info.get("zipCodeCtu") or "")
    if provider.startswith("00") and len(provider) > 5:
        provider = provider[1:]
    return provider


def _providers_ctu(client: httpx.Client, zipcode: str) -> str:
    """CTU de /zip/{zip}/providers. A veces el ZIP trae otro provider que no calcula impuesto."""
    z = re.sub(r"\D", "", str(zipcode or ""))[:5]
    if len(z) != 5:
        return ""
    response = client.get(f"{SAFELITE}/location/api/v1/location/zip/{z}/providers")
    if response.status_code != 200:
        return ""
    return str((response.json() or {}).get("zipCodeCtu") or "")


def _cents(value: Any) -> int:
    try:
        return int(round(float(value or 0) * 100))
    except (TypeError, ValueError):
        return 0


def _dollars(cents: int) -> float:
    return round(cents / 100, 2)


# PRECIO AL CLIENTE: una parte del total que devuelve la consulta en vivo.
# Se redondea al múltiplo de 5 más cercano y nunca baja del mínimo. No hay máximo.
PARTE_DEL_TOTAL = 0.65
MIN_CUSTOMER_PRICE = 220


def _customer_price(safelite_total: float, year=None, make: str = "", model: str = "", calibracion: bool = True) -> int:
    """65% de la consulta. Carro común sin calibración: entre el mínimo y 300$ (precio_comun.py)."""
    precio = int(round(float(safelite_total) * PARTE_DEL_TOTAL / 5.0) * 5)
    if precio <= 0:
        return 0
    precio = max(precio, MIN_CUSTOMER_PRICE)
    if not calibracion and es_comun(year, make, model):
        return min(precio, MAXIMO_COMUN)
    return precio


def _part_numbers(part: dict) -> list[str]:
    """partNumber de catalogo (FW04534GTYN), no el safelitePartNumber con espacio."""
    out: list[str] = []

    def add(node: dict) -> None:
        number = str(node.get("partNumber") or "").strip()
        if number and number not in out:
            out.append(number)
        for child in node.get("childParts") or []:
            if isinstance(child, dict):
                add(child)

    add(part)
    return out


def _is_oem_part(part: dict) -> bool:
    blob = " ".join(
        str(part.get(key) or "")
        for key in ("partNumber", "safelitePartNumber", "basePartNumber", "description")
    ).upper()
    return "OEM" in blob


def _parts_from_response(data: dict | None) -> tuple[list[dict], list]:
    parts: list[dict] = []
    questions: list = []
    if not data:
        return parts, questions
    items = data.get("partsOrQuestions") or data.get("glassPieceParts") or []
    for item in items:
        parts.extend(p for p in (item.get("parts") or []) if isinstance(p, dict))
        qs = item.get("partQuestions") or []
        if qs and not questions:
            questions = qs
    return parts, questions


def _windshield_parts(car_id: str, zipcode: str) -> tuple[list[dict], str | None]:
    """Piezas de parabrisas y, si hubo preguntas, el base part de las respuestas No."""
    base = {
        "carId": car_id,
        "glassPieces": [{"location": "Windshield", "name": "Single"}],
        "zip": zipcode,
        "vin": "",
        "referralSeqNumber": "",
        "parentAccountNumber": CASH_PARENT,
    }
    preferred: str | None = None
    with _sx() as client:
        data = None
        service_type = "Install"
        for service_type in ("Install", "Replace"):
            response = client.post(
                f"{SAFELITE}/parts/api/v1/parts/parts-or-questions",
                json={**base, "serviceType": service_type},
            )
            if response.status_code == 200:
                data = response.json()
                break
        parts, questions = _parts_from_response(data)
        if questions:
            answers = _walk_part_questions(questions)
            for answer in reversed(answers):
                if answer.get("answerResult"):
                    preferred = str(answer["answerResult"])
                    break
            if answers:
                response = client.post(
                    f"{SAFELITE}/parts/api/v1/parts/parts",
                    json={**base, "serviceType": service_type, "answerResults": answers},
                )
                if response.status_code == 200:
                    resolved, _ = _parts_from_response(response.json())
                    if resolved:
                        parts = resolved
        return parts, preferred


def _choose_windshield(
    parts: list[dict], preferred: str | None, oem: bool, recal: bool = False
) -> dict | None:
    pool = list(parts)
    if preferred:
        matched = [
            part
            for part in pool
            if str(part.get("basePartNumber") or "") == preferred
            or str(part.get("partNumber") or "").startswith(preferred)
        ]
        if matched:
            pool = matched
    if oem:
        oem_parts = [part for part in pool if _is_oem_part(part)]
        if not oem_parts:
            oem_parts = [part for part in parts if _is_oem_part(part)]
        if oem_parts:
            pool = oem_parts
    else:
        aftermarket = [part for part in pool if not _is_oem_part(part)]
        if aftermarket:
            pool = aftermarket
    if recal:
        with_sensor = [part for part in parts if part.get("requiresRecalibration")]
        if with_sensor:
            return with_sensor[0]
    plain = [part for part in pool if not part.get("requiresRecalibration")]
    return (plain or pool or [None])[0]


def _save_quote_session(
    zip_info: dict,
    vehicle: dict,
    glass: dict,
    zipcode: str,
    appointment: str,
) -> dict:
    """save-session sin submit. Hace falta el referral y el EON para cotizar."""
    city = zip_info.get("city") or ""
    state = zip_info.get("state") or ""
    provider = _provider_number(zip_info)
    order = {
        "vehicle": {
            "carId": vehicle["carId"],
            "year": int(vehicle["year"]),
            "make": vehicle["make"],
            "model": vehicle.get("_model") or vehicle["model"],
            "style": vehicle.get("_style") or vehicle.get("style"),
            "vin": None,
            "vehicleSubType": vehicle.get("vehicleSubType"),
            "vehicleSpecialClass": None,
            "isBigTruck": bool(vehicle.get("isBigTruck")),
            "canSafeliteService": True,
            "vinRequired": False,
            "registration": {
                "firstName": None,
                "lastName": None,
                "streetAddress": None,
                "city": city,
                "state": state,
                "zipCode": zipcode,
                "licensePlateNumber": None,
            },
        },
        "customer": {
            "emailAddress": None,
            "firstName": None,
            "lastName": None,
            "isSmsOptIn": False,
            "phoneNumber": None,
            "address": {
                "streetAddress": None,
                "streetAddress2": None,
                "city": city,
                "state": state,
                "zipCode": zipcode,
            },
        },
        "damage": {
            "numberOfChips": 0,
            "glassToReplace": [{"location": "Windshield", "name": "Single"}],
            "isRepair": False,
            "partQuestionAnswers": None,
            "moldingQuestionAnswers": None,
            "capabilityQuestionAnswers": None,
            "installOemGlass": _is_oem_part(glass),
            "dateOfLoss": None,
            "damageCause": None,
        },
        "lineItems": {
            "glassParts": [
                {
                    "partNumber": glass.get("partNumber"),
                    "basePartNumber": glass.get("basePartNumber"),
                    "partType": glass.get("partType") or "WINDSHIELD",
                    "location": "Windshield",
                    "name": "Single",
                    "color": glass.get("color"),
                    "requiresRecalibration": bool(glass.get("requiresRecalibration")),
                    "childParts": glass.get("childParts") or [],
                }
            ],
            "supportingItems": [],
            "vaps": [],
            "serverData": "",
            "promos": [],
        },
        "payment": {
            "InsuranceCoverage": {"isVerified": False, "claimNumber": None},
            "isInsurance": False,
            "parentAccountNumber": CASH_PARENT,
            "billToAccountNumber": CASH_BILL,
            "isClaimAndCoverage": False,
            "canScheduleOnline": True,
            "isManagedAccount": False,
            "inactivePromos": None,
            "isCreditCard": False,
            "isPaypal": False,
            "isAfterPay": False,
            "isApplePay": False,
            "paypalToken": None,
            "nextGenSettledAmount": 0,
            "ccToken": {
                "subscriptionId": None,
                "expMonth": None,
                "expYear": None,
                "cardType": None,
                "billToPostalCode": None,
                "billToFirstName": None,
                "billToLastName": None,
                "referenceNumber": None,
                "authCode": None,
                "transactionId": None,
                "transReferenceNumber": None,
                "lastFour": None,
            },
        },
        "policy": {
            "isItac": False,
            "isNoComp": False,
            "currentDeductible": 0,
            "originalDeductible": 0,
            "policyNumber": None,
        },
        "serviceLocation": {
            "streetAddress": None,
            "streetAddress2": None,
            "city": city,
            "state": state,
            "zipCode": zipcode,
            "zipCodeCtu": zip_info.get("zipCodeCtu") or "",
            "appointmentType": appointment,
            "isVehicleProtected": "true",
            "provider": {
                "providerNumber": provider,
                "address": {
                    "streetAddress": None,
                    "city": city,
                    "state": state,
                    "zipCode": zipcode,
                    "zipCodeCtu": zip_info.get("zipCodeCtu") or "",
                },
            },
            "techNotes": None,
        },
        "schedule": {
            "date": None,
            "startTime": None,
            "endTime": None,
            "routeCode": None,
            "jobMaxMinutes": None,
            "jobMinMinutes": None,
        },
        "referralCorrelationId": None,
        "referralDate": None,
        "referralNumber": None,
        "referralSequenceNumber": None,
        "eon": None,
        "createUnscheduledStatusWorkOrderForPIA": False,
        "lockToken": None,
        "isRecalAckOptIn": False,
        "isMSRFeeApplicable": False,
        "isMSRFeeCoveredByInsurance": False,
        "cashPriceSubTotal": "0",
    }
    payload = {
        "submitAfterSave": False,
        "submitToMainframe": False,
        "userAgent": "Mozilla/5.0",
        "applicationUser": {
            "crmCustomerId": None,
            "experiments": [],
            "lastPage": "quote",
            "pageData": {},
            "savedSessionId": None,
            "affiliateCookies": None,
        },
        "order": order,
    }
    with _sx() as client:
        response = client.post(f"{SAFELITE}/order/api/v1/order/save-session/fmg", json=payload)
    if response.status_code != 200:
        raise RuntimeError(f"save-session {response.status_code}: {response.text[:300]}")
    return response.json()


def _quote_headers(session: dict) -> dict[str, str]:
    return {
        "X-Application-Name": "FixMyGlass",
        "X-Enterprise-Order-Number": str(session.get("eon") or ""),
        "X-Referral-Sequence-Number": str(session.get("referralSequenceNumber") or ""),
    }


def _extra_part_numbers(
    client: httpx.Client,
    headers: dict,
    glass: dict,
    vehicle: dict,
    zip_info: dict,
    zipcode: str,
    session: dict,
    appointment: str,
) -> tuple[list[dict], bool]:
    """Fees, recalibracion y mobile fee. Devuelve partes extra y si mobile esta permitido."""
    extras: list[dict] = []
    mobile_ok = True
    parent = session.get("parentAccountNumber") or int(CASH_PARENT)
    bill_to = str(session.get("billToAccountNumber") or CASH_BILL)
    provider = _provider_number(zip_info)
    support = client.post(
        f"{SAFELITE}/parts/api/v2/parts/supporting-items",
        headers=headers,
        json={
            "carId": vehicle["carId"],
            "damageType": "Replace",
            "parentAccountNumber": parent,
            "parts": [glass],
            "numberOfRepairChips": 0,
            "providerNumber": zip_info.get("zipCodeCtu") or provider,
            "facilityType": appointment,
        },
    )
    if support.status_code == 200:
        body = support.json()
        rows = body if isinstance(body, list) else body.get("parts") or body.get("supportingItems") or []
        extras.extend(row for row in rows if isinstance(row, dict) and row.get("partNumber"))

    recal_type = glass.get("recalibrationType")
    if glass.get("requiresRecalibration") and recal_type:
        part_number = quote(str(glass.get("partNumber") or ""), safe="")
        path = (
            f"{SAFELITE}/parts/api/v1/parts/recal-parts/"
            f"{vehicle['carId']}/{part_number}/{quote(str(recal_type), safe='')}/"
            f"{parent}/{zipcode}/FixMyGlassNextGen/{session.get('referralSequenceNumber')}"
        )
        recal = client.get(path, headers=headers)
        if recal.status_code == 200:
            data = recal.json()
            mobile_ok = bool(data.get("allowMobileSchedule", True))
            for row in data.get("recalibrationParts") or []:
                if isinstance(row, dict) and row.get("partNumber"):
                    extras.append(row)
            for row in data.get("recalibrationFees") or []:
                if isinstance(row, dict) and row.get("partNumber"):
                    extras.append(row)

    if appointment == "Mobile":
        fee_url = (
            f"{SAFELITE}/parts/api/v2/parts/mobile-fee/"
            f"?serviceType=Install&facilityType=Mobile"
            f"&parentAccountNumber={parent}&billToAccountNumber={bill_to}"
            f"&providerNumber={provider}&isItacOptimized=false&zipCode={zipcode}"
        )
        fee = client.get(fee_url, headers=headers)
        if fee.status_code == 200:
            row = fee.json()
            if isinstance(row, dict) and row.get("partNumber"):
                extras.append(row)
    return extras, mobile_ok


def _price_and_tax(
    client: httpx.Client,
    headers: dict,
    session: dict,
    vehicle: dict,
    zip_info: dict,
    zipcode: str,
    part_numbers: list[str],
    appointment: str,
) -> list[dict]:
    provider = _provider_number(zip_info)
    parent = session.get("parentAccountNumber") or int(CASH_PARENT)
    bill_to = str(session.get("billToAccountNumber") or CASH_BILL)
    referral_date = str(session.get("referralDate") or "")[:10]
    sequence = session.get("referralSequenceNumber")
    try:
        sequence = int(sequence)
    except (TypeError, ValueError):
        sequence = 0

    def _post(url: str, body: dict) -> httpx.Response:
        response = None
        for attempt in range(3):
            response = client.post(url, headers=headers, json=body)
            if response.status_code < 500:
                return response
            if attempt < 2:
                time.sleep(1.5)
        return response

    priced = _post(
        f"{SAFELITE}/price/api/v1/price/order-items",
        {
            "parentAccountNumber": parent,
            "billToAccountNumber": bill_to,
            "providerNumber": provider,
            "carId": vehicle["carId"],
            "year": int(vehicle["year"]),
            "make": vehicle["make"],
            "model": vehicle.get("_model") or vehicle["model"],
            "eon": session.get("eon"),
            "state": zip_info.get("state") or "",
            "referralNumber": str(session.get("referralNumber") or ""),
            "referralSequenceNumber": sequence,
            "zipCode": zipcode,
            "serviceZipCode": zipcode,
            "referralDate": referral_date,
            "isReplacement": True,
            "deductible": 0,
            "coverageStatus": "",
            "lineItems": [{"partNumber": number} for number in part_numbers],
            "serverData": "",
            "AppName": "FixMyGlass",
        },
    )
    if priced.status_code != 200:
        raise RuntimeError(f"price {priced.status_code}: {priced.text[:300]}")
    price_data = priced.json()
    items = price_data.get("lineItems") or []
    mobile = appointment == "Mobile"
    tax_body = {
        "parentAccountNumber": parent,
        "billToAccountNumber": bill_to,
        "providerNumber": provider,
        "appointmentType": appointment,
        "pricedLineItems": [
            {
                "partNumber": item.get("partNumber"),
                "laborAmount": item.get("laborAmount") or 0,
                "kitPrice": item.get("kitPrice") or 0,
                "sellingPrice": item.get("sellingPrice") or 0,
                "promoCode": item.get("promoCode"),
            }
            for item in items
        ],
        "serviceLocation": {
            "addressLine1": None,
            "addressLine2": None,
            "city": zip_info.get("city") if mobile else None,
            "state": zip_info.get("state") if mobile else None,
            "zipCode": zipcode if mobile else None,
        },
        "serverData": price_data.get("serverData") or "",
        "AppName": "FixMyGlass",
    }
    taxed = _post(
        f"{SAFELITE}/price/api/v1/price/taxed-order-items",
        tax_body,
    )
    # En Panama City el provider 01284 cotiza el vidrio y el impuesto responde 500.
    # El CTU del mismo ZIP (06042) sí calcula el impuesto sobre esas líneas.
    ctu = str((zip_info or {}).get("zipCodeCtu") or "")
    if taxed.status_code >= 500 and ctu and ctu != str(provider):
        taxed = _post(
            f"{SAFELITE}/price/api/v1/price/taxed-order-items",
            {**tax_body, "providerNumber": ctu},
        )
    # 07050 trae provider 01821, que cotiza el vidrio y el impuesto responde 500.
    # /zip/07050/providers dice CTU 06548, y ese sí calcula el impuesto.
    if taxed.status_code >= 500:
        alt = _providers_ctu(client, zipcode)
        if alt and alt not in {str(provider), ctu}:
            taxed = _post(
                f"{SAFELITE}/price/api/v1/price/taxed-order-items",
                {**tax_body, "providerNumber": alt},
            )
    if taxed.status_code != 200:
        raise RuntimeError(f"tax {taxed.status_code}: {taxed.text[:300]}")
    return taxed.json().get("taxedLineItems") or items


# ---------------------------------------------------------------------------
# Respaldo: fixmyglass.safelite.com cuando digitalapi responde 403.
# El precio es el Price de QuoteDetails (sin impuesto). Los horarios salen
# de ScheduleDetails. No se confirma la cita.
# ---------------------------------------------------------------------------
HERITAGE = "https://fixmyglass.safelite.com"
_HERITAGE_WS = HERITAGE + "/External/services/VehicleWebService.asmx"
_offer_cache: dict[str, tuple[float, dict]] = {}
_offer_lock = threading.Lock()
_OFFER_TTL = 600


def _heritage_fields(html: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for match in re.finditer(r"<input\b([^>]*)>", html or "", re.I):
        attrs = match.group(1)
        name_m = re.search(r'name="([^"]*)"', attrs)
        if not name_m:
            continue
        val_m = re.search(r'value="([^"]*)"', attrs)
        fields[unescape(name_m.group(1))] = unescape(val_m.group(1)) if val_m else ""
    return fields


def _heritage_viewmodel(html: str, name: str) -> dict:
    marker = f"Safelite.{name}.viewModel"
    start = (html or "").find(marker)
    if start < 0:
        return {}
    start = html.find("{", start)
    if start < 0:
        return {}
    depth = 0
    for index, char in enumerate(html[start:], start):
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(html[start : index + 1])
                except json.JSONDecodeError:
                    return {}
    return {}


def _heritage_page(html: str, url: str) -> str:
    match = re.search(r"Safelite\.(\w+)\.viewModel", html or "")
    if match:
        return match.group(1)
    return (url or "").rsplit("/", 1)[-1]


def _heritage_post(session, response, updates: dict):
    fields = _heritage_fields(response.text or "")
    fields.update(updates)
    return session.post(
        response.url,
        data=fields,
        timeout=45,
        headers={"Referer": response.url, "Origin": HERITAGE},
    )


def _heritage_hhmm(text: str) -> str:
    match = re.match(r"\s*(\d{1,2}):(\d{2})\s*(AM|PM)", text or "", re.I)
    if not match:
        return ""
    hour = int(match.group(1)) % 12
    if match.group(3).upper() == "PM":
        hour += 12
    return f"{hour:02d}:{match.group(2)}"


def _heritage_range(slot: dict) -> tuple[str, str]:
    start = _heritage_hhmm(str(slot.get("Start") or ""))
    end = _heritage_hhmm(str(slot.get("End") or ""))
    if start and end:
        return start, end
    parts = re.split(r"\s+-\s+", str(slot.get("Desc") or ""))
    if len(parts) == 2:
        return _heritage_hhmm(parts[0]), _heritage_hhmm(parts[1])
    return "", ""


def _heritage_days(raw_days: list | None) -> list[dict]:
    grouped = []
    for day in raw_days or []:
        iso = str(day.get("IsoDate") or "")[:10]
        slots = []
        for bucket in day.get("Buckets") or []:
            for slot in bucket.get("Slots") or []:
                start, end = _heritage_range(slot)
                route = str(slot.get("RouteCode") or "")
                if iso and start and end and route:
                    slots.append({"id": route, "startTime": start, "endTime": end})
        if slots:
            grouped.append({"date": iso, "timeSlots": slots})
    return grouped


def _heritage_key(year, make, model, zipcode) -> str:
    mk = re.sub(r"[^a-z0-9]", "", str(make or "").lower())
    compact = re.sub(r"[^a-z0-9]", "", str(model or "").lower())
    if mk == "ford" and compact in {"3500", "f350", "f3500", "fseriesf350"}:
        compact = "f350"
    if mk == "lexus" and compact == "is300":
        compact = "is300"
    if mk == "toyota" and compact in {"tacoma", "tacomapickup"}:
        compact = "tacoma"
    if mk == "toyota" and compact in {"tundra", "tundrapickup"}:
        compact = "tundra"
    if mk == "toyota" and compact in {"t100", "t100pickup"}:
        compact = "t100"
    if mk == "mazda" and compact in {"3", "mazda3"}:
        compact = "3"
    if "crv" in compact:
        compact = "crv"
    if compact.startswith("camry"):
        compact = "camry"
    z = re.sub(r"\D", "", str(zipcode or ""))[:5]
    return f"{str(year).strip()}|{mk}|{compact}|{z}"


def _heritage_wanted(make: str, model: str) -> list[str]:
    compact = re.sub(r"[^a-z0-9]", "", (model or "").lower())
    mk = (make or "").lower()
    wanted: list[str] = []
    if mk == "ford" and compact in {"3500", "f350", "f3500", "fseriesf350"}:
        wanted = ["F SERIES F350", "F-350", "F350"]
    elif mk == "lexus" and compact == "is300":
        wanted = ["IS 300"]
    elif "crv" in compact:
        wanted = ["CR-V", "CRV"]
    elif compact.startswith("camry"):
        wanted = ["CAMRY"]
    elif mk == "toyota" and compact in {"tacoma", "tacomapickup"}:
        wanted = ["TACOMA PICKUP", "TACOMA"]
    elif mk == "toyota" and compact in {"tundra", "tundrapickup"}:
        wanted = ["TUNDRA PICKUP", "TUNDRA"]
    elif mk == "toyota" and compact in {"t100", "t100pickup"}:
        wanted = ["T100 PICKUP", "T100"]
    elif mk == "dodge" and "caravan" in compact:
        wanted = ["GRAND CARAVAN", "CARAVAN"]
    elif mk == "gmc" and compact in {"sierra", "sierra1500"}:
        # 2023 el catálogo parte Sierra 1500, 2500 y 3500. Sin número es la 1500.
        wanted = ["SIERRA 1500", "SIERRA"]
    elif mk == "mazda" and compact in {"3", "mazda3"}:
        wanted = ["3", "MAZDA3", "MAZDA 3"]
    elif "mercedes" in mk and compact in {"e350", "e300", "e320", "eclass"}:
        wanted = ["E-CLASS", "E CLASS", "E350"]
    elif "mercedes" in mk and re.fullmatch(r"[a-z]{1,3}\d{3}", compact):
        clase = re.sub(r"\d", "", compact).upper()
        wanted = [compact.upper(), f"{clase}-CLASS", f"{clase} CLASS"]
    elif mk == "bmw" and compact in {
        "328i", "320i", "325i", "330i", "335i", "328", "320", "325", "330", "335",
    }:
        # 2014 BMW lists 328, 320, 335 — not 328I and not 3 SERIES.
        base = compact[:-1] if compact.endswith("i") else compact
        wanted = [base, f"{base}I"]
    wanted.extend(_model_alts(model))
    return wanted


def _heritage_pick_model(make: str, model: str, model_list: list) -> str:
    by_compact = {
        re.sub(r"[^a-z0-9]", "", str(item).lower()): item
        for item in model_list or []
    }
    for item in _heritage_wanted(make, model):
        found = by_compact.get(re.sub(r"[^a-z0-9]", "", item.lower()))
        if found:
            return str(found)
    # Sin empate exacto: el catalogo a veces trae el modelo base ("IS") y el
    # cliente escribe el trim ("IS 350"), o al reves ("SILVERADO 1500").
    wanted = re.sub(r"[^a-z0-9]", "", (model or "").lower())
    base = wanted
    while len(base) > 2 and base[-1].isdigit():
        base = base[:-1]
    if base and base in by_compact:
        return str(by_compact[base])
    for compact, item in by_compact.items():
        if len(compact) >= 2 and len(wanted) >= 2 and (
            compact.startswith(wanted) or wanted.startswith(compact)
        ):
            return str(item)
    return ""


def _heritage_catalog(session, referer: str, year, make: str) -> tuple[str, list]:
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "X-Requested-With": "XMLHttpRequest",
        "Origin": HERITAGE,
        "Referer": referer,
    }
    makes = session.post(
        f"{_HERITAGE_WS}/GetMakes",
        json={"vehicleYear": str(year)},
        headers=headers,
        timeout=30,
    )
    make_list = []
    try:
        make_list = (makes.json() or {}).get("d") or []
    except Exception:
        make_list = []
    chosen = next((item for item in make_list if str(item).lower() == make.lower()), (make or "").upper())
    models = session.post(
        f"{_HERITAGE_WS}/GetModels",
        json={"vehicleYear": str(year), "vehicleMake": chosen},
        headers=headers,
        timeout=30,
    )
    model_list = []
    try:
        model_list = (models.json() or {}).get("d") or []
    except Exception:
        model_list = []
    return str(chosen), list(model_list)


def _heritage_styles(session, referer: str, year, make: str, model: str) -> list[str]:
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "X-Requested-With": "XMLHttpRequest",
        "Origin": HERITAGE,
        "Referer": referer,
    }
    response = session.post(
        f"{_HERITAGE_WS}/GetBodyStyles",
        json={"vehicleYear": str(year), "vehicleMake": make, "vehicleModel": model},
        headers=headers,
        timeout=30,
    )
    try:
        return [str(item) for item in ((response.json() or {}).get("d") or [])]
    except Exception:
        return []


def _heritage_zip_session(zipcode: str):
    if _CurlSession is None:
        return None, None
    session = _chrome()
    start = HERITAGE + "/FixMyGlass/ServiceDetails.aspx"
    html = session.get(start, timeout=30).text
    fields = _heritage_fields(html)
    fields["ServiceZip"] = zipcode
    response = session.post(
        start,
        data=fields,
        timeout=45,
        headers={"Referer": start, "Origin": HERITAGE},
    )
    return session, response


def _heritage_zip(z: str) -> dict | None:
    """ZIP en el formulario viejo. invalidZip cuando el código no existe."""
    session = None
    try:
        session, response = _heritage_zip_session(z)
        if response is None:
            return None
        text = response.text or ""
        if "vehicledamage" in (response.url or "").lower():
            return {
                "zipCode": z,
                "isServiceable": True,
                "city": "",
                "state": "",
                "providerNumber": "",
                "heritage": True,
            }
        if "Invalid Zip" in text or '"IsZipError":true' in text:
            return {
                "zipCode": z,
                "isServiceable": False,
                "invalidZip": True,
                "heritage": True,
            }
        return None
    except Exception:
        log.exception("heritage zip %s", z)
        return None
    finally:
        if session is not None:
            session.close()


def _heritage_vehicle_body(year, make, model, style) -> dict:
    return {
        "NavigateDirection": 0,
        "SelectedYear": str(year),
        "SelectedMake": make,
        "SelectedModel": model,
        "SelectedBodyStyle": style,
        "AttemptedVinDecodes": [],
        "Vin": "",
        "TempVin": "",
        "CarID": "",
        "LicensePlate": None,
        "LicenseState": None,
        "DeviceScreenWidth": 1280,
        "DeviceScreenHeight": 720,
    }


def _heritage_damage_body(year, make, model, style, glass: str = "windshield") -> dict:
    kind = str(glass or "")
    back = kind == "back"
    driver = kind == "driver"
    wind = not back and not driver
    return {
        "NavigateDirection": 0,
        "Vin": "",
        "SelectedYear": str(year),
        "SelectedMake": make,
        "SelectedModel": model,
        "SelectedBodyStyle": style,
        "RepairReplaceSelection": "replace",
        "NumberOfChips": None,
        "SelectedWindshieldCategory": wind,
        "SelectedWindshieldSinglePiece": wind,
        "SelectedWindshieldLeftPiece": False,
        "SelectedWindshieldRightPiece": False,
        "SelectedBackGlassCategory": back,
        "SelectedBackWindshield": back,
        "SelectedBackWindshieldWithSlider": False,
        "SelectedDriverSideGlassCategory": driver,
        "SelectedDriverFrontDoor": driver,
        "SelectedDriverQuarter": False,
        "SelectedDriverRearDoor": False,
        "SelectedDriverSlidingDoor": False,
        "SelectedDriverVent": False,
        "SelectedPassengerSideGlassCategory": False,
        "SelectedPassengerFrontDoor": False,
        "SelectedPassengerQuarter": False,
        "SelectedPassengerRearDoor": False,
        "SelectedPassengerSlidingDoor": False,
        "SelectedPassengerVent": False,
        "DeviceScreenWidth": 1280,
        "DeviceScreenHeight": 720,
    }


def _heritage_first_no(html: str, session=None) -> tuple[list[str], list[dict]]:
    data = _heritage_viewmodel(html, "ProblemQuestions")
    if session is not None and menciona_camara(data):
        session.pide_camara = True
    groups = data.get("Questions") or []
    if not groups or not groups[0]:
        return [], []
    group = groups[0]
    picked = next(
        (item for item in group if str(item.get("Answer") or "").upper() in {"N", "NO"}),
        None,
    )
    if not picked or not picked.get("AnswerId"):
        return [], []
    question = str(group[0].get("Question") or "")
    return [str(picked["AnswerId"])], [{"Question": question, "Answer": "N"}]


def _heritage_part_group(html: str) -> str:
    """El parabrisas vive en Windshield. La puerta del chófer, en su propio grupo."""
    parts = (_heritage_viewmodel(html, "VehicleParts").get("Parts") or {})
    if not isinstance(parts, dict) or not parts:
        return "Windshield"
    if parts.get("Windshield"):
        return "Windshield"
    for key, node in parts.items():
        if node:
            return str(key)
    return "Windshield"


def _heritage_part_numbers(html: str) -> list[tuple[str, str]]:
    data = _heritage_viewmodel(html, "VehicleParts")
    found: list[tuple[str, str]] = []
    node = (data.get("Parts") or {}).get(_heritage_part_group(html)) or {}
    if not isinstance(node, dict):
        return found
    for _color, items in node.items():
        for item in items or []:
            number = str((item or {}).get("Number") or "")
            desc = str((item or {}).get("Description") or "")
            if number:
                found.append((number, desc))
    return found


def _heritage_pick_part(numbers: list[tuple[str, str]]) -> str:
    after = [item for item in numbers if "OEM" not in item[1].upper()]
    pool = after or numbers
    return pool[0][0] if pool else ""


def _heritage_open(zipcode: str, year, make: str, model: str, style: str, glass: str = "windshield"):
    """Llega hasta la pregunta de vidrio, las piezas o la cotización."""
    session, response = _heritage_zip_session(zipcode)
    if response is None:
        return None, None, "zip"
    text = response.text or ""
    if "vehicledamage" not in (response.url or "").lower():
        session.close()
        if "Invalid Zip" in text or '"IsZipError":true' in text:
            return None, None, "invalid"
        return None, None, "zip"
    fields_model = _heritage_vehicle_body(year, make, model, style)
    response = _heritage_post(
        session,
        response,
        {
            "hidViewModel": json.dumps(fields_model),
            "lookup-form": "1",
            "vehYear": str(year),
            "vehMake": make,
            "vehModel": model,
            "vehStyle": style,
        },
    )
    if "DamageSelection" not in (response.url or "") and "damage" not in _heritage_page(response.text or "", response.url).lower():
        page = _heritage_page(response.text or "", response.url)
        if page not in {"DamageSelection", "ProblemQuestions", "QuoteDetails", "VehicleParts"}:
            session.close()
            return None, None, "vehicle"
    response = _heritage_post(
        session,
        response,
        {
            "hidViewModel": json.dumps(_heritage_damage_body(year, make, model, style, glass)),
            "repair-replace": "replace",
        },
    )
    for _step in range(5):
        page = _heritage_page(response.text or "", response.url)
        if "Bailout" in (response.url or ""):
            if _heritage_block_kind(response.text or "", response.url) == "ip":
                _mark_heritage_blocked()
            session.close()
            return None, None, "parts"
        if page in {"QuoteDetails", "VehicleParts"}:
            return session, response, ""
        if page == "DamageTypeSelection":
            data = _heritage_viewmodel(response.text or "", "DamageTypeSelection")
            data["NavigateDirection"] = 0
            if str(glass) == "driver":
                data["SelectedDriverSideGlassCategory"] = True
                data["SelectedDriverFrontDoor"] = True
                for flag in (
                    "SelectedWindshieldCategory",
                    "SelectedWindshieldSinglePiece",
                    "SelectedWindshieldLeftPiece",
                    "SelectedWindshieldRightPiece",
                    "SelectedBackGlassCategory",
                    "SelectedBackWindshield",
                ):
                    data[flag] = False
            response = _heritage_post(
                session,
                response,
                {"hidViewModel": json.dumps(data)},
            )
            continue
        if "Problem" in page or "Question" in page:
            ids, qa = _heritage_first_no(response.text or "", session)
            if not ids:
                session.close()
                return None, None, "questions"
            response = _heritage_post(
                session,
                response,
                {
                    "hidViewModel": json.dumps({
                        "NavigateDirection": 0,
                        "FinalAnswerIds": ids,
                        "HasAnsweredPartQuestions": True,
                        "Vin": "",
                    }),
                    "finalQandA": json.dumps(qa),
                },
            )
            continue
        session.close()
        return None, None, "vehicle"
    session.close()
    return None, None, "vehicle"


def _heritage_answer_questions(session, response):
    """Contesta No y avanza. Si no hay pregunta, no se mueve."""
    page = _heritage_page(response.text or "", response.url)
    if "Problem" not in page and "Question" not in page:
        return response, False
    ids, qa = _heritage_first_no(response.text or "", session)
    if not ids:
        return response, False
    response = _heritage_post(
        session,
        response,
        {
            "hidViewModel": json.dumps({
                "NavigateDirection": 0,
                "FinalAnswerIds": ids,
                "HasAnsweredPartQuestions": True,
                "Vin": "",
            }),
            "finalQandA": json.dumps(qa),
        },
    )
    return response, True


def _heritage_continue_schedule(session, response):
    return _heritage_post(
        session,
        response,
        {
            "hidViewModel": json.dumps({"NavigateDirection": 0}),
            "payMethod": "CASH",
            "switchToCash": "false",
            "oemSelected": "false",
            "payTypeSelected": "CASH",
            "isConceptNavigateDirectionForward": "true",
            "selectedBundle": "",
            "lookup-form": "0",
            "scheduleService": "Continue",
        },
    )


def _heritage_to_schedule(session, response):
    """No suelta la sesión en una pantalla de por medio. Llega a ScheduleDetails o se queda."""
    for _step in range(6):
        page = _heritage_page(response.text or "", response.url)
        if page == "ScheduleDetails" or _heritage_viewmodel(response.text or "", "ScheduleDetails"):
            return response
        if "Problem" in page or "Question" in page:
            response, moved = _heritage_answer_questions(session, response)
            if not moved:
                return response
            continue
        if page == "QuoteDetails":
            response = _heritage_continue_schedule(session, response)
            continue
        return response
    return response


def _heritage_post_part(session, parts_page, part: str):
    """Elige un número de vidrio en la pantalla de piezas."""
    vm = _heritage_viewmodel(parts_page.text or "", "VehicleParts")
    return _heritage_post(
        session,
        parts_page,
        {
            "hidViewModel": json.dumps({
                "NavigateDirection": 0,
                "Answers": [{"key": _heritage_part_group(parts_page.text or ""), "value": part}],
                "Vehicle": vm.get("Vehicle") or {},
                "HasManuallySelectedParts": True,
                "VIN": "",
            })
        },
    )


def _heritage_finish(session, response) -> dict:
    """De piezas o de la cotización, sigue hasta el horario. Cierra la sesión al salir."""
    part = ""
    try:
        parts_page = None
        pool: list[tuple[str, str]] = []
        tried: set[str] = set()
        ip_hits = 0
        for _step in range(10):
            html = response.text or ""
            page = _heritage_page(html, response.url)
            kind = _heritage_block_kind(html, response.url)
            if kind:
                if kind == "ip":
                    ip_hits += 1
                if ip_hits >= 2:
                    _mark_heritage_blocked()
                    log.info("heritage ip bloqueada")
                    return {"ok": False, "error": "heritage", "same": False}
                remaining = [item for item in pool if item[0] not in tried]
                nxt = _heritage_pick_part(remaining) if parts_page is not None else ""
                if not nxt:
                    if kind == "ip":
                        _mark_heritage_blocked()
                        log.info("heritage ip bloqueada")
                        return {"ok": False, "error": "heritage", "same": False}
                    return {"ok": False, "error": "parts", "same": False}
                tried.add(nxt)
                part = nxt
                response = _heritage_post_part(session, parts_page, nxt)
                continue
            ip_hits = 0
            if page == "QuoteDetails":
                break
            if "Problem" in page or "Question" in page:
                response, moved = _heritage_answer_questions(session, response)
                if not moved:
                    return {"ok": False, "error": "questions", "same": False}
                continue
            if page == "VehicleParts":
                parts_page = response
                pool = _heritage_part_numbers(html)
                nxt = _heritage_pick_part([item for item in pool if item[0] not in tried])
                if not nxt:
                    return {"ok": False, "error": "parts", "same": False}
                tried.add(nxt)
                part = nxt
                response = _heritage_post_part(session, parts_page, nxt)
                continue
            return {"ok": False, "error": "parts", "same": False}
        else:
            return {"ok": False, "error": "parts", "same": False}
        quote = _heritage_viewmodel(response.text or "", "QuoteDetails")
        elegida = [desc for numero, desc in pool if numero == part]
        # Sin la cotización leída no se afirma que no calibra.
        calibracion = (not quote or bool(getattr(session, "pide_camara", False))
                       or menciona_camara(quote) or menciona_camara(elegida))
        try:
            price = float(quote.get("Price") or 0)
        except (TypeError, ValueError):
            price = 0
        page = _heritage_page(response.text or "", response.url)
        if page != "QuoteDetails" or price <= 0:
            return {"ok": False, "error": "parts", "same": False}
        response = _heritage_to_schedule(session, response)
        sched = _heritage_viewmodel(response.text or "", "ScheduleDetails")
        page = _heritage_page(response.text or "", response.url)
        if page != "ScheduleDetails" and not sched:
            log.info("heritage sin horario page=%s", page)
            return {"ok": False, "error": "schedule", "same": False, "price": price, "part": part}
        mobile = _heritage_days(sched.get("MobileDays"))
        shop = _heritage_days(sched.get("ShopDays"))
        return {
            "ok": True,
            "error": "",
            "same": True,
            "price": price,
            "part": part,
            "calibracion": calibracion or bool(getattr(session, "pide_camara", False)),
            "mobile_days": mobile,
            "shop_days": shop,
        }
    finally:
        session.close()


def _heritage_fetch(year, make: str, model: str, zipcode: str, glass: str = "windshield") -> dict:
    if _heritage_paused():
        return {"ok": False, "error": "heritage", "same": False}
    session, response = _heritage_zip_session(zipcode)
    if response is None:
        return {"ok": False, "error": "heritage", "same": False}
    text = response.text or ""
    if "vehicledamage" not in (response.url or "").lower():
        session.close()
        if "Invalid Zip" in text or '"IsZipError":true' in text:
            return {"ok": False, "error": "zip", "invalidZip": True, "same": False}
        return {"ok": False, "error": "zip", "same": False}
    catalog_make, model_list = _heritage_catalog(session, response.url, year, make)
    chosen = _heritage_pick_model(make, model, model_list)
    styles = _heritage_styles(session, response.url, year, catalog_make, chosen) if chosen else []
    session.close()
    if not chosen or not styles:
        return {"ok": False, "error": "vehicle", "same": False, "model": chosen}
    if len(styles) > 4:
        return {"ok": False, "error": "styles", "same": False, "model": chosen, "styles": styles}
    if len(styles) > 1:
        sets = []
        opened: list[str] = []
        for style in styles:
            probe, page, err = _heritage_open(zipcode, year, catalog_make, chosen, style, glass)
            if probe is None:
                log.info("heritage style %s %s", style, err or "vehicle")
                continue
            numbers = [number for number, _desc in _heritage_part_numbers(page.text or "")]
            if not numbers and _heritage_page(page.text or "", page.url) == "QuoteDetails":
                numbers = ["__direct_quote__"]
            probe.close()
            if not numbers:
                log.info("heritage style %s parts", style)
                continue
            sets.append(frozenset(numbers))
            opened.append(style)
        if not opened:
            return {"ok": False, "error": "parts", "same": False, "model": chosen}
        styles = opened
        same_parts = len(set(sets)) == 1
        direct_only = (
            same_parts
            and len(styles) > 1
            and all(item == frozenset({"__direct_quote__"}) for item in sets)
        )
        if not same_parts or direct_only:
            quotes = []
            for style in styles:
                probe, page, err = _heritage_open(zipcode, year, catalog_make, chosen, style, glass)
                if probe is None:
                    log.info("heritage style %s %s", style, err or "vehicle")
                    continue
                done = _heritage_finish(probe, page)
                if not done.get("ok"):
                    continue
                done["style"] = style
                quotes.append(done)
            if not quotes:
                return {
                    "ok": False,
                    "error": "styles",
                    "same": False,
                    "model": chosen,
                    "make": catalog_make,
                    "styles": styles,
                }
            raw_prices = set()
            for item in quotes:
                try:
                    raw_prices.add(round(float(item.get("price") or 0), 2))
                except (TypeError, ValueError):
                    raw_prices.add(0)
            if direct_only and len(raw_prices) == 1:
                one = quotes[0]
                one["ok"] = True
                one["same"] = True
                one["model"] = chosen
                one["make"] = catalog_make
                one["styles"] = styles
                return one
            return {
                "ok": False,
                "error": "styles",
                "same": False,
                "model": chosen,
                "make": catalog_make,
                "styles": styles,
                "quotes": quotes,
            }
    style = styles[0]
    session, response, err = _heritage_open(zipcode, year, catalog_make, chosen, style, glass)
    if session is None:
        return {"ok": False, "error": err or "vehicle", "same": False, "model": chosen, "style": style}
    result = _heritage_finish(session, response)
    result["model"] = chosen
    result["make"] = catalog_make
    result["style"] = style
    result["styles"] = styles
    if result.get("ok"):
        result["same"] = True
    log.info(
        "heritage %s %s %s zip=%s price=%s calibra=%s mobile=%s shop=%s",
        year,
        catalog_make,
        chosen,
        zipcode,
        result.get("price"),
        result.get("calibracion"),
        sum(len(day.get("timeSlots") or []) for day in result.get("mobile_days") or []),
        sum(len(day.get("timeSlots") or []) for day in result.get("shop_days") or []),
    )
    return result


def heritage_priced_offers(year, make: str, model: str, zipcode: str, glass: str = "windshield") -> list[dict]:
    """Consulta en vivo. Una fila si el vidrio es el mismo. Una por versión si el precio cambia."""
    offer = heritage_offer(year, make, model, zipcode, glass)
    rows = []
    if offer.get("ok"):
        rows = [offer]
    elif offer.get("error") == "styles":
        rows = list(offer.get("quotes") or [])
    out = []
    for item in rows:
        try:
            raw = float(item.get("price") or 0)
        except (TypeError, ValueError):
            continue
        # Sin el dato de la consulta, o si no es el parabrisas, se toma como que sí calibra.
        shown = _customer_price(raw, year, make, model, glass != "windshield" or item.get("calibracion", True))
        if shown <= 0:
            continue
        out.append(
            {
                "style": str(item.get("style") or ""),
                "price": shown,
                "calibracion": item.get("calibracion", True),
                "mobile": flatten_slots(item.get("mobile_days") or []),
                "shop": flatten_slots(item.get("shop_days") or []),
            }
        )
    return out


def heritage_offer(year, make: str, model: str, zipcode: str, glass: str = "windshield") -> dict:
    """Precio y horarios del formulario viejo. Cache corta para no cotizar dos veces."""
    z = re.sub(r"\D", "", str(zipcode or ""))[:5]
    glass = str(glass or "")
    if glass not in {"back", "driver"}:
        glass = "windshield"
    if len(z) != 5 or not str(year or "").strip() or not (make or "").strip() or not (model or "").strip():
        return {"ok": False, "error": "vehicle", "same": False}
    extra = "|back" if glass == "back" else "|driver" if glass == "driver" else ""
    key = _heritage_key(year, make, model, z) + extra
    now = time.time()
    with _offer_lock:
        hit = _offer_cache.get(key)
        if hit and now - hit[0] < _OFFER_TTL:
            return hit[1]
    def _run() -> dict:
        try:
            return _heritage_fetch(year, make, model, z, glass)
        except Exception:
            log.exception("heritage %s %s %s %s", year, make, model, z)
            return {"ok": False, "error": "heritage", "same": False}

    result = _run()
    # Una pantalla a medias no se guarda. Se recorre otra vez hasta precio y horario.
    # Si FixMyGlass bloqueó la IP, el segundo intento espera en vez de golpear otra vez.
    if _heritage_paused():
        return result
    if not result.get("ok") and result.get("error") in {"heritage", "parts", "schedule", "questions"}:
        log.info("heritage reintenta %s %s %s %s %s", year, make, model, z, result.get("error"))
        result = _run()
    finished = result.get("ok") or result.get("error") in {"zip", "vehicle"}
    if result.get("error") == "styles" and result.get("quotes"):
        finished = True
    if finished:
        with _offer_lock:
            _offer_cache[key] = (time.time(), result)
    elif not result.get("ok"):
        log.info("heritage incompleto %s %s %s %s %s", year, make, model, z, result.get("error"))
    return result


def _heritage_quote_result(year, make, model, zipcode: str, mode: str, empty: dict) -> dict:
    offer = heritage_offer(year, make, model, zipcode)
    if not offer.get("ok"):
        failed = dict(empty)
        failed["error"] = offer.get("error") or "parts"
        return failed
    try:
        raw = float(offer.get("price") or 0)
    except (TypeError, ValueError):
        raw = 0
    shown = _customer_price(raw, year, make, model, offer.get("calibracion", True))
    if shown <= 0:
        failed = dict(empty)
        failed["error"] = "parts"
        return failed
    mobile_days = offer.get("mobile_days") or []
    return {
        "ok": True,
        "error": "",
        "zip": zipcode,
        "city": "",
        "state": "",
        "appointment": mode,
        "mobileAvailable": bool(mobile_days) if mode == "Mobile" else True,
        "oem": False,
        "vehicle": {
            "carId": "",
            "year": str(year),
            "make": offer.get("make") or make,
            "model": offer.get("model") or model,
            "style": offer.get("style") or "",
        },
        "part": {
            "partNumber": offer.get("part") or "",
            "basePartNumber": "",
            "safelitePartNumber": "",
            "description": "Windshield",
            "requiresRecalibration": False,
        },
        "safeliteTotal": raw,
        "subtotal": raw,
        "tax": 0,
        "total": shown,
        "lines": [],
        "referral": "",
    }


def safelite_quote(
    year: str | int,
    make: str,
    model: str,
    zipcode: str,
    appointment: str = "Mobile",
    oem: bool = False,
    recal: bool = False,
) -> dict:
    """
    Precio final de reemplazo de parabrisas, con fees e impuesto.

    appointment: "Mobile" o "Inshop". oem=True pide el vidrio OEM.
    Abre una sesion de cotizacion (save-session) y no llama a submit-order.
    """
    zipcode = re.sub(r"\D", "", str(zipcode or ""))[:5]
    mode = "Inshop" if str(appointment or "").lower() in ("shop", "inshop") else "Mobile"
    empty = {
        "ok": False,
        "error": "",
        "zip": zipcode,
        "appointment": mode,
        "subtotal": 0,
        "tax": 0,
        "total": 0,
        "lines": [],
    }
    if len(zipcode) != 5:
        empty["error"] = "zip"
        return empty
    zip_info = safelite_zip(zipcode)
    if not zip_info or zip_info.get("invalidZip"):
        empty["error"] = "zip"
        return empty
    if zip_info.get("heritage") or _digital_blocked():
        return _heritage_quote_result(year, make, model, zipcode, mode, empty)
    vehicle = safelite_vehicle(year, make, model)
    if not vehicle or not vehicle.get("carId"):
        alt = _heritage_quote_result(year, make, model, zipcode, mode, empty)
        if alt.get("ok"):
            return alt
        empty["error"] = "vehicle"
        return empty
    parts, preferred = _windshield_parts(vehicle["carId"], zipcode)
    glass = _choose_windshield(parts, preferred, oem, recal=recal)
    if not glass or not glass.get("partNumber"):
        alt = _heritage_quote_result(year, make, model, zipcode, mode, empty)
        if alt.get("ok"):
            return alt
        empty["error"] = "parts"
        return empty

    session = _save_quote_session(zip_info, vehicle, glass, zipcode, mode)
    headers = _quote_headers(session)
    with _sx() as client:
        extras, mobile_ok = _extra_part_numbers(
            client, headers, glass, vehicle, zip_info, zipcode, session, mode
        )
        numbers = _part_numbers(glass)
        for extra in extras:
            number = str(extra.get("partNumber") or "").strip()
            if number and number not in numbers:
                numbers.append(number)
        taxed = _price_and_tax(
            client, headers, session, vehicle, zip_info, zipcode, numbers, mode
        )

    descriptions: dict[str, str] = {}

    def remember(node: dict) -> None:
        number = str(node.get("partNumber") or "")
        if number and number not in descriptions:
            descriptions[number] = str(node.get("description") or node.get("partType") or "")
        for child in node.get("childParts") or []:
            if isinstance(child, dict):
                remember(child)

    remember(glass)
    for extra in extras:
        remember(extra)

    lines = []
    subtotal_cents = 0
    total_cents = 0
    for item in taxed:
        sub_cents = _cents(item.get("sellingPrice")) + _cents(item.get("laborAmount")) + _cents(item.get("kitPrice"))
        tax_cents = _cents(item.get("salesTax"))
        subtotal_cents += sub_cents
        total_cents += sub_cents + tax_cents
        lines.append(
            {
                "partNumber": item.get("partNumber"),
                "description": descriptions.get(str(item.get("partNumber") or "")) or "",
                "sellingPrice": _dollars(_cents(item.get("sellingPrice"))),
                "laborAmount": _dollars(_cents(item.get("laborAmount"))),
                "kitPrice": _dollars(_cents(item.get("kitPrice"))),
                "salesTax": _dollars(tax_cents),
                "amount": _dollars(sub_cents + tax_cents),
            }
        )
    return {
        "ok": True,
        "error": "",
        "zip": zipcode,
        "city": zip_info.get("city") or "",
        "state": zip_info.get("state") or "",
        "appointment": mode,
        "mobileAvailable": mobile_ok if mode == "Mobile" else True,
        "oem": _is_oem_part(glass),
        "vehicle": {
            "carId": vehicle.get("carId"),
            "year": vehicle.get("year"),
            "make": vehicle.get("make"),
            "model": vehicle.get("_model") or vehicle.get("model"),
            "style": vehicle.get("_style") or vehicle.get("style"),
        },
        "part": {
            "partNumber": glass.get("partNumber"),
            "basePartNumber": glass.get("basePartNumber"),
            "safelitePartNumber": glass.get("safelitePartNumber"),
            "description": glass.get("description"),
            "requiresRecalibration": bool(glass.get("requiresRecalibration")),
        },
        "safeliteTotal": _dollars(total_cents),
        "subtotal": _dollars(subtotal_cents),
        "tax": _dollars(total_cents - subtotal_cents),
        "total": _customer_price(
            _dollars(total_cents), year, make, model, bool(glass.get("requiresRecalibration")),
        ),
        "lines": lines,
        "referral": str(session.get("referralNumber") or ""),
    }


# ---------------------------------------------------------------------------
# CLI de prueba
# ---------------------------------------------------------------------------
def _cli() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    args = sys.argv[1:]
    if not args or args[0] in ("-h", "--help", "help"):
        print(__doc__)
        return 0
    cmd = args[0].lower()

    if cmd == "zip" and len(args) >= 2:
        data = safelite_zip(args[1])
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return 0 if data else 1

    if cmd == "vehicle" and len(args) >= 4:
        data = safelite_vehicle(args[1], args[2], " ".join(args[3:]))
        if not data:
            print("vehicle fail")
            return 1
        print(
            json.dumps(
                {
                    "carId": data.get("carId"),
                    "year": data.get("year"),
                    "make": data.get("make"),
                    "model": data.get("_model") or data.get("model"),
                    "style": data.get("_style") or data.get("style"),
                },
                indent=2,
            )
        )
        return 0

    if cmd in ("slots", "mobile", "shop") and len(args) >= 5:
        year, make = args[1], args[2]
        # ultimo arg = zip; el resto = model
        zipc = args[-1]
        model = " ".join(args[3:-1])
        if cmd == "shop":
            opts = safelite_shop_slots(
                zipcode=zipc, year=year, make=make, model=model, days=14
            )
            print(f"shop options: {len(opts)}")
            for o in opts[:15]:
                print(f"  {o.get('label')}  id={o.get('id')}")
            return 0 if opts else 1
        res = fetch_availability(year, make, model, zipc)
        print(
            json.dumps(
                {
                    "ok": res["ok"],
                    "error": res["error"],
                    "city": (res.get("zip_info") or {}).get("city"),
                    "state": (res.get("zip_info") or {}).get("state"),
                    "carId": (res.get("vehicle") or {}).get("carId"),
                    "parts": [p.get("partNumber") for p in res.get("parts") or []],
                    "n_options": len(res.get("options") or []),
                    "options": [
                        {"date": o["date"], "start": o["startTime"], "end": o["endTime"], "id": o["id"]}
                        for o in (res.get("options") or [])[:12]
                    ],
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0 if res["ok"] else 1

    if cmd == "price" and len(args) >= 5:
        flags: list[str] = []
        while args[-1].lower() in ("mobile", "shop", "inshop", "oem"):
            flags.append(args.pop().lower())
        if len(args) < 5:
            print("Uso: python -m app.safelite price YEAR MAKE MODEL ZIP [mobile|shop] [oem]")
            return 2
        year, make = args[1], args[2]
        zipc = args[-1]
        model = " ".join(args[3:-1])
        quote = safelite_quote(
            year,
            make,
            model,
            zipc,
            appointment="Inshop" if ("shop" in flags or "inshop" in flags) else "Mobile",
            oem="oem" in flags,
        )
        print(json.dumps(quote, indent=2, ensure_ascii=False))
        return 0 if quote.get("ok") else 1

    print("Uso: python -m app.safelite zip|vehicle|slots|shop|price ...")
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(_cli())
