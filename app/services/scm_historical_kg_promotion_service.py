"""Validate historical KG evidence without inventing production facts.

The documentary capture is deliberately separate from ``ScmManga`` and
``ScmPesajeManga``.  This service closes the human-review loop only for the
explicit ``SOLO_DOCUMENTAL`` disposition.  It never creates stock, labels,
units, a station reading, or a physical timestamp.  The ``EN_STOCK_VERIFICADO``
branch remains rejected until its inventory/label contract is implemented.
"""

from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import select

from app.models.scm_ot import (
    ScmLoteArticulo,
    ScmManga,
    ScmPesajeManga,
)
from app.models.scm_pesaje_historico import ScmPesajeHistoricoDocumental
from app.services.scm_ot_service import (
    _complete_operation,
    _event,
    _reserve_operation,
)
from app.services.scm_service_support import (
    ScmServiceError,
    acquire_kg_productive_write_lock,
    expected_version,
    load_actor,
    reject_unknown_fields,
    required_text,
)


CAPABILITY = "PESAJE_HISTORICO_VALIDAR_DOCUMENTAL"
ENDPOINT = "/pesajes-historicos-documentales/validaciones"
SOLO_DOCUMENTAL = "SOLO_DOCUMENTAL"
EN_STOCK_VERIFICADO = "EN_STOCK_VERIFICADO"
_ALLOWED_FIELDS = {
    "pesaje_historico_id",
    "disposicion",
    "version_esperada",
    "motivo_validacion",
    "retiro_armado_item_id",
}


def _parse_disposition(value):
    normalized = required_text(
        value, field="disposicion", max_length=24
    ).upper()
    if normalized not in {SOLO_DOCUMENTAL, EN_STOCK_VERIFICADO}:
        raise ScmServiceError(
            "INVALID_HISTORICAL_DISPOSITION",
            "disposicion debe ser SOLO_DOCUMENTAL o EN_STOCK_VERIFICADO.",
            status_code=400,
            details={
                "field": "disposicion",
                "allowed": [SOLO_DOCUMENTAL, EN_STOCK_VERIFICADO],
            },
        )
    return normalized


def _stock_contract_details():
    return {
        "required_schema": {
            "physical_date": "fecha_local_pesaje",
            "physical_timestamp": None,
            "station_id": None,
            "capture_id": None,
            "disposition": EN_STOCK_VERIFICADO,
            "inventory": "ScmExistenciaMangaKg + ScmUnidadFisicaKg + movimiento INGRESO_PRODUCCION",
            "label": "ScmEtiquetaUnidadKg emitida e impresa en una station_id real",
        },
        "reason": (
            "La captura documental no contiene hora fisica, estacion ni "
            "lectura de balanza; no se puede convertir en stock por inferencia."
        ),
        "next_operation": (
            "Agregar un contrato separado para existencia KG y etiqueta, "
            "con fecha fisica solamente y hora/estacion nulas."
        ),
    }


def _load_documentary_row(session, public_id, *, lock=True):
    try:
        parsed = UUID(str(public_id))
    except (TypeError, ValueError, AttributeError) as error:
        raise ScmServiceError(
            "INVALID_UUID",
            "pesaje_historico_id debe ser un UUID valido.",
            status_code=400,
            details={"field": "pesaje_historico_id"},
        ) from error
    query = select(ScmPesajeHistoricoDocumental).where(
        ScmPesajeHistoricoDocumental.public_id == parsed
    )
    if lock:
        query = query.with_for_update()
    row = session.scalar(query)
    if row is None:
        raise ScmServiceError(
            "HISTORICAL_WEIGHING_NOT_FOUND",
            "El pesaje historico documental no existe.",
            status_code=404,
        )
    return row


def _assert_not_duplicate_final(session, row):
    """Prevent documentary validation from double-crediting a final.

    This is intentionally a narrow candidate check: same work, article,
    physical date and net.  It does not infer identity from a different OT,
    shift, station, or a similar weight.
    """
    candidate = session.scalar(
        select(ScmPesajeManga.id)
        .join(ScmManga, ScmManga.id == ScmPesajeManga.manga_id)
        .join(ScmLoteArticulo, ScmLoteArticulo.id == ScmManga.lote_articulo_id)
        .where(
            ScmPesajeManga.estado == "VIGENTE",
            ScmManga.trabajo_ot_id == row.trabajo_ot_id,
            ScmLoteArticulo.articulo_id == row.articulo_scm_id,
            ScmPesajeManga.fecha_local_pesaje == row.fecha_local_pesaje,
            ScmPesajeManga.peso_fisico_neto_kg == row.peso_neto_kg,
        )
        .limit(1)
    )
    if candidate is not None:
        raise ScmServiceError(
            "HISTORICAL_WEIGHT_ALREADY_IN_PRODUCTION",
            "Ya existe un pesaje final vigente con la misma identidad historica; se evita duplicar avance.",
            status_code=409,
            details={"pesaje_final_id": candidate},
        )


