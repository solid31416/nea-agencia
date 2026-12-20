"""Herramientas del LLM: update_ficha, move_stage, propose_slots, book_session, route_out, handoff.

Solo se reserva lo que se ofreció, y **quien manda sobre eso es el CRM**:
Vocero guarda la oferta contra la conversación y rechaza cualquier otro
instante. La tabla `offered_slots` de Nea es un ESPEJO de esa oferta, no una
segunda fuente de verdad: sirve para etiquetar con el día en palabras y para
frenar una alucinación antes de gastar un viaje de red. Si el CRM dice que un
horario no se ofreció, el espejo está viejo y se resincroniza con lo que él
mande.

Un fallo del CRM dentro de una tool regresa `{"ok": false, ...}` al LLM —
nunca tumba el turno.
"""
from __future__ import annotations

import logging
import re
from datetime import date, datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from app.cancelacion import (
    respuesta_del_lead,
    texto_cancelada,
    texto_pregunta,
    ya_se_pregunto,
)
from app.citas import citas_del_crm, citas_para_llm, horas_dichas
from app.crm import (
    AgendaUnavailable,
    CrmConflict,
    CrmError,
    SlotNotOffered,
    SlotTaken,
)
from app.dias import nombra_un_dia
from app.frecuencia import limpiar as limpiar_frecuencia
from app.profile import BusinessProfile
from app.state import AppContext, Conversation, OfferedSlot

logger = logging.getLogger("nea.tools")

# Cuántos huecos quedan RESERVABLES tras un propose_slots. El agente muestra 3
# a la vez (regla del prompt), pero guardar solo 3 lo dejaba sin nada que
# ofrecer cuando el lead pedía otro día: el catálogo reservable es más ancho
# que el menú que se enseña.
MAX_OFFERED = 12
# Con `fecha`, el CRM ofrece TODAS las horas de ese día (hasta 24). El espejo
# tiene que guardarlas todas: si guardara 12, Nea rechazaría por su cuenta la
# hora 13 que el CRM sí ofreció.
MAX_OFFERED_DIA = 24
# Reparto pedido al CRM: hasta 3 huecos por día, en 5 días distintos.
OFFER_PER_DAY = 3
OFFER_DAYS = 5

TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "update_ficha",
            "description": (
                "Guarda o actualiza la ficha del lead en el CRM (merge: solo los "
                "campos que mandes). Llámala en cuanto descubras un dato nuevo."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "rubro": {"type": "string"},
                    "rol": {
                        "type": "string",
                        "description": "dueno | hijo_del_dueno | empleado | otro",
                    },
                    "tamano_aprox": {"type": "string"},
                    "sistemas": {"type": "string"},
                    "dolor_principal": {"type": "string"},
                    "geo": {"type": "string"},
                    "calificado": {"type": "boolean"},
                    "resultado": {
                        "type": "string",
                        "description": "agendo | dio_diy | handoff | sin_respuesta",
                    },
                    "notas": {"type": "string"},
                    "cabello_cada_semanas": {
                        "type": "integer",
                        "description": (
                            "Cada cuántas SEMANAS se corta el cabello, si el cliente lo dijo. "
                            "«cada 15 días» = 2, «cada mes» = 4, «cada mes y medio» = 6."
                        ),
                    },
                    "barba_cada_semanas": {
                        "type": "integer",
                        "description": "Igual, para la barba, si el cliente lo dijo.",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_slots",
            "description": (
                "Consulta la disponibilidad real de la agenda del negocio. Sin "
                "fecha te regresa un REPARTO: unas horas de cada uno de los "
                "próximos días, con su día en palabras (hoy/mañana/nombre del "
                "día). Con fecha te regresa TODAS las horas libres de ese día, "
                "o por qué no hay (cerrado, lleno, aún sin agenda). Si el lead "
                "pide un día u hora que no viene en el reparto, consúltalo con "
                "fecha antes de contestar. SOLO los horarios de la última "
                "consulta con resultados serán reservables."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "profesional": {
                        "type": "string",
                        "description": (
                            "Opcional, solo si el negocio tiene PROFESIONALES "
                            "en el contexto: el nombre de con quién quiere el "
                            "lead. Sin él, cada hora puede salir con UNO solo, "
                            "el de su etiqueta; si trae `tambien_libres`, esos "
                            "también pueden a esa hora. Que alguien no salga "
                            "no significa que esté ocupado."
                        ),
                    },
                    "fecha": {
                        "type": "string",
                        "description": (
                            "Opcional, y SOLO si el lead nombró un día (\"el "
                            "jueves\", \"mañana\", \"el 20\"). En AAAA-MM-DD, "
                            "calculado con la fecha de hoy del contexto (\"el "
                            "jueves de la próxima semana\" → su fecha). Si solo "
                            "pregunta cuándo se puede, va SIN fecha: el reparto "
                            "ya empieza hoy."
                        ),
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "book_session",
            "description": (
                "Reserva la cita en uno de los horarios previamente ofrecidos. "
                "start_utc debe ser EXACTAMENTE el start_utc de un slot ofrecido "
                "en esta conversación. Llámala SOLO después de haber nombrado el "
                "día completo y de que el lead lo aceptara sin ambigüedad."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "start_utc": {
                        "type": "string",
                        "description": "ISO 8601 UTC del slot elegido, tal cual se ofreció",
                    },
                    "hora": {
                        "type": "string",
                        "description": (
                            "La hora local de ESTA cita, la que se le dijo al lead "
                            "(p. ej. '11:00 am'). Debe ser la del slot de start_utc."
                        ),
                    },
                    "dia_confirmado": {
                        "type": "string",
                        "description": (
                            "Lo que el lead escribió para aceptar ESE día concreto. "
                            "Si no puedes citarlo, todavía no confirmó: pregunta "
                            "en vez de reservar."
                        ),
                    },
                    "profesional": {
                        "type": "string",
                        "description": (
                            "Solo si el negocio tiene varios PROFESIONALES en "
                            "el contexto: con quién aceptó el lead la cita. Si "
                            "le da igual, el que dice la etiqueta del horario."
                        ),
                    },
                    "para_quien": {
                        "type": "string",
                        "description": (
                            "Solo si la cita es para OTRA persona que el lead "
                            "nombró: quién, siempre igual (p. ej. 'hijo'). Si "
                            "ya hay una de otra persona y esta es para el "
                            "lead, 'cliente'. Un «sí» repetido NO es otra "
                            "cita: nunca lo uses para apartar de nuevo."
                        ),
                    },
                },
                "required": ["start_utc", "hora", "dia_confirmado"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "reschedule_session",
            "description": (
                "Mueve la cita YA agendada del lead a otro horario ofrecido. "
                "Mismo protocolo que book_session: primero propose_slots, luego "
                "confirmas el día completo, y hasta entonces mueves."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "start_utc": {
                        "type": "string",
                        "description": "ISO 8601 UTC del nuevo slot, tal cual se ofreció",
                    },
                    "hora": {
                        "type": "string",
                        "description": (
                            "La hora local de ESTA cita, la que se le dijo al lead "
                            "(p. ej. '11:00 am'). Debe ser la del slot de start_utc."
                        ),
                    },
                    "dia_confirmado": {
                        "type": "string",
                        "description": "Lo que el lead escribió para aceptar ESE día",
                    },
                    "profesional": {
                        "type": "string",
                        "description": (
                            "Solo si el negocio tiene varios PROFESIONALES en "
                            "el contexto: con quién aceptó el lead la cita. Si "
                            "le da igual, el que dice la etiqueta del horario."
                        ),
                    },
                    "para_quien": {
                        "type": "string",
                        "description": (
                            "Solo si el lead tiene varias citas: de quién es "
                            "la que se mueve, como dice el contexto ('cliente' "
                            "si es la suya)."
                        ),
                    },
                },
                "required": ["start_utc", "hora", "dia_confirmado"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "route_out",
            "description": (
                "Marca al lead como no calificado (hoy). Después despídete con "
                "honestidad, compartiendo los recursos alternativos del negocio "
                "si existen, puerta abierta."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "handoff",
            "description": (
                "Pasa la conversación a un humano del negocio y pausa la IA. Tu "
                "mensaje de despedida se envía ANTES de la pausa — salvo en el "
                "handoff por hostilidad, donde cierras sobrio sin anunciarlo."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "reason": {
                        "type": "string",
                        "description": "Motivo breve (p.ej. 'pidió humano', 'duda fuera del conocimiento')",
                    }
                },
            },
        },
    },
]


# 038 — Mover al lead de etapa. No va en TOOL_SCHEMAS: solo existe cuando el
# contexto del turno trae `lead.nextStages` con algo (un CRM sin
# `POST /api/bot/stage`, como cloud o un raíz anterior, no manda la llave), y
# así el modelo no puede pedir una etapa que el CRM no le dio.
MOVE_STAGE_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "move_stage",
        "description": (
            "Avanza al lead en el pipeline del negocio. Llámala en el MISMO "
            "turno en que contestas (junto con tus otras herramientas) en "
            "cuanto el lead dijo qué necesita o para qué lo quiere, o pidió "
            "avanzar: precio, contratar, empezar, agendar o una cita. No la "
            "llames por un saludo, un «ok» ni una duda suelta sin intención. "
            "Solo a una de las etapas que el contexto dice que puedes usar: la "
            "que por su nombre mejor describa dónde va el lead. Es interno: no "
            "se lo anuncies al lead."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "etapa": {
                    "type": "string",
                    "description": "Nombre de la etapa, tal cual aparece en el contexto",
                }
            },
            "required": ["etapa"],
        },
    },
}


def profesionales_del_contexto(context: dict[str, Any] | None) -> list[dict[str, str]]:
    """vocero-cloud 233: los profesionales de `booking.agendas`; vacía con una sola agenda."""
    booking = (context or {}).get("booking")
    crudas = booking.get("agendas") if isinstance(booking, dict) else None
    if not isinstance(crudas, list):
        return []
    out: list[dict[str, str]] = []
    for a in crudas:
        if not isinstance(a, dict):
            continue
        id_, name = a.get("id"), a.get("name")
        if isinstance(id_, str) and id_ and isinstance(name, str) and name.strip():
            desc = a.get("description")
            out.append({"id": id_, "name": name.strip(), "description": desc.strip() if isinstance(desc, str) else ""})
    return out


# vocerocrm-cloud 243 — Fuentes de consulta: el catálogo o la lista de precios
# del negocio, que no cabe en el conocimiento. El CRM las manda en
# `sources` del contexto (solo las encendidas); sin ellas la herramienta no
# existe y el turno es el de siempre.
MAX_CONSULTAS_FUENTE = 3


def fuentes_del_contexto(context: dict[str, Any] | None) -> list[dict[str, str]]:
    """`sources` del contexto: `[{id, name, whenToUse, ifNotFound}]`."""
    crudas = (context or {}).get("sources")
    if not isinstance(crudas, list):
        return []
    out: list[dict[str, str]] = []
    for f in crudas:
        if not isinstance(f, dict):
            continue
        id_, name = f.get("id"), f.get("name")
        if not (isinstance(id_, str) and id_ and isinstance(name, str) and name.strip()):
            continue
        cuando = f.get("whenToUse")
        si_no = f.get("ifNotFound")
        out.append(
            {
                "id": id_,
                "name": name.strip(),
                "whenToUse": cuando.strip() if isinstance(cuando, str) else "",
                "ifNotFound": si_no if si_no in ("say", "handoff") else "say",
            }
        )
    return out


def schema_consultar_fuente(fuentes: list[dict[str, str]]) -> dict[str, Any]:
    lista = "\n".join(
        f"- {f['id']}: {f['name']}" + (f" — {f['whenToUse']}" if f["whenToUse"] else "")
        for f in fuentes
    )
    return {
        "type": "function",
        "function": {
            "name": "consultar_fuente",
            "description": (
                "Busca en una fuente de consulta del negocio (su catálogo, lista "
                "de precios o existencias) y devuelve lo que encontró. Úsala ANTES "
                "de contestar si el cliente pregunta si tienen algo, su precio o "
                "sus datos y la fuente lo cubre: lo que no está en la fuente no lo "
                "afirmes. Fuentes:\n" + lista
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "fuente": {
                        "type": "string",
                        "enum": [f["id"] for f in fuentes],
                        "description": "El id de la fuente",
                    },
                    "consulta": {
                        "type": "string",
                        "description": (
                            "SOLO el nombre, modelo o código de lo que pide, como "
                            "aparecería en la fuente: sin «tienen», «precio de» ni "
                            "saludos. Si la fuente está en otro idioma (p. ej. "
                            "nombres de juegos en inglés), tradúcelo: «pokemon "
                            "amarillo» → «pokemon yellow». Respeta los números: "
                            "«metal slug 6»."
                        ),
                    },
                },
                "required": ["fuente", "consulta"],
            },
        },
    }


