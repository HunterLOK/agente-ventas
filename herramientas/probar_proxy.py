"""Prueba el proxy y hace una consulta de precio real. No escribe a ningún cliente.

  docker compose exec bot python herramientas/probar_proxy.py
"""
from __future__ import annotations

import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import config  # noqa: E402,F401  carga .env
from app import safelite  # noqa: E402
from app.log_filter import enmascarar  # noqa: E402

logging.basicConfig(level=logging.ERROR)
logging.disable(logging.CRITICAL)


def main() -> int:
    if not safelite._proxy():
        print("FALLA: falta SAFELITE_PROXY en .env")
        return 1
    try:
        r = safelite._chrome().get("https://api.ipify.org", timeout=30)
        r.raise_for_status()
        print("1. Proxy conectado. IP de salida:", r.text.strip()[:45])
    except Exception as e:
        print("1. FALLA el proxy:", enmascarar(str(e))[:200])
        return 1
    ofertas = safelite.heritage_priced_offers("2015", "Honda", "Civic", "78521")
    if not ofertas:
        print("2. FALLA la consulta: el proxy conecta, pero no volvió precio.")
        return 1
    for o in ofertas:
        print(f"2. Consulta bien. Honda Civic 2015 {o['style']}: {o['price']}$, {len(o['mobile'])} horarios a domicilio")
        print(f"3. Calibración según la consulta: {'sí o no se sabe (precio normal, 65%)' if o['calibracion'] else 'no (carro común, 220$ a 300$)'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
