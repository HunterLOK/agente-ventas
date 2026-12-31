"""Guarda cada chat de Messenger como una persona distinta.

El webhook sigue grabando lo que llega. Este módulo baja los hilos que ya
existen y deja año, marca, modelo, ZIP y teléfono en el lead de esa persona.
"""
from __future__ import annotations

import json
import logging
import os
import re
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from . import legacy
from .db import get_lead, upsert_lead
from .dbstore import HIST_LOCK, parse_utc
from .nlu import analyze_client_message

log = logging.getLogger("agente.threads")
PAGE_ID = os.getenv("PAGE_ID", "1242553488939622")
# Chats que atiende una persona. Vacío en esta copia: se agregan sus PSID.
KEEP_MUTED: set[str] = set()


def _get(url: str) -> dict:
    token = (os.getenv("PAGE_ACCESS_TOKEN") or "").strip()
    if url.startswith("/"):
        url = "https://graph.facebook.com/v21.0" + url
    elif not url.startswith("http"):
        url = "https://graph.facebook.com/v21.0/" + url
    parts = urllib.parse.urlsplit(url)
    query = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True) if k != "access_token"]
    query.append(("access_token", token))
    clean = urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(query), ""))
    with urllib.request.urlopen(clean, timeout=40) as resp:
        return json.loads(resp.read().decode())


def _apply_customer_text(psid: str, text: str) -> None:
    lead = get_lead(psid) or {}
    analysis = analyze_client_message(text, lead)
    updates: dict[str, str] = {}
    vehicle = analysis.get("vehicle") or {}
    if vehicle and not legacy._has_vehicle(lead):
        merged = legacy._complete_vehicle_fields(lead, vehicle)
        for key in ("year", "make", "model"):
            val = (merged.get(key) or "").strip()
            if val and not (lead.get(key) or "").strip():
                updates[key] = val
    z = (analysis.get("zip") or legacy._extract_zip(text) or "").strip()
    year = str(updates.get("year") or lead.get("year") or "")
    if (
        z
        and re.fullmatch(r"\d{5}", z)
        and re.search(rf"(?<!\d){re.escape(z)}(?!\d)", text)
        and not (year and z.startswith(year))
        and not legacy._lead_zip(lead)
    ):
        updates["zip"] = z
    phone = (analysis.get("phone") or "").strip()
    if phone and not legacy._looks_like_vin(text) and not (lead.get("client_phone") or lead.get("phone")):
        updates["phone"] = phone
        updates["client_phone"] = phone
    if updates:
        upsert_lead(psid, **updates)


def _merge_history(remote: list[dict], local: list[dict]) -> list[dict]:
    """Une el hilo de Facebook con lo guardado.

    Facebook no dice si una respuesta la escribió el bot o el dueño. Lo que
    el bot ya tenía como suyo ("assistant") sigue siendo suyo. Lo que entró
    mientras se bajaba el hilo, y Facebook aún no trae, no se pierde.
    """
    def norm(text: str) -> str:
        return re.sub(r"\s+", " ", (text or "").strip())

    # send_msg corta el texto en 1900 caracteres.
    mine = {norm((m.get("content") or "")[:1900]) for m in local if m.get("role") == "assistant"}
    out = []
    for m in remote:
        if m["role"] == "agent" and norm(m["content"]) in mine:
            m = {**m, "role": "assistant"}
        out.append(m)
    last = max((t for t in (parse_utc(m.get("at")) for m in remote) if t), default=None)
    said = " | ".join(norm(m["content"]) for m in remote if m["role"] == "user")
    page = {norm(m["content"]) for m in remote if m["role"] != "user"}
    for m in local:
        at = parse_utc(m.get("at"))
        text = norm(m.get("content") or "")
        if last is None or at is None or at <= last or not text:
            continue
        if m.get("role") == "user":
            if all(part in said for part in text.split(" | ")):
                continue
        elif norm(text[:1900]) in page:
            continue
        out.append(m)
    return out[-40:]


def sync_threads(max_people: int = 120) -> dict:
    """Baja los chats recientes y los guarda, uno por persona."""
    legacy.init_db()
    people = 0
    with_vehicle = 0
    url = "https://graph.facebook.com/v21.0/me/conversations?fields=id,updated_time&limit=25"
    seen_convs = 0
    while url and people < max_people and seen_convs < max_people:
        data = _get(url)
        for conv in data.get("data") or []:
            if people >= max_people:
                break
            seen_convs += 1
            cid = conv.get("id") or ""
            if not cid:
                continue
            try:
                packed = _get(f"{cid}?fields=participants")
                msgs = []
                msg_url = f"https://graph.facebook.com/v21.0/{cid}/messages?fields=message,from,created_time&limit=50"
                for _page in range(2):
                    if not msg_url:
                        break
                    chunk = _get(msg_url)
                    msgs.extend(chunk.get("data") or [])
                    msg_url = ((chunk.get("paging") or {}).get("next") or "")
            except Exception:
                log.exception("thread skip")
                continue
            parts = ((packed.get("participants") or {}).get("data")) or []
            customer = next((p for p in parts if str(p.get("id")) != str(PAGE_ID)), None)
            if not customer:
                continue
            psid = str(customer.get("id"))
            name = (customer.get("name") or "").strip()
            ordered = list(reversed(msgs))
            hist = []
            upsert_lead(psid, **({"name": name} if name else {}))
            for m in ordered:
                text = (m.get("message") or "").strip()
                if not text:
                    continue
                frm = str((m.get("from") or {}).get("id") or "")
                role = "user" if frm == psid else "agent"
                hist.append({"role": role, "content": text, "at": m.get("created_time") or ""})
                if role == "user":
                    _apply_customer_text(psid, text)
            if hist:
                with HIST_LOCK:
                    merged = _merge_history(hist, legacy.history(psid))
                    upsert_lead(psid, history=json.dumps(merged, ensure_ascii=False))
            lead = get_lead(psid) or {}
            if legacy._has_vehicle(lead):
                with_vehicle += 1
            people += 1
        url = ((data.get("paging") or {}).get("next") or "")
    return {"people": people, "with_vehicle": with_vehicle, "reopened": 0}


