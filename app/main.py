from __future__ import annotations

import logging
import os
import sys

import uvicorn
from fastapi import FastAPI

from .config import NEGOCIO
from .db import init_db
from .flow import run_agent
from .log_filter import instalar as instalar_filtro_secretos
from .nudge import start_vehicle_nudges
from .panel import router as panel_router, start_panel_scan
from .public_pages import router as public_router
from .zip_watch import start_zip_watch
from .webhook_api import router as webhook_router

app = FastAPI(title=NEGOCIO)

app.include_router(public_router)
app.include_router(webhook_router)
app.include_router(panel_router)


@app.on_event("startup")
def startup() -> None:
    init_db()
    # uvicorn rearma el logging al arrancar y se pierde el filtro. httpx, si
    # queda en INFO, escribe la URL completa de Graph (lleva el token).
    instalar_filtro_secretos()
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    start_vehicle_nudges()
    start_zip_watch()
    start_panel_scan()


def chat_cli() -> None:
    init_db()
    psid = "local_test"
    print("Chat local (salir = exit). Citas se guardan en citas.txt\n")
    while True:
        try:
            msg = input("Cliente: ").strip()
        except EOFError:
            break
        if msg.lower() in ("exit", "salir", "quit"):
            break
        print("Bot:", run_agent(psid, msg), "\n")


def main(argv: list[str] | None = None) -> None:
    argv = argv or sys.argv[1:]
    if argv and argv[0] == "chat":
        chat_cli()
        return
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")), reload=False)
