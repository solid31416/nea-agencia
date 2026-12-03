"""Barbería (2026-12-03): el Laboratorio marcó «Por ahora no tenemos
promociones» cuando el conocimiento no decía nada de promociones. Negar sin
el dato también es inventar: Peter dice que no lo tiene y ofrece al equipo."""
from app.profile import BusinessProfile
from app.prompt import build_system_prompt
from app.state import Conversation


def test_el_chasis_prohibe_negar_lo_que_no_esta_en_el_conocimiento():
    prompt = build_system_prompt(
        profile=BusinessProfile(),
        context={"contact": {"name": "J"}},
        conv=Conversation(id=1, wa_identity="525551851055", greeted=True),
    )
    assert "Negar también es afirmar" in prompt
    assert "NO digas que no hay; di que no tienes ese dato" in prompt
