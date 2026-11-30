"""Barbería — lo que se le dice al lead de sus citas sale del CRM (app/citas.py).

Los dos rojos del Laboratorio del 30 nov 2026:

- «Cambia su cita»: la cita se movió al martes a las 10:00 y, al siguiente
  «Sí, cámbiala», el agente dijo «14:30, corte y barba».
- «Otra cita para su hijo»: cada «sí» de más apartó otra cita igual.

Las frases son las de esas conversaciones, las malas y las buenas.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import pytest

from app import turn
from app.citas import cita_equivocada, citas_del_contexto, texto_de_citas
from app.crm import CrmClient
from app.crm_brains import BrainsCrmClient
from app.dispatch import _procesar
from app.ensayo import CrmDeEnsayo
from app.llm import LlmExhausted, LlmReply, ToolCall
from app.prompt import _booking_lines
from app.tools import ToolRuntime, profesionales_del_contexto
from app.turn import ACUSE_TRASPASO
from tests.conftest import CRM_CONV_ID, IDENTITY, crm_context, make_ctx

TZ = ZoneInfo("America/Mexico_City")
# Lunes 30 de noviembre de 2026, 13:10 en CDMX.
AHORA = datetime(2026, 11, 30, 19, 10, tzinfo=timezone.utc)
AGENDAS = [
    {"id": "brb_tono", "name": "Toño barber", "description": ""},
    {"id": "brb_pichi", "name": "pichibarber", "description": ""},
    {"id": "brb_tiko", "name": "tikobarber", "description": ""},
]
MARTES_10 = {
    "id": "bk_1",
    "status": "agendada",
    "startUtc": "2026-12-01T16:00:00.000Z",
    "label": "mañana martes, 1 de diciembre, 10:00 con pichibarber",
    "meetingLink": None,
    "linkPending": False,
}
HOY_1430 = {
    **MARTES_10,
    "startUtc": "2026-11-30T20:30:00.000Z",
    "label": "hoy lunes, 30 de noviembre, 14:30 con pichibarber",
}
HIJO_1500 = {
    **MARTES_10,
    "id": "bk_2",
    "startUtc": "2026-11-30T21:00:00.000Z",
    "label": "hoy lunes, 30 de noviembre, 15:00 con Toño barber",
    "paraQuien": "hijo",
}
INVENTADA = (
    "Va, listo: mañana martes, 1 de diciembre, 14:30, corte y barba con "
    "pichibarber. Te espera ese día 💈"
)


def _contexto(*citas: dict[str, Any]) -> dict[str, Any]:
    booking: dict[str, Any] = {
        "timezone": "America/Mexico_City",
        "next": citas[0] if citas else None,
        "unresolved": None,
        "lastClosed": None,
        "agendas": AGENDAS,
    }
    if len(citas) > 1:
        booking["upcoming"] = list(citas)
    return {"booking": booking}


def _mal(texto: str, *citas: dict[str, Any], ofrecidos: tuple[datetime, ...] = ()) -> bool:
    contexto = _contexto(*citas)
    return cita_equivocada(
        texto,
        citas_del_contexto(contexto) or [],
        profesionales=profesionales_del_contexto(contexto),
        tz=TZ,
        ahora=AHORA,
        ofrecidos=ofrecidos,
    )


# --- Qué frases no pueden salir ---------------------------------------------


@pytest.mark.parametrize(
    "texto",
    [
        INVENTADA,
        "Tu cita quedó confirmada para mañana a las 14:30.",
        "Sigue en pie: mañana a las 2:30 p.m. con pichibarber.",
        "Listo, nos vemos mañana a las 4 de la tarde.",
        # La hora está bien, pero no el día o el barbero.
        "Listo, te esperamos hoy a las 10:00.",
        "Tu cita sigue en pie: miércoles 2 de diciembre, 10:00.",
        "Te esperamos el martes 8 a las 10:00.",
        "Tu cita sigue en pie: mañana a las 10:00 con Toño.",
        "Tu cita es mañana a las 10:00 con tikobarber.",
        # Solo el día, sin hora.
        "Listo, te esperamos el miércoles.",
        # Da por hecha «una» cita sin decir cuál: puede ser otra.
        "¡Listo! Tu cita quedó agendada 💈",
    ],
)
def test_lo_que_no_coincide_con_la_agenda_se_detecta(texto):
    assert _mal(texto, MARTES_10)


@pytest.mark.parametrize(
    "texto",
    [
        "Listo, quedó movida: mañana martes 1 de diciembre a las 10:00 con pichibarber. Te esperamos 💈",
        "Tu cita sigue en pie mañana a las 10:00 a.m. con pichibarber.",
        "Tu cita ya está confirmada: mañana a las 10 de la mañana.",
        "Sigue en pie, mañana en la mañana: 10:00 con pichibarber. Esperamos 10 minutos.",
        # Ofrecer, preguntar o decir a qué hora se abre no es afirmar una cita.
        "Claro, la muevo. Lo más pronto que hay con pichibarber otro día:\n\n"
        "- Miércoles 2 de diciembre, 10:30 con Toño barber\n\n¿Te va alguna?",
        "Listo, hoy abrimos de 10:00 a 20:00.",
        "Listo. ¿La cambio a hoy a las 16:00 con Toño?",
        "Tu cita sigue igual. Si quieres, hoy hay lugar a las 16:00 con Toño.",
        "Listo, el corte cuesta $200 y dura 30 minutos.",
        "Claro, con gusto 😊",
    ],
)
def test_lo_que_esta_bien_sale_como_esta(texto):
    assert not _mal(texto, MARTES_10)


def test_frases_buenas_del_laboratorio():
    assert not _mal(
        "Va, apuntada: hoy lunes 30 de noviembre, 14:30, corte con pichibarber. Te esperamos "
        "con 10 minutos de margen — si se complica, avísanos con 2 horas para moverla. 💈",
        HOY_1430,
    )
    assert not _mal(
        "¡Va! Ya está agendada: hoy lunes, 30 de noviembre, 14:30 con pichibarber. Tu corte, "
        "$200. Esperamos 10 minutos, si llegas más tarde tal vez haya que cambiarla. 💈",
        HOY_1430,
    )


def test_con_dos_citas_cada_hora_se_compara_con_la_suya():
    bien = (
        "La cita de tu hijo ya quedó apartada: hoy lunes 30 de noviembre, 15:00 con Toño. "
        "Y la tuya sigue en pie a las 14:30 con pichibarber. ¡Nos vemos en un rato! ✂️"
    )
    assert not _mal(bien, HOY_1430, HIJO_1500)
    # Cruzar el barbero de una con la hora de la otra también es decirla mal.
    assert _mal("La tuya sigue en pie a las 14:30 con Toño.", HOY_1430, HIJO_1500)
    assert _mal(bien, HOY_1430)  # si la del hijo no existe


def test_los_horarios_por_elegir_son_oferta_solo_si_pregunta():
    tarde = datetime(2026, 11, 30, 22, 0, tzinfo=timezone.utc)  # 16:00
    oferta = "Va, listo: 16:00 con tikobarber. ¿Te la cambio?"
    assert not _mal(oferta, MARTES_10, ofrecidos=(tarde,))
    assert _mal("Va, listo: 16:00 con tikobarber.", MARTES_10, ofrecidos=(tarde,))
    # Su hora también está libre con otro barbero: sigue siendo la de su cita.
    diez = (datetime(2026, 12, 1, 16, 0, tzinfo=timezone.utc),)
    suya = "Tu cita quedó agendada mañana a las 10:00 con pichibarber. ¿Algo más?"
    assert not _mal(suya, MARTES_10, ofrecidos=diez)
    assert _mal(suya.replace("pichibarber", "Toño"), MARTES_10, ofrecidos=diez)


def test_sin_citas_o_sin_texto_no_hay_que_comparar():
    assert not _mal(INVENTADA)
    assert not _mal("", MARTES_10)


# --- De dónde salen las citas -----------------------------------------------


def test_citas_del_contexto():
    assert citas_del_contexto({}) is None
    assert citas_del_contexto(_contexto()) == []
    assert [c["label"] for c in citas_del_contexto(_contexto(MARTES_10))] == [MARTES_10["label"]]
    dos = citas_del_contexto(_contexto(HOY_1430, HIJO_1500))
    assert [c["para_quien"] for c in dos] == [None, "hijo"]
    # Lo que viene mal no cuenta, ni rompe el turno.
    assert citas_del_contexto(_contexto({"label": "x", "startUtc": "ayer"})) == []


def test_el_texto_fijo_dice_lo_de_la_agenda():
    una = citas_del_contexto(_contexto(MARTES_10))
    assert texto_de_citas(una) == f"Tu cita está confirmada: {MARTES_10['label']}."
    dos = texto_de_citas(citas_del_contexto(_contexto(HOY_1430, HIJO_1500)))
    assert HOY_1430["label"] in dos and f"{HIJO_1500['label']} (para: hijo)" in dos


def test_el_prompt_dice_que_un_si_no_es_otra_cita():
    una = "\n".join(_booking_lines(_contexto(MARTES_10)["booking"], AHORA))
    assert "NO llames book_session" in una
    dos = "\n".join(_booking_lines(_contexto(HOY_1430, HIJO_1500)["booking"], AHORA))
    assert "(de: cliente)" in dos and "(de: hijo)" in dos
    # Sin varios profesionales (otro giro) el prompt no cambia.
    otro = {**_contexto(MARTES_10)["booking"], "agendas": None}
    assert "NO llames book_session" not in "\n".join(_booking_lines(otro, AHORA))


# --- Las herramientas, con lo que viaja por la red ---------------------------


class _Red:
    def __init__(self) -> None:
        self.cuerpos: list[tuple[str, dict[str, Any]]] = []
        self.respuesta: httpx.Response | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/bot/availability":
            return httpx.Response(
                200,
                json={
                    "slots": [
                        {
                            "startUtc": "2026-12-01T16:00:00.000Z",
                            "label": "mar 1 dic, 10:00 con pichibarber",
                            "dayIso": "2026-12-01",
                            "dayLabel": "mañana martes, 1 de diciembre",
                            "time": "10:00",
                            "agenda": {"id": "brb_pichi", "name": "pichibarber"},
                        }
                    ]
                },
            )
        if request.url.path == "/api/bot/bookings":
            self.cuerpos.append((request.method, json.loads(request.content)))
            return self.respuesta or httpx.Response(
                201 if request.method == "POST" else 200,
                json={
                    "bookingId": "bk_9",
                    "meetingLink": None,
                    "linkPending": False,
                    "label": "mar 1 dic, 10:00 con pichibarber",
                },
            )
        return httpx.Response(200, json={})


def _conflicto(code: str, *citas: dict[str, Any]) -> httpx.Response:
    cuerpo: dict[str, Any] = {"error": {"code": code, "message": "x"}, "slots": []}
    if citas:
        cuerpo["bookings"] = [
            {k: c.get(k) for k in ("startUtc", "label", "paraQuien")} for c in citas
        ]
    return httpx.Response(409, json=cuerpo)


@pytest.fixture
async def mesa():
    ctx = make_ctx()
    original = ctx.crm
    red = _Red()
    cliente = CrmClient("https://crm.test", "llave-de-prueba")
    await cliente._http.aclose()
    cliente._http = httpx.AsyncClient(
        base_url="https://crm.test", transport=httpx.MockTransport(red)
    )
    ctx.crm = cliente
    conv = await ctx.store.get_or_create_conversation(IDENTITY)

    async def runtime(*citas: dict[str, Any]) -> tuple[ToolRuntime, dict[str, str]]:
        contexto = _contexto(*citas)
        rt = ToolRuntime(
            ctx,
            conv,
            CRM_CONV_ID,
            profesionales=profesionales_del_contexto(contexto),
            citas=citas_del_contexto(contexto),
        )
        slots = (await rt.execute("propose_slots", {}))["slots"]
        args = {
            "start_utc": slots[0]["start_utc"],
            "dia_confirmado": "sí",
            "profesional": "pichibarber",
        }
        return rt, args

    yield red, runtime
    await cliente.aclose()
    await original.aclose()


async def test_un_si_de_mas_no_aparta_ni_llama_al_crm(mesa):
    red, runtime = mesa
    rt, args = await runtime(HOY_1430)
    r = await rt.execute("book_session", args)
    assert r["error"] == "ya_tiene_cita"
    assert r["citas"] == [{"label": HOY_1430["label"], "para_quien": "cliente"}]
    assert "NO se apartó otra" in r["detalle"]
    assert red.cuerpos == [] and not rt.booked


async def test_la_del_hijo_dice_para_quien(mesa):
    red, runtime = mesa
    rt, args = await runtime(HOY_1430)
    r = await rt.execute("book_session", {**args, "para_quien": "  mi   hijo "})
    assert r["ok"] is True and rt.booked
    assert red.cuerpos[0][1]["paraQuien"] == "mi hijo"


async def test_el_crm_dice_que_la_del_hijo_ya_esta(mesa):
    red, runtime = mesa
    red.respuesta = _conflicto("already_booked", HIJO_1500)
    rt, args = await runtime(HOY_1430, HIJO_1500)
    r = await rt.execute("book_session", {**args, "para_quien": "hijo"})
    assert r["error"] == "ya_tiene_cita"
    assert r["citas"] == [{"label": HIJO_1500["label"], "para_quien": "hijo"}]
    assert not rt.booked and rt.booking_confirmation is None
    # Para comparar lo que escriba, siguen siendo las dos.
    assert len(rt.citas) == 2


async def test_si_la_respuesta_se_perdio_la_cita_se_toma_del_crm(mesa):
    """El contexto decía «sin citas», pero una reserva anterior sí entró."""
    red, runtime = mesa
    red.respuesta = _conflicto("already_booked", MARTES_10)
    rt, args = await runtime()
    assert (await rt.execute("book_session", args))["error"] == "ya_tiene_cita"
    assert [c["label"] for c in rt.citas] == [MARTES_10["label"]]


async def test_una_segunda_cita_espera_a_que_el_lead_vea_el_horario(mesa):
    red, runtime = mesa
    red.respuesta = _conflicto("offer_not_seen")
    rt, args = await runtime(HOY_1430)
    r = await rt.execute("book_session", {**args, "para_quien": "Mateo"})
    assert r["error"] == "falta_que_la_acepte" and "NO se apartó nada" in r["detalle"]
    assert not rt.booked


async def test_mover_con_dos_citas_pregunta_cual_y_luego_la_dice(mesa):
    red, runtime = mesa
    red.respuesta = _conflicto("which_booking", HOY_1430, HIJO_1500)
    rt, args = await runtime(HOY_1430, HIJO_1500)
    r = await rt.execute("reschedule_session", args)
    assert r["error"] == "cual_cita" and len(r["citas"]) == 2 and not rt.booked

    red.respuesta = None
    r = await rt.execute("reschedule_session", {**args, "para_quien": "hijo"})
    assert r["ok"] is True
    assert red.cuerpos[-1] == (
        "PATCH",
        {
            "conversationId": CRM_CONV_ID,
            "startUtc": "2026-12-01T16:00:00Z",
            "agendaId": "brb_pichi",
            "paraQuien": "hijo",
        },
    )


async def test_al_mover_la_confirmacion_es_la_de_la_agenda(mesa):
    _, runtime = mesa
    rt, args = await runtime(HOY_1430)
    await rt.execute("reschedule_session", args)
    assert rt.finalize_reply(INVENTADA) == (
        "Listo, la cita quedó cambiada para mañana martes, 1 de diciembre, 10:00 con pichibarber."
    )


async def test_otro_409_sigue_siendo_un_error(mesa):
    red, runtime = mesa
    red.respuesta = _conflicto("ai_paused")
    rt, args = await runtime()
    assert (await rt.execute("book_session", args))["ok"] is False
    assert not rt.booked


async def test_cloud_y_el_ensayo_siguen_como_antes():
    assert BrainsCrmClient.supports_booking_agenda is False
    ctx = make_ctx()
    original = ctx.crm
    ctx.crm = CrmDeEnsayo(_contexto(MARTES_10), object(), [])  # type: ignore[arg-type]
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    contexto = _contexto(MARTES_10)
    rt = ToolRuntime(
        ctx,
        conv,
        CRM_CONV_ID,
        profesionales=profesionales_del_contexto(contexto),
        citas=citas_del_contexto(contexto),
    )
    assert rt.citas is None and rt._para_quien({"para_quien": "hijo"}) == {}
    # Con varios profesionales esto reventaba en el ensayo.
    assert rt._con_quien({}, None) == (None, None)
    await original.aclose()


# --- El turno completo --------------------------------------------------------


def _turno(monkeypatch, *citas: dict[str, Any]):
    ctx = make_ctx()
    ctx.crm.post_typing = AsyncMock()
    ctx.crm.post_handoff = AsyncMock()
    ctx.crm.put_ficha = AsyncMock(return_value={"ficha": {}})
    ctx.crm.get_profile = AsyncMock(return_value=None)
    ctx.crm.sondear_agenda = AsyncMock(return_value=True)
    ctx.crm.create_booking = AsyncMock()
    ctx.crm.send_message = AsyncMock(return_value={"message": {"id": "msg_out"}})
    contexto = {**crm_context(conv_id=CRM_CONV_ID), **_contexto(*citas)}
    monkeypatch.setattr("app.turn._fetch_context", AsyncMock(return_value=contexto))
    monkeypatch.setattr(turn, "utcnow", lambda: AHORA)
    return ctx


async def _di(ctx, texto: str) -> list[str]:
    await _procesar(
        ctx,
        {
            "dispatchId": "d1",
            "organization": {"id": "org_a", "slug": "a"},
            "conversation": {"id": CRM_CONV_ID, "channel": "whatsapp"},
            "contact": {"id": "ct_1", "identity": IDENTITY, "displayName": "Ana"},
            "messages": [{"id": "m1", "type": "text", "text": texto}],
        },
        durable=True,
    )
    return [c.args[1] for c in ctx.crm.send_message.await_args_list]


async def test_turno_la_hora_inventada_se_corrige(monkeypatch):
    ctx = _turno(monkeypatch, MARTES_10)
    buena = "Sigue en pie: mañana martes, 1 de diciembre, 10:00 con pichibarber."
    ctx.llm.replies = [LlmReply(content=INVENTADA), LlmReply(content=buena)]
    assert await _di(ctx, "Sí, cámbiala") == [buena]
    correccion = ctx.llm.calls[-1]["messages"][-1]["content"]
    assert MARTES_10["label"] in correccion and "no la agendaste" not in correccion


async def test_turno_si_insiste_sale_la_de_la_agenda_sin_molestar_a_nadie(monkeypatch):
    ctx = _turno(monkeypatch, MARTES_10)
    ctx.llm.replies = [LlmReply(content=INVENTADA), LlmReply(content=INVENTADA + "!")]
    assert await _di(ctx, "Sí, cámbiala") == [f"Tu cita está confirmada: {MARTES_10['label']}."]
    ctx.crm.post_handoff.assert_not_awaited()


@pytest.mark.parametrize("segunda", ["", INVENTADA])
async def test_turno_si_la_correccion_no_sirve_tampoco_se_queda_callada(monkeypatch, segunda):
    ctx = _turno(monkeypatch, MARTES_10)
    ctx.llm.replies = [LlmReply(content=INVENTADA), LlmReply(content=segunda)]
    assert await _di(ctx, "Sí, cámbiala") == [f"Tu cita está confirmada: {MARTES_10['label']}."]


async def test_turno_si_el_modelo_se_cae_al_corregir_sale_la_de_la_agenda(monkeypatch):
    ctx = _turno(monkeypatch, MARTES_10)
    ctx.llm.complete = AsyncMock(
        side_effect=[LlmReply(content=INVENTADA), LlmExhausted("caído")]
    )
    assert await _di(ctx, "Sí, cámbiala") == [f"Tu cita está confirmada: {MARTES_10['label']}."]
    ctx.crm.post_handoff.assert_not_awaited()


async def test_turno_decir_que_su_cita_esta_confirmada_es_cierto_y_no_se_corrige(monkeypatch):
    """Antes: «no la agendaste», y el modelo la apartaba otra vez."""
    ctx = _turno(monkeypatch, HOY_1430)
    texto = "Tu cita ya está confirmada: hoy lunes 30 de noviembre, 14:30 con pichibarber."
    ctx.llm.replies = [LlmReply(content=texto)]
    assert await _di(ctx, "Sí, apártala") == [texto]
    assert len(ctx.llm.calls) == 1


async def test_turno_un_segundo_si_no_aparta_otra(monkeypatch):
    ctx = _turno(monkeypatch, HOY_1430)
    texto = "Sigue en pie: hoy lunes 30 de noviembre, 14:30 con pichibarber."
    ctx.llm.replies = [
        LlmReply(
            content=None,
            tool_calls=[
                ToolCall(
                    id="t1",
                    name="book_session",
                    arguments={
                        "start_utc": "2026-11-30T20:30:00Z",
                        "dia_confirmado": "Sí, apártala",
                        "profesional": "pichibarber",
                    },
                )
            ],
        ),
        LlmReply(content=texto),
    ]
    assert await _di(ctx, "Sí, apártala") == [texto]
    ctx.crm.create_booking.assert_not_awaited()


async def test_turno_sin_citas_sigue_sin_poder_inventar_una(monkeypatch):
    ctx = _turno(monkeypatch)
    ctx.llm.replies = [
        LlmReply(content="Tu cita quedó agendada para mañana a las 10."),
        LlmReply(content="¡Listo! Tu cita quedó confirmada, mañana a las 10."),
    ]
    assert await _di(ctx, "quiero una cita") == [ACUSE_TRASPASO]
    assert "no la agendaste" in ctx.llm.calls[-1]["messages"][-1]["content"]
    ctx.crm.post_handoff.assert_awaited_once_with(CRM_CONV_ID, "sin_respuesta")
