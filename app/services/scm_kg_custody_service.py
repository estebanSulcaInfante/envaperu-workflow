"""Custody commands for measured piece/WIP kg; UN flows remain separate."""
import copy
import hashlib
import json
import re
from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID, uuid4, uuid5

from flask import current_app
from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.orm import selectinload

from app.models.producto import ColorProduccion, PiezaColor
from app.models.scm_articulos import ScmArticulo, ScmArticuloPiezaColor
from app.models.scm_auditoria import ScmEvento
from app.models.scm_ot import ScmEtiquetaManga, ScmManga
from app.models.scm_inventory_kg import (
    ScmDivisionUnidadKg, ScmEtiquetaUnidadKg, ScmExistenciaMangaKg,
    ScmMedicionUnidadKg, ScmMovimientoInventarioKg, ScmReservaUnidadKg,
    ScmRetiroArmadoKg, ScmRetiroArmadoKgItem, ScmSaldoInventarioKg,
    ScmUnidadFisicaKg, _decimal,
)
from app.models.scm_inventory import ScmUbicacionInventario
from app.models.scm_auditoria import ScmOperacion
from app.services.scm_kg_receipt_service import _assert_kg_location_scope
from app.services.scm_manga_assignment_projection import effective_work
from app.services.scm_armado_return_limit import armado_return_limit
from app.services.scm_service_support import (
    ScmServiceError, actor_snapshot, expected_version, load_actor,
    acquire_kg_productive_write_lock, reject_unknown_fields, required_text,
)
from app.services.scm_weighing_service import _mesa_catalog_identity, _weighing_color_identity


def assert_custody_enabled():
    if not current_app.config.get("KG_CUSTODY_WRITE_ENABLED", False):
        raise ScmServiceError("KG_OPERATION_NOT_ENABLED", "Las operaciones de custodia KG están deshabilitadas.", status_code=409)


def decide_kg_quality(session, *, actor_id, existence_id, operation_id, data):
    from app.services.scm_warehouse_service import _reserve_operation, _complete
    reject_unknown_fields(data, allowed={"decision", "motivo", "evidencia", "version"})
    decision = str(data.get("decision") or "").strip().upper()
    capability = {"LIBERADA": "CALIDAD_MANGA_LIBERAR", "BLOQUEADA": "CALIDAD_MANGA_BLOQUEAR",
                  "RECHAZADA": "CALIDAD_MANGA_RECHAZAR"}.get(decision)
    if capability is None:
        raise ScmServiceError("DECISION_CALIDAD_INVALIDA", "Decisión de Calidad inválida.", status_code=422)
    actor = load_actor(session, actor_id, capability=capability)
    reason = required_text(data.get("motivo"), field="motivo", max_length=500)
    evidence = str(data.get("evidencia") or "").strip()[:500] or None
    version = expected_version(data.get("version"))
    try:
        acquire_kg_productive_write_lock(session)
        reference = session.get(ScmExistenciaMangaKg, existence_id)
        if reference is None:
            raise ScmServiceError("EXISTENCIA_MANGA_NO_ENCONTRADA", "La manga recibida no existe.", status_code=404)
        session.scalar(select(ScmArticulo).where(ScmArticulo.id == reference.articulo_scm_id).with_for_update())
        existence = session.scalar(select(ScmExistenciaMangaKg).where(
            ScmExistenciaMangaKg.id == existence_id).with_for_update().execution_options(populate_existing=True))
        if existence.unidad_fisica_kg_id:
            current_unit = session.scalar(select(ScmUnidadFisicaKg).where(
                ScmUnidadFisicaKg.id == existence.unidad_fisica_kg_id).with_for_update())
            if current_unit is None or current_unit.recepcion_vigente_id != existence.id:
                raise ScmServiceError("KG_UNIT_COMPETING_OPERATION", "La recepción ya no es la vigente para la identidad.", status_code=409)
        _assert_kg_location_scope(session, actor_id=actor.id, location=existence.ubicacion,
                                  article_class=existence.articulo.clase)
        command = {"decision": decision, "motivo": reason, "evidencia": evidence, "version": version}
        operation, replay = _reserve_operation(session, operation_id,
            f"POST /recepcion-mangas/{existence_id}/calidad", actor, command)
        if replay is not None:
            return replay
        assert_custody_enabled()
        if existence.version != version:
            raise ScmServiceError("CONFLICTO_CONCURRENCIA", "La manga cambió desde la última lectura.", status_code=409)
        if existence.estado_logistico != "RECIBIDA_ALMACEN":
            raise ScmServiceError("KG_UNIT_COMPETING_OPERATION", "La unidad no está en Almacén.", status_code=409)
        previous = existence.estado_calidad
        if previous == "SIN_CONTROL":
            raise ScmServiceError(
                "KG_QUALITY_NOT_REQUIRED",
                "La manga KG del piloto opera en SIN_CONTROL y no requiere una decisión de Calidad.",
                status_code=409,
            )
        if previous == decision:
            raise ScmServiceError("CALIDAD_SIN_CAMBIO", "La manga ya posee esa decisión.", status_code=409)
        if Decimal(existence.cantidad_reservada_kg) > 0:
            raise ScmServiceError("MANGA_CON_RESERVA", "Libera la reserva antes de cambiar Calidad.", status_code=409)
        balance = session.scalar(select(ScmSaldoInventarioKg).where(
            ScmSaldoInventarioKg.id == existence.saldo_id).with_for_update().execution_options(populate_existing=True))
        quantity = Decimal(existence.cantidad_fisica_kg)
        unavailable = Decimal(balance.cantidad_no_disponible_kg)
        delta = -quantity if decision == "LIBERADA" else (quantity if previous == "LIBERADA" else Decimal(0))
        if unavailable + delta < 0 or unavailable + delta > Decimal(balance.cantidad_fisica_kg) - Decimal(balance.cantidad_reservada_kg):
            raise ScmServiceError("INVENTORY_QUALITY_INCONSISTENT", "El saldo no permite esta decisión de Calidad.", status_code=409)
        balance.cantidad_no_disponible_kg = unavailable + delta
        balance.version += 1
        existence.estado_calidad = decision
        existence.calidad_actor_id = actor.id
        existence.calidad_at = datetime.now(timezone.utc)
        existence.calidad_motivo = reason
        existence.calidad_evidencia = evidence
        if existence.unidad_fisica_kg_id:
            unit = session.scalar(select(ScmUnidadFisicaKg).where(ScmUnidadFisicaKg.id == existence.unidad_fisica_kg_id).with_for_update())
            if unit is not None:
                unit.estado_calidad = decision
                unit.estado_logistico = "RECIBIDA_ALMACEN" if decision == "LIBERADA" else "PENDIENTE_CALIDAD"
                unit.version += 1
        existence.version += 1
        session.flush()
        response = {"existencia": existence.to_dict(), "estado_anterior": previous}
        _complete(operation, response)
        session.add(ScmEvento(aggregate_type="EXISTENCIA_MANGA_KG", aggregate_id=str(existence.id),
            tipo=f"KG_QUALITY_{decision}", actor_id=actor.id, actor_snapshot=actor_snapshot(actor),
            motivo=reason, before_json={"estado_calidad": previous},
            after_json={**copy.deepcopy(response), "evidencia": evidence}, operation_id=operation.operation_id))
        session.commit()
        return response
    except Exception:
        session.rollback()
        raise


def _now():
    return datetime.now(timezone.utc)


def _uuid_value(value, *, code="INVALID_UUID"):
    try:
        return value if isinstance(value, UUID) else UUID(str(value))
    except (TypeError, ValueError):
        raise ScmServiceError(code, "Se requiere un UUID válido.", status_code=422)


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str, separators=(",", ":")).encode()).hexdigest()


def _reserve_operation(session, operation_id, endpoint, actor, data):
    # Lazy import avoids the existing warehouse-service -> KG-custody routing cycle.
    from app.services.scm_warehouse_service import _reserve_operation as reserve
    return reserve(session, operation_id, endpoint, actor, data)


def _complete(operation, payload, status=200):
    from app.services.scm_warehouse_service import _complete as complete
    return complete(operation, payload, status)


def _begin_batch_transaction(session):
    """Start SQLite's real transaction before the idempotency savepoint.

    SQLite's legacy driver does not start a DB transaction for a preceding
    SELECT.  In that state ``begin_nested`` creates a top-level savepoint and
    releasing it commits the root ``ScmOperacion`` before the batch work can
    be validated.  A normal transaction is already active in SQLAlchemy, so
    this only emits the driver-level BEGIN for that SQLite edge case.  Other
    dialects retain the shared race-safe idempotency helper unchanged.
    """
    bind = session.get_bind()
    if bind.dialect.name != "sqlite":
        return
    connection = session.connection()
    raw_connection = getattr(connection.connection, "driver_connection", connection.connection)
    if not getattr(raw_connection, "in_transaction", False):
        connection.exec_driver_sql("BEGIN")


def _scope_unit(session, actor, unit, *, scope=None):
    if unit is None:
        raise ScmServiceError("KG_UNIT_NOT_FOUND", "La identidad KG no existe.", status_code=404)
    if unit.ubicacion is not None:
        if scope is None:
            _assert_kg_location_scope(session, actor_id=actor.id, location=unit.ubicacion, article_class=unit.articulo.clase)
        elif scope["configured"] and not scope["transversal"]:
            classes = scope["classes"].get(unit.ubicacion.almacen_id, set())
            if unit.ubicacion.almacen_id not in scope["warehouse_ids"] or unit.articulo.clase not in classes:
                raise ScmServiceError(
                    "INVENTORY_SCOPE_FORBIDDEN",
                    "La ubicación no pertenece al alcance del almacén del actor.",
                    status_code=403,
                )
    else:
        if scope is None:
            from app.services.scm_warehouse_scope_service import warehouse_scope
            scope = warehouse_scope(session, actor_id=actor.id)
        if scope["configured"] and not scope["transversal"] and unit.almacen_responsable_id not in scope["warehouse_ids"]:
            raise ScmServiceError("KG_UNIT_NOT_FOUND", "La identidad KG no pertenece al alcance del actor.", status_code=404)
    return unit


_PLAIN_MANGA_CODE = re.compile(r"OF[0-9A-Z]+-OT[0-9A-Z]+-M[0-9A-Z]+\Z", re.IGNORECASE)


def _resolve_plain_manga_unit(session, code, *, actor=None, scope=None, prefetched=None):
    """Resolve an OF/OT/M barcode through the current PREPESAJE label."""
    value = str(code or "").strip().upper()
    manga = (
        prefetched["mangas_by_code"].get(value)
        if prefetched is not None
        else session.scalar(select(ScmManga).where(ScmManga.codigo == value))
    )
    if manga is None:
        return None
    if manga.estado == "ANULADA":
        raise ScmServiceError("MANGA_NO_VIGENTE", "La manga de la etiqueta PREPESAJE no está vigente.", status_code=409)
    label = (
        prefetched["prepesaje_by_manga"].get(manga.id)
        if prefetched is not None
        else session.scalar(
            select(ScmEtiquetaManga)
            .where(ScmEtiquetaManga.manga_id == manga.id, ScmEtiquetaManga.tipo == "PREPESAJE")
            .order_by(ScmEtiquetaManga.version.desc(), ScmEtiquetaManga.id.desc())
        )
    )
    if label is None:
        raise ScmServiceError("KG_IDENTITY_MISSING", "La manga no tiene una etiqueta PREPESAJE vigente.", status_code=409)
    if label.estado == "INVALIDADA":
        raise ScmServiceError("ETIQUETA_INVALIDADA", "La etiqueta fue reemplazada. Escanea la versión vigente.", status_code=409)
    if label.estado != "IMPRESA":
        raise ScmServiceError("ETIQUETA_NO_IMPRESA", "La etiqueta PREPESAJE todavía no fue confirmada como impresa.", status_code=409)
    existence = (
        prefetched["existence_by_manga"].get(manga.id)
        if prefetched is not None
        else session.scalar(
            select(ScmExistenciaMangaKg)
            .where(ScmExistenciaMangaKg.manga_id == manga.id, ScmExistenciaMangaKg.estado_logistico != "REVERSADA")
            .order_by(ScmExistenciaMangaKg.recibida_at.desc())
        )
    )
    if existence is None or existence.unidad_fisica_kg_id is None:
        raise ScmServiceError("KG_IDENTITY_MISSING", "La manga no tiene una identidad KG vigente.", status_code=409)
    unit = (
        prefetched["units_by_id"].get(existence.unidad_fisica_kg_id)
        if prefetched is not None
        else session.get(ScmUnidadFisicaKg, existence.unidad_fisica_kg_id)
    )
    if unit is None:
        raise ScmServiceError("KG_IDENTITY_MISSING", "La manga no tiene una identidad KG vigente.", status_code=409)
    if actor is not None:
        _scope_unit(session, actor, unit, scope=scope)
    if unit.estado == "HISTORICA":
        raise ScmServiceError("KG_UNIT_HISTORICAL", "La etiqueta apunta a una identidad KG histórica; usa la identidad vigente.", status_code=409)
    return unit


