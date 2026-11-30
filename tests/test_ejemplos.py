"""Agencia (Treviño AI) — Nea manda el ejemplo del giro (`POST /api/bot/biblioteca`).

El modelo solo dice el giro; el archivo lo elige el CRM. La herramienta existe
solo si el contexto trae `biblioteca` y el perfil la tiene encendida.
"""
from __future__ import annotations

import json
from datetime import timedelta

import httpx

from app.followup import FollowupWorker
from app.llm import LlmReply, ToolCall
from app.main import create_app
from app.profile import BusinessProfile
from app.state import utcnow
from app.tools import CLAVE_DE_HERRAMIENTA, ejemplos_del_contexto
from tests.conftest import (
    CRM_CONV_ID,
    CRM_URL,
    IDENTITY,
    crm_context,
    despachar,
    make_ctx,
    mock_crm_basics,
)

BARBERIAS = "Barberías y estéticas"
BIBLIOTECA = {"giros": [BARBERIAS, "General"], "formatos": ["imagen"], "enviados": []}


class _Perfil:
    def __init__(self, perfil: BusinessProfile) -> None:
        self._p = perfil

    async def get(self) -> BusinessProfile:
        return self._p


def _pide(giro=BARBERIAS, formato="imagen", reenviar=False, id_="e"):
    return ToolCall(
        id=id_,
        name="enviar_ejemplo",
        arguments={"giro": giro, "formato": formato, "reenviar": reenviar},
    )


def _herramienta(llamada):
    return next(
        (t["function"] for t in llamada["tools"] or [] if t["function"]["name"] == "enviar_ejemplo"),
        None,
    )


async def _turno(respx_mock, replies, *, biblioteca=BIBLIOTECA, tools=None, respuesta=None):
    ctx = make_ctx()
    ctx.profile = _Perfil(BusinessProfile(agent_name="Dani", tools=tools))
    rutas = mock_crm_basics(respx_mock)
    contexto = crm_context()
    if biblioteca is not None:
        contexto["biblioteca"] = biblioteca
    rutas["context"].mock(return_value=httpx.Response(200, json=contexto))
    ruta = respx_mock.post(f"{CRM_URL}/api/bot/biblioteca")
    if isinstance(respuesta, Exception):
        ruta.mock(side_effect=respuesta)
    else:
        ruta.mock(
            return_value=respuesta
            or httpx.Response(
                200,
                json={"messageId": "m9", "titulo": "Cita en una barbería", "giro": BARBERIAS,
                      "general": False, "status": "sent"},
            )
        )
    ctx.llm.replies = replies
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(ctx=ctx)), base_url="http://bot.test"
    ) as client:
        await despachar(client, ctx, esperar=True, text="tengo una barbería, ¿cómo se vería?")
    await ctx.crm.aclose()
    return ctx, rutas, ruta


def _resultados(ctx):
    return [
        json.loads(m["content"])
        for m in ctx.llm.calls[-1]["messages"]
        if m.get("role") == "tool"
    ]


def test_el_contexto_se_limpia_y_general_se_vuelve_otro():
    assert CLAVE_DE_HERRAMIENTA["enviar_ejemplo"] == "biblioteca"
    assert ejemplos_del_contexto({"biblioteca": BIBLIOTECA}) == {
        "giros": [BARBERIAS, "Otro"], "formatos": ["imagen"], "enviados": [],
    }
    sin_general = ejemplos_del_contexto({"biblioteca": {"giros": [" A ", 3], "formatos": ["video", "pdf"]}})
    assert sin_general == {"giros": ["A"], "formatos": ["video"], "enviados": []}
    for nada in (None, {}, {"biblioteca": []}, {"biblioteca": {"giros": ["A"]}},
                 {"biblioteca": {"giros": [], "formatos": ["imagen"]}}):
        assert ejemplos_del_contexto(nada) is None


async def test_manda_el_del_giro_y_contesta(respx_mock):
    ctx, rutas, ruta = await _turno(
        respx_mock,
        [LlmReply(content=None, tool_calls=[_pide()]), LlmReply(content="Así se vería en tu barbería.")],
    )
    primera = ctx.llm.calls[0]
    propiedades = _herramienta(primera)["parameters"]["properties"]
    assert propiedades["giro"]["enum"] == [BARBERIAS, "Otro"]
    assert propiedades["formato"]["enum"] == ["imagen"]
    assert "Mándale UNA imagen" in primera["messages"][0]["content"]
    assert json.loads(ruta.calls[0].request.content) == {
        "conversationId": CRM_CONV_ID, "giro": BARBERIAS, "formato": "imagen", "reenviar": False,
    }
    (r,) = _resultados(ctx)
    assert r["ok"] is True and r["enviado"] == "Cita en una barbería"
    assert "Salió el general" not in r["nota"]
    assert rutas["messages"].called


