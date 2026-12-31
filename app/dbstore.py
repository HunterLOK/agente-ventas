"""Base de datos del bot: leads, historial, ajustes y archivos del pool.

Esto vivia dentro de legacy.py (seccion "DB minima"). Salio a su propio
modulo el 2026-12-30 para que legacy no cargue con todo; legacy importa
estos nombres de vuelta, asi que el resto del programa no cambia.
Los datos NO se mueven: la base sigue en data/leads.db, como siempre.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from datetime import datetime, timezone
from threading import RLock

from app.paths import data_dir as _data_dir

log = logging.getLogger("agente")

# El historial se lee, se cambia y se guarda entero. Webhook, avisos y panel
# corren en hilos distintos: sin candado, uno borra el mensaje del otro.
HIST_LOCK = RLock()


def parse_utc(raw: str | None) -> datetime | None:
    """Fecha en UTC sin zona. Acepta "Z", "+0000" y sin zona (ya es UTC)."""
    text = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", (raw or "").strip().replace("Z", "+00:00"))
    if not text:
        return None
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        return None
    if when.tzinfo is not None:
        when = when.astimezone(timezone.utc).replace(tzinfo=None)
    return when

DATA = _data_dir()
DB = DATA / "leads.db"
CITAS = DATA / "citas.txt"
CITAS_DONE = DATA / "citas_finalizadas.txt"
NM_FILE = DATA / "nm.txt"
EMAIL_FILE = DATA / "email.txt"

# ---------------------------------------------------------------------------
# DB mínima
# ---------------------------------------------------------------------------
@contextmanager
def db():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    with db() as c:
        c.execute(
            """CREATE TABLE IF NOT EXISTS leads (
                psid TEXT PRIMARY KEY,
                name TEXT,
                phone TEXT,
                year TEXT,
                make TEXT,
                model TEXT,
                style TEXT,
                glass TEXT DEFAULT 'Windshield',
                zip TEXT,
                address TEXT,
                city TEXT,
                state TEXT,
                slot_date TEXT,
                slot_time TEXT,
                work_order TEXT,
                portal TEXT,
                stage TEXT DEFAULT 'nuevo',
                history TEXT DEFAULT '[]',
                admin_note TEXT,
                updated_at TEXT
            )"""
        )
        c.execute(
            """CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT
            )"""
        )
        c.execute(
            """CREATE TABLE IF NOT EXISTS pool (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL,
                value TEXT NOT NULL UNIQUE,
                status TEXT DEFAULT 'free',
                lead_psid TEXT,
                work_order TEXT,
                assigned_at TEXT,
                freed_at TEXT
            )"""
        )
        # migracion suave
        cols = {r[1] for r in c.execute("PRAGMA table_info(leads)").fetchall()}
        for col, typ in (
            ("admin_note", "TEXT"),
            ("slot_id", "TEXT"),
            ("slots_json", "TEXT"),
            ("pool_phone", "TEXT"),
            ("pool_email", "TEXT"),
            ("client_phone", "TEXT"),
            ("service_mode", "TEXT"),  # domicilio | sucursal
            ("slots_fetched_at", "TEXT"),  # cuando se pidio live a Safelite
            ("address_verified", "TEXT"),  # ok | fail | partial | ""
            ("address_formatted", "TEXT"),  # como la vio geocoder gratis
            ("lat", "TEXT"),
            ("lng", "TEXT"),
            ("bot_muted", "TEXT"),  # "1" = no responder mas (paso a humano)
            ("slots_error", "TEXT"),  # ultimo error al pedir disponibilidad
            ("finished_at", "TEXT"),  # cuando se marco finalizado
            ("booked_at", "TEXT"),  # cuando se genero el WO
            # "1" = recap listo, esperando SI del cliente (= Continue en safelite.com/fmg/schedule)
            ("confirm_pending", "TEXT"),
            # precio ya dicho al cliente (se BLOQUEA; no subir de 210 a 260 etc.)
            ("quoted_price", "TEXT"),
            # "1" cuando el cliente ya mando la foto del VIN
            ("vin_photo", "TEXT"),
        ):
            if col not in cols:
                c.execute(f"ALTER TABLE leads ADD COLUMN {col} {typ}")
        sync_pool_files()


def get_lead(psid: str) -> dict:
    with db() as c:
        r = c.execute("SELECT * FROM leads WHERE psid=?", (psid,)).fetchone()
        return dict(r) if r else {}


_LEAD_COLS = {
    "name", "phone", "year", "make", "model", "style", "glass", "zip",
    "address", "city", "state", "slot_date", "slot_time", "work_order",
    "portal", "stage", "history", "admin_note", "slot_id", "slots_json",
    "pool_phone", "pool_email", "client_phone", "service_mode", "slots_fetched_at",
    "address_verified", "address_formatted", "lat", "lng",
    "bot_muted", "slots_error", "finished_at", "booked_at", "confirm_pending",
    "quoted_price", "vin_photo",
}


def sync_pool_files():
    """Carga nm.txt y email.txt a la tabla pool (sin borrar los in_use)."""
    def load_file(path: Path, kind: str):
        if not path.exists():
            return
        vals = []
        for line in path.read_text(encoding="utf-8").splitlines():
            v = line.strip()
            if not v or v.startswith("#"):
                continue
            if kind == "phone":
                v = re.sub(r"\D", "", v)
                if len(v) == 11 and v.startswith("1"):
                    v = v[1:]
            vals.append(v)
        with db() as c:
            for v in vals:
                c.execute(
                    "INSERT OR IGNORE INTO pool(kind, value, status) VALUES(?,?, 'free')",
                    (kind, v),
                )

    load_file(NM_FILE, "phone")
    load_file(EMAIL_FILE, "email")


def assign_pool(kind: str, psid: str) -> str | None:
    """Toma 1 contacto free, lo marca in_use. No se reusa hasta free_pool()."""
    sync_pool_files()
    now = datetime.utcnow().isoformat()
    with db() as c:
        # Si este lead ya tiene uno asignado, reusar el mismo (no gastar otro)
        row = c.execute(
            "SELECT id, value FROM pool WHERE kind=? AND lead_psid=? AND status='in_use' "
            "ORDER BY id ASC LIMIT 1",
            (kind, psid),
        ).fetchone()
        if row:
            return row["value"]
        row = c.execute(
            "SELECT id, value FROM pool WHERE kind=? AND status='free' ORDER BY id ASC LIMIT 1",
            (kind,),
        ).fetchone()
        if not row:
            return None
        c.execute(
            "UPDATE pool SET status='in_use', lead_psid=?, assigned_at=?, freed_at=NULL WHERE id=?",
            (psid, now, row["id"]),
        )
        return row["value"]


def free_pool_for_lead(psid: str, work_order: str | None = None):
    """Libera phone/email del pool SOLO cuando la cita finaliza por completo (o falla el book)."""
    now = datetime.utcnow().isoformat()
    with db() as c:
        if work_order:
            c.execute(
                "UPDATE pool SET status='free', lead_psid=NULL, work_order=NULL, freed_at=? "
                "WHERE lead_psid=? OR work_order=?",
                (now, psid, work_order),
            )
        else:
            c.execute(
                "UPDATE pool SET status='free', lead_psid=NULL, work_order=NULL, freed_at=? "
                "WHERE lead_psid=?",
                (now, psid),
            )


def bind_pool_work_order(psid: str, work_order: str):
    with db() as c:
        c.execute(
            "UPDATE pool SET work_order=? WHERE lead_psid=? AND status='in_use'",
            (work_order, psid),
        )


def pool_status() -> dict:
    """Resumen del pool nm/email para admin."""
    sync_pool_files()
    with db() as c:
        rows = c.execute(
            "SELECT kind, value, status, lead_psid, work_order, assigned_at FROM pool ORDER BY kind, id"
        ).fetchall()
    items = [dict(r) for r in rows]
    free_p = sum(1 for i in items if i["kind"] == "phone" and i["status"] == "free")
    free_e = sum(1 for i in items if i["kind"] == "email" and i["status"] == "free")
    used_p = sum(1 for i in items if i["kind"] == "phone" and i["status"] == "in_use")
    used_e = sum(1 for i in items if i["kind"] == "email" and i["status"] == "in_use")
    return {
        "items": items,
        "free_phones": free_p,
        "free_emails": free_e,
        "used_phones": used_p,
        "used_emails": used_e,
    }


def upsert_lead(psid: str, **fields):
    lead = get_lead(psid)
    now = datetime.utcnow().isoformat()
    if not lead:
        with db() as c:
            c.execute(
                "INSERT INTO leads (psid, updated_at) VALUES (?,?)", (psid, now)
            )
        lead = get_lead(psid)
    if fields:
        cols = []
        vals = []
        for k, v in fields.items():
            if k not in _LEAD_COLS:
                continue
            if v is None:
                continue
            cols.append(f"{k}=?")
            vals.append(v)
        if cols:
            cols.append("updated_at=?")
            vals.append(now)
            vals.append(psid)
            with db() as c:
                c.execute(f"UPDATE leads SET {', '.join(cols)} WHERE psid=?", vals)
    return get_lead(psid)


def is_real_messenger_psid(psid: str | None) -> bool:
    """Solo PSIDs oficiales de Meta/Messenger (solo digitos, largos).

    Filtra basura de tests: seller_test, t1, emp1, test_geocode_*, etc.
    """
    s = str(psid or "").strip()
    return bool(re.fullmatch(r"\d{10,}", s))


def list_leads(official_only: bool = True) -> list[dict]:
    with db() as c:
        rows = c.execute(
            "SELECT * FROM leads ORDER BY datetime(updated_at) DESC"
        ).fetchall()
        out = [dict(r) for r in rows]
    if official_only:
        out = [r for r in out if is_real_messenger_psid(r.get("psid"))]
    return out


def get_setting(key: str, default: str = "") -> str:
    try:
        with db() as c:
            r = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            return r["value"] if r and r["value"] is not None else default
    except Exception:
        return default


def set_setting(key: str, value: str):
    try:
        with db() as c:
            c.execute(
                "INSERT INTO settings(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )
    except Exception as e:
        log.warning("set_setting %s: %s", key, e)




def history(psid: str) -> list:
    return json.loads(get_lead(psid).get("history") or "[]")


def append_hist(psid: str, role: str, content: str):
    with HIST_LOCK:
        h = history(psid)
        h.append({
            "role": role,
            "content": content,
            "at": datetime.utcnow().isoformat(timespec="seconds"),
        })
        h = h[-40:]
        upsert_lead(psid, history=json.dumps(h, ensure_ascii=False))


def note(line: str):
    """Append a line to the notepad citas.txt"""
    with open(CITAS, "a", encoding="utf-8") as f:
        f.write(line.rstrip() + "\n")