def _assert_current_unit_label(session, unit, *, current_label=None):
    """Reject a typed/barcode alias when its current KG label is invalid."""
    label = current_label or session.scalar(
        select(ScmEtiquetaUnidadKg)
        .where(ScmEtiquetaUnidadKg.unidad_id == unit.id)
        .order_by(ScmEtiquetaUnidadKg.version.desc(), ScmEtiquetaUnidadKg.id.desc())
    )
    if label is not None and label.estado == "INVALIDADA":
        raise ScmServiceError("KG_LABEL_NOT_PRINTABLE", "La etiqueta KG está invalidada.", status_code=409)
    return unit


def _unit_by_code(session, code, *, actor=None, scope=None, prefetched=None):
    value = str(code or "").strip()
    # The station may scan either the unit code/public id or the compact
    # label QR.  QR parsing is deliberately strict and never trusts a mass
    # or a client supplied unit mapping.
    label_public_id = None
    try:
        decoded = json.loads(value)
        if isinstance(decoded, dict) and decoded.get("v") == 1:
            label_public_id = UUID(str(decoded.get("label_id")))
    except (ValueError, TypeError, json.JSONDecodeError):
        pass
    if label_public_id is not None:
        label = (
            prefetched["unit_labels_by_public"].get(label_public_id)
            if prefetched is not None
            else session.scalar(select(ScmEtiquetaUnidadKg).where(ScmEtiquetaUnidadKg.public_id == label_public_id))
        )
        if label is not None:
            current_label = (
                prefetched["current_unit_label_by_unit"].get(label.unidad_id)
                if prefetched is not None
                else session.scalar(select(ScmEtiquetaUnidadKg).where(
                    ScmEtiquetaUnidadKg.unidad_id == label.unidad_id,
                ).order_by(ScmEtiquetaUnidadKg.version.desc()).limit(1))
            )
            unit = (
                prefetched["units_by_id"].get(label.unidad_id)
                if prefetched is not None
                else session.get(ScmUnidadFisicaKg, label.unidad_id)
            )
            if actor is not None and unit is not None:
                _scope_unit(session, actor, unit, scope=scope)
            if current_label is None or current_label.id != label.id:
                raise ScmServiceError("KG_LABEL_VERSION_CONFLICT", "La etiqueta KG ya no es la versión vigente.", status_code=409)
            if label.estado == "INVALIDADA":
                raise ScmServiceError("KG_LABEL_NOT_PRINTABLE", "La etiqueta KG está invalidada.", status_code=409)
            return unit
        manga_label = (
            prefetched["manga_labels_by_public"].get(label_public_id)
            if prefetched is not None
            else session.scalar(select(ScmEtiquetaManga).where(ScmEtiquetaManga.public_id == label_public_id))
        )
        if manga_label is not None:
            manga = (
                prefetched["mangas_by_id"].get(manga_label.manga_id)
                if prefetched is not None
                else session.get(ScmManga, manga_label.manga_id)
            )
            existing = (
                prefetched["existence_by_manga"].get(manga_label.manga_id)
                if prefetched is not None
                else session.scalar(select(ScmExistenciaMangaKg).where(
                    ScmExistenciaMangaKg.manga_id == manga_label.manga_id,
                    ScmExistenciaMangaKg.estado_logistico != "REVERSADA",
                ))
            )
            if actor is not None and existing is not None and existing.ubicacion is not None:
                try:
                    if scope is None:
                        _assert_kg_location_scope(
                            session,
                            actor_id=actor.id,
                            location=existing.ubicacion,
                            article_class=existing.articulo.clase,
                        )
                    elif scope["configured"] and not scope["transversal"]:
                        classes = scope["classes"].get(existing.ubicacion.almacen_id, set())
                        if existing.ubicacion.almacen_id not in scope["warehouse_ids"] or existing.articulo.clase not in classes:
                            raise ScmServiceError("INVENTORY_SCOPE_FORBIDDEN", "La ubicación no pertenece al alcance del almacén del actor.", status_code=403)
                except ScmServiceError as error:
                    raise ScmServiceError(
                        "KG_UNIT_NOT_FOUND",
                        "La identidad KG no pertenece al alcance del actor.",
                        status_code=404,
                    ) from error
            if manga_label.tipo != "PREPESAJE":
                raise ScmServiceError("KG_LABEL_SOURCE_INVALID", "El QR no es una etiqueta PREPESAJE vigente.", status_code=409)
            if manga_label.estado == "INVALIDADA":
                raise ScmServiceError("ETIQUETA_INVALIDADA", "La etiqueta fue reemplazada. Escanea la versión vigente.", status_code=409)
            if manga_label.estado != "IMPRESA":
                raise ScmServiceError("ETIQUETA_NO_IMPRESA", "La etiqueta PREPESAJE todavía no fue confirmada como impresa.", status_code=409)
            current_label = (
                prefetched["prepesaje_by_manga"].get(manga_label.manga_id)
                if prefetched is not None
                else session.scalar(select(ScmEtiquetaManga).where(
                    ScmEtiquetaManga.manga_id == manga_label.manga_id,
                    ScmEtiquetaManga.tipo == "PREPESAJE",
                ).order_by(ScmEtiquetaManga.version.desc()).limit(1))
            )
            if current_label is None or current_label.id != manga_label.id:
                raise ScmServiceError("ETIQUETA_VERSION_CONFLICT", "La etiqueta PREPESAJE ya no es la versión vigente.", status_code=409)
            if manga is None or manga.estado == "ANULADA":
                raise ScmServiceError("MANGA_NO_VIGENTE", "La manga de la etiqueta PREPESAJE no está vigente.", status_code=409)
            existence = existing
            if existence is None or existence.unidad_fisica_kg_id is None:
                raise ScmServiceError("KG_IDENTITY_MISSING", "La manga no tiene una identidad KG vigente; no se creará ni reconstruirá automáticamente.", status_code=409)
            unit = (
                prefetched["units_by_id"].get(existence.unidad_fisica_kg_id)
                if prefetched is not None
                else session.get(ScmUnidadFisicaKg, existence.unidad_fisica_kg_id)
            )
            if unit is None:
                raise ScmServiceError("KG_IDENTITY_MISSING", "La manga no tiene una identidad KG vigente; no se creará ni reconstruirá automáticamente.", status_code=409)
            if actor is not None:
                _scope_unit(session, actor, unit, scope=scope)
            if unit.estado == "HISTORICA":
                raise ScmServiceError("KG_UNIT_HISTORICAL", "La etiqueta apunta a una identidad KG histórica; usa la identidad vigente.", status_code=409)
            return unit
    try:
        public_id = UUID(value)
    except (ValueError, TypeError):
        public_id = None
    if prefetched is not None and public_id:
        unit = prefetched["units_by_public"].get(public_id)
    elif prefetched is not None and not _PLAIN_MANGA_CODE.fullmatch(value):
        unit = prefetched["units_by_code"].get(value)
    else:
        query = select(ScmUnidadFisicaKg).where(
            or_(ScmUnidadFisicaKg.codigo == value, ScmUnidadFisicaKg.public_id == public_id) if public_id else ScmUnidadFisicaKg.codigo == value
        )
        unit = session.scalar(query)
    if unit is not None:
        _assert_current_unit_label(session, unit)
        # Typed KG-OF and plain OF barcodes are aliases of the same manga
        # identity.  Validate their current PREPESAJE state before exposing
        # the unit so a stale barcode cannot bypass an invalidated QR.
        manga_code = value[3:] if value.upper().startswith("KG-") else value
        if _PLAIN_MANGA_CODE.fullmatch(manga_code):
            resolved = _resolve_plain_manga_unit(session, manga_code, actor=actor, scope=scope, prefetched=prefetched)
            return resolved or unit
        return unit
    if _PLAIN_MANGA_CODE.fullmatch(value):
        return _resolve_plain_manga_unit(session, value, actor=actor, scope=scope, prefetched=prefetched)
    return None


def _active_reservation(session, unit_id):
    return session.scalar(select(ScmReservaUnidadKg).where(
        ScmReservaUnidadKg.unidad_id == unit_id, ScmReservaUnidadKg.estado == "ACTIVA"
    ).with_for_update())


def _current_retiro_item(session, unit):
    """Return the latest causal withdrawal, also for a division child."""
    source = unit
    seen = set()
    while source is not None and source.id not in seen:
        seen.add(source.id)
        item = session.scalar(select(ScmRetiroArmadoKgItem).where(
            ScmRetiroArmadoKgItem.unidad_id == source.id
        ).join(ScmRetiroArmadoKg).order_by(
            ScmRetiroArmadoKg.created_at.desc(),
            ScmRetiroArmadoKg.id.desc(),
        ).limit(1))
        if item is not None:
            return item
        if not source.unidad_padre_id:
            break
        source = session.scalar(select(ScmUnidadFisicaKg).where(
            ScmUnidadFisicaKg.id == source.unidad_padre_id
        ))
    return None


def prepare_kg_return(session, *, actor_id, unit_id, operation_id, data):
    """Explicitly authorize a retained split child to re-enter returns."""
    assert_custody_enabled()
    actor = load_actor(session, actor_id, capability="RETORNO_RECIBIR")
    reject_unknown_fields(data, allowed={"version", "motivo", "evidencia"})
    acquire_kg_productive_write_lock(session)
    unit = session.scalar(select(ScmUnidadFisicaKg).where(
        ScmUnidadFisicaKg.id == unit_id
    ))
    _scope_unit(session, actor, unit)
    unit = _lock_unit_custody(session, unit)
    operation, replay = _reserve_operation(
        session,
        operation_id,
        f"POST /unidades-kg/{unit_id}/retorno/preparar",
        actor,
        {"unit_id": str(unit_id), **data},
    )
    if replay is not None:
        _scope_unit(session, actor, unit)
        return replay
    if expected_version(data.get("version")) != unit.version:
        raise ScmServiceError(
            "VERSION_CONFLICT",
            "La identidad cambió desde la lectura.",
            status_code=409,
        )
    if unit.estado != "ACTIVA":
        raise ScmServiceError(
            "KG_UNIT_COMPETING_OPERATION",
            "La identidad no está vigente para retorno.",
            status_code=409,
        )
    if unit.intencion != "PERMANECE":
        raise ScmServiceError(
            "KG_RETURN_ALREADY_PREPARED",
            "La identidad ya está preparada para retorno.",
            status_code=409,
        )
    reason = str(data.get("motivo") or "").strip() or "Retorno posterior de parte retenida"
    evidence = str(data.get("evidencia") or "").strip()[:500] or None
    unit.intencion = "RETORNO"
    unit.version += 1
    session.add(ScmEvento(
        aggregate_type="UNIDAD_FISICA_KG",
        aggregate_id=str(unit.id),
        tipo="KG_INTENCION_PERMANECE_A_RETORNO",
        actor_id=actor.id,
        actor_snapshot=actor_snapshot(actor),
        motivo=reason,
        before_json={"intencion": "PERMANECE"},
        after_json={"intencion": "RETORNO", "evidencia": evidence},
        operation_id=operation.operation_id,
    ))
    session.flush()
    payload = {"unit": unit.to_dict(), "operation_id": str(operation.operation_id)}
    _complete(operation, payload)
    session.commit()
    return payload


def _lock_unit_custody(session, unit):
    """Lock article, root and all descendants in one deterministic order."""
    root_id = unit.unidad_raiz_id or unit.id
    session.scalar(select(ScmArticulo).where(
        ScmArticulo.id == unit.articulo_scm_id
    ).with_for_update().execution_options(populate_existing=True))
    locked = session.scalars(select(ScmUnidadFisicaKg).where(
        or_(ScmUnidadFisicaKg.id == root_id, ScmUnidadFisicaKg.unidad_raiz_id == root_id)
    ).order_by(ScmUnidadFisicaKg.id).with_for_update().execution_options(populate_existing=True)).all()
    return next((candidate for candidate in locked if candidate.id == unit.id), unit)


