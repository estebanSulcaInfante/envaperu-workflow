"""Register and query documentary mangas already delivered to Armado.

The service creates an audited identity only.  It never promotes the
documentary weight to a final weighing and never calls inventory, custody,
reservation, label or production-advance services.
"""

from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.models.registro import RegistroDiarioProduccion
from app.models.scm_auditoria import ScmEvento
from app.models.scm_ot import ScmManga
from app.models.scm_manga_historica import ScmMangaHistorica
from app.models.scm_pesaje_historico import ScmPesajeHistoricoDocumental
from app.services.scm_historical_kg_promotion_service import (
    _assert_not_duplicate_final,
)
from app.services.scm_ot_service import (
    _complete_operation,
    _event,
    _manga_code,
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


ENDPOINT = "/mangas-historicas/regularizaciones-armado"
CAPABILITIES = ("PESAJE_CORRECCION_APROBAR", "OPERACION_CORREGIR")
_ALLOWED_FIELDS = {"pesajes", "motivo"}
_ITEM_FIELDS = {"pesaje_historico_id", "version"}
MAX_BATCH = 50


def _parse_uuid(value, *, field):
    try:
        return UUID(str(value))
    except (TypeError, ValueError, AttributeError) as error:
        raise ScmServiceError(
            "INVALID_UUID",
            f"El campo {field} debe ser un UUID valido.",
            status_code=400,
            details={"field": field},
        ) from error


def _historical_code(of_code, ot_code, sequence):
    """Format the canonical code without truncating significant OT digits."""
    if not any(character.isdigit() for character in str(ot_code)):
        raise ScmServiceError(
            "OT_CODE_INVALID",
            "La OT fuente no contiene digitos para formar la identidad.",
            status_code=409,
        )
    return _manga_code(of_code, ot_code, sequence)


def _load_source_rows(session, items):
    ids = [item["pesaje_historico_id"] for item in items]
    rows = session.scalars(
        select(ScmPesajeHistoricoDocumental)
        .where(ScmPesajeHistoricoDocumental.public_id.in_(ids))
        .order_by(ScmPesajeHistoricoDocumental.public_id)
        .with_for_update()
    ).all()
    by_public_id = {row.public_id: row for row in rows}
    missing = [str(item["pesaje_historico_id"]) for item in items
               if item["pesaje_historico_id"] not in by_public_id]
    if missing:
        raise ScmServiceError(
            "HISTORICAL_WEIGHING_NOT_FOUND",
            "Uno o mas pesajes historicos documentales no existen.",
            status_code=404,
            details={"pesaje_historico_ids": missing},
        )
    return [by_public_id[item["pesaje_historico_id"]] for item in items]


def _load_locked_ots(session, rows):
    ot_ids = sorted({row.ot_id for row in rows})
    return session.scalars(
        select(RegistroDiarioProduccion)
        .where(RegistroDiarioProduccion.id.in_(ot_ids))
        .order_by(RegistroDiarioProduccion.id)
        .with_for_update(of=RegistroDiarioProduccion)
        .execution_options(populate_existing=True)
    ).all()


def _max_sequence(session, ot_id):
    ordinary_max = session.scalar(
        select(func.max(ScmManga.secuencia_ot)).where(ScmManga.ot_id == ot_id)
    ) or 0
    historical_max = session.scalar(
        select(func.max(ScmMangaHistorica.secuencia_ot)).where(
            ScmMangaHistorica.ot_id == ot_id
        )
    ) or 0
    return max(int(ordinary_max), int(historical_max))


def _assert_unique_candidate(session, *, ot_id, sequence, code):
    ordinary_sequence = session.scalar(
        select(ScmManga.id).where(
            ScmManga.ot_id == ot_id,
            ScmManga.secuencia_ot == sequence,
        )
    )
    historical_sequence = session.scalar(
        select(ScmMangaHistorica.id).where(
            ScmMangaHistorica.ot_id == ot_id,
            ScmMangaHistorica.secuencia_ot == sequence,
        )
    )
    ordinary_code = session.scalar(
        select(ScmManga.id).where(ScmManga.codigo == code)
    )
    historical_code = session.scalar(
        select(ScmMangaHistorica.id).where(ScmMangaHistorica.codigo == code)
    )
    return not any((ordinary_sequence, historical_sequence,
                    ordinary_code, historical_code))


def _response_row(row):
    payload = row.to_dict()
    payload["pesaje"] = {
        "id": payload["pesaje_historico_id"],
        "peso_neto_kg": payload["peso_neto_kg"],
    }
    return payload


def _validate_request(data):
    if not isinstance(data, dict):
        raise ScmServiceError(
            "INVALID_BODY", "La solicitud debe ser un objeto JSON.", status_code=400
        )
    reject_unknown_fields(data, allowed=_ALLOWED_FIELDS)
    raw_items = data.get("pesajes")
    if not isinstance(raw_items, list) or not raw_items:
        raise ScmServiceError(
            "PESAJES_REQUIRED",
            "pesajes debe ser una lista no vacia.",
            status_code=400,
        )
    if len(raw_items) > MAX_BATCH:
        raise ScmServiceError(
            "BATCH_TOO_LARGE",
            f"El lote admite como maximo {MAX_BATCH} pesajes.",
            status_code=422,
            details={"max_batch": MAX_BATCH},
        )
    reason = required_text(data.get("motivo"), field="motivo", max_length=500)
    items = []
    seen = set()
    for index, raw in enumerate(raw_items):
        if not isinstance(raw, dict):
            raise ScmServiceError(
                "INVALID_PESAJE_ITEM",
                "Cada elemento de pesajes debe ser un objeto.",
                status_code=400,
                details={"index": index},
            )
        reject_unknown_fields(raw, allowed=_ITEM_FIELDS)
        public_id = _parse_uuid(
            raw.get("pesaje_historico_id"),
            field="pesaje_historico_id",
        )
        if public_id in seen:
            raise ScmServiceError(
                "DUPLICATE_PESAJE_IN_BATCH",
                "El mismo pesaje historico no puede repetirse en el lote.",
                status_code=409,
                details={"pesaje_historico_id": str(public_id)},
            )
        seen.add(public_id)
        items.append({
            "pesaje_historico_id": public_id,
            "version": expected_version(raw.get("version")),
        })
    return items, reason


def register_historical_mangas(session, *, actor_id, operation_id, data):
    """Atomically declare one or more validated documentary rows as delivered."""
    # Both authorities are required for this exceptional historical action;
    # either capability alone must not authorize it.
    actor = load_actor(session, actor_id, capability=CAPABILITIES[0])
    load_actor(session, actor_id, capability=CAPABILITIES[1])
    items, reason = _validate_request(data)
    command = {
        "pesajes": [
            {
                "pesaje_historico_id": str(item["pesaje_historico_id"]),
                "version": item["version"],
            }
            for item in items
        ],
        "motivo": reason,
    }
    operation, replay = _reserve_operation(
        session, operation_id, ENDPOINT, actor, command
    )
    if replay is not None:
        return replay

    try:
        # Serialize this declaration with final KG writes before reading the
        # duplicate candidate; this is the same lock used by documentary
        # validation and final production weighing.
        acquire_kg_productive_write_lock(session)
        rows = _load_source_rows(session, items)
        by_id = {row.public_id: row for row in rows}
        for item in items:
            row = by_id[item["pesaje_historico_id"]]
            existing = session.scalar(
                select(ScmMangaHistorica).where(
                    ScmMangaHistorica.pesaje_historico_id == row.id
                )
            )
            if existing is not None:
                raise ScmServiceError(
                    "HISTORICAL_MANGA_ALREADY_REGISTERED",
                    "El pesaje historico ya tiene una identidad de manga.",
                    status_code=409,
                    details={
                        "pesaje_historico_id": str(row.public_id),
                        "operation_id": str(existing.operation_id),
                    },
                )
            if row.estado != "VALIDADA_DOCUMENTAL" or row.disposicion != "SOLO_DOCUMENTAL":
                raise ScmServiceError(
                    "HISTORICAL_WEIGHING_NOT_VALIDATED",
                    "Solo se puede registrar una evidencia validada como documental.",
                    status_code=409,
                    details={"estado": row.estado, "disposicion": row.disposicion},
                )
            if row.version != item["version"]:
                raise ScmServiceError(
                    "HISTORICAL_VERSION_CONFLICT",
                    "La evidencia historica cambio desde que se abrio la regularizacion.",
                    status_code=409,
                    details={
                        "version_actual": row.version,
                        "version_esperada": item["version"],
                    },
                )
            if row.retiro_armado_item_id is not None:
                raise ScmServiceError(
                    "HISTORICAL_WEIGHING_ALREADY_RETIRED",
                    "La evidencia ya esta vinculada a un retiro de Armado.",
                    status_code=409,
                )
            _assert_not_duplicate_final(session, row)

        locked_ots = _load_locked_ots(session, rows)
        ot_by_id = {ot.id: ot for ot in locked_ots}
        if len(ot_by_id) != len({row.ot_id for row in rows}):
            raise ScmServiceError(
                "OT_NOT_FOUND",
                "No se encontro la OT de una evidencia historica.",
                status_code=409,
            )

        next_by_ot = {
            ot.id: max(int(ot.secuencia_siguiente_manga or 0),
                      _max_sequence(session, ot.id) + 1, 1)
            for ot in locked_ots
        }
        created = []
        for item, row in zip(items, rows):
            ot = ot_by_id[row.ot_id]
            output = row.salida
            operation_source = output.orden_operacion
            if operation_source is None or operation_source.tipo != "FABRICACION":
                raise ScmServiceError(
                    "HISTORICAL_OF_REQUIRED",
                    "La identidad historica requiere una salida de OF; no se inventa OA.",
                    status_code=409,
                )
            sequence = next_by_ot[ot.id]
            of_code = operation_source.codigo
            while True:
                code = _historical_code(of_code, ot.codigo_ot, sequence)
                if _assert_unique_candidate(
                    session, ot_id=ot.id, sequence=sequence, code=code
                ):
                    break
                sequence += 1
            next_by_ot[ot.id] = sequence + 1
            ot.secuencia_siguiente_manga = sequence + 1
            articulo = row.articulo
            historical = ScmMangaHistorica(
                codigo=code,
                pesaje_historico_id=row.id,
                operation_id=operation.operation_id,
                actor_id=actor.id,
                trabajo_ot_id=row.trabajo_ot_id,
                salida_id=row.salida_id,
                articulo_scm_id=row.articulo_scm_id,
                ot_id=row.ot_id,
                ot_codigo=ot.codigo_ot,
                of_codigo=of_code,
                secuencia_ot=sequence,
                articulo_codigo=articulo.codigo,
                articulo_nombre=articulo.nombre,
                fecha_local_pesaje=row.fecha_local_pesaje,
                fecha_operativa=ot.fecha,
                turno=row.turno,
                peso_bruto_kg=row.peso_bruto_kg,
                tara_kg=row.tara_kg,
                peso_neto_kg=row.peso_neto_kg,
                fuente_documental_id=row.fuente_documental_id,
                linea_fuente=row.linea_fuente,
                motivo=reason,
                estado_logistico="RETIRADA_ARMADO",
                fecha_entrega_observada=None,
            )
            session.add(historical)
            session.flush()
            payload = _response_row(historical)
            created.append(payload)
            session.add(
                _event(
                    "SCM_MANGA_HISTORICA",
                    historical.id,
                    "RETIRADA_ARMADO",
                    actor,
                    operation,
                    {"before": None, "after": payload},
                )
            )

        response = {
            "mangas": created,
            "operation_id": str(operation.operation_id),
            "estado_logistico": "RETIRADA_ARMADO",
            "mutaciones_productivas": {
                "pesaje_final_creado": False,
                "inventario_modificado": False,
                "movimiento_creado": False,
                "reserva_creada": False,
                "oa_creada": False,
                "captura_creada": False,
                "plan_creado": False,
            },
        }
        _complete_operation(operation, response)
        session.commit()
        return response
    except (ScmServiceError, IntegrityError):
        # Keep direct service callers atomic as well as HTTP callers whose
        # error handler performs the rollback.
        session.rollback()
        raise


def get_historical_manga_by_code(session, code):
    """Return the stable historical identity, or ``None`` when absent."""
    if not isinstance(code, str) or not code.strip():
        return None
    row = session.scalar(
        select(ScmMangaHistorica).where(
            ScmMangaHistorica.codigo == code.strip().upper()
        )
    )
    return _response_row(row) if row is not None else None
