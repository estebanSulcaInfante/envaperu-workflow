"""Capture documentary historical weights without creating production facts."""

from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.models.scm_articulos import ScmArticulo
from app.models.scm_auditoria import ScmEvento
from app.models.scm_ot import ScmTrabajoOt
from app.models.scm_production_orders import ScmOrdenOperacionSalida
from app.models.scm_pesaje_historico import ScmPesajeHistoricoDocumental
from app.services.scm_ot_service import (
    _complete_operation,
    _event,
    _reserve_operation,
)
from app.services.scm_service_support import (
    KG_MAX,
    ScmServiceError,
    load_actor,
    reject_unknown_fields,
    required_text,
)


CAPABILITY = "PESAJE_HISTORICO_REGISTRAR"
ENDPOINT = "/pesajes-historicos-documentales"
_ALLOWED_FIELDS = {
    "trabajo_ot_id",
    "salida_id",
    "fecha_local_pesaje",
    "turno",
    "peso_bruto_kg",
    "tara_kg",
    "fuente_documental_id",
    "linea_fuente",
    "motivo",
}
_SHIFT_ALIASES = {
    "DIA": "DIA",
    "DIURNO": "DIA",
    "NOCHE": "NOCHE",
    "NOCTURNO": "NOCHE",
}


def _uuid(value, *, field):
    try:
        return UUID(str(value))
    except (TypeError, ValueError, AttributeError) as error:
        raise ScmServiceError(
            "INVALID_UUID",
            f"El campo {field} debe ser un UUID valido.",
            status_code=400,
            details={"field": field},
        ) from error


def _date(value):
    try:
        return date.fromisoformat(str(value))
    except (TypeError, ValueError) as error:
        raise ScmServiceError(
            "INVALID_DATE",
            "fecha_local_pesaje debe tener formato YYYY-MM-DD.",
            status_code=400,
            details={"field": "fecha_local_pesaje"},
        ) from error


def _kg(value, *, field, allow_zero=False):
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as error:
        raise ScmServiceError(
            "INVALID_QUANTITY",
            f"El campo {field} debe ser un peso en kg.",
            status_code=422,
            details={"field": field},
        ) from error
    if not parsed.is_finite() or (parsed < 0 if allow_zero else parsed <= 0):
        relation = "no negativo" if allow_zero else "positivo"
        raise ScmServiceError(
            "INVALID_QUANTITY",
            f"El campo {field} debe ser {relation}.",
            status_code=422,
            details={"field": field},
        )
    try:
        quantized = parsed.quantize(Decimal("0.001"))
    except InvalidOperation as error:
        raise ScmServiceError(
            "QUANTITY_OUT_OF_RANGE",
            f"El campo {field} excede Numeric(15, 3).",
            status_code=422,
            details={"field": field},
        ) from error
    if parsed != quantized:
        raise ScmServiceError(
            "INVALID_QUANTITY_SCALE",
            f"El campo {field} admite como maximo tres decimales.",
            status_code=422,
            details={"field": field},
        )
    if quantized > KG_MAX:
        raise ScmServiceError(
            "QUANTITY_OUT_OF_RANGE",
            f"El campo {field} excede Numeric(15, 3).",
            status_code=422,
            details={"field": field},
        )
    return quantized


def _load_target(session, *, work_id, salida_id):
    work = session.scalar(
        select(ScmTrabajoOt).where(ScmTrabajoOt.id == work_id)
    )
    if work is None:
        raise ScmServiceError(
            "WORK_NOT_FOUND", "El Trabajo/OT no existe.", status_code=404
        )
    if work.tipo != "COLOR" or work.trabajo_color is None:
        raise ScmServiceError(
            "COLOR_WORK_REQUIRED",
            "El pesaje historico documental solo admite Trabajos de color.",
            status_code=409,
        )
    salida = session.scalar(
        select(ScmOrdenOperacionSalida).where(
            ScmOrdenOperacionSalida.id == salida_id,
            ScmOrdenOperacionSalida.orden_operacion_id == work.orden_operacion_id,
        )
    )
    if salida is None:
        raise ScmServiceError(
            "OUTPUT_NOT_IN_WORK",
            "La salida/articulo no pertenece al Trabajo/OF indicado.",
            status_code=409,
        )
    if salida.corrida_fabricacion_id != work.trabajo_color.corrida_fabricacion_id:
        raise ScmServiceError(
            "OUTPUT_RUN_MISMATCH",
            "La salida no pertenece a la corrida del Trabajo indicado.",
            status_code=409,
        )
    article = session.get(ScmArticulo, salida.articulo_scm_id)
    if article is None or article.unidad_inventario != "KG":
        raise ScmServiceError(
            "KG_ARTICLE_REQUIRED",
            "El registro documental solo admite articulos SCM con inventario KG.",
            status_code=409,
        )
    return work, salida, article