def _labels_payload(session, unit):
    label = session.scalar(select(ScmEtiquetaUnidadKg).where(ScmEtiquetaUnidadKg.unidad_id == unit.id).order_by(ScmEtiquetaUnidadKg.version.desc()))
    return {
        "id": str(label.id) if label else None, "public_id": str(label.public_id) if label else None,
        "job_id": label.print_job_id if label else None, "payload_hash": label.payload_hash if label else None,
        "qr_value": (label.payload_json or {}).get("qr_value") if label else None,
        "estado": label.estado if label else None,
    }


def _delivery_payload(session, retiro):
    delivered = sum((Decimal(item.neto_entregado_kg) for item in retiro.items), Decimal("0"))
    unit_ids = []
    pending_units = [item.unidad for item in retiro.items]
    seen_units = set()
    while pending_units:
        current = pending_units.pop()
        if current is None or current.id in seen_units:
            continue
        seen_units.add(current.id)
        unit_ids.append(current.id)
        pending_units.extend(current.hijas)
    return_measurements = select(ScmMedicionUnidadKg.id).where(
        ScmMedicionUnidadKg.retiro_id == retiro.id,
        ScmMedicionUnidadKg.unidad_id.in_(unit_ids),
    ) if unit_ids else select(ScmMedicionUnidadKg.id).where(False)
    returned_movements = select(ScmMovimientoInventarioKg.id).where(
        ScmMovimientoInventarioKg.medicion_unidad_kg_id.in_(return_measurements)
    )
    returned = session.scalar(select(func.coalesce(func.sum(ScmExistenciaMangaKg.cantidad_fisica_kg), 0)).where(
        ScmExistenciaMangaKg.unidad_fisica_kg_id.in_(unit_ids),
        ScmExistenciaMangaKg.origen_tipo == "RETORNO",
        ScmExistenciaMangaKg.movimiento_ingreso_id.in_(returned_movements),
    )) if unit_ids else Decimal("0")
    measured = session.scalar(select(func.coalesce(func.sum(ScmMedicionUnidadKg.neto_kg), 0)).where(
        ScmMedicionUnidadKg.unidad_id.in_(unit_ids),
        ScmMedicionUnidadKg.intencion == "RETORNO",
        ScmMedicionUnidadKg.retiro_id == retiro.id,
    )) if unit_ids else Decimal("0")
    retained = session.scalar(select(func.coalesce(func.sum(ScmMedicionUnidadKg.neto_kg), 0)).where(
        ScmMedicionUnidadKg.unidad_id.in_(unit_ids),
        ScmMedicionUnidadKg.intencion == "DIVISION",
        ScmMedicionUnidadKg.retiro_id == retiro.id,
    )) if unit_ids else Decimal("0")
    returned = Decimal(returned or 0); measured = Decimal(measured or 0); retained = Decimal(retained or 0)
    pending_return = max(Decimal("0"), measured - returned)
    unverified = max(Decimal("0"), delivered - returned - pending_return - retained)
    created_at = retiro.created_at
    if created_at is not None and created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    return {
        "id": str(retiro.id), "codigo": retiro.codigo, "estado": retiro.estado,
        "created_at": created_at.astimezone(timezone.utc).isoformat() if created_at else None,
        "kg_entregado": f"{delivered:.3f}", "kg_retornado_recibido": f"{returned:.3f}",
        "kg_retorno_verificado_pendiente": f"{pending_return:.3f}", "kg_retenido_verificado": f"{retained:.3f}",
        "kg_sin_verificar_clasificar": f"{unverified:.3f}",
        "documento_destino_tipo": retiro.documento_destino_tipo, "documento_destino_id": retiro.documento_destino_id,
        "almacen_responsable_id": str(retiro.almacen_responsable_id) if retiro.almacen_responsable_id else None,
        "tenedor_fisico_id": retiro.tenedor_fisico_id, "motivo_operativo": retiro.motivo_operativo,
        "items": [{"id": str(item.id), "unidad": item.unidad.to_dict(), "neto_entregado_kg": f"{Decimal(item.neto_entregado_kg):.3f}"} for item in retiro.items],
    }


def resolve_kg_return(session, *, actor_id, code, operation_id=None):
    actor = load_actor(session, actor_id, capability="ABASTECIMIENTO_VER")
    unit = _unit_by_code(session, code, actor=actor)
    if unit is None:
        raise ScmServiceError("KG_UNIT_NOT_FOUND", "La identidad KG no existe.", status_code=404)
    _scope_unit(session, actor, unit)
    if unit.estado == "HISTORICA":
        children = [child.to_dict() for child in unit.hijas if child.estado == "ACTIVA"]
        raise ScmServiceError("KG_UNIT_HISTORICAL", "La identidad es histórica; usa una hija vigente.", status_code=409, details={"unit": unit.to_dict(), "hijas": children})
    retiro_item = _current_retiro_item(session, unit)
    retiro = retiro_item.retiro if retiro_item else None
    measurement_context = {"modo_lectura": getattr(unit, "modo_lectura", None), "tara_contexto": getattr(unit, "tara_contexto_json", None)}
    reservation = session.scalar(select(ScmReservaUnidadKg).where(
        ScmReservaUnidadKg.unidad_id == unit.id, ScmReservaUnidadKg.estado == "ACTIVA"
    ))
    measurement = session.get(ScmMedicionUnidadKg, unit.medicion_vigente_id) if unit.medicion_vigente_id else None
    return_locations = []
    for location in session.scalars(select(ScmUbicacionInventario).where(
        ScmUbicacionInventario.activo.is_(True),
        ScmUbicacionInventario.permite_saldo_libre.is_(True),
    ).order_by(ScmUbicacionInventario.codigo)).all():
        try:
            _assert_kg_location_scope(session, actor_id=actor.id, location=location, article_class=unit.articulo.clase)
        except ScmServiceError:
            continue
        return_locations.append(location.to_dict())
    return {"unit": unit.to_dict(), "retiro": _delivery_payload(session, retiro) if retiro else None,
            "expected_unit_source": {"unit_id": str(unit.id), "version": unit.version, "root_id": str(unit.unidad_raiz_id or unit.id), "source_hash": _hash([str(unit.id), unit.version])},
            "expected_unit_source_nonce": _hash([str(unit.id), unit.version, str(unit.public_id)])[:32],
            "measurement_context": measurement_context, "reservation": {"id": str(reservation.id), "estado": reservation.estado, "cantidad_snapshot_kg": f"{Decimal(reservation.cantidad_snapshot_kg):.3f}"} if reservation else None,
            "measurement": {"id": str(measurement.id), "neto_kg": f"{Decimal(measurement.neto_kg):.3f}", "intencion": measurement.intencion} if measurement else None,
            "can_capture": bool(measurement_context["modo_lectura"]) and measurement is None,
            "return_locations": return_locations, "label": _labels_payload(session, unit)}


def _outgoing_identity_dto(session, unit):
    existence = session.get(ScmExistenciaMangaKg, unit.recepcion_vigente_id) if unit.recepcion_vigente_id else None
    mesa_receipt = getattr(existence, "resuelta_por", None) == "MESA_INVENTARIO"
    original = None
    if existence is None or existence.manga_id is None:
        original = session.get(ScmExistenciaMangaKg, unit.existencia_manga_kg_id) if unit.existencia_manga_kg_id else None
        mesa_receipt = mesa_receipt or getattr(original, "resuelta_por", None) == "MESA_INVENTARIO"
        if original is not None and original.manga_id is not None and original.estado_logistico != "REVERSADA":
            existence = original
    if existence is None or existence.manga_id is None:
        existence = session.scalar(select(ScmExistenciaMangaKg).where(
            ScmExistenciaMangaKg.unidad_fisica_kg_id == unit.id,
            ScmExistenciaMangaKg.manga_id.is_not(None),
            ScmExistenciaMangaKg.estado_logistico != "REVERSADA",
        ).order_by(
            case((ScmExistenciaMangaKg.origen_tipo == "PRODUCCION", 0), else_=1),
            ScmExistenciaMangaKg.recibida_at.asc(), ScmExistenciaMangaKg.id.asc(),
        ).limit(1))
    manga = existence.manga if existence is not None else None
    work = effective_work(manga) if manga is not None else None
    operation = getattr(work, "orden_operacion", None)
    order = getattr(work, "orden_trabajo", None) if work is not None else None
    order = order or getattr(manga, "ot", None)
    article = unit.articulo
    piece_variant = getattr(getattr(article, "pieza_color", None), "pieza_color", None)
    piece = getattr(piece_variant, "pieza_rel", None)
    color = _weighing_color_identity(manga, work) if manga is not None else None
    if color is None and getattr(manga, "color_snapshot", None):
        color = {"id": None, "nombre": manga.color_snapshot, "hex": None, "base": None, "familia": None}
    # Mesa inventory receipts have no production manga.  Keep this fallback
    # scoped to durable Mesa evidence; a production manga with no historical
    # color must remain unclassified rather than inheriting the article color.
    mesa_receipt = mesa_receipt or (
        manga is None and str(getattr(unit, "codigo", "")).startswith("INV-MESA-")
    )
    if color is None and manga is None and mesa_receipt:
        _, _, catalog_identity = _mesa_catalog_identity(article)
        color = catalog_identity
    return {
        "of": getattr(operation, "codigo", None),
        "ot": getattr(order, "codigo_ot", None),
        "m": getattr(manga, "codigo", None),
        "pieza": {
            "codigo": getattr(manga, "pieza_color_sku_snapshot", None)
            or getattr(piece_variant, "sku", None)
            or getattr(article, "codigo", None),
            "nombre": getattr(piece, "nombre", None) or getattr(article, "nombre", None),
        },
        "color": color,
    }


def _outgoing_unit_dto(session, unit):
    article = unit.articulo
    return {
        "id": str(unit.id),
        "public_id": str(unit.public_id),
        "codigo": unit.codigo,
        "version": unit.version,
        "estado": unit.estado,
        "estado_logistico": unit.estado_logistico,
        "estado_calidad": unit.estado_calidad,
        "kg_entregado": _decimal(unit.kg_entregado),
        "kg_verificados": _decimal(unit.kg_verificados),
        "articulo": {
            "id": article.id,
            "codigo": article.codigo,
            "nombre": article.nombre,
            "clase": article.clase,
        } if article is not None else None,
        "identidad": _outgoing_identity_dto(session, unit),
    }


def _assert_outgoing_capabilities(actor):
    if not (actor.tiene_capacidad("PICKING_PREPARAR") and actor.tiene_capacidad("PICKING_DESPACHAR")):
        raise ScmServiceError(
            "CAPABILITY_REQUIRED",
            "El actor requiere PICKING_PREPARAR y PICKING_DESPACHAR.",
            status_code=403,
            details={"capabilities_all": ["PICKING_PREPARAR", "PICKING_DESPACHAR"]},
        )


def _resolve_kg_outgoing_for_actor(session, *, actor, code, scope=None, prefetched=None):
    unit = _unit_by_code(session, code, actor=actor, scope=scope, prefetched=prefetched)
    if unit is None:
        raise ScmServiceError("KG_UNIT_NOT_FOUND", "La identidad KG no existe.", status_code=404)
    _scope_unit(session, actor, unit, scope=scope)
    if unit.estado == "HISTORICA":
        raise ScmServiceError(
            "KG_UNIT_HISTORICAL",
            "La identidad es hist�rica; usa una hija vigente.",
            status_code=409,
        )
    if unit.estado != "ACTIVA":
        raise ScmServiceError(
            "KG_UNIT_COMPETING_OPERATION",
            "La identidad no est� vigente para retiro.",
            status_code=409,
        )
    return {"unit": _outgoing_unit_dto(session, unit)}


def resolve_kg_outgoing(session, *, actor_id, code):
    """Resolve a scan for the direct Armado flow without return details."""
    actor = load_actor(session, actor_id)
    _assert_outgoing_capabilities(actor)
    return _resolve_kg_outgoing_for_actor(session, actor=actor, code=code)


