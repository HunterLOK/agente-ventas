"""Paginas publicas que Meta exige para dejar la app en Live."""

from __future__ import annotations

import json
import re
from datetime import datetime
from html import escape
from urllib.parse import parse_qs

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse

from . import legacy

router = APIRouter()


@router.get("/")
def root():
    return {
        "status": "vivo",
        "webhook": "/webhook",
        "privacy": "/privacy",
        "terms": "/terms",
        "data_deletion": "/data-deletion",
        "citas": "data/citas.txt",
    }



@router.get("/privacy", response_class=HTMLResponse)
def privacy_page():
    """URL publica requerida por Meta para poner la app en Live."""
    negocio = legacy.get_setting("negocio", legacy.NEGOCIO)
    return HTMLResponse(
        f"""<!doctype html><html lang="es"><head><meta charset="utf-8">
<title>Politica de Privacidad — {negocio}</title>
<style>body{{font-family:system-ui,sans-serif;max-width:720px;margin:40px auto;padding:0 16px;line-height:1.5;color:#111}}
h1{{font-size:1.5rem}} h2{{font-size:1.1rem;margin-top:1.6rem}}</style></head><body>
<h1>Politica de Privacidad</h1>
<p><strong>{negocio}</strong> opera un asistente de mensajeria en Facebook Messenger
para coordinar servicios de reparacion/instalacion de cristales de vehiculos.</p>
<h2>Datos que recopilamos</h2>
<ul>
<li>Nombre y mensajes que nos envias por Messenger</li>
<li>Telefono y direccion, solo si los compartis para coordinar el servicio</li>
<li>Datos del vehiculo (ano, marca, modelo) y preferencias de cita</li>
</ul>
<h2>Para que los usamos</h2>
<ul>
<li>Responder tus consultas y coordinar citas de servicio</li>
<li>Contactarte sobre tu solicitud (telefono/Messenger)</li>
<li>Mejorar la atencion al cliente</li>
</ul>
<h2>Con quien compartimos datos</h2>
<p>Solo con proveedores necesarios para prestar el servicio (por ejemplo, agenda/tecnicos).
No vendemos tu informacion.</p>
<h2>Retencion</h2>
<p>Conservamos los datos el tiempo necesario para el servicio y obligaciones legales.</p>
<h2>Tus derechos</h2>
<p>Podes pedir acceso, correccion o eliminacion de tus datos escribiendonos por Messenger
o al contacto de la Pagina.</p>
<h2>Contacto</h2>
<p>Pagina de Facebook: Parabrisas solution / {negocio}.</p>
<p>Ultima actualizacion: 2026-07-24</p>
</body></html>"""
    )


@router.get("/terms", response_class=HTMLResponse)
def terms_page():
    negocio = legacy.get_setting("negocio", legacy.NEGOCIO)
    return HTMLResponse(
        f"""<!doctype html><html lang="es"><head><meta charset="utf-8">
<title>Terminos de Servicio — {negocio}</title>
<style>body{{font-family:system-ui,sans-serif;max-width:720px;margin:40px auto;padding:0 16px;line-height:1.5;color:#111}}
h1{{font-size:1.5rem}}</style></head><body>
<h1>Terminos de Servicio</h1>
<p>El asistente de Messenger de <strong>{negocio}</strong> brinda informacion y ayuda
a coordinar servicios de cristales/parabrisas. Las citas y precios definitivos
quedan sujetos a confirmacion del negocio.</p>
<p>Al escribirnos aceptas que usemos tus mensajes y datos de contacto para
atender tu solicitud. No uses el servicio para contenido ilegal o spam.</p>
<p>Ultima actualizacion: 2026-07-24</p>
</body></html>"""
    )


@router.post("/data-deletion")
async def data_deletion(request: Request):
    """
    Callback de eliminacion de datos exigido por Meta (Platform Terms).
    Configurar en App Dashboard → Settings → Basic → Data Deletion Request URL:
      https://TU-DOMINIO/data-deletion
    """
    raw = await request.body()
    ctype = (request.headers.get("content-type") or "").lower()
    signed = ""
    try:
        if "application/json" in ctype:
            signed = str((json.loads(raw.decode() or "{}") or {}).get("signed_request") or "")
        else:
            signed = (parse_qs(raw.decode() or "").get("signed_request") or [""])[0]
    except Exception:
        signed = ""

    # Solo Meta puede firmar. Sin firma, cualquiera borraria a un cliente.
    secret = legacy._app_secret()
    data = legacy.parse_signed_request(signed, secret) if signed and secret else None
    user_id = str((data or {}).get("user_id") or "")
    if not user_id:
        return JSONResponse({"error": "signed_request invalido"}, status_code=400)

    code = f"del_{int(datetime.utcnow().timestamp())}_{re.sub(r'[^0-9a-zA-Z]', '', user_id)[:16]}"
    with legacy.db() as c:
        deleted = c.execute("DELETE FROM leads WHERE psid=?", (user_id,)).rowcount > 0
    legacy.note(f"[{datetime.utcnow().isoformat()}] DATA_DELETION user_id={user_id} deleted={deleted} code={code}")

    base = str(request.base_url).rstrip("/")
    status_url = f"{base}/data-deletion/status?code={code}"
    return JSONResponse({"url": status_url, "confirmation_code": code})


@router.get("/data-deletion/status")
def data_deletion_status(code: str = ""):
    return HTMLResponse(
        f"""<!doctype html><html lang="es"><head><meta charset="utf-8">
<title>Eliminacion de datos</title></head><body style="font-family:system-ui;max-width:640px;margin:40px auto;padding:0 16px">
<h1>Solicitud de eliminacion recibida</h1>
<p>Codigo de confirmacion: <strong>{escape(code) or 'N/A'}</strong></p>
<p>Tus datos asociados al asistente de mensajeria fueron procesados para eliminacion
conforme a nuestra politica de privacidad (hasta 30 dias).</p>
</body></html>"""
    )
