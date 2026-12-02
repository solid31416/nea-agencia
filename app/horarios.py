"""Barbería — «¿Puedo ir hoy?» se contesta con los horarios de la agenda.

Al hacer esa pregunta con la agenda libre (1 dic 2026), el modelo contestó «Sí,
hoy podemos si hay lugar» y preguntó por el servicio: no dijo ni un horario.
Si hay lugar lo sabe la agenda, así que el modelo no participa.

Aquí solo se reconoce el mensaje COMPLETO y se arma el texto. La consulta la
hace `propose_slots`, como siempre: así cada horario que el lead ve queda
registrado en el CRM y en Nea, y puede apartarlo en su siguiente mensaje.

Si el mensaje pide algo más (una hora, un profesional, un servicio, otra
persona) o la agenda no da una respuesta clara, contesta el modelo. Todo es
puro, para probarlo con frases reales.
"""
from __future__ import annotations

import re
from typing import Any

from app.candados import _plano

_SALUDO = (
    r"(?:(?:hola|oye|oiga|oigan|disculpa|disculpe|disculpen|perdon|que tal|"
    r"buen dia|buenos dias|buenas(?: tardes| noches)?|una (?:pregunta|duda)) )*"
)
_HOY = r"(?:para )?(?:el dia de )?hoy(?: mismo)?"
_TIENEN = r"(?:hay|habra|tiene|tienes|tienen|queda|quedan|les queda|les quedan)"
_LIBRE = r"(?:libres?|disponibles?)"
_CITA = r"(?:agendar|apartar|reservar|sacar|hacer)(?: una)? cita"
# «¿Qué horario tienen hoy?» pregunta a qué hora abren: con «horario» u «hora»
# tiene que decir que los quiere libres. En plural («¿podemos ir?») son varios.
_PUEDO_IR = (
    r"(?:"
    rf"(?:sera que |crees que |todavia |aun )?(?:puedo|podria|se puede) "
    rf"(?:ir|pasar|llegar|agendar|reservar|{_CITA})"
    r"|(?:todavia |aun )?me (?:puede|puedes|pueden|podria|podrias|podrian) atender"
    r"|me atienden"
    rf"|(?:todavia |aun )?{_TIENEN} (?:todavia |aun )?(?:algun |alguna |algo de |un |una )?"
    rf"(?:(?:lugar(?:es)?|espacios?|huecos?|turnos?|citas?)(?: {_LIBRE})?|disponibilidad|"
    rf"(?:horarios?|horas?) {_LIBRE})"
    rf"|(?:que|cuales) (?:horarios?|horas?) (?:{_LIBRE} {_TIENEN}|{_TIENEN} {_LIBRE})"
    r"|a que hora (?:puedo (?:ir|pasar|llegar)|me pueden atender|(?:hay|tienes|tienen) lugar)"
    r")"
)
_PREGUNTA_POR_HOY = re.compile(
    rf"{_SALUDO}(?:{_HOY} {_PUEDO_IR}|{_PUEDO_IR} {_HOY})(?: (?:por favor|porfa|porfavor|gracias))*"
)

# La etiqueta de Nea: «hoy martes, 1 de diciembre, 2:00 pm con Toño barber».
# Desde dic 2026 el CRM manda la hora en 12 h; un CRM de antes, en 24 h.
_HORA_Y_QUIEN = re.compile(r".+, (\d{1,2}:\d{2}(?: [ap]m)?)(?: con (\S.*))?")


def pregunta_si_hay_lugar_hoy(texto: str | None, ultimo_de_nea: str | None = None) -> bool:
    """¿El mensaje COMPLETO solo pregunta si puede venir, o si hay lugar, hoy?

    Sin signos, «puedo ir hoy» puede contestar lo que Nea acaba de preguntar
    («¿Hoy a las 15:00 te queda?»): entonces no se toma como pregunta.
    """
    texto = texto or ""
    if not re.search(r"[?¿]", texto) and re.search(r"[?¿]", ultimo_de_nea or ""):
        return False
    return bool(_PREGUNTA_POR_HOY.fullmatch(" ".join(re.findall(r"\w+", _plano(texto)))))


def texto_de_hoy(resultado: dict[str, Any], hoy: str) -> str | None:
    """Lo que se le dice al lead con lo que devolvió `propose_slots`, o None.

    None si la agenda no contestó por ESE día: no se sabe si hay lugar.
    """
    if resultado.get("fecha") != hoy or "consulta_por_dia" in resultado:
        return None
    if resultado.get("ok") is not True:
        if resultado.get("error") == "dia_sin_horarios" and resultado.get("estado") in (
            "closed",
            "full",
        ):
            return "Hoy no tenemos horarios disponibles. ¿Qué otro día te gustaría venir? 😊"
        return None
    return _con_horarios(resultado.get("slots") or [])


def _con_horarios(slots: list[dict[str, Any]]) -> str | None:
    """Todos los horarios, con todos los que pueden atender en cada uno.

    No dice que sean los únicos: si el día trae muchos, el CRM manda una parte.
    """
    horas: list[str] = []
    de_cada_quien: dict[str, list[str]] = {}
    for s in slots:
        m = _HORA_Y_QUIEN.fullmatch(str(s.get("label") or ""))
        if m is None:
            return None
        horas.append(m[1])
        for nombre in dict.fromkeys([m[2], *s.get("tambien_libres", [])] if m[2] else []):
            de_cada_quien.setdefault(nombre, []).append(m[1])
    if not horas:
        return None
    if not de_cada_quien:
        return f"Hoy hay lugar a estas horas: 💈\n{', '.join(horas)}\n\n¿Cuál te gustaría? 😊"
    if {h for suyas in de_cada_quien.values() for h in suyas} != set(horas):
        return None  # a unas horas se sabe con quién y a otras no
    # Los que tienen las mismas horas van en una sola línea.
    juntos: dict[tuple[str, ...], list[str]] = {}
    for nombre, suyas in de_cada_quien.items():
        juntos.setdefault(tuple(suyas), []).append(nombre)
    lineas = [f"- Con {_o(nombres)}: {', '.join(suyas)}" for suyas, nombres in juntos.items()]
    pregunta = "¿A qué hora y con quién" if len(de_cada_quien) > 1 else "¿A qué hora"
    return "\n".join(
        ["Hoy hay lugar a estas horas: 💈", *lineas, "", f"{pregunta} te gustaría? 😊"]
    )


def _o(nombres: list[str]) -> str:
    """«Ana», «Ana o Luis», «Ana, Luis o Toño»."""
    if len(nombres) == 1:
        return nombres[0]
    return f"{', '.join(nombres[:-1])} o {nombres[-1]}"
