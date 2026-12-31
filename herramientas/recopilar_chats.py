# -*- coding: utf-8 -*-
"""
Recopila todo lo valioso de los chats del bot (leads.db) sin sacar datos de la Mac.
Salidas en data/recopilacion/:
  - chats-completos.md          : cada chat, legible, con los datos detectados de la persona
  - formas-de-escribir-vehiculos.md : como escriben los clientes los vehiculos, tal cual, con conteos
  - frases-de-los-clientes.md   : frases y preguntas mas repetidas, y ejemplos por tema
  - resumen.md                  : totales y agregados
"""
import collections
import json
import os
import re
import sqlite3

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(BASE, "data", "leads.db")
OUT = os.path.join(BASE, "data", "recopilacion")
os.makedirs(OUT, exist_ok=True)

MAKES = {
    "toyota": "Toyota", "ford": "Ford", "honda": "Honda", "chevrolet": "Chevrolet",
    "chevy": "Chevrolet", "nissan": "Nissan", "jeep": "Jeep", "dodge": "Dodge",
    "ram": "Ram", "gmc": "GMC", "bmw": "BMW", "mercedes": "Mercedes-Benz",
    "mercedesbenz": "Mercedes-Benz", "benz": "Mercedes-Benz", "audi": "Audi",
    "volkswagen": "Volkswagen", "vw": "Volkswagen", "hyundai": "Hyundai",
    "kia": "Kia", "mazda": "Mazda", "subaru": "Subaru", "lexus": "Lexus",
    "acura": "Acura", "cadillac": "Cadillac", "chrysler": "Chrysler",
    "mitsubishi": "Mitsubishi", "infiniti": "Infiniti", "volvo": "Volvo",
    "porsche": "Porsche", "tesla": "Tesla", "landrover": "Land Rover",
    "rangerover": "Land Rover", "mini": "Mini", "fiat": "Fiat",
    "maserati": "Maserati", "jaguar": "Jaguar", "alfa": "Alfa Romeo",
    "genesis": "Genesis", "lincoln": "Lincoln", "buick": "Buick",
    "pontiac": "Pontiac", "suzuki": "Suzuki", "isuzu": "Isuzu",
    "scion": "Scion", "hummer": "Hummer", "saturn": "Saturn",
}

YEAR_RE = re.compile(r"\b(19[89]\d|20[0-3]\d)\b")
ZIP_RE = re.compile(r"(?<!\d)(\d{5})(?!\d)")
PHONE_RE = re.compile(r"(\+?1[\s.\-]?)?\(?\d{3}\)?[\s.\-]\d{3}[\s.\-]\d{4}")
VIN_RE = re.compile(r"\b[A-HJ-NPR-Z0-9]{17}\b", re.I)

TOPICS = [
    ("Saludos y arranques", re.compile(r"\b(hola|buenas|buenos dias|buen dia|hello|hi|hey|saludos)\b", re.I)),
    ("Pide precio o cotizacion", re.compile(r"(precio|cuesta|cuesta|vale|sale|cotiz|cuanto|how much|price)", re.I)),
    ("Pregunta por ubicacion o cobertura", re.compile(r"(donde|ubicad|zona|area|ciudad|vienen|van a|domicilio|zip|codigo postal)", re.I)),
    ("Pregunta por cita u horario", re.compile(r"(cita|horario|cuando|dia|agenda|appointment|disponible)", re.I)),
    ("Precio caro, regateo u objecion", re.compile(r"(caro|carisimo|descuento|rebaja|menos|oferta|barato|muy alto|expensive)", re.I)),
    ("Pide una persona o se molesta", re.compile(r"(persona|humano|agente|encargado|dueno|gerente|molesto|enojado|estafa|fraude)", re.I)),
    ("Manda o promete el VIN", re.compile(r"(\bvin\b|numero de serie|serie del)", re.I)),
    ("Pregunta por otro cristal (lado, atras, techo)", re.compile(r"(lateral|de lado|trasero|de atras|atras|techo|sunroof|panoramico|puerta|ventana)", re.I)),
    ("Lo va a pensar o llama despues", re.compile(r"(lo pienso|pensarlo|despues|mas tarde|luego llamo|te aviso|dejame ver)", re.I)),
    ("Acepta o confirma", re.compile(r"\b(si|ok|dale|esta bien|perfecto|de acuerdo|yes)\b", re.I)),
]


