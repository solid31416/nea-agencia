"""Agencia: el seguimiento solo sale en el horario de `FOLLOWUP_WINDOW`."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest

from app.followup import FollowupWorker, en_horario
from app.llm import LlmReply
from tests.conftest import (
    CRM_CONV_ID,
    CRM_URL,
    IDENTITY,
    crm_context,
    make_ctx,
)

MX = ZoneInfo("America/Mexico_City")
HORARIO = "10:00-15:00"


def local(dia: int, hora: int, minuto: int = 0) -> datetime:
    """Una hora de México, en UTC como la maneja Nea."""
    return datetime(2026, 11, dia, hora, minuto, tzinfo=MX).astimezone(timezone.utc)


@pytest.mark.parametrize(
    ("hora", "minuto", "sale"),
    [(0, 10, False), (3, 56, False), (9, 59, False), (10, 0, True),
     (12, 30, True), (14, 59, True), (15, 0, False), (20, 0, False)],
)
def test_de_10_a_3_hora_local(hora, minuto, sale):
    assert en_horario(HORARIO, local(30, hora, minuto), MX) is sale


def test_vacio_es_siempre_y_mal_escrito_es_nunca():
    mediodia = local(30, 12)
    assert en_horario("", local(30, 3, 56), MX) is True
    assert en_horario("  ", local(30, 3, 56), MX) is True
    for malo in ("10-15", "10:00", "25:00-26:00", "15:00-10:00", "12:00-12:00", "siempre"):
        assert en_horario(malo, mediodia, MX) is False, malo


def test_lo_que_espera_siempre_cabe_en_las_24_horas():
    """Con 4 horas y de 10 a 3, la espera más larga es menor a 24 h."""
    for minuto in range(0, 24 * 60, 5):
        ultimo = local(29, 0) + timedelta(minutes=minuto)
        sale = ultimo + timedelta(hours=4)
        while not en_horario(HORARIO, sale, MX):
            sale += timedelta(minutes=1)
        assert sale - ultimo < timedelta(hours=24)


async def preparar(respx_mock, *, window_open: bool = True):
    ctx = make_ctx()
    ctx.settings.followup_window = HORARIO
    ctx.settings.agent_timezone = "America/Mexico_City"
    ctx.llm.replies = [LlmReply(content="¿Seguimos donde nos quedamos?")]
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    await ctx.store.add_message(conv.id, "user", "10 ventas")
    # Programado ANTES de existir el horario, para las 12:10 a. m.
    await ctx.store.update_conversation(
        conv.id,
        crm_conversation_id=CRM_CONV_ID,
        greeted=True,
        followup_due_at=local(30, 0, 10),
    )
    contexto = respx_mock.get(f"{CRM_URL}/api/bot/context").mock(
        return_value=httpx.Response(200, json=crm_context(window_open=window_open))
    )
    mensajes = respx_mock.post(f"{CRM_URL}/api/bot/messages").mock(
        return_value=httpx.Response(200, json={"messageId": "m1"})
    )
    return ctx, conv, contexto, mensajes


async def test_de_madrugada_espera_y_sale_una_sola_vez_a_las_10(respx_mock):
    ctx, conv, contexto, mensajes = await preparar(respx_mock)
    worker = FollowupWorker(ctx)

    for cuando in (local(30, 0, 11), local(30, 3, 56), local(30, 9, 59)):
        await worker.tick(cuando)
    assert contexto.call_count == 0
    assert mensajes.call_count == 0
    assert ctx.store.conversations[conv.id].followup_sent is False  # sigue pendiente

    await worker.tick(local(30, 10, 0))
    await worker.tick(local(30, 10, 1))
    assert mensajes.call_count == 1
    assert ctx.store.conversations[conv.id].followup_sent is True
    await ctx.crm.aclose()


async def test_despues_de_las_3_espera_al_dia_siguiente(respx_mock):
    ctx, conv, _, mensajes = await preparar(respx_mock)
    worker = FollowupWorker(ctx)
    await ctx.store.update_conversation(conv.id, followup_due_at=local(29, 15, 0))

    await worker.tick(local(29, 15, 0))
    assert mensajes.call_count == 0
    await worker.tick(local(30, 10, 0))
    assert mensajes.call_count == 1
    await ctx.crm.aclose()


async def test_en_horario_pero_sin_ventana_de_24_horas_no_sale(respx_mock):
    ctx, _, contexto, mensajes = await preparar(respx_mock, window_open=False)
    await FollowupWorker(ctx).tick(local(30, 10, 0))
    assert contexto.call_count == 1
    assert mensajes.call_count == 0
    await ctx.crm.aclose()