def _prefetch_kg_outgoing_codes(session, codes):
    """Load common direct/OF/QR identity rows once for a validation batch."""
    values = {code.strip() for code in codes}
    direct_values = {
        value for value in values
        if not value.lstrip().startswith("{")
        and not _PLAIN_MANGA_CODE.fullmatch(value)
    }
    unit_by_code = {
        unit.codigo: unit for unit in session.scalars(
            select(ScmUnidadFisicaKg).where(ScmUnidadFisicaKg.codigo.in_(direct_values))
        ).all()
    } if direct_values else {}

    label_ids = set()
    for value in values:
        try:
            decoded = json.loads(value)
            if isinstance(decoded, dict) and decoded.get("v") == 1:
                label_ids.add(UUID(str(decoded.get("label_id"))))
        except (ValueError, TypeError, json.JSONDecodeError):
            continue

    unit_labels = session.scalars(
        select(ScmEtiquetaUnidadKg).where(ScmEtiquetaUnidadKg.public_id.in_(label_ids))
    ).all() if label_ids else []
    manga_labels = session.scalars(
        select(ScmEtiquetaManga).where(ScmEtiquetaManga.public_id.in_(label_ids))
    ).all() if label_ids else []
    manga_codes = set()
    for value in values:
        normalized = value.upper()
        if _PLAIN_MANGA_CODE.fullmatch(normalized):
            manga_codes.add(normalized)
        elif normalized.startswith("KG-") and _PLAIN_MANGA_CODE.fullmatch(normalized[3:]):
            manga_codes.add(normalized[3:])
    mangas = session.scalars(
        select(ScmManga).where(ScmManga.codigo.in_(manga_codes))
    ).all() if manga_codes else []
    mangas_by_id = {manga.id: manga for manga in mangas}
    mangas_by_code = {manga.codigo.upper(): manga for manga in mangas}
    manga_ids = {manga.id for manga in mangas} | {label.manga_id for label in manga_labels}

    prepesaje_labels = session.scalars(
        select(ScmEtiquetaManga).where(
            ScmEtiquetaManga.manga_id.in_(manga_ids),
            ScmEtiquetaManga.tipo == "PREPESAJE",
        )
    ).all() if manga_ids else []
    # The resolver chooses the highest label version (and latest id on ties).
    prepesaje_by_manga = {}
    for label in prepesaje_labels:
        previous = prepesaje_by_manga.get(label.manga_id)
        if previous is None or (label.version, label.id) > (previous.version, previous.id):
            prepesaje_by_manga[label.manga_id] = label
    manga_ids |= {label.manga_id for label in prepesaje_labels}

    existences = session.scalars(
        select(ScmExistenciaMangaKg).where(
            ScmExistenciaMangaKg.manga_id.in_(manga_ids),
            ScmExistenciaMangaKg.estado_logistico != "REVERSADA",
        )
    ).all() if manga_ids else []
    existence_by_manga = {}
    for existence in existences:
        previous = existence_by_manga.get(existence.manga_id)
        if previous is None or (existence.recibida_at, existence.id) > (previous.recibida_at, previous.id):
            existence_by_manga[existence.manga_id] = existence

    unit_ids = {unit.id for unit in unit_by_code.values()}
    unit_ids.update(label.unidad_id for label in unit_labels)
    unit_ids.update(
        existence.unidad_fisica_kg_id for existence in existence_by_manga.values()
        if existence.unidad_fisica_kg_id is not None
    )
    public_ids = set()
    for value in values:
        if value.lstrip().startswith("{"):
            continue
        try:
            parsed_public_id = UUID(value)
        except (ValueError, TypeError):
            continue
        public_ids.add(parsed_public_id)
    units = session.scalars(
        select(ScmUnidadFisicaKg).options(
            selectinload(ScmUnidadFisicaKg.articulo)
            .selectinload(ScmArticulo.pieza_color)
            .selectinload(ScmArticuloPiezaColor.pieza_color)
            .selectinload(PiezaColor.color_produccion_rel)
            .selectinload(ColorProduccion.color_base_rel)
        ).options(
            selectinload(ScmUnidadFisicaKg.articulo)
            .selectinload(ScmArticulo.pieza_color)
            .selectinload(ScmArticuloPiezaColor.pieza_color)
            .selectinload(PiezaColor.color_produccion_rel)
            .selectinload(ColorProduccion.familia_color_rel)
        ).where(
            or_(ScmUnidadFisicaKg.id.in_(unit_ids), ScmUnidadFisicaKg.public_id.in_(public_ids))
            if unit_ids and public_ids else (
                ScmUnidadFisicaKg.id.in_(unit_ids) if unit_ids else ScmUnidadFisicaKg.public_id.in_(public_ids)
            )
        )
    ).all() if unit_ids or public_ids else []
    units_by_id = {unit.id: unit for unit in units}
    units_by_id.update({unit.id: unit for unit in unit_by_code.values()})
    all_unit_labels = session.scalars(
        select(ScmEtiquetaUnidadKg).where(ScmEtiquetaUnidadKg.unidad_id.in_(unit_ids))
    ).all() if unit_ids else []
    current_unit_label_by_unit = {}
    for label in all_unit_labels:
        previous = current_unit_label_by_unit.get(label.unidad_id)
        if previous is None or (label.version, label.id) > (previous.version, previous.id):
            current_unit_label_by_unit[label.unidad_id] = label

    missing_manga_ids = {
        label.manga_id for label in manga_labels
        if label.manga_id not in mangas_by_id
    }
    if missing_manga_ids:
        mangas_by_id.update({manga.id: manga for manga in session.scalars(
            select(ScmManga).where(ScmManga.id.in_(missing_manga_ids))
        ).all()})
    return {
        "units_by_code": unit_by_code,
        "units_by_id": units_by_id,
        "units_by_public": {unit.public_id: unit for unit in units if unit.public_id in public_ids},
        "unit_labels_by_public": {label.public_id: label for label in unit_labels},
        "current_unit_label_by_unit": current_unit_label_by_unit,
        "manga_labels_by_public": {label.public_id: label for label in manga_labels},
        "mangas_by_id": mangas_by_id,
        "mangas_by_code": mangas_by_code,
        "prepesaje_by_manga": prepesaje_by_manga,
        "existence_by_manga": existence_by_manga,
    }


def validate_kg_outgoing_batch(session, *, actor_id, codes):
    """Validate up to 500 direct-Armado scans in one read-only request."""
    actor = load_actor(session, actor_id)
    _assert_outgoing_capabilities(actor)
    if not isinstance(codes, list) or not codes:
        raise ScmServiceError(
            "CODIGOS_REQUIRED",
            "codigos debe contener al menos un código.",
            status_code=400,
        )
    if len(codes) > 500:
        raise ScmServiceError(
            "CODIGOS_TOO_MANY",
            "codigos no puede contener más de 500 códigos.",
            status_code=422,
        )
    for index, code in enumerate(codes):
        if not isinstance(code, str):
            raise ScmServiceError(
                "CODIGO_INVALIDO",
                "Cada código debe ser texto.",
                status_code=400,
                details={"index": index},
            )

    from app.services.scm_warehouse_scope_service import warehouse_scope
    scope = warehouse_scope(session, actor_id=actor.id, actor=actor)

    prefetched = _prefetch_kg_outgoing_codes(session, codes)

    # Duplicate scans are common on readers. Reuse both successful and failed
    # outcomes while keeping every response row independent to its caller.
    resolved_by_code = {}
    items = []
    for code in codes:
        cache_key = code.strip()
        cached = resolved_by_code.get(cache_key)
        if cached is not None:
            items.append(copy.deepcopy(cached))
            continue
        try:
            item = {"ok": True, **_resolve_kg_outgoing_for_actor(
                session, actor=actor, code=code, scope=scope, prefetched=prefetched
            )}
        except ScmServiceError as error:
            item = {
                "ok": False,
                "error": {"code": error.code, "message": error.message},
            }
        resolved_by_code[cache_key] = item
        items.append(copy.deepcopy(item))
    return {"items": items}


def reserve_kg_unit(session, *, actor_id, unit_id, operation_id, data):
    assert_custody_enabled()
    actor = load_actor(session, actor_id, capability="PICKING_PREPARAR")
    reject_unknown_fields(data, allowed={"version", "documento_destino_tipo", "documento_destino_id", "motivo_operativo"})
    acquire_kg_productive_write_lock(session)
    unit = _scope_unit(session, actor, session.scalar(select(ScmUnidadFisicaKg).where(ScmUnidadFisicaKg.id == unit_id)))
    unit = _lock_unit_custody(session, unit)
    version = expected_version(data.get("version")); destination_type = str(data.get("documento_destino_tipo") or "").strip() or None; destination_id = str(data.get("documento_destino_id") or "").strip() or None
    if bool(destination_type) != bool(destination_id):
        raise ScmServiceError("KG_CAUSAL_MISMATCH", "documento_destino_tipo e id deben venir juntos.", status_code=422)
    reason = str(data.get("motivo_operativo") or "").strip() or None
    if not destination_id and not reason:
        raise ScmServiceError("KG_OPERATION_REASON_REQUIRED", "Se requiere motivo operativo si no hay documento destino.", status_code=422)
    operation, replay = _reserve_operation(session, operation_id, f"POST /unidades-kg/{unit_id}/reservas", actor, {"unit_id": str(unit_id), **data})
    if replay is not None:
        _scope_unit(session, actor, unit); return replay
    if unit.version != version: raise ScmServiceError("VERSION_CONFLICT", "La identidad cambió.", status_code=409)
    if unit.estado != "ACTIVA" or unit.estado_calidad not in {"LIBERADA", "SIN_CONTROL"} or unit.estado_logistico not in {"RECIBIDA_ALMACEN", "ALMACENADA_CONTROLADA", "DISPONIBLE_PRODUCCION"}:
        raise ScmServiceError("KG_QUALITY_BLOCKED", "La unidad no está liberada y disponible.", status_code=409)
    if _active_reservation(session, unit.id): raise ScmServiceError("KG_RESERVATION_ALREADY_EXISTS", "La unidad ya tiene una reserva activa.", status_code=409)
    balance = session.scalar(select(ScmSaldoInventarioKg).where(ScmSaldoInventarioKg.id == unit.saldo_id).with_for_update())
    if balance is None:
        raise ScmServiceError("INVENTORY_CONFLICT", "La identidad no tiene saldo disponible.", status_code=409)
    quantity = Decimal(unit.kg_verificados or unit.kg_entregado or 0)
    if Decimal(balance.cantidad_fisica_kg) - Decimal(balance.cantidad_reservada_kg) < quantity:
        raise ScmServiceError("INVENTORY_CONFLICT", "El saldo libre no cubre la reserva KG.", status_code=409)
    balance.cantidad_reservada_kg = Decimal(balance.cantidad_reservada_kg) + quantity; balance.version += 1
    reservation = ScmReservaUnidadKg(unidad_id=unit.id, cantidad_snapshot_kg=quantity, documento_destino_tipo=destination_type, documento_destino_id=destination_id, motivo_operativo=reason, actor_id=actor.id, operation_id=operation.operation_id)
    session.add(reservation); unit.estado_logistico = "RESERVADA"; unit.version += 1; session.flush()
    payload = {"reserva": {"id": str(reservation.id), "unidad_id": str(unit.id), "cantidad_snapshot_kg": f"{quantity:.3f}", "estado": reservation.estado}, "unit": unit.to_dict(), "operation_id": str(operation.operation_id)}
    _complete(operation, payload); session.commit(); return payload


def release_kg_reservation(session, *, actor_id, unit_id, operation_id, data):
    assert_custody_enabled(); actor = load_actor(session, actor_id, capability="PICKING_PREPARAR")
    acquire_kg_productive_write_lock(session)
    unit = _scope_unit(session, actor, session.scalar(select(ScmUnidadFisicaKg).where(ScmUnidadFisicaKg.id == unit_id)))
    unit = _lock_unit_custody(session, unit)
    operation, replay = _reserve_operation(session, operation_id, f"POST /unidades-kg/{unit_id}/reservas/liberar", actor, {"unit_id": str(unit_id), "version": data.get("version")})
    if replay is not None: _scope_unit(session, actor, unit); return replay
    reservation = _active_reservation(session, unit.id)
    if reservation is None: raise ScmServiceError("KG_RESERVATION_NOT_FOUND", "No hay reserva activa.", status_code=404)
    if expected_version(data.get("version")) != unit.version: raise ScmServiceError("VERSION_CONFLICT", "La identidad cambió.", status_code=409)
    balance = session.scalar(select(ScmSaldoInventarioKg).where(ScmSaldoInventarioKg.id == unit.saldo_id).with_for_update())
    if balance is None or Decimal(balance.cantidad_reservada_kg) < Decimal(reservation.cantidad_snapshot_kg):
        raise ScmServiceError("INVENTORY_CONFLICT", "El saldo reservado no es consistente.", status_code=409)
    production_location_code = current_app.config.get("KG_PRODUCTION_LOCATION_CODE", "PRODUCCION_KG")
    restored_state = (
        "DISPONIBLE_PRODUCCION"
        if unit.ubicacion and unit.ubicacion.codigo == production_location_code
        else "RECIBIDA_ALMACEN"
    )
    balance.cantidad_reservada_kg = Decimal(balance.cantidad_reservada_kg) - Decimal(reservation.cantidad_snapshot_kg); balance.version += 1; reservation.estado = "LIBERADA"; reservation.released_at = _now(); unit.estado_logistico = restored_state; unit.version += 1
    payload = {"unit": unit.to_dict(), "reserva": {"id": str(reservation.id), "estado": reservation.estado}, "operation_id": str(operation.operation_id)}; _complete(operation, payload); session.commit(); return payload