def con_consultar_fuente(
    schemas: list[dict[str, Any]], fuentes: list[dict[str, str]]
) -> list[dict[str, Any]]:
    """El catálogo del turno más `consultar_fuente` si el negocio tiene fuentes."""
    return schemas + [schema_consultar_fuente(fuentes)] if fuentes else schemas


def _sin_acentos(texto: str) -> str:
    import unicodedata

    return "".join(
        c for c in unicodedata.normalize("NFD", texto.casefold()) if unicodedata.category(c) != "Mn"
    )


def resolver_profesional(valor: Any, profesionales: list[dict[str, str]]) -> dict[str, str] | None:
    """El profesional que pidió el modelo, por id o por nombre («Dra. Pérez», «perez»)."""
    if not isinstance(valor, str) or not valor.strip():
        return None
    v = valor.strip()
    for p in profesionales:
        if p["id"] == v:
            return p
    buscado = _sin_acentos(v).replace(".", "").strip()
    exactos = [p for p in profesionales if _sin_acentos(p["name"]).replace(".", "").strip() == buscado]
    if len(exactos) == 1:
        return exactos[0]
    parciales = [p for p in profesionales if buscado and buscado in _sin_acentos(p["name"]).replace(".", "")]
    return parciales[0] if len(parciales) == 1 else None


def etapas_siguientes(context: dict[str, Any] | None) -> list[str]:
    """Los nombres de `lead.nextStages` del contexto (038); vacía si no vienen."""
    lead = (context or {}).get("lead") or {}
    crudas = lead.get("nextStages")
    if not isinstance(crudas, list):
        return []
    return [
        e["name"].strip()
        for e in crudas
        if isinstance(e, dict) and isinstance(e.get("name"), str) and e["name"].strip()
    ]


def con_mover_etapa(schemas: list[dict[str, Any]], etapas: list[str]) -> list[dict[str, Any]]:
    """El catálogo del turno más `move_stage` si hay a dónde mover."""
    return schemas + [MOVE_STAGE_SCHEMA] if etapas else schemas


# Recordatorios de la cita: SOLO los manda la agenda v2 de Vocero Cloud. El
# CRM raíz no tiene recordatorios, y con este campo obligatorio en su
# book_session el modelo, para llenarlo, le preguntaba al lead «¿te mando un
# recordatorio antes de la sesión?» — una promesa que nadie iba a cumplir
# (e2e contra raíz, escenario 4). Sin la capacidad, el campo no existe.
RECORDATORIOS_ACEPTADOS = {
    "type": "boolean",
    "description": (
        "true SOLO si el lead autorizó explícitamente recibir "
        "recordatorios de ESTA cita. Reservar o confirmar el "
        "horario no implica permiso. Si no lo dijo o lo rechazó, false."
    ),
}

