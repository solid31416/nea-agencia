"""Barbería — «¿Puedo ir hoy?» sale de la agenda, sin el modelo (app/horarios.py).

Lo que el lead ve tiene que ser justo lo que la agenda dio y lo que después
puede apartar. Si el mensaje pide algo más, o la agenda no es clara, contesta
el modelo como siempre.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app import turn
from app.crm import CrmError
from datetime import date

from app.horarios import (
    PREGUNTA_DIA,
    dia_que_pregunta,
    pide_todos_los_horarios,
    fecha_pedida,
    pregunta_si_hay_lugar_hoy,
    texto_de_hoy,
    texto_del_dia,
)
from app.llm import LlmReply

from tests.conftest import CRM_CONV_ID, IDENTITY
from tests.test_citas import AGENDAS, AHORA, MARTES_10, _contexto, _di, _turno
from tests.test_guardadas import FAQ, NORMAL, _escena

HOY = "2026-11-30"
TONO, PICHI, TIKO = AGENDAS


@pytest.mark.parametrize(
    "mensaje",
    [
        "¿Puedo ir hoy?", "puedo ir hoy", "Hola, buenas tardes\n¿puedo pasar hoy mismo? 😊",
        "¿Hoy puedo ir?", "¿Crees que puedo ir hoy?", "¿Puedo agendar una cita para hoy?",
        "¿Me pueden atender hoy por favor?", "¿Me atienden hoy?", "¿Hay lugar hoy?",
        "Oye, ¿todavía tienes lugar para hoy?", "¿Tienen todavía algún espacio hoy?",
        "¿Hoy hay citas disponibles?", "¿Hay disponibilidad para el día de hoy?",
        "¿Qué horarios tienen disponibles hoy?", "¿Qué horas libres hay hoy?",
        "¿A qué hora puedo ir hoy?",
    ],
)  # fmt: skip
def test_pregunta_por_hoy(mensaje):
    assert pregunta_si_hay_lugar_hoy(mensaje)


@pytest.mark.parametrize(
    "mensaje",
    [
        None, "", "hoy", "¿Puedo ir?", "¿Puedo ir mañana?", "No puedo ir hoy", "Sí, puedo ir hoy",
        # Pide algo más: eso no se puede perder.
        "¿Puedo ir hoy a las 4?", "¿Puedo ir hoy en la tarde?", "¿Puedo ir hoy con Toño?",
        "¿Puedo ir hoy o mañana?", "¿Puedo ir hoy sin cita?",
        "¿Puedo ir hoy y cuánto cuesta?", "¿Podemos ir hoy?", "¿Puede ir hoy mi hijo?",
        # A qué hora abren no es si hay lugar.
        "¿Abren hoy?", "¿Qué horario tienen hoy?", "¿Tengo cita hoy?",
    ],
)  # fmt: skip
def test_no_es_solo_esa_pregunta(mensaje):
    assert not pregunta_si_hay_lugar_hoy(mensaje)


@pytest.mark.parametrize(
    "mensaje, dia",
    [
        ("Quiero un corte mañana, ¿qué horarios tienes?", "manana"),
        ("quiero un corte manana que horarios tienes", "manana"),
        ("Necesito un corte y barba para mañana, ¿qué horarios hay?", "manana"),
        ("Quiero un corte de cabello mañana, ¿qué horarios tienes?", "manana"),
        ("¿Qué horarios tienes mañana para un corte?", "manana"),
        ("¿Puedo ir hoy por un corte?", "hoy"),
        ("Hola, ¿hay lugar pasado mañana?", "pasado"),
        ("¿Puedo ir el viernes?", "viernes"),
        ("¿Tienen citas disponibles este sábado?", "sabado"),
        ("Quiero una cita para el miércoles, ¿qué horas tienen libres?", "miercoles"),
    ],
)  # fmt: skip
def test_pregunta_por_un_dia(mensaje, dia):
    assert dia_que_pregunta(mensaje) == dia


@pytest.mark.parametrize(
    "mensaje",
    [
        # Algo más que el día y el servicio: contesta el modelo.
        "Quiero un corte mañana con Toño, ¿qué horarios tienes?",
        "Quiero un corte para mi hijo mañana, ¿qué horarios tienes?",
        "Quiero un corte mañana en la tarde, ¿qué horarios tienes?",
        "Quiero un corte mañana a las 4, ¿qué horarios tienes?",
        "¿Puedo ir el próximo viernes?", "¿Qué horario tienen mañana?",
        "Quiero un corte, ¿qué horarios tienes?", "¿Puedo ir mañana o el viernes?",
    ],
)  # fmt: skip
def test_no_es_solo_un_dia(mensaje):
    assert dia_que_pregunta(mensaje) is None


def test_la_fecha_se_cuenta_desde_hoy_del_negocio():
    lunes = date(2026, 11, 30)
    assert fecha_pedida("hoy", lunes) == lunes
    assert fecha_pedida("manana", lunes) == date(2026, 12, 1)
    assert fecha_pedida("pasado", lunes) == date(2026, 12, 2)
    assert fecha_pedida("viernes", lunes) == date(2026, 12, 4)
    assert fecha_pedida("domingo", lunes) == date(2026, 12, 6)
    # «El lunes» dicho un lunes: ¿hoy o el que viene? Lo pregunta el modelo.
    assert fecha_pedida("lunes", lunes) is None
    assert fecha_pedida(None, lunes) is None


def test_otro_dia_dice_cual_con_las_palabras_del_crm():
    r = {
        "ok": True,
        "fecha": "2026-12-04",
        "slots": [{"label": "viernes, 4 de diciembre, 10:00 am con Ana"}],
    }
    texto = texto_del_dia(r, "2026-12-04", "viernes")
    assert texto.startswith("Para el viernes, 4 de diciembre, hay lugar a estas horas: 💈\n")
    r["slots"] = [{"label": "mañana martes, 1 de diciembre, 10:00 am con Ana"}]
    r["fecha"] = "2026-12-01"
    assert texto_del_dia(r, "2026-12-01", "manana").startswith(
        "Para mañana martes, 1 de diciembre, hay lugar"
    )
    sin = {"ok": False, "error": "dia_sin_horarios", "fecha": "2026-12-02", "estado": "closed"}
    assert texto_del_dia(sin, "2026-12-02", "miercoles") == (
        "El miércoles no tenemos horarios disponibles. ¿Qué otro día te gustaría venir? 😊"
    )


def test_sin_signos_puede_estar_contestando():
    pregunta = "¿Hoy a las 15:00 con Toño te queda?"
    assert not pregunta_si_hay_lugar_hoy("puedo ir hoy", pregunta)
    assert pregunta_si_hay_lugar_hoy("¿puedo ir hoy?", pregunta)
    assert pregunta_si_hay_lugar_hoy("puedo ir hoy", "Por ahora no damos factura. 😊")


# --- El texto -----------------------------------------------------------------


def _libre(hora: str, quien: str | None = None, *otros: str) -> dict[str, Any]:
    con = f" con {quien}" if quien else ""
    slot: dict[str, Any] = {"start_utc": "x", "label": f"hoy lunes, 30 de noviembre, {hora}{con}"}
    return {**slot, "tambien_libres": list(otros)} if otros else slot


def _texto(*slots: dict[str, Any]) -> str | None:
    return texto_de_hoy({"ok": True, "fecha": HOY, "slots": list(slots)}, HOY)


def test_cada_barbero_sale_con_todas_sus_horas():
    # La etiqueta nombra a uno, pero en `tambien_libres` hay más.
    texto = _texto(
        _libre("15:00", "Ana", "Luis", "Toño"),
        _libre("15:30", "Luis", "Ana"),
        _libre("16:00", "Toño", "Ana", "Luis"),
    )
    assert texto == (
        "Hoy hay lugar a estas horas: 💈\n"
        "- Con Ana o Luis: 15:00, 15:30, 16:00\n"
        "- Con Toño: 15:00, 16:00\n"
        "\n"
        "¿A qué hora y con quién te gustaría? 😊"
    )


def test_la_hora_sale_como_la_manda_el_crm():
    """En 12 h desde dic 2026; un CRM de antes la manda en 24 h."""
    texto = _texto(_libre("2:30 pm", "Ana", "Luis"), _libre("3:00 pm", "Ana"))
    assert "- Con Ana: 2:30 pm, 3:00 pm\n" in texto
    assert "- Con Luis: 2:30 pm\n" in texto
    assert "14:30" not in texto


def test_los_que_tienen_las_mismas_horas_van_juntos():
    texto = _texto(_libre("15:00", "Ana", "Luis", "Toño"), _libre("15:30", "Toño", "Ana", "Luis"))
    assert "- Con Ana, Luis o Toño: 15:00, 15:30\n" in texto


def test_con_uno_solo_o_sin_profesionales_no_pregunta_con_quien():
    con_uno = _texto(_libre("15:00", "Ana"))
    assert "- Con Ana: 15:00\n" in con_uno and con_uno.endswith("¿A qué hora te gustaría? 😊")
    sin_nadie = _texto(_libre("15:00"), _libre("15:30"))
    assert "15:00, 15:30" in sin_nadie and " con " not in sin_nadie


def test_no_dice_que_sean_los_unicos():
    texto = _texto(*(_libre(f"{h}:{m}", "Ana") for h in range(10, 22) for m in ("00", "30")))
    assert texto.count(":00") == 12 and texto.count(":30") == 12
    assert "solo" not in texto and "todos" not in texto


@pytest.mark.parametrize("estado", ["closed", "full"])
def test_si_hoy_no_hay_lo_dice_y_pide_otro_dia(estado):
    r = {"ok": False, "error": "dia_sin_horarios", "fecha": HOY, "estado": estado}
    assert texto_de_hoy(r, HOY) == (
        "Hoy no tenemos horarios disponibles. ¿Qué otro día te gustaría venir? 😊"
    )


@pytest.mark.parametrize(
    "resultado",
    [
        {},
        {"ok": False, "error": "crm_error"},
        {"ok": False, "error": "consulta_por_dia_no_disponible", "fecha": HOY},
        {"ok": False, "error": "dia_sin_horarios", "fecha": HOY, "estado": "beyond_horizon"},
        {"ok": False, "error": "dia_sin_horarios", "fecha": HOY, "estado": None},
        # No consultó ese día: son unas horas de varios días.
        {"ok": True, "slots": [_libre("15:00", "Ana")], "fecha_no_consultada": HOY},
        {"ok": True, "fecha": HOY, "consulta_por_dia": "no_disponible", "slots": [_libre("15:00", "Ana")]},
        {"ok": True, "fecha": "2026-12-01", "slots": [_libre("15:00", "Ana")]},
        {"ok": True, "fecha": HOY, "slots": []},
        {"ok": True, "fecha": HOY, "slots": [{"label": "pronto"}]},
        {"ok": True, "fecha": HOY, "slots": [_libre("15:00", "Ana"), _libre("15:30")]},
    ],
)  # fmt: skip
def test_si_no_esta_claro_no_dice_nada(resultado):
    assert texto_de_hoy(resultado, HOY) is None


# --- El turno completo --------------------------------------------------------


def _hueco(
    utc: str,
    hora: str,
    quien: dict[str, str],
    *otros: dict[str, str],
    dia: str = "hoy lunes, 30 de noviembre",
) -> dict[str, Any]:
    return {
        "startUtc": utc,
        "dayIso": utc[:10],
        "dayLabel": dia,
        "time": hora,
        "agenda": {"id": quien["id"], "name": quien["name"]},
        "otrasAgendas": [{"id": o["id"], "name": o["name"]} for o in otros],
    }


HUECOS = [
    _hueco("2026-11-30T21:00:00.000Z", "15:00", PICHI, TONO),
    _hueco("2026-11-30T21:30:00.000Z", "15:30", TONO, PICHI, TIKO),
]


def _agenda(ctx: Any, slots: list[dict[str, Any]], estado: str = "available", fecha: str = HOY):
    ctx.crm.consultar_huecos = AsyncMock(
        return_value={"slots": slots, "query": {"date": fecha, "status": estado}}
    )
    return ctx.crm.consultar_huecos


async def test_turno_lo_que_se_muestra_es_lo_que_se_puede_apartar(monkeypatch):
    ctx = _escena(monkeypatch)  # «¿Puedo ir hoy?» también está entre las guardadas
    consulta = _agenda(ctx, HUECOS)
    [texto] = await _di(ctx, "¿Puedo ir hoy?")
    assert "- Con pichibarber o Toño barber: 15:00, 15:30\n" in texto
    assert "- Con tikobarber: 15:30\n" in texto
    assert FAQ[2][1] not in texto
    assert ctx.llm.calls == []
    # El CRM registra la oferta en esta conversación, y Nea guarda la misma.
    consulta.assert_awaited_once()
    assert consulta.await_args.args == (CRM_CONV_ID,)
    assert consulta.await_args.kwargs["date"] == HOY
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    ofrecidos = await ctx.store.get_offered_slots(conv.id)
    assert [s.start_utc.strftime("%H:%M") for s in ofrecidos] == ["21:00", "21:30"]
    # El chat sigue abierto: falta que elija.
    assert conv.phase == "agendando"
    ctx.crm.create_booking.assert_not_awaited()
    ctx.crm.post_handoff.assert_not_awaited()


async def test_turno_al_elegir_contesta_el_modelo_con_esos_horarios(monkeypatch):
    ctx = _escena(monkeypatch)
    _agenda(ctx, HUECOS)
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    await ctx.store.add_message(conv.id, "user", "¿Puedo ir hoy?")
    runtime = turn.ToolRuntime(ctx, conv, CRM_CONV_ID)
    await runtime.execute("propose_slots", {"fecha": HOY})
    await ctx.store.add_message(conv.id, "assistant", "¿A qué hora y con quién te gustaría? 😊")
    ctx.store.messages[-1].created_at = AHORA
    ctx.llm.replies = [LlmReply(content=NORMAL)]
    assert await _di(ctx, "a las 3 con Toño") == [NORMAL]
    [llamada] = ctx.llm.calls
    assert "2026-11-30T21:00:00Z" in llamada["messages"][0]["content"]
    assert "book_session" in {t["function"]["name"] for t in llamada["tools"]}


async def test_turno_con_servicio_y_dia_salen_los_horarios_sin_preguntar_barbero(monkeypatch):
    """1 dic 2026: a esto el modelo contestó «¿Con qué barbero te gustaría?»."""
    ctx = _escena(monkeypatch)
    manana = "mañana martes, 1 de diciembre"
    consulta = _agenda(
        ctx,
        [
            _hueco("2026-12-01T16:00:00.000Z", "10:00 am", PICHI, TONO, TIKO, dia=manana),
            _hueco("2026-12-01T16:30:00.000Z", "10:30 am", TONO, PICHI, TIKO, dia=manana),
        ],
        fecha="2026-12-01",
    )
    [texto] = await _di(ctx, "Quiero un corte mañana, ¿qué horarios tienes?")
    assert texto == (
        "Para mañana martes, 1 de diciembre, hay lugar a estas horas: 💈\n"
        "- Con pichibarber, Toño barber o tikobarber: 10:00 am, 10:30 am\n"
        "\n"
        "¿A qué hora y con quién te gustaría? 😊"
    )
    assert consulta.await_args.kwargs["date"] == "2026-12-01"
    assert ctx.llm.calls == []
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    assert len(await ctx.store.get_offered_slots(conv.id)) == 2


async def test_turno_hoy_es_el_dia_del_negocio(monkeypatch):
    """A las 20:00 en México ya es mañana en UTC."""
    ctx = _escena(monkeypatch)
    monkeypatch.setattr(turn, "utcnow", lambda: datetime(2026, 12, 1, 2, 0, tzinfo=timezone.utc))
    consulta = _agenda(ctx, [], "full")
    assert await _di(ctx, "¿Hay lugar hoy?") == [
        "Hoy no tenemos horarios disponibles. ¿Qué otro día te gustaría venir? 😊"
    ]
    assert consulta.await_args.kwargs["date"] == HOY
    assert ctx.llm.calls == []


async def test_turno_si_pide_algo_mas_contesta_el_modelo(monkeypatch):
    ctx = _escena(monkeypatch)
    consulta = _agenda(ctx, HUECOS)
    ctx.llm.replies = [LlmReply(content=NORMAL)]
    assert await _di(ctx, "¿Puedo ir hoy con Toño?") == [NORMAL]
    consulta.assert_not_awaited()


async def test_turno_si_la_agenda_falla_o_no_revisa_el_dia_contesta_el_modelo(monkeypatch):
    ctx = _escena(monkeypatch)
    ctx.crm.consultar_huecos = AsyncMock(side_effect=CrmError("caído"))
    ctx.llm.replies = [LlmReply(content=NORMAL)]
    assert await _di(ctx, "¿Puedo ir hoy?") == [NORMAL]

    ctx = _escena(monkeypatch)
    ctx.crm.consultar_huecos = AsyncMock(return_value={"slots": HUECOS, "query": None})
    ctx.llm.replies = [LlmReply(content=NORMAL)]
    assert await _di(ctx, "¿Puedo ir hoy?") == [NORMAL]


async def test_turno_con_cita_o_una_sin_cerrar_contesta_el_modelo(monkeypatch):
    ctx = _escena(monkeypatch, MARTES_10)
    consulta = _agenda(ctx, HUECOS)
    ctx.llm.replies = [LlmReply(content=NORMAL)]
    assert await _di(ctx, "¿Puedo ir hoy?") == [NORMAL]
    consulta.assert_not_awaited()

    ctx = _turno(monkeypatch)
    consulta = _agenda(ctx, HUECOS)
    contexto = await turn._fetch_context()
    booking = {**_contexto()["booking"], "unresolved": MARTES_10}
    monkeypatch.setattr(
        "app.turn._fetch_context", AsyncMock(return_value={**contexto, "booking": booking})
    )
    ctx.llm.replies = [LlmReply(content=NORMAL)]
    assert await _di(ctx, "¿Puedo ir hoy?") == [NORMAL]
    consulta.assert_not_awaited()


async def test_turno_sin_agenda_contesta_el_modelo(monkeypatch):
    ctx = _escena(monkeypatch)
    ctx.agenda_enabled = False
    consulta = _agenda(ctx, HUECOS)
    ctx.llm.replies = [LlmReply(content=NORMAL)]
    assert await _di(ctx, "¿Puedo ir hoy?") == [NORMAL]
    consulta.assert_not_awaited()


# --- «Dame todos los horarios» (3 dic 2026) -----------------------------------
#
# Una clienta pidió «todos los horarios con todos los barberos» y recibió tres
# horas de la mañana de cada día, como si no hubiera más. El dueño pidió:
# preguntar para qué día y de ese día dar todas las horas.


@pytest.mark.parametrize(
    "mensaje",
    [
        "Dame todos los horarios que tengas con todos los barberos por favor",
        "Dame porfa todos los horarios que tengas para ver en cual me puedo acomodar "
        "y se me facilita el tiempo por favor",
        "Nomas tienes esos horarios?",
        "¿Tienes más horarios?",
        "¿Qué otros horarios tienes?",
        "¿Cuáles son todas las horas que tienen esta semana?",
    ],
)
def test_pide_todos_sin_dia_se_le_pregunta_cual(mensaje):
    assert pide_todos_los_horarios(mensaje) == "preguntar"


@pytest.mark.parametrize(
    ("mensaje", "dia"),
    [
        ("Dame todos los horarios del jueves", "jueves"),
        ("todos los horarios de mañana porfa", "manana"),
        ("¿Qué otros horarios tienes hoy?", "hoy"),
        ("¿Tienes más horarios pasado mañana?", "pasado"),
    ],
)
def test_pide_todos_de_un_dia(mensaje, dia):
    assert pide_todos_los_horarios(mensaje) == dia


@pytest.mark.parametrize(
    "mensaje",
    [
        "Dame todos los horarios en la tarde",
        "¿Tienes más horarios después de las 5?",
        "¿Todos los barberos cortan igual?",
        "Quiero corte y barba",
        "hola",
        "",
    ],
)
def test_una_franja_u_otra_cosa_la_contesta_el_modelo(mensaje):
    assert pide_todos_los_horarios(mensaje) is None


@pytest.mark.parametrize(
    ("mensaje", "dia"),
    [
        ("El jueves", "jueves"),
        ("mañana", "manana"),
        ("para el sábado por favor", "sabado"),
        ("viernes 4 de diciembre", "viernes"),
        ("Hoy", "hoy"),
    ],
)
def test_contesta_el_dia_que_se_le_pregunto(mensaje, dia):
    assert pide_todos_los_horarios(mensaje, PREGUNTA_DIA) == dia


def test_un_dia_suelto_sin_la_pregunta_no_es_esto():
    assert pide_todos_los_horarios("El jueves") is None
    assert pide_todos_los_horarios("El jueves", "¿Qué servicio te gustaría?") is None


def test_si_ya_se_le_pregunto_y_vuelve_a_pedir_todo_contesta_el_modelo():
    assert pide_todos_los_horarios("dame todos los horarios", PREGUNTA_DIA) is None


async def test_turno_todos_los_horarios_pregunta_el_dia_sin_el_modelo(monkeypatch):
    ctx = _escena(monkeypatch)
    consulta = _agenda(ctx, HUECOS)
    assert await _di(ctx, "Dame todos los horarios que tengas con todos los barberos por favor") == [
        PREGUNTA_DIA
    ]
    consulta.assert_not_awaited()
    assert ctx.llm.calls == []
    ctx.crm.post_handoff.assert_not_awaited()


async def test_turno_al_decir_el_dia_salen_todas_las_horas_con_todos(monkeypatch):
    ctx = _escena(monkeypatch)
    manana = "mañana martes, 1 de diciembre"
    horas = [("16:00", "10:00 am"), ("19:00", "1:00 pm"), ("22:00", "4:00 pm"), ("23:30", "5:30 pm")]
    huecos = [
        _hueco(f"2026-12-01T{utc}:00.000Z", hora, TONO, PICHI, TIKO, dia=manana) for utc, hora in horas
    ]
    consulta = _agenda(ctx, huecos, fecha="2026-12-01")
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    await ctx.store.add_message(conv.id, "user", "Dame todos los horarios que tengas")
    await ctx.store.add_message(conv.id, "assistant", PREGUNTA_DIA)
    ctx.store.messages[-1].created_at = AHORA
    [texto] = await _di(ctx, "mañana")
    assert texto == (
        "Para mañana martes, 1 de diciembre, hay lugar a estas horas: 💈\n"
        "- Con Toño barber, pichibarber o tikobarber: 10:00 am, 1:00 pm, 4:00 pm, 5:30 pm\n"
        "\n"
        "¿A qué hora y con quién te gustaría? 😊"
    )
    assert consulta.await_args.kwargs["date"] == "2026-12-01"
    assert ctx.llm.calls == []
    # Todas quedan listas para apartar.
    assert len(await ctx.store.get_offered_slots(conv.id)) == 4
