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

from app.candados import _oraciones, _plano, afirma_agendado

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
    """Lo que sale si el modelo insiste en decir mal la cita: los datos, sin más."""
    if len(citas) == 1 and not citas[0]["para_quien"]:
        return f"Tu cita está confirmada: {citas[0]['label']}."
    lineas = [
        f"- {c['label']}" + (f" (para: {c['para_quien']})" if c["para_quien"] else "")
        for c in citas
    ]
    return "\n".join(["Esto es lo que tengo en la agenda:", *lineas])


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