AGENDA_V2_SCHEMAS = [
    {"type": "function", "function": {"name": "list_bookings", "description": "Consulta las citas activas de esta conversación. Muestra sus etiquetas y pide elegir y confirmar antes de mover o cancelar. Nunca inventes una selección.", "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "cancel_session", "description": "Cancela la cita seleccionada SOLO después de confirmación explícita del cliente. Usa el selectionToken devuelto por list_bookings.", "parameters": {"type": "object", "properties": {"selection_token": {"type": "string"}, "confirmation": {"type": "boolean"}}, "required": ["selection_token", "confirmation"]}}},
]

# Barbería — solo si el CRM deja cancelar (`booking.canCancel`). No lleva
# ningún «ya confirmó»: eso lo comprueba el código (app/cancelacion.py).
CANCELAR_SCHEMA = {
    "type": "function",
    "function": {
        "name": "cancel_booking",
        "description": (
            "El lead quiere CANCELAR una cita por venir, sin cambiarla por "
            "otra hora. Llámala en cuanto lo pida: la primera vez no cancela, "
            "le manda la pregunta de confirmación. Cuando la conteste que sí, "
            "llámala otra vez y la cancela."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "para_quien": {
                    "type": "string",
                    "description": (
                        "Solo si el lead tiene varias citas: de quién es la "
                        "que se cancela, como dice el contexto ('cliente' si "
                        "es la suya). Una cita a la vez."
                    ),
                },
            },
        },
    },
}


def con_cancelar(schemas: list[dict[str, Any]], puede: bool) -> list[dict[str, Any]]:
    """El catálogo del turno más `cancel_booking` si este CRM deja cancelar."""
    return schemas + [CANCELAR_SCHEMA] if puede else schemas


# Herramientas que solo tienen sentido si el CRM agenda.
AGENDA_TOOLS = frozenset({"propose_slots", "book_session", "reschedule_session"})

# 034 — De qué clave del catálogo del CRM es cada herramienta. Una que no esté
# aquí no se puede apagar desde el CRM.
CLAVE_DE_HERRAMIENTA = {
    "update_ficha": "ficha",
    "move_stage": "etapa",
    "propose_slots": "agendar",
    "book_session": "agendar",
    "list_bookings": "agendar",
    "cancel_session": "agendar",
    "coordination_consent": "agendar",
    "reschedule_session": "reprogramar",
    "cancel_booking": "reprogramar",
    "route_out": "salida",
    "handoff": "escalar",
}


def solo_encendidas(schemas: list[dict[str, Any]], profile: Any) -> list[dict[str, Any]]:
    """Las herramientas que el perfil deja encendidas (034)."""
    permite = getattr(profile, "permite", None)
    if not callable(permite):
        return schemas
    return [
        t
        for t in schemas
        if permite(CLAVE_DE_HERRAMIENTA.get(t.get("function", {}).get("name", ""), "escalar"))
    ]


def tool_schemas(agenda_enabled: bool = True, agenda_v2: bool = False, coordination: bool = False) -> list[dict[str, Any]]:
    """El catálogo que se le ofrece al modelo en ESTE turno.

    Contra un CRM sin agenda no se le enseñan las herramientas de agendar: si
    se le enseñan, las llama, fallan todas y el lead recibe evasivas en vez de
    un handoff limpio. Que no exista la herramienta es más claro que pedirle al
    prompt que se acuerde de no usarla.
    """
    if agenda_enabled:
        if agenda_v2:
            import copy
            schemas = copy.deepcopy(TOOL_SCHEMAS)
            for tool in schemas:
                if tool["function"]["name"] == "book_session":
                    params = tool["function"]["parameters"]
                    params["properties"]["recordatorios_aceptados"] = dict(RECORDATORIOS_ACEPTADOS)
                    params["required"].append("recordatorios_aceptados")
                if tool["function"]["name"] == "reschedule_session":
                    params = tool["function"]["parameters"]
                    params["properties"]["selection_token"] = {"type": "string", "description": "Token de list_bookings de la cita elegida y confirmada por el cliente"}
                    params["required"].append("selection_token")
            return schemas + AGENDA_V2_SCHEMAS + ([{"type": "function", "function": {"name": "coordination_consent", "description": "Registra consentimiento EXPLÍCITO para un único recordatorio de coordinación tras 24 horas sin reservar. Nunca deduzcas consentimiento por pedir una cita. consent=false si rechaza seguimiento. Solo tras ofrecer horarios.", "parameters": {"type": "object", "properties": {"consent": {"type": "boolean"}}, "required": ["consent"]}}}] if coordination else [])
        return TOOL_SCHEMAS
    return [
        t
        for t in TOOL_SCHEMAS
        if t.get("function", {}).get("name") not in AGENDA_TOOLS
    ]


def _meeting(result: dict[str, Any]) -> tuple[str | None, bool]:
    """Enlace de la reunión y si el CRM lo dejó pendiente.

    Vocero devuelve `meetingLink` desde que la entrega de la reunión es un
    conector (puede ser Zoom, Google Meet o la sala fija del negocio); antes
    era `zoomJoinUrl`, y ese nombre se sigue aceptando para no romper un CRM
    viejo. Leer solo el viejo hacía que el enlace llegara SIEMPRE vacío contra
    un Vocero actual: la cita se creaba bien y el lead se quedaba sin por dónde
    entrar.

    `linkPending` es lo que evita prometer de más: la cita existe pero el
    proveedor todavía no entregó el enlace, así que se confirma la cita y se
    dice que el enlace llega en un momento.
    """
    link = result.get("meetingLink") or result.get("zoomJoinUrl")
    pending = bool(result.get("linkPending"))
    return (str(link) if link else None), pending


def _iso_z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_utc(value: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except (TypeError, ValueError, AttributeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _label_of(raw: dict[str, Any], start: datetime) -> str:
    """Etiqueta con el día en palabras: "hoy viernes 7 de agosto, 10:30".

    La corta del CRM ("vie 7 ago, 10:30") se presta a que el lead entienda
    otro día: basta que conteste "10:30, de mañana" a una oferta de HOY para
    agendar mal. Si el CRM no manda `dayLabel` (respuestas sin reparto, p. ej.
    las alternativas de un slot_taken), se cae a la corta.
    """
    day_label = str(raw.get("dayLabel") or "").strip()
    time = str(raw.get("time") or "").strip()
    if day_label and time:
        # vocero-cloud 233: con varios profesionales, el horario dice con
        # quién es. Sin esto el lead acepta «el martes a las 10» sin saber
        # con quién, y se presenta a otra consulta.
        agenda = raw.get("agenda")
        nombre = agenda.get("name") if isinstance(agenda, dict) else None
        con = f" con {nombre.strip()}" if isinstance(nombre, str) and nombre.strip() else ""
        return f"{day_label}, {time}{con}"
    return str(raw.get("label") or _iso_z(start))


def _fecha_pedida(value: Any) -> str | None:
    """AAAA-MM-DD válida, o None. El modelo a veces manda "jueves" o "17/09"."""
    texto = str(value or "").strip()
    try:
        return date.fromisoformat(texto).isoformat() if len(texto) == 10 else None
    except ValueError:
        return None


def _cobertura(query: dict[str, Any] | None) -> dict[str, Any]:
    """Qué decirle al modelo de lo que NO viene en el reparto.

    Antes se le decía "esta es TODA la agenda: los días que no aparecen NO
    tienen agenda". No era cierto —el reparto son unas horas de unos cuantos
    días— y en Tobaxis sonó así: "la próxima semana jueves o viernes ya no
    tienen agenda" (no se habían consultado) y "el jueves a las 11 no hay"
    (solo veía las 3 primeras horas del día).
    """
    base = (
        "Ofrécele máximo 3, con su etiqueta tal cual (día incluido), los que "
        "embonen con lo que pidió. Esta lista es un REPARTO, no toda la agenda: "
        "si pide un día u hora que no ves aquí, llama propose_slots con "
        "fecha=AAAA-MM-DD ANTES de contestarle. Nunca digas que un día u hora "
        "no tiene agenda sin haber consultado ese día. Si pide TODOS los "
        "horarios sin decir el día, NO le des este reparto como si fuera todo: "
        "pregúntale para qué día y consulta ese día con fecha."
    )
    if not query:
        return {"instrucciones": base}
    out: dict[str, Any] = {"instrucciones": base}
    if query.get("coveredUntil"):
        out["revisado_hasta"] = query["coveredUntil"]
        out["instrucciones"] += (
            f" Los días posteriores al {query['coveredUntil']} NO se revisaron."
        )
    if query.get("perDay"):
        out["instrucciones"] += (
            f" De cada día solo ves hasta {query['perDay']} horas; puede haber más."
        )
    if query.get("horizonEnd"):
        out["se_agenda_hasta"] = query["horizonEnd"]
    return out


def _slots_from_payload(
    conversation_id: int,
    raw_slots: list[dict[str, Any]],
    limit: int = MAX_OFFERED,
) -> list[OfferedSlot]:
    """Convierte slots del CRM ({startUtc,endUtc,label}) a OfferedSlot, tolerante."""
    out: list[OfferedSlot] = []
    for raw in raw_slots[:limit]:
        start = _parse_utc(str(raw.get("startUtc") or ""))
        if start is None:
            continue
        end = _parse_utc(str(raw.get("endUtc") or "")) if raw.get("endUtc") else None
        out.append(
            OfferedSlot(
                conversation_id=conversation_id,
                start_utc=start,
                end_utc=end,
                label=_label_of(raw, start),
            )
        )
    return out


def _zona_del_negocio(ctx: AppContext) -> ZoneInfo:
    """La zona de AGENT_TIMEZONE, o CDMX si no es válida.

    Es el respaldo: el turno le pasa a `ToolRuntime` la zona que el CRM manda
    para ese negocio (`zona_del_negocio`, app/prompt.py).
    """
    try:
        return ZoneInfo(getattr(ctx.settings, "agent_timezone", "") or "America/Mexico_City")
    except Exception:
        return ZoneInfo("America/Mexico_City")


def _slots_for_llm(
    slots: list[OfferedSlot], crudos: list[dict[str, Any]] | None = None
) -> list[dict[str, Any]]:
    """Los horarios para el modelo; con `crudos`, también quién más puede.

    Va aparte de la etiqueta porque esa se le repite al lead al confirmar.
    """
    otros = _tambien_libres(crudos or [])
    out: list[dict[str, Any]] = []
    for s in slots:
        item: dict[str, Any] = {"start_utc": _iso_z(s.start_utc), "label": s.label}
        if nombres := otros.get(int(s.start_utc.timestamp())):
            item["tambien_libres"] = nombres
        out.append(item)
    return out


def _tambien_libres(crudos: list[dict[str, Any]]) -> dict[int, list[str]]:
    """`otrasAgendas` del CRM: quién más está libre a cada hora (por epoch)."""
    out: dict[int, list[str]] = {}
    for raw in crudos:
        start = _parse_utc(str(raw.get("startUtc") or ""))
        otras = raw.get("otrasAgendas")
        if start is None or not isinstance(otras, list):
            continue
        nombres = [
            a["name"].strip()
            for a in otras
            if isinstance(a, dict) and isinstance(a.get("name"), str) and a["name"].strip()
        ]
        if nombres:
            out[int(start.timestamp())] = nombres
    return out


def _nota_de_libres(slots: list[dict[str, Any]]) -> dict[str, str]:
    if not any("tambien_libres" in s for s in slots):
        return {}
    return {
        "con_quien": (
            "en cada horario está libre quien dice la etiqueta Y los de "
            "`tambien_libres`. Si el lead quiere a uno de ellos, SÍ tiene lugar a "
            "esa hora: no hace falta volver a consultar. Al reservar manda en "
            "`profesional` a quien aceptó."
        ),
        "si_son_varias_personas": (
            "si pidió cita para VARIAS personas a la misma hora, reparte tú: uno distinto "
            "para cada quien, y pregúntale una sola vez si apartas las dos («¿Te aparto a ti "
            "con Ana y a tu hijo con Luis, los dos a las 3?»). No le preguntes quién va con "
            "quién ni cómo se llama la otra persona. Si acepta, llama book_session una vez "
            "por persona en ese mismo turno. Si son más que los profesionales libres, los "
            "que no quepan van a la hora siguiente. No lo pases al equipo por ser varios"
        ),
    }


# Para el CRM, la cita del propio cliente dicha con todas sus letras.
EL_CLIENTE = "cliente"


def _otra_persona(para_quien: dict[str, str]) -> str | None:
    """Para quién es, si no es para el propio cliente."""
    valor = para_quien.get("para_quien")
    return None if valor is None or _sin_acentos(valor) == EL_CLIENTE else valor


def _clave_persona(valor: str | None, *, numero: bool = False) -> str:
    """«mi hermano», «Hermano» y «hermano 2» son «hermano»; con `numero`, el 2 cuenta."""
    palabras = re.findall(r"[a-z]+|\d+" if numero else r"[a-z]+", _sin_acentos(valor or ""))
    return " ".join(p for p in palabras if p not in ("para", "mi", "su", "el", "la"))


# Pide a una persona: entonces sí se le pasa, aunque venga en grupo.
_PIDE_PERSONA = re.compile(
    r"\b(?:humano|asesor|encargad[oa]|duen[oa]|gerente|hablar con|me (?:llam|marc|atiend)\w+|"
    r"(?:una|con) persona|alguien)\b"
)

_YA_QUEDO = re.compile(r"\b(?:quedo|quedaron|esta|sigue) (?:confirmada|confirmadas|cambiada|cancelada|en pie)\b")
_CON_QUIEN_SEA = re.compile(
    r"\b(?:el|la|quien|cualquiera) que (?:pueda|puede|este|esta|tenga|tengas|sea|quieras)\b"
    r"|\bcon (?:quien|cualquiera|otro|otra|el otro|la otra)\b|\bquien sea\b|\bcualquiera\b"
    r"|\b(?:me )?da (?:igual|lo mismo)\b"
)


_CUANTAS = {"dos": 2, "tres": 3, "cuatro": 4, "cinco": 5, "seis": 6, **{str(n): n for n in range(2, 7)}}
_N = "|".join(_CUANTAS)
# Nea: «¿Te aparto las tres citas?». El lead: «Sí, aparta las tres». «Las dos» a
# secas no cuenta: puede ser la hora o los dos barberos.
_DICE_N_CITAS = re.compile(rf"\b({_N}) (?:citas|cortes|lugares)\b(?! (?:anteriores|canceladas))")
_APARTA_N = re.compile(
    rf"\b(?:apart|agend|reserv|confirm)\w* (?:l[ao]s )?({_N})\b(?! de la| en punto|:)"
)
_SOLO_UNA = re.compile(r"\b(?:solo|solamente|nada mas|nomas|unicamente|mejor)\b")
_FAMILIA = (
    r"(?:hij|espos|herman|pap|mam|amig|novi|prim|sobrin|nin|cunad|suegr|tio|tia|abuel|"
    r"compadre|marido|mujer|senora|jef|chav|compa)\w*"
)
_VARIAS_PERSONAS = re.compile(
    rf"\b(?:{_N}) (?:citas|cortes|lugares|personas)\b|\bsomos (?:{_N})\b"
    rf"|\bpara mi\b.*\b(?:y|otr[ao])\b.*\b(?:para (?:mi|el|la|un|una) (?:otr[ao] )?{_FAMILIA}|para otra persona)"
    rf"|\bpara (?:mi|el|la) {_FAMILIA}\b.*\by\b.*\bpara mi\b(?! {_FAMILIA})"
    rf"|\bmis? {_FAMILIA} y (?:yo|para mi|a mi|mi {_FAMILIA})\b|\by mis? {_FAMILIA}\b|\byo y mi\b",
    re.DOTALL,
)


def citas_que_acepto(pregunta: str | None, respuesta: str | None) -> int:
    """Barbería — cuántas citas aceptó apartar de una vez; 0 si no lo dijo."""
    lead = _sin_acentos(respuesta or "")
    if _SOLO_UNA.search(lead):
        return 0
    if m := _APARTA_N.search(lead):
        return _CUANTAS[m[1]]
    nea = _sin_acentos(pregunta or "").rpartition("¿")[2] if "¿" in (pregunta or "") else ""
    m = _DICE_N_CITAS.search(nea)
    return _CUANTAS[m[1]] if m else 0


_SOMOS_N = re.compile(rf"\bsomos ({_N})\b|\b({_N}) (?:personas|citas|cortes)\b")
_LAS_N = re.compile(rf"(?<!a )\bl[ao]s ({_N})\b(?! de la| en punto|:)")


def cuantas_pidio(mensajes: list[tuple[str, str]]) -> int:
    """Barbería — para cuántas personas pidió cita («somos cuatro»); 0 si no se sabe.

    `mensajes` es la plática reciente, (rol, texto). Una confirmación cierra la
    cuenta: lo de antes ya se apartó, salvo que insista («sí, las cuatro»).
    """
    n = antes = 0
    for rol, texto in mensajes:
        plano = _sin_acentos(texto or "")
        if rol == "assistant":
            if _YA_QUEDO.search(plano):
                n, antes = 0, n or antes
            continue
        if "cuanto" in plano:
            continue  # «¿cuánto cuestan dos cortes?» no es pedirlos
        if re.search(r"\b(?:solo|solamente|nada mas|nomas|unicamente)\b", plano):
            n = 0
        elif m := _SOMOS_N.search(plano):
            n = _CUANTAS[m[1] or m[2]]
        elif re.search(r"\b(?:un|una) (?:corte|cita)\b", plano) or pide_para_varias(texto):
            n = 0
        elif antes and (m := _LAS_N.search(plano)) and _CUANTAS[m[1]] == antes:
            n = antes
    return n


def _aviso_de_faltantes(faltan: int) -> str:
    # Sin decir «tres citas»: en el siguiente turno se leería como otra petición.
    cuantas = "una" if faltan == 1 else str(faltan)
    return (
        f"⚠️ Me {'faltó' if faltan == 1 else 'faltaron'} {cuantas} por apartar. "
        "¿Para quién es y a qué hora te reviso?"
    )


def _horas_nombradas(texto: str | None) -> list[set[int]]:
    """Como `horas_dichas`, y «a las 11 y media» son las 11:30."""
    texto = re.sub(r"\b(\d{1,2}) y media\b", r"\1:30", texto or "", flags=re.IGNORECASE)
    return horas_dichas(re.sub(r"\b(\d{1,2}) y cuarto\b", r"\1:15", texto, flags=re.IGNORECASE))


def pide_para_varias(texto: str | None) -> bool:
    """«Para mí y para mi hijo», «somos tres», «dos cortes»."""
    return _VARIAS_PERSONAS.search(_sin_acentos(texto or "")) is not None


def _con_quien_acepto(
    pregunta: str | None, respuesta: str | None, profesionales: list[dict[str, str]]
) -> dict[str, str] | None:
    """Barbería — con quién aceptó el lead, si no hay duda; None si la hay.

    En la prueba de dic 2026 Nea preguntó «¿a las 3 con Demo 2, va?», el lead
    dijo que sí y el modelo apartó con Demo 3, que era el de la etiqueta. Solo
    cuenta cuando la pregunta (o, si no nombra a nadie, el mensaje entero)
    nombra a UNO y el lead no nombró a otro al contestar.

    Una confirmación no es una pregunta: «Tu cita quedó confirmada… con Demo 3»
    bloqueaba la del hijo con Demo 2. Y «con el que pueda» no es aceptar a uno.
    """
    if not pregunta or not respuesta or _nombrados(respuesta, profesionales):
        return None
    if _YA_QUEDO.search(_sin_acentos(pregunta)) or _CON_QUIEN_SEA.search(_sin_acentos(respuesta)):
        return None
    ultima = pregunta.rpartition("¿")[2] if "¿" in pregunta else ""
    nombrados = _nombrados(ultima, profesionales) or _nombrados(pregunta, profesionales)
    return nombrados[0] if len(nombrados) == 1 else None


_CON_OTRO = re.compile(
    r"\b(?:con )?(?:otr[oa] (?:barber[oa]|persona|profesional)|algun otro|alguna otra|alguien mas|"
    r"algui?en que (?:pueda|este)|quien mas)\b|\bcon otr[oa]\b"
)
_ESA_HORA = re.compile(r"\b(?:a|en) (?:esa|la) (?:misma )?hora\b|\bmisma hora\b")


def pregunta_por_otro_a_esa_hora(respuesta: str | None) -> bool:
    """Barbería — «¿y a esa misma hora con otro barbero?»."""
    plano = _sin_acentos(respuesta or "")
    if not _CON_OTRO.search(plano) or len(_horas_nombradas(respuesta)) > 1:
        return False
    return bool(_ESA_HORA.search(plano) or _horas_nombradas(respuesta))


_YA_TE_DIJE = re.compile(
    r"[¡!]?(?:(?:es[ao]s?|como)\s+)?ya\s+te\s+(?:l[aoe]s?\s+)?"
    r"(?:dije|hab[ií]a\s+dicho|coment[eé]|mencion[eé])\b[^.!?¿¡:,\n]{0,25}[.!]+[^\w¿¡\n]*",
    re.IGNORECASE,
)


def sin_ya_te_dije(texto: str) -> str:
    """«¡Esa ya te la dije! 😊 A las 4 puede…» → «A las 4 puede…». Suena a regaño."""
    quitado = _YA_TE_DIJE.sub("", texto, count=1).strip()
    return quitado or texto


def _nombrados(texto: str, profesionales: list[dict[str, str]]) -> list[dict[str, str]]:
    """Los profesionales que nombra el texto: completo, o el primer nombre si es único."""
    plano = _sin_acentos(texto)
    primeros = [(_sin_acentos(p["name"]).split() or [""])[0] for p in profesionales]

    def dice(nombre: str) -> bool:
        return bool(nombre) and re.search(rf"(?<!\w){re.escape(nombre)}(?!\w)", plano) is not None

    return [
        p
        for p, primero in zip(profesionales, primeros)
        if dice(_sin_acentos(p["name"]).strip())
        or (primeros.count(primero) == 1 and dice(primero))
    ]


def _con_otro_para_llm(
    pedido: str, slots: list[OfferedSlot], crudos: list[dict[str, Any]]
) -> dict[str, Any]:
    """Las horas en que el profesional pedido está ocupado y otro puede."""
    lista = _slots_for_llm(slots, crudos)
    return {
        "ocupado_pero_con_otro": lista,
        "si_pidio_una_de_esas_horas": (
            f"a las horas de `ocupado_pero_con_otro` {pedido} está ocupado, pero está "
            "libre quien dice la etiqueta (y los de `tambien_libres`). Si el lead "
            "pidió una de esas horas, díselo en ESTE mensaje: primero esa misma "
            f"hora con UNO que sí puede y luego las más cercanas de {pedido}. Si ya "
            "dijo que le da igual con quién, o que solo puede a esa hora, "
            "ofrécele solo esa hora con uno que sí puede. Si la hora que pidió no "
            "está aquí ni en `horas_libres`, nadie puede a esa hora. Nunca lo "
            "cambies de persona sin decírselo; al reservar manda en `profesional` "
            "a quien aceptó."
        ),
    }


def _etiqueta_real(
    label: str, del_crm: Any, profesionales: list[dict[str, str]]
) -> str:
    """La etiqueta del horario, con quien el CRM dice que QUEDÓ la cita.

    El horario pudo ofrecerse con otro. Lo que se le confirma al lead sale de
    la respuesta del CRM y no de lo que pidió el modelo: si un CRM que no
    conoce `agendaId` la apartó con otra persona, se dice esa.
    """

    def con(texto: str) -> str | None:
        return next(
            (p["name"] for p in profesionales if texto.endswith(f" con {p['name']}")), None
        )

    real = con(str(del_crm or ""))
    if real is None:
        return label
    ofrecido = con(label)
    base = label[: -len(f" con {ofrecido}")] if ofrecido else label
    return f"{base} con {real}"


class ToolRuntime:
    """Ejecuta las tool-calls de UN turno y acumula sus efectos."""

    def __init__(
        self,
        ctx: AppContext,
        conv: Conversation,
        crm_conversation_id: str,
        profile: BusinessProfile | None = None,
        tz: ZoneInfo | None = None,
        conversacion_reciente: str | None = None,
        etapas: list[str] | None = None,
        profesionales: list[dict[str, str]] | None = None,
        fuentes: list[dict[str, str]] | None = None,
        citas: list[dict[str, Any]] | None = None,
        puede_cancelar: bool = False,
        ultimo_de_nea: str | None = None,
        respuesta: str | None = None,
        dijo: str | None = None,
        pidio: int = 0,
    ) -> None:
        self._ctx = ctx
        # Barbería — cancelar (app/cancelacion.py): lo último que Nea le dijo
        # al lead, si es reciente, y lo que el lead contestó.
        self.puede_cancelar = puede_cancelar
        self._ultimo_de_nea = ultimo_de_nea
        self._respuesta = respuesta
        # Lo mismo, también cuando es su primer mensaje y no contesta nada.
        self._dijo = dijo
        # Para cuántas personas pidió cita en esta plática; 0 si no lo dijo.
        self._pidio = pidio
        self._insiste_en_pasarlo = False
        self.por_cancelar: dict[str, Any] | None = None
        self.cancelada: dict[str, Any] | None = None
        # Barbería — tiene varias y no se sabe cuál quiere mover o cancelar.
        self.falta_elegir = False
        # Barbería — las citas por venir del lead según el CRM (app/citas.py).
        # None ⇒ no se sabe, y las citas se tratan como siempre. El contexto
        # de cloud solo trae la próxima: no sirve para comparar.
        self.citas = citas if getattr(ctx.crm, "supports_booking_agenda", False) else None
        # Las que tenía al empezar el turno: un 409 mete en `citas` las recién
        # apartadas, y se contaban dos veces.
        self._citas_antes = len(self.citas or [])
        # vocerocrm-cloud 243 — dónde puede buscar (`sources` del contexto).
        self.fuentes: list[dict[str, str]] = list(fuentes or [])
        self.consultas_fuente = 0
        # Una consulta sin resultado con «si no encuentra: pasar al equipo»
        # (o una fuente que no respondió) deja aquí el traspaso pendiente;
        # otra consulta que sí encuentra lo quita. turn.py lo vuelve handoff
        # si el modelo no lo hizo: esa regla es del dueño, no del modelo.
        self.fuente_pide_equipo: str | None = None
        # vocero-cloud 233 — con quién se puede agendar (`booking.agendas`).
        self.profesionales: list[dict[str, str]] = list(profesionales or [])
        # 038 — A qué etapas puede mover al lead (`lead.nextStages`).
        self.etapas: list[str] = list(etapas or [])
        # Lo último que se dijo en la conversación (app/dias.py). None ⇒ no
        # se sabe, y la fecha del modelo pasa sin revisar.
        self._conversacion_reciente = conversacion_reciente
        self._conv = conv
        self._crm_conv_id = crm_conversation_id
        self._profile = profile or BusinessProfile()
        self._tz = tz or _zona_del_negocio(ctx)
        # Efectos observables por turn.py:
        self.handoff_reason: str | None = None  # se ejecuta DESPUÉS de la despedida
        self.booked = False
        self.booking_confirmation: dict[str, Any] | None = None
        # Barbería — «aparta las dos»: lo que ya se apartó en este turno, sus
        # etiquetas después de la primera, y la oferta de la que salieron.
        self._apartadas: list[dict[str, Any]] = []
        self.otras_confirmadas: list[dict[str, Any]] = []
        self._oferta_del_turno: list[OfferedSlot] = []
        self.reschedule_confirmation: dict[str, Any] | None = None
        self.routed_out = False
        self.proposed = False
        self.etapa_movida: str | None = None

    async def execute(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        try:
            if name == "coordination_consent" and getattr(self._ctx.crm, "supports_coordination", False):
                if not isinstance(args.get("consent"), bool):
                    return {"ok": False, "error": "explicit_consent_required"}
                return await self._ctx.crm.set_coordination_consent(self._crm_conv_id, args["consent"])
            if name == "list_bookings" and getattr(self._ctx.crm, "supports_agenda_v2", False):
                return {"ok": True, "bookings": await self._ctx.crm.list_bookings(self._crm_conv_id)}
            if name == "cancel_session" and getattr(self._ctx.crm, "supports_agenda_v2", False):
                if args.get("confirmation") is not True or not args.get("selection_token"):
                    return {"ok": False, "error": "confirmation_required"}
                return await self._ctx.crm.cancel_booking(self._crm_conv_id, str(args["selection_token"]), True)
            if name == "update_ficha":
                return await self._update_ficha(args)
            if name == "move_stage":
                return await self._move_stage(args)
            if name == "propose_slots":
                return await self._propose_slots(args)
            if name == "book_session":
                return await self._book_session(args)
            if name == "reschedule_session":
                return await self._reschedule_session(args)
            if name == "cancel_booking" and self.puede_cancelar:
                return await self._cancel_booking(args)
            if name == "route_out":
                return await self._route_out()
            if name == "handoff":
                return self._handoff(args)
            if name == "consultar_fuente" and self.fuentes:
                return await self._consultar_fuente(args)
            logger.warning("tools: herramienta desconocida %r", name)
            return {"ok": False, "error": f"herramienta desconocida: {name}"}
        except CrmError as exc:
            logger.warning("tools: %s falló contra el CRM: %s", name, exc)
            return {
                "ok": False,
                "error": "crm_error",
                "detalle": "no pude completar la acción; continúa la conversación o haz handoff",
            }

    async def _update_ficha(self, args: dict[str, Any]) -> dict[str, Any]:
        # Tolera el drift del LLM: manda lo que haya, el CRM normaliza flojo.
        ficha = limpiar_frecuencia({k: v for k, v in args.items() if v is not None})
        if not ficha:
            return {"ok": True, "nota": "sin campos nuevos"}
        await self._ctx.crm.put_ficha(self._crm_conv_id, ficha)
        return {"ok": True}

    async def _move_stage(self, args: dict[str, Any]) -> dict[str, Any]:
        etapa = str(args.get("etapa") or "").strip()
        if not etapa:
            return {"ok": False, "error": "falta_etapa", "etapas": self.etapas}
        try:
            data = await self._ctx.crm.move_stage(self._crm_conv_id, etapa)
        except CrmConflict as exc:
            # El CRM manda la regla (solo hacia adelante, herramienta
            # encendida): su mensaje dice a dónde sí, y con eso se corrige.
            error = exc.payload.get("error")
            detalle = error.get("message") if isinstance(error, dict) else None
            return {"ok": False, "error": exc.code, "detalle": detalle or "no se movió"}
        movida = ((data or {}).get("lead") or {}).get("stageName") or etapa
        self.etapa_movida = movida
        return {"ok": True, "etapa": movida, "nota": "hecho; no se lo anuncies al lead"}

    async def _propose_slots(self, args: dict[str, Any]) -> dict[str, Any]:
        fecha = _fecha_pedida(args.get("fecha"))
        if args.get("fecha") and fecha is None:
            return {
                "ok": False,
                "error": "fecha_invalida",
                "detalle": "fecha va como AAAA-MM-DD (p. ej. 2026-09-17); vuelve a llamar",
            }
        profesional = resolver_profesional(args.get("profesional"), self.profesionales)
        if args.get("profesional") and self.profesionales and profesional is None:
            return {
                "ok": False,
                "error": "profesional_desconocido",
                "detalle": "usa el nombre o el id de uno de estos, o llama sin profesional para ver a todos",
                "profesionales": [{"id": p["id"], "nombre": p["name"]} for p in self.profesionales],
            }
        fecha_ignorada: str | None = None
        if fecha is None:
            # Barbería — «cámbiamela a las 4»: es el día de SU cita, no hoy.
            fecha = await self._dia_de_su_cita()
        elif (
            fecha
            and self._conversacion_reciente is not None
            and not nombra_un_dia(self._conversacion_reciente)
        ):
            # Nadie nombró un día: el reparto empieza hoy. Ver app/dias.py.
            logger.info(
                "tools: propose_slots con fecha=%s sin que el lead nombrara un "
                "día — consulto el reparto",
                fecha,
            )
            fecha_ignorada, fecha = fecha, None
        # La conversación va SIEMPRE: es contra ella que el CRM registra la
        # oferta, y sin ella no hay nada reservable después.
        try:
            consulta = await self._ctx.crm.consultar_huecos(
                self._crm_conv_id,
                date=fecha,
                limit=MAX_OFFERED,
                per_day=OFFER_PER_DAY,
                days=OFFER_DAYS,
                **({"agenda_id": profesional["id"]} if profesional else {}),
            )
        except AgendaUnavailable:
            return self._sin_agenda()
        query = consulta.get("query") if isinstance(consulta.get("query"), dict) else None
        if fecha:
            con_otro = (
                await self._con_otro_ese_dia(fecha, profesional, consulta["slots"], query)
                if profesional
                else []
            )
            return await self._huecos_del_dia(
                fecha, consulta["slots"], query, profesional, con_otro
            )

        slots = _slots_from_payload(self._conv.id, consulta["slots"])
        if not slots:
            return {
                "ok": False,
                "error": "sin_disponibilidad",
                "detalle": "no hay horarios abiertos; ofrece handoff para coordinar directo",
            }
        await self._ctx.store.replace_offered_slots(self._conv.id, slots)
        self.proposed = True
        para_llm = _slots_for_llm(slots, consulta["slots"])
        resultado = {
            "ok": True,
            "slots": para_llm,
            **_nota_de_libres(para_llm),
            "dias_con_agenda": sorted(
                {s.label.rsplit(",", 1)[0].strip() for s in slots}
            ),
            **_cobertura(query),
        }
        if fecha_ignorada:
            resultado["fecha_no_consultada"] = fecha_ignorada
            resultado["instrucciones"] = (
                f"No consulté el {fecha_ignorada}: el lead no pidió un día. Este "
                "es el reparto desde HOY. Ofrécele los más próximos, empezando "
                "por hoy si hay. " + resultado["instrucciones"]
            )
        return resultado

    async def _dia_de_su_cita(self) -> str | None:
        """El día de su única cita, si pide otra hora y no dijo de qué día; o None."""
        if not self.citas or len(self.citas) != 1 or not self._respuesta:
            return None
        if nombra_un_dia(self._respuesta) or not horas_dichas(self._respuesta):
            return None
        dia = self.citas[0]["inicio"].astimezone(self._tz).date()
        ofrecidos = await self._ctx.store.get_offered_slots(self._conv.id)
        if any(s.start_utc.astimezone(self._tz).date() != dia for s in ofrecidos):
            return None  # se está hablando de otro día
        return dia.isoformat()

    def nota_de_otro_a_esa_hora(self) -> str | None:
        """Barbería — preguntó por UNA hora con alguien más: se le ofrece solo esa.

        Dic 2026: Nea contestó «Demo 3 a las 4, ¿o Demo 1 a las 3:30 o 4:30?»,
        el lead dijo «sí, apártala» y no se supo cuál. None si no aplica.
        """
        if (
            not self._ctx.agenda_enabled
            or len(self.profesionales) < 2
            or self._son_varias()
            or not pregunta_por_otro_a_esa_hora(self._respuesta)
        ):
            return None
        return (
            "[SISTEMA] El lead pregunta si ALGUIEN MÁS puede a la hora de la que vienen hablando. "
            "Si no tienes a la vista quién está libre a esa hora, consúltalo con propose_slots. Si "
            "alguien puede, ofrécele UNA sola opción: el día, esa misma hora y UN nombre, y "
            "pregúntale si se la apartas («Sí, a las 4:00 pm puede Luis. ¿Te la aparto con él?»). "
            "No menciones otras horas ni a quien está ocupado: así un «sí» basta. Si nadie puede a "
            "esa hora, díselo y ofrécele lo más cercano. Contesta con gusto aunque ya se lo "
            "hubieras ofrecido; no le digas que ya se lo dijiste."
        )

    async def horarios_para_mover(self) -> dict[str, Any] | None:
        """Barbería — pide otra hora para su cita: la agenda de ese día, antes de contestar.

        En la prueba de dic 2026, a «mejor cámbiamela a las 4» el modelo contestó
        «Demo 2 está libre» sin consultar, y estaba ocupado. None si no aplica.
        """
        if not self._ctx.agenda_enabled:
            return None
        fecha = await self._dia_de_su_cita()
        if fecha is None or not self.citas:
            return None
        dichas = horas_dichas(self._respuesta)
        for s in await self._ctx.store.get_offered_slots(self._conv.id):
            local = s.start_utc.astimezone(self._tz)
            if any(local.hour * 60 + local.minute in h for h in dichas):
                return None  # esa hora ya se la ofreció la agenda
        inicio = self.citas[0]["inicio"].astimezone(self._tz)
        suya = inicio.hour * 60 + inicio.minute
        if all(suya in h for h in dichas):
            return None  # solo repite la hora que ya tiene
        # Si no nombró a nadie, primero con quien ya la tiene.
        quien = _nombrados(self._respuesta or "", self.profesionales) or _nombrados(
            self.citas[0]["label"], self.profesionales
        )
        args = {"fecha": fecha, **({"profesional": quien[0]["id"]} if len(quien) == 1 else {})}
        resultado = await self.execute("propose_slots", args)
        return resultado if resultado.get("ok") else None

    async def _con_otro_ese_dia(
        self,
        fecha: str,
        profesional: dict[str, str],
        suyos: list[dict[str, Any]],
        query: dict[str, Any] | None,
    ) -> list[dict[str, Any]]:
        """Barbería — las horas en que el pedido NO puede y otro sí.

        En la prueba de dic 2026 pidieron «a las 3 con Demo 1», que estaba
        ocupado: el agente ofreció otras horas de Demo 1 y calló que Demo 2
        estaba libre a las 3 (9 de 9, aun con la regla escrita en el rol: no
        hacía la segunda consulta). Aquí se hace siempre.

        Va DESPUÉS de la suya a propósito: el CRM deja reservable solo lo de la
        última consulta, y la de todos incluye también las horas del pedido.
        Si falla, se sigue con lo suyo: es un extra, no tumba la respuesta.
        """
        if len(self.profesionales) < 2 or not query or query.get("date") != fecha:
            return []
        if query.get("status") not in ("available", "full"):
            return []  # cerrado, pasado o sin agenda: nadie atiende ese día
        try:
            todos = await self._ctx.crm.consultar_huecos(
                self._crm_conv_id,
                date=fecha,
                limit=MAX_OFFERED,
                per_day=OFFER_PER_DAY,
                days=OFFER_DAYS,
            )
        except (AgendaUnavailable, CrmError) as exc:
            logger.warning("tools: no pude ver quién más está libre el %s: %s", fecha, exc)
            return []
        otra = todos.get("query")
        if not isinstance(otra, dict) or otra.get("date") != fecha:
            return []
        horas_suyas = {_parse_utc(str(s.get("startUtc") or "")) for s in suyos}
        return [
            s
            for s in todos["slots"]
            if _parse_utc(str(s.get("startUtc") or "")) not in horas_suyas
            and isinstance(s.get("agenda"), dict)
            and s["agenda"].get("id") != profesional["id"]
        ]

    async def _huecos_del_dia(
        self,
        fecha: str,
        raw: list[dict[str, Any]],
        query: dict[str, Any] | None,
        profesional: dict[str, str] | None = None,
        con_otro: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Un día concreto: todas sus horas, o por qué no hay ninguna.

        Un CRM que no conoce `date` la ignora y devuelve el reparto de
        siempre; eso se nota porque no regresa `query.date`. Entonces el día
        NO se consultó, y decirle al lead "ese día no hay" sería mentirle.
        """
        if not query or query.get("date") != fecha:
            return await self._dia_no_consultado(fecha, raw)
        status = query.get("status")
        slots = _slots_from_payload(self._conv.id, raw, limit=MAX_OFFERED_DIA)
        de_otros = _slots_from_payload(self._conv.id, con_otro or [], limit=MAX_OFFERED_DIA)
        extra: dict[str, Any] = {}
        if profesional and de_otros:
            extra = _con_otro_para_llm(profesional["name"], de_otros, con_otro or [])
        if profesional and not slots and de_otros:
            # Él ya no tiene nada ese día, pero el día no está lleno.
            await self._ctx.store.replace_offered_slots(self._conv.id, de_otros)
            self.proposed = True
            return {
                "ok": True,
                "fecha": fecha,
                "horas_libres": [],
                "slots": [],
                **extra,
                "instrucciones": (
                    f"{profesional['name']} ya no tiene horas libres el {fecha}, pero "
                    "otros sí. Díselo y ofrécele la hora que pidió con quien puede."
                ),
            }
        if status == "available" and slots:
            horas = [s.label.rsplit(",", 1)[-1].strip() for s in slots]
            await self._ctx.store.replace_offered_slots(self._conv.id, slots + de_otros)
            self.proposed = True
            para_llm = _slots_for_llm(slots, raw)
            return {
                "ok": True,
                "fecha": fecha,
                # La lista corta de horas va aparte a propósito: en la
                # autoprueba, con las 11:00 dentro de `slots`, el modelo
                # contestó "a las 11 no tengo espacio". Leer "11:00" en una
                # lista de horas no se presta a esa confusión.
                "horas_libres": horas,
                "slots": para_llm,
                **_nota_de_libres(para_llm),
                **extra,
                "instrucciones": (
                    f"horas libres del {fecha} (hora del negocio): "
                    f"{', '.join(horas)}. Si la hora que pidió ESTÁ en esa "
                    "lista, SÍ está libre: ofrécesela. Si no está, dilo y "
                    "ofrécele las más cercanas de esa lista, con su etiqueta tal "
                    "cual. Máximo 3, salvo que pida TODOS los horarios: entonces "
                    "dale todas las horas de esa lista, con quién está libre. Para "
                    "reservar usa el start_utc del slot "
                    "(viene en UTC, no se lo digas al lead)."
                ),
            }
        # Sin horas ese día. La oferta anterior se conserva (igual que en el
        # CRM): lo que ya se le ofreció sigue siendo reservable.
        motivo = {
            "closed": f"el {fecha} el negocio no abre",
            "full": f"el {fecha} ya no quedan horarios libres",
            "past": f"el {fecha} ya pasó; confirma qué día quiso decir",
            "beyond_horizon": (
                f"todavía no se abre agenda para el {fecha} (se agenda hasta el "
                f"{query.get('horizonEnd')}). Dilo así — no es que esté lleno — y "
                "ofrécele lo más lejano que sí haya o que te escriba más cerca de la fecha"
            ),
        }.get(str(status), f"el {fecha} no tiene horarios libres")
        return {
            "ok": False,
            "error": "dia_sin_horarios",
            "fecha": fecha,
            "estado": status,
            "detalle": (
                f"{motivo}. Díselo derecho y ofrécele otro día — NUNCA acomodes "
                "su petición en otro día como si fuera lo mismo."
            ),
        }

    async def _dia_no_consultado(
        self, fecha: str, raw: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """El CRM ignoró `fecha` (un raíz de antes de la consulta por día).

        Contestó con el reparto de siempre —unas horas de unos cuantos días—
        y lo registró como la oferta de esta conversación. En el e2e contra
        raíz, con solo las mañanas a la vista, el agente le dijo al lead
        «mañana solo tengo por la mañana»: eso no lo sabe nadie. Se le da lo
        que SÍ ve, dicho como lo que es (una parte), y el espejo queda igual
        que la oferta que el CRM acaba de registrar.
        """
        tz = self._tz
        del_dia: list[OfferedSlot] = []
        otros: list[OfferedSlot] = []
        for crudo in raw[:MAX_OFFERED]:
            convertido = _slots_from_payload(self._conv.id, [crudo])
            if not convertido:
                continue
            slot = convertido[0]
            dia = str(crudo.get("dayIso") or "") or slot.start_utc.astimezone(tz).strftime("%Y-%m-%d")
            (del_dia if dia == fecha else otros).append(slot)
        slots = del_dia + otros
        if not slots:
            return {
                "ok": False,
                "error": "consulta_por_dia_no_disponible",
                "fecha": fecha,
                "detalle": (
                    f"No pude revisar el {fecha} y ahora no veo horarios. NO digas "
                    "que ese día no hay agenda ni que está lleno: no lo sabes. "
                    "Ofrécele que el equipo le confirme el horario (handoff)."
                ),
            }
        await self._ctx.store.replace_offered_slots(self._conv.id, slots)
        self.proposed = True
        if del_dia:
            horas = [s.label.rsplit(",", 1)[-1].strip() for s in del_dia]
            visto = (
                f"Del {fecha} veo {', '.join(horas)}, pero son solo ALGUNAS horas: "
                "puede haber más libres ese día que no veo. "
            )
        else:
            horas = []
            visto = (
                f"Del {fecha} no veo ninguna hora en esta lista, y eso NO quiere "
                "decir que no haya. "
            )
        return {
            "ok": True,
            "fecha": fecha,
            "consulta_por_dia": "no_disponible",
            "horas_que_veo_de_ese_dia": horas,
            "slots": _slots_for_llm(slots),
            "instrucciones": (
                f"No pude revisar el {fecha} completo: solo veo unas horas "
                "sueltas de unos cuantos días, NO toda la agenda. "
                + visto
                + "Dile qué horarios SÍ ves (máximo 3, con su etiqueta tal cual; "
                "primero los de ese día) y pregúntale si le acomoda alguno. Si "
                "pidió una hora o una franja que no está en la lista (la tarde, "
                "por ejemplo), NO des a entender que ese día no la hay —ni «solo "
                "hay en la mañana», ni «¿prefieres otro día para la tarde?»—: "
                "ofrécele que el equipo le confirme esa hora (handoff) o revisar "
                "otro día. NUNCA digas que ese día solo hay mañana o tarde, que a "
                "cierta hora no hay, ni que está lleno: no lo sabes."
            ),
        }

    async def _resolve_offered(
        self, args: dict[str, Any], accion: str
    ) -> tuple[OfferedSlot | None, dict[str, Any] | None]:
        """Slot elegido, o el error listo para devolverle al LLM.

        Validación server-side por epoch exacto: solo lo ofrecido es reservable.
        """
        wanted = _parse_utc(str(args.get("start_utc") or ""))
        offered = await self._ctx.store.get_offered_slots(self._conv.id)
        if not offered and accion == "book_session":
            offered = self._oferta_del_turno
        if wanted is None:
            return None, {
                "ok": False,
                "error": "start_utc_invalido",
                "slots_ofrecidos": _slots_for_llm(offered),
            }
        chosen = next(
            (
                s
                for s in offered
                if int(s.start_utc.timestamp()) == int(wanted.timestamp())
            ),
            None,
        )
        chosen = self._el_de_la_hora(args, wanted, chosen, offered)
        if chosen is None:
            logger.info(
                "tools: %s rechazado — %s no está entre los ofrecidos",
                accion,
                args.get("start_utc"),
            )
            return None, {
                "ok": False,
                "error": "slot_no_ofrecido",
                "detalle": "solo puedes agendar un horario que ya ofreciste",
                "slots_ofrecidos": _slots_for_llm(offered),
            }
        if error := self._no_es_la_hora(chosen, offered, accion):
            return None, error
        # Deja rastro de sobre qué frase del lead se tomó la decisión: cuando
        # una cita sale mal, esto dice si hubo confirmación o se asumió.
        logger.info(
            "tools: %s a %s (el lead confirmó con: %r)",
            accion,
            chosen.label,
            str(args.get("dia_confirmado") or "")[:120],
        )
        return chosen, None

    def _el_de_la_hora(
        self,
        args: dict[str, Any],
        wanted: datetime,
        chosen: OfferedSlot | None,
        offered: list[OfferedSlot],
    ) -> OfferedSlot | None:
        """Barbería — si `hora` y start_utc no cuadran, manda la hora.

        Dic 2026: el modelo escribía «lunes a las 11» y en la misma llamada
        mandaba el start_utc de las 11:30. La hora local la acierta; la UTC no.
        """
        dichas = _horas_nombradas(str(args.get("hora") or ""))
        if len(dichas) != 1:
            return chosen

        def cuadra(s: OfferedSlot) -> bool:
            local = s.start_utc.astimezone(self._tz)
            return local.hour * 60 + local.minute in dichas[0]

        if chosen is not None and cuadra(chosen):
            return chosen
        dia = wanted.astimezone(self._tz).date()
        buenos = [s for s in offered if s.start_utc.astimezone(self._tz).date() == dia and cuadra(s)]
        if len(buenos) != 1:
            return chosen
        logger.info("tools: start_utc no cuadraba con la hora %r — va %s", args.get("hora"), buenos[0].label)
        return buenos[0]

    def _no_es_la_hora(
        self, chosen: OfferedSlot, offered: list[OfferedSlot], accion: str
    ) -> dict[str, Any] | None:
        """Barbería — el error si esa hora no la nombró ninguno de los dos.

        En la prueba de dic 2026 Nea preguntó «¿te aparto a las 11:00?», el lead
        dijo que sí y el modelo mandó el start_utc de las 11:30 (2 de 21): era
        un horario ofrecido, y se guardaba.
        """

        def minuto(s: OfferedSlot) -> int:
            local = s.start_utc.astimezone(self._tz)
            return local.hour * 60 + local.minute

        ofrecidas = {minuto(s) for s in offered}
        nea = self._ultimo_de_nea or ""
        # Una hora suelta puede ser otra cosa («salgo a las 2», «cerramos a las
        # 8»): solo cuenta si se ofreció. Las de la pregunta cuentan siempre.
        dichas = [
            h
            for texto in (self._dijo or self._respuesta, nea)
            for h in _horas_nombradas(texto)
            if h & ofrecidas
        ]
        if "¿" in nea:
            dichas += _horas_nombradas(nea.rpartition("¿")[2])
        if not dichas or any(minuto(chosen) in h for h in dichas):
            return None
        buenas = [s for s in offered if any(minuto(s) in h for h in dichas)]
        logger.warning("tools: %s a %s no es la hora que se habló — no se guarda", accion, chosen.label)
        return {
            "ok": False,
            "error": "no_es_la_hora_que_acepto",
            "detalle": (
                f"NO se guardó nada: {chosen.label} no es la hora que hablaron. Vuelve a "
                "llamar con el start_utc de la hora correcta. Si no viene en `slots`, "
                "pregúntale al lead antes de cambiarle la hora"
            ),
            "slots": _slots_for_llm(buenas),
        }

    def _con_quien(
        self, args: dict[str, Any], chosen: OfferedSlot, accion: str = "book_session"
    ) -> tuple[dict[str, str] | None, dict[str, Any] | None]:
        """Con quién queda la cita, o el error listo para devolverle al LLM.

        Con varios profesionales es obligatorio decirlo: sin él, el CRM la
        apartaría con el de la etiqueta aunque el lead hubiera elegido a otro.
        """
        if len(self.profesionales) < 2 or not getattr(
            self._ctx.crm, "supports_booking_agenda", False
        ):
            return None, None
        profesional = resolver_profesional(args.get("profesional"), self.profesionales)
        if profesional is None and not args.get("profesional"):
            profesional = (
                self._reparte(chosen) if accion == "book_session" else self._con_quien_la_tiene(args)
            )
        if profesional is not None:
            repetido = next(
                (
                    a
                    for a in self._apartadas
                    if a["profesional"] == profesional["id"] and a["inicio"] == chosen.start_utc
                ),
                None,
            )
            if accion == "book_session" and repetido:
                return None, {
                    "ok": False,
                    "error": "ya_ocupado_por_la_otra",
                    "detalle": (
                        f"la cita NO se guardó: {profesional['name']} ya quedó a esa hora con "
                        "otra de estas personas. Vuelve a llamar con alguien más"
                        f"{self._quien_queda(chosen.start_utc)}"
                    ),
                }
            # Si son varias personas, lo que aceptó no es un solo profesional:
            # «tres a las 11 y el cuarto a las 11:30 con Demo 3» no es «todos
            # con Demo 3» (faltó la cita del propio cliente, dic 2026).
            aceptado = (
                None
                if self._apartadas or self._son_varias()
                else _con_quien_acepto(self._ultimo_de_nea, self._respuesta, self.profesionales)
            )
            if aceptado is not None and aceptado["id"] != profesional["id"]:
                logger.warning(
                    "tools: el lead aceptó con %s y el modelo iba a apartar con %s — no se guarda",
                    aceptado["name"], profesional["name"],
                )
                return None, {
                    "ok": False,
                    "error": "no_es_con_quien_acepto",
                    "detalle": (
                        f"la cita NO se guardó: le preguntaste si con {aceptado['name']} "
                        f"y aceptó eso, no con {profesional['name']}. Vuelve a llamar con "
                        f"`profesional`={aceptado['name']}. Solo si el lead pidió "
                        "cambiar de persona, pregúntale antes con quién la quiere"
                    ),
                }
            return profesional, None
        return None, {
            "ok": False,
            "error": "falta_profesional",
            "detalle": (
                "la cita NO se guardó: vuelve a llamar con `profesional` = con "
                "quién aceptó el lead. Si le da igual, el de la etiqueta "
                f"({chosen.label}). Si no sabes con quién, pregúntale"
                f"{self._quien_queda(chosen.start_utc) if self._apartadas else ''}"
            ),
            "profesionales": [
                {"id": p["id"], "nombre": p["name"]} for p in self.profesionales
            ],
        }

    def _son_varias(self) -> bool:
        return (
            self._pidio > 1
            or pide_para_varias(self._dijo)
            or citas_que_acepto(self._ultimo_de_nea, self._respuesta) > 1
        )

    def _con_quien_la_tiene(self, args: dict[str, Any]) -> dict[str, str] | None:
        """Barbería — al mover sin decir con quién: a quien nombró, o con quien ya está.

        Dic 2026: «la de mi hijo pásala a las 12» y el modelo llamó 9 veces sin
        `profesional`, hasta pasarla al equipo. Si está ocupado, el CRM lo dice.
        """
        nombrados = _nombrados(self._respuesta or "", self.profesionales)
        if nombrados:
            return nombrados[0] if len(nombrados) == 1 else None
        if aceptado := _con_quien_acepto(self._ultimo_de_nea, self._respuesta, self.profesionales):
            return aceptado
        citas = self.citas or []
        if len(citas) > 1:
            quien = _clave_persona(_otra_persona(self._para_quien(args)))
            citas = [c for c in citas if _clave_persona(c.get("para_quien")) == quien]
        if len(citas) != 1:
            return None
        return next(
            (p for p in self.profesionales if citas[0]["label"].endswith(f" con {p['name']}")), None
        )

    def _reparte(self, chosen: OfferedSlot) -> dict[str, str] | None:
        """Barbería — son varios y el modelo no dijo con quién va este: uno sin usar.

        Dic 2026: aceptaron «tres a las 11 y uno a las 11:30», el modelo llamó
        40 veces sin `profesional` y nadie quedó apartado. Primero los que Nea
        le nombró al lead, luego el de la etiqueta. Si está ocupado, el CRM lo
        dice; y la confirmación siempre lleva con quién quedó de verdad.
        """
        if not (self._apartadas or self._son_varias()):
            return None
        usados = {a["profesional"] for a in self._apartadas if a["inicio"] == chosen.start_utc}
        orden = [
            *_nombrados(self._ultimo_de_nea or "", self.profesionales),
            *(p for p in self.profesionales if chosen.label.endswith(f" con {p['name']}")),
            *self.profesionales,
        ]
        return next((p for p in orden if p["id"] not in usados), None)

    def _para_quien(self, args: dict[str, Any]) -> dict[str, str]:
        """`para_quien` si lo mandó el modelo y el CRM lo entiende."""
        valor = args.get("para_quien")
        if not isinstance(valor, str) or not valor.strip():
            return {}
        if not getattr(self._ctx.crm, "supports_booking_agenda", False):
            return {}
        return {"para_quien": " ".join(valor.split())[:60]}

    def _ya_tiene_cita(self, citas: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "ok": False,
            "error": "ya_tiene_cita",
            "citas": citas_para_llm(citas),
            "detalle": (
                "NO se apartó otra. Si el lead solo está confirmando, dile que "
                "su cita sigue en pie, con su label tal cual. Si quiere "
                "cambiarla, usa reschedule_session. SOLO si pidió con claridad "
                "una cita ADICIONAL para otra persona, vuelve a llamar con "
                "`para_quien`"
                + (
                    f" (si la que falta es la del propio cliente, `para_quien`=«{EL_CLIENTE}»)"
                    if all(c.get("para_quien") for c in citas)
                    else ""
                )
                + ". Si quiere dos para la misma persona, handoff"
            ),
        }

    async def _conflicto_de_cita(self, exc: CrmConflict) -> dict[str, Any] | None:
        """El 409 que protege las citas del lead; None si es otro."""
        self.falta_elegir = exc.code == "which_booking"
        if exc.code in ("already_booked", "which_booking"):
            citas = citas_del_crm(exc.payload.get("bookings"))
            # El contexto de este turno puede ser de antes de la cita (una
            # reserva que entró pero cuya respuesta se perdió).
            if not self.citas:
                self.citas = citas or self.citas
            if exc.code == "already_booked":
                return self._ya_tiene_cita(citas)
            return {
                "ok": False,
                "error": "cual_cita",
                "citas": citas_para_llm(citas),
                "detalle": (
                    "NO se cambió ninguna: vuelve a llamar con `para_quien` = de "
                    "quién es la cita, como dice `citas` ('cliente' si es la "
                    "suya). Si no sabes cuál, pregúntale"
                ),
            }
        if exc.code == "booking_changed":
            self.citas = citas_del_crm(exc.payload.get("bookings"))
            return {
                "ok": False,
                "error": "la_cita_cambio",
                "citas": citas_para_llm(self.citas),
                "detalle": (
                    "NO se canceló nada: la cita cambió de hora o ya empezó. "
                    "Dile cómo quedó según `citas` y pregúntale qué quiere "
                    "hacer. Si ya empezó, handoff"
                ),
            }
        if exc.code == "offer_not_seen":
            return {
                "ok": False,
                "error": "falta_que_la_acepte",
                "citas": citas_para_llm(self.citas or []),
                "detalle": (
                    "NO se apartó nada: el lead ya tiene cita y todavía no ha "
                    "visto este horario. Si `citas` ya trae la que pide, dile "
                    "que sigue en pie y no apartes otra. Si de verdad es otra, "
                    "nómbrale el día y la hora, pregúntale si la apartas y "
                    "espera su SIGUIENTE mensaje para reservar"
                ),
            }
        return None

    @staticmethod
    def _detalle_ocupado(profesional: dict[str, str] | None) -> str:
        if profesional is None:
            return "ese horario se acaba de ocupar; discúlpate breve y ofrece estas alternativas"
        return (
            f"{profesional['name']} no está libre a esa hora y NO se guardó nada; "
            "díselo breve y ofrece estas alternativas, que son con esa misma "
            "persona. Si no hay ninguna, vuelve a llamar propose_slots"
        )

    def _sin_agenda(self) -> dict[str, Any]:
        """Este CRM no tiene agenda: dejar de prometer citas, no reintentar.

        No es para siempre. La bandera AGENDA se enciende y se apaga en el CRM
        sin avisarle a Nea: se apaga en este turno y en la sonda, que vuelve a
        preguntar cuando vence su TTL (app/agenda.py). Antes se quedaba
        apagada hasta reiniciar el proceso. Solo llega aquí el 404 VACÍO de la
        bandera; el que trae el sobre de error del CRM es un fallo normal de
        la petición (ver `_agenda_apagada` en app/crm.py).
        """
        self._ctx.agenda_enabled = False
        sonda = getattr(self._ctx, "agenda_sonda", None)
        if sonda is not None:
            sonda.marcar_apagada()
        logger.info(
            "tools: el CRM no expone agenda — agendamiento desactivado hasta la próxima sonda"
        )
        return {
            "ok": False,
            "error": "sin_agenda",
            "detalle": (
                "este negocio no agenda por aquí; no ofrezcas horarios ni "
                "prometas cita — resuelve lo que puedas y haz handoff"
            ),
        }

    async def _resync_offer(
        self, exc: SlotNotOffered, accion: str
    ) -> dict[str, Any]:
        """El CRM no reconoce ese horario: su lista manda, la nuestra se tira.

        Pasa cuando el espejo local quedó viejo — por ejemplo si el CRM
        reemplazó la oferta por su cuenta. Antes esto caía en el `except
        CrmError` genérico y el agente solo decía "no pude"; ahora vuelve a
        ofrecer lo que el CRM sí tiene registrado.
        """
        fresh = _slots_from_payload(self._conv.id, exc.slots)
        await self._ctx.store.replace_offered_slots(self._conv.id, fresh)
        logger.info(
            "tools: %s rechazado por el CRM (no ofrecido) — oferta resincronizada a %d",
            accion,
            len(fresh),
        )
        if not fresh:
            return {
                "ok": False,
                "error": "slot_no_ofrecido",
                "detalle": (
                    "el CRM no tiene horarios ofrecidos en esta conversación; "
                    "vuelve a llamar propose_slots antes de agendar"
                ),
            }
        return {
            "ok": False,
            "error": "slot_no_ofrecido",
            "detalle": (
                "ese horario ya no está ofrecido; ofrécele estos, que son los "
                "que el negocio tiene reservados para esta conversación"
            ),
            "slots": _slots_for_llm(fresh),
        }

    async def _book_session(self, args: dict[str, Any]) -> dict[str, Any]:
        para_quien = self._para_quien(args)
        if self._apartadas and _otra_persona(para_quien) is None:
            # Sin decir para quién, el CRM la toma por repetida en cuanto hay
            # otra. Si la del cliente ya está, esta es de alguien más y hay que
            # decir de quién; si no, es la del cliente.
            if any(not c.get("para_quien") for c in [*self._apartadas, *(self.citas or [])]):
                return {
                    "ok": False,
                    "error": "falta_para_quien",
                    "detalle": (
                        "la cita NO se guardó: la del propio cliente ya quedó y no dijiste para "
                        "quién es esta. Si pidió otra para alguien más, vuelve a llamar igual "
                        "pero con `para_quien` (p. ej. «hijo», «papá», «hermano») y con OTRO "
                        "`profesional` si es a la misma hora. Si solo pidió una, ya terminaste"
                    ),
                }
            para_quien = self._para_quien({"para_quien": EL_CLIENTE})
        if (otra := _otra_persona(para_quien)) and self.faltan_por_apartar:
            # «Mis dos hermanos» llegan los dos como «hermano», y el CRM aparta
            # una por persona: el segundo es «hermano 2».
            # «hermano 1» y «hermano 2» ya vienen distintos: esos no se tocan.
            ya = [a["para_quien"] for a in self._apartadas]
            if any(_clave_persona(p, numero=True) == _clave_persona(otra, numero=True) for p in ya):
                iguales = sum(_clave_persona(p) == _clave_persona(otra) for p in ya)
                para_quien = self._para_quien({"para_quien": f"{otra} {iguales + 1}"})
        if self.citas and not para_quien:
            # El CRM respondería lo mismo; así el modelo no vuelve a ofrecer
            # horarios a quien solo está confirmando.
            return self._ya_tiene_cita(self.citas)
        sin_ver = (
            self.proposed and not self._apartadas and len(self.profesionales) > 1 and bool(self._dijo)
        )
        if sin_ver and not self._son_varias() and not _horas_nombradas(self._ultimo_de_nea):
            # Los horarios se acaban de consultar y Nea no le había dicho
            # ninguno: apartaba desde el primer mensaje, sin preguntar.
            return {
                "ok": False,
                "error": "confirma_antes",
                "detalle": (
                    "NO se apartó nada todavía: el lead no ha visto que hay lugar. Dile día "
                    "completo, hora y con quién, y pregúntale si se la apartas. Cuando acepte, "
                    "apártala"
                ),
            }
        if sin_ver and self._son_varias() and "apart" not in _sin_acentos(self._ultimo_de_nea or ""):
            # Igual, y además el CRM solo dejaría apartar la primera. Se le
            # preguntan todas juntas.
            return {
                "ok": False,
                "error": "confirma_todas_antes",
                "detalle": (
                    "NO se apartó nada todavía: pidió cita para varias personas. En UN solo "
                    "mensaje dile quién va con quién y a qué hora, y pregúntale si apartas "
                    "todas («¿Te aparto las dos citas?»). Cuando acepte, apártalas"
                ),
            }
        chosen, error = await self._resolve_offered(args, "book_session")
        if error is not None or chosen is None:
            return error or {"ok": False, "error": "slot_no_ofrecido"}
        profesional, error = self._con_quien(args, chosen, "book_session")
        if error is not None:
            return error
        agenda = {"agenda_id": profesional["id"]} if profesional else {}
        try:
            consent = args.get("recordatorios_aceptados") is True
            if getattr(self._ctx.crm, "supports_agenda_v2", False):
                result = await self._ctx.crm.create_booking(
                    self._crm_conv_id, _iso_z(chosen.start_utc), reminder_consent=consent
                )
            else:
                result = await self._ctx.crm.create_booking(
                    self._crm_conv_id, _iso_z(chosen.start_utc), **agenda, **para_quien
                )
        except SlotTaken as exc:
            # El slot se ocupó entre oferta y elección: alternativas frescas.
            fresh = _slots_from_payload(self._conv.id, exc.slots)
            await self._ctx.store.replace_offered_slots(self._conv.id, fresh)
            return {
                "ok": False,
                "error": "slot_taken",
                "detalle": self._detalle_ocupado(profesional),
                "slots": _slots_for_llm(fresh),
            }
        except SlotNotOffered as exc:
            return await self._resync_offer(exc, "book_session")
        except AgendaUnavailable:
            return self._sin_agenda()
        except CrmConflict as exc:
            conflicto = await self._conflicto_de_cita(exc)
            if conflicto is None:
                raise
            return conflicto
        if len(self.profesionales) > 1:
            self._oferta_del_turno = (
                await self._ctx.store.get_offered_slots(self._conv.id) or self._oferta_del_turno
            )
        await self._ctx.store.clear_offered_slots(self._conv.id)
        self.booked = True
        meeting_url, link_pending = _meeting(result)
        label = _etiqueta_real(chosen.label, result.get("label"), self.profesionales)
        if self.booking_confirmation is None:
            self.booking_confirmation = {
                "label": label or result.get("label"),
                "meeting_url": meeting_url,
                "link_pending": link_pending,
                "reminder_consent": bool(result.get("reminderConsent", False)),
            }
        else:
            self.otras_confirmadas.append(
                {"label": label or result.get("label"), "para_quien": _otra_persona(para_quien)}
            )
        if profesional:
            self._apartadas.append(
                {
                    "profesional": profesional["id"],
                    "inicio": chosen.start_utc,
                    "label": label or result.get("label"),
                    "para_quien": _otra_persona(para_quien),
                }
            )
        try:
            await self._ctx.crm.put_ficha(
                self._crm_conv_id, {"calificado": True, "resultado": "agendo"}
            )
        except CrmError as exc:  # best-effort: la cita ya existe
            logger.warning("tools: no pude actualizar ficha tras booking: %s", exc)
        return {
            "ok": True,
            # La etiqueta del slot ofrecido trae el día en palabras; la del
            # CRM es la corta. Se repite ESTA para que el lead lea el día.
            "label": label or result.get("label"),
            "meeting_url": meeting_url,
            "enlace_pendiente": link_pending,
            "recordatorios_activados": bool(result.get("reminderConsent", False)),
            **self._falta_la_otra(),
            "instrucciones": (
                "confirma el día COMPLETO y la hora tal cual dice label, "
                "comparte meeting_url si viene y menciona lo que el negocio "
                "pida para llegar preparado. Si enlace_pendiente es true, la "
                "cita SÍ quedó: di que el enlace le llega por aquí en un "
                "momento, no prometas uno que no tienes"
            ),
        }

    def _falta_la_otra(self) -> dict[str, str]:
        if not self._apartadas:
            return {}
        return {
            "si_pidio_para_otra_persona": (
                "si en la conversación pidió cita para VARIAS personas y aceptó, aparta "
                "AHORA la que falta: llama otra vez book_session, con `para_quien` (basta "
                "«hijo»: no esperes su nombre) y, si es a la misma hora, con OTRO "
                f"`profesional`{self._quien_queda(self._apartadas[-1]['inicio'])}. Si faltan "
                "varias, llámala una vez por persona en esta misma respuesta. No vuelvas a "
                "consultar horarios. Si solo pidió una, ya terminaste"
            )
        }

    def _quien_queda(self, inicio: datetime) -> str:
        """A quién no se le ha dado nadie a esa hora en este turno."""
        usados = {a["profesional"] for a in self._apartadas if a["inicio"] == inicio}
        quedan = [p["name"] for p in self.profesionales if p["id"] not in usados]
        if not quedan:
            return " (a esa hora ya no queda nadie: usa el start_utc de la hora siguiente que le ofreciste)"
        return f" (a esa hora ya no uses a los que apartaste; quedan: {', '.join(quedan)})"

    @property
    def faltan_por_apartar(self) -> int:
        """Aceptó «las tres» y solo quedaron dos: cuántas faltan."""
        if not self._apartadas:
            return 0
        quiere = citas_que_acepto(self._ultimo_de_nea, self._respuesta) or self._pidio
        return max(0, quiere - len(self._apartadas) - self._citas_antes)

    def pide_las_que_faltan(self) -> str:
        """Para el modelo: aceptó cuatro y apartó tres. Quiénes ya, y que siga."""
        ya = "; ".join(f"{a['para_quien'] or 'el cliente'}: {a['label']}" for a in self._apartadas)
        return (
            f"[SISTEMA] El lead aceptó más citas de las que apartaste. Ya quedaron: {ya}. "
            f"Faltan {self.faltan_por_apartar}. Apártalas AHORA con book_session, una por "
            "persona, con el horario y el profesional que ya le propusiste a cada quien (la del "
            f"propio cliente con `para_quien`=«{EL_CLIENTE}»). Si de verdad no sabes cuál falta, "
            "no inventes: contesta y se le preguntará."
        )

    def aviso_si_insiste(self) -> str | None:
        """Ya se le confirmaron tres y contesta «sí, las cuatro»: falta una."""
        if (
            self.booked
            or not self.citas
            or not _YA_QUEDO.search(_sin_acentos(self._ultimo_de_nea or ""))
            or not _LAS_N.search(_sin_acentos(self._respuesta or ""))
        ):
            return None
        faltan = self._pidio - len(self.citas)
        return _aviso_de_faltantes(faltan) if faltan > 0 else None

    def finalize_reply(self, text: str) -> str:
        """Booking confirmation is authoritative, not left to model wording.

        El enlace se nombra neutro: la reunión la entrega un conector (Zoom,
        Google Meet o la sala fija del negocio) y ninguno de los dos CRM dice
        cuál — `/api/bot/bookings` manda `meetingLink` a secas y
        `/api/brains/agenda/book` tampoco trae el proveedor del enlace (los
        `deliveryStates` del contrato v2 son la sincronización con calendario
        y Zoom, no de dónde es el enlace). Decir "Zoom" a quien le llegó un
        Meet es justo la clase de dato inventado que el agente no dice.
        """
        texto = self._confirmacion_fija(text)
        cancelacion = self.texto_cancelacion()
        if cancelacion is None:
            return texto
        if self.booking_confirmation or self.reschedule_confirmation:
            return f"{cancelacion}\n\n{texto}"
        return cancelacion

    def texto_cancelacion(self) -> str | None:
        """Barbería — lo que sale si en este turno se canceló o hay que confirmarlo.

        Si el turno pasa con una persona, no se pregunta: nadie de este lado
        leería el «sí».
        """
        partes = []
        if self.cancelada:
            partes.append(texto_cancelada(self.cancelada))
        if self.por_cancelar and self.handoff_reason is None:
            partes.append(texto_pregunta(self.por_cancelar))
        elif self.cancelada and not self.booked and self.handoff_reason is None:
            partes.append("Si quieres apartar otra, dime qué día te acomoda. 💈")
        return "\n\n".join(partes) or None

    def _confirmacion_fija(self, text: str) -> str:
        movida = self.reschedule_confirmation
        data = self.booking_confirmation
        if movida and not data:
            # Barbería — al mover, igual que al apartar: la hora es la de la
            # agenda. «La cita» y no «tu cita»: puede ser la de su hijo.
            partes = [f"Listo, la cita quedó cambiada para {movida['label']}. 🙌"]
            if movida["meeting_url"]:
                partes.append(f"Enlace de la reunión: {movida['meeting_url']}")
            return "\n\n".join(partes)
        if not data:
            return text
        label = data.get("label") or "el horario acordado"
        parts = [f"Listo, tu cita quedó confirmada para {label}. 🎉"]
        for otra in self.otras_confirmadas:
            cual = f"de {otra['para_quien']}" if otra["para_quien"] else "otra"
            parts.append(f"Y la {cual} quedó confirmada para {otra['label']}. 🎉")
        if faltan := self.faltan_por_apartar:
            parts.append(_aviso_de_faltantes(faltan))
        if data.get("meeting_url"):
            parts.append(f"Enlace de la reunión: {data['meeting_url']}")
        elif data.get("link_pending"):
            parts.append("El enlace de la videollamada te llegará por aquí en un momento.")
        if data.get("reminder_consent"):
            parts.append("También quedaron activados los recordatorios que autorizaste.")
        if movida:
            parts.append(f"Y la otra cita quedó cambiada para {movida['label']}. 🙌")
        return "\n\n".join(parts)

    async def _reschedule_session(self, args: dict[str, Any]) -> dict[str, Any]:
        self.falta_elegir = False
        chosen, error = await self._resolve_offered(args, "reschedule_session")
        if error is not None or chosen is None:
            return error or {"ok": False, "error": "slot_no_ofrecido"}
        profesional, error = self._con_quien(args, chosen, "reschedule_session")
        if error is not None:
            return error
        agenda = {"agenda_id": profesional["id"]} if profesional else {}
        try:
            if getattr(self._ctx.crm, "supports_agenda_v2", False):
                if not args.get("selection_token"):
                    return {"ok": False, "error": "selection_required", "detalle": "consulta list_bookings y pide elegir la cita antes de mover"}
                result = await self._ctx.crm.reschedule_booking(self._crm_conv_id, _iso_z(chosen.start_utc), selection_token=str(args["selection_token"]))
            else:
                result = await self._ctx.crm.reschedule_booking(
                    self._crm_conv_id,
                    _iso_z(chosen.start_utc),
                    **agenda,
                    **self._para_quien(args),
                )
        except SlotTaken as exc:
            fresh = _slots_from_payload(self._conv.id, exc.slots)
            await self._ctx.store.replace_offered_slots(self._conv.id, fresh)
            return {
                "ok": False,
                "error": "slot_taken",
                "detalle": self._detalle_ocupado(profesional),
                "slots": _slots_for_llm(fresh),
            }
        except SlotNotOffered as exc:
            return await self._resync_offer(exc, "reschedule_session")
        except AgendaUnavailable:
            return self._sin_agenda()
        except CrmConflict as exc:
            if exc.code == "no_booking":
                return {
                    "ok": False,
                    "error": "sin_cita",
                    "detalle": "el lead no tiene cita por delante; usa book_session",
                }
            conflicto = await self._conflicto_de_cita(exc)
            if conflicto is None:
                raise
            return conflicto
        await self._ctx.store.clear_offered_slots(self._conv.id)
        self.booked = True
        label = (
            _etiqueta_real(chosen.label, result.get("label"), self.profesionales)
            or result.get("label")
        )
        meeting_url, link_pending = _meeting(result)
        self.reschedule_confirmation = {"label": label, "meeting_url": meeting_url}
        return {
            "ok": True,
            "label": label,
            "meeting_url": meeting_url,
            "enlace_pendiente": link_pending,
            "instrucciones": (
                "confirma que quedó movida, con el día COMPLETO y la hora tal "
                "cual dice label; el link de la videollamada sigue siendo el "
                "mismo salvo que aquí venga otro"
            ),
        }

    async def _cancel_booking(self, args: dict[str, Any]) -> dict[str, Any]:
        """Pregunta con los datos del CRM y, si el lead ya dijo que sí, cancela.

        El modelo no decide si hubo confirmación. Llamarla dos veces en el
        mismo turno no cancela: lo último que leyó el lead sigue siendo igual.
        """
        self.falta_elegir = False
        try:
            propuesta = await self._ctx.crm.cancel_own_booking(
                self._crm_conv_id, **self._para_quien(args)
            )
            cruda = propuesta.get("booking") or {}
            leidas = citas_del_crm([cruda])
            if not leidas or not cruda.get("id"):
                raise CrmError("cancelar no dijo cuál cita")
            cita = leidas[0]
            if not self.se_le_pregunto(cita):
                return self._pregunta_si_cancela(cita)
            respuesta = respuesta_del_lead(self._respuesta)
            if respuesta == "otra":
                return self._pregunta_si_cancela(cita)
            if respuesta != "si":
                return {
                    "ok": False,
                    "error": "no_la_acepto",
                    "cita": cita["label"],
                    "detalle": (
                        "NO se canceló nada: la cita sigue en pie y el lead no "
                        "dijo que sí. Contesta lo que preguntó o pidió. Si "
                        "quiere otra hora, usa propose_slots y "
                        "reschedule_session"
                    ),
                }
            hecha = await self._ctx.crm.cancel_own_booking(
                self._crm_conv_id,
                confirmed={"bookingId": str(cruda["id"]), "startUtc": str(cruda["startUtc"])},
            )
        except CrmConflict as exc:
            if exc.code == "no_booking":
                return {
                    "ok": False,
                    "error": "sin_cita",
                    "detalle": (
                        "el lead no tiene citas por venir y en esta llamada no "
                        "se canceló nada. Guíate por el contexto"
                    ),
                }
            conflicto = await self._conflicto_de_cita(exc)
            if conflicto is None:
                raise
            return conflicto
        if hecha.get("cancelled") is not True:
            raise CrmError("cancelar no confirmó que se canceló")
        self.cancelada, self.por_cancelar = cita, None
        self.citas = [
            c
            for c in self.citas or []
            if (c["inicio"], c["para_quien"]) != (cita["inicio"], cita["para_quien"])
        ]
        # Un «sí» de más no debe apartar lo que se ofreció antes.
        await self._ctx.store.clear_offered_slots(self._conv.id)
        return {
            "ok": True,
            "cancelada": cita["label"],
            "instrucciones": "el aviso al lead sale solo. No la vuelvas a llamar por esta cita",
        }

    def se_le_pregunto(self, cita: dict[str, Any]) -> bool:
        """¿Lo último que se le dijo al lead fue si cancela esta cita?"""
        return ya_se_pregunto(self._ultimo_de_nea, cita)

    def _pregunta_si_cancela(self, cita: dict[str, Any]) -> dict[str, Any]:
        if self.por_cancelar is not None and self.por_cancelar != cita:
            return {
                "ok": False,
                "error": "una_a_la_vez",
                "detalle": (
                    f"NO se canceló nada: primero se confirma {self.por_cancelar['label']}; "
                    "la otra, después"
                ),
            }
        self.por_cancelar = cita
        return {
            "ok": False,
            "error": "falta_que_confirme",
            "cita": cita["label"],
            "detalle": (
                "todavía NO está cancelada: la pregunta de confirmación le "
                "llega sola. Espera su SIGUIENTE mensaje; no hagas handoff"
            ),
        }

    async def _route_out(self) -> dict[str, Any]:
        # "dio_diy" es el valor del enum `resultado` en el gateway del CRM
        # (006); el nombre de la herramienta es genérico, el cable no cambia.
        await self._ctx.crm.put_ficha(
            self._crm_conv_id, {"calificado": False, "resultado": "dio_diy"}
        )
        self.routed_out = True
        out: dict[str, Any] = {"ok": True}
        if self._profile.resources:
            out["recursos"] = self._profile.resources
            out["instrucciones"] = "comparte estos recursos al despedirte, puerta abierta"
        return out

    async def _consultar_fuente(self, args: dict[str, Any]) -> dict[str, Any]:
        """vocerocrm-cloud 243 — `POST /api/brains/fuentes/buscar`.

        El resultado va con una indicación corta de qué hacer, porque lo que
        se le pide al modelo depende de la regla del dueño (`ifNotFound`).
        Si la fuente no responde, el modelo NO puede decir que algo no
        existe: no lo consultó.
        """
        fuente = next((f for f in self.fuentes if f["id"] == args.get("fuente")), None)
        if fuente is None:
            return {
                "ok": False,
                "error": "fuente_desconocida",
                "fuentes": [f["id"] for f in self.fuentes],
            }
        consulta = str(args.get("consulta") or "").strip()[:200]
        if not consulta:
            return {"ok": False, "error": "consulta_vacia", "detalle": "manda el nombre de lo que pide el cliente"}
        if self.consultas_fuente >= MAX_CONSULTAS_FUENTE:
            return {
                "ok": False,
                "error": "limite_de_consultas",
                "detalle": "ya buscaste varias veces en este turno: contesta con lo que encontraste o pasa al equipo",
            }
        self.consultas_fuente += 1
        buscar = getattr(self._ctx.crm, "buscar_en_fuente", None)
        try:
            if buscar is None:
                raise CrmError("este CRM no tiene fuentes")
            r = await buscar(self._crm_conv_id, fuente["id"], consulta)
        except CrmError as exc:
            logger.warning("consultar_fuente %s: la fuente no respondió: %s", fuente["id"], exc)
            self.fuente_pide_equipo = "modelo"
            return {
                "ok": False,
                "error": "fuente_no_disponible",
                "detalle": (
                    "la fuente no respondió. NO digas que lo tienen ni que no lo "
                    "tienen: dile al cliente con naturalidad que lo confirmas con "
                    "el equipo y llama handoff."
                ),
            }
        if not isinstance(r, dict):
            r = {}
        encontrados = r.get("found")
        if isinstance(encontrados, list) and encontrados:
            self.fuente_pide_equipo = None
            r["indicacion"] = "contesta con estos datos y nada más; no agregues lo que no viene aquí"
        elif fuente["ifNotFound"] == "handoff":
            self.fuente_pide_equipo = "modelo"
            r["indicacion"] = (
                "no apareció en la fuente. Dile al cliente que no lo encontraste "
                "en el catálogo y que lo confirmas con el equipo, y llama handoff. "
                "NO digas que no lo tienen ni que no existe: lo decide el equipo."
            )
        else:
            r["indicacion"] = (
                "no está en la fuente: dile al cliente que no lo tienen, sin "
                "«probablemente». Si hay `similar`, puedes ofrecerlos como "
                "alternativa, aclarando que no son lo que pidió. Si crees que lo "
                "escribió distinto, puedes buscar una variante una vez más."
            )
        return r

    def _handoff(self, args: dict[str, Any]) -> dict[str, Any]:
        if (
            self._ctx.agenda_enabled
            and len(self.profesionales) > 1
            and self._son_varias()
            and not self.proposed
            and not self._insiste_en_pasarlo
            and not _PIDE_PERSONA.search(_sin_acentos(self._dijo or ""))
        ):
            # Dic 2026: a «somos cuatro» contestaba «mejor te atiende el equipo»
            # sin mirar la agenda (3 de 12). Una vez; si insiste, se pasa.
            self._insiste_en_pasarlo = True
            return {
                "ok": False,
                "error": "los_apartas_tu",
                "detalle": (
                    "NO se pasó al equipo: las citas para varias personas las apartas TÚ. Llama "
                    "propose_slots con la fecha que pidió y reparte: uno por profesional a esa "
                    "hora y los que no quepan a la hora siguiente. Luego pregúntale si las "
                    "apartas así. No le digas que lo va a atender alguien más"
                ),
            }
        self.handoff_reason = str(args.get("reason") or "lead_request")
        return {
            "ok": True,
            "nota": (
                "el pase a humano se ejecutará después de tu mensaje de despedida"
            ),
        }