def _response(row, *, disposition, operation_id, mutaciones=None):
    return {
        "pesaje_historico": row.to_dict(),
        "validacion": {
            "disposicion": disposition,
            "operation_id": str(operation_id) if operation_id else None,
            "fecha_administrativa_at": (
                row.validada_at.isoformat() if row.validada_at else None
            ),
            "sin_hora_fisica_inventada": True,
            "sin_estacion_fisica_inventada": True,
        },
        "mutaciones_productivas": mutaciones or {
            "manga_creada": False,
            "pesaje_final_creado": False,
            "inventario_modificado": False,
            "etiqueta_creada": False,
            "avance_productivo_modificado": False,
        },
        "avance_documental_incorporado": (
            row.estado == "VALIDADA_DOCUMENTAL"
        ),
    }


def validate_historical_documentary_weighing(
    session, *, actor_id, operation_id, data
):
    """Validate one documentary row as ``SOLO_DOCUMENTAL`` atomically.

    ``version_esperada`` is mandatory so a stale review cannot silently
    overwrite a concurrent decision.  A retirement-item link is intentionally
    rejected in this slice: the report must first define a no-double-credit
    relation for already-attributed Armado items.
    """
    actor = load_actor(session, actor_id, capability=CAPABILITY)
    reject_unknown_fields(data, allowed=_ALLOWED_FIELDS)
    public_id = data.get("pesaje_historico_id")
    disposition = _parse_disposition(data.get("disposicion"))
    version = expected_version(data.get("version_esperada"))
    reason = required_text(
        data.get("motivo_validacion"),
        field="motivo_validacion",
        max_length=500,
    )
    retirement_id = data.get("retiro_armado_item_id")
    if retirement_id is not None:
        raise ScmServiceError(
            "DOCUMENTARY_RETIREMENT_LINK_NOT_IMPLEMENTED",
            "El enlace a un retiro de Armado esta reservado; no se admite sin una regla de no duplicacion aprobada.",
            status_code=409,
            details={"field": "retiro_armado_item_id"},
        )
    command = {
        "pesaje_historico_id": str(public_id),
        "disposicion": disposition,
        "version_esperada": version,
        "motivo_validacion": reason,
        "retiro_armado_item_id": (
            str(retirement_id) if retirement_id is not None else None
        ),
    }

    # Do not create an operation for an unsupported stock path: it must not
    # look as if the physical conversion was attempted or partially applied.
    if disposition == EN_STOCK_VERIFICADO:
        raise ScmServiceError(
            "HISTORICAL_STOCK_PROMOTION_NOT_IMPLEMENTED",
            "EN_STOCK_VERIFICADO requiere un contrato separado de inventario y etiqueta; no se aplico.",
            status_code=409,
            details=_stock_contract_details(),
        )

    operation, replay = _reserve_operation(
        session, operation_id, ENDPOINT, actor, command
    )
    if replay is not None:
        return replay

    # Final physical weighing and documentary validation share the same
    # transaction-scoped KG lock.  Acquire it before reading the candidate
    # final so the duplicate check is serialized with production writes.
    acquire_kg_productive_write_lock(session)
    row = _load_documentary_row(session, public_id)
    if row.estado != "PENDIENTE_REVISION":
        raise ScmServiceError(
            "HISTORICAL_WEIGHING_ALREADY_VALIDATED",
            "El pesaje historico ya fue validado o no admite otra revision.",
            status_code=409,
            details={"estado": row.estado, "version": row.version},
        )
    if row.version != version:
        raise ScmServiceError(
            "HISTORICAL_VERSION_CONFLICT",
            "La evidencia historica cambio desde que se abrio la revision.",
            status_code=409,
            details={"version_actual": row.version, "version_esperada": version},
        )

    _assert_not_duplicate_final(session, row)
    before = row.to_dict()
    now = datetime.now(timezone.utc)
    row.estado = "VALIDADA_DOCUMENTAL"
    row.disposicion = SOLO_DOCUMENTAL
    row.version += 1
    row.validada_por_id = actor.id
    row.validacion_operation_id = operation.operation_id
    row.validada_at = now
    row.motivo_validacion = reason
    # No retiro is linked in this slice.  A future relation must prove that
    # the same physical net was not already attributed by a final weighing.
    row.retiro_armado_item_id = None
    session.flush()

    response = _response(
        row,
        disposition=SOLO_DOCUMENTAL,
        operation_id=operation.operation_id,
    )
    session.add(
        _event(
            "SCM_PESAJE_HISTORICO",
            row.public_id,
            "PESAJE_HISTORICO_VALIDADO_DOCUMENTAL",
            actor,
            operation,
            {"before": before, "after": response["pesaje_historico"]},
        )
    )
    _complete_operation(operation, response)
    session.commit()
    return response


def get_historical_documentary_weighing(session, *, public_id):
    """Read one documentary result without changing any state."""
    row = _load_documentary_row(session, public_id, lock=False)
    return _response(
        row,
        disposition=row.disposicion,
        operation_id=row.validacion_operation_id,
        mutaciones={
            "manga_creada": False,
            "pesaje_final_creado": False,
            "inventario_modificado": False,
            "etiqueta_creada": False,
            "avance_productivo_modificado": False,
        },
    )
