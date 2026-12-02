"""Barbería — cada cuánto se corta el cliente.

Al apartar su cita se le pregunta UNA vez cada cuánto se corta el cabello y la
barba. Lo que conteste lo guarda el modelo en la ficha del CRM, en semanas, y
el CRM lo usa para «Vuelve por tu corte» (`semanasDelCliente` en vocero-crm).

La pregunta la pone el código, no el modelo: sale una sola vez por cliente
(la ficha se acuerda con `frecuencia_preguntada`) y nunca si ya se sabe.
"""

from __future__ import annotations

import math
from typing import Any

CABELLO = "cabello_cada_semanas"
BARBA = "barba_cada_semanas"
PREGUNTADA = "frecuencia_preguntada"

MIN_SEMANAS = 1
MAX_SEMANAS = 26

PREGUNTA = (
    "Una pregunta rápida: ¿cada cuánto te sueles cortar el cabello? ¿Y la barba? "
    "Así te avisamos cuando te toque. 💈"
)


def _tiene(ficha: dict[str, Any], clave: str) -> bool:
    valor = ficha.get(clave)
    return valor not in (None, "", False, [])


def hay_que_preguntar(ficha: dict[str, Any] | None) -> bool:
    """Solo si no se sabe nada y no se le preguntó antes."""
    ficha = ficha or {}
    return not any(_tiene(ficha, k) for k in (CABELLO, BARBA, PREGUNTADA))


def semanas(valor: Any) -> int | None:
    """Lo que manda el modelo, en semanas enteras de 1 a 26; si no, nada."""
    if isinstance(valor, bool):
        return None
    try:
        n = float(str(valor).strip())
    except (TypeError, ValueError):
        return None
    if not math.isfinite(n):
        return None
    s = round(n)
    return s if MIN_SEMANAS <= s <= MAX_SEMANAS else None


def limpiar(ficha: dict[str, Any]) -> dict[str, Any]:
    """Quita de un parche de ficha las semanas que no sirven (y deja lo demás)."""
    out = dict(ficha)
    for clave in (CABELLO, BARBA):
        if clave in out:
            s = semanas(out[clave])
            if s is None:
                out.pop(clave)
            else:
                out[clave] = s
    return out
