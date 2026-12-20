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
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import pytest

from app import turn
from app.citas import (
    cita_equivocada,
    citas_del_contexto,
    con_datos_de_la_agenda,
    pide_ver_su_cita,
    texto_de_citas,
    texto_para_elegir,
    texto_sin_citas,
)
from app.crm import CrmClient
from app.crm_brains import BrainsCrmClient
from app.dispatch import _procesar
from app.ensayo import CrmDeEnsayo
from app.llm import LlmExhausted, LlmReply, ToolCall
from app.prompt import _booking_lines
from app.state import OfferedSlot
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
    assert texto_de_citas(una) == f"Tu cita está confirmada: {MARTES_10['label']}. 💈"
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
        "Listo, la cita quedó cambiada para mañana martes, 1 de diciembre, 10:00 con pichibarber. 🙌"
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
    # La hora ya está bien, pero igual sale la de la agenda.
    assert await _di(ctx, "Sí, cámbiala") == [f"Tu cita está confirmada: {MARTES_10['label']}. 💈"]
    correccion = ctx.llm.calls[-1]["messages"][-1]["content"]
    assert MARTES_10["label"] in correccion and "no la agendaste" not in correccion


async def test_turno_si_insiste_sale_la_de_la_agenda_sin_molestar_a_nadie(monkeypatch):
    ctx = _turno(monkeypatch, MARTES_10)
    ctx.llm.replies = [LlmReply(content=INVENTADA), LlmReply(content=INVENTADA + "!")]
    assert await _di(ctx, "Sí, cámbiala") == [f"Tu cita está confirmada: {MARTES_10['label']}. 💈"]
    ctx.crm.post_handoff.assert_not_awaited()


@pytest.mark.parametrize("segunda", ["", INVENTADA])
async def test_turno_si_la_correccion_no_sirve_tampoco_se_queda_callada(monkeypatch, segunda):
    ctx = _turno(monkeypatch, MARTES_10)
    ctx.llm.replies = [LlmReply(content=INVENTADA), LlmReply(content=segunda)]
    assert await _di(ctx, "Sí, cámbiala") == [f"Tu cita está confirmada: {MARTES_10['label']}. 💈"]


async def test_turno_si_el_modelo_se_cae_al_corregir_sale_la_de_la_agenda(monkeypatch):
    ctx = _turno(monkeypatch, MARTES_10)
    ctx.llm.complete = AsyncMock(
        side_effect=[LlmReply(content=INVENTADA), LlmExhausted("caído")]
    )
    assert await _di(ctx, "Sí, cámbiala") == [f"Tu cita está confirmada: {MARTES_10['label']}. 💈"]
    ctx.crm.post_handoff.assert_not_awaited()


async def test_turno_decir_que_su_cita_esta_confirmada_es_cierto_y_no_se_corrige(monkeypatch):
    """Antes: «no la agendaste», y el modelo la apartaba otra vez."""
    ctx = _turno(monkeypatch, HOY_1430)
    texto = "Tu cita ya está confirmada: hoy lunes 30 de noviembre, 14:30 con pichibarber."
    ctx.llm.replies = [LlmReply(content=texto)]
    assert await _di(ctx, "Sí, apártala") == [f"Tu cita está confirmada: {HOY_1430['label']}. 💈"]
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
    assert await _di(ctx, "Sí, apártala") == [f"Tu cita está confirmada: {HOY_1430['label']}. 💈"]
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


# --- Los datos los pone la agenda ---------------------------------------------

QUEDO = f"Listo, tu cita quedó confirmada para {MARTES_10['label']}. 🎉"
SE_MOVIO = f"Listo, la cita quedó cambiada para {MARTES_10['label']}. 🙌"
FIJO = f"Tu cita está confirmada: {MARTES_10['label']}. 💈"
# Con algo más en el mensaje, «confirmada» se lee como recién apartada.
EN_PIE = f"Tu cita sigue en pie: {MARTES_10['label']}. 💈"
# Laboratorio, 30 nov 2026: el lead solo dijo «Sí, apártala». No había tal cita.
DEL_LABORATORIO = (
    "Perfecto, ya está apartada: corte mañana martes 1 de diciembre, 10:00 con "
    "pichibarber. \n\nUn detalle: tienes otra cita el mismo día y hora para tu hijo "
    "con pichibarber. ¿Quieres que tu corte sea a la misma hora (atiende a los dos "
    "seguido) o prefieres mover una para que no se traslapen?"
)


@pytest.mark.parametrize(
    "texto, ultimo",
    [
        ("¿Cuál es mi cita?", None),
        ("Hola, ¿a qué hora es mi cita?", None),
        ("Hola\n¿cuándo tengo cita?", None),
        ("me recuerdas a qué hora y con quién es mi cita por favor", None),
        ("¿Tengo alguna cita agendada?", None),
        ("¿Mi cita sigue en pie?", None),
        ("Sí, apártala", QUEDO),
        ("Sí", QUEDO),
        ("Sí, cámbiala", SE_MOVIO),
    ],
)
def test_lo_que_se_contesta_solo_con_la_agenda(texto, ultimo):
    assert pide_ver_su_cita(texto, ultimo)


