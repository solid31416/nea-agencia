"""Treviño AI — la invitación a la cita no cierra cada mensaje.

En el Laboratorio (2026-12-10), con «invita máximo dos veces» en las
instrucciones del negocio, el agente invitó en 3 o 4 mensajes seguidos y
ofreció 3 horarios aunque el negocio pedía 2. El chasis lo empujaba:
«acusa recibo y pregunta lo siguiente» y «Ofrece MÁXIMO 3» sin dejar que el
negocio fije menos. Estas pruebas fijan el texto que lo corrige.
"""
from __future__ import annotations

from datetime import datetime, timezone

from app.profile import BusinessProfile
from app.prompt import build_system_prompt
from app.state import Conversation

AHORA = datetime(2026, 12, 10, 23, 0, tzinfo=timezone.utc)


def _prompt(**kw) -> str:
    return build_system_prompt(
        profile=BusinessProfile(), context=None, conv=Conversation(id=1, wa_identity="x"), now=AHORA, **kw
    )


def test_no_cierra_cada_mensaje_con_una_pregunta():
    prompt = _prompt(agenda=True)
    assert "pregunta lo siguiente" not in prompt
    assert "no cierres cada mensaje con una pregunta" in prompt


def test_la_invitacion_respeta_el_tope_del_negocio_y_no_va_en_mensajes_seguidos():
    prompt = _prompt(agenda=True)
    nunca = prompt[prompt.index("NUNCA:"):prompt.index("MULTIMEDIA")]
    assert "Ruegues la cita ni hagas hard-sell." in nunca
    assert "nunca la ofrezcas en dos mensajes seguidos" in nunca
    assert "cuenta en el historial las que ya hiciste" in nunca


def test_el_negocio_puede_pedir_menos_horarios():
    assert "menos, si las instrucciones del negocio fijan otro máximo" in _prompt(agenda=True)
