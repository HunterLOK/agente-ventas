"""Donde viven el programa y los datos."""

from __future__ import annotations

import os
from pathlib import Path


def base_dir() -> Path:
    """Carpeta del programa: .env y el codigo. Los datos viven en data_dir()."""
    forzado = os.getenv("AGENTE_DATA_DIR", "").strip()
    if forzado:
        return Path(forzado).expanduser().resolve()
    return Path(__file__).resolve().parent.parent


def data_dir() -> Path:
    """leads.db, citas.txt, nm.txt y email.txt.

    Prefiere data/. Si el archivo sigue junto al programa, lo usa ahi para
    no abrir una base vacia. AGENTE_DATA_DIR apunta la carpeta completa.
    """
    forzado = os.getenv("AGENTE_DATA_DIR", "").strip()
    if forzado:
        path = Path(forzado).expanduser().resolve()
        path.mkdir(parents=True, exist_ok=True)
        return path
    root = base_dir()
    nuevo = root / "data"
    if (nuevo / "leads.db").exists():
        return nuevo
    if (root / "leads.db").exists():
        return root
    nuevo.mkdir(parents=True, exist_ok=True)
    return nuevo


BASE = base_dir()