def _canonical_shift(value, *, field="turno"):
    normalized = required_text(value, field=field, max_length=20).upper()
    try:
        return _SHIFT_ALIASES[normalized]
    except KeyError as error:
        raise ScmServiceError(
            "INVALID_SHIFT",
            "turno debe ser DIA/DIURNO o NOCHE/NOCTURNO.",
            status_code=400,
            details={"field": field},
        ) from error


def register_historical_documentary_weighing(
    session, *, actor_id, operation_id, data
):
    actor = load_actor(session, actor_id, capability=CAPABILITY)
    operation, replay = _reserve_operation(
        session, operation_id, ENDPOINT, actor, data
    )
    if replay is not None:
        return replay

    reject_unknown_fields(data, allowed=_ALLOWED_FIELDS)
    work_id = _uuid(data.get("trabajo_ot_id"), field="trabajo_ot_id")
    salida_id = _uuid(data.get("salida_id"), field="salida_id")
    work, salida, article = _load_target(
        session, work_id=work_id, salida_id=salida_id
    )

    production_date = _date(data.get("fecha_local_pesaje"))
    shift = _canonical_shift(data.get("turno"))
    ot = work.orden_trabajo
    expected_shift = _canonical_shift(ot.turno, field="turno de la OT")
    if shift != expected_shift:
        raise ScmServiceError(
            "SHIFT_MISMATCH",
            "El turno documental no coincide con el turno de la OT destino.",
            status_code=409,
            details={"turno_ot": expected_shift, "turno_recibido": shift},
        )
    today_local = datetime.now(ZoneInfo("America/Lima")).date()
    if production_date < ot.fecha or production_date > today_local:
        raise ScmServiceError(
            "DATE_OUT_OF_RANGE",
            "La fecha documental debe estar entre la fecha de la OT y hoy.",
            status_code=409,
            details={
                "fecha_ot": ot.fecha.isoformat(),
                "fecha_recibida": production_date.isoformat(),
                "fecha_hoy": today_local.isoformat(),
            },
        )
    gross = _kg(data.get("peso_bruto_kg"), field="peso_bruto_kg")
    tare = _kg(data.get("tara_kg"), field="tara_kg", allow_zero=True)
    net = gross - tare
    if net <= 0:
        raise ScmServiceError(
            "INVALID_NET_WEIGHT",
            "El peso neto derivado debe ser positivo.",
            status_code=422,
            details={"peso_neto_kg": str(net)},
        )
    source_id = required_text(
        data.get("fuente_documental_id"),
        field="fuente_documental_id",
        max_length=160,
    )
    source_line = required_text(
        data.get("linea_fuente"), field="linea_fuente", max_length=120
    )
    reason = required_text(data.get("motivo"), field="motivo", max_length=500)

    record = ScmPesajeHistoricoDocumental(
        operation_id=operation.operation_id,
        actor_id=actor.id,
        trabajo_ot_id=work.id,
        ot_id=work.orden_trabajo_id,
        salida_id=salida.id,
        articulo_scm_id=article.id,
        fecha_local_pesaje=production_date,
        turno=shift,
        peso_bruto_kg=gross,
        tara_kg=tare,
        peso_neto_kg=net,
        fuente_documental_id=source_id,
        linea_fuente=source_line,
        motivo=reason,
        estado="PENDIENTE_REVISION",
    )
    try:
        with session.begin_nested():
            session.add(record)
            session.flush()
    except IntegrityError as error:
        # The source document plus line identity is a second idempotency
        # boundary, independent of the HTTP operation key.
        existing = session.scalar(
            select(ScmPesajeHistoricoDocumental).where(
                ScmPesajeHistoricoDocumental.fuente_documental_id == source_id,
                ScmPesajeHistoricoDocumental.linea_fuente == source_line,
            )
        )
        if existing is None:
            raise
        raise ScmServiceError(
            "DOCUMENTARY_LINE_ALREADY_EXISTS",
            "La linea documental ya fue registrada para esa evidencia.",
            status_code=409,
            details={
                "fuente_documental_id": source_id,
                "linea_fuente": source_line,
            },
        ) from error

    response = {
        "pesaje_historico": record.to_dict(),
        "identidad": {
            "trabajo_ot_id": str(work.id),
            "ot_id": work.orden_trabajo_id,
            "salida_id": str(salida.id),
            "articulo_scm_id": article.id,
            "articulo_codigo": article.codigo,
        },
        "mutaciones_productivas": {
            "manga_creada": False,
            "pesaje_final_creado": False,
            "inventario_modificado": False,
            "avance_productivo_modificado": False,
        },
    }
    session.add(
        _event(
            "SCM_PESAJE_HISTORICO",
            record.public_id,
            "PESAJE_HISTORICO_DOCUMENTAL_REGISTRADO",
            actor,
            operation,
            response,
        )
    )
    _complete_operation(operation, response)
    session.commit()
    return response

