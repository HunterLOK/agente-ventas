"""Panel del dueño: todos los chats con foto, nombre, etapa y botón de envío.

Corre dentro del mismo bot. La página es local y pide la clave de
data/panel_key.txt. Escanea los chats de la Página cada 3 minutos para
mantener la lista al día, y el botón manda el precio con los horarios
usando el mismo camino del bot (zip_watch._send_priced), sin duplicar
si ese chat ya recibió los horarios.
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
import urllib.request
from datetime import datetime, timezone

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from . import legacy, oferta
from .db import get_lead, upsert_lead
from .thread_store import PAGE_ID, _get, sync_threads
from .zip_norm import resolve_zip
from .zip_watch import _back_glass, _history_has_schedule, _send_priced, _vehicle

log = logging.getLogger("agente.panel")
router = APIRouter()

_KEY_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "panel_key.txt")
_pics: dict[str, tuple[bytes, str, float]] = {}
_order: dict[str, int] = {}
_order_at = 0.0
_started = False
_sending: set[str] = set()
_sending_lock = threading.Lock()


def _key() -> str:
    try:
        with open(_KEY_FILE, encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def _allowed(request: Request) -> bool:
    key = _key()
    if not key:
        return False
    return (request.query_params.get("key") or "") == key or (request.headers.get("x-panel-key") or "") == key


def start_panel_scan() -> None:
    global _started
    if _started:
        return
    _started = True

    def loop() -> None:
        while True:
            try:
                sync_threads(60)
            except Exception:
                log.exception("panel scan")
            time.sleep(180)

    threading.Thread(target=loop, daemon=True, name="panel-scan").start()
    log.info("panel scan iniciado")


def _pic_bytes(psid: str) -> tuple[bytes, str]:
    """La foto de perfil pasa por el panel: el enlace directo de Facebook
    no devolvía nada con este token, así que se baja aquí con el token
    de la Página y se sirve como imagen."""
    now = time.time()
    hit = _pics.get(psid)
    if hit and now - hit[2] < 3600:
        return hit[0], hit[1]
    token = (os.getenv("PAGE_ACCESS_TOKEN") or "").strip()
    data = b""
    ctype = "image/jpeg"
    if token:
        url = (
            f"https://graph.facebook.com/v21.0/{psid}/picture"
            f"?width=160&height=160&access_token={token}"
        )
        try:
            with urllib.request.urlopen(url, timeout=20) as resp:
                data = resp.read()
                ctype = resp.headers.get_content_type() or ctype
        except Exception:
            data = b""
    _pics[psid] = (data, ctype, now)
    return data, ctype


def _inbox_order() -> dict[str, int]:
    """El orden de la bandeja de Facebook: la conversación más reciente
    primero, igual que en Messenger. Se refresca cada minuto."""
    global _order, _order_at
    now = time.time()
    if _order and now - _order_at < 60:
        return _order
    order: dict[str, int] = {}
    try:
        data = _get("/me/conversations?fields=participants,updated_time&limit=80")
        convs = data.get("data") or []
        convs.sort(key=lambda c: c.get("updated_time") or "", reverse=True)
        for idx, conv in enumerate(convs):
            parts = ((conv.get("participants") or {}).get("data")) or []
            cust = next((p for p in parts if str(p.get("id")) != str(PAGE_ID)), None)
            if cust:
                order[str(cust.get("id"))] = idx
    except Exception:
        log.exception("panel orden")
    if order:
        _order = order
        _order_at = now
    return _order


def _sent_price(psid: str, lead: dict) -> tuple[bool, str]:
    for item in reversed(legacy.history(psid)):
        if (item.get("role") or "") not in ("assistant", "agent"):
            continue
        text = item.get("content") or ""
        if oferta.es_oferta(text):
            money = re.search(r"(\d{2,4})\$", text)
            return True, (money.group(1) if money else "")
    if legacy._hours_shown(lead):
        raw = str(lead.get("quoted_price") or "")
        money = re.search(r"(\d{2,4}(?:\.\d{1,2})?)", raw)
        return True, (money.group(1) if money else "")
    return False, ""


def _stage(lead: dict, sent: bool) -> tuple[str, str, bool]:
    if sent:
        return "Precio enviado", "Ya tiene precio y horarios", False
    vehicle = legacy._has_vehicle(lead)
    zipcode = legacy._lead_zip(lead)
    if vehicle and zipcode:
        return "Listo para enviar", "Tiene vehículo y código postal", True
    if zipcode and ((lead.get("make") or "").strip() or (lead.get("model") or "").strip()):
        return "Listo para enviar", "El modelo se confirma desde el chat al enviar", True
    if zipcode and (lead.get("year") or "").strip():
        return "Falta marca y modelo", "Solo dio el año y el código postal", False
    if vehicle:
        return "Falta código postal", "Ya dio el vehículo", False
    if zipcode:
        return "Falta vehículo", "Ya dio el código postal", False
    return "Sin datos", "Todavía no da vehículo ni código postal", False


def _chats() -> list[dict]:
    out: list[dict] = []
    with legacy.db() as c:
        rows = c.execute(
            "SELECT psid, name, year, make, model, zip, quoted_price, "
            "client_phone, phone, updated_at FROM leads "
            "ORDER BY updated_at DESC LIMIT 80"
        ).fetchall()
    for row in rows:
        lead = dict(row)
        psid = str(lead.get("psid") or "")
        if not psid or psid == "local_test":
            continue
        lead_full = get_lead(psid) or lead
        sent, sent_price = _sent_price(psid, lead_full)
        stage, detail, can_send = _stage(lead_full, sent)
        year = str(lead_full.get("year") or "").strip()
        make = str(lead_full.get("make") or "").strip()
        model = str(lead_full.get("model") or "").strip()
        zipcode = str(lead_full.get("zip") or "").strip()
        price = sent_price
        vehicle = " ".join(x for x in (year, make, model) if x).strip()
        out.append(
            {
                "psid": psid,
                "name": (lead_full.get("name") or "").strip() or "Sin nombre",
                "pic": f"/panel/pic/{psid}",
                "vehicle": vehicle,
                "zip": zipcode,
                "price": price,
                "stage": stage,
                "detail": detail,
                "can_send": can_send,
                "sent": sent,
                "phone": bool((lead_full.get("client_phone") or lead_full.get("phone") or "").strip()),
                "updated_at": str(lead_full.get("updated_at") or ""),
            }
        )
    order = _inbox_order()
    out.sort(key=lambda c: (0, order[c["psid"]]) if c["psid"] in order else (1, 0))
    return out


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


def _send_now(psid: str) -> dict:
    with _sending_lock:
        if psid in _sending:
            return {"ok": False, "msg": "Ya se está enviando a esta persona."}
        _sending.add(psid)
    try:
        cust, messages = _thread(psid)
        name = (cust.get("name") or "").strip()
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
        saved = get_lead(psid) or {}
        if not year:
            year = str(saved.get("year") or "").strip()
        if not make:
            make = str(saved.get("make") or "").strip()
        if not model:
            model = str(saved.get("model") or "").strip()
        if not zipcode:
            zipcode = str(saved.get("zip") or "").strip()
        vehicle["year"], vehicle["make"], vehicle["model"] = year, make, model
        if not (year and make and model and zipcode):
            missing = []
            keys = []
            if not year:
                missing.append("el año")
                keys.append("year")
            if not make:
                missing.append("la marca")
                keys.append("make")
            if not model:
                missing.append("el modelo")
                keys.append("model")
            if not zipcode:
                missing.append("el código postal")
                keys.append("zip")
            return {
                "ok": False,
                "msg": "Falta en el chat: " + ", ".join(missing) + ".",
                "missing": keys,
                "fields": {"year": year, "make": make, "model": model, "zip": zipcode},
            }
        if _history_has_schedule(psid, zipcode):
            return {"ok": False, "msg": "Ese chat ya recibió los horarios."}
        back = _back_glass(customer)
        ok = _send_priced(
            psid,
            {"id": psid, "name": name},
            {"year": year, "make": make, "model": model},
            zipcode,
            back,
            datetime.now(timezone.utc),
        )
        if ok:
            sent, price = _sent_price(psid, get_lead(psid) or {})
            msg = f"Enviado. Precio {price}$." if price else "Enviado."
            return {"ok": True, "msg": msg}
        return {"ok": False, "msg": "No salió el envío. Puede que no haya cupo o que Facebook no lo aceptó."}
    except Exception:
        log.exception("panel send %s", psid)
        return {"ok": False, "msg": "Hubo un error al enviar. Intenta de nuevo."}
    finally:
        with _sending_lock:
            _sending.discard(psid)


@router.get("/panel", response_class=HTMLResponse)
def panel_page(request: Request):
    if not _allowed(request):
        return HTMLResponse("Falta la clave del panel.", status_code=403)
    return HTMLResponse(_HTML)


@router.get("/panel/pic/{psid}")
def panel_pic(psid: str, request: Request):
    if not _allowed(request):
        return Response(status_code=403)
    data, ctype = _pic_bytes(psid)
    if not data:
        return Response(status_code=404)
    return Response(content=data, media_type=ctype, headers={"Cache-Control": "private, max-age=3600"})


@router.get("/panel/api/chats")
def panel_chats(request: Request):
    if not _allowed(request):
        return JSONResponse({"error": "clave"}, status_code=403)
    return {"chats": _chats(), "at": datetime.now(timezone.utc).isoformat()}


@router.post("/panel/api/send/{psid}")
def panel_send(psid: str, request: Request):
    if not _allowed(request):
        return JSONResponse({"error": "clave"}, status_code=403)
    return _send_now(psid)


@router.post("/panel/api/fix/{psid}")
async def panel_fix(psid: str, request: Request):
    if not _allowed(request):
        return JSONResponse({"error": "clave"}, status_code=403)
    try:
        data = await request.json()
    except Exception:
        data = {}
    updates: dict[str, str] = {}
    year = str(data.get("year") or "").strip()
    if year:
        if not re.fullmatch(r"\d{4}", year):
            return {"ok": False, "msg": "El año debe tener 4 números."}
        updates["year"] = year
    zipcode = str(data.get("zip") or "").strip()
    if zipcode:
        if not re.fullmatch(r"\d{5}", zipcode):
            return {"ok": False, "msg": "El código postal debe tener 5 números."}
        updates["zip"] = zipcode
    for key in ("make", "model"):
        value = str(data.get(key) or "").strip()[:40]
        if value:
            updates[key] = value
    if not updates:
        return {"ok": False, "msg": "No escribiste nada para guardar."}
    upsert_lead(psid, **updates)
    return {"ok": True, "msg": "Guardado. Ya puedes darle a Enviar precio y horarios."}


@router.post("/panel/api/scan")
def panel_scan(request: Request):
    if not _allowed(request):
        return JSONResponse({"error": "clave"}, status_code=403)

    def run() -> None:
        try:
            sync_threads(60)
        except Exception:
            log.exception("panel scan manual")

    threading.Thread(target=run, daemon=True).start()
    return {"ok": True, "msg": "Escaneando los chats..."}


_ANALYZE_STOP = {
    "hola", "buenas", "buenos", "dias", "tardes", "noches", "gracias", "favor",
    "para", "pero", "como", "cuando", "donde", "quiero", "necesito", "tengo", "tiene",
    "esta", "este", "esto", "esos", "esas", "del", "los", "las", "una", "uno", "unos",
    "unas", "con", "sin", "porque", "tambien", "puede", "puedo", "hacen", "hace",
    "hacer", "cambiar", "cambio", "reemplazo", "parabrisas", "vidrio", "cristal",
    "precio", "cuanto", "cuesta", "cuestan", "sale", "salen", "costo", "cotizacion",
    "horario", "horarios", "cita", "citas", "direccion", "calle", "numero", "telefono",
    "foto", "mandar", "manda", "mando", "enviar", "envia", "informacion", "datos",
    "servicio", "taller", "casa", "lugar", "trabajo", "carro", "carros", "auto", "autos",
    "camioneta", "troca", "trocas", "pickup", "puerta", "puertas", "motor", "ano",
    "modelo", "marca", "saber", "quisiera", "gustaria", "ustedes", "usted", "tienen",
    "vienen", "venir", "pueden", "queda", "quedan", "cerca", "lejos", "codigo",
    "postal", "area", "ciudad", "estado", "nombre", "llamo", "senor", "amigo", "jefe",
    "okay", "vale", "bueno", "buena", "listo", "entonces", "luego", "despues", "antes",
    "hoy", "manana", "ayer", "semana", "lunes", "martes", "miercoles", "jueves",
    "viernes", "sabado", "domingo", "enero", "febrero", "marzo", "abril", "mayo",
    "junio", "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre",
}


def _analyze_models() -> dict:
    import difflib
    import json as _json
    from collections import Counter

    known = set()
    for table in (legacy._MODEL_FIX, legacy._MAKE_CANON):
        for k in table:
            known.add(re.sub(r"[^a-z0-9]", "", str(k)))
    for k in legacy._MAKE_ALIASES:
        known.add(re.sub(r"[^a-z0-9]", "", str(k)))
    model_keys = {}
    for k, v in legacy._MODEL_FIX.items():
        ck = re.sub(r"[^a-z0-9]", "", str(k))
        if ck and not ck.isdigit():
            model_keys[ck] = v
    stats = Counter()
    makes = Counter()
    models = Counter()
    unknown = Counter()
    near = Counter()
    with legacy.db() as c:
        rows = c.execute("SELECT psid, history FROM leads").fetchall()
    for row in rows:
        psid = str(row[0] or "")
        if not psid or psid == "local_test":
            continue
        stats["chats_total"] += 1
        try:
            hist = _json.loads(row[1] or "[]")
        except Exception:
            hist = []
        texts = [
            (h.get("content") or "").strip()
            for h in hist
            if isinstance(h, dict) and h.get("role") == "user" and (h.get("content") or "").strip()
        ]
        if not texts:
            stats["sin_texto"] += 1
            continue
        blob = "\n".join(texts)
        found = legacy.extract_vehicle_from_text(blob) or {}
        if found.get("make"):
            makes[str(found["make"])] += 1
        if found.get("model"):
            models[str(found["model"])] += 1
        if found.get("year") and found.get("make") and found.get("model"):
            stats["vehiculo_completo"] += 1
            continue
        if found.get("year"):
            stats["solo_parcial"] += 1
        else:
            stats["sin_vehiculo"] += 1
        low = legacy._norm_es(blob)
        for tok in re.findall(r"[a-z][a-z0-9\-]{2,20}", low):
            compact = re.sub(r"[^a-z0-9]", "", tok)
            if len(compact) < 4 or compact.isdigit() or compact in known:
                continue
            if tok in _ANALYZE_STOP or compact in _ANALYZE_STOP:
                continue
            if tok in legacy._NOT_MODEL:
                continue
            unknown[compact] += 1
            close = difflib.get_close_matches(compact, list(model_keys), n=1, cutoff=0.72)
            if close:
                near[f"{compact} -> {model_keys[close[0]]}"] += 1
    result = {
        "stats": dict(stats),
        "makes_top": makes.most_common(30),
        "models_top": models.most_common(40),
        "unknown_top": unknown.most_common(60),
        "near_miss_top": near.most_common(60),
    }
    try:
        out_path = os.path.join(os.path.dirname(__file__), "..", "data", "analisis_modelos.json")
        with open(out_path, "w", encoding="utf-8") as fh:
            _json.dump(result, fh, ensure_ascii=False, indent=1)
    except Exception:
        log.exception("analisis: no se pudo guardar")
    return result


@router.post("/panel/api/analyze")
def panel_analyze(request: Request):
    if not _allowed(request):
        return JSONResponse({"error": "clave"}, status_code=403)

    def run() -> None:
        try:
            _analyze_models()
        except Exception:
            log.exception("panel analyze")

    threading.Thread(target=run, daemon=True).start()
    return {"ok": True, "msg": "Analizando los chats..."}


_HTML = """<!doctype html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Panel de chats - Parabrisas solution</title>
<style>
  body { font-family: -apple-system, system-ui, sans-serif; background:#0f141a; color:#e8eef4; margin:0; }
  header { position:sticky; top:0; background:#16202b; padding:12px 16px; display:flex; gap:10px; align-items:center; z-index:2; }
  header h1 { font-size:17px; margin:0; flex:1; }
  button { background:#1f8a4c; color:#fff; border:0; border-radius:8px; padding:9px 14px; font-size:14px; cursor:pointer; }
  button:disabled { background:#3a4652; color:#9fb0c0; cursor:default; }
  button.scan { background:#24507e; }
  .wrap { padding:12px; display:grid; gap:10px; }
  .card { background:#182430; border-radius:12px; padding:12px; display:flex; gap:12px; align-items:flex-start; }
  .card img { width:56px; height:56px; border-radius:50%; object-fit:cover; background:#2a3948; }
  .info { flex:1; min-width:0; }
  .name { font-weight:700; font-size:16px; }
  .sub { color:#a9bccd; font-size:13px; margin-top:2px; }
  .price { font-size:20px; font-weight:800; color:#57d977; }
  .badge { display:inline-block; font-size:12px; padding:2px 8px; border-radius:20px; background:#2b3d4f; color:#cfe0ef; margin-top:4px; }
  .badge.ready { background:#1f8a4c; color:#fff; }
  .badge.sent { background:#24507e; color:#fff; }
  .msg { font-size:13px; color:#ffd479; min-height:16px; }
  .fix { margin-top:8px; display:grid; gap:6px; }
  .fix label { font-size:12px; color:#a9bccd; display:grid; gap:2px; }
  .fix input { background:#0f141a; color:#e8eef4; border:1px solid #3a4652; border-radius:6px; padding:7px 9px; font-size:14px; }
  .fix input.miss { border-color:#d9534f; }
  button.save { background:#24507e; }
</style>
</head>
<body>
<header>
  <h1>Chats de Parabrisas solution</h1>
  <button class="scan" id="scanBtn">Escanear ahora</button>
</header>
<div class="wrap" id="list">Cargando...</div>
<script>
const KEY = new URLSearchParams(location.search).get('key') || '';
const list = document.getElementById('list');
let sending = false;
let editing = false;
function esc(s){ return (s||'').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }
async function load(){
  if (sending || editing) return;
  try {
    const r = await fetch('/panel/api/chats?key=' + encodeURIComponent(KEY));
    const data = await r.json();
    if (!data.chats) { list.textContent = 'No se pudo cargar.'; return; }
    if (!data.chats.length) { list.textContent = 'Sin chats todavía.'; return; }
    list.innerHTML = data.chats.map(c => `
      <div class="card">
        ${c.pic ? `<img src="${esc(c.pic)}?key=${encodeURIComponent(KEY)}" alt="">` : `<img alt="">`}
        <div class="info">
          <div class="name">${esc(c.name)}</div>
          <div class="sub">${esc(c.vehicle || 'Sin vehículo')} ${c.zip ? '· Código postal ' + esc(c.zip) : ''}</div>
          ${c.price ? `<div class="price">$${esc(c.price)}</div>` : ''}
          <span class="badge ${c.sent ? 'sent' : (c.can_send ? 'ready' : '')}">${esc(c.stage)}</span>
          <div class="sub">${esc(c.detail)}${c.phone ? ' · Ya dejó teléfono' : ''}</div>
          <div class="msg" id="msg-${c.psid}"></div>
          <div class="fix" id="fix-${c.psid}"></div>
        </div>
        <div>
          <button ${c.sent ? 'disabled' : ''} onclick="send(this,'${c.psid}')">Enviar precio y horarios</button>
        </div>
      </div>`).join('');
  } catch(e) { list.textContent = 'Error de conexión con el panel.'; }
}
async function send(btn, psid){
  sending = true;
  btn.disabled = true; btn.textContent = 'Enviando...';
  const msg = document.getElementById('msg-' + psid);
  try {
    const r = await fetch('/panel/api/send/' + psid + '?key=' + encodeURIComponent(KEY), {method:'POST'});
    const data = await r.json();
    if (msg) msg.textContent = data.msg || (data.ok ? 'Enviado.' : 'No salió.');
    if (!data.ok && data.missing) showFix(psid, data);
    btn.textContent = data.ok ? 'Enviado' : 'Enviar precio y horarios';
    if (data.ok) { sending = false; setTimeout(load, 1500); } else { btn.disabled = false; sending = false; }
  } catch(e) {
    if (msg) msg.textContent = 'Error de conexión.';
    btn.disabled = false; btn.textContent = 'Enviar precio y horarios';
    sending = false;
  }
}
function showFix(psid, data){
  editing = true;
  const box = document.getElementById('fix-' + psid);
  if (!box) return;
  const f = data.fields || {};
  const miss = data.missing || [];
  const field = (key, label, val, ph) => `
    <label>${label}${miss.includes(key) ? ' (falta)' : ''}
      <input id="fix-${key}-${psid}" class="${miss.includes(key) ? 'miss' : ''}" value="${esc(val || '')}" placeholder="${ph}">
    </label>`;
  box.innerHTML = field('year', 'Año', f.year, 'Ej: 2016')
    + field('make', 'Marca', f.make, 'Ej: Honda')
    + field('model', 'Modelo', f.model, 'Ej: Civic')
    + field('zip', 'Código postal', f.zip, 'Ej: 30301')
    + `<div><button class="save" onclick="saveFix(this,'${psid}')">Guardar</button></div>
       <div class="msg" id="fixmsg-${psid}"></div>`;
}
async function saveFix(btn, psid){
  const get = k => ((document.getElementById('fix-' + k + '-' + psid) || {}).value || '').trim();
  const body = {year: get('year'), make: get('make'), model: get('model'), zip: get('zip')};
  const fm = document.getElementById('fixmsg-' + psid);
  btn.disabled = true; btn.textContent = 'Guardando...';
  try {
    const r = await fetch('/panel/api/fix/' + psid + '?key=' + encodeURIComponent(KEY), {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)});
    const data = await r.json();
    if (fm) fm.textContent = data.msg || (data.ok ? 'Guardado.' : 'No se guardó.');
    if (data.ok) { editing = false; setTimeout(load, 800); }
    else { btn.disabled = false; btn.textContent = 'Guardar'; }
  } catch(e) {
    if (fm) fm.textContent = 'Error de conexión.';
    btn.disabled = false; btn.textContent = 'Guardar';
  }
}
document.getElementById('scanBtn').onclick = async () => {
  await fetch('/panel/api/scan?key=' + encodeURIComponent(KEY), {method:'POST'});
  setTimeout(load, 3000);
};
load();
setInterval(load, 20000);
</script>
</body>
</html>
"""
