"""Barbería — cancelar una cita: lo decide el cliente y lo comprueba el código.

El modelo solo avisa que el cliente quiere cancelar. La pregunta («¿Confirmas
que cancele la cita de mañana martes, 14:00 con Toño?») es fija y lleva los
datos del CRM. Solo se cancela si ESA pregunta, sobre ESA cita, fue lo último
que se le dijo, si es reciente y si la respuesta es un sí. Así una duda, un
«mejor cámbiala» o un sí a otra cosa no le quitan su lugar a nadie.

Todo es puro, para probarlo con frases reales.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app.candados import _oraciones, _plano
from app.citas import _horas, citas_del_crm

_PREGUNTA = "¿Confirmas que cancele la cita de "

# Después de este rato, un «sí» puede contestar otra cosa (un recordatorio que
# mandó el CRM, p. ej.): se vuelve a preguntar.
VIGENCIA = timedelta(hours=1)


def _cual(cita: dict[str, Any]) -> str:
    para = f" (para: {cita['para_quien']})" if cita["para_quien"] else ""
    return f"{cita['label']}{para}"


def texto_pregunta(cita: dict[str, Any]) -> str:
    # Sin 👍 ni ✅: en la respuesta del cliente son un «sí».
    return f"{_PREGUNTA}{_cual(cita)}? Responde «sí» para cancelarla. 📅"


def texto_cancelada(cita: dict[str, Any]) -> str:
    return f"Listo, quedó cancelada la cita de {_cual(cita)}. 📅"


def ya_se_pregunto(ultimo: str | None, cita: dict[str, Any]) -> bool:
    """¿Lo último que se le dijo fue si cancela ESTA cita?"""
    return f"{_PREGUNTA}{_cual(cita)}?" in (ultimo or "")


def pregunta_vigente(
    ultimo: str | None, enviado: datetime | None, ahora: datetime
) -> str | None:
    """Lo último que dijo Nea, si todavía puede ser lo que el cliente contesta."""
    if ultimo is None or enviado is None or ahora - enviado > VIGENCIA:
        return None
    return ultimo


# --- ¿Aceptó? ---------------------------------------------------------------

_NO = re.compile(
    # «no la canceles», «no quiero cancelar»
    r"\bno (?:\w+ ){0,3}cancel(?:e|es|en)\b|\bno (?:la |lo |quiero |voy a )*cancelar(?:la|lo)?\b|"
    r"\bdeja(?:la|lo|las|rla)\b|\bdeja (?:la|mi) cita\b|\bsin cancelar\b|"
    r"\bmejor no\b|\b(?:todavia|aun) no\b|\besper(?:a|e|ame|eme|ate)\b|"
    # «siempre sí voy», «sí puedo ir»
    r"\bsiempre si\b|\bsi (?:voy|puedo|llego|alcanzo|ire|asisto|asistire)\b|"
    # «si la cancelo…»: una duda
    r"\bsi (?:la |lo )?cancelo\b|"
    # Quiere otra hora, no quedarse sin cita.
    r"\b(?:muev|mover|cambi|reagend|reprogram|posp|recorr)\w*"
)
_NO_A_SECAS = re.compile(r"(?:^|\]:)\W*(?:no|nop|nope|nel|nah)\b")
_SI = re.compile(
    r"\b(?:si+|sip|simon|yes|va|vale|dale|sale|ok|oki|okay|okey|claro|correcto|"
    r"confirm(?:o|ado|ada)|afirmativo|exacto|adelante|hazlo|por ?favor|porfa\w*|"
    r"asi es|de acuerdo|cancel(?:a|o|ar|ada|en)(?:la|lo|me|mela|melo)?)\b|[👍👌✅]"
)


def respuesta_del_lead(texto: str | None) -> str:
    """`si`, `no` u `otra` (no se entiende). Ante la duda, nunca es `si`.

    Una pregunta o pedir otra hora es `no`: no se cancela y hay que contestarle.
    """
    plano = _plano(texto or "")
    if _NO.search(plano) or "?" in plano or "¿" in plano:
        return "no"
    if _NO_A_SECAS.search(plano) and "cancel" not in plano:
        return "no"
    return "si" if _SI.search(plano) else "otra"


# --- Dice que quedó cancelada, y no -----------------------------------------

_CANCELADA = re.compile(
    r"\b(?:quedo|queda|quedaron|esta|estan|fue|fueron|ha sido|he|hemos|han|ya|listo|lista)"
    r"\W+(?:\w+\W+){0,3}cancelad[ao]s?\b|"
    r"\bcitas? (?:\w+ ){0,8}cancelad[ao]s?\b|"
    # «cancelé tu cita» (sin acento es igual que «que cancele»)
    r"(?<!que )(?<!que te )\bcancele (?:la|tu|su|las|tus|sus)\b|\b(?:la|te la) cancele\b"
)
# «no está cancelada», «si no llegas, queda cancelada», «para que quede cancelada»
_NO_ES_HECHO = re.compile(
    r"\bno (?:esta|quedo|ha|se|fue|aparece|la|he|hemos)\b|"
    r"\b(?:si|cuando|en cuanto) (?:no|llegas|quieres|avisas|faltas|gustas|prefieres|quede|confirm\w+)\b|"
    r"\bpara que\b|\bque la cancele\b"
)
# «la de las 3 de la tarde»: `_horas` solo lee «a las 3». No «2 de las 3 citas».
_DE_LAS = re.compile(r"\bde (?=las? \d{1,2}\b(?! citas))")


def dice_cancelada(
    texto: str | None,
    citas: list[dict[str, Any]] | None,
    *,
    tz: ZoneInfo,
    otra: dict[str, Any] | None = None,
) -> bool:
    """¿El texto da por cancelada una cita que sigue en la agenda?

    `otra`: la que sí se canceló hace poco (`cita_cancelada`). Decirlo es
    cierto, pero tiene que quedar claro que es ESA, por su hora o su persona:
    con la del hijo ya cancelada, un «tu cita quedó cancelada» a secas le haría
    creer al cliente que la suya también.
    """
    if not texto or not citas:
        return False

    def minuto(cita: dict[str, Any]) -> int:
        local = cita["inicio"].astimezone(tz)
        return local.hour * 60 + local.minute

    activas = {minuto(c) for c in citas}
    personas_activas = {p for c in citas for p in _palabras(c["para_quien"])}
    de_la_otra = _palabras(otra["para_quien"]) - personas_activas if otra else set()

    def es_la_otra(oracion: str) -> bool:
        if otra is None:
            return False
        horas = _horas(_DE_LAS.sub("a ", oracion))
        if horas:
            return all(minuto(otra) in h and not h & activas for h in horas)
        return any(re.search(rf"\b{re.escape(p)}\b", oracion) for p in de_la_otra)

    plano = re.sub(r"\b([ap])\.?\s?m\b\.?", r"\1m", _plano(texto))
    for oracion in _oraciones(plano):
        if oracion.endswith("?") or _NO_ES_HECHO.search(oracion):
            continue
        if _CANCELADA.search(oracion) and not es_la_otra(oracion):
            return True
    return False


def _palabras(persona: str | None) -> set[str]:
    """Las que distinguen a una persona: «mi hijo» es «hijo»."""
    return {p for p in re.findall(r"\w+", _plano(persona or "")) if len(p) > 2 and p != "para"}


def cita_cancelada(context: dict[str, Any] | None) -> dict[str, Any] | None:
    """La última cita cerrada del contexto, si fue una cancelación."""
    booking = (context or {}).get("booking")
    cerrada = booking.get("lastClosed") if isinstance(booking, dict) else None
    if not isinstance(cerrada, dict) or cerrada.get("status") != "cancelada":
        return None
    return next(iter(citas_del_crm([cerrada])), None)