def withdraw_kg_unit(session, *, actor_id, unit_id, operation_id, data):
    assert_custody_enabled(); actor = load_actor(session, actor_id, capability="PICKING_DESPACHAR")
    acquire_kg_productive_write_lock(session)
    unit = _scope_unit(session, actor, session.scalar(select(ScmUnidadFisicaKg).where(ScmUnidadFisicaKg.id == unit_id)))
    unit = _lock_unit_custody(session, unit)
    command = {"unit_id": str(unit_id), "version": data.get("version"), "tenedor_fisico_id": data.get("tenedor_fisico_id") or actor.id, "motivo_operativo": data.get("motivo_operativo"), "documento_destino_tipo": data.get("documento_destino_tipo"), "documento_destino_id": data.get("documento_destino_id")}
    operation, replay = _reserve_operation(session, operation_id, f"POST /unidades-kg/{unit_id}/retiro", actor, command)
    if replay is not None: _scope_unit(session, actor, unit); return replay
    reservation = _active_reservation(session, unit.id)
    if reservation is None: raise ScmServiceError("KG_RESERVATION_REQUIRED", "El retiro requiere una reserva activa.", status_code=409)
    command["documento_destino_tipo"] = command["documento_destino_tipo"] or reservation.documento_destino_tipo
    command["documento_destino_id"] = command["documento_destino_id"] or reservation.documento_destino_id
    if not command["documento_destino_id"] and not str(command["motivo_operativo"] or reservation.motivo_operativo or "").strip(): raise ScmServiceError("KG_OPERATION_REASON_REQUIRED", "Se requiere motivo operativo.", status_code=422)
    if expected_version(data.get("version")) != unit.version: raise ScmServiceError("VERSION_CONFLICT", "La identidad cambió.", status_code=409)
    quantity = Decimal(unit.kg_verificados or reservation.cantidad_snapshot_kg); balance = session.scalar(select(ScmSaldoInventarioKg).where(ScmSaldoInventarioKg.id == unit.saldo_id).with_for_update())
    if balance is None or Decimal(balance.cantidad_fisica_kg) < quantity or Decimal(balance.cantidad_reservada_kg) < quantity: raise ScmServiceError("INVENTORY_CONFLICT", "El saldo KG no cubre el retiro.", status_code=409)
    balance.cantidad_fisica_kg = Decimal(balance.cantidad_fisica_kg) - quantity; balance.cantidad_reservada_kg = Decimal(balance.cantidad_reservada_kg) - quantity; balance.cantidad_retirada_kg = Decimal(balance.cantidad_retirada_kg or 0) + quantity; balance.version += 1
    retiro = ScmRetiroArmadoKg(codigo=f"RET-KG-{str(operation.operation_id)[:8].upper()}", documento_destino_tipo=command["documento_destino_tipo"], documento_destino_id=command["documento_destino_id"], almacen_responsable_id=unit.almacen_responsable_id, actor_id=actor.id, tenedor_fisico_id=command["tenedor_fisico_id"], motivo_operativo=command["motivo_operativo"] or reservation.motivo_operativo, operation_id=operation.operation_id)
    session.add(retiro); session.flush()
    movement = ScmMovimientoInventarioKg(saldo_id=balance.id, tipo="RETIRO_ARMADO", cantidad_delta_kg=-quantity, saldo_fisico_resultante_kg=balance.cantidad_fisica_kg, motivo="Retiro completo para Armado", referencia_tipo="RETIRO_ARMADO_KG", referencia_id=str(retiro.id), actor_id=actor.id, operation_id=operation.operation_id, projection_sha256=_hash([str(unit.id), str(operation.operation_id)]), peso_neto_snapshot_kg=quantity, pesada_at_snapshot=_now(), fuente_tipo="CUSTODIA")
    session.add(movement); session.flush()
    retiro.items.append(ScmRetiroArmadoKgItem(unidad_id=unit.id, reserva_id=reservation.id, neto_entregado_kg=quantity, movimiento_id=movement.id)); reservation.estado = "RETIRADA"; unit.kg_entregado = quantity; unit.kg_verificados = None; unit.kg_verificados_at = None; unit.medicion_vigente_id = None; unit.recepcion_vigente_id = None; unit.estado_logistico = "RETIRADA_ARMADO"; unit.saldo_id = None; unit.ubicacion_id = None; unit.version += 1; session.flush()
    payload = {"retiro": _delivery_payload(session, retiro), "operation_id": str(operation.operation_id)}; _complete(operation, payload, 201); session.commit(); return payload


def _batch_child_operation(session, *, operation_id, actor, endpoint, command):
    """Create an audit operation used by one causal child of a batch.

    The public idempotency key belongs to the batch operation.  The inventory
    movement and the retiro each have a uniqueness constraint on operation_id,
    so they receive deterministic child keys while remaining in the same
    transaction as the root operation.
    """
    operation = ScmOperacion(
        operation_id=operation_id,
        endpoint=endpoint,
        actor_id=actor.id,
        request_sha256=_hash({"endpoint": endpoint, "actor_id": actor.id, "data": command}),
    )
    session.add(operation)
    session.flush()
    return operation


def _assert_batch_response_scope(session, actor, response):
    """Re-check scope before returning an idempotent batch response."""
    for retiro in response.get("retiros", []) if isinstance(response, dict) else []:
        for item in retiro.get("items", []):
            unit_data = item.get("unidad") or {}
            unit_id = unit_data.get("id")
            if not unit_id:
                raise ScmServiceError("KG_OPERATION_NOT_FOUND", "La operación de lote no existe.", status_code=404)
            unit = session.get(ScmUnidadFisicaKg, _uuid_value(unit_id))
            if unit is None:
                raise ScmServiceError("KG_OPERATION_NOT_FOUND", "La operación de lote no existe.", status_code=404)
            _scope_unit(session, actor, unit)