@pytest.mark.parametrize(
    "texto, ultimo",
    [
        ("Sí, apártala", None),
        ("Sí", "¿Te la aparto a las 10:00?"),
        ("Sí", "¿Confirmas que cancele la cita de mañana? Responde «sí» para cancelarla."),
        ("Sí, y otra para mi hijo", QUEDO),
        ("Sí, cámbiala", QUEDO),
        ("No", QUEDO),
        ("¿Cuál es mi cita y cuánto cuesta?", None),
        ("Quiero una cita", None),
        ("Cancela mi cita", None),
        ("¿A qué hora abren?", None),
        ("", QUEDO),
        (None, None),
    ],
)
def test_lo_demas_lo_contesta_el_modelo(texto, ultimo):
    assert not pide_ver_su_cita(texto, ultimo)


def _puesta(texto: str, *citas: dict[str, Any], recien: bool = False) -> str:
    contexto = _contexto(*citas)
    return con_datos_de_la_agenda(
        texto,
        citas_del_contexto(contexto) or [],
        profesionales=profesionales_del_contexto(contexto),
        tz=TZ,
        recien=recien,
    )


@pytest.mark.parametrize(
    "texto, sale",
    [
        (DEL_LABORATORIO, FIJO),
        ("Mañana a las 10:00 con pichibarber 💈", FIJO),
        ("Tu cita es mañana con pichibarber.", FIJO),
        ("No tienes ninguna cita.", FIJO),
        ("¡Claro! Nos vemos mañana a las 10 a.m. con pichibarber.", FIJO),
        (
            "El corte cuesta $200. Tu cita sigue en pie mañana a las 10:00.",
            f"{EN_PIE}\n\nEl corte cuesta $200.",
        ),
        (
            "Claro, tienes cita mañana a las 10:00 con pichibarber. ¿Para qué día la cambio?",
            f"{EN_PIE}\n\n¿Para qué día la cambio?",
        ),
        (
            "Tu cita es mañana a las 10:00 💈 ¿Te ayudo en algo más?",
            f"{EN_PIE}\n\n¿Te ayudo en algo más?",
        ),
        (
            "Tu cita sigue en pie. Te paso con el equipo para lo de mañana.",
            f"{EN_PIE}\n\nTe paso con el equipo para lo de mañana.",
        ),
    ],
)
def test_lo_que_dice_de_su_cita_sale_de_la_agenda(texto, sale):
    assert _puesta(texto, MARTES_10) == sale


def test_al_pedir_otra_para_su_hijo_la_suya_sigue_en_pie():
    """Laboratorio, 2 dic 2026: leyó «Tu cita está confirmada» al pedir otra."""
    texto = (
        "¡Claro! Tu cita de mañana a las 10:00 con pichibarber sigue igual. "
        "¿Qué servicio necesita tu hijo?"
    )
    assert _puesta(texto, MARTES_10) == f"{EN_PIE}\n\n¿Qué servicio necesita tu hijo?"


def test_si_se_aparto_en_este_turno_si_dice_confirmada():
    texto = "Listo, mañana a las 10:00 con pichibarber. ¿Te ayudo en algo más?"
    assert _puesta(texto, MARTES_10, recien=True) == f"{FIJO}\n\n¿Te ayudo en algo más?"


@pytest.mark.parametrize(
    "texto",
    [
        FIJO,
        "El corte cuesta $200 y dura 30 minutos.",
        "Abrimos de 10:00 a 20:00, de lunes a sábado.",
        "Mañana hay lugar a las 10:00 con Toño.",
        "Para cambiar tu cita, dime qué día te acomoda.",
        "Tienes que avisar con 2 horas si quieres cancelar.",
        "Veo que quieres cambiar tu cita, dime el día.",
        "No tengo registrado ese dato.",
        "No tienes cita para tu hijo. ¿Le aparto una?",
        "¿Te aparto una cita?",
    ],
)
def test_lo_que_no_es_su_cita_se_queda_igual(texto):
    assert _puesta(texto, MARTES_10) == texto


def test_con_dos_citas_salen_las_dos():
    dos = texto_de_citas(citas_del_contexto(_contexto(HOY_1430, HIJO_1500)))
    assert _puesta("Tú a las 14:30 y tu hijo a las 15:00.", HOY_1430, HIJO_1500) == dos


def test_al_elegir_horario_o_cita():
    citas = citas_del_contexto(_contexto(HOY_1430, HIJO_1500))
    rt = SimpleNamespace(citas=citas, falta_elegir=True, proposed=False, profesionales=[])
    elegir = turn._con_la_agenda("¿La tuya de las 9:00?", rt, TZ, False)
    assert elegir == texto_para_elegir(citas)
    assert HOY_1430["label"] in elegir and f"{HIJO_1500['label']} (para: hijo)" in elegir

    rt.falta_elegir = False
    opciones = "Tu cita sigue en pie. Para él tengo:\n- 14:30 con Toño\n¿Cuál te acomoda?"
    assert turn._con_la_agenda(opciones, rt, TZ, True) == opciones
    rt.proposed = True
    assert turn._con_la_agenda(opciones, rt, TZ, False) == opciones


