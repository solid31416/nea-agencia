"""Barbería — un número, varios barberos, contra el CRM raíz (`/api/bot/*`).

Lo que falló en el Laboratorio: pidieron a Toño y el agente dijo que no tenía
lugar. El nombre llegaba a `propose_slots`, pero no salía hacia el CRM. Aquí el
cliente es el de verdad y se mira lo que viaja por la red.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import pytest

from app.crm import CrmClient
from app.crm_brains import BrainsCrmClient
from app.prompt import _lineas_profesionales
from app.state import OfferedSlot
from app.tools import (
    ToolRuntime,
    _etiqueta_real,
    _nombrados,
    citas_que_acepto,
    cuantas_pidio,
    pide_para_varias,
    profesionales_del_contexto,
    tool_schemas,
)
from tests.conftest import CRM_CONV_ID, IDENTITY, make_ctx

BARBEROS = [
    {"id": "brb_tono", "name": "Toño barber", "description": "Fade"},
    {"id": "brb_pichi", "name": "pichibarber", "description": ""},
    {"id": "brb_tiko", "name": "tikobarber", "description": ""},
]
CONTEXTO = {"booking": {"timezone": "America/Mexico_City", "agendas": BARBEROS}}
INICIO = "2026-12-01T16:00:00.000Z"
INICIO_Z = "2026-12-01T16:00:00Z"
DIA = "mañana martes, 1 de diciembre"


def _hueco(quien: dict[str, str], otras: list[dict[str, str]] | None = None) -> dict[str, Any]:
    hueco: dict[str, Any] = {
        "startUtc": INICIO,
        "endUtc": "2026-12-01T16:30:00.000Z",
        "label": f"mar 1 dic, 10:00 con {quien['name']}",
        "dayIso": "2026-12-01",
        "dayLabel": DIA,
        "time": "10:00",
        "agenda": {"id": quien["id"], "name": quien["name"]},
    }
    if otras:
        hueco["otrasAgendas"] = [{"id": o["id"], "name": o["name"]} for o in otras]
    return hueco


class _Crm:
    """El CRM visto desde la red: anota lo que llega y contesta como el real."""

    def __init__(self) -> None:
        self.vistas: list[httpx.Request] = []
        self.reserva: httpx.Response | None = None
        self.conoce_agenda = True

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.vistas.append(request)
        tono, pichi, tiko = BARBEROS
        if request.url.path == "/api/bot/availability":
            pedido = request.url.params.get("agendaId")
            elegido = next((b for b in BARBEROS if b["id"] == pedido), None)
            hueco = _hueco(elegido) if elegido else _hueco(pichi, [tono, tiko])
            fecha = request.url.params.get("date")
            query = {"date": fecha, "status": "available"} if fecha else None
            return httpx.Response(200, json={"slots": [hueco], "query": query})
        if request.url.path == "/api/bot/bookings":
            if self.reserva is not None:
                return self.reserva
            pedido = self.cuerpo().get("agendaId") if self.conoce_agenda else None
            quien = next((b for b in BARBEROS if b["id"] == pedido), pichi)
            return httpx.Response(
                201 if request.method == "POST" else 200,
                json={
                    "bookingId": "bk_1",
                    "meetingLink": None,
                    "linkPending": False,
                    "label": f"mar 1 dic, 10:00 con {quien['name']}",
                },
            )
        return httpx.Response(200, json={})

    def cuerpo(self) -> dict[str, Any]:
        return json.loads(self.de("/api/bot/bookings")[-1].content)

    def de(self, ruta: str) -> list[httpx.Request]:
        return [r for r in self.vistas if r.url.path == ruta]


@pytest.fixture
async def escena():
    ctx = make_ctx()
    original = ctx.crm
    red = _Crm()
    cliente = CrmClient("https://crm.test", "llave-de-prueba")
    await cliente._http.aclose()
    cliente._http = httpx.AsyncClient(
        base_url="https://crm.test", transport=httpx.MockTransport(red)
    )
    ctx.crm = cliente
    conv = await ctx.store.get_or_create_conversation(IDENTITY)

    def runtime(contexto: dict[str, Any] = CONTEXTO, **extra: Any) -> ToolRuntime:
        return ToolRuntime(
            ctx, conv, CRM_CONV_ID, profesionales=profesionales_del_contexto(contexto), **extra
        )

    yield runtime, red
    await cliente._http.aclose()
    await original.aclose()


def _cita(**extra: Any) -> dict[str, Any]:
    return {"start_utc": INICIO_Z, "dia_confirmado": "sí, el martes", **extra}


@pytest.mark.parametrize("fecha", [{}, {"fecha": "2026-12-01"}])
async def test_el_barbero_pedido_si_llega_al_crm(escena, fecha):
    runtime, red = escena
    r = await runtime().execute("propose_slots", {"profesional": "Toño", **fecha})
    # La primera es la suya; con fecha sigue otra de todos (quién más puede).
    assert red.de("/api/bot/availability")[0].url.params["agendaId"] == "brb_tono"
    assert r["ok"] and r["slots"][0]["label"] == f"{DIA}, 10:00 con Toño barber"
    assert "tambien_libres" not in r["slots"][0] and "con_quien" not in r


@pytest.mark.parametrize("fecha", [{}, {"fecha": "2026-12-01"}])
async def test_sin_barbero_dice_quien_mas_esta_libre(escena, fecha):
    runtime, red = escena
    r = await runtime().execute("propose_slots", fecha)
    assert "agendaId" not in red.de("/api/bot/availability")[-1].url.params
    assert r["slots"][0]["tambien_libres"] == ["Toño barber", "tikobarber"]
    # Fuera de la etiqueta: esa se le repite al lead al confirmar.
    assert r["slots"][0]["label"] == f"{DIA}, 10:00 con pichibarber"
    assert "SÍ tiene lugar" in r["con_quien"]


async def test_aparta_con_el_elegido_sin_volver_a_consultar(escena):
    runtime, red = escena
    rt = runtime()
    await rt.execute("propose_slots", {})
    r = await rt.execute("book_session", _cita(profesional="Toño"))
    assert r["ok"] is True
    assert red.cuerpo() == {
        "conversationId": CRM_CONV_ID,
        "startUtc": INICIO_Z,
        "agendaId": "brb_tono",
    }
    assert len(red.de("/api/bot/availability")) == 1
    esperado = f"{DIA}, 10:00 con Toño barber"
    assert r["label"] == esperado
    assert rt.finalize_reply("x") == f"Listo, tu cita quedó confirmada para {esperado}. 🎉"


async def test_mueve_la_cita_con_el_elegido(escena):
    runtime, red = escena
    rt = runtime()
    await rt.execute("propose_slots", {})
    r = await rt.execute("reschedule_session", _cita(profesional="tikobarber"))
    assert red.de("/api/bot/bookings")[-1].method == "PATCH"
    assert red.cuerpo()["agendaId"] == "brb_tiko"
    assert r["label"] == f"{DIA}, 10:00 con tikobarber"


@pytest.mark.parametrize("accion", ["book_session", "reschedule_session"])
@pytest.mark.parametrize("args", [{}, {"profesional": "Carlos"}, {"profesional": "barber"}])
async def test_sin_un_barbero_claro_no_se_guarda_nada(escena, accion, args):
    runtime, red = escena
    rt = runtime()
    await rt.execute("propose_slots", {})
    r = await rt.execute(accion, _cita(**args))
    assert r["ok"] is False and r["error"] == "falta_profesional"
    assert {p["nombre"] for p in r["profesionales"]} == {b["name"] for b in BARBEROS}
    assert red.de("/api/bot/bookings") == [] and rt.booked is False


@pytest.mark.parametrize("accion", ["book_session", "reschedule_session"])
async def test_si_el_elegido_esta_ocupado_ofrece_sus_horarios(escena, accion):
    runtime, red = escena
    rt = runtime()
    await rt.execute("propose_slots", {})
    red.reserva = httpx.Response(
        409,
        json={
            "error": {"code": "slot_taken", "message": "ocupado"},
            "slots": [
                {"startUtc": "2026-12-01T17:00:00.000Z", "label": "mar 1 dic, 11:00 con Toño barber"}
            ],
        },
    )
    r = await rt.execute(accion, _cita(profesional="Toño"))
    assert r["ok"] is False and r["error"] == "slot_taken"
    assert "Toño barber no está libre" in r["detalle"] and "NO se guardó" in r["detalle"]
    assert r["slots"][0]["label"].endswith("11:00 con Toño barber")
    assert rt.booked is False and rt.finalize_reply("otra hora") == "otra hora"


async def test_confirma_con_quien_dice_el_crm_y_no_con_quien_se_pidio(escena):
    """Un CRM que no conoce `agendaId` la aparta con quien la ofreció."""
    runtime, red = escena
    red.conoce_agenda = False
    rt = runtime()
    await rt.execute("propose_slots", {})
    r = await rt.execute("book_session", _cita(profesional="Toño"))
    assert r["label"] == f"{DIA}, 10:00 con pichibarber"
    assert "Toño" not in rt.finalize_reply("x")


@pytest.mark.parametrize("agendas", [[], BARBEROS[:1]])
async def test_con_una_sola_agenda_nada_cambia(escena, agendas):
    runtime, red = escena
    rt = runtime({"booking": {"agendas": agendas}})
    await rt.execute("propose_slots", {})
    r = await rt.execute("book_session", _cita())
    assert r["ok"] is True and "agendaId" not in red.cuerpo()


def test_la_etiqueta_solo_cambia_si_el_crm_dice_con_quien():
    pros = profesionales_del_contexto(CONTEXTO)
    assert _etiqueta_real("10:00 con pichibarber", "x con Toño barber", pros) == "10:00 con Toño barber"
    assert _etiqueta_real("10:00", "x con Toño barber", pros) == "10:00 con Toño barber"
    assert _etiqueta_real("10:00 con pichibarber", None, pros) == "10:00 con pichibarber"
    assert _etiqueta_real("10:00", "mar 1 dic, 10:00", []) == "10:00"


def test_las_herramientas_y_el_prompt_lo_piden():
    por_nombre = {t["function"]["name"]: t["function"]["parameters"] for t in tool_schemas()}
    for nombre in ("book_session", "reschedule_session"):
        assert "profesional" in por_nombre[nombre]["properties"]
        # Con una sola agenda no existe: no puede ser obligatorio en el esquema.
        assert "profesional" not in por_nombre[nombre]["required"]
    lineas = " ".join(_lineas_profesionales(CONTEXTO))
    assert "tambien_libres" in lineas and "manda siempre `profesional`" in lineas


def test_el_cliente_cloud_no_lo_manda_al_reservar():
    assert CrmClient.supports_booking_agenda is True
    assert BrainsCrmClient.supports_booking_agenda is False


# — El barbero pedido está ocupado a esa hora y otro no (dic 2026) —

TRES_Z = "2026-12-01T21:00:00Z"


def _a_las(hora: str, utc: str, quien: dict[str, str], otras: list[dict[str, str]] | None = None):
    h = _hueco(quien, otras)
    h.update(startUtc=utc, label=f"mar 1 dic, {hora} con {quien['name']}", time=hora)
    return h


def _agenda_con_tono_ocupado_a_las_3(red: _Crm, monkeypatch, suyos: bool = True) -> None:
    """Toño: libre a las 2:30. A las 3 solo pueden pichi y tiko."""
    tono, pichi, tiko = BARBEROS
    original = _Crm.__call__

    def responde(self: _Crm, request: httpx.Request) -> httpx.Response:
        if request.url.path != "/api/bot/availability":
            return original(self, request)
        self.vistas.append(request)
        fecha = request.url.params.get("date")
        a_230 = _a_las("2:30 pm", "2026-12-01T20:30:00.000Z", tono)
        if request.url.params.get("agendaId") == tono["id"]:
            slots = [a_230] if suyos else []
            estado = "available" if suyos else "full"
        else:
            slots = [*([a_230] if suyos else []), _a_las("3:00 pm", TRES_Z, pichi, [tiko])]
            estado = "available"
        return httpx.Response(200, json={"slots": slots, "query": {"date": fecha, "status": estado}})

    monkeypatch.setattr(_Crm, "__call__", responde)


async def test_ocupado_a_esa_hora_dice_quien_si_puede(escena, monkeypatch):
    runtime, red = escena
    _agenda_con_tono_ocupado_a_las_3(red, monkeypatch)
    r = await runtime().execute("propose_slots", {"profesional": "Toño", "fecha": "2026-12-01"})
    assert [s["label"] for s in r["slots"]] == [f"{DIA}, 2:30 pm con Toño barber"]
    assert r["ocupado_pero_con_otro"] == [
        {"start_utc": TRES_Z, "label": f"{DIA}, 3:00 pm con pichibarber", "tambien_libres": ["tikobarber"]}
    ]
    assert "Toño barber está ocupado" in r["si_pidio_una_de_esas_horas"]
    # La de todos va al final: el CRM solo deja reservable la última.
    assert "agendaId" not in red.de("/api/bot/availability")[-1].url.params


@pytest.mark.parametrize("quien,agenda", [("pichibarber", "brb_pichi"), ("tikobarber", "brb_tiko")])
async def test_esa_hora_con_el_otro_se_aparta_sin_volver_a_consultar(
    escena, monkeypatch, quien, agenda
):
    runtime, red = escena
    _agenda_con_tono_ocupado_a_las_3(red, monkeypatch)
    rt = runtime()
    await rt.execute("propose_slots", {"profesional": "Toño", "fecha": "2026-12-01"})
    r = await rt.execute("book_session", {**_cita(profesional=quien), "start_utc": TRES_Z})
    assert r["ok"] is True and red.cuerpo()["agendaId"] == agenda
    assert len(red.de("/api/bot/availability")) == 2


async def test_dia_lleno_para_el_pedido_pero_no_para_los_demas(escena, monkeypatch):
    runtime, red = escena
    _agenda_con_tono_ocupado_a_las_3(red, monkeypatch, suyos=False)
    r = await runtime().execute("propose_slots", {"profesional": "Toño", "fecha": "2026-12-01"})
    assert r["ok"] is True and r["horas_libres"] == []
    assert r["ocupado_pero_con_otro"][0]["label"].endswith("3:00 pm con pichibarber")


async def test_si_falla_la_segunda_consulta_quedan_sus_horas(escena, monkeypatch):
    runtime, red = escena
    original = _Crm.__call__

    def responde(self: _Crm, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/bot/availability" and "agendaId" not in request.url.params:
            return httpx.Response(500)
        return original(self, request)

    monkeypatch.setattr(_Crm, "__call__", responde)
    r = await runtime().execute("propose_slots", {"profesional": "Toño", "fecha": "2026-12-01"})
    assert r["ok"] is True and r["slots"] and "ocupado_pero_con_otro" not in r


# — Se aparta con quien el lead aceptó, no con el de la etiqueta —


@pytest.mark.parametrize("accion", ["book_session", "reschedule_session"])
async def test_no_se_aparta_con_otro_del_que_acepto(escena, accion):
    runtime, red = escena
    rt = runtime(
        ultimo_de_nea="Entonces te aparto el martes a las 10 con Toño, ¿va? 😊",
        respuesta="Sí, apártala",
    )
    await rt.execute("propose_slots", {})
    r = await rt.execute(accion, _cita(profesional="pichibarber"))
    assert r["ok"] is False and r["error"] == "no_es_con_quien_acepto"
    assert "Toño barber" in r["detalle"]
    assert red.de("/api/bot/bookings") == [] and rt.booked is False
    r = await rt.execute(accion, _cita(profesional="Toño"))
    assert r["ok"] is True and red.cuerpo()["agendaId"] == "brb_tono"


@pytest.mark.parametrize(
    "nea,lead",
    [
        # Nombró a varios: cuál eligió lo entiende el modelo.
        ("¿Te aparto con Toño o con pichibarber?", "La primera"),
        ("Toño está ocupado, pero pichibarber sí puede. ¿Te la aparto con él?", "Sí"),
        # El lead pidió a otro al contestar.
        ("¿Te aparto a las 10 con Toño?", "Mejor con pichibarber"),
        # La pregunta manda sobre lo demás del mensaje.
        ("Toño está ocupado. ¿Te aparto con pichibarber?", "Sí"),
        # No se sabe qué le contestó, o no se nombró a nadie.
        (None, None),
        ("¿Te aparto a las 10?", "Sí"),
    ],
)
async def test_si_hay_duda_el_candado_no_estorba(escena, nea, lead):
    runtime, red = escena
    rt = runtime(ultimo_de_nea=nea, respuesta=lead)
    await rt.execute("propose_slots", {})
    r = await rt.execute("book_session", _cita(profesional="pichibarber"))
    assert r["ok"] is True and red.cuerpo()["agendaId"] == "brb_pichi"


def test_demo_1_no_se_confunde_con_demo_10():
    demos = [{"id": str(n), "name": f"Demo {n}"} for n in (1, 2, 10)]
    assert [p["id"] for p in _nombrados("¿te aparto con Demo 10?", demos)] == ["10"]
    assert [p["id"] for p in _nombrados("*Demo 1*, ¿va?", demos)] == ["1"]
    assert _nombrados("la demo está lista", demos) == []


# — Dos citas en el mismo mensaje, y mover la que ya tiene (dic 2026) —

CONFIRMADA = (
    "Listo, tu cita quedó confirmada para martes, 1 de diciembre, 10:00 con Toño barber. 🎉"
    "\n\nUna pregunta rápida: ¿cada cuánto te cortas el cabello?"
)


async def test_aparta_las_dos_en_el_mismo_turno(escena):
    runtime, red = escena
    rt = runtime(
        ultimo_de_nea="¿Te aparto a ti con Toño y a tu hijo con pichibarber?",
        respuesta="Sí, aparta las dos",
    )
    r = await rt.execute("propose_slots", {})
    assert "reparte tú" in r["si_son_varias_personas"]
    r = await rt.execute("book_session", _cita(profesional="Toño"))
    assert r["ok"] and "para_quien" in r["si_pidio_para_otra_persona"]
    # Con el mismo a la misma hora, no: una persona no atiende a dos.
    r = await rt.execute("book_session", _cita(profesional="Toño", para_quien="hijo"))
    assert r["error"] == "ya_ocupado_por_la_otra"
    r = await rt.execute("book_session", _cita(profesional="pichibarber", para_quien="hijo"))
    assert r["ok"] and red.cuerpo()["agendaId"] == "brb_pichi"
    assert len(red.de("/api/bot/bookings")) == 2 and len(red.de("/api/bot/availability")) == 1
    texto = rt.finalize_reply("x")
    assert texto.startswith("Listo, tu cita quedó confirmada para ") and "con Toño barber" in texto
    assert "\n\nY la de hijo quedó confirmada para " in texto and "con pichibarber. 🎉" in texto


@pytest.mark.parametrize(
    "nea,lead",
    [
        (CONFIRMADA, "Mi hijo se llama Mario"),
        ("¿Te aparto a las 10 con Toño?", "Sí, con el que pueda"),
        ("¿Te aparto a las 10 con Toño?", "Sí, con quien sea"),
        ("¿Te aparto a las 10 con Toño?", "Sí, me da igual con quién"),
    ],
)
async def test_el_candado_no_confunde_una_confirmacion_ni_un_me_da_igual(escena, nea, lead):
    runtime, red = escena
    rt = runtime(ultimo_de_nea=nea, respuesta=lead)
    await rt.execute("propose_slots", {})
    r = await rt.execute("book_session", _cita(profesional="pichibarber", para_quien="hijo"))
    assert r["ok"] is True and red.cuerpo()["agendaId"] == "brb_pichi"


def _con_cita(runtime, lead: str, **extra: Any) -> ToolRuntime:
    cita = {
        "label": "martes, 1 de diciembre, 2:30 pm con Toño barber",
        "inicio": datetime(2026, 12, 1, 20, 30, tzinfo=timezone.utc),
        "para_quien": None,
    }
    return runtime(citas=[cita], ultimo_de_nea=CONFIRMADA, respuesta=lead, **extra)


async def test_otra_hora_para_su_cita_se_consulta_antes_de_contestar(escena, monkeypatch):
    runtime, red = escena
    _agenda_con_tono_ocupado_a_las_3(red, monkeypatch)
    r = await _con_cita(runtime, "Oye, mejor cámbiamela a las 3").horarios_para_mover()
    primera = red.de("/api/bot/availability")[0].url.params
    assert primera["date"] == "2026-12-01" and primera["agendaId"] == "brb_tono"
    assert r["ocupado_pero_con_otro"][0]["label"].endswith("3:00 pm con pichibarber")


@pytest.mark.parametrize(
    "lead",
    [
        "Mejor el jueves a las 4",  # dijo otro día
        "Gracias",
        "Entonces a las 2:30, ¿verdad?",  # la que ya tiene
    ],
)
async def test_si_no_pide_otra_hora_de_ese_dia_no_consulta(escena, lead):
    runtime, red = escena
    assert await _con_cita(runtime, lead).horarios_para_mover() is None
    assert red.de("/api/bot/availability") == []


async def test_sin_fecha_se_consulta_el_dia_de_su_cita_y_no_hoy(escena, monkeypatch):
    runtime, red = escena
    _agenda_con_tono_ocupado_a_las_3(red, monkeypatch)
    rt = _con_cita(runtime, "Sí, a las 3 con el que pueda")
    r = await rt.execute("propose_slots", {"profesional": "Toño"})
    assert r["fecha"] == "2026-12-01"
    # Ya está ofrecida: no se vuelve a consultar ni se pisa la oferta.
    assert await rt.horarios_para_mover() is None


async def test_si_hablan_de_otro_dia_no_se_cambia_al_de_su_cita(escena):
    runtime, red = escena
    rt = _con_cita(runtime, "Va, a las 4")
    rt.citas[0]["inicio"] = datetime(2026, 12, 3, 20, 30, tzinfo=timezone.utc)
    rt._respuesta = "dame opciones"
    await rt.execute("propose_slots", {})  # ofrece el martes 1
    antes = len(red.vistas)
    rt._respuesta = "Va, a las 4"
    assert await rt.horarios_para_mover() is None and len(red.vistas) == antes


# — Tres personas, y que nunca falte una sin decirlo (dic 2026) —

LAS_TRES = {"ultimo_de_nea": "Hay lugar para los tres. ¿Te aparto las tres citas?", "respuesta": "Sí, aparta las tres"}


async def test_aparta_las_tres_en_el_mismo_turno(escena):
    runtime, red = escena
    rt = runtime(**LAS_TRES)
    await rt.execute("propose_slots", {})
    r = await rt.execute("book_session", _cita(profesional="Toño"))
    assert "quedan: pichibarber, tikobarber" in r["si_pidio_para_otra_persona"]
    assert (await rt.execute("book_session", _cita(profesional="pichibarber", para_quien="papá")))["ok"]
    assert rt.faltan_por_apartar == 1 and "⚠️ Me faltó una por apartar." in rt.finalize_reply("x")
    assert (await rt.execute("book_session", _cita(profesional="tikobarber", para_quien="hermano")))["ok"]
    assert rt.faltan_por_apartar == 0 and "⚠️" not in rt.finalize_reply("x")
    assert len(red.de("/api/bot/bookings")) == 3


@pytest.mark.parametrize(
    "nea,lead,cuantas",
    [
        ("¿Te aparto las dos citas así?", "Sí", 2),
        ("¿Te las aparto así?", "Sí, aparta las dos", 2),
        ("¿Te aparto las tres citas?", "Solo la mía", 0),
        ("Los dos están libres a las 3. ¿Con quién te aparto?", "Con Toño", 0),
        ("¿A qué hora?", "Apártame a las dos", 0),
        ("¿A qué hora?", "Agéndame a las 3", 0),
        ("⚠️ Me faltaron 2 por apartar. ¿Para quién es y a qué hora te reviso?", "Para mi hermano a las 4", 0),
        (None, None, 0),
    ],
)
def test_cuantas_citas_acepto(nea, lead, cuantas):
    assert citas_que_acepto(nea, lead) == cuantas


@pytest.mark.parametrize(
    "texto,varias",
    [
        ("Quiero cita para mí a las 11 y para mi hijo a las 11:30, los dos con Toño", True),
        ("Somos tres, mi papá, mi hermano y yo", True),
        ("Quiero dos cortes el lunes", True),
        ("mi esposo y yo queremos corte", True),
        ("Quiero un corte el lunes a las 3 con Toño", False),
        ("Un corte para mi hijo el lunes", False),
        ("Una cita para mí, y de preferencia para el lunes", False),
        ("Apártame a las dos", False),
        ("Mi hijo se llama Mario", False),
    ],
)
def test_pide_para_varias(texto, varias):
    assert pide_para_varias(texto) is varias


async def test_si_pide_varias_de_una_vez_no_aparta_solo_la_primera(escena):
    runtime, red = escena
    pide = "Quiero cita el martes para mí a las 10 y para mi hijo a las 11"
    rt = runtime(dijo=pide)
    await rt.execute("propose_slots", {})
    r = await rt.execute("book_session", _cita(profesional="Toño"))
    assert r["error"] == "confirma_todas_antes" and red.de("/api/bot/bookings") == []
    # Ya se le preguntó y lo repite al aceptar: se apartan.
    rt = runtime(dijo=pide, respuesta=pide, ultimo_de_nea="¿Te aparto las dos citas?")
    await rt.execute("propose_slots", {})
    assert (await rt.execute("book_session", _cita(profesional="Toño")))["ok"]


# — La hora que aceptó, no la de al lado (dic 2026) —


@pytest.mark.parametrize("accion", ["book_session", "reschedule_session"])
@pytest.mark.parametrize(
    "nea,lead,pasa",
    [
        ("¿Te aparto el martes a las 11:00 am?", "Sí, apártala", False),
        ("¿Te aparto las tres citas a las 11?", "Sí, aparta las tres", False),
        ("¿Te aparto a las 11?", "Mejor a las 10", True),
        ("¿Te aparto a las 11?", "Sí, salgo a las 2", False),
        ("¿Te aparto a las 9 y media?", "Sí", False),
        ("¿Te aparto a las 10:00 am?", "Sí", True),
        ("Tu cita es a las 11. ¿Te la paso a las 10?", "Sí", True),
        ("Cerramos a las 8. ¿Te aparto la primera?", "Sí", True),
        ("¿Te aparto la primera?", "Sí", True),
        (None, None, True),
    ],
)
async def test_no_aparta_una_hora_que_nadie_nombro(escena, accion, nea, lead, pasa):
    runtime, red = escena
    await runtime().execute("propose_slots", {})
    rt = runtime(ultimo_de_nea=nea, respuesta=lead)
    r = await rt.execute(accion, _cita(profesional="Toño"))
    assert r["ok"] is pasa, r
    if not pasa:
        assert r["error"] == "no_es_la_hora_que_acepto" and r["slots"] == []
        assert red.de("/api/bot/bookings") == []


async def test_diez_y_media_no_son_las_10(escena):
    runtime, _ = escena
    await runtime().execute("propose_slots", {})
    r = await runtime(dijo="Quiero el martes a las 10 y media").execute("book_session", _cita(profesional="Toño"))
    assert r["ok"] is True  # 10:30 no se ofreció: lo decide el modelo, no el candado


# — Son más personas que barberos: no falta la del propio cliente (dic 2026) —

SOMOS_CUATRO = {
    "ultimo_de_nea": "Serían tres a las 10 y el cuarto a las 10:30 con tikobarber. ¿Te los aparto así?",
    "respuesta": "Sí, así está bien, apártalas",
    "pidio": 4,
}


async def test_varias_personas_no_es_aceptar_a_un_solo_barbero(escena):
    runtime, red = escena
    rt = runtime(**SOMOS_CUATRO)
    await rt.execute("propose_slots", {})
    assert (await rt.execute("book_session", _cita(profesional="pichibarber", para_quien="papá")))["ok"]
    # La del cliente va al final y sin decir para quién: el CRM la tomaba por repetida.
    assert (await rt.execute("book_session", _cita(profesional="Toño")))["ok"]
    cuerpos = [json.loads(r.content) for r in red.de("/api/bot/bookings")]
    assert [c.get("paraQuien") for c in cuerpos] == ["papá", "cliente"]
    assert "de cliente" not in rt.finalize_reply("x")
    assert rt.faltan_por_apartar == 2 and "⚠️ Me faltaron 2 por apartar." in rt.finalize_reply("x")
    assert "papá" in rt.pide_las_que_faltan() and "el cliente:" in rt.pide_las_que_faltan()


async def test_con_una_sola_persona_el_candado_del_barbero_sigue(escena):
    runtime, red = escena
    rt = runtime(**{**SOMOS_CUATRO, "pidio": 0, "respuesta": "Sí, apártala"})
    await rt.execute("propose_slots", {})
    r = await rt.execute("book_session", _cita(profesional="Toño"))
    assert r["error"] == "no_es_con_quien_acepto" and red.de("/api/bot/bookings") == []


YA = ("assistant", "✅ *Tus citas quedaron confirmadas*")


@pytest.mark.parametrize(
    "mensajes,n",
    [
        ([("user", "Somos cuatro, mi papá, mis dos hermanos y yo"), ("assistant", "¿Así?"), ("user", "Sí, apártalas")], 4),
        ([("user", "Somos 4"), ("user", "Mejor a las 12")], 4),
        ([("user", "Somos cuatro"), ("user", "Mejor solo mi papá")], 0),
        ([("user", "Somos tres pero solo dos se cortan")], 0),
        ([("user", "Somos cuatro"), ("user", "Mejor para mí y para mi papá")], 0),
        ([("user", "¿Cuánto cuestan dos cortes?"), ("user", "Quiero uno el lunes")], 0),
        ([("user", "Somos cuatro"), YA, ("user", "Gracias")], 0),
        ([("user", "Somos cuatro"), YA, ("user", "Sí, las cuatro")], 4),
        ([("user", "Somos cuatro"), YA, ("user", "¿A las cuatro abren?")], 0),
        ([("user", "Somos cuatro"), YA, ("user", "Las tres")], 0),
        ([("user", "Quiero un corte a las cuatro")], 0),
        ([], 0),
    ],
)
def test_para_cuantas_pidio(mensajes, n):
    assert cuantas_pidio(mensajes) == n


async def test_si_insiste_en_que_eran_cuatro_se_le_dice_que_falta(escena):
    runtime, _ = escena
    tres = [{"label": DIA, "para_quien": q, "inicio": None} for q in ("papá", "hermano 1", "hermano 2")]
    insiste = {"ultimo_de_nea": YA[1], "respuesta": "Sí, las cuatro", "pidio": 4}
    aviso = runtime(citas=tres, **insiste).aviso_si_insiste()
    assert aviso and "Me faltó una por apartar" in aviso
    assert runtime(citas=[*tres, {**tres[0], "para_quien": None}], **insiste).aviso_si_insiste() is None
    assert runtime(citas=tres, **{**insiste, "respuesta": "Gracias"}).aviso_si_insiste() is None


async def test_si_la_hora_y_el_start_utc_no_cuadran_manda_la_hora(escena):
    runtime, red = escena
    rt = runtime()
    await rt.execute("propose_slots", {})
    [ofrecido, *_] = await rt._ctx.store.get_offered_slots(rt._conv.id)
    otro = OfferedSlot(
        conversation_id=rt._conv.id,
        start_utc=ofrecido.start_utc + timedelta(minutes=30),
        end_utc=None,
        label=f"{DIA}, 10:30 con pichibarber",
    )
    await rt._ctx.store.replace_offered_slots(rt._conv.id, [ofrecido, otro])
    mal = {**_cita(profesional="Toño"), "start_utc": otro.start_utc.isoformat()}
    # Sin hora, o con una que no se ofreció, queda el que mandó.
    for hora in ({}, {"hora": "7:00 pm"}, {"hora": "10:30 am"}):
        chosen, error = await rt._resolve_offered({**mal, **hora}, "reschedule_session")
        assert error is None and chosen.label == otro.label
    assert (await rt.execute("book_session", {**mal, "hora": "10:00 am"}))["ok"]
    assert json.loads(red.de("/api/bot/bookings")[0].content)["startUtc"] == INICIO_Z


async def test_la_segunda_sin_decir_para_quien_lo_pide_y_no_se_cuenta_doble(escena):
    runtime, red = escena
    rt = runtime(ultimo_de_nea="¿Te aparto las dos citas a las 10?", respuesta="Sí, aparta las dos", citas=[])
    await rt.execute("propose_slots", {})
    assert (await rt.execute("book_session", _cita(profesional="Toño")))["ok"]
    r = await rt.execute("book_session", _cita(profesional="pichibarber"))
    assert r["error"] == "falta_para_quien" and len(red.de("/api/bot/bookings")) == 1
    # Un 409 del CRM deja en `citas` la recién apartada: sigue faltando una.
    rt.citas = [{"label": DIA, "para_quien": None, "inicio": None}]
    assert rt.faltan_por_apartar == 1 and "⚠️ Me faltó una" in rt.finalize_reply("x")
    assert (await rt.execute("book_session", _cita(profesional="pichibarber", para_quien="hijo")))["ok"]
    assert rt.faltan_por_apartar == 0


async def test_si_son_varios_y_no_dice_con_quien_nea_los_reparte(escena):
    runtime, red = escena
    rt = runtime(**SOMOS_CUATRO)
    await rt.execute("propose_slots", {})
    for quien in ("cliente", "papá", "hermano 1"):
        assert (await rt.execute("book_session", _cita(para_quien=quien)))["ok"]
    cuerpos = [json.loads(r.content) for r in red.de("/api/bot/bookings")]
    # Primero el que Nea nombró en la pregunta; nunca dos con el mismo.
    assert cuerpos[0]["agendaId"] == "brb_tiko" and len({c["agendaId"] for c in cuerpos}) == 3
    # El cuarto ya no cabe a esa hora.
    r = await rt.execute("book_session", _cita(para_quien="hermano 2"))
    assert r["error"] == "falta_profesional"
    r = await rt.execute("book_session", _cita(para_quien="hermano 2", profesional="Toño"))
    assert r["error"] == "ya_ocupado_por_la_otra" and "ya no queda nadie" in r["detalle"]
    assert len(red.de("/api/bot/bookings")) == 3


async def test_una_sola_persona_sin_decir_con_quien_se_le_pregunta(escena):
    runtime, red = escena
    rt = runtime()
    await rt.execute("propose_slots", {})
    assert (await rt.execute("book_session", _cita()))["error"] == "falta_profesional"
    assert red.de("/api/bot/bookings") == []


@pytest.mark.parametrize(
    "nea,pasa",
    [(None, False), ("¡Hola! ¿En qué te ayudo?", False), ("¿Te aparto a las 10:00 con Toño?", True), ("Hay a las 10 y 11", True)],
)
async def test_no_aparta_un_horario_que_el_lead_no_ha_visto(escena, nea, pasa):
    runtime, red = escena
    rt = runtime(dijo="Quiero un corte el martes a las 10 con Toño", ultimo_de_nea=nea)
    await rt.execute("propose_slots", {})
    r = await rt.execute("book_session", _cita(profesional="Toño"))
    assert r["ok"] is pasa and (pasa or r["error"] == "confirma_antes")
    assert len(red.de("/api/bot/bookings")) == int(pasa)


@pytest.mark.parametrize(
    "dichos,quedan",
    [
        (("hermano", "mi hermano"), ["hermano", "mi hermano 2"]),
        (("hermano 1", "hermano 2"), ["hermano 1", "hermano 2"]),
    ],
)
async def test_dos_hermanos_son_dos_personas(escena, dichos, quedan):
    runtime, red = escena
    rt = runtime(**{**SOMOS_CUATRO, "pidio": 3})
    await rt.execute("propose_slots", {})
    for quien in ("cliente", *dichos):
        assert (await rt.execute("book_session", _cita(para_quien=quien)))["ok"]
    cuerpos = [json.loads(r.content) for r in red.de("/api/bot/bookings")]
    assert [c["paraQuien"] for c in cuerpos] == ["cliente", *quedan]
    # Ya están las tres: otra igual no se inventa, la para el CRM.
    r = await rt.execute("book_session", _cita(para_quien="cliente"))
    assert r["error"] == "falta_para_quien"


SUYAS = [
    {"label": f"{DIA}, 10:00 con Toño barber", "para_quien": None, "inicio": None},
    {"label": f"{DIA}, 10:00 con tikobarber", "para_quien": "hijo", "inicio": None},
]


@pytest.mark.parametrize(
    "citas,para,lead,quien",
    [
        (SUYAS, "mi hijo", "La de mi hijo pásala a las 12", "tikobarber"),
        (SUYAS, "cliente", "La mía pásala a las 12", "Toño barber"),
        (SUYAS[:1], None, "Mejor a las 12", "Toño barber"),
        (SUYAS[:1], None, "Mejor a las 12 con pichibarber", "pichibarber"),
        (SUYAS, "primo", "La de mi primo a las 12", None),
        ([], None, "Mejor a las 12", None),
    ],
)
async def test_al_mover_sin_decir_con_quien_se_queda_con_el_suyo(escena, citas, para, lead, quien):
    runtime, _ = escena
    rt = runtime(citas=citas, respuesta=lead, ultimo_de_nea="¿Te ayudo en algo más?")
    quedo = rt._con_quien_la_tiene({"para_quien": para} if para else {})
    assert (quedo and quedo["name"]) == quien


async def test_un_grupo_no_se_pasa_al_equipo_sin_ver_la_agenda(escena):
    runtime, _ = escena
    grupo = "Somos cuatro, queremos corte el martes a las 10"
    rt = runtime(dijo=grupo, pidio=4)
    assert (await rt.execute("handoff", {"reason": "grupo"}))["error"] == "los_apartas_tu"
    assert rt.handoff_reason is None
    # Si de verdad no puede, a la segunda sí.
    assert (await rt.execute("handoff", {"reason": "grupo"}))["ok"] and rt.handoff_reason == "grupo"
    for dijo, pidio in ((grupo + ", quiero hablar con una persona", 4), ("Tengo una queja", 0)):
        rt = runtime(dijo=dijo, pidio=pidio)
        assert (await rt.execute("handoff", {}))["ok"] and rt.handoff_reason


@pytest.mark.parametrize(
    "lead,aplica",
    [
        ("¿Y a esa misma hora con otro barbero?", True),
        ("a esa hora no hay alguien más?", True),
        ("¿A las 4 puede otro barbero?", True),
        ("¿Y con otro barbero?", False),  # no dijo que a esa hora
        ("¿A las 4 o a las 5 con otro barbero?", False),
        ("Sí, a esa hora está bien", False),
        ("¿A esa hora con otro barbero para mí y para mi hijo?", False),
        (None, False),
    ],
)
async def test_si_pregunta_por_otro_a_esa_hora_se_le_ofrece_solo_esa(escena, lead, aplica):
    runtime, _ = escena
    nota = runtime(respuesta=lead, dijo=lead).nota_de_otro_a_esa_hora()
    assert (nota is not None) is aplica
    if nota:
        assert "UNA sola opción" in nota


@pytest.mark.parametrize(
    "texto,queda",
    [
        ("¡Esa ya te la dije! 😊 A las 4:00 pm puede Demo 3. ¿Te la aparto?", "A las 4:00 pm puede Demo 3. ¿Te la aparto?"),
        ("Como ya te dije. Cerramos a las 8.", "Cerramos a las 8."),
        ("Ya te lo había dicho, abrimos a las 10.", "Ya te lo había dicho, abrimos a las 10."),
        ("¡Ya te la aparté! Te esperamos.", "¡Ya te la aparté! Te esperamos."),
        ("¡Ya te dije!", "¡Ya te dije!"),
    ],
)
def test_no_le_reclama_que_ya_se_lo_dijo(texto, queda):
    from app.tools import sin_ya_te_dije

    assert sin_ya_te_dije(texto) == queda