def withdraw_kg_batch(session, *, actor_id, operation_id, data):
    """Withdraw complete KG identities directly to Armado in one commit.

    Reservation rows are intentionally created and consumed inside this
    transaction.  They are never exposed as an idle operational state.
    """
    assert_custody_enabled()
    actor = load_actor(session, actor_id, capability="PICKING_PREPARAR")
    load_actor(session, actor_id, capability="PICKING_DESPACHAR")
    reject_unknown_fields(data, allowed={
        "items", "motivo_operativo", "tenedor_fisico_id",
        "documento_destino_tipo", "documento_destino_id",
    })
    raw_items = data.get("items")
    if not isinstance(raw_items, list) or not raw_items:
        raise ScmServiceError("ITEMS_REQUIRED", "El lote requiere al menos una unidad.", status_code=400)
    if len(raw_items) > 500:
        raise ScmServiceError("ITEMS_TOO_MANY", "El lote supera el máximo de unidades permitido.", status_code=422)
    destination_type = str(data.get("documento_destino_tipo") or "").strip() or None
    destination_id = str(data.get("documento_destino_id") or "").strip() or None
    if bool(destination_type) != bool(destination_id):
        raise ScmServiceError("KG_CAUSAL_MISMATCH", "documento_destino_tipo e id deben venir juntos.", status_code=422)
    reason = str(data.get("motivo_operativo") or "").strip() or None
    if not destination_id and not reason:
        raise ScmServiceError("KG_OPERATION_REASON_REQUIRED", "Se requiere motivo operativo si no hay documento destino.", status_code=422)
    holder_id = data.get("tenedor_fisico_id")
    if isinstance(holder_id, bool) or not isinstance(holder_id, int) or holder_id <= 0:
        raise ScmServiceError("TENEDOR_FISICO_REQUIRED", "tenedor_fisico_id debe identificar un trabajador activo.", status_code=422)
    holder = load_actor(session, holder_id)

    normalized_items = []
    seen = {}
    for index, raw in enumerate(raw_items):
        if not isinstance(raw, dict):
            raise ScmServiceError("ITEM_INVALID", "Cada item debe ser un objeto JSON.", status_code=400, details={"index": index})
        reject_unknown_fields(raw, allowed={"unit_id", "version"})
        unit_id = _uuid_value(raw.get("unit_id"))
        version = expected_version(raw.get("version"))
        previous = seen.get(unit_id)
        if previous is not None:
            if previous != version:
                raise ScmServiceError("DUPLICATE_UNIT", "La unidad aparece más de una vez con versiones distintas.", status_code=422, details={"unit_id": str(unit_id)})
            continue
        seen[unit_id] = version
        normalized_items.append({"unit_id": str(unit_id), "version": version})

    command = {
        "items": normalized_items,
        "motivo_operativo": reason,
        "tenedor_fisico_id": holder.id,
        "documento_destino_tipo": destination_type,
        "documento_destino_id": destination_id,
    }
    endpoint = "POST /retiros-armado-kg/lotes"
    acquire_kg_productive_write_lock(session)
    _begin_batch_transaction(session)
    operation, replay = _reserve_operation(session, operation_id, endpoint, actor, command)
    if replay is not None:
        _assert_batch_response_scope(session, actor, replay)
        return replay

    try:
        ids = [UUID(item["unit_id"]) for item in normalized_items]
        locked_units = session.scalars(select(ScmUnidadFisicaKg).where(
            ScmUnidadFisicaKg.id.in_(ids)
        ).order_by(ScmUnidadFisicaKg.id).with_for_update().execution_options(populate_existing=True)).all()
        by_id = {unit.id: unit for unit in locked_units}
        if len(by_id) != len(ids):
            missing = next(unit_id for unit_id in ids if unit_id not in by_id)
            raise ScmServiceError("KG_UNIT_NOT_FOUND", "La identidad KG no existe.", status_code=404, details={"unit_id": str(missing)})

        # Lock each causal family in UUID order.  The advisory lock above
        # serializes this endpoint with existing KG writers; the row locks
        # protect callers that only use the database transaction.
        units = [_lock_unit_custody(session, by_id[unit_id]) for unit_id in sorted(ids, key=str)]
        units_by_id = {unit.id: unit for unit in units}
        warehouses = set()
        prepared = []
        required_by_balance = {}
        for item in normalized_items:
            unit = units_by_id[UUID(item["unit_id"])]
            _scope_unit(session, actor, unit)
            if unit.almacen_responsable_id is None:
                raise ScmServiceError("WAREHOUSE_SCOPE_REQUIRED", "La identidad no tiene almacén responsable vigente.", status_code=409)
            warehouses.add(unit.almacen_responsable_id)
            if unit.version != item["version"]:
                raise ScmServiceError("VERSION_CONFLICT", "La identidad cambió desde la última lectura.", status_code=409, details={"unit_id": str(unit.id)})
            if unit.estado != "ACTIVA":
                raise ScmServiceError("KG_UNIT_COMPETING_OPERATION", "La identidad no está vigente para retiro.", status_code=409, details={"unit_id": str(unit.id)})
            if unit.estado_calidad not in {"LIBERADA", "SIN_CONTROL"}:
                raise ScmServiceError("KG_QUALITY_BLOCKED", "La unidad no está liberada y disponible.", status_code=409, details={"unit_id": str(unit.id)})
            if unit.estado_logistico not in {"RECIBIDA_ALMACEN", "ALMACENADA_CONTROLADA", "DISPONIBLE_PRODUCCION"}:
                raise ScmServiceError("KG_UNIT_COMPETING_OPERATION", "La unidad no está disponible para retiro completo.", status_code=409, details={"unit_id": str(unit.id)})
            if _active_reservation(session, unit.id) is not None:
                raise ScmServiceError("KG_RESERVATION_ALREADY_EXISTS", "La unidad ya tiene una reserva activa.", status_code=409, details={"unit_id": str(unit.id)})
            quantity = Decimal(unit.kg_verificados or unit.kg_entregado or 0)
            if not quantity.is_finite() or quantity <= 0:
                raise ScmServiceError("KG_UNIT_INCOMPLETE", "La unidad no tiene un peso completo disponible para retiro.", status_code=409, details={"unit_id": str(unit.id)})
            balance = session.scalar(select(ScmSaldoInventarioKg).where(
                ScmSaldoInventarioKg.id == unit.saldo_id
            ).with_for_update().execution_options(populate_existing=True))
            if (
                balance is None
                or balance.articulo_scm_id != unit.articulo_scm_id
                or balance.ubicacion_id != unit.ubicacion_id
                or unit.almacen_responsable_id != getattr(balance.ubicacion, "almacen_id", None)
            ):
                raise ScmServiceError("INVENTORY_CONFLICT", "La identidad no tiene un saldo KG vigente.", status_code=409, details={"unit_id": str(unit.id)})
            _assert_kg_location_scope(
                session,
                actor_id=actor.id,
                location=balance.ubicacion,
                article_class=unit.articulo.clase,
            )
            free = Decimal(balance.cantidad_fisica_kg) - Decimal(balance.cantidad_reservada_kg) - Decimal(balance.cantidad_no_disponible_kg)
            if free < quantity:
                raise ScmServiceError("INVENTORY_CONFLICT", "El saldo libre no cubre el retiro KG.", status_code=409, details={"unit_id": str(unit.id)})
            prepared.append((unit, balance, quantity))
            required_by_balance[balance.id] = required_by_balance.get(balance.id, (balance, Decimal("0")))
            required_by_balance[balance.id] = (balance, required_by_balance[balance.id][1] + quantity)
        for balance, required in required_by_balance.values():
            free = Decimal(balance.cantidad_fisica_kg) - Decimal(balance.cantidad_reservada_kg) - Decimal(balance.cantidad_no_disponible_kg)
            if free < required:
                raise ScmServiceError("INVENTORY_CONFLICT", "El saldo libre no cubre el retiro KG completo del lote.", status_code=409)
        if len(warehouses) != 1:
            raise ScmServiceError("WAREHOUSE_MISMATCH", "Todas las unidades deben pertenecer al mismo almacén responsable.", status_code=409)

        retiros = []
        total = Decimal("0")
        for unit, balance, quantity in prepared:
            reserve_operation_id = uuid5(operation_id, f"reserve:{unit.id}")
            retiro_operation_id = uuid5(operation_id, f"retiro:{unit.id}")
            movement_operation_id = uuid5(operation_id, f"movement:{unit.id}")
            reservation_operation = _batch_child_operation(
                session, operation_id=reserve_operation_id, actor=actor,
                endpoint=f"POST /unidades-kg/{unit.id}/reservas",
                command={"unit_id": str(unit.id), **command},
            )
            retiro_operation = _batch_child_operation(
                session, operation_id=retiro_operation_id, actor=actor,
                endpoint=f"POST /unidades-kg/{unit.id}/retiro",
                command={"unit_id": str(unit.id), **command},
            )
            movement_operation = _batch_child_operation(
                session, operation_id=movement_operation_id, actor=actor,
                endpoint=f"POST /unidades-kg/{unit.id}/retiro/movimiento",
                command={"unit_id": str(unit.id), **command},
            )
            reservation = ScmReservaUnidadKg(
                unidad_id=unit.id, cantidad_snapshot_kg=quantity,
                documento_destino_tipo=destination_type,
                documento_destino_id=destination_id,
                motivo_operativo=reason, actor_id=actor.id,
                operation_id=reservation_operation.operation_id,
                estado="RETIRADA",
            )
            session.add(reservation)
            balance.cantidad_fisica_kg = Decimal(balance.cantidad_fisica_kg) - quantity
            balance.cantidad_retirada_kg = Decimal(balance.cantidad_retirada_kg or 0) + quantity
            balance.version += 1
            retiro = ScmRetiroArmadoKg(
                codigo=f"RET-KG-{str(retiro_operation.operation_id)[:8].upper()}",
                documento_destino_tipo=destination_type,
                documento_destino_id=destination_id,
                almacen_responsable_id=unit.almacen_responsable_id,
                actor_id=actor.id, tenedor_fisico_id=holder.id,
                motivo_operativo=reason, operation_id=retiro_operation.operation_id,
            )
            session.add(retiro)
            session.flush()
            movement = ScmMovimientoInventarioKg(
                saldo_id=balance.id, tipo="RETIRO_ARMADO",
                cantidad_delta_kg=-quantity,
                saldo_fisico_resultante_kg=balance.cantidad_fisica_kg,
                motivo="Retiro directo por lote para Armado",
                referencia_tipo="RETIRO_ARMADO_KG", referencia_id=str(retiro.id),
                actor_id=actor.id, operation_id=movement_operation.operation_id,
                projection_sha256=_hash([str(unit.id), str(operation_id)]),
                peso_neto_snapshot_kg=quantity, pesada_at_snapshot=_now(),
                fuente_tipo="CUSTODIA",
            )
            session.add(movement)
            session.flush()
            retiro.items.append(ScmRetiroArmadoKgItem(
                unidad_id=unit.id, reserva_id=reservation.id,
                neto_entregado_kg=quantity, movimiento_id=movement.id,
            ))
            reservation_operation.response_json = {"operation_id": str(reserve_operation_id), "estado": "RETIRADA", "unidad_id": str(unit.id)}
            reservation_operation.estado_http = 201
            movement_operation.response_json = {"operation_id": str(movement_operation_id), "movimiento_id": str(movement.id)}
            movement_operation.estado_http = 201
            unit.kg_entregado = quantity
            unit.kg_verificados = None
            unit.kg_verificados_at = None
            unit.medicion_vigente_id = None
            unit.recepcion_vigente_id = None
            unit.estado_logistico = "RETIRADA_ARMADO"
            unit.saldo_id = None
            unit.ubicacion_id = None
            unit.tenedor_fisico_id = holder.id
            unit.version += 1
            session.flush()
            retiro_payload = _delivery_payload(session, retiro)
            retiro_operation.response_json = {"retiro": retiro_payload, "operation_id": str(retiro_operation_id)}
            retiro_operation.estado_http = 201
            session.add(ScmEvento(
                aggregate_type="RETIRO_ARMADO_KG", aggregate_id=str(retiro.id),
                tipo="KG_RETIRO_DIRECTO_LOTE", actor_id=actor.id,
                actor_snapshot=actor_snapshot(actor), motivo=reason,
                after_json=retiro_payload, operation_id=operation.operation_id,
            ))
            retiros.append(retiro_payload)
            total += quantity

        response = {
            "operation_id": str(operation.operation_id),
            "retiros": retiros,
            "cantidad_unidades": len(retiros),
            "total_kg": f"{total:.3f}",
        }
        _complete(operation, response, 201)
        session.commit()
        return response
    except Exception:
        session.rollback()
        raise


def get_kg_withdrawal_batch(session, *, actor_id, operation_id):
    """Recover a completed or pending batch for its owning actor."""
    actor = load_actor(session, actor_id)
    operation = session.get(ScmOperacion, operation_id)
    if operation is None or operation.endpoint != "POST /retiros-armado-kg/lotes":
        raise ScmServiceError("KG_OPERATION_NOT_FOUND", "La operación de lote no existe.", status_code=404)
    if operation.actor_id != actor.id:
        raise ScmServiceError("KG_OPERATION_NOT_FOUND", "La operación de lote no existe.", status_code=404)
    if operation.response_json is not None:
        _assert_batch_response_scope(session, actor, operation.response_json)
        return copy.deepcopy(operation.response_json)
    event_ids = session.scalars(select(ScmEvento.aggregate_id).where(
        ScmEvento.operation_id == operation.operation_id,
        ScmEvento.aggregate_type == "RETIRO_ARMADO_KG",
    )).all()
    retiros = []
    for raw_id in event_ids:
        try:
            retiro_id = UUID(str(raw_id))
        except (TypeError, ValueError):
            continue
        retiro = session.get(ScmRetiroArmadoKg, retiro_id)
        if retiro is None:
            continue
        for item in retiro.items:
            _scope_unit(session, actor, item.unidad)
        retiros.append(_delivery_payload(session, retiro))
    for retiro in retiros:
        _assert_batch_response_scope(session, actor, {"retiros": [retiro]})
    raise ScmServiceError(
        "IDEMPOTENCY_OPERATION_INCOMPLETE",
        "La operación de lote aún no tiene resultado recuperable.",
        status_code=409,
    )


