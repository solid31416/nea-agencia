"""Barbería — cancelar una cita (app/cancelacion.py).

30 nov 2026, en vivo: «Me puedes cancelar la cita» → el agente la pasó al
equipo, y el cliente preguntó «Pero tú cancelarla no puedes?». Ahora puede,
pero solo la cita que el cliente confirmó: la pregunta es fija, con los datos
del CRM, y el «sí» lo comprueba el código.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from app import turn
from app.cancelacion import (
    dice_cancelada,
    pregunta_vigente,
    respuesta_del_lead,
    texto_cancelada,
    texto_pregunta,
    ya_se_pregunto,
)
from app.citas import cita_equivocada, citas_del_contexto, citas_del_crm
from app.crm import AgendaUnavailable, CrmClient, CrmConflict, CrmError
from app.llm import LlmExhausted, LlmReply, ToolCall
from app.prompt import _booking_lines, build_system_prompt
from app.profile import BusinessProfile
from app.state import BotMessage, OfferedSlot
from app.tools import (
    CANCELAR_SCHEMA,
    ToolRuntime,
    con_cancelar,
    profesionales_del_contexto,
    solo_encendidas,
    tool_schemas,
)
from tests.conftest import CRM_CONV_ID, IDENTITY, make_ctx
from tests.test_citas import AHORA, HIJO_1500, HOY_1430, MARTES_10, TZ, _contexto, _di, _turno

SUYA = {
    "id": "bk_1",
    "startUtc": "2026-12-01T20:00:00.000Z",
    "label": "mañana martes, 1 de diciembre, 14:00 con pichibarber",
    "paraQuien": None,
}
DEL_HIJO = {
    "id": "bk_2",
    "startUtc": "2026-12-01T21:00:00.000Z",
    "label": "mañana martes, 1 de diciembre, 15:00 con Toño barber",
    "paraQuien": "hijo",
}
PREGUNTA = (
    "¿Confirmas que cancele la cita de mañana martes, 1 de diciembre, 14:00 con "
    "pichibarber? Responde «sí» para cancelarla. 📅"
)


def _leida(cita: dict[str, Any]) -> dict[str, Any]:
    return citas_del_crm([cita])[0]


# --- La pregunta y el «sí» ----------------------------------------------------


def test_la_pregunta_y_el_aviso_llevan_los_datos_de_la_agenda():
    assert texto_pregunta(_leida(SUYA)) == PREGUNTA
    assert "(para: hijo)?" in texto_pregunta(_leida(DEL_HIJO))
    assert texto_cancelada(_leida(SUYA)) == f"Listo, quedó cancelada la cita de {SUYA['label']}. 📅"


def test_un_emoji_no_esconde_que_dice_cancelada():
    assert _miente("Tu cita quedó cancelada 😊 ¿Te ayudo en algo más?", SUYA)


def test_solo_vale_si_lo_ultimo_fue_la_pregunta_de_esa_cita():
    suya, hijo = _leida(SUYA), _leida(DEL_HIJO)
    assert ya_se_pregunto(PREGUNTA, suya)
    assert ya_se_pregunto(f"Listo, la otra ya quedó.\n\n{PREGUNTA}", suya)
    assert not ya_se_pregunto(PREGUNTA, hijo)
    assert not ya_se_pregunto("¿Quieres cancelar o cambiar tu cita?", suya)
    assert not ya_se_pregunto(None, suya)
    # Misma hora y barbero, pero una es la del hijo.
    assert not ya_se_pregunto(PREGUNTA, {**suya, "para_quien": "hijo"})
    # La movieron mientras contestaba.
    assert not ya_se_pregunto(PREGUNTA, {**suya, "label": suya["label"].replace("14:00", "16:00")})


def test_la_pregunta_caduca():
    assert pregunta_vigente(PREGUNTA, AHORA - timedelta(minutes=59), AHORA) == PREGUNTA
    assert pregunta_vigente(PREGUNTA, AHORA - timedelta(minutes=61), AHORA) is None
    assert pregunta_vigente(PREGUNTA, None, AHORA) is None


@pytest.mark.parametrize(
    "texto",
    [
        "Sí", "si", "SIII", "Sí, cancélala", "Sí cancela la cita", "cancélala", "Cancelala porfa",
        "va", "ok", "dale", "sale", "simón", "claro", "por favor", "confirmo", "👍", "adelante",
        "Sí, ya no voy a poder ir", "No voy a poder ir, cancélala", "ya no puedo, cancela",
        "[Nota de voz del lead, transcrita]: Sí, por favor.",
        "Sí, cancélala y apártame otra para el jueves",
    ],
)  # fmt: skip
def test_un_si_es_un_si(texto):
    assert respuesta_del_lead(texto) == "si"


@pytest.mark.parametrize(
    "texto",
    [
        "No", "nel", "no gracias", "No, déjala así", "mejor no", "Déjala", "no la canceles",
        "No, no me la canceles", "ya no la quiero cancelar, mejor no", "No quiero cancelar",
        "siempre sí voy", "Sí voy a ir", "sí puedo ir", "todavía no", "espera", "espérame tantito",
        "mejor cámbiala", "Sí, pero mejor muévela al jueves", "quiero reagendar",
        "si la cancelo me cobran", "[Nota de voz del lead, transcrita]: No.",
    ],
)  # fmt: skip
def test_lo_que_no_la_cancela(texto):
    assert respuesta_del_lead(texto) == "no"


@pytest.mark.parametrize(
    ("texto", "es"),
    [
        ("¿me cobran algo si cancelas?", "no"),
        ("y si llego tarde?", "no"),
        ("Pero tú cancelarla no puedes?", "no"),
        ("mmm", "otra"),
        ("a las 5", "otra"),
        ("", "otra"),
        (None, "otra"),
    ],
)
def test_ante_la_duda_no_es_un_si(texto, es):
    assert respuesta_del_lead(texto) == es


# --- Decir que quedó cancelada sin que sea cierto -----------------------------


def _miente(texto: str, *citas: dict[str, Any], otra: dict[str, Any] | None = None) -> bool:
    return dice_cancelada(
        texto, [_leida(c) for c in citas], tz=TZ, otra=_leida(otra) if otra else None
    )


@pytest.mark.parametrize(
    "texto",
    [
        "Listo, tu cita quedó cancelada.",
        "Tu cita de mañana a las 14:00 con pichibarber ya está cancelada.",
        "Listo, cancelada. Si quieres otra, aquí estoy.",
        "¡Hecho! Cancelé tu cita de mañana.",
        "Ya la cancelé 👍",
        "No te preocupes, tu cita quedó cancelada.",
    ],
)
def test_dice_que_la_cancelo_y_sigue_en_la_agenda(texto):
    assert _miente(texto, SUYA)


@pytest.mark.parametrize(
    "texto",
    [
        PREGUNTA,
        "¿Quieres que cancele tu cita o prefieres cambiarla?",
        "Tu cita no está cancelada: sigue en pie mañana a las 14:00.",
        "Si no llegas en 10 minutos, tu cita queda cancelada.",
        "Claro, ya le aviso al equipo para que te confirmen la cancelación.",
        "Le pido al equipo que la cancele.",
        "Para cancelar, avisa con 2 horas de anticipación.",
        "Tu cita sigue en pie: mañana martes, 1 de diciembre, 14:00 con pichibarber.",
    ],
)
def test_hablar_de_cancelar_no_es_decir_que_ya_quedo(texto):
    assert not _miente(texto, SUYA)


@pytest.mark.parametrize(
    "texto",
    [
        "La cita de tu hijo quedó cancelada.",
        "La de las 15:00 ya está cancelada.",
        "La de las 3 de la tarde quedó cancelada.",
        "La de las 3 ya está cancelada.",
        "Sí, ya la cancelé: la de tu hijo de mañana a las 15:00.",
    ],
)
def test_con_la_del_hijo_cancelada_se_puede_decir_si_queda_claro_cual(texto):
    assert not _miente(texto, SUYA, otra=DEL_HIJO)


@pytest.mark.parametrize(
    "texto",
    [
        # Lo encontró la conversación completa contra el CRM: el cliente dijo
        # «Sí» para cancelar la SUYA, el modelo no la canceló y esto salía.
        "Listo, tu cita quedó cancelada.",
        "Tu cita de las 14:00 quedó cancelada.",
        "La de las 2 de la tarde ya quedó cancelada.",
        "La de tu hijo de las 2 ya quedó cancelada.",
        "Las citas de las 14:00 y las 15:00 quedaron canceladas.",
        "Ya la cancelé.",
    ],
)
def test_con_la_del_hijo_cancelada_no_pasa_que_la_suya_tambien(texto):
    assert _miente(texto, SUYA, otra=DEL_HIJO)


def test_casos_en_que_no_se_distinguen():
    # Si el hijo tiene otra activa, decir «la de tu hijo» no basta.
    otra_del_hijo = {**DEL_HIJO, "startUtc": "2026-12-02T18:00:00.000Z"}
    assert _miente("La cita de tu hijo quedó cancelada.", otra_del_hijo, otra=DEL_HIJO)
    # Sin citas activas no hay con qué comparar.
    assert not _miente("Tu cita quedó cancelada.")


def test_nombrar_la_cancelada_no_es_decir_mal_la_que_queda():
    contexto = _contexto(MARTES_10)
    for texto in (
        "La cita de hoy a las 15:00 con Toño quedó cancelada.",
        "La cita de hoy a las 15:00 con Toño quedó cancelada. La tuya sigue en pie mañana a las 10:00.",
    ):
        assert not cita_equivocada(
            texto,
            citas_del_contexto(contexto) or [],
            profesionales=profesionales_del_contexto(contexto),
            tz=TZ,
            ahora=AHORA,
        )


# --- El CRM ---------------------------------------------------------------------


class _Agenda:
    """Como la ruta del CRM: primero dice cuál sería; con `confirmed`, la cancela."""

    def __init__(self, *citas: dict[str, Any]) -> None:
        self.citas = list(citas)
        self.cuerpos: list[dict[str, Any]] = []
        self.respuesta: httpx.Response | None = None

    @property
    def confirmadas(self) -> list[dict[str, Any]]:
        return [c["confirmed"] for c in self.cuerpos if "confirmed" in c]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/bot/bookings/cancel" and request.method == "POST"
        cuerpo = json.loads(request.content)
        self.cuerpos.append(cuerpo)
        if self.respuesta is not None:
            return self.respuesta
        confirmada = cuerpo.get("confirmed")
        if confirmada:
            cita = next(c for c in self.citas if c["id"] == confirmada["bookingId"])
            if cita["startUtc"] != confirmada["startUtc"]:
                return self._conflicto("booking_changed")
            self.citas.remove(cita)
            return httpx.Response(200, json={"cancelled": True, "booking": cita})
        if not self.citas:
            return httpx.Response(404, json={"error": {"code": "not_found", "message": "x"}})
        quien = cuerpo.get("paraQuien")
        candidatas = [
            c for c in self.citas if quien is None or (c["paraQuien"] or "cliente") == quien
        ]
        if len(candidatas) != 1:
            return self._conflicto("which_booking")
        return httpx.Response(200, json={"cancelled": False, "booking": candidatas[0]})

    def _conflicto(self, code: str) -> httpx.Response:
        return httpx.Response(
            409,
            json={"error": {"code": code, "message": "x"}, "slots": [], "bookings": self.citas},
        )


def _cliente(agenda: _Agenda) -> CrmClient:
    cliente = CrmClient("https://crm.test", "llave-de-prueba")
    cliente._http = httpx.AsyncClient(
        base_url="https://crm.test", transport=httpx.MockTransport(agenda)
    )
    return cliente


async def test_lo_que_viaja_al_crm():
    agenda = _Agenda(SUYA, DEL_HIJO)
    crm = _cliente(agenda)
    r = await crm.cancel_own_booking(CRM_CONV_ID, para_quien="hijo")
    assert r["booking"]["id"] == "bk_2"
    confirmada = {"bookingId": "bk_2", "startUtc": DEL_HIJO["startUtc"]}
    assert (await crm.cancel_own_booking(CRM_CONV_ID, confirmed=confirmada))["cancelled"] is True
    assert agenda.cuerpos == [
        {"conversationId": CRM_CONV_ID, "paraQuien": "hijo"},
        {"conversationId": CRM_CONV_ID, "confirmed": confirmada},
    ]
    await crm.aclose()


async def test_los_errores_del_crm_no_apagan_la_agenda():
    agenda = _Agenda()
    crm = _cliente(agenda)
    with pytest.raises(CrmConflict) as sin_cita:
        await crm.cancel_own_booking(CRM_CONV_ID)
    assert sin_cita.value.code == "no_booking"
    # Un CRM viejo no tiene la ruta: es un error de esta petición y nada más.
    for respuesta in (httpx.Response(404, text="<html>"), httpx.Response(500)):
        agenda.respuesta = respuesta
        with pytest.raises(CrmError) as error:
            await crm.cancel_own_booking(CRM_CONV_ID)
        assert not isinstance(error.value, (AgendaUnavailable, CrmConflict))
    await crm.aclose()


# --- La herramienta ---------------------------------------------------------------


async def _runtime(
    agenda: _Agenda, *, ultimo: str | None = None, respuesta: str | None = None
) -> ToolRuntime:
    ctx = make_ctx()
    await ctx.crm.aclose()
    ctx.crm = _cliente(agenda)
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    contexto = _contexto(*agenda.citas)
    return ToolRuntime(
        ctx,
        conv,
        CRM_CONV_ID,
        profesionales=profesionales_del_contexto(contexto),
        citas=citas_del_contexto(contexto),
        puede_cancelar=True,
        ultimo_de_nea=ultimo,
        respuesta=respuesta,
    )


async def test_pedirla_no_la_cancela_manda_la_pregunta():
    agenda = _Agenda(SUYA)
    rt = await _runtime(agenda, respuesta="Sí, cancela mi cita ya, por favor")
    # Ni aunque el modelo insista en el mismo turno.
    for _ in range(2):
        r = await rt.execute("cancel_booking", {"confirmacion": True})
        assert r["error"] == "falta_que_confirme"
    assert agenda.confirmadas == []
    assert rt.finalize_reply("Listo, tu cita quedó cancelada") == PREGUNTA


async def test_con_el_si_cancela_esa_y_lo_dice_con_sus_datos():
    agenda = _Agenda(SUYA)
    rt = await _runtime(agenda, ultimo=PREGUNTA, respuesta="Sí, cancélala")
    await rt._ctx.store.replace_offered_slots(
        rt._conv.id, [OfferedSlot(rt._conv.id, AHORA, None, "16:00")]
    )
    r = await rt.execute("cancel_booking", {})
    assert r["ok"] is True
    assert agenda.confirmadas == [{"bookingId": "bk_1", "startUtc": SUYA["startUtc"]}]
    assert rt.citas == []
    # Otro «sí» no puede apartar lo que se había ofrecido.
    assert await rt._ctx.store.get_offered_slots(rt._conv.id) == []
    assert rt.finalize_reply("lo que sea") == (
        f"Listo, quedó cancelada la cita de {SUYA['label']}. 📅\n\n"
        "Si quieres apartar otra, dime qué día te acomoda. 💈"
    )
    # Repetirla en el mismo turno no cambia nada.
    assert (await rt.execute("cancel_booking", {}))["error"] == "sin_cita"
    assert len(agenda.confirmadas) == 1 and "quedó cancelada" in rt.finalize_reply("x")


@pytest.mark.parametrize("respuesta", ["mejor no", "mejor cámbiala al jueves", "¿me cobran?"])
async def test_sin_un_si_no_se_cancela_y_el_modelo_contesta(respuesta):
    agenda = _Agenda(SUYA)
    rt = await _runtime(agenda, ultimo=PREGUNTA, respuesta=respuesta)
    assert (await rt.execute("cancel_booking", {}))["error"] == "no_la_acepto"
    assert agenda.confirmadas == []
    assert rt.finalize_reply("Tu cita sigue en pie.") == "Tu cita sigue en pie."


async def test_si_no_se_entiende_se_vuelve_a_preguntar():
    agenda = _Agenda(SUYA)
    rt = await _runtime(agenda, ultimo=PREGUNTA, respuesta="mmm")
    assert (await rt.execute("cancel_booking", {}))["error"] == "falta_que_confirme"
    assert agenda.confirmadas == [] and rt.finalize_reply("x") == PREGUNTA


async def test_el_si_de_una_no_cancela_la_otra():
    agenda = _Agenda(SUYA, DEL_HIJO)
    rt = await _runtime(agenda, ultimo=PREGUNTA, respuesta="sí")
    assert (await rt.execute("cancel_booking", {"para_quien": "hijo"}))["error"] == (
        "falta_que_confirme"
    )
    assert agenda.confirmadas == []


async def test_con_dos_y_sin_decir_cual_no_elige():
    agenda = _Agenda(SUYA, DEL_HIJO)
    rt = await _runtime(agenda, ultimo=PREGUNTA, respuesta="sí")
    r = await rt.execute("cancel_booking", {})
    assert r["error"] == "cual_cita" and len(r["citas"]) == 2
    assert agenda.confirmadas == [] and rt.texto_cancelacion() is None


async def test_cancelar_las_dos_va_una_por_una():
    agenda = _Agenda(SUYA, DEL_HIJO)
    rt = await _runtime(agenda, respuesta="cancela las dos")
    assert (await rt.execute("cancel_booking", {"para_quien": "cliente"}))["error"] == (
        "falta_que_confirme"
    )
    assert (await rt.execute("cancel_booking", {"para_quien": "hijo"}))["error"] == "una_a_la_vez"
    assert rt.finalize_reply("x") == PREGUNTA

    rt = await _runtime(agenda, ultimo=PREGUNTA, respuesta="sí")
    assert (await rt.execute("cancel_booking", {"para_quien": "cliente"}))["ok"] is True
    # La otra necesita su propio «sí», y la pregunta sale junto con el aviso.
    assert (await rt.execute("cancel_booking", {"para_quien": "hijo"}))["error"] == (
        "falta_que_confirme"
    )
    assert [c["bookingId"] for c in agenda.confirmadas] == ["bk_1"]
    assert rt.finalize_reply("x") == (
        f"{texto_cancelada(_leida(SUYA))}\n\n{texto_pregunta(_leida(DEL_HIJO))}"
    )


async def test_si_el_equipo_la_movio_no_se_cancela():
    movida = {
        **SUYA,
        "startUtc": "2026-12-01T22:00:00.000Z",
        "label": "mañana martes, 1 de diciembre, 16:00 con pichibarber",
    }
    # La movió antes de este turno: se pregunta por la hora nueva.
    agenda = _Agenda(movida)
    rt = await _runtime(agenda, ultimo=PREGUNTA, respuesta="sí")
    assert (await rt.execute("cancel_booking", {}))["error"] == "falta_que_confirme"
    assert "16:00" in rt.finalize_reply("x") and agenda.confirmadas == []

    # La movió entre los dos pasos: el CRM no la cancela.
    agenda = _Agenda(SUYA)
    rt = await _runtime(agenda, ultimo=PREGUNTA, respuesta="sí")
    normal = rt._ctx.crm.cancel_own_booking

    async def la_mueven(conv_id, para_quien=None, confirmed=None):
        if confirmed:
            agenda.citas = [movida]
        return await normal(conv_id, para_quien, confirmed)

    rt._ctx.crm.cancel_own_booking = la_mueven
    r = await rt.execute("cancel_booking", {})
    assert r["error"] == "la_cita_cambio" and "16:00" in r["citas"][0]["label"]
    assert rt.cancelada is None and [c["label"] for c in rt.citas] == [movida["label"]]


async def test_si_el_crm_falla_no_se_da_por_cancelada():
    agenda = _Agenda(SUYA)
    agenda.respuesta = httpx.Response(500)
    rt = await _runtime(agenda, ultimo=PREGUNTA, respuesta="sí")
    assert (await rt.execute("cancel_booking", {}))["error"] == "crm_error"
    assert rt.texto_cancelacion() is None and rt.citas


async def test_si_pasa_con_una_persona_no_se_queda_esperando_un_si():
    rt = await _runtime(_Agenda(SUYA), respuesta="cancela")
    await rt.execute("cancel_booking", {})
    await rt.execute("handoff", {"reason": "pidió una persona"})
    assert rt.finalize_reply("Te paso con el equipo.") == "Te paso con el equipo."


async def test_sin_permiso_la_herramienta_no_existe():
    agenda = _Agenda(SUYA)
    rt = await _runtime(agenda, ultimo=PREGUNTA, respuesta="sí")
    rt.puede_cancelar = False
    assert (await rt.execute("cancel_booking", {}))["ok"] is False
    assert agenda.cuerpos == []


def test_quien_ve_la_herramienta():
    assert con_cancelar(tool_schemas(True), False) == tool_schemas(True)
    todas = con_cancelar(tool_schemas(True), True)
    assert CANCELAR_SCHEMA in todas

    class Perfil:
        def permite(self, clave: str) -> bool:
            return clave != "reprogramar"

    # Se apaga con «Cambiar o cancelar citas».
    assert CANCELAR_SCHEMA not in solo_encendidas(todas, Perfil())


async def test_el_prompt_solo_cambia_si_se_puede_cancelar():
    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    kw: dict[str, Any] = {
        "profile": BusinessProfile(),
        "context": _contexto(MARTES_10),
        "conv": conv,
        "now": AHORA,
    }
    antes, ahora = build_system_prompt(**kw), build_system_prompt(**kw, cancelar=True)
    assert "Si quiere CANCELAR: handoff" in antes and "cancel_booking" not in antes
    assert "Si quiere CANCELAR: handoff" not in ahora
    assert "- cancel_booking:" in ahora and "llama cancel_booking en cuanto lo pida" in ahora
    # Los NUNCA quedan iguales.
    assert antes[antes.index("NUNCA:\n") :] == ahora[ahora.index("NUNCA:\n") :]
    await ctx.crm.aclose()


# --- El turno completo --------------------------------------------------------------


def _llama(nombre: str = "cancel_booking", **args: Any) -> LlmReply:
    return LlmReply(content=None, tool_calls=[ToolCall(id="t1", name=nombre, arguments=args)])


async def _escena(monkeypatch, agenda: _Agenda, *citas: dict[str, Any], **booking: Any):
    ctx = _turno(monkeypatch, *citas)
    contexto = await turn._fetch_context()  # el simulado por `_turno`
    contexto["booking"].update({"canCancel": True, **booking})
    cliente = _cliente(agenda)
    ctx.crm.cancel_own_booking = AsyncMock(side_effect=cliente.cancel_own_booking)
    return ctx


async def _nea_dijo(ctx, texto: str, hace: timedelta = timedelta(minutes=1)) -> None:
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    await ctx.store.add_message(conv.id, "assistant", texto)
    mensaje: BotMessage = ctx.store.messages[-1]
    mensaje.created_at = AHORA - hace


SUYA_CTX = {**MARTES_10, **SUYA}


async def test_turnos_pide_cancelar_confirma_y_queda(monkeypatch):
    agenda = _Agenda(SUYA)
    ctx = await _escena(monkeypatch, agenda, SUYA_CTX)
    # El modelo miente en los dos turnos: sale lo fijo.
    ctx.llm.replies = [
        _llama(),
        LlmReply(content="Listo, ya quedó cancelada. Le aviso al equipo, te escriben por aquí."),
    ]
    assert await _di(ctx, "Me puedes cancelar la cita") == [PREGUNTA]
    ctx.crm.post_handoff.assert_not_awaited()
    assert agenda.confirmadas == [] and len(ctx.llm.calls) == 2
    nombres = [t["function"]["name"] for t in ctx.llm.calls[0]["tools"]]
    assert "cancel_booking" in nombres

    ctx.crm.send_message.reset_mock()
    ctx.store.messages[-1].created_at = AHORA
    ctx.llm.replies = [_llama(), LlmReply(content="")]
    from app.dispatch import _procesar

    await _procesar(
        ctx,
        {
            "dispatchId": "d2",
            "organization": {"id": "org_a", "slug": "a"},
            "conversation": {"id": CRM_CONV_ID, "channel": "whatsapp"},
            "contact": {"id": "ct_1", "identity": IDENTITY, "displayName": "Ana"},
            "messages": [{"id": "m2", "type": "text", "text": "Sí"}],
        },
        durable=True,
    )
    enviados = [c.args[1] for c in ctx.crm.send_message.await_args_list]
    assert enviados == [
        f"Listo, quedó cancelada la cita de {SUYA['label']}. 📅\n\n"
        "Si quieres apartar otra, dime qué día te acomoda. 💈"
    ]
    assert agenda.citas == []
    ctx.crm.post_handoff.assert_not_awaited()


async def test_turno_un_si_tardio_vuelve_a_preguntar(monkeypatch):
    agenda = _Agenda(SUYA)
    ctx = await _escena(monkeypatch, agenda, SUYA_CTX)
    await _nea_dijo(ctx, PREGUNTA, timedelta(hours=3))
    ctx.llm.replies = [_llama(), LlmReply(content="Listo")]
    assert await _di(ctx, "Sí") == [PREGUNTA]
    assert agenda.confirmadas == []


async def test_turno_si_la_ia_se_cae_despues_de_cancelar_el_cliente_se_entera(monkeypatch):
    agenda = _Agenda(SUYA)
    ctx = await _escena(monkeypatch, agenda, SUYA_CTX)
    await _nea_dijo(ctx, PREGUNTA)
    ctx.llm.complete = AsyncMock(side_effect=[_llama(), LlmExhausted("caído")])
    [enviado] = await _di(ctx, "Sí, cancélala")
    assert enviado.startswith("Listo, quedó cancelada la cita de") and agenda.citas == []
    ctx.crm.post_handoff.assert_not_awaited()


async def test_turno_dice_que_la_cancelo_sin_hacerlo_y_al_corregir_la_cancela(monkeypatch):
    agenda = _Agenda(SUYA)
    ctx = await _escena(monkeypatch, agenda, SUYA_CTX)
    await _nea_dijo(ctx, PREGUNTA)
    ctx.llm.replies = [
        LlmReply(content="Listo, tu cita quedó cancelada."),
        _llama(),
        LlmReply(content="Listo, tu cita quedó cancelada."),
    ]
    [enviado] = await _di(ctx, "Sí")
    assert enviado.startswith("Listo, quedó cancelada la cita de") and agenda.citas == []
    assert any(
        "daba por cancelada una cita que sigue en la agenda" in str(m["content"])
        for m in ctx.llm.calls[1]["messages"]
    )


async def test_turno_si_insiste_en_mentir_sale_la_pregunta(monkeypatch):
    agenda = _Agenda(SUYA)
    ctx = await _escena(monkeypatch, agenda, SUYA_CTX)
    ctx.llm.replies = [
        LlmReply(content="Listo, tu cita quedó cancelada."),
        LlmReply(content="Ya la cancelé 👍"),
    ]
    assert await _di(ctx, "cancela mi cita") == [PREGUNTA]
    assert agenda.cuerpos == []
    ctx.crm.post_handoff.assert_not_awaited()


@pytest.mark.parametrize("insiste", [False, True])
async def test_turno_cancelada_la_del_hijo_no_le_dice_que_la_suya_tambien(monkeypatch, insiste):
    agenda = _Agenda(SUYA)
    ctx = await _escena(
        monkeypatch, agenda, SUYA_CTX, lastClosed={**DEL_HIJO, "status": "cancelada"}
    )
    await _nea_dijo(ctx, PREGUNTA)
    mentira = LlmReply(content="Listo, tu cita quedó cancelada.")
    if insiste:
        ctx.llm.replies = [mentira, LlmReply(content="Ya la cancelé.")]
        assert await _di(ctx, "Sí") == [PREGUNTA]
        assert agenda.citas == [SUYA]
    else:
        ctx.llm.replies = [mentira, _llama(), mentira]
        [enviado] = await _di(ctx, "Sí")
        assert enviado.startswith(texto_cancelada(_leida(SUYA))) and agenda.citas == []


async def test_turno_si_no_se_le_pregunto_no_le_ofrece_cancelar_la_que_queda(monkeypatch):
    ctx = await _escena(
        monkeypatch, _Agenda(SUYA), SUYA_CTX, lastClosed={**DEL_HIJO, "status": "cancelada"}
    )
    ctx.llm.replies = [LlmReply(content="Ya la cancelé."), LlmReply(content="Ya la cancelé 👍")]
    assert await _di(ctx, "¿y la de mi hijo?") == [f"Tu cita está confirmada: {SUYA['label']}. 💈"]


def test_el_prompt_separa_la_cancelada_de_la_que_sigue():
    booking = {
        **_contexto(MARTES_10)["booking"],
        "canCancel": True,
        "lastClosed": {**DEL_HIJO, "status": "cancelada"},
    }
    texto = "\n".join(_booking_lines(booking, AHORA))
    assert f"la cita del {DEL_HIJO['label']} (de: hijo) ya está CANCELADA" in texto
    sin = "\n".join(_booking_lines({**booking, "canCancel": None}, AHORA))
    assert "CANCELADA" not in sin


async def test_turno_con_un_crm_que_no_deja_cancelar_todo_sigue_igual(monkeypatch):
    agenda = _Agenda(SUYA)
    ctx = await _escena(monkeypatch, agenda, SUYA_CTX, canCancel=None)
    texto = "Claro, ya le aviso al equipo para que te confirmen la cancelación."
    ctx.llm.replies = [LlmReply(content=texto)]
    await _di(ctx, "Me puedes cancelar la cita")
    assert "cancel_booking" not in [t["function"]["name"] for t in ctx.llm.calls[0]["tools"]]
    assert "Si quiere CANCELAR: handoff" in ctx.llm.calls[0]["messages"][0]["content"]
    assert agenda.cuerpos == []


async def test_turno_hablar_de_la_que_ya_se_cancelo_no_se_corrige(monkeypatch):
    ctx = await _escena(
        monkeypatch,
        _Agenda(),
        HOY_1430,
        lastClosed={**HIJO_1500, "status": "cancelada", "cancelledBy": "agente"},
    )
    texto = "Sí, la cita de tu hijo de las 15:00 quedó cancelada. La tuya sigue en pie hoy a las 14:30."
    ctx.llm.replies = [LlmReply(content=texto)]
    assert await _di(ctx, "¿sí cancelaste la de mi hijo?") == [
        f"Tu cita está confirmada: {HOY_1430['label']}. 💈\n\n"
        "Sí, la cita de tu hijo de las 15:00 quedó cancelada."
    ]
    assert len(ctx.llm.calls) == 1


def test_las_fechas_de_la_base_traen_zona():
    """`pregunta_vigente` resta fechas: una sin zona reventaría el turno."""
    assert BotMessage(1, 1, "user", "x").created_at.tzinfo is not None
    assert datetime.now(timezone.utc) - BotMessage(1, 1, "user", "x").created_at < timedelta(1)
