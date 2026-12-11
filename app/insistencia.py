"""Agencia (Treviño AI) — que el agente no insista con la cita.

En el Laboratorio (2026-12-10) las reglas en texto no bastaron: con «invita
a la cita máximo dos veces» y «máximo dos horarios» en las instrucciones del
negocio, y con el chasis diciéndolo también, el agente invitó en 4 mensajes
(dos seguidos) y ofreció 3 horarios. El modelo no lleva bien la cuenta entre
turnos, igual que con la hostilidad (app/hostility.py): el CONTEO se hace
aquí, en código, y al modelo solo se le dice el resultado.

Dos piezas, puras y sin red:
- `alerta_invitaciones`: antes de pensar, cuántas veces ya invitó y si su
  mensaje anterior fue una invitación. Con el tope alcanzado, o recién
  invitado, el turno lleva una alerta para que NO invite.
- `cuenta_horarios`: cuántas horas trae la respuesta. Si el turno ofreció
  horarios y trae más que el máximo, se le pide UNA corrección.
"""
from __future__ import annotations

import re
import unicodedata

_CITA = re.compile(r"\bcita\b")
# Lo que convierte una mención de la cita en una invitación: ofrecerla,
# preguntar si la quiere o dejarle la puerta abierta.
# Con \b al inicio: «Reagendar» (el botón del recordatorio) no es invitar.
_INVITA = re.compile(r"\b(?:agend|apart|reserv|quier|gustar|interesa)\w*|\bte late\b|\baqui estamos\b")
# Una frase que ya trae horarios u horas es la oferta de la cita aceptada,
# no una invitación.
_HORA = re.compile(r"\b\d{1,2}:\d{2}\b|\bhorario")
_FRASES = re.compile(r"[.!?¡¿\n]+")
# Horas como las escribe el agente: «10:30», «8:00 pm», «5 p. m.».
_HORAS = re.compile(r"\b\d{1,2}:\d{2}\b|\b\d{1,2}\s*(?:a\.?\s?m\b\.?|p\.?\s?m\b\.?)")


def _plano(texto: str) -> str:
    sin_acentos = unicodedata.normalize("NFD", texto or "")
    sin_acentos = "".join(c for c in sin_acentos if unicodedata.category(c) != "Mn")
    return sin_acentos.lower()


def es_invitacion_a_cita(texto: str) -> bool:
    """¿El mensaje del agente invita a la cita? Frase por frase."""
    for frase in _FRASES.split(_plano(texto)):
        if _CITA.search(frase) and _INVITA.search(frase) and not _HORA.search(frase):
            return True
    return False


def cuenta_invitaciones(previos: list[str]) -> int:
    return sum(1 for p in previos if es_invitacion_a_cita(p))


def alerta_invitaciones(previos: list[str], tope: int) -> str | None:
    """La alerta del turno, o None si puede invitar.

    `previos`: los mensajes del agente en esta conversación, del más viejo al
    más nuevo. `tope` 0 apaga la regla.
    """
    if tope <= 0 or not previos:
        return None
    veces = cuenta_invitaciones(previos)
    acaba_de_invitar = es_invitacion_a_cita(previos[-1])
    if veces < tope and not acaba_de_invitar:
        return None
    if veces >= tope:
        motivo = (
            f"Ya invitaste a la cita {veces} {'vez' if veces == 1 else 'veces'} en "
            f"este chat y el tope del negocio es {tope}"
        )
    else:
        motivo = "Tu mensaje anterior ya invitó a la cita"
    return (
        f"ALERTA DEL SISTEMA: {motivo}. En este mensaje NO lo invites, no "
        "preguntes si quiere la cita y no la menciones: contesta lo que pregunta "
        "y nada más. Una excepción: si en su ÚLTIMO mensaje el lead acepta o "
        "pide la cita (\"me interesa\", \"va\", \"quiero agendar\"), ofrécele los "
        "horarios como siempre."
    )


def cuenta_horarios(texto: str) -> int:
    """Cuántas horas trae el mensaje (repetidas cuentan: dos días a las 10:00 son dos)."""
    return len(_HORAS.findall(_plano(texto)))


def motivo_horarios(texto: str | None, propuso: bool, maximo: int) -> str | None:
    """Por qué hay que corregir la oferta de horarios, o None.

    Solo aplica si en este turno se pidieron horarios (`propuso`): fuera de
    eso, unas horas en el mensaje son el horario del negocio, no una oferta.
    """
    if not propuso or maximo <= 0 or not texto:
        return None
    n = cuenta_horarios(texto)
    if n <= maximo:
        return None
    return (
        f"ofrecía {n} horarios y el negocio pide máximo {maximo}. Ofrécele solo "
        f"{maximo}, los que mejor le queden, con su etiqueta tal cual"
    )
