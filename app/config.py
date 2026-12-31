from __future__ import annotations

import os

from dotenv import load_dotenv

from .paths import base_dir, data_dir

ROOT = base_dir()
# Sin el .env de esta carpeta el bot arranca sin tokens y se queda mudo.
load_dotenv(ROOT / ".env")
load_dotenv()

DATA_DIR = data_dir()
DB_PATH = DATA_DIR / "leads.db"
CITAS_PATH = DATA_DIR / "citas.txt"
CITAS_DONE_PATH = DATA_DIR / "citas_finalizadas.txt"
NM_FILE = DATA_DIR / "nm.txt"
EMAIL_FILE = DATA_DIR / "email.txt"
GRAPH_BASE = "https://graph.facebook.com/v21.0"
NEGOCIO = os.getenv("NEGOCIO_NOMBRE", "Parabrisas solution")
PRECIO = os.getenv("PRECIO", "210")
