"""Barbería (2026-12-03): la IA vuelve sola a los 5 minutos de la pausa. Al
volver, Peter atiende normal; antes repetía «Ya te pasé con el equipo» y
volvía a pasar la conversación por lo que el cliente pidió ANTES."""
from app.profile import BusinessProfile
from app.prompt import build_system_prompt
from app.state import Conversation


def test_el_chasis_dice_que_atienda_normal_tras_un_handoff():
    prompt = build_system_prompt(
        profile=BusinessProfile(),
        context={"contact": {"name": "J"}},
        conv=Conversation(id=1, wa_identity="525551851055", greeted=True),
    )
    assert "Después de un handoff" in prompt
    assert "Atiende NORMAL lo que pide ahora" in prompt
    assert "solo si en su mensaje NUEVO vuelve a pedir una persona" in prompt
    # La regla de siempre sigue: pedir una persona es handoff a la primera.
    assert "SIEMPRE, a la primera" in prompt
