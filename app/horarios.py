"""Barbería — «¿Puedo ir hoy?» se contesta con los horarios de la agenda.

Al hacer esa pregunta con la agenda libre (1 dic 2026), el modelo contestó «Sí,
hoy podemos si hay lugar» y preguntó por el servicio: no dijo ni un horario.
Si hay lugar lo sabe la agenda, así que el modelo no participa.

Lo mismo con otro día y con el servicio dicho: a «Quiero un corte mañana, ¿qué
horarios tienes?» el modelo contestó «¿Con qué barbero te gustaría?» (1 dic
2026). Cada horario ya dice quién está libre: no hace falta preguntarlo antes.

Aquí solo se reconoce el mensaje COMPLETO y se arma el texto. La consulta la
hace `propose_slots`, como siempre: así cada horario que el lead ve queda
registrado en el CRM y en Nea, y puede apartarlo en su siguiente mensaje.

Si el mensaje pide algo más (una hora, un profesional, una franja, otra
persona) o la agenda no da una respuesta clara, contesta el modelo. Todo es
puro, para probarlo con frases reales.
"""
from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Any

from app.candados import _plano

_SEMANA = ("lunes", "martes", "miercoles", "jueves", "viernes", "sabado", "domingo")
_CON_ACENTO = {"miercoles": "miércoles", "sabado": "sábado"}
_MANANA = r"ma[ñn]ana"

_SALUDO = (
    r"(?:(?:hola|oye|oiga|oigan|disculpa|disculpe|disculpen|perdon|que tal|"
    r"buen dia|buenos dias|buenas(?: tardes| noches)?|una (?:pregunta|duda)) )*"
)
# «el próximo viernes» puede ser este o el otro: no entra. «en la mañana» es
# una franja, y una franja es algo más que pidió.
_DIA = (
    r"(?:para )?(?:"
    r"(?:el dia de )?hoy(?: mismo)?"
    rf"|pasado {_MANANA}"
    rf"|{_MANANA}"
    rf"|(?:el |este )?(?:{'|'.join(_SEMANA)})"
    r")"
)
_TIENEN = r"(?:hay|habra|tiene|tienes|tienen|queda|quedan|les queda|les quedan)"
_LIBRE = r"(?:libres?|disponibles?)"
_CITA = r"(?:agendar|apartar|reservar|sacar|hacer)(?: una)? cita"
# «¿Qué horario tienen hoy?» pregunta a qué hora abren: en singular tiene que
# decir que los quiere libres. En plural («¿podemos ir?») son varios.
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
    rf"|(?:que|cuales) (?:horarios|horas) (?:{_TIENEN}|manejas|manejan)"
    r"|a que hora (?:puedo (?:ir|pasar|llegar)|me pueden atender|(?:hay|tienes|tienen) lugar)"
    r")"
)
# El servicio, con palabras del cliente: «quiero un corte», «para corte y
# barba». Sin números, días, franjas, profesionales («con») ni otra persona
# («para mi hijo»): eso es algo más que pidió y lo contesta el modelo.
_PALABRA = (
    r"(?!(?:con|para|por|mi|mis|su|sus|tu|a|al|las|los|en|tarde|noche|hoy|"
    rf"{_MANANA}|{'|'.join(_SEMANA)}|que|cuales|puedo|hay|tienes|tienen)\b)[a-zñ]+"
)
_SERVICIO = (
    r"(?:quiero|queria|necesito|ocupo|busco|me gustaria) (?:un |una )?"
    rf"{_PALABRA}(?: {_PALABRA}){{0,3}}"
)
_PARA_SERVICIO = rf"(?:para|por) (?:un |una )?{_PALABRA}(?: {_PALABRA}){{0,3}}"
_CORTESIA = r"(?: (?:por favor|porfa|porfavor|gracias))*"
_PATRONES = tuple(
    re.compile(_SALUDO + p + _CORTESIA)
    for p in (
        rf"(?:{_SERVICIO} )?{_DIA} {_PUEDO_IR}(?: {_PARA_SERVICIO})?",
        rf"(?:{_SERVICIO} )?{_PUEDO_IR} {_DIA}(?: {_PARA_SERVICIO})?",
    )
)

# La etiqueta de Nea: «hoy martes, 1 de diciembre, 2:00 pm con Toño barber».
# Desde dic 2026 el CRM manda la hora en 12 h; un CRM de antes, en 24 h.
_HORA_Y_QUIEN = re.compile(r"(.+), (\d{1,2}:\d{2}(?: [ap]m)?)(?: con (\S.*))?")


