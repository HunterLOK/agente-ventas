#!/usr/bin/env python3
"""Cotiza una vez y manda el precio con los horarios.

No reinicia el bot. Si ese código ya tiene horarios, no consulta otra vez.

  docker compose exec bot python herramientas/enviar_horario.py "Nombre Apellido"
  docker compose exec bot python herramientas/enviar_horario.py --psid 0000000000000000
"""
from __future__ import annotations

import logging
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
logging.disable(logging.CRITICAL)

from app import legacy, oferta
from app.thread_store import PAGE_ID, _get
from app.zip_norm import resolve_zip
from app.zip_watch import (
    _back_glass,
    _history_has_schedule,
    _send_priced,
    _vehicle,
)

HOLD = "/app/data/safelite.hold"


def _fold(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def _leads_named(query: str) -> list[tuple]:
    needle = _fold(query)
    if not needle:
        return []
    con = sqlite3.connect(legacy.DB)
    try:
        rows = con.execute(
            "SELECT psid, name, year, make, model, zip FROM leads "
            "WHERE name IS NOT NULL AND trim(name) != ''"
        ).fetchall()
    finally:
        con.close()
    hits = []
    tokens = needle.split()
    for row in rows:
        name = _fold(row[1])
        if needle in name or all(tok in name for tok in tokens):
            hits.append(row)
    hits.sort(key=lambda row: (0 if _fold(row[1]) == needle else 1, row[1] or ""))
    exact = [row for row in hits if _fold(row[1]) == needle]
    return exact or hits


def _graph_named(query: str) -> str:
    needle = _fold(query)
    data = _get(
        "/me/conversations?fields=participants,"
        "messages.limit(8){message,from}&limit=20"
    )
    for conv in data.get("data") or []:
        for person in ((conv.get("participants") or {}).get("data")) or []:
            if str(person.get("id")) == str(PAGE_ID):
                continue
            if needle and needle in _fold(person.get("name") or ""):
                return str(person.get("id"))
    return ""


def _thread(psid: str) -> tuple[dict, list[dict]]:
    data = _get(
        f"/me/conversations?user_id={psid}&fields=participants,"
        "messages.limit(30){message,from,created_time}"
    )
    conv = (data.get("data") or [{}])[0]
    parts = ((conv.get("participants") or {}).get("data")) or []
    cust = next((p for p in parts if str(p.get("id")) != str(PAGE_ID)), {}) or {}
    messages = ((conv.get("messages") or {}).get("data")) or []
    return cust, messages


def _zip_from_thread(messages: list[dict]) -> str:
    newest = ""
    newest_at = None
    blob = []
    for msg in messages:
        if str((msg.get("from") or {}).get("id") or "") == str(PAGE_ID):
            continue
        text = (msg.get("message") or "").strip()
        if text:
            blob.append(text)
        z = (legacy._extract_zip(text) or "").strip()
        when = msg.get("created_time") or ""
        if re.fullmatch(r"\d{5}", z) and (newest_at is None or when >= newest_at):
            newest = z
            newest_at = when
    if newest:
        return newest
    found = resolve_zip("\n".join(blob)) or {}
    z = (found.get("zip") or "").strip()
    return z if re.fullmatch(r"\d{5}", z) else ""


def _soonest(text: str) -> str:
    match = re.search(r"lo más pronto es el ([^\n:]+)", text or "")
    return (match.group(1) if match else "").strip()


def _already(psid: str, zipcode: str) -> str:
    for item in reversed(legacy.history(psid)):
        if (item.get("role") or "") not in ("assistant", "agent"):
            continue
        text = item.get("content") or ""
        if zipcode in text and oferta.es_oferta(text):
            return text
    return ""


def send_to(psid: str) -> int:
    cust, messages = _thread(psid)
    name = (cust.get("name") or "").strip() or psid
    vehicle = _vehicle(psid, messages, PAGE_ID)
    customer = "\n".join(
        (msg.get("message") or "").strip()
        for msg in messages
        if str((msg.get("from") or {}).get("id") or "") != str(PAGE_ID)
        and (msg.get("message") or "").strip()
    )
    zipcode = _zip_from_thread(messages)
    year = str(vehicle.get("year") or "").strip()
    make = str(vehicle.get("make") or "").strip()
    model = str(vehicle.get("model") or "").strip()
    if not (year and make and model and zipcode):
        print(f"FALTA {name} {year or '-'} {make or '-'} {model or '-'} zip={zipcode or '-'}")
        return 1
    prior = _already(psid, zipcode)
    if prior or _history_has_schedule(psid, zipcode):
        print(f"YA {name} {year} {make} {model} {zipcode} {_soonest(prior)}")
        return 0
    try:
        if os.path.exists(HOLD):
            os.remove(HOLD)
    except OSError:
        pass
    back = _back_glass(customer)
    ok = _send_priced(
        psid,
        {"id": psid, "name": name},
        {"year": year, "make": make, "model": model},
        zipcode,
        back,
        datetime.now(timezone.utc),
    )
    sent = _already(psid, zipcode)
    if ok and sent:
        price = ""
        money = re.search(r"(\d{2,4})\$", sent)
        if money:
            price = money.group(1)
        print(f"SENT {name} {year} {make} {model} {zipcode} {price} {_soonest(sent)}")
        return 0
    lead = legacy.get_lead(psid) or {}
    print(f"NO {name} {year} {make} {model} {zipcode} {lead.get('slots_error') or 'sin consulta'}")
    return 1


def main(argv: list[str]) -> int:
    psid = ""
    name = ""
    args = argv[1:]
    if args[:1] == ["--psid"] and len(args) >= 2:
        psid = args[1].strip()
    else:
        name = " ".join(args).strip()
    if not psid and not name:
        print('Uso: enviar_horario.py "Nombre Apellido"')
        return 2
    if not psid:
        hits = _leads_named(name)
        if len(hits) > 1 and _fold(hits[0][1]) != _fold(name):
            for row in hits[:8]:
                print(f"VARIOS {row[0]} {row[1]} {row[2] or '-'} {row[3] or '-'} {row[4] or '-'} {row[5] or '-'}")
            return 2
        if len(hits) == 1 or (hits and _fold(hits[0][1]) == _fold(name)):
            psid = str(hits[0][0])
        else:
            psid = _graph_named(name)
    if not psid:
        print(f"NO_PERSONA {name}")
        return 1
    return send_to(psid)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