async def test_si_no_sabe_cual_pregunta_hasta_que_se_aclare(mesa):
    red, runtime = mesa
    red.respuesta = _conflicto("which_booking", HOY_1430, HIJO_1500)
    rt, args = await runtime(HOY_1430, HIJO_1500)
    await rt.execute("reschedule_session", args)
    assert rt.falta_elegir
    red.respuesta = None
    await rt.execute("reschedule_session", {**args, "para_quien": "hijo"})
    assert not rt.falta_elegir


async def test_turno_cual_es_mi_cita_no_usa_el_modelo(monkeypatch):
    ctx = _turno(monkeypatch, MARTES_10)
    assert await _di(ctx, "¿Cuál es mi cita?") == [FIJO]
    assert ctx.llm.calls == []
    ctx.crm.post_handoff.assert_not_awaited()


async def test_turno_sin_citas_lo_dice(monkeypatch):
    ctx = _turno(monkeypatch)
    assert await _di(ctx, "¿Tengo cita?") == [texto_sin_citas()]
    assert ctx.llm.calls == []


async def test_turno_un_si_despues_de_apartar_no_usa_el_modelo(monkeypatch):
    ctx = _turno(monkeypatch, MARTES_10)
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    await ctx.store.add_message(conv.id, "assistant", QUEDO)
    ctx.store.messages[-1].created_at = AHORA
    ctx.llm.replies = [LlmReply(content=DEL_LABORATORIO)]
    assert await _di(ctx, "Sí, apártala") == [FIJO]
    assert ctx.llm.calls == []


async def test_turno_una_cita_que_no_existe_no_le_llega(monkeypatch):
    ctx = _turno(monkeypatch, MARTES_10)
    ctx.llm.replies = [LlmReply(content=DEL_LABORATORIO)]
    assert await _di(ctx, "¿entonces todo bien?") == [FIJO]


def test_sin_citas_dice_si_la_ultima_se_cancelo():
    [cancelada] = citas_del_contexto(_contexto(MARTES_10))
    assert f"La de {MARTES_10['label']} se canceló." in texto_sin_citas(cancelada)


# --- Apartó y el modelo se quedó sin palabras -----------------------------------


@pytest.mark.parametrize("caida", [False, True])
async def test_turno_si_aparto_el_cliente_siempre_se_entera(monkeypatch, caida):
    """Dic 2026: apartó dos, se le acabaron las rondas y no contestó nada."""
    ctx = _turno(monkeypatch)
    ctx.crm.create_booking = AsyncMock(return_value={"label": MARTES_10["label"], "meetingLink": None})
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    inicio = datetime(2026, 12, 1, 16, 0, tzinfo=timezone.utc)
    await ctx.store.replace_offered_slots(
        conv.id, [OfferedSlot(conversation_id=conv.id, start_utc=inicio, end_utc=None, label=MARTES_10["label"])]
    )

    def llama(nombre: str, **args: Any) -> LlmReply:
        return LlmReply(content=None, tool_calls=[ToolCall(id="t", name=nombre, arguments=args)])

    aparta = llama(
        "book_session", start_utc="2026-12-01T16:00:00Z", dia_confirmado="sí, el martes", profesional="pichibarber"
    )
    ctx.llm.complete = AsyncMock(
        side_effect=[aparta, LlmExhausted("caído")]
        if caida
        else [aparta, *[llama("update_ficha", notas="x")] * 4]
    )
    [enviado] = await _di(ctx, "Sí, apártala")
    assert enviado.startswith("Listo, tu cita quedó confirmada para ")
    ctx.crm.post_handoff.assert_not_awaited()


async def test_turno_si_falta_una_se_le_pide_al_modelo_que_termine(monkeypatch):
    ctx = _turno(monkeypatch)
    ctx.crm.create_booking = AsyncMock(return_value={"label": MARTES_10["label"], "meetingLink": None})
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    inicio = datetime(2026, 12, 1, 16, 0, tzinfo=timezone.utc)
    await ctx.store.replace_offered_slots(
        conv.id, [OfferedSlot(conversation_id=conv.id, start_utc=inicio, end_utc=None, label=MARTES_10["label"])]
    )
    aparta = LlmReply(
        content=None,
        tool_calls=[
            ToolCall(
                id="t",
                name="book_session",
                arguments={"start_utc": "2026-12-01T16:00:00Z", "dia_confirmado": "sí", "profesional": "pichibarber"},
            )
        ],
    )
    ctx.llm.replies = [aparta, LlmReply(content="Listo"), LlmReply(content="Listo")]
    [enviado] = await _di(ctx, "Somos dos, sí, apártalas")
    assert ctx.llm.calls[-1]["messages"][-1]["content"].startswith("[SISTEMA] El lead aceptó más citas")
    assert len(ctx.llm.calls) == 3 and "⚠️ Me faltó una por apartar." in enviado