def norm(s):
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def main():
    con = sqlite3.connect("file:%s?mode=ro" % DB, uri=True)
    con.row_factory = sqlite3.Row
    cols = [r[1] for r in con.execute("PRAGMA table_info(leads)")]
    rows = con.execute("SELECT * FROM leads").fetchall()
    con.close()

    def get(row, *names):
        for n in names:
            if n in cols:
                v = row[n]
                if v not in (None, ""):
                    return v
        return ""

    total_msgs_user = 0
    total_msgs_agent = 0
    chats_dump = []
    vehicle_lines = collections.Counter()
    make_as_written = collections.Counter()
    make_detected = collections.Counter()
    model_detected = collections.Counter()
    phrase_counter = collections.Counter()
    topic_examples = {name: [] for name, _ in TOPICS}
    topic_counts = collections.Counter()
    zip_counter = collections.Counter()
    with_vehicle = with_zip = with_phone = 0
    with_history = 0
    first_at = last_at = None

    for row in rows:
        name = get(row, "name") or "(sin nombre)"
        year = str(get(row, "year") or "")
        make = str(get(row, "make") or "")
        model = str(get(row, "model") or "")
        zipc = str(get(row, "zip") or "")
        phone = str(get(row, "client_phone", "phone") or "")
        if year or make or model:
            with_vehicle += 1
        if zipc:
            with_zip += 1
            zip_counter[zipc] += 1
        if phone:
            with_phone += 1
        if make:
            make_detected[make] += 1
        if model:
            model_detected[model] += 1
        try:
            hist = json.loads(get(row, "history") or "[]")
        except Exception:
            hist = []
        if not hist:
            continue
        with_history += 1
        lines = ["## %s" % name]
        datos = []
        if year or make or model:
            datos.append("Vehiculo detectado: %s %s %s" % (year, make, model))
        if zipc:
            datos.append("ZIP: %s" % zipc)
        if phone:
            datos.append("Telefono: %s" % phone)
        if datos:
            lines.append(" | ".join(datos))
        lines.append("")
        for m in hist:
            role = m.get("role") or ""
            text = (m.get("content") or "").strip()
            at = m.get("at") or ""
            if at:
                first_at = at if first_at is None or at < first_at else first_at
                last_at = at if last_at is None or at > last_at else last_at
            if not text:
                continue
            if role == "user":
                total_msgs_user += 1
                lines.append("CLIENTE: %s" % text)
                phrase_counter[norm(text)] += 1
                low = text.lower()
                if YEAR_RE.search(text) or any(k in low.replace(" ", "") or (" " + k + " ") in (" " + low + " ") for k in MAKES):
                    vehicle_lines[text.strip()] += 1
                for k, canon in MAKES.items():
                    if re.search(r"\b%s\b" % re.escape(k), low):
                        make_as_written[k] += 1
                for z in ZIP_RE.findall(text):
                    if not YEAR_RE.fullmatch(z):
                        zip_counter[z] += 1
                for tname, pat in TOPICS:
                    if pat.search(text):
                        topic_counts[tname] += 1
                        if len(topic_examples[tname]) < 25 and text not in topic_examples[tname]:
                            topic_examples[tname].append(text)
            else:
                total_msgs_agent += 1
                lines.append("RESPUESTA: %s" % text)
        lines.append("")
        chats_dump.append("\n".join(lines))

    with open(os.path.join(OUT, "chats-completos.md"), "w", encoding="utf-8") as f:
        f.write("# Todos los chats del bot con los clientes\n\n")
        f.write("Personas con chat guardado: %d\n\n" % with_history)
        f.write("\n---\n\n".join(chats_dump))

    with open(os.path.join(OUT, "formas-de-escribir-vehiculos.md"), "w", encoding="utf-8") as f:
        f.write("# Como escriben los clientes los vehiculos (tal cual lo escribieron)\n\n")
        f.write("## Mensajes con vehiculo, sin tocar ni una letra (con cuantas veces se repitio)\n\n")
        for line, n in vehicle_lines.most_common():
            f.write("- (%d) %s\n" % (n, line))
        f.write("\n## Marcas tal como las escriben (formas crudas mas vistas)\n\n")
        for k, n in make_as_written.most_common():
            f.write("- %s: %d (se interpreta como %s)\n" % (k, n, MAKES[k]))
        f.write("\n## Marcas ya interpretadas por el bot (conteo)\n\n")
        for k, n in make_detected.most_common():
            f.write("- %s: %d\n" % (k, n))
        f.write("\n## Modelos ya interpretados por el bot (conteo)\n\n")
        for k, n in model_detected.most_common():
            f.write("- %s: %d\n" % (k, n))

    with open(os.path.join(OUT, "frases-de-los-clientes.md"), "w", encoding="utf-8") as f:
        f.write("# Frases de los clientes: lo que mas escriben y como lo piden\n\n")
        f.write("## Mensajes exactos mas repetidos (normalizados)\n\n")
        for p, n in phrase_counter.most_common(300):
            if n >= 2:
                f.write("- (%d) %s\n" % (n, p))
        f.write("\n## Por tema: conteo y ejemplos reales\n\n")
        for tname, _pat in TOPICS:
            f.write("### %s: %d mensajes\n\n" % (tname, topic_counts[tname]))
            for ex in topic_examples[tname]:
                f.write("- %s\n" % ex)
            f.write("\n")

    with open(os.path.join(OUT, "resumen.md"), "w", encoding="utf-8") as f:
        f.write("# Resumen de la recopilacion de chats\n\n")
        f.write("- Personas en la base (leads): %d\n" % len(rows))
        f.write("- Personas con chat guardado: %d\n" % with_history)
        f.write("- Mensajes de clientes: %d\n" % total_msgs_user)
        f.write("- Mensajes de respuesta (bot/Cristian): %d\n" % total_msgs_agent)
        f.write("- Con vehiculo detectado: %d\n" % with_vehicle)
        f.write("- Con codigo postal: %d\n" % with_zip)
        f.write("- Con telefono: %d\n" % with_phone)
        if first_at:
            f.write("- Chat mas viejo guardado: %s\n" % first_at)
        if last_at:
            f.write("- Chat mas reciente guardado: %s\n" % last_at)
        f.write("\n## Codigos postales mas vistos\n\n")
        for z, n in zip_counter.most_common(50):
            f.write("- %s: %d\n" % (z, n))

    print("OK leads=%d chats=%d msgs_user=%d msgs_agent=%d" % (len(rows), with_history, total_msgs_user, total_msgs_agent))


if __name__ == "__main__":
    main()
