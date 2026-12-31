"""Pruebas sin internet y con una base temporal. No tocan data/leads.db.

  docker compose exec bot python -m unittest discover pruebas
"""
import base64
import hashlib
import hmac
import json
import logging
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

os.environ["AGENTE_DATA_DIR"] = tempfile.mkdtemp()
os.environ["APP_SECRET"] = "secreto-de-prueba"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient  # noqa: E402

from app import cierre, flow, legacy, main, nudge, oferta, rules, safelite, thread_store as ts, webhook_api, zip_watch  # noqa: E402
from app.dbstore import parse_utc  # noqa: E402
from app.log_filter import enmascarar  # noqa: E402

logging.disable(logging.CRITICAL)
P = "12345678901234"
HORAS = [
    {"id": str(i), "date": d, "startTime": a, "endTime": b, "label": f"{d} {a}"}
    for i, (d, a, b) in enumerate([
        ("2027-01-02", "12:00", "17:00"), ("2027-01-04", "08:00", "12:00"), ("2027-01-04", "12:00", "17:00"),
        ("2027-01-05", "08:00", "12:00"), ("2027-01-05", "12:00", "17:00"),
    ])
]


def firmado(datos: dict, secreto: str) -> str:
    cuerpo = base64.urlsafe_b64encode(json.dumps(datos).encode()).decode().rstrip("=")
    firma = hmac.new(secreto.encode(), cuerpo.encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(firma).decode().rstrip("=") + "." + cuerpo


class Pruebas(unittest.TestCase):
    def setUp(self):
        legacy.init_db()
        with legacy.db() as c:
            c.execute("DELETE FROM leads")
        self.web = TestClient(main.app)  # sin "with": no arranca los hilos

    def _sync(self, mensajes):
        def graph(url):
            if "participants" in url:
                return {"participants": {"data": [{"id": P, "name": "X"}, {"id": ts.PAGE_ID}]}}
            if "/messages" in url:
                return {"data": [
                    {"from": {"id": quien}, "message": texto, "created_time": hora}
                    for quien, texto, hora in reversed(mensajes)
                ]}
            return {"data": [{"id": "t1"}]}

        with mock.patch.object(ts, "_get", graph):
            ts.sync_threads(1)
        return [(m["role"], m["content"]) for m in legacy.history(P)]

    def test_escaneo_respeta_quien_escribio(self):
        legacy.append_hist(P, "assistant", "¿Año, marca y modelo?")
        got = self._sync([
            (P, "hola", "2026-01-01T10:00:00+0000"),
            (ts.PAGE_ID, "¿Año, marca y modelo?", "2026-01-01T10:00:05+0000"),
            (ts.PAGE_ID, "Le escribe el dueño", "2026-01-01T10:01:00+0000"),
        ])
        self.assertEqual([r for r, _ in got], ["user", "assistant", "agent"])

    def test_escaneo_no_pierde_lo_nuevo_ni_duplica(self):
        legacy.append_hist(P, "user", "hola | tengo un Civic")
        legacy.append_hist(P, "user", "mensaje nuevo")
        got = self._sync([
            (P, "hola", "2026-01-01T10:00:00+0000"),
            (P, "tengo un Civic", "2026-01-01T10:00:02+0000"),
        ])
        self.assertEqual([t for _, t in got], ["hola", "tengo un Civic", "mensaje nuevo"])

    def test_borrado_solo_con_firma_de_meta(self):
        legacy.upsert_lead(P, name="X")
        url = "/data-deletion"
        self.assertEqual(self.web.post(url, json={"user_id": P}).status_code, 400)
        self.assertEqual(self.web.post(url, data={"signed_request": firmado({"user_id": P}, "otro")}).status_code, 400)
        self.assertTrue(legacy.get_lead(P))
        r = self.web.post(url, data={"signed_request": firmado({"user_id": P}, "secreto-de-prueba")})
        self.assertEqual(r.status_code, 200)
        self.assertIn("confirmation_code", r.json())
        self.assertFalse(legacy.get_lead(P))

    def test_paginas_publicas(self):
        for ruta in ("/", "/privacy", "/terms", "/data-deletion/status?code=x"):
            self.assertEqual(self.web.get(ruta).status_code, 200, ruta)
        self.assertNotIn("<script>", self.web.get("/data-deletion/status?code=<script>").text)

    def test_panel_y_webhook_cerrados(self):
        self.assertEqual(self.web.get("/panel").status_code, 403)
        self.assertEqual(self.web.post("/webhook", json={}).status_code, 403)

    def test_fechas_con_y_sin_zona(self):
        a = parse_utc("2026-01-01T10:00:00+0000")
        self.assertEqual(a, parse_utc("2026-01-01T10:00:00"))
        self.assertEqual(a, parse_utc("2026-01-01T04:00:00-06:00"))
        self.assertIsNotNone(rules.slots_cache_age_hours({"slots_fetched_at": "2026-01-01T10:00:00+00:00"}))

    def test_corte_de_red_no_pierde_el_codigo_postal(self):
        with mock.patch("app.safelite._sx", side_effect=OSError("sin red")):
            lead = legacy._capture_zip(P, legacy.upsert_lead(P, name="X"), {"zip": "28227"}, "28227")
        self.assertEqual(lead.get("zip"), "28227")

    def test_codigo_fuera_de_cobertura_se_descarta(self):
        with mock.patch.object(legacy, "safelite_zip", return_value={"isServiceable": False}):
            lead = legacy._capture_zip(P, legacy.upsert_lead(P, name="X"), {"zip": "99999"}, "99999")
        self.assertFalse(lead.get("zip"))

    def test_formas_raras_de_escribir_carros(self):
        casos = {
            "Necesito un parabrisas para una honda 2019 cvr": ("Honda", "CR-V"),
            "Honda piloto 2009": ("Honda", "Pilot"),
            "2006 For 350 ecarolay van": ("Ford", "F-350"),
            "Una F, 100, 50, Ford, 2001": ("Ford", "F-150"),
            "Fort Transi 250, 2020": ("Ford", "Transit"),
            "Toyota rava 2011": ("Toyota", "RAV4"),
            "Toyota carry 2005": ("Toyota", "Camry"),
            "2016.toyota Ran 4": ("Toyota", "RAV4"),
            "Mazda 3 año 2009": ("Mazda", "Mazda3"),
            "Cambiar el cristal del acura 2008 tl": ("Acura", "TL"),
            "2015 Lexus is 250": ("Lexus", "IS 250"),
            "2019 mersedes e300": ("Mercedes", "E300"),
            "Es una troca, 2000 Alvarado": ("Chevrolet", "Silverado"),
            "Tengo un gran marquis 2001": ("Mercury", "Grand Marquis"),
            "creislest tawconty 2008": ("Chrysler", "Town & Country"),
            "Toyota pickup modelo 86": ("Toyota", "Pickup"),
            "Lincoln navigairo 2013": ("Lincoln", "Navigator"),
            "Hondas acura 2000 tl": ("Acura", "TL"),
        }
        for texto, esperado in casos.items():
            v = legacy.extract_vehicle_from_text(texto)
            self.assertEqual((v.get("make"), v.get("model")), esperado, texto)

    def test_carros_anos_y_versiones(self):
        casos = {
            "Altima dos mil quince": ("2015", "Nissan", "Altima"), "Equinos doz mil sees": ("2006", "Chevrolet", "Equinox"),
            "nissan versa 215": ("2015", "Nissan", "Versa"), "Svnisanaltima2015vidrio": ("2015", "Nissan", "Altima"),
            "vidrio para f1502010": ("2010", "Ford", "F-150"), "Es.forranger.año.97": ("1997", "Ford", "Ranger"),
            "mi troca es grancheroqui 213": ("2013", "Jeep", "Grand Cherokee"), "avenger 2014": ("2014", "Dodge", "Avenger"),
            "Chevy equinox 20 22": ("2022", "Chevrolet", "Equinox"), "silverado noventa y ocho": ("1998", "Chevrolet", "Silverado"),
            "twenty fifteen f 150": ("2015", "Ford", "F-150"), "rogue sport 2019": ("2019", "Nissan", "Rogue Sport"),
            "Tacoma 2022 sr5": ("2022", "Toyota", "Tacoma"), "cheve colorado 2024": ("2024", "Chevrolet", "Colorado"),
            "tesla modelo 3 2020": ("2020", "Tesla", "Model 3"), "jetta 2 mil 10": ("2010", "Volkswagen", "Jetta"),
            "vocho 74": ("1974", "Volkswagen", "Beetle"), "Dodge ram 2005": ("2005", "Dodge", "1500"),
        }
        for texto, esperado in casos.items():
            v = legacy.extract_vehicle_from_text(texto)
            self.assertEqual((v.get("year"), v.get("make"), v.get("model")), esperado, texto)

    def test_fechas_horas_y_codigos_no_son_ano(self):
        for texto in ("Solo dame 10 minutos", "El sábado 10 de octubre a las 4", "Martes 25 agosto alas 5", "92025",
                      "Sábado 12 pm", "9565550123", "Aurora colorado 80011", "vivo en Lincoln Nebraska", "Liberty tx",
                      "estoy en South Lake Tahoe", "precio 250", "el aire central de la casa", "miércoles 12:30 a 5:30"):
            self.assertEqual(legacy.extract_vehicle_from_text(texto), {}, texto)

    def test_pregunta_solo_lo_que_falta(self):
        for i, (dichos, preguntas) in enumerate((
            (("honda", "civic", "2015"), ("¿Qué modelo y año es tu Honda?", "¿De qué año es tu Honda Civic?", "código postal")),
            (("toyota 2016", "camry"), ("¿Qué modelo es tu Toyota 2016?", "código postal")),
            (("2014", "kia", "optima"), ("¿Qué marca y modelo es el 2014?", "¿Qué modelo es tu Kia 2014?", "código postal")),
            (("altima",), ("¿De qué año es tu Nissan Altima?",)),
            (("ford", "2010", "ranger"), ("¿Qué modelo y año es tu Ford?", "¿Qué modelo es tu Ford 2010?", "código postal")),
            (("hi I need a windshield for my honda",), ("What model and year is your Honda?",)),
        )):
            for dicho, pregunta in zip(dichos, preguntas):
                r = flow.ensure_reply(f"1234567890{i}000", dicho, [])
                self.assertIn(pregunta, r, dichos)

    def test_palabras_comunes_no_son_carros(self):
        for texto in (
            "Ok voy a estar pendiente", "Lo hacen a domicilio?", "Estoy en Carolina del norte",
            "No tiene camara", "Vivo en Fort Worth", "Hola qué tal, dijo que hoy venía",
            "Puedes llamar a Nombre Apellido en los próximos 7 días.", "How much will you charge me?",
            "Estoy en Merced California", "Everything is done", "la puerta del piloto",
        ):
            v = legacy.extract_vehicle_from_text(texto)
            self.assertFalse(v.get("model") or v.get("make"), f"{texto} -> {v}")

    def _enviar_oferta(self, texto_cliente="hola, tengo un Civic", precio=250, **lead):
        """Oferta ya enviada. Devuelve lo que sale después, simulando a Facebook."""
        legacy.append_hist(P, "user", texto_cliente)
        legacy.upsert_lead(P, year="2015", make="Honda", model="Civic", zip="78521", name="Ana",
                           quoted_price=f"safelite:{precio}", slots_json=json.dumps(HORAS), service_mode="domicilio",
                           bot_muted="1", slots_error="horario_enviado", **lead)
        oferta_ = oferta.texto([(precio, [])], HORAS, "78521", lang=legacy._client_lang(legacy.get_lead(P)))
        legacy.append_hist(P, "assistant", oferta_)
        cierre.tras_oferta(P, oferta_)
        return oferta_

    def _con_facebook(self):
        salidas = []
        for nombre, valor in (("send_msg", lambda p, t, **k: salidas.append(t) or True),
                              ("claim_thread", lambda p: True), ("release_to_inbox", lambda p: True),
                              ("typing", lambda *a, **k: None)):
            parche = mock.patch.object(legacy, nombre, valor)
            parche.start()
            self.addCleanup(parche.stop)
        return salidas

    def _dice(self, texto):
        with mock.patch.object(webhook_api, "send_typing", lambda *a: None):
            webhook_api._handle(P, texto, [])

    def test_oferta_corta(self):
        t = oferta.texto([(250, [])], HORAS, "78521")
        self.assertEqual(t, "250$ con instalación incluida.\n\nHorarios en 78521, vamos a tu lugar:\n"
                            "1. Sábado 2 de enero, 12pm a 5pm\n2. Lunes 4 de enero, 8am a 12pm\n"
                            "3. Lunes 4 de enero, 12pm a 5pm\n4. Martes 5 de enero, 8am a 12pm")
        self.assertTrue(oferta.es_oferta(oferta.texto([(250, [])], HORAS, "78521", lang="en")))
        self.assertFalse(oferta.es_oferta(oferta.texto([(250, [])], [], "78521")))

    def test_precio_es_65_por_ciento(self):
        casos = {400: 260, 500: 325, 615: 400, 640: 415, 200: 220, 1500: 975, 2000: 1300, 0: 0}
        self.assertEqual({t: safelite._customer_price(t) for t in casos}, casos)

    def test_tono_sobrio(self):
        def textos(x):
            if isinstance(x, str):
                yield x
            else:
                for y in (x.values() if isinstance(x, dict) else x):
                    yield from textos(y)
        propios = list(textos([oferta.TELEFONO, oferta.DIRECCION, oferta.CIERRE, oferta.ESPECIAL,
                               oferta.CONVERSAR, oferta.RECORDATORIOS]))
        propios += [oferta.texto([(p, [])], HORAS, "78521", lang=i) for p in (250, 485) for i in ("es", "en")]
        for t in propios:
            self.assertEqual(oferta.sobrio(t), t)
        self.assertEqual(legacy._scrub_client_reply("¡Muchas gracias! 🙌 ¡Listo, tu Civic! ¿Cuál es tu código postal?"),
                         "Listo, tu Civic. ¿Cuál es tu código postal?")

    def test_el_65_no_se_dice_al_cliente(self):
        r = legacy._scrub_client_reply("Son 250$. Es el 65% del total.", {})
        self.assertIn("250$", r)
        self.assertNotIn("65", r)

    def test_carro_comun_sin_calibracion(self):
        p = safelite._customer_price
        self.assertEqual([p(t, 2014, "Honda", "Civic", False) for t in (300, 400, 900)], [220, 260, 300])
        self.assertEqual(p(900, 2012, "Toyota", "RAV4", False), 300)
        for caso in ((2014, "Honda", "Civic", True), (2022, "Honda", "Civic", False), (2012, "BMW", "328i", False),
                     (2012, "Ford", "F-150", False), ("", "Honda", "Civic", False), (2014, "Honda", "Civic")):
            self.assertEqual(p(900, *caso), 585, caso)

    def test_calibracion_en_la_consulta(self):
        def pagina(nombre, datos, url="https://x/QuoteDetails"):
            return mock.Mock(text=f"Safelite.{nombre}.viewModel = {json.dumps(datos)};", url=url)
        horario = pagina("ScheduleDetails", {"MobileDays": [], "ShopDays": []})
        si_no = [[{"Question": "Does it have a camera?", "Answer": "N", "AnswerId": "1"}]]
        color = [[{"Question": "Heated glass?", "Answer": "N", "AnswerId": "1"}]]
        for datos, pregunta, calibra in (
            ({"Price": 900, "RequiresRecalibration": False}, color, False),
            ({"Price": 900, "RequiresRecalibration": True}, color, True),
            ({"Price": 900, "Lines": [{"Name": "Camera recalibration"}]}, color, True),
            ({"Price": 900}, si_no, True),
        ):
            sesion = mock.Mock(spec=["close", "post"])
            sesion.post.side_effect = [pagina("QuoteDetails", datos), horario]
            r = safelite._heritage_finish(sesion, pagina("ProblemQuestions", {"Questions": pregunta}, "https://x/ProblemQuestions"))
            self.assertEqual((r["ok"], r["calibracion"]), (True, calibra), (datos, pregunta))
            with mock.patch.object(safelite, "heritage_offer", lambda *a, **k: r):
                o = safelite.heritage_priced_offers(2014, "Honda", "Civic", "78521")
                self.assertEqual(o[0]["price"], 585 if calibra else 300)
                self.assertEqual(safelite.heritage_priced_offers(2014, "Honda", "Civic", "78521", "back")[0]["price"], 585)

    def test_tabla_de_calibracion(self):
        from app.calibracion import estado
        from app.precio_comun import COMUNES, es_comun
        for caso, espera in {
            (2016, "Toyota", "Corolla"): "no", (2017, "Toyota", "Corolla"): "todas",
            (2014, "Honda", "CR-V"): "no", (2015, "honda", "CRV"): "algunas", (2020, "Honda", "CR-V"): "todas",
            (2013, "Ford", "Escape"): "no", (2016, "Ford", "Escape"): "sin_confirmar", (2017, "Ford", "Escape"): "algunas",
            (2004, "Ford", "Explorer"): "no", (2009, "Ford", "Explorer"): "sin_confirmar",
            (2005, "Honda", "Civic"): "no", (2020, "Marca", "Rara"): "sin_confirmar", ("", "Honda", "Civic"): "sin_confirmar",
        }.items():
            self.assertEqual(estado(*caso), espera, caso)
        for marca, modelos in COMUNES.items():
            for modelo in modelos.split("|"):
                self.assertTrue(any(es_comun(a, marca, modelo) for a in range(1995, 2027)), (marca, modelo))
                self.assertFalse(es_comun(2023, marca, modelo), (marca, modelo))

    def test_precio_mayor_a_400_invita_a_conversar(self):
        self.assertNotIn(oferta.ESPECIAL["es"], oferta.texto([(400, [])], HORAS, "78521"))
        for precio, lang in ((405, "es"), ("405", "en")):
            t = oferta.texto([(precio, [])], HORAS, "78521", lang=lang)
            self.assertEqual(t.split("\n")[1], oferta.ESPECIAL[lang])
            self.assertIn("405$", t.split("\n")[0])
        for texto in ("con mucho gusto", "más o menos a las 3", "ok gracias"):
            self.assertFalse(oferta.quiere_negociar(texto), texto)

    def test_precio_alto_sin_cupo_tambien_invita(self):
        salidas = self._con_facebook()
        legacy.append_hist(P, "user", "hola")
        legacy.upsert_lead(P, year="2022", make="BMW", model="X5", zip="78521", quoted_price="safelite:1300")
        t = legacy._sin_cupo_con_precio(P, legacy.get_lead(P))
        self.assertEqual(t.split("\n")[:2], ["1300$ con instalación incluida.", oferta.ESPECIAL["es"]])
        legacy.append_hist(P, "assistant", t)
        self._dice("está muy caro")
        self.assertEqual(salidas, [oferta.CONVERSAR["es"]])

    def test_conversar_el_precio_una_sola_vez(self):
        salidas = self._con_facebook()
        self._enviar_oferta(precio=485)
        self._dice("ok gracias")
        self.assertEqual(len(salidas), 1)
        self._dice("está muy caro, ¿me hace un descuento?")
        self._dice("tengo un presupuesto de 400")
        self.assertEqual(salidas[1:], [oferta.CONVERSAR["es"]])
        self.assertIn("QUIERE CONVERSAR", legacy.CITAS.read_text(encoding="utf-8"))

    def test_telefono_direccion_y_silencio(self):
        salidas = self._con_facebook()
        self._enviar_oferta()
        self.assertEqual(len(salidas), 1)
        self.assertIn(salidas[0], oferta.TELEFONO["es"])
        self._dice("el 2")
        self.assertEqual(legacy.get_lead(P)["slot_date"], "2027-01-04")
        self._dice("956 555 1234")
        self.assertEqual(salidas[1:], [oferta.DIRECCION["es"]])
        self._dice("1234 Palm Blvd, Brownsville TX 78521")
        self._dice("gracias")
        lead = legacy.get_lead(P)
        self.assertEqual(len(salidas), 2)
        self.assertEqual((lead["client_phone"], lead["address"]), ("9565551234", "1234 Palm Blvd, Brownsville TX 78521"))
        self.assertEqual(lead["slot_date"], "2027-01-04")
        self.assertIn("LISTO PARA LLAMAR", legacy.CITAS.read_text(encoding="utf-8"))

    def test_si_no_quiere_no_se_insiste(self):
        salidas = self._con_facebook()
        self._enviar_oferta()
        for texto in ("ok gracias", "es mucho", "yo le aviso", "¿y el seguro?", "no doy mi número"):
            self._dice(texto)
        self.assertEqual(len(salidas), 1)
        self.assertFalse(legacy.get_lead(P)["slot_id"])

    def test_telefono_y_direccion_juntos(self):
        salidas = self._con_facebook()
        self._enviar_oferta()
        self._dice("9565551234, 1234 Palm Blvd Brownsville")
        self.assertEqual(salidas[1:], [oferta.CIERRE["es"]])
        self.assertEqual(legacy.get_lead(P)["address"], "1234 Palm Blvd Brownsville")

    def test_oferta_en_ingles(self):
        salidas = self._con_facebook()
        self.assertIn("Open times in 78521", self._enviar_oferta("hi how much for my car please"))
        self.assertIn(salidas[0], oferta.TELEFONO["en"])
        self._dice("956 555 1234, 88 Elm St Brownsville TX")
        self.assertEqual(salidas[1:], [oferta.CIERRE["en"]])

    def test_no_pide_codigo_si_ya_se_contesto_o_no_quiere(self):
        ahora = datetime(2027, 1, 4, 18, 0, tzinfo=timezone.utc)
        def pide(*mensajes):
            salidas.clear()
            msgs = [{"from": {"id": quien}, "message": texto, "created_time": (ahora - timedelta(minutes=9 - i)).isoformat()}
                    for i, (quien, texto) in enumerate(mensajes)]
            conv = {"updated_time": ahora.isoformat(), "messages": {"data": msgs[::-1]},
                    "participants": {"data": [{"id": P, "name": "Ana"}, {"id": "PAG"}]}}
            return zip_watch._ask_for_missing_zips([conv], ahora)
        salidas = self._con_facebook()
        with mock.patch.object(zip_watch, "PAGE_ID", "PAG"):
            self.assertEqual(pide((P, "Honda Civic 2015"), ("PAG", "Ahora te ayudo")), 0)
            self.assertEqual(pide((P, "Honda Civic 2015"), (P, "no gracias")), 0)
            self.assertEqual(pide((P, "Honda Civic 2015")), 1)

    def test_recordatorio_una_vez_y_solo_si_ayuda(self):
        salidas = self._con_facebook()
        ahora = datetime(2027, 1, 4, 18, 0)
        def chat(cliente, minutos=40, rol="assistant"):
            hist = [{"role": "user", "content": cliente, "at": (ahora - timedelta(minutes=minutos + 1)).isoformat()},
                    {"role": rol, "content": "¿Qué año, marca y modelo es tu vehículo?",
                     "at": (ahora - timedelta(minutes=minutos)).isoformat()}]
            legacy.upsert_lead(P, history=json.dumps(hist))
            with legacy.db() as c:
                c.execute("UPDATE leads SET updated_at=?", (ahora.isoformat(),))
        with mock.patch.object(nudge, "_arranque", ahora - timedelta(hours=3)):
            for cliente, minutos in (("lo voy a pensar", 40), ("es caro", 40), ("hola", 10), ("hola", 200)):
                chat(cliente, minutos)
                self.assertEqual(nudge.send_due_nudges(ahora), 0, (cliente, minutos))
            chat("hola", rol="agent")
            self.assertEqual(nudge.send_due_nudges(ahora), 0)
            chat("hola")
            self.assertEqual(nudge.send_due_nudges(ahora.replace(hour=8)), 0)
            self.assertEqual(nudge.send_due_nudges(ahora), 1)
            self.assertEqual(nudge.send_due_nudges(ahora + timedelta(hours=2)), 0)
        self.assertIn(salidas[0], oferta.RECORDATORIOS["carro"]["es"])

    def test_proxy_fijo_y_oculto(self):
        with mock.patch.dict(os.environ, {"SAFELITE_PROXY": "p.ejemplo.io:6969:usuario-US:clave123"}):
            url = safelite._proxy()
            self.assertEqual(url, "http://usuario-US:clave123@p.ejemplo.io:6969")
            for texto in (f"error en {url}", os.environ["SAFELITE_PROXY"]):
                self.assertNotIn("clave123", enmascarar(texto))
            with mock.patch.object(safelite, "_CurlSession") as sesion:
                safelite._sx()
                safelite._chrome()
                self.assertEqual([c.kwargs["proxy"] for c in sesion.call_args_list], [url, url])
        with mock.patch.dict(os.environ, {"SAFELITE_PROXY": ""}):
            self.assertIsNone(safelite._proxy())

    def test_clave_del_panel_no_sale_en_logs(self):
        self.assertNotIn("abcd1234", enmascarar("GET /panel?key=abcd1234 HTTP/1.1"))


if __name__ == "__main__":
    unittest.main()
