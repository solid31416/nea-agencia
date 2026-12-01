"""Barbería — un número, varios barberos, contra el CRM raíz (`/api/bot/*`).

Lo que falló en el Laboratorio: pidieron a Toño y el agente dijo que no tenía
lugar. El nombre llegaba a `propose_slots`, pero no salía hacia el CRM. Aquí el
cliente es el de verdad y se mira lo que viaja por la red.
"""
from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from app.crm import CrmClient
from app.crm_brains import BrainsCrmClient
from app.prompt import _lineas_profesionales
from app.tools import (
    ToolRuntime,
    _etiqueta_real,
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

    def runtime(contexto: dict[str, Any] = CONTEXTO) -> ToolRuntime:
        return ToolRuntime(
            ctx, conv, CRM_CONV_ID, profesionales=profesionales_del_contexto(contexto)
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
    assert red.de("/api/bot/availability")[-1].url.params["agendaId"] == "brb_tono"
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
