"""Carros y jeepetas comunes: el cliente paga entre 220$ y 300$.

La regla vale cuando se cumple todo:
  1. el modelo está en la lista de abajo
  2. calibracion.py dice que ese año ninguna versión del modelo trae cámara
  3. la consulta en vivo no menciona cámara ni calibración
Con cualquier duda, el precio es el 65% normal.

Para que un modelo cuente como común, se agrega aquí. Los años, en calibracion.py.
"""
from __future__ import annotations

import re

from app.calibracion import estado

MAXIMO_COMUN = 300

# Qué modelos son comunes. Los años salen de calibracion.py.
COMUNES = {
    "toyota": "Corolla|Camry|Yaris|Matrix|Prius|Echo|Tercel|RAV4|Highlander|Venza|4Runner",
    "honda": "Civic|Accord|Fit|CR-V|Pilot|Element",
    "nissan": "Sentra|Versa|Altima|Maxima|Rogue|Murano|Pathfinder|Xterra|Juke|Cube|Versa Note",
    "hyundai": "Accent|Elantra|Sonata|Tucson|Santa Fe",
    "kia": "Rio|Forte|Optima|Soul|Spectra|Sportage|Sorento",
    "chevrolet": (
        "Cruze|Malibu|Spark|Sonic|Aveo|Cobalt|Impala|HHR|Captiva|Equinox|Traverse|"
        "Trailblazer|Tahoe|Suburban"
    ),
    "gmc": "Terrain|Acadia|Envoy|Yukon",
    "ford": "Focus|Fiesta|Fusion|Taurus|Escape|Edge|Explorer|Expedition",
    "mazda": "Mazda2|Mazda3|Mazda5|Mazda6|CX-5|CX-7|CX-9|Tribute",
    "volkswagen": "Jetta|Passat|Golf|Tiguan",
    "mitsubishi": "Lancer|Mirage|Galant|Eclipse|Outlander|Outlander Sport",
    "dodge": "Neon|Caliber|Avenger|Dart|Charger|Journey|Nitro|Durango",
    "chrysler": "200|300|Sebring|PT Cruiser",
    "jeep": "Compass|Patriot|Liberty|Cherokee|Grand Cherokee|Wrangler",
    "subaru": "Impreza|Forester|Outback|Legacy",
    "pontiac": "Vibe|G6|Grand Prix|Grand Am",
    "saturn": "Vue|Ion|Aura",
    "scion": "tC|xB|xA|xD",
}
_CAMARA = re.compile(r"calibrat|lane\s*(?:depart|keep)|forward\s*(?:collision|facing|camera)|collision\s*(?:warn|avoid|mitig)|"
                     r"\bcamera\b|\badas\b|eyesight|driver\s*assist", re.I)


def _clave(texto) -> str:
    return re.sub(r"[^a-z0-9]", "", str(texto or "").lower())


_COMUNES = {marca: {_clave(m) for m in modelos.split("|")} for marca, modelos in COMUNES.items()}


def es_comun(year, make: str, model: str) -> bool:
    """Modelo común y, según la tabla, de un año en que ninguna versión trae cámara."""
    return _clave(model) in _COMUNES.get(str(make or "").strip().lower(), ()) and estado(year, make, model) == "no"


def menciona_camara(dato, clave: str = "") -> bool:
    """¿La respuesta de la consulta habla de cámara o calibración?

    Un campo "RequiresRecalibration": false no cuenta. Uno con valor, sí.
    """
    if isinstance(dato, dict):
        return any(menciona_camara(v, str(k)) for k, v in dato.items())
    if isinstance(dato, (list, tuple)):
        return any(menciona_camara(v, clave) for v in dato)
    if re.search(r"recal(?!l)|calibrat", clave, re.I):
        return str(dato if dato is not None else "").strip().lower() not in {"", "0", "0.0", "0.00", "$0.00", "false", "no", "n", "none"}
    return isinstance(dato, str) and bool(_CAMARA.search(dato))