async def test_si_salio_el_general_se_le_avisa(respx_mock):
    ctx, _, _ = await _turno(
        respx_mock,
        [LlmReply(content=None, tool_calls=[_pide("Otro")]), LlmReply(content="Mira este ejemplo.")],
        respuesta=httpx.Response(200, json={"titulo": "General", "general": True}),
    )
    assert "Salió el general" in _resultados(ctx)[0]["nota"]


async def test_uno_por_turno_y_solo_giros_de_la_lista(respx_mock):
    ctx, _, ruta = await _turno(
        respx_mock,
        [
            LlmReply(
                content=None,
                tool_calls=[
                    _pide("Inventado", id_="a"),
                    _pide(formato="video", id_="b"),
                    _pide(id_="c"),
                    _pide("Otro", id_="d"),
                ],
            ),
            LlmReply(content="Así se vería."),
        ],
    )
    assert [r.get("error") for r in _resultados(ctx)] == [
        "giro_desconocido", "sin_ejemplo", None, "limite",
    ]
    assert ruta.call_count == 1


async def test_el_rechazo_del_crm_vuelve_al_modelo(respx_mock):
    ctx, rutas, _ = await _turno(
        respx_mock,
        [LlmReply(content=None, tool_calls=[_pide()]), LlmReply(content="Te lo dejé arriba.")],
        respuesta=httpx.Response(409, json={"error": {"code": "ya_enviado", "message": "Está arriba."}}),
    )
    assert _resultados(ctx) == [{"ok": False, "error": "ya_enviado", "detalle": "Está arriba."}]
    assert rutas["messages"].called


async def test_sin_respuesta_del_crm_no_se_reintenta_y_si_contesta(respx_mock):
    """Pudo haber salido: otro intento le mandaría dos."""
    ctx, rutas, ruta = await _turno(
        respx_mock,
        [
            LlmReply(content=None, tool_calls=[_pide(id_="a"), _pide(id_="b")]),
            LlmReply(content="Te cuento cómo funciona."),
        ],
        respuesta=httpx.ReadTimeout("lento"),
    )
    assert [r["error"] for r in _resultados(ctx)] == ["crm_error", "limite"]
    assert ruta.call_count == 1
    assert rutas["messages"].called


async def test_ya_mandado_se_le_dice(respx_mock):
    ctx, _, _ = await _turno(
        respx_mock,
        [LlmReply(content="¿Te late agendar?")],
        biblioteca={**BIBLIOTECA, "enviados": ["Cita en una barbería"]},
    )
    sistema = ctx.llm.calls[0]["messages"][0]["content"]
    assert "Ya le mandaste «Cita en una barbería»" in sistema
    assert "Mándale UNA imagen" not in sistema


async def test_apagada_o_sin_biblioteca_no_existe(respx_mock):
    for extra in ({"tools": frozenset({"ficha"})}, {"biblioteca": None}):
        ctx, _, ruta = await _turno(
            respx_mock,
            # Aunque el modelo la pida de memoria, no sale nada.
            [LlmReply(content=None, tool_calls=[_pide()]), LlmReply(content="Claro, te explico.")],
            **extra,
        )
        assert _herramienta(ctx.llm.calls[0]) is None
        assert "EJEMPLOS: con enviar_ejemplo" not in ctx.llm.calls[0]["messages"][0]["content"]
        assert _resultados(ctx)[0]["ok"] is False
        assert not ruta.called


async def test_el_seguimiento_no_ve_los_ejemplos(respx_mock):
    """Se piensa sin herramientas: podría decir que mandó uno sin mandarlo."""
    ctx = make_ctx()
    ctx.profile = _Perfil(BusinessProfile(agent_name="Dani"))
    ctx.llm.replies = [LlmReply(content="¿Seguimos?")]
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    await ctx.store.add_message(conv.id, "user", "tengo una barbería")
    await ctx.store.update_conversation(
        conv.id,
        crm_conversation_id=CRM_CONV_ID,
        greeted=True,
        followup_due_at=utcnow() - timedelta(minutes=1),
    )
    respx_mock.get(f"{CRM_URL}/api/bot/context").mock(
        return_value=httpx.Response(200, json={**crm_context(), "biblioteca": BIBLIOTECA})
    )
    respx_mock.post(f"{CRM_URL}/api/bot/messages").mock(
        return_value=httpx.Response(200, json={"messageId": "m1"})
    )
    await FollowupWorker(ctx).tick()
    assert len(ctx.llm.calls) == 1
    assert "enviar_ejemplo" not in ctx.llm.calls[0]["messages"][0]["content"]
    await ctx.crm.aclose()