def dia_que_pregunta(texto: str | None, ultimo_de_nea: str | None = None) -> str | None:
    """¿El mensaje COMPLETO solo pregunta qué horarios hay un día? ¿Cuál?

    «hoy», «manana», «pasado» o el día de la semana sin acento («viernes»).
    Sin signos, «puedo ir mañana» puede contestar lo que Nea acaba de
    preguntar («¿Mañana a las 3:00 pm te queda?»): entonces no se toma.
    """
    texto = texto or ""
    if not re.search(r"[?¿]", texto) and re.search(r"[?¿]", ultimo_de_nea or ""):
        return None
    plano = " ".join(re.findall(r"\w+", _plano(texto)))
    if not any(p.fullmatch(plano) for p in _PATRONES):
        return None
    if re.search(rf"\bpasado {_MANANA}\b", plano):
        return "pasado"
    if re.search(rf"\b{_MANANA}\b", plano):
        return "manana"
    if re.search(r"\bhoy\b", plano):
        return "hoy"
    return next((d for d in _SEMANA if re.search(rf"\b{d}\b", plano)), None)


def pregunta_si_hay_lugar_hoy(texto: str | None, ultimo_de_nea: str | None = None) -> bool:
    return dia_que_pregunta(texto, ultimo_de_nea) == "hoy"


def fecha_pedida(dia: str | None, hoy: date) -> date | None:
    """La fecha de ese día, contando desde hoy en la zona del negocio.

    «El martes» dicho un martes puede ser hoy o el de la otra semana: None.
    """
    salto = {"hoy": 0, "manana": 1, "pasado": 2}.get(dia or "")
    if salto is None and dia in _SEMANA:
        salto = (_SEMANA.index(dia) - hoy.weekday()) % 7 or None
    return None if salto is None else hoy + timedelta(days=salto)


def texto_del_dia(resultado: dict[str, Any], fecha: str, dia: str) -> str | None:
    """Lo que se le dice al lead con lo que devolvió `propose_slots`, o None.

    None si la agenda no contestó por ESE día: no se sabe si hay lugar.
    """
    if resultado.get("fecha") != fecha or "consulta_por_dia" in resultado:
        return None
    if resultado.get("ok") is not True:
        if resultado.get("error") == "dia_sin_horarios" and resultado.get("estado") in (
            "closed",
            "full",
        ):
            return (
                f"{_como_se_dice(dia)} no tenemos horarios disponibles. "
                "¿Qué otro día te gustaría venir? 😊"
            )
        return None
    return _con_horarios(resultado.get("slots") or [], hoy=dia == "hoy")


def texto_de_hoy(resultado: dict[str, Any], hoy: str) -> str | None:
    return texto_del_dia(resultado, hoy, "hoy")


def _como_se_dice(dia: str) -> str:
    if dia in ("hoy", "manana", "pasado"):
        return {"hoy": "Hoy", "manana": "Mañana", "pasado": "Pasado mañana"}[dia]
    return f"El {_CON_ACENTO.get(dia, dia)}"


def _con_horarios(slots: list[dict[str, Any]], *, hoy: bool) -> str | None:
    """Todos los horarios, con todos los que pueden atender en cada uno.

    No dice que sean los únicos: si el día trae muchos, el CRM manda una parte.
    """
    horas: list[str] = []
    dias: set[str] = set()
    de_cada_quien: dict[str, list[str]] = {}
    for s in slots:
        m = _HORA_Y_QUIEN.fullmatch(str(s.get("label") or ""))
        if m is None:
            return None
        dias.add(m[1])
        horas.append(m[2])
        for nombre in dict.fromkeys([m[3], *s.get("tambien_libres", [])] if m[3] else []):
            de_cada_quien.setdefault(nombre, []).append(m[2])
    if not horas or len(dias) != 1:
        return None
    if hoy:
        titulo = "Hoy hay lugar a estas horas: 💈"
    else:
        [dia] = dias
        el = "" if dia.startswith(("hoy", "mañana")) else "el "
        titulo = f"Para {el}{dia}, hay lugar a estas horas: 💈"
    if not de_cada_quien:
        return f"{titulo}\n{', '.join(horas)}\n\n¿Cuál te gustaría? 😊"
    if {h for suyas in de_cada_quien.values() for h in suyas} != set(horas):
        return None  # a unas horas se sabe con quién y a otras no
    # Los que tienen las mismas horas van en una sola línea.
    juntos: dict[tuple[str, ...], list[str]] = {}
    for nombre, suyas in de_cada_quien.items():
        juntos.setdefault(tuple(suyas), []).append(nombre)
    lineas = [f"- Con {_o(nombres)}: {', '.join(suyas)}" for suyas, nombres in juntos.items()]
    pregunta = "¿A qué hora y con quién" if len(de_cada_quien) > 1 else "¿A qué hora"
    return "\n".join([titulo, *lineas, "", f"{pregunta} te gustaría? 😊"])


