"""Barbería — lo que se le dice al lead de SUS citas sale del CRM.

En el Laboratorio (30 nov 2026) el agente movió bien una cita al martes a las
10:00 y lo dijo. El lead contestó «Sí, cámbiala» y el modelo, sin tocar la
agenda, escribió «Va, listo: mañana martes, 14:30, corte y barba»: una hora y
un servicio inventados. El contexto traía la cita correcta. Un prompt no
garantiza que la copie; esto compara lo que escribió con lo que hay.

Solo mira frases que dan una cita por hecha. Ofrecer horarios, preguntar o
decir a qué hora se abre no es afirmar una cita. Todo es puro, para probarlo
con frases reales.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from app.candados import EMOJI, _oraciones, _plano, afirma_agendado, promete_traspaso

_DIAS = ("lunes", "martes", "miercoles", "jueves", "viernes", "sabado", "domingo")
_MESES = (
    "enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
    "septiembre", "octubre", "noviembre", "diciembre",
)  # fmt: skip


def citas_del_contexto(context: dict[str, Any] | None) -> list[dict[str, Any]] | None:
    """Las citas por venir del lead; `None` si el CRM no dijo nada de citas.

    `upcoming` las trae todas cuando hay más de una; con una, basta `next`.
    """
    booking = (context or {}).get("booking")
    if not isinstance(booking, dict):
        return None
    crudas = booking.get("upcoming")
    if not isinstance(crudas, list) or not crudas:
        crudas = [booking.get("next")]
    return citas_del_crm(crudas)


def citas_del_crm(crudas: Any) -> list[dict[str, Any]]:
    """`[{startUtc, label, paraQuien}]` del CRM, sin lo que venga mal."""
    out: list[dict[str, Any]] = []
    for c in crudas if isinstance(crudas, list) else []:
        if not isinstance(c, dict) or not isinstance(c.get("label"), str) or not c["label"]:
            continue
        try:
            inicio = datetime.fromisoformat(str(c.get("startUtc")).replace("Z", "+00:00"))
        except ValueError:
            continue
        if inicio.tzinfo is None:
            continue
        para = c.get("paraQuien")
        out.append(
            {
                "label": c["label"],
                "inicio": inicio,
                "para_quien": para.strip() if isinstance(para, str) and para.strip() else None,
            }
        )
    return out


def citas_para_llm(citas: Iterable[dict[str, Any]]) -> list[dict[str, str]]:
    return [{"label": c["label"], "para_quien": c["para_quien"] or "cliente"} for c in citas]


def texto_de_citas(citas: list[dict[str, Any]]) -> str:
    """Las citas por venir del lead, con los datos del CRM y sin más.

    En los textos fijos el emoji va al final: `pide_ver_su_cita` y el CRM
    reconocen algunos por cómo empiezan.
    """
    if len(citas) == 1 and not citas[0]["para_quien"]:
        return f"Tu cita está confirmada: {citas[0]['label']}. 💈"
    return _de_varias(citas)


def texto_de_citas_junto_a_mas(citas: list[dict[str, Any]]) -> str:
    """Su cita, cuando el mensaje también contesta otra cosa.

    «Confirmada» se lee como si se acabara de apartar: en el Laboratorio (2 dic
    2026) pidió otra cita para su hijo y lo primero que leyó fue «Tu cita está
    confirmada». Aquí solo se le dice que la suya no se movió.
    """
    if len(citas) == 1 and not citas[0]["para_quien"]:
        return f"Tu cita sigue en pie: {citas[0]['label']}. 💈"
    return _de_varias(citas)


def _de_varias(citas: list[dict[str, Any]]) -> str:
    return "\n".join(["Esto es lo que tengo en la agenda: 📅", *_lista(citas)])


def texto_para_elegir(citas: list[dict[str, Any]]) -> str:
    """Quiere mover o cancelar una y tiene varias."""
    return "\n".join(["Tienes estas citas: 📅", *_lista(citas), "", "¿De cuál me hablas? 😊"])


def texto_sin_citas(cancelada: dict[str, Any] | None = None) -> str:
    """No tiene citas por venir; `cancelada` es la última, si se canceló."""
    se_cancelo = f" La de {cancelada['label']} se canceló." if cancelada else ""
    return (
        f"No tienes ninguna cita por venir.{se_cancelo} "
        "Si quieres apartar una, dime qué día te acomoda. 💈"
    )


def _lista(citas: list[dict[str, Any]]) -> list[str]:
    return [
        f"- {c['label']}" + (f" (para: {c['para_quien']})" if c["para_quien"] else "")
        for c in citas
    ]


# --- ¿Dice bien la cita? ---------------------------------------------------

# Da una cita por hecha. Más amplio que `afirma_agendado`: «Va, listo: mañana
# 14:30… Te espera ese día» no dice «tu cita quedó agendada», y engaña igual.
_AFIRMA = re.compile(
    r"\b(?:listo|apuntad[ao]|agendad[ao]|apartad[ao]|confirmad[ao]|reservad[ao]|"
    r"registrad[ao]|movid[ao]|cambiad[ao]|reprogramad[ao]|quedo|queda|quedaste|"
    r"sigue en pie|te esper(?:a|o|amos|an)|nos vemos|(?:tu|su) cita|tus citas)\b"
)

# Habla de la agenda, del local o de una cancelada (esa la revisa
# app/cancelacion.py), no de una cita ya hecha.
_NO_ES_CITA = re.compile(
    r"\b(?:cancelad[ao]s?|hay|libres?|lugar|disponibles?|disponibilidad|huecos?|opcion(?:es)?|"
    r"horarios?|abrimos|abre|abren|cerramos|cierra|cierran|atendemos|puedo|"
    r"podria|podemos|prefieres|si (?:quieres|gustas|te|prefieres|necesitas)|"
    r"te (?:propongo|ofrezco|late)|seria|ocupad[ao]s?|desde las|hasta las)\b"
)

_HORA = re.compile(
    r"(?<![\d:/$])(?:(?P<h>[01]?\d|2[0-3]):(?P<m>[0-5]\d)|"
    r"(?P<h2>1[0-2]|0?[1-9])(?=\s*[ap]m\b)|"
    r"(?<=a las )(?P<h3>[01]?\d|2[0-3])(?![\d:/])|"
    r"(?<=a la )(?P<h4>1)(?![\d:/]))"
    r"(?:\s*(?:hrs?|h)\b)?"
    r"(?:\s*(?P<ap>[ap])m\b|\s+(?:de|por|en) la (?P<parte>mañana|tarde|noche)\b)?"
)

_FECHA = re.compile(rf"\b(\d{{1,2}}) de ({'|'.join(_MESES)})\b")
_DIA = re.compile(rf"\b({'|'.join(_DIAS)})\b(?:\s+(\d{{1,2}})\b(?![:\d]|\s*[ap]m\b))?")
_HOY = re.compile(r"\bhoy\b")
_PASADO = re.compile(r"\bpasado mañana\b")
# «en la mañana» es la parte del día, no el día siguiente.
_MANANA = re.compile(r"(?<!pasado )(?<!la )\bmañana\b")


def _horas(oracion: str) -> list[set[int]]:
    """Cada hora que dice, en minutos del día; varias lecturas si es ambigua."""
    out: list[set[int]] = []
    for m in _HORA.finditer(oracion):
        h = int(m["h"] or m["h2"] or m["h3"] or m["h4"])
        minutos = int(m["m"] or 0)
        tarde = m["ap"] == "p" or m["parte"] in ("tarde", "noche")
        temprano = m["ap"] == "a" or m["parte"] == "mañana"
        if h > 12 or h == 0:
            lecturas = {h}
        elif tarde:
            lecturas = {h % 12 + 12}
        elif temprano:
            lecturas = {h % 12}
        else:
            # «2:30» a secas puede ser 14:30.
            lecturas = {h, h % 12 + 12}
        out.append({x * 60 + minutos for x in lecturas})
    return out


def horas_dichas(texto: str | None) -> list[set[int]]:
    """Las horas que nombra un mensaje del lead («a las 4» puede ser 4 o 16)."""
    return _horas(_plano(texto or "").replace("manana", "mañana"))


def _dia_mal(oracion: str, dias: list[date], hoy: date) -> bool:
    """¿Nombra un día que no es el de ninguna de esas citas?"""
    for numero, mes in _FECHA.findall(oracion):
        if not any(d.day == int(numero) and d.month == _MESES.index(mes) + 1 for d in dias):
            return True
    for nombre, numero in _DIA.findall(oracion):
        if not any(
            d.weekday() == _DIAS.index(nombre) and (not numero or d.day == int(numero))
            for d in dias
        ):
            return True
    for patron, faltan in ((_HOY, 0), (_MANANA, 1), (_PASADO, 2)):
        if patron.search(oracion) and hoy + timedelta(days=faltan) not in dias:
            return True
    return False


def _con_otro(
    oracion: str, citas: list[dict[str, Any]], profesionales: list[dict[str, str]]
) -> bool:
    """¿Nombra a un profesional que no tiene ninguna de esas citas?"""
    de_las_citas = {
        p["name"] for p in profesionales for c in citas if c["label"].endswith(f" con {p['name']}")
    }
    if not de_las_citas:
        return False
    primeros = [_plano(p["name"]).split()[0] for p in profesionales]
    for p in profesionales:
        if p["name"] in de_las_citas:
            continue
        nombre = _plano(p["name"])
        corto = nombre.split()[0]
        # «Toño» por «Toño barber», si no hay otro que empiece igual.
        formas = {nombre} | ({corto} if len(corto) >= 4 and primeros.count(corto) == 1 else set())
        if any(re.search(rf"\b{re.escape(f)}\b", oracion) for f in formas):
            return True
    return False


def cita_equivocada(
    texto: str | None,
    citas: list[dict[str, Any]],
    *,
    profesionales: list[dict[str, str]],
    tz: ZoneInfo,
    ahora: datetime,
    ofrecidos: Iterable[datetime] = (),
) -> bool:
    """¿El texto da por hecha una cita que no es como está en el CRM?

    `citas` son todas las que vienen (una o más). `ofrecidos` son los horarios
    que el lead tiene por elegir: si el texto pregunta, nombrarlos es ofrecer.
    """
    if not texto or not citas:
        return False
    # «2:30 p.m.» no termina la oración.
    plano = re.sub(r"\b([ap])\.?\s?m\b\.?", r"\1m", _plano(texto))
    if not _AFIRMA.search(plano):
        return False

    def minuto(instante: datetime) -> int:
        local = instante.astimezone(tz)
        return local.hour * 60 + local.minute

    reales = {minuto(c["inicio"]) for c in citas}
    por_elegir = {minuto(o) for o in ofrecidos} if "?" in plano else set()
    hoy = ahora.astimezone(tz).date()
    dijo_bien = False
    for oracion in _oraciones(plano):
        if oracion.endswith("?") or oracion.startswith(("-", "•")) or _NO_ES_CITA.search(oracion):
            continue
        dichas = _horas(oracion)
        # La hora de su cita es la de su cita, aunque también esté por elegir
        # con otro profesional.
        horas = [h for h in dichas if h & reales or not h & por_elegir]
        if not horas and (dichas or not _AFIRMA.search(oracion)):
            continue
        if any(not h & reales for h in horas):
            return True
        # El día y el profesional se comparan con la cita de esa hora; sin
        # hora, con cualquiera.
        suyas = [c for c in citas if any(minuto(c["inicio"]) in h for h in horas)] or citas
        if _dia_mal(oracion, [c["inicio"].astimezone(tz).date() for c in suyas], hoy):
            return True
        if _con_otro(oracion, suyas, profesionales):
            return True
        dijo_bien = dijo_bien or bool(horas)
    # «Tu cita quedó confirmada» sin decir cuándo no prueba que sea una de
    # estas: puede ser otra que nunca se apartó.
    return afirma_agendado(texto) and not dijo_bien


# --- Los datos los pone la agenda --------------------------------------------
#
# Comparar lo que escribe el modelo no alcanza. En el Laboratorio (30 nov 2026)
# apartó bien la cita del papá y, al siguiente «Sí, apártala», dijo que el hijo
# tenía otra a la misma hora: no existía, y nadie había hablado de un hijo.
# Si basta con los datos, el modelo no participa. Si habla de una cita ya
# apartada, lo que sale son los datos del CRM.

_PREGUNTA_SU_CITA = re.compile(
    r"(?:(?:hola|oye|disculpa|perdon|buenas|buenos dias|buen dia|buenas tardes|buenas noches) )*"
    r"(?:(?:me|nos) (?:puedes (?:decir|recordar)|podrias (?:decir|recordar)|recuerdas|dices) )?"
    r"(?:"
    r"(?:y )?(?:cual|cuales|cuando|a que hora|que dia|para cuando|con quien|con que barbero)"
    r"(?: y (?:cuando|a que hora|que dia|con quien|con que barbero))? "
    r"(?:es|son|era|sera|quedo|tengo)(?: (?:mi|mis|la|una))? citas?"
    r"|que citas? tengo"
    r"|(?:si )?tengo (?:una |alguna )?citas?(?: (?:agendad|apartad|confirmad|pendiente)\w*)?"
    r"|(?:mi cita )?sigue en pie(?: mi cita)?"
    r"|mi cita (?:si )?(?:esta|quedo) (?:confirmada|apartada|agendada)"
    r")(?: (?:por favor|porfa|gracias))*"
)
_ACEPTA = frozenset(
    "si sip ok okay okey va vale dale sale claro perfecto confirmo correcto "
    "apartala apartamela agendala agendamela reservala".split()
)
_DE_MAS = frozenset("por favor porfa gracias".split())
_QUEDO = ("Listo, tu cita quedó confirmada para ", "Tu cita está confirmada: ")
_SE_MOVIO = "Listo, la cita quedó cambiada para "


def pide_ver_su_cita(texto: str | None, ultimo_de_nea: str | None = None) -> bool:
    """¿El mensaje COMPLETO se contesta solo con los datos de la agenda?

    Pregunta por su cita, o repite «sí, apártala» cuando lo último que se le
    dijo es que ya quedó. Si además pide otra cosa, contesta el modelo.
    """
    palabras = re.findall(r"\w+", _plano(texto or ""))
    if _PREGUNTA_SU_CITA.fullmatch(" ".join(palabras)):
        return True
    ultimo = ultimo_de_nea or ""
    if "?" in (texto or "") or "?" in ultimo or not ultimo.startswith((*_QUEDO, _SE_MOVIO)):
        return False
    acepta = _ACEPTA
    if ultimo.startswith(_SE_MOVIO):
        # Después de apartar, «cámbiala» pide otra hora.
        acepta = acepta | {"cambiala", "cambiamela", "muevela"}
    return any(p in acepta for p in palabras) and all(
        p in acepta or p in _DE_MAS for p in palabras
    )


# Da por hecha una cita, aunque no diga la hora.
_YA_HAY_CITA = re.compile(
    r"\bsiguen? en pie\b|"
    r"\b(?:esta|estan|quedo|quedaron|tienes|sigue|siguen)\b(?:\W+\w+){0,3}?\W+"
    r"(?:agendad|apartad|confirmad|reservad|registrad)[ao]s?\b|"
    r"(?<!si )(?<!cuando )\btienes\b(?! que\b)(?:\W+\w+){0,3}?\W+citas?\b|"
    r"\b(?:veo|aparecen?)\b(?! que\b)(?:\W+\w+){0,4}?\W+citas?\b"
)
_TU_CITA = re.compile(r"\b(?:tu|tus|su|sus) citas?\b")
_OTRA_CITA = re.compile(r"\b(?:otra|segunda|dos|tres|ambas) citas?\b")
_SIN_LUGAR = re.compile(r"\b(?:lugar|libres?|disponibles?|disponibilidad|ocupad[ao]s?)\b")
_OFRECE = re.compile(
    r"\b(?:hay|huecos?|opcion(?:es)?|horarios?|abrimos|abren?|cerramos|cierran?|atendemos|"
    r"puedo|podria|podemos|te (?:propongo|ofrezco)|seria|quedaria|desde las|hasta las)\b"
)
# «No tienes cita para tu hijo» es cierto si solo está la suya.
_NO_HAY_DE_OTRO = re.compile(
    r"\bno (?:tienes|veo|aparece)\b.*\b(?:de|para) (?:tu|su) "
    r"(?:hij|espos|herman|papa|mama|amig|novi|niñ)"
)
_ORACION = re.compile(r"(?<=[.!?])\s+|\s+(?=¿)")
_EMOJI_AL_FINAL = re.compile(rf"(?:\s*{EMOJI})+$")  # «¿Te late?😊» es una pregunta


def con_datos_de_la_agenda(
    texto: str,
    citas: list[dict[str, Any]],
    *,
    profesionales: list[dict[str, str]],
    tz: ZoneInfo,
    recien: bool = False,
) -> str:
    """Cambia lo que el texto diga de citas ya apartadas por los datos del CRM.

    Lo demás (un precio, una pregunta) se queda. Una cita «de más» puede estar
    revuelta con el resto: entonces salen solo los datos. `recien`: se apartó
    o se movió en este turno, y entonces sí se dice que quedó confirmada.
    """
    fijo = texto_de_citas(citas)
    if not citas or texto.strip() == fijo:
        return texto
    reales = set()
    for c in citas:
        local = c["inicio"].astimezone(tz)
        reales.add(local.hour * 60 + local.minute)
    de_otros = any(c["para_quien"] for c in citas)
    nombres = {_plano(p["name"]) for p in profesionales}
    nombres |= {n.split()[0] for n in nombres if n and len(n.split()[0]) >= 4}

    def horas(plano: str) -> list[set[int]]:
        # «la de las 3»: `_horas` solo lee «a las 3».
        return _horas(re.sub(r"\bde (?=las? \d{1,2}\b)", "a ", plano))

    def dia(plano: str) -> bool:
        return any(p.search(plano) for p in (_FECHA, _DIA, _HOY, _MANANA, _PASADO))

    def habla_de_su_cita(plano: str) -> bool:
        if (
            plano.endswith("?")
            or "cancelad" in plano
            or _SIN_LUGAR.search(plano)
            or promete_traspaso(plano)
            or (not de_otros and _NO_HAY_DE_OTRO.search(plano))
        ):
            return False
        if _YA_HAY_CITA.search(plano):
            return True
        if _OFRECE.search(plano):
            return False
        return any(h & reales for h in horas(plano)) or bool(
            _TU_CITA.search(plano) and dia(plano)
        )

    def se_queda(oracion: str, plano: str) -> bool:
        if plano.endswith("?") or promete_traspaso(plano):
            return True
        if len(re.findall(r"\w+", plano)) < 4:
            return "$" in oracion  # «¡Claro!» solo acompañaba a lo que se quitó
        if "cancelad" in plano or _SIN_LUGAR.search(plano) or _OFRECE.search(plano):
            return True
        return not (
            horas(plano)
            or dia(plano)
            or any(re.search(rf"\b{re.escape(n)}\b", plano) for n in nombres if n)
        )

    hablo = False
    lineas: list[str] = []
    for linea in texto.splitlines():
        quedan = []
        for oracion in _ORACION.split(linea.strip()):
            plano = re.sub(r"\b([ap])\.?\s?m\b\.?", r"\1m", _plano(oracion))
            plano = _EMOJI_AL_FINAL.sub("", plano).strip()
            if not plano:
                continue
            if habla_de_su_cita(plano):
                if len(citas) == 1 and _OTRA_CITA.search(plano):
                    return fijo
                hablo = True
            elif se_queda(oracion, plano):
                quedan.append(oracion)
        if quedan:
            lineas.append(" ".join(quedan))
    if not hablo:
        return texto
    if not lineas:
        return fijo
    junto = fijo if recien else texto_de_citas_junto_a_mas(citas)
    return "\n\n".join([junto, "\n".join(lineas)])
