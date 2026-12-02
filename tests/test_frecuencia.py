"""Barbería — cada cuánto se corta el cliente (app/frecuencia.py)."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from app import turn
from app.frecuencia import BARBA, CABELLO, PREGUNTA, PREGUNTADA, hay_que_preguntar, limpiar, semanas
from app.llm import LlmReply, ToolCall
from tests.conftest import CRM_CONV_ID, crm_context, make_ctx
from tests.test_citas import AHORA, _contexto, _di


@pytest.mark.parametrize(
    "ficha, pregunta",
    [
        (None, True),
        ({}, True),
        ({"calificado": True}, True),
        ({CABELLO: 3}, False),
        ({BARBA: 2}, False),
        ({PREGUNTADA: True}, False),
        ({CABELLO: ""}, True),
    ],
)
def test_solo_se_pregunta_una_vez_y_si_no_se_sabe(ficha, pregunta):
    assert hay_que_preguntar(ficha) is pregunta


@pytest.mark.parametrize(
    "valor, sale",
    [(3, 3), (2.4, 2), ("4", 4), (" 6 ", 6), (0, None), (27, None), ("pronto", None), (True, None), (None, None)],
)
def test_semanas_validas(valor, sale):
    assert semanas(valor) == sale


def test_limpiar_quita_lo_que_no_sirve_y_deja_lo_demas():
    assert limpiar({CABELLO: "3", BARBA: 40, "notas": "x"}) == {CABELLO: 3, "notas": "x"}


def _turno(monkeypatch, ficha: dict[str, Any]):
    ctx = make_ctx()
    ctx.crm.post_typing = AsyncMock()
    ctx.crm.post_handoff = AsyncMock()
    ctx.crm.put_ficha = AsyncMock(return_value={"ficha": {}})
    ctx.crm.get_profile = AsyncMock(return_value=None)
    ctx.crm.sondear_agenda = AsyncMock(return_value=True)
    ctx.crm.send_message = AsyncMock(return_value={"message": {"id": "msg_out"}})
    base = crm_context(conv_id=CRM_CONV_ID)
    contexto = {**base, **_contexto(), "contact": {**(base.get("contact") or {}), "ficha": ficha}}
    monkeypatch.setattr("app.turn._fetch_context", AsyncMock(return_value=contexto))
    monkeypatch.setattr(turn, "utcnow", lambda: AHORA)
    return ctx


async def test_lo_que_dice_el_cliente_se_guarda_en_semanas(monkeypatch):
    ctx = _turno(monkeypatch, {PREGUNTADA: True})
    ctx.llm.replies = [
        LlmReply(
            content=None,
            tool_calls=[ToolCall(id="t1", name="update_ficha", arguments={CABELLO: 3, BARBA: "2"})],
        ),
        LlmReply(content="¡Gracias! Lo tengo en cuenta. 💈"),
    ]
    assert await _di(ctx, "El cabello cada 3 semanas y la barba cada 2") == ["¡Gracias! Lo tengo en cuenta. 💈"]
    ctx.crm.put_ficha.assert_awaited_once_with(CRM_CONV_ID, {CABELLO: 3, BARBA: 2})


async def test_sin_cita_nueva_no_se_pregunta(monkeypatch):
    ctx = _turno(monkeypatch, {})
    ctx.llm.replies = [LlmReply(content="El corte cuesta $200. 💈")]
    [texto] = await _di(ctx, "¿Cuánto cuesta el corte?")
    assert PREGUNTA not in texto
    ctx.crm.put_ficha.assert_not_awaited()


def _rt(**kw: Any):
    from types import SimpleNamespace

    return SimpleNamespace(**{"booking_confirmation": {"label": "x"}, "handoff_reason": None, **kw})


def _ctx(ficha: dict[str, Any] | None) -> dict[str, Any]:
    return {"contact": {"id": "ct_1", "ficha": ficha}}


def test_al_apartar_se_pregunta_despues_de_la_confirmacion():
    texto, pregunto = turn._con_pregunta_de_frecuencia("Listo, tu cita quedó confirmada. 🎉", _rt(), _ctx({}))
    assert pregunto is True
    assert texto == f"Listo, tu cita quedó confirmada. 🎉\n\n{PREGUNTA}"


@pytest.mark.parametrize(
    "rt, ficha",
    [
        (_rt(booking_confirmation=None), {}),  # no apartó (o solo movió)
        (_rt(handoff_reason="modelo"), {}),  # pasa con una persona
        (_rt(), {PREGUNTADA: True}),  # ya se le preguntó
        (_rt(), {CABELLO: 3}),  # ya se sabe
    ],
)
def test_no_se_pregunta(rt, ficha):
    assert turn._con_pregunta_de_frecuencia("Hola", rt, _ctx(ficha)) == ("Hola", False)


def test_sin_contexto_de_contacto_si_se_pregunta():
    assert turn._con_pregunta_de_frecuencia("Listo", _rt(), {})[1] is True