def capture_kg_measurement(session, *, actor_id, station_id, unit_id, operation_id, data, snapshot=None):
    assert_custody_enabled()
    from app.services.scm_service_support import load_actor_any
    actor = load_actor_any(session, actor_id, capabilities=("RETORNO_RECIBIR", "ABASTECIMIENTO_DEVOLVER"))
    acquire_kg_productive_write_lock(session)
    unit = session.scalar(select(ScmUnidadFisicaKg).where(ScmUnidadFisicaKg.id == unit_id))
    _scope_unit(session, actor, unit)
    unit = _lock_unit_custody(session, unit)
    reject_unknown_fields(data, allowed={"version", "reading_id", "captured_at_utc", "reading_stable", "modo_lectura", "label_id", "expected_unit_source_nonce", "station_version", "payload_hash", "intencion", "bruto_kg", "tara_kg"})
    if not isinstance(snapshot, dict) or not snapshot.get("reading_id") or not snapshot.get("stable"):
        raise ScmServiceError("SCALE_READING_UNSTABLE", "La estación no entregó una lectura estable.", status_code=409)
    if str(snapshot.get("source") or "").upper() != "SERIAL":
        raise ScmServiceError("SCALE_READING_SOURCE_INVALID", "La lectura debe proceder del lector serial autenticado.", status_code=409)
    if str(snapshot.get("reading_id")) != str(data.get("reading_id")):
        raise ScmServiceError("KG_UNIT_SOURCE_CONFLICT", "La lectura no coincide con la solicitud.", status_code=409)
    operation, replay = _reserve_operation(session, operation_id, "POST /stations/kg-return-readings", actor, {"station_id": station_id, "unit_id": str(unit_id), **data, "snapshot": snapshot})
    if replay is not None:
        _scope_unit(session, actor, unit)
        return replay
    if unit.estado != "ACTIVA" or unit.estado_logistico not in {"RETIRADA_ARMADO", "PENDIENTE_VERIFICACION"}:
        raise ScmServiceError("KG_UNIT_COMPETING_OPERATION", "La identidad no está disponible para medición.", status_code=409)
    if expected_version(data.get("version")) != unit.version:
        raise ScmServiceError("KG_MEASUREMENT_VERSION_CONFLICT", "La identidad cambió.", status_code=409)
    expected_nonce = _hash([str(unit.id), unit.version, str(unit.public_id)])[:32]
    if data.get("expected_unit_source_nonce") != expected_nonce:
        raise ScmServiceError("KG_UNIT_SOURCE_CONFLICT", "El contexto de identidad expiró.", status_code=409)
    label_value = data.get("label_id")
    if not label_value:
        raise ScmServiceError("KG_LABEL_REQUIRED", "La captura requiere la etiqueta resuelta.", status_code=422)
    try:
        label_uuid = UUID(str(label_value))
    except (TypeError, ValueError):
        raise ScmServiceError("KG_LABEL_NOT_FOUND", "La etiqueta no es válida.", status_code=404)
    label = session.scalar(select(ScmEtiquetaUnidadKg).where(
        ScmEtiquetaUnidadKg.unidad_id == unit.id,
        or_(ScmEtiquetaUnidadKg.id == label_uuid, ScmEtiquetaUnidadKg.public_id == label_uuid),
    ).with_for_update().execution_options(populate_existing=True))
    if label is None or label.estado not in {"GENERADA", "IMPRESA"}:
        raise ScmServiceError("KG_LABEL_NOT_FOUND", "La etiqueta no pertenece a la identidad vigente.", status_code=404)
    latest_label = session.scalar(select(ScmEtiquetaUnidadKg).where(
        ScmEtiquetaUnidadKg.unidad_id == unit.id
    ).order_by(ScmEtiquetaUnidadKg.version.desc()).limit(1).with_for_update().execution_options(populate_existing=True))
    if latest_label is None or latest_label.id != label.id:
        raise ScmServiceError("KG_LABEL_VERSION_CONFLICT", "La etiqueta ya no es la versión vigente.", status_code=409)
    if label.estado != "IMPRESA":
        raise ScmServiceError("KG_LABEL_NOT_PRINTED", "La etiqueta debe tener impresión confirmada antes de medir.", status_code=409)
    configured_intention = str(unit.intencion or "RETORNO").upper()
    requested_intention = data.get("intencion")
    if configured_intention == "PERMANECE":
        raise ScmServiceError(
            "KG_RETURN_PREPARATION_REQUIRED",
            "La parte retenida requiere preparación explícita para retorno.",
            status_code=409,
        )
    if requested_intention and str(requested_intention).upper() != configured_intention:
        raise ScmServiceError(
            "KG_INTENTION_CONTEXT_REQUIRED",
            "La intención de captura no coincide con el contexto gobernado.",
            status_code=409,
        )
    intention = configured_intention
    if intention != "RETORNO":
        raise ScmServiceError("KG_WEIGHT_INVALID", "La intención de medición no es válida.", status_code=422)
    mode = str(unit.modo_lectura or "").upper()
    if mode not in {"NET_DIRECTO", "BRUTO_MENOS_TARA_CONFIGURADA"}:
        raise ScmServiceError("TARA_CONFIG_REQUIRED", "Falta modo/tara gobernado para la identidad.", status_code=409)
    try:
        gross = Decimal(str(snapshot.get("peso_kg")))
        if not gross.is_finite() or gross <= 0:
            raise ValueError
    except (ArithmeticError, ValueError, TypeError):
        raise ScmServiceError("KG_WEIGHT_INVALID", "La lectura estable no es un peso válido.", status_code=422)
    tare_context = unit.tara_contexto_json or {}
    tare_value = tare_context.get("tara_kg", tare_context.get("tara_nominal_kg"))
    try:
        tare = Decimal(str(tare_value)) if tare_value is not None else None
    except (ArithmeticError, ValueError, TypeError):
        raise ScmServiceError("TARA_CONFIG_REQUIRED", "La tara gobernada no es válida.", status_code=409)
    if tare is not None and (not tare.is_finite() or tare < 0):
        raise ScmServiceError("TARA_CONFIG_REQUIRED", "La tara gobernada no es válida.", status_code=409)
    if mode == "BRUTO_MENOS_TARA_CONFIGURADA" and tare is None:
        raise ScmServiceError("TARA_CONFIG_REQUIRED", "Falta tara gobernada.", status_code=409)
    net = gross if mode == "NET_DIRECTO" else gross - tare
    if not net.is_finite() or net <= 0:
        raise ScmServiceError("KG_WEIGHT_INVALID", "El NET medido debe ser positivo.", status_code=422)
    if session.scalar(select(ScmMedicionUnidadKg).where(ScmMedicionUnidadKg.station_id == station_id, ScmMedicionUnidadKg.reading_id == str(snapshot["reading_id"]))):
        raise ScmServiceError("SCALE_READING_ALREADY_USED", "La lectura ya fue usada.", status_code=409)
    current_item = _current_retiro_item(session, unit)
    delivered = Decimal(current_item.neto_entregado_kg or 0) if current_item else Decimal(unit.kg_entregado or 0)
    current_retiro_id = current_item.retiro_id if current_item else None
    causal_root_id = unit.unidad_raiz_id or unit.id
    root_ids = session.scalars(select(ScmUnidadFisicaKg.id).where(
        or_(ScmUnidadFisicaKg.id == causal_root_id,
            ScmUnidadFisicaKg.unidad_raiz_id == causal_root_id)
    ).execution_options(populate_existing=True)).all()
    measured_query = select(func.coalesce(func.sum(ScmMedicionUnidadKg.neto_kg), 0)).where(ScmMedicionUnidadKg.unidad_id.in_(root_ids))
    if current_retiro_id is not None:
        measured_query = measured_query.where(ScmMedicionUnidadKg.retiro_id == current_retiro_id)
    measured_total = session.scalar(measured_query) or 0
    return_max = armado_return_limit(delivered) if delivered else None
    if return_max is not None and Decimal(measured_total) + net > return_max:
        raise ScmServiceError(
            "KG_RETURN_EXCEEDS_DELIVERY",
            f"El retorno acumulado supera los {return_max:.3f} kg permitidos (incluye 100 g de margen).",
            status_code=409,
            details={
                "max_kg": f"{return_max:.3f}",
                "measured_kg": f"{Decimal(measured_total) + net:.3f}",
            },
        )
    captured = snapshot.get("received_at_utc") or data.get("captured_at_utc")
    try:
        captured_at = datetime.fromisoformat(str(captured).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        raise ScmServiceError("KG_WEIGHT_INVALID", "La fecha de lectura no es válida.", status_code=422)
    if captured_at.tzinfo is None or captured_at.utcoffset() is None:
        raise ScmServiceError("KG_WEIGHT_INVALID", "La fecha de lectura debe incluir zona horaria.", status_code=422)
    measurement = ScmMedicionUnidadKg(unidad_id=unit.id, retiro_id=current_retiro_id, intencion=intention, station_id=station_id, reading_id=str(snapshot["reading_id"]), captured_at_utc=captured_at, reading_stable=True, modo_lectura=mode, bruto_kg=gross if mode != "NET_DIRECTO" else None, tara_kg=tare, neto_kg=net, station_version=data.get("station_version"), payload_hash=data.get("payload_hash") or _hash(snapshot), actor_id=actor.id, operation_id=operation.operation_id)
    session.add(measurement); session.flush()
    unit.medicion_vigente_id = measurement.id; unit.kg_verificados = net; unit.kg_verificados_at = captured_at; unit.estado_logistico = "REPESADA_PENDIENTE_RECEPCION" if intention == "RETORNO" else "PENDIENTE_VERIFICACION"; unit.version += 1; session.flush()
    payload = {"measurement": {"id": str(measurement.id), "unit_id": str(unit.id), "neto_kg": f"{net:.3f}", "modo_lectura": mode, "reading_id": measurement.reading_id}, "unit": unit.to_dict(), "operation_id": str(operation.operation_id)}
    _complete(operation, payload); session.commit(); return payload


def divide_kg_unit(session, *, actor_id, retiro_id, operation_id, data):
    assert_custody_enabled(); actor = load_actor(session, actor_id, capability="UNIDAD_LOGISTICA_FRACCIONAR")
    reject_unknown_fields(data, allowed={"version", "partes"})
    acquire_kg_productive_write_lock(session)
    retiro = session.scalar(select(ScmRetiroArmadoKg).where(ScmRetiroArmadoKg.id == retiro_id).with_for_update())
    if retiro is None: raise ScmServiceError("KG_UNIT_NOT_FOUND", "El retiro no existe.", status_code=404)
    parts = data.get("partes") if isinstance(data, dict) else None
    if not isinstance(parts, list) or len(parts) < 2: raise ScmServiceError("KG_DIVISION_PARTS_REQUIRED", "La división requiere dos o más partes.", status_code=422)
    parent_id = retiro.items[0].unidad_id if len(retiro.items) == 1 else None
    if parent_id is None: raise ScmServiceError("KG_MIXED_ORIGIN_NOT_ALLOWED", "La división exige una sola identidad causal.", status_code=409)
    parent = session.scalar(select(ScmUnidadFisicaKg).where(ScmUnidadFisicaKg.id == parent_id).with_for_update()); _scope_unit(session, actor, parent)
    operation, replay = _reserve_operation(session, operation_id, f"POST /retiros-armado-kg/{retiro_id}/divisiones", actor, {"retiro_id": str(retiro_id), **data})
    if replay is not None: _scope_unit(session, actor, parent); return replay
    if expected_version(data.get("version")) != parent.version:
        raise ScmServiceError("VERSION_CONFLICT", "La identidad cambió desde la lectura.", status_code=409)
    if parent.estado != "ACTIVA" or parent.estado_logistico != "RETIRADA_ARMADO": raise ScmServiceError("KG_UNIT_COMPETING_OPERATION", "La identidad ya fue dividida o no está retirada.", status_code=409)
    division = ScmDivisionUnidadKg(padre_id=parent.id, actor_id=actor.id, operation_id=operation.operation_id); session.add(division); session.flush()
    parent.estado = "HISTORICA"; parent.saldo_id = None; parent.ubicacion_id = None; parent.division_id = division.id; parent.version += 1
    children = []
    for index, raw in enumerate(parts, 1):
        intention = str(raw.get("intencion") or "").upper()
        if intention not in {"RETORNO", "PERMANECE"}: raise ScmServiceError("KG_DIVISION_INTENTION_INVALID", "La intención de parte no es válida.", status_code=422)
        child = ScmUnidadFisicaKg(public_id=uuid4(), codigo=f"{parent.codigo}-P{index}", articulo_scm_id=parent.articulo_scm_id, unidad_padre_id=parent.id, unidad_raiz_id=parent.unidad_raiz_id or parent.id, division_id=division.id, intencion=intention, estado="ACTIVA", estado_logistico="PENDIENTE_VERIFICACION", estado_calidad=parent.estado_calidad, kg_entregado=None, ubicacion_id=None, almacen_responsable_id=parent.almacen_responsable_id, tenedor_fisico_id=retiro.tenedor_fisico_id)
        session.add(child); session.flush(); label_public_id = uuid4(); payload_json = {"v": 1, "label_id": str(label_public_id), "qr_value": json.dumps({"v": 1, "label_id": str(label_public_id)}, separators=(",", ":"))}; session.add(ScmEtiquetaUnidadKg(public_id=label_public_id, unidad_id=child.id, payload_json=payload_json, payload_hash=_hash(payload_json), estado="GENERADA")); children.append(child)
    session.flush(); payload = {"division": {"id": str(division.id), "padre": parent.to_dict(), "partes": [{"unidad": child.to_dict(), "label": _labels_payload(session, child)} for child in children]}, "operation_id": str(operation.operation_id)}; _complete(operation, payload, 201); session.commit(); return payload


def receive_kg_return(session, *, actor_id, unit_id, operation_id, data):
    assert_custody_enabled(); actor = load_actor(session, actor_id, capability="RETORNO_RECIBIR")
    acquire_kg_productive_write_lock(session)
    unit = session.scalar(select(ScmUnidadFisicaKg).where(ScmUnidadFisicaKg.id == unit_id)); _scope_unit(session, actor, unit); unit = _lock_unit_custody(session, unit)
    operation, replay = _reserve_operation(session, operation_id, f"POST /unidades-kg/{unit_id}/retorno/recibir", actor, {"unit_id": str(unit_id), **data})
    if replay is not None: _scope_unit(session, actor, unit); return replay
    try:
        measurement_id = UUID(str(data.get("measurement_id")))
    except (TypeError, ValueError):
        raise ScmServiceError("KG_WEIGHT_REQUIRED", "La identidad requiere una medición automática.", status_code=409)
    measurement = session.scalar(select(ScmMedicionUnidadKg).where(ScmMedicionUnidadKg.id == measurement_id, ScmMedicionUnidadKg.unidad_id == unit.id).with_for_update())
    if measurement is None: raise ScmServiceError("KG_WEIGHT_REQUIRED", "La identidad requiere una medición automática.", status_code=409)
    if unit.estado != "ACTIVA" or unit.estado_logistico != "REPESADA_PENDIENTE_RECEPCION" or unit.medicion_vigente_id != measurement.id or measurement.intencion != "RETORNO":
        raise ScmServiceError("KG_WEIGHT_NOT_CURRENT", "La recepción requiere la medición vigente de retorno.", status_code=409)
    if expected_version(data.get("version")) != unit.version:
        raise ScmServiceError("VERSION_CONFLICT", "La identidad cambió desde la medición.", status_code=409)
    if session.scalar(select(ScmExistenciaMangaKg.id).where(
        ScmExistenciaMangaKg.unidad_fisica_kg_id == unit.id,
        ScmExistenciaMangaKg.origen_tipo == "RETORNO",
        ScmExistenciaMangaKg.movimiento_ingreso_id.in_(select(ScmMovimientoInventarioKg.id).where(
            ScmMovimientoInventarioKg.medicion_unidad_kg_id == measurement.id
        )),
    )) is not None: raise ScmServiceError("KG_RETURN_ALREADY_RECEIVED", "La medición ya fue recibida.", status_code=409)
    location_code = required_text(data.get("ubicacion_codigo"), field="ubicacion_codigo", max_length=40).upper(); location = session.scalar(select(ScmUbicacionInventario).where(ScmUbicacionInventario.codigo == location_code).with_for_update())
    if location is None: raise ScmServiceError("LOCATION_NOT_FOUND", "La ubicación no existe.", status_code=404)
    _assert_kg_location_scope(session, actor_id=actor.id, location=location, article_class=unit.articulo.clase)
    quantity = Decimal(measurement.neto_kg); balance = session.scalar(select(ScmSaldoInventarioKg).where(ScmSaldoInventarioKg.articulo_scm_id == unit.articulo_scm_id, ScmSaldoInventarioKg.ubicacion_id == location.id).with_for_update())
    if balance is None: balance = ScmSaldoInventarioKg(articulo_scm_id=unit.articulo_scm_id, ubicacion_id=location.id); session.add(balance); session.flush()
    # Returns are measured KG facts and remain immediately available under
    # the no-QC pilot state.  Do not route them through the historical
    # PENDIENTE quality bucket or create a false quality release.
    balance.cantidad_fisica_kg = Decimal(balance.cantidad_fisica_kg) + quantity; balance.version += 1
    movement = ScmMovimientoInventarioKg(saldo_id=balance.id, tipo="RETORNO_ENTRADA", cantidad_delta_kg=quantity, saldo_fisico_resultante_kg=balance.cantidad_fisica_kg, motivo="Recepción de retorno KG medido", referencia_tipo="RETIRO_ARMADO_KG", referencia_id=str(unit.id), actor_id=actor.id, operation_id=operation.operation_id, projection_sha256=measurement.payload_hash, peso_neto_snapshot_kg=quantity, pesada_at_snapshot=measurement.captured_at_utc, fuente_tipo="RETORNO", medicion_unidad_kg_id=measurement.id)
    session.add(movement); session.flush(); existence = ScmExistenciaMangaKg(manga_id=None, sesion_id=None, etiqueta_resuelta_id=None, unidad_fisica_kg_id=unit.id, articulo_scm_id=unit.articulo_scm_id, saldo_id=balance.id, ubicacion_id=location.id, movimiento_ingreso_id=movement.id, operation_id=operation.operation_id, resuelta_por="KG_RETURN", estado_logistico="RECIBIDA_ALMACEN", estado_calidad="SIN_CONTROL", origen_tipo="RETORNO", atributo_proceso=unit.atributo_proceso or "PROCESO", cantidad_fisica_kg=quantity, peso_neto_snapshot_kg=quantity, pesaje_public_id=None, projection_sha256=None, pesada_at_snapshot=measurement.captured_at_utc, recibida_por_id=actor.id)
    session.add(existence); session.flush(); unit.saldo_id = balance.id; unit.ubicacion_id = location.id; unit.recepcion_vigente_id = existence.id; unit.estado_logistico = "RECIBIDA_ALMACEN"; unit.estado_calidad = "SIN_CONTROL"; unit.version += 1
    payload = {"existencia": existence.to_dict(), "unit": unit.to_dict(), "movement_id": str(movement.id), "operation_id": str(operation.operation_id)}; _complete(operation, payload, 201); session.commit(); return payload


def list_kg_retiros(session, *, actor_id):
    actor = load_actor(session, actor_id, capability="ABASTECIMIENTO_VER")
    from app.services.scm_warehouse_scope_service import warehouse_scope
    scope = warehouse_scope(session, actor_id=actor.id, actor=actor)
    items = []
    retiro_query = select(ScmRetiroArmadoKg).options(
        selectinload(ScmRetiroArmadoKg.items)
        .selectinload(ScmRetiroArmadoKgItem.unidad)
        .selectinload(ScmUnidadFisicaKg.articulo),
        selectinload(ScmRetiroArmadoKg.items)
        .selectinload(ScmRetiroArmadoKgItem.unidad)
        .selectinload(ScmUnidadFisicaKg.hijas)
        .selectinload(ScmUnidadFisicaKg.articulo),
    ).order_by(ScmRetiroArmadoKg.created_at.desc())
    for retiro in session.scalars(retiro_query).all():
        try:
            for child in retiro.items:
                _scope_unit(session, actor, child.unidad, scope=scope)
            items.append(_delivery_payload(session, retiro))
        except ScmServiceError as error:
            if error.code in {"KG_UNIT_NOT_FOUND", "INVENTORY_SCOPE_FORBIDDEN"}:
                continue
            raise
    return {"items": items}


def get_kg_retiro(session, *, actor_id, retiro_id):
    actor = load_actor(session, actor_id, capability="ABASTECIMIENTO_VER"); retiro = session.get(ScmRetiroArmadoKg, retiro_id)
    if retiro is None: raise ScmServiceError("KG_UNIT_NOT_FOUND", "El retiro no existe.", status_code=404)
    for item in retiro.items: _scope_unit(session, actor, item.unidad)
    return _delivery_payload(session, retiro)


def get_kg_label(session, *, actor_id, unit_id=None, label_id=None):
    actor = load_actor(session, actor_id, capability="ABASTECIMIENTO_VER")
    unit_id = _uuid_value(unit_id) if unit_id else None
    label_id = _uuid_value(label_id) if label_id else None
    label = session.scalar(select(ScmEtiquetaUnidadKg).where(
        or_(ScmEtiquetaUnidadKg.id == label_id, ScmEtiquetaUnidadKg.public_id == label_id)
    )) if label_id else None
    unit = session.get(ScmUnidadFisicaKg, unit_id) if unit_id else (session.get(ScmUnidadFisicaKg, label.unidad_id) if label else None)
    _scope_unit(session, actor, unit)
    if label is not None and label.unidad_id != unit.id:
        raise ScmServiceError("KG_UNIT_SOURCE_CONFLICT", "La etiqueta no pertenece a la identidad.", status_code=409)
    return {"label": _labels_payload(session, unit), "unit": unit.to_dict()}


def acknowledge_kg_label(session, *, actor_id, station_id, unit_id, label_id, operation_id, data):
    actor = load_actor(session, actor_id, capability="ABASTECIMIENTO_VER")
    acquire_kg_productive_write_lock(session)
    unit_id = _uuid_value(unit_id)
    label_id = _uuid_value(label_id)
    unit = session.scalar(select(ScmUnidadFisicaKg).where(ScmUnidadFisicaKg.id == unit_id)); _scope_unit(session, actor, unit); unit = _lock_unit_custody(session, unit)
    label = session.scalar(select(ScmEtiquetaUnidadKg).where(
        ScmEtiquetaUnidadKg.unidad_id == unit.id,
        or_(ScmEtiquetaUnidadKg.id == label_id, ScmEtiquetaUnidadKg.public_id == label_id),
    ).with_for_update())
    if label is None: raise ScmServiceError("KG_LABEL_NOT_FOUND", "La etiqueta no existe.", status_code=404)
    operation, replay = _reserve_operation(session, operation_id, f"POST /stations/{station_id}/kg-label-ack", actor, {"station_id": station_id, "unit_id": str(unit_id), "label_id": str(label_id), **data})
    if replay is not None: _scope_unit(session, actor, unit); return replay
    latest_label = session.scalar(select(ScmEtiquetaUnidadKg).where(
        ScmEtiquetaUnidadKg.unidad_id == unit.id
    ).order_by(ScmEtiquetaUnidadKg.version.desc()).limit(1).with_for_update())
    if latest_label is None or latest_label.id != label.id:
        raise ScmServiceError("KG_LABEL_VERSION_CONFLICT", "La etiqueta ya no es la versión vigente.", status_code=409)
    if unit.estado != "ACTIVA":
        raise ScmServiceError("KG_LABEL_NOT_PRINTABLE", "La identidad histórica no admite impresión.", status_code=409)
    if label.estado == "INVALIDADA":
        raise ScmServiceError("KG_LABEL_NOT_PRINTABLE", "La etiqueta está invalidada.", status_code=409)
    status = str(data.get("estado") or "").upper()
    if status not in {"IMPRESA", "EMISION_INCIERTA"}: raise ScmServiceError("KG_LABEL_EMISSION_UNCERTAIN", "El ACK de impresión no tiene estado válido.", status_code=422)
    if not str(data.get("payload_hash") or "").strip():
        raise ScmServiceError("KG_LABEL_PAYLOAD_REQUIRED", "El ACK debe confirmar el hash del payload.", status_code=422)
    if data["payload_hash"] != label.payload_hash: raise ScmServiceError("KG_UNIT_SOURCE_CONFLICT", "El payload de etiqueta no coincide.", status_code=409)
    if label.estado == "IMPRESA" and status == "EMISION_INCIERTA":
        raise ScmServiceError("KG_LABEL_STATE_CONFLICT", "Una etiqueta impresa no puede volver a emisión incierta.", status_code=409)
    if data.get("job_id") and label.print_job_id and data["job_id"] != label.print_job_id:
        raise ScmServiceError("KG_LABEL_JOB_CONFLICT", "El job de impresión no coincide.", status_code=409)
    if status == "IMPRESA" and not str(data.get("job_id") or label.print_job_id or "").strip():
        raise ScmServiceError("KG_LABEL_JOB_REQUIRED", "Una impresión confirmada requiere job_id.", status_code=422)
    label.estado = status; label.print_job_id = data.get("job_id") or label.print_job_id
    payload = {"label": _labels_payload(session, unit), "unit": unit.to_dict(), "station_id": station_id, "operation_id": str(operation.operation_id)}; _complete(operation, payload); session.commit(); return payload


def configure_kg_measurement_context(session, *, actor_id, unit_id, operation_id, data):
    """Bind a governed reading mode/tare snapshot before station capture."""
    assert_custody_enabled(); actor = load_actor(session, actor_id, capability="ALMACEN_CONFIG_ADMINISTRAR")
    reject_unknown_fields(data, allowed={"version", "modo_lectura", "tara_contexto", "motivo", "evidencia"})
    unit = session.scalar(select(ScmUnidadFisicaKg).where(ScmUnidadFisicaKg.id == unit_id)); _scope_unit(session, actor, unit); unit = _lock_unit_custody(session, unit)
    mode = str(data.get("modo_lectura") or "").upper(); context = data.get("tara_contexto")
    if mode not in {"NET_DIRECTO", "BRUTO_MENOS_TARA_CONFIGURADA"}: raise ScmServiceError("KG_WEIGHT_INVALID", "Modo de lectura inválido.", status_code=422)
    if mode == "BRUTO_MENOS_TARA_CONFIGURADA" and (not isinstance(context, dict) or (context.get("tara_kg") is None and context.get("tara_nominal_kg") is None)): raise ScmServiceError("TARA_CONFIG_REQUIRED", "Falta tara gobernada.", status_code=422)
    if mode == "BRUTO_MENOS_TARA_CONFIGURADA":
        if not isinstance(context, dict) or not str(context.get("origen") or "").strip():
            raise ScmServiceError("TARA_CONTEXT_REQUIRED", "La tara debe provenir de un contexto gobernado.", status_code=422)
        tare_value = context.get("tara_kg", context.get("tara_nominal_kg"))
        try:
            tare = Decimal(str(tare_value))
        except (ArithmeticError, ValueError, TypeError):
            raise ScmServiceError("TARA_CONFIG_REQUIRED", "La tara gobernada no es válida.", status_code=422)
        if not tare.is_finite() or tare < 0:
            raise ScmServiceError("TARA_CONFIG_REQUIRED", "La tara gobernada no es válida.", status_code=422)
    if isinstance(context, dict) and context.get("origen") == "OVERRIDE_MANUAL":
        load_actor(session, actor_id, capability="PESAJE_TARA_OVERRIDE")
        if not str(data.get("motivo") or "").strip():
            raise ScmServiceError("KG_OPERATION_REASON_REQUIRED", "La tara manual requiere motivo.", status_code=422)
        context = {**context, "motivo": str(data["motivo"]).strip(), "evidencia": str(data.get("evidencia") or "").strip() or None}
    operation, replay = _reserve_operation(session, operation_id, f"POST /unidades-kg/{unit_id}/measurement-context", actor, {"unit_id": str(unit_id), **data})
    if replay is not None: _scope_unit(session, actor, unit); return replay
    if expected_version(data.get("version")) != unit.version: raise ScmServiceError("VERSION_CONFLICT", "La identidad cambió.", status_code=409)
    unit.modo_lectura = mode; unit.tara_contexto_json = copy.deepcopy(context) if context else None; unit.version += 1; session.flush()
    payload = {"unit": unit.to_dict(), "measurement_context": {"modo_lectura": mode, "tara_contexto": unit.tara_contexto_json}, "operation_id": str(operation.operation_id)}; _complete(operation, payload); session.commit(); return payload
