"""Agencia (Treviño AI) — el agente no insiste con la cita (app/insistencia.py).

Las frases vienen de las conversaciones del Laboratorio del 2026-12-10, donde
el agente invitó a la cita en 4 mensajes y ofreció 3 horarios aunque el
negocio pedía 2 y 2.
"""
from __future__ import annotations

import json

import httpx

from app.insistencia import (
    alerta_invitaciones,
    cuenta_horarios,
    cuenta_invitaciones,
    es_invitacion_a_cita,
    motivo_horarios,
)
from app.llm import LlmReply
from app.main import create_app
from tests.conftest import IDENTITY, despachar, make_ctx, make_settings, mock_crm_basics

INVITACIONES = [
    "Sí. El asistente manda cotizaciones en PDF por WhatsApp.\n\nSi quieres, te agendo una cita de 15 minutos con un asesor para verlo con tu agencia.",
    "Por ahora no: el sistema no incluye cobro en línea.\n\n¿Te agendo la cita con un asesor para revisar tu caso?",
    "Te acabo de mandar un ejemplo.\n\n¿Quieres te agende una cita de 15 minutos con un asesor para ver tu caso?",
    "Si te surgen más dudas, con gusto las contesto. Y si más adelante quieres la cita con un asesor, aquí estamos.",
    "¿Quieres agendar una cita con un asesor para verlo en detalle?",
]
NO_INVITAN = [
    "Hoy cada instalación del CRM es para una sola sucursal. Si tienes dos, en la cita de 15 minutos un asesor revisa tu caso y te dice cómo se podría trabajar.",
    "¡Va! La cita es de 15 minutos por teléfono o WhatsApp. Tengo estos horarios:\n\n- Mañana viernes, 11 de diciembre, 10:00\n- Lunes, 14 de diciembre, 11:30\n\n¿Cuál te acomoda mejor?",
    "Listo, tu cita quedó para el jueves a las 10:00 a. m.",
    "Sí, hasta 3 recordatorios automáticos antes de cada cita, con botones de Confirmo, Reagendar y Cancelar.",
    "¿Qué es lo que más te gustaría automatizar en tu agencia?",
]
TRES_HORARIOS = (
    "¡Va! Tengo estos horarios:\n\n- Hoy jueves 10 a las 8:00 pm\n- Mañana viernes 11 "
    "a las 12:00 pm\n- Lunes 14 a las 5:30 pm\n\n¿Cuál prefieres?"
)


def test_reconoce_las_invitaciones_del_laboratorio():
    for texto in INVITACIONES:
        assert es_invitacion_a_cita(texto), texto


def test_no_confunde_con_invitacion_lo_que_no_lo_es():
    for texto in NO_INVITAN:
        assert not es_invitacion_a_cita(texto), texto


def test_cuenta_las_invitaciones_del_historial():
    assert cuenta_invitaciones(NO_INVITAN) == 0
    assert cuenta_invitaciones(INVITACIONES[:2] + NO_INVITAN) == 2


def test_sin_invitaciones_no_hay_alerta():
    assert alerta_invitaciones(NO_INVITAN, 2) is None
    assert alerta_invitaciones([], 2) is None


def test_justo_despues_de_invitar_no_vuelve_a_invitar():
    alerta = alerta_invitaciones([NO_INVITAN[4], INVITACIONES[0]], 2)
    assert alerta and "Tu mensaje anterior ya invitó a la cita" in alerta


def test_con_el_tope_alcanzado_ya_no_invita_aunque_el_anterior_no_fuera_invitacion():
    alerta = alerta_invitaciones([INVITACIONES[0], INVITACIONES[1], NO_INVITAN[3]], 2)
    assert alerta and "2 veces" in alerta and "el tope del negocio es 2" in alerta
    # Aceptar la cita sigue abierto: la alerta no le impide ofrecer horarios.
    assert "si en su ÚLTIMO mensaje el lead acepta o pide la cita" in alerta


def test_una_invitacion_lejana_bajo_el_tope_no_frena():
    assert alerta_invitaciones([INVITACIONES[0], NO_INVITAN[3]], 2) is None


def test_tope_cero_apaga_la_regla():
    assert alerta_invitaciones(INVITACIONES, 0) is None


def test_cuenta_horas_repetidas_y_con_am_pm():
    assert cuenta_horarios(TRES_HORARIOS) == 3
    # Dos días a la misma hora son dos horarios.
    assert cuenta_horarios("- Sábado 12, 10:00\n- Lunes 14, 10:00") == 2
    assert cuenta_horarios("¿Te queda el viernes a las 5 p. m.?") == 1
    assert cuenta_horarios("Es una cita de 15 minutos, 24/7.") == 0


def test_mas_horarios_que_el_maximo_pide_correccion_solo_si_se_ofrecieron():
    assert "ofrecía 3 horarios y el negocio pide máximo 2" in motivo_horarios(TRES_HORARIOS, True, 2)
    assert motivo_horarios(TRES_HORARIOS, False, 2) is None  # horario del negocio, no oferta
    assert motivo_horarios(TRES_HORARIOS, True, 3) is None


async def _turno(respx_mock, previos, replies, **settings):
    ctx = make_ctx(make_settings(**settings))
    rutas = mock_crm_basics(respx_mock)
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    await ctx.store.update_conversation(conv.id, greeted=True)
    for texto in previos:
        await ctx.store.add_message(conv.id, "user", "¿y qué más tiene?")
        await ctx.store.add_message(conv.id, "assistant", texto)
    ctx.llm.replies = replies
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(ctx=ctx)), base_url="http://bot.test"
    ) as client:
        await despachar(client, ctx, esperar=True, text="¿Me calcula las comisiones de mis vendedores?")
    await ctx.crm.aclose()
    return ctx, rutas


def _alertas(llamada):
    return [m["content"] for m in llamada["messages"] if m.get("role") == "system"][1:]


def _enviados(rutas):
    return [json.loads(c.request.content).get("text") for c in rutas["messages"].calls]


async def test_el_turno_lleva_la_alerta_y_corrige_si_vuelve_a_invitar(respx_mock):
    ctx, rutas = await _turno(
        respx_mock,
        INVITACIONES[:2],
        [
            LlmReply(content="Todavía no. ¿Te agendo la cita con un asesor para ver tu caso?"),
            LlmReply(content="Todavía no: las comisiones por vendedor no están incluidas."),
        ],
    )
    assert any("NO lo invites" in a for a in _alertas(ctx.llm.calls[0]))
    assert len(ctx.llm.calls) == 2  # la invitación no salió: se pidió otra
    assert "volvía a invitar a la cita" in ctx.llm.calls[1]["messages"][-1]["content"]
    assert _enviados(rutas) == ["Todavía no: las comisiones por vendedor no están incluidas."]


async def test_sin_invitaciones_previas_el_turno_queda_igual(respx_mock):
    ctx, rutas = await _turno(respx_mock, NO_INVITAN[3:5], [LlmReply(content="Todavía no están incluidas.")])
    assert not any("NO lo invites" in a for a in _alertas(ctx.llm.calls[0]))
    assert len(ctx.llm.calls) == 1


async def test_con_la_regla_apagada_no_hay_alerta(respx_mock):
    ctx, _ = await _turno(
        respx_mock,
        INVITACIONES[:2],
        [LlmReply(content="Todavía no están incluidas.")],
        max_invitaciones_cita=0,
    )
    assert not any("NO lo invites" in a for a in _alertas(ctx.llm.calls[0]))