def _o(nombres: list[str]) -> str:
    """«Ana», «Ana o Luis», «Ana, Luis o Toño»."""
    if len(nombres) == 1:
        return nombres[0]
    return f"{', '.join(nombres[:-1])} o {nombres[-1]}"


# --- «Dame todos los horarios» -----------------------------------------------
#
# Barbería — 3 dic 2026: una clienta pidió «todos los horarios con todos los
# barberos» y el modelo le dio tres horas de la mañana de cada día, como si no
# hubiera más (el reparto de varios días solo trae las primeras). El dueño
# pidió: preguntar para qué día y de ESE día dar todas las horas. Lo hace el
# código: la pregunta es fija y las horas salen de la agenda, como arriba.

PREGUNTA_DIA = (
    "¿Para qué día quieres ver los horarios? 😊 Te paso todos los de ese día, "
    "con todos los barberos."
)
# Cómo se reconoce esa pregunta en lo último que dijo Nea (ya en plano).
_MARCA_PREGUNTA_DIA = "te paso todos los de ese dia"

_TODOS = re.compile(
    r"\b(?:"
    r"tod[oa]s? (?:los |las |tus |sus )?(?:horarios|horas|espacios|lugares|turnos)"
    r"|todo (?:el |tu |su )?horario"
    r"|(?:mas|otros|otras) (?:horarios|horas|opciones)"
    r"|(?:que|cuales) otr[oa]s (?:horarios|horas|opciones)"
    r"|(?:nomas|nada mas|solo|solamente|unicamente) (?:tienes|tienen|tiene|hay|habia|manejas|manejan) "
    r"(?:esos|esas|esos horarios|esas horas|eso)"
    r")\b"
)
# Una franja o una hora es algo más que pidió: eso lo contesta el modelo.
_FRANJA = re.compile(
    rf"\b(?:tarde|tardes|noche|mediodia|medio dia|temprano|(?:en|por|de) la {_MANANA}|"
    r"(?:a|desde|hasta|despues de|antes de) las? \d+)\b"
)
_DIA_EN = re.compile(rf"\b(?:hoy|pasado {_MANANA}|{_MANANA}|{'|'.join(_SEMANA)})\b")
_SOLO_UN_DIA = re.compile(
    r"(?:(?:si|ok|va|pues|mejor|seria|para|el|este|que sea|del|de) )*"
    rf"(?:hoy|pasado {_MANANA}|{_MANANA}|{'|'.join(_SEMANA)})"
    r"(?: \d{1,2})?(?: de [a-z]+)?"
    + _CORTESIA
)


def _dia_de(plano: str) -> str | None:
    """«hoy», «manana», «pasado» o el día de la semana sin acento, si lo nombra."""
    m = _DIA_EN.search(plano)
    if m is None:
        return None
    d = m.group(0)
    if d.startswith("pasado"):
        return "pasado"
    return "manana" if re.fullmatch(_MANANA, d) else d


def pide_todos_los_horarios(texto: str | None, ultimo_de_nea: str | None = None) -> str | None:
    """¿Pide TODOS los horarios (o contesta el día que se le preguntó)?

    - «preguntar»: los pide sin decir el día → se le pregunta para qué día.
    - «hoy», «manana», «pasado» o el día de la semana: los de ese día.
    - None: no es eso (o pidió una franja u hora): contesta el modelo.
    """
    plano = " ".join(re.findall(r"\w+", _plano(texto or "")))
    if not plano:
        return None
    nea = " ".join(re.findall(r"\w+", _plano(ultimo_de_nea or "")))
    # Contesta la pregunta de «¿para qué día?» con solo un día.
    if _MARCA_PREGUNTA_DIA in nea and _SOLO_UN_DIA.fullmatch(plano):
        return _dia_de(plano)
    if not _TODOS.search(plano) or _FRANJA.search(plano):
        return None
    dia = _dia_de(plano)
    if dia:
        return dia
    # Ya se le preguntó y vuelve a pedir sin día: que conteste el modelo.
    return None if _MARCA_PREGUNTA_DIA in nea else "preguntar"
