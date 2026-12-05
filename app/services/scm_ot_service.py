"""Application services for the TS-010C OP -> OT -> manga slice."""

import copy
import hashlib
import json
import math
import re
import uuid
from datetime import date
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace

from sqlalchemy import String, and_, case, cast, func, literal, or_, select, union
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import aliased, selectinload

from app.extensions import db
from app.models.lote import LoteSalidaPiezaColor
from app.models.maquina import Maquina
from app.models.molde import Molde
from app.models.orden import OrdenProduccion
from app.models.registro import RegistroDiarioProduccion
from app.models.producto import ColorBase, ColorProduccion, FamiliaColor, PiezaColor
from app.models.scm_articulos import ScmArticulo, ScmArticuloPiezaColor
from app.models.scm_auditoria import ScmEvento, ScmOperacion
from app.models.scm_empaque import (
    ScmArticuloPerfil,
    ScmReglaEmpaque,
    ScmReglaEmpaqueRevision,
    ScmTipoContenedor,
)
from app.models.scm_ot import (
    ScmAsignacionPersonalTrabajoOt,
    ScmAsignacionPlanMangaOt,
    ScmCorreccionAsignacionManga,
    ScmEtiquetaManga,
    ScmControlPesoManga,
    ScmCierreProductivoKg,
    ScmLoteArticulo,
    ScmManga,
    ScmPlanMangaOp,
    ScmPlanMangaOpLinea,
    ScmSolicitudMangaExtra,
    ScmTrabajoImpresionManga,
    ScmTrabajoColor,
    ScmTrabajoOt,
    ScmTramoMangaTrabajo,
    utc_now,
)
from app.models.scm_internal_supply import ScmSolicitudAbastecimiento
from app.models.scm_quality import ScmVisitaCalidad
from app.models.scm_inventory import ScmUbicacionInventario
from app.models.scm_inline_wip import (
    ScmReservaWipSalida,
    ScmSaldoWipSalida,
)
from app.models.scm_production_orders import (
    ScmCorridaFabricacion,
    ScmOrdenFabricacion,
    ScmOrdenOperacion,
    ScmOrdenOperacionSalida,
)
from app.models.scm_rutas import ScmCentroTrabajo
from app.models.trabajador import Trabajador
from app.services.catalog_code_generator import generar_codigo_catalogo
from app.services.scm_color_identity import serialize_color_identity
from app.services.scm_packaging_service import calculate_packaging_capacity
from app.services.scm_fulfillment_service import (
    project_production_orders_for_operation,
)
from app.models.scm_prepared_material import (
    ScmAsignacionRequerimientoPreparacion,
    ScmBolsaMaterialPreparado,
    ScmEmisionMaterialPreparado,
    ScmMovimientoMaterialPreparado,
    ScmReservaMaterialPreparado,
    ScmRequerimientoMaterialPreparado,
    ScmSaldoMaterialPreparado,
)
from app.services.scm_service_support import (
    ScmServiceError,
    acquire_kg_productive_write_lock,
    actor_snapshot,
    expected_version,
    load_actor,
    reject_unknown_fields,
    required_text,
)
from app.services.scm_execution_guards import ensure_of_accepts_execution_write
from app.services.scm_manga_assignment_projection import (
    effective_assignment,
    effective_plan_assignment,
    effective_segment,
    effective_work,
)
from app.services.scm_process_resolution import resolve_order_process
from app.services.scm_regularized_weighing_projection import attach_regularized_weighings


def _json_hash(value):
    raw = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _operation_hash(endpoint, actor_id, data):
    return _json_hash({
        "endpoint": endpoint,
        "actor_id": actor_id,
        "data": data,
    })


def _operation_replay(existing, *, endpoint, request_hash):
    if (
        existing.endpoint != endpoint
        or existing.request_sha256 != request_hash
    ):
        raise ScmServiceError(
            "IDEMPOTENCY_CONFLICT",
            "La clave idempotente ya fue usada con otra solicitud.",
            status_code=409,
        )
    if existing.response_json is None:
        raise ScmServiceError(
            "IDEMPOTENCY_OPERATION_INCOMPLETE",
            "La operacion previa aun no tiene resultado.",
            status_code=409,
        )
    return None, copy.deepcopy(existing.response_json)


def _reserve_operation(session, operation_id, endpoint, actor, data):
    request_hash = _operation_hash(endpoint, actor.id, data)
    existing = session.get(ScmOperacion, operation_id)
    if existing is not None:
        return _operation_replay(
            existing, endpoint=endpoint, request_hash=request_hash
        )
    operation = ScmOperacion(
        operation_id=operation_id,
        endpoint=endpoint,
        actor_id=actor.id,
        request_sha256=request_hash,
    )
    try:
        # The savepoint keeps the surrounding command usable when two
        # stations race with the same idempotency key. PostgreSQL waits for
        # the winner and the loser can then read the committed response.
        with session.begin_nested():
            session.add(operation)
            session.flush()
    except IntegrityError:
        session.expire_all()
        existing = session.get(ScmOperacion, operation_id)
        if existing is None:
            raise
        return _operation_replay(
            existing, endpoint=endpoint, request_hash=request_hash
        )
    return operation, None


def _complete_operation(operation, response, status=201):
    operation.response_json = copy.deepcopy(response)
    operation.estado_http = status


def _fabrication_run_for_update_query(*, run_id, order_id):
    """Lock only the fabrication run, not its eagerly joined color row.

    ``ScmCorridaFabricacion.color_produccion`` is loaded with a nullable outer
    join. PostgreSQL rejects an unqualified ``FOR UPDATE`` on that query
    because it would also try to lock the nullable side of the join.
    """
    return (
        select(ScmCorridaFabricacion)
        .where(
            ScmCorridaFabricacion.id == run_id,
            ScmCorridaFabricacion.orden_fabricacion_id == order_id,
        )
        .with_for_update(of=ScmCorridaFabricacion)
    )


def _event(aggregate_type, aggregate_id, event_type, actor, operation, after):
    return ScmEvento(
        aggregate_type=aggregate_type,
        aggregate_id=str(aggregate_id),
        tipo=event_type,
        actor_id=actor.id,
        actor_snapshot=actor_snapshot(actor),
        after_json=after,
        operation_id=operation.operation_id if operation else None,
    )


def _decimal(value, field, *, integral=False):
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as error:
        raise ScmServiceError(
            "INVALID_QUANTITY",
            f"{field} debe ser una cantidad positiva.",
            status_code=422,
            details={"field": field},
        ) from error
    if not parsed.is_finite() or parsed <= 0:
        raise ScmServiceError(
            "INVALID_QUANTITY",
            f"{field} debe ser una cantidad positiva.",
            status_code=422,
            details={"field": field},
        )
    if integral and parsed != parsed.to_integral_value():
        raise ScmServiceError(
            "INVALID_QUANTITY",
            f"{field} debe expresarse en unidades enteras.",
            status_code=422,
            details={"field": field},
        )
    return parsed.quantize(Decimal("0.001"))


_QUALITY_QUOTA_MISSING = object()


def _quality_periodic_quota(data, *, default=_QUALITY_QUOTA_MISSING):
    """Read the OT quality quota independently from production quantity."""
    value = _QUALITY_QUOTA_MISSING
    for field in (
        "calidad_visitas_periodicas_previstas",
        "visitas_periodicas_previstas",
        "periodic_quota",
    ):
        if field in data:
            value = data[field]
            break
    if value is _QUALITY_QUOTA_MISSING:
        return default
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ScmServiceError(
            "QUALITY_PERIODIC_QUOTA_INVALID",
            "calidad_visitas_periodicas_previstas debe ser un entero no negativo o null.",
            status_code=422,
            details={"field": "calidad_visitas_periodicas_previstas"},
        )
    return value


def _parse_date(value):
    try:
        return date.fromisoformat(str(value))
    except (TypeError, ValueError) as error:
        raise ScmServiceError(
            "INVALID_DATE",
            "fecha_operativa debe usar YYYY-MM-DD.",
            status_code=422,
        ) from error


def _compact_number(value):
    number = Decimal(value)
    return format(number.normalize(), "f")


_SERIALIZATION_CONTEXT_UNSET = object()


def _manga_code(op_number, ot_code, sequence):
    op_part = re.sub(r"[^A-Z0-9]", "", str(op_number).upper())
    ot_digits = re.sub(r"\D", "", str(ot_code)).lstrip("0").zfill(3)
    return f"{op_part}-OT{ot_digits}-M{sequence:03d}"


def _serialize_plan_line(line):
    assigned = sum(
        (Decimal(item.cantidad_asignada_un) for item in line.asignaciones),
        Decimal("0"),
    )
    objective = Decimal(line.cantidad_objetivo_un)
    return {
        "id": line.id,
        "lote_salida_pieza_color_id": line.lote_salida_pieza_color_id,
        "orden_operacion_salida_id": (
            str(line.orden_operacion_salida_id)
            if line.orden_operacion_salida_id else None
        ),
        "corrida_fabricacion_id": (
            str(line.salida_canonica.corrida_fabricacion_id)
            if line.salida_canonica is not None
            and line.salida_canonica.corrida_fabricacion_id
            else None
        ),
        "lote_articulo_id": line.lote_articulo_id,
        "articulo": {
            "codigo": line.articulo_codigo_snapshot,
            "nombre": line.articulo_nombre_snapshot,
        },
        "pieza_color_sku": line.pieza_color_sku_snapshot,
        "color": line.color_snapshot,
        "cantidad_objetivo_un": _compact_number(objective),
        "capacidad_efectiva_un": line.capacidad_efectiva_un,
        "mangas_propuestas": line.mangas_propuestas,
        "cantidad_asignada_un": _compact_number(assigned),
        "saldo_un": _compact_number(max(objective - assigned, Decimal("0"))),
        "tipo_manga": {
            "id": line.tipo_contenedor_id,
            "codigo": line.tipo_contenedor.codigo,
            "nombre": line.tipo_contenedor.nombre,
        },
        "regla_revision_id": line.regla_revision_id,
    }


def _serialize_plan(plan):
    return {
        "id": plan.id,
        "orden_id": plan.orden_id,
        "orden_operacion_id": (
            str(plan.orden_operacion_id)
            if plan.orden_operacion_id else None
        ),
        "orden_fabricacion_codigo": (
            plan.orden_operacion.codigo
            if plan.orden_operacion else None
        ),
        "revision": plan.revision,
        "estado": plan.estado,
        "content_hash": plan.content_hash,
        "created_at": plan.created_at.isoformat() if plan.created_at else None,
        "lineas": [_serialize_plan_line(line) for line in plan.lineas],
    }


def _latest_manga_segment(manga):
    segments = list(getattr(manga, "tramos_trabajo", ()) or ())
    return max(segments, key=lambda item: item.secuencia) if segments else None


def _serialize_manga_segment(segment):
    if segment is None:
        return None
    payload = segment.to_dict()
    payload["control_peso"] = (
        segment.control_peso.to_dict() if segment.control_peso else None
    )
    return payload


def _serialize_quality_label(label):
    if label is None:
        return None
    return {
        "id": label.id,
        "public_id": str(label.public_id),
        "tipo": label.tipo,
        "version": label.version,
        "estado": label.estado,
    }


def _serialize_quality_manga(manga, *, work=None):
    """Compact station read model; avoids per-manga controls/segments payloads."""
    current_segment = effective_segment(manga)
    current_work = work or effective_work(manga)
    correction = getattr(manga, "correccion_asignacion", None)
    origin_work = (
        correction.origen_trabajo
        if correction is not None and correction.origen_trabajo is not None
        else manga.trabajo
    )
    current_assignment = effective_assignment(manga)
    current_label = next(
        (
            label for label in reversed(manga.etiquetas)
            if label.tipo == "PREPESAJE" and label.estado != "INVALIDADA"
        ),
        None,
    )
    article = (
        manga.lote_articulo.articulo
        if manga.lote_articulo is not None else None
    )
    return {
        "id": manga.id,
        "public_id": str(manga.public_id),
        "codigo": manga.codigo,
        "trabajo_color_id": str(current_work.id) if current_work else None,
        "trabajo_color_codigo": current_work.codigo if current_work else None,
        "trabajo_color_origen_id": str(manga.trabajo_ot_id) if manga.trabajo_ot_id else None,
        "trabajo_color_origen_codigo": origin_work.codigo if origin_work else None,
        "trabajo_color_actual_id": str(current_work.id) if current_work else None,
        "trabajo_color_actual_codigo": current_work.codigo if current_work else None,
        "asignacion_personal_trabajo_id": str(current_assignment.id) if current_assignment else None,
        "tipo": manga.tipo,
        "estado": manga.estado,
        "unidad_inventario": article.unidad_inventario if article else None,
        "secuencia_ot": manga.secuencia_ot,
        "cantidad_planificada_un": _compact_number(manga.cantidad_planificada_un),
        "cantidad_asignada_un": _compact_number(manga.cantidad_asignada_un),
        "cantidad_confirmada_un": (
            _compact_number(manga.cantidad_confirmada_un)
            if manga.cantidad_confirmada_un is not None else None
        ),
        "pieza_color_sku": manga.pieza_color_sku_snapshot,
        "articulo_codigo": manga.articulo_codigo_snapshot,
        "articulo_nombre": manga.articulo_nombre_snapshot,
        "color": manga.color_snapshot,
        "tipo_manga": manga.tipo_contenedor_nombre_snapshot,
        "maquinista_previsto_id": manga.maquinista_previsto_id,
        "version": manga.version,
        "etiqueta_vigente": _serialize_quality_label(current_label),
        "heredada_de_ot_anterior": bool(
            manga.trabajo_ot_id and current_work and manga.trabajo_ot_id != current_work.id
        ),
        "resuelta_para_trabajo": _manga_resolved_for_work(manga, work or current_work)
        if (work or current_work) else False,
        "continuidad": {
            "estado": (
                "PENDIENTE_VINCULO" if manga.estado == "CONTINUIDAD_PENDIENTE"
                and current_segment is None else "CON_SEGMENTO" if current_segment else "SIN_CORTE"
            ),
            "qr_preservado": bool(current_segment),
        },
    }


def _serialize_manga(manga):
    current_label = next(
        (
            label for label in reversed(manga.etiquetas)
            if label.tipo == "PREPESAJE" and label.estado != "INVALIDADA"
        ),
        None,
    )
    current_segment = effective_segment(manga)
    current_work = effective_work(manga)
    assignment_correction = getattr(manga, "correccion_asignacion", None)
    origin_work = (
        assignment_correction.origen_trabajo
        if assignment_correction is not None
        else manga.trabajo
    )
    current_assignment = effective_assignment(manga)
    current_plan_assignment = effective_plan_assignment(manga)
    latest_control = next(
        iter(reversed(list(getattr(manga, "controles_peso", ()) or ()))),
        None,
    )
    latest_shift_control = next(
        (
            control
            for control in reversed(
                list(getattr(manga, "controles_peso", ()) or ())
            )
            if control.tipo == "CORTE_TURNO"
        ),
        None,
    )
    assigned = Decimal(manga.cantidad_asignada_un)
    accumulated = (
        Decimal(latest_shift_control.conteo_acumulado_un or 0)
        if latest_shift_control is not None else Decimal("0")
    )
    return {
        "id": manga.id,
        "public_id": str(manga.public_id),
        "codigo": manga.codigo,
        "trabajo_color_id": (
            str(current_work.id) if current_work else None
        ),
        "trabajo_color_codigo": (
            current_work.codigo if current_work else None
        ),
        "trabajo_color_origen_id": (
            str(origin_work.id) if origin_work else None
        ),
        "trabajo_color_origen_codigo": (
            origin_work.codigo if origin_work else None
        ),
        "trabajo_color_actual_id": (
            str(current_work.id) if current_work else None
        ),
        "trabajo_color_actual_codigo": (
            current_work.codigo if current_work else None
        ),
        "asignacion_personal_trabajo_id": (
            str(current_assignment.id) if current_assignment else None
        ),
        "asignacion_plan_id": (
            current_plan_assignment.id if current_plan_assignment else None
        ),
        "tipo": manga.tipo,
        "estado": manga.estado,
        "unidad_inventario": (
            manga.lote_articulo.articulo.unidad_inventario
            if manga.lote_articulo is not None and manga.lote_articulo.articulo is not None
            else None
        ),
        "kg_medido": (
            format(current_segment.cantidad_fin_kg, "f")
            if current_segment is not None and current_segment.cantidad_fin_kg is not None
            else None
        ),
        "secuencia_ot": manga.secuencia_ot,
        "cantidad_planificada_un": _compact_number(
            manga.cantidad_planificada_un
        ),
        "cantidad_asignada_un": _compact_number(
            manga.cantidad_asignada_un
        ),
        "cantidad_confirmada_un": (
            _compact_number(manga.cantidad_confirmada_un)
            if manga.cantidad_confirmada_un is not None else None
        ),
        "pieza_color_sku": manga.pieza_color_sku_snapshot,
        "articulo_nombre": manga.articulo_nombre_snapshot,
        "color": manga.color_snapshot,
        "tipo_manga": manga.tipo_contenedor_nombre_snapshot,
        "maquinista_previsto_id": manga.maquinista_previsto_id,
        "maquinista": (
            manga.maquinista_previsto.nombre_completo
            if manga.maquinista_previsto else None
        ),
        "maquinista_actual": (
            current_assignment.trabajador.nombre_completo
            if current_assignment and current_assignment.trabajador else None
        ),
        "maquinista_actual_id": (
            current_assignment.trabajador_id if current_assignment else None
        ),
        "motivo_extra": manga.motivo_extra,
        "version": manga.version,
        "correccion_asignacion": (
            assignment_correction.to_dict()
            if assignment_correction is not None else None
        ),
        "etiqueta_vigente": _serialize_label(current_label)
        if current_label else None,
        "continuidad": {
            "estado": (
                "PENDIENTE_VINCULO"
                if manga.estado == "CONTINUIDAD_PENDIENTE"
                and (
                    current_segment is None
                    or current_segment.estado == "CERRADO"
                )
                else (
                    current_segment.estado if current_segment else "SIN_CORTE"
                )
            ),
            "conteo_acumulado_un": _compact_number(accumulated),
            "cantidad_pendiente_un": _compact_number(
                max(assigned - accumulated, Decimal("0"))
            ),
            "ultimo_control": (
                latest_control.to_dict() if latest_control else None
            ),
            "tramo_actual": _serialize_manga_segment(current_segment),
            "tramos": [
                _serialize_manga_segment(item)
                for item in (getattr(manga, "tramos_trabajo", ()) or ())
            ],
            "qr_preservado": bool(current_segment),
        },
    }


def _work_mangas(work):
    """Return origin and inherited mangas once for this work context."""
    values = list(work.mangas)
    seen = {item.id for item in values}
    for segment in getattr(work, "tramos_manga", ()) or ():
        if segment.manga_id not in seen:
            values.append(segment.manga)
            seen.add(segment.manga_id)
    return values


def _manga_resolved_for_work(manga, work):
    if manga.estado in _terminal_manga_states():
        return True
    segments = list(getattr(manga, "tramos_trabajo", ()) or ())
    own = [item for item in segments if item.trabajo_ot_id == work.id]
    if not own:
        return False
    latest_own = max(own, key=lambda item: item.secuencia)
    later = [item for item in segments if item.secuencia > latest_own.secuencia]
    return latest_own.estado == "CERRADO" and bool(later)


def _work_confirmed_quantity(work):
    segmented_ids = {
        item.manga_id for item in (getattr(work, "tramos_manga", ()) or ())
    }
    segmented = sum(
        (
            Decimal(item.cantidad_atribuida_un or 0)
            for item in (getattr(work, "tramos_manga", ()) or ())
            if item.estado != "ANULADO"
        ),
        Decimal("0"),
    )
    direct = sum(
        (
            Decimal(item.cantidad_confirmada_un or 0)
            for item in work.mangas
            if item.id not in segmented_ids and item.estado != "ANULADA"
        ),
        Decimal("0"),
    )
    inline = sum(
        (
            Decimal(item.cantidad_acreditada or 0)
            for item in (getattr(work, "saldos_wip_salida", ()) or ())
        ),
        Decimal("0"),
    )
    return segmented + direct + inline


def _serialize_manga_for_work(manga, work, *, quality=False):
    payload = (
        _serialize_quality_manga(manga, work=work)
        if quality else _serialize_manga(manga)
    )
    payload["heredada_de_ot_anterior"] = (
        manga.trabajo_ot_id is not None and manga.trabajo_ot_id != work.id
    )
    payload["resuelta_para_trabajo"] = _manga_resolved_for_work(manga, work)
    return payload


def _active_work_assignment(work):
    if work is None:
        return None
    return next(
        (
            item for item in reversed(work.asignaciones_personal)
            if item.estado == "ACTIVA"
        ),
        None,
    )


def _current_or_planned_work_assignment(work):
    if work is None:
        return None
    active = _active_work_assignment(work)
    if active is not None:
        return active
    return next(
        (
            item for item in reversed(work.asignaciones_personal)
            if item.estado == "PREVISTA"
        ),
        None,
    )


def _serialize_person_assignment(item):
    return {
        "id": str(item.id),
        "trabajo_color_id": str(item.trabajo_ot_id),
        "trabajador_id": item.trabajador_id,
        "trabajador": (
            item.trabajador.nombre_completo if item.trabajador else None
        ),
        "estado": item.estado,
        "asignada_at": item.asignada_at.isoformat()
        if item.asignada_at else None,
        "iniciada_at": item.iniciada_at.isoformat()
        if item.iniciada_at else None,
        "finalizada_at": item.finalizada_at.isoformat()
        if item.finalizada_at else None,
        "motivo": item.motivo,
        "version": item.version,
    }


def _serialize_article_summary(article):
    if article is None:
        return None
    return {
        "id": article.id,
        "codigo": article.codigo,
        "nombre": article.nombre,
        "clase": article.clase,
        "unidad": article.unidad_base,
    }


def _deduplicated_output_articles(outputs):
    articles = []
    seen = set()
    for output in outputs:
        article = output.articulo
        if article is None or article.id in seen:
            continue
        seen.add(article.id)
        articles.append(_serialize_article_summary(article))
    return articles


def _work_output_articles(work):
    color = work.trabajo_color
    run_outputs = (
        list(color.corrida.salidas)
        if color is not None and color.corrida is not None
        else []
    )
    if run_outputs:
        return _deduplicated_output_articles(run_outputs)
    operation_outputs = (
        list(work.orden_operacion.salidas)
        if work.orden_operacion is not None
        else []
    )
    return _deduplicated_output_articles(operation_outputs)


def _serialize_color_work(work, *, output_articles=None, quality_mangas=False):
    color = work.trabajo_color
    catalog_color = (
        color.corrida.color_produccion
        if color and color.corrida else None
    )
    color_identity = serialize_color_identity(
        catalog_color,
        color_id=color.color_id_snapshot if color else None,
        name_snapshot=color.color_nombre_snapshot if color else None,
    )
    color_name = color_identity["nombre"] if color_identity else None
    active_assignment = _active_work_assignment(work)
    current_assignment = _current_or_planned_work_assignment(work)
    return {
        "id": str(work.id),
        "codigo": work.codigo,
        "tipo": work.tipo,
        "secuencia": work.secuencia,
        "estado": work.estado,
        "version": work.version,
        "continua_de_id": (
            str(work.continua_de_id) if work.continua_de_id else None
        ),
        "ot_id": str(work.orden_trabajo.public_id),
        "orden_fabricacion_id": str(work.orden_operacion_id),
        "orden_fabricacion_codigo": (
            work.orden_operacion.codigo if work.orden_operacion else None
        ),
        "corrida_fabricacion_id": (
            str(color.corrida_fabricacion_id) if color else None
        ),
        "corrida_codigo": (
            color.corrida.codigo if color and color.corrida else None
        ),
        "color": color_name,
        "color_nombre": color_name,
        "color_hex": color_identity["hex"] if color_identity else None,
        "color_identidad": color_identity,
        "articulos_salida": (
            output_articles
            if output_articles is not None
            else _work_output_articles(work)
        ),
        "cantidad_objetivo_un": _compact_number(
            work.cantidad_objetivo_un
        ),
        "cantidad_confirmada_un": _compact_number(
            work.cantidad_confirmada_un
        ),
        "iniciada_at": work.iniciada_at.isoformat()
        if work.iniciada_at else None,
        "pausada_at": work.pausada_at.isoformat()
        if work.pausada_at else None,
        "completada_at": work.completada_at.isoformat()
        if work.completada_at else None,
        "asignaciones_personal": [
            _serialize_person_assignment(item)
            for item in work.asignaciones_personal
        ],
        "asignacion_activa": (
            _serialize_person_assignment(active_assignment)
            if active_assignment else None
        ),
        "asignacion_vigente": (
            _serialize_person_assignment(current_assignment)
            if current_assignment else None
        ),
        "mangas": [
            _serialize_manga_for_work(
                item, work, quality=quality_mangas
            ) for item in _work_mangas(work)
        ],
        "continuidades_heredadas": [
            _serialize_manga_segment(item)
            for item in (getattr(work, "tramos_manga", ()) or ())
            if item.secuencia > 1
        ],
    }


def _serialize_assembly_order_context(order):
    if order is None:
        return None
    output = order.salidas[0] if order.salidas else None
    return {
        "id": str(order.id),
        "codigo": order.codigo,
        "salida": (
            {
                "articulo": _serialize_article_summary(output.articulo),
                "cantidad_objetivo": _compact_number(
                    output.cantidad_objetivo
                ),
            }
            if output is not None
            else None
        ),
    }


def _serialize_supply_summary(request):
    if request is None:
        return None
    return {
        "codigo": request.codigo,
        "estado": request.estado,
    }


def _batch_work_output_articles(session, works):
    works_by_id = {work.id: work for work in works if work is not None}
    if not works_by_id:
        return {}
    metadata = session.execute(
        select(
            ScmTrabajoOt.id,
            ScmTrabajoOt.orden_operacion_id,
            ScmTrabajoColor.corrida_fabricacion_id,
        )
        .outerjoin(
            ScmTrabajoColor,
            ScmTrabajoColor.trabajo_ot_id == ScmTrabajoOt.id,
        )
        .where(ScmTrabajoOt.id.in_(works_by_id))
    ).all()
    run_ids = {
        row.corrida_fabricacion_id
        for row in metadata
        if row.corrida_fabricacion_id is not None
    }
    operation_ids = {row.orden_operacion_id for row in metadata}
    filters = []
    if run_ids:
        filters.append(
            ScmOrdenOperacionSalida.corrida_fabricacion_id.in_(run_ids)
        )
    if operation_ids:
        filters.append(
            ScmOrdenOperacionSalida.orden_operacion_id.in_(operation_ids)
        )
    outputs = session.scalars(
        select(ScmOrdenOperacionSalida)
        .options(selectinload(ScmOrdenOperacionSalida.articulo))
        .where(or_(*filters))
        .order_by(ScmOrdenOperacionSalida.id)
    ).all() if filters else []
    by_run = {}
    by_operation = {}
    for output in outputs:
        by_operation.setdefault(output.orden_operacion_id, []).append(output)
        if output.corrida_fabricacion_id is not None:
            by_run.setdefault(output.corrida_fabricacion_id, []).append(output)
    return {
        row.id: _deduplicated_output_articles(
            by_run.get(row.corrida_fabricacion_id)
            or by_operation.get(row.orden_operacion_id, [])
        )
        for row in metadata
    }


def _batch_ot_serialization_context(session, items):
    assembly_items = [item for item in items if item.tipo_ot == "ENSAMBLE"]
    order_ids = {
        item.orden_operacion_id
        for item in assembly_items
        if item.orden_operacion_id is not None
    }
    orders_by_id = {}
    if order_ids:
        orders = session.scalars(
            select(ScmOrdenOperacion)
            .options(
                selectinload(ScmOrdenOperacion.salidas).selectinload(
                    ScmOrdenOperacionSalida.articulo
                )
            )
            .where(ScmOrdenOperacion.id.in_(order_ids))
        ).all()
        orders_by_id = {order.id: order for order in orders}
    requests_by_ot = {}
    assembly_ot_ids = {item.id for item in assembly_items}
    if assembly_ot_ids:
        requests = session.scalars(
            select(ScmSolicitudAbastecimiento).where(
                ScmSolicitudAbastecimiento.orden_trabajo_id.in_(
                    assembly_ot_ids
                )
            )
        ).all()
        requests_by_ot = {
            request.orden_trabajo_id: request for request in requests
        }
    assembly_by_ot = {
        item.id: (
            orders_by_id.get(item.orden_operacion_id),
            requests_by_ot.get(item.id),
        )
        for item in assembly_items
    }

    context_ids = {
        item.trabajo_color_contexto_id
        for item in items
        if item.trabajo_color_contexto_id is not None
    }
    context_works = session.scalars(
        select(ScmTrabajoOt).where(ScmTrabajoOt.id.in_(context_ids))
    ).all() if context_ids else []
    context_by_id = {work.id: work for work in context_works}
    color_context_by_ot = {
        item.id: context_by_id.get(item.trabajo_color_contexto_id)
        for item in items
    }
    all_works = {
        work.id: work
        for item in items
        for work in item.trabajos_ot
        if work.tipo == "COLOR"
    }
    all_works.update(context_by_id)
    return {
        "assembly_by_ot": assembly_by_ot,
        "color_context_by_ot": color_context_by_ot,
        "output_articles_by_work": _batch_work_output_articles(
            session, all_works.values()
        ),
    }


def _serialize_ot(
    ot,
    *,
    mangas=None,
    assembly_context=_SERIALIZATION_CONTEXT_UNSET,
    color_context=_SERIALIZATION_CONTEXT_UNSET,
    output_articles_by_work=None,
    quality_mangas=False,
):
    if mangas is None:
        mangas = ScmManga.query.filter_by(ot_id=ot.id).order_by(
            ScmManga.secuencia_ot
        ).all()
    payload = ot.to_dict()
    serialization_order = None
    if assembly_context is not _SERIALIZATION_CONTEXT_UNSET:
        serialization_order = assembly_context[0]
    # Listing/detail serialization is intentionally conservative.  The
    # mutation path performs the exhaustive, locked dependency census; doing
    # that census here would multiply all operational-FK probes by every OT
    # returned in a list and could falsely advertise a race-free result.
    payload["bloqueo_anulacion"] = _empty_ot_annulment_blocker(
        ot,
        order=serialization_order,
        mangas=mangas,
        inspect_dependencies=False,
    )
    payload["anulacion"] = None
    if ot.estado == "ANULADA":
        annulment = ScmEvento.query.filter(
            ScmEvento.aggregate_type == "ORDEN_TRABAJO",
            ScmEvento.aggregate_id == str(ot.id),
            ScmEvento.tipo.in_(
                ("FABRICATION_OT_HEADER_ANNULLED", "ASSEMBLY_OT_HEADER_ANNULLED")
            ),
        ).order_by(ScmEvento.id.desc()).first()
        if annulment is not None:
            payload["anulacion"] = {
                "motivo": annulment.motivo,
                "actor": annulment.actor_snapshot,
                "fecha": annulment.occurred_at.isoformat(),
            }
    payload["orden_id"] = ot.orden_id
    contextual_work = (
        ot.trabajo_color_contexto
        if color_context is _SERIALIZATION_CONTEXT_UNSET
        else color_context
    )
    payload["trabajo_color_contexto"] = (
        _serialize_color_work(
            contextual_work,
            output_articles=(
                output_articles_by_work.get(contextual_work.id, [])
                if output_articles_by_work is not None
                else None
            ),
            quality_mangas=quality_mangas,
        )
        if contextual_work is not None
        else None
    )
    payload["mangas"] = [
        _serialize_quality_manga(manga)
        if quality_mangas else _serialize_manga(manga)
        for manga in mangas
    ]
    units = {
        str(item.lote_articulo.articulo.unidad_inventario).upper()
        for item in mangas
        if item.lote_articulo is not None and item.lote_articulo.articulo is not None
    }
    # A concurrent source TrabajoColor can have no own manga.  Its WIP saldo
    # reservations still point at the downstream OA manga, whose KG article
    # is the authoritative productive context for the OT selector.
    if "KG" not in units:
        for work in ot.trabajos_ot:
            for saldo in getattr(work, "saldos_wip_salida", ()):
                if any(
                    getattr(
                        getattr(
                            getattr(reservation, "manga", None),
                            "lote_articulo",
                            None,
                        ),
                        "articulo",
                        None,
                    ) is not None
                    and getattr(
                        reservation.manga.lote_articulo.articulo,
                        "unidad_inventario",
                        None,
                    ) == "KG"
                    for reservation in getattr(saldo, "reservas", ())
                ):
                    units.add("KG")
                    break
    payload["unidad_inventario"] = next(iter(units)) if len(units) == 1 else None
    closure_query = ScmCierreProductivoKg.query.filter_by(
        documento_tipo="OT",
        documento_id=str(ot.public_id),
    ).order_by(
        ScmCierreProductivoKg.secuencia.desc(),
        ScmCierreProductivoKg.id.desc(),
    )
    closure_history = closure_query.all()
    current_closure = next(
        (item for item in closure_history if item.vigente), None
    )
    payload["cierre_kg"] = (
        current_closure.to_dict() if current_closure is not None else None
    )
    payload["cierre_kg_historial"] = [
        item.to_dict() for item in closure_history
    ]
    color_works = [
        item for item in ot.trabajos_ot if item.tipo == "COLOR"
    ]
    payload["trabajos_color"] = [
        _serialize_color_work(
            item,
            output_articles=(
                output_articles_by_work.get(item.id, [])
                if output_articles_by_work is not None
                else None
            ),
            quality_mangas=quality_mangas,
        )
        for item in color_works
    ]
    if ot.tipo_ot == "ENSAMBLE":
        if assembly_context is _SERIALIZATION_CONTEXT_UNSET:
            order = ot.orden_operacion
            request = ScmSolicitudAbastecimiento.query.filter_by(
                orden_trabajo_id=ot.id
            ).one_or_none()
        else:
            order, request = assembly_context
        payload["orden_armado"] = _serialize_assembly_order_context(order)
        payload["abastecimiento"] = _serialize_supply_summary(request)
    if color_works:
        objective = sum(
            (Decimal(item.cantidad_objetivo_un or 0) for item in color_works),
            Decimal("0"),
        )
        confirmed = sum(
            (Decimal(item.cantidad_confirmada_un or 0) for item in color_works),
            Decimal("0"),
        )
        payload["cantidad_objetivo"] = _compact_number(objective)
        payload["cantidad_confirmada"] = _compact_number(confirmed)
        payload["cantidad_objetivo_un"] = _compact_number(objective)
        payload["cantidad_confirmada_un"] = _compact_number(confirmed)
    return payload


def _serialize_label(label):
    if label is None:
        return None
    return {
        "id": label.id,
        "public_id": str(label.public_id),
        "manga_id": str(label.manga.public_id),
        "manga_codigo": label.manga.codigo,
        "tipo": label.tipo,
        "version": label.version,
        "estado": label.estado,
        "plantilla_version": label.plantilla_version,
        "payload": label.payload_json,
        "payload_hash": label.payload_hash,
        "printed_at": label.printed_at.isoformat()
        if label.printed_at else None,
    }


def _packaging_rule_diagnostic(session, article_id):
    article = session.get(ScmArticulo, article_id)
    profile_links = session.scalars(
        select(ScmArticuloPerfil)
        .options(selectinload(ScmArticuloPerfil.perfil))
        .where(ScmArticuloPerfil.articulo_id == article_id)
        .order_by(ScmArticuloPerfil.id)
    ).all()
    active_links = [
        item
        for item in profile_links
        if item.activo and item.perfil is not None and item.perfil.activo
    ]
    default_links = [
        item for item in active_links if item.es_predeterminado
    ]
    active_profile_ids = {
        item.perfil_empacable_id for item in active_links
    }
    approved_rules = (
        session.scalars(
            select(ScmReglaEmpaqueRevision)
            .join(ScmReglaEmpaque)
            .join(ScmTipoContenedor)
            .where(
                ScmReglaEmpaque.perfil_empacable_id.in_(
                    active_profile_ids
                ),
                ScmTipoContenedor.clase == "MANGA",
                ScmTipoContenedor.activo.is_(True),
                ScmReglaEmpaqueRevision.estado == "APROBADA",
                ScmReglaEmpaqueRevision.medicion_fisica_probada.is_(True),
            )
            .order_by(ScmReglaEmpaqueRevision.id)
        ).all()
        if active_profile_ids
        else []
    )
    default_profile_ids = {
        item.perfil_empacable_id for item in default_links
    }
    default_rules = [
        item
        for item in approved_rules
        if item.regla.perfil_empacable_id in default_profile_ids
    ]
    article_payload = {
        "id": article_id,
        "codigo": article.codigo if article is not None else None,
        "nombre": article.nombre if article is not None else None,
        "clase": article.clase if article is not None else None,
    }
    article_label = (
        article.codigo if article is not None else f"Articulo #{article_id}"
    )
    return {
        "article": article,
        "article_label": article_label,
        "profile_links": profile_links,
        "default_links": default_links,
        "default_rules": default_rules,
        "details": {
            # ``articulo_id`` y ``approved_rules`` se conservan para clientes
            # anteriores; los bloques estructurados permiten explicar el
            # bloqueo sin pedir al usuario que inspeccione la base de datos.
            "articulo_id": article_id,
            "approved_rules": len(default_rules),
            "articulo": article_payload,
            "perfiles": {
                "asignados": len(profile_links),
                "activos": len(active_links),
                "predeterminados_activos": len(default_links),
                "items": [
                    {
                        "perfil_empacable_id": item.perfil_empacable_id,
                        "codigo": (
                            item.perfil.codigo
                            if item.perfil is not None else None
                        ),
                        "nombre": (
                            item.perfil.nombre
                            if item.perfil is not None else None
                        ),
                        "asignacion_activa": item.activo,
                        "perfil_activo": bool(
                            item.perfil is not None and item.perfil.activo
                        ),
                        "es_predeterminado": item.es_predeterminado,
                    }
                    for item in profile_links
                ],
            },
            "reglas": {
                "manga_aprobadas_para_perfiles_activos": len(
                    approved_rules
                ),
                "manga_aprobadas_para_predeterminado": len(
                    default_rules
                ),
                "medicion_fisica_requerida": True,
            },
            "accion": {
                "etiqueta": f"Revisar empaque de {article_label}",
                "ruta": (
                    "/datos-maestros/ingenieria-scm"
                    f"?tab=empaque&articulo={article_id}"
                ),
                "requiere_validacion_fisica": True,
            },
        },
    }


def _approved_manga_rule(session, article_id):
    diagnostic = _packaging_rule_diagnostic(session, article_id)
    profiles = diagnostic["default_links"]
    if len(profiles) != 1:
        raise ScmServiceError(
            "PACKAGING_RULE_MISSING",
            (
                f"{diagnostic['article_label']} requiere exactamente un "
                "perfil de empaque activo y predeterminado."
            ),
            status_code=422,
            details=diagnostic["details"],
        )
    rules = diagnostic["default_rules"]
    if len(rules) != 1:
        raise ScmServiceError(
            "PACKAGING_RULE_MISSING",
            (
                f"{diagnostic['article_label']} requiere exactamente una "
                "regla MANGA aprobada y validada fisicamente."
            ),
            status_code=422,
            details=diagnostic["details"],
        )
    return profiles[0], rules[0]


def _load_executable_order(session, op_number, *, lock=False):
    statement = select(OrdenProduccion).where(
        OrdenProduccion.numero_op == op_number
    )
    if lock:
        statement = statement.with_for_update()
    order = session.scalar(statement)
    if (
        order is None
        or not order.activa
        or order.molde_id is None
        or order.maquina_id is None
        or not order.snapshot_composicion
        or any(item.pieza_id is None for item in order.snapshot_composicion)
        or not order.lotes
        or not any(lot.salidas for lot in order.lotes)
    ):
        raise ScmServiceError(
            "OP_NOT_EXECUTABLE",
            "La OP no cumple el modelo normalizado requerido por el piloto.",
            status_code=422,
            details={"orden_id": op_number},
        )
    return order


def get_manga_plan(session, *, actor_id, op_number):
    load_actor(session, actor_id, capability="PLAN_MANGA_VER")
    plan = session.scalar(
        select(ScmPlanMangaOp).where(
            ScmPlanMangaOp.orden_id == op_number,
            ScmPlanMangaOp.estado == "ACTIVO",
        )
    )
    return {"plan": _serialize_plan(plan) if plan else None}


def recalculate_manga_plan(
    session, *, actor_id, op_number, operation_id, data
):
    actor = load_actor(
        session, actor_id, capability="PLAN_MANGA_ADMINISTRAR"
    )
    endpoint = f"/ordenes-produccion/{op_number}/plan-mangas/recalcular"
    operation, replay = _reserve_operation(
        session, operation_id, endpoint, actor, data
    )
    if replay is not None:
        return replay
    try:
        order = _load_executable_order(session, op_number, lock=True)
        previous = session.scalar(
            select(ScmPlanMangaOp)
            .where(
                ScmPlanMangaOp.orden_id == op_number,
                ScmPlanMangaOp.estado == "ACTIVO",
            )
            .with_for_update()
        )
        revision = (previous.revision + 1) if previous else 1
        drafts = []
        for lot in order.lotes:
            for output in lot.salidas:
                article_link = session.scalar(
                    select(ScmArticuloPiezaColor).where(
                        ScmArticuloPiezaColor.pieza_color_sku
                        == output.pieza_color_sku
                    )
                )
                if article_link is None or not article_link.articulo.activo:
                    raise ScmServiceError(
                        "OP_NOT_EXECUTABLE",
                        "Una salida no posee articulo SCM activo.",
                        status_code=422,
                        details={"pieza_color_sku": output.pieza_color_sku},
                    )
                profile_link, revision_rule = _approved_manga_rule(
                    session, article_link.articulo_id
                )
                container = revision_rule.regla.tipo_contenedor
                result = calculate_packaging_capacity(
                    tara_nominal_g=Decimal(
                        revision_rule.tara_nominal_g_snapshot
                        if revision_rule.tara_nominal_g_snapshot is not None
                        else container.tara_nominal_g
                    ),
                    tolerancia_tara_g=Decimal(
                        revision_rule.tolerancia_tara_g_snapshot
                        if revision_rule.tolerancia_tara_g_snapshot is not None
                        else container.tolerancia_tara_g
                    ),
                    peso_bruto_max_kg=Decimal(
                        revision_rule.peso_bruto_max_kg_snapshot
                        if revision_rule.peso_bruto_max_kg_snapshot is not None
                        else container.peso_bruto_max_kg
                    ),
                    peso_neto_operativo_max_kg=Decimal(
                        revision_rule.peso_neto_operativo_max_kg
                    ),
                    margen_seguridad_kg=Decimal(
                        revision_rule.margen_seguridad_kg
                    ),
                    cantidad_objetivo_un=revision_rule.cantidad_objetivo_un,
                    cantidad_maxima_probada_un=(
                        revision_rule.cantidad_maxima_probada_un
                    ),
                    peso_unitario_snapshot_g=Decimal(
                        output.peso_unitario_snapshot_gr
                    ),
                )
                objective = _decimal(
                    output.cantidad_objetivo,
                    "cantidad_objetivo",
                    integral=True,
                )
                capacity = result["capacidad_efectiva_un"]
                lot_article = session.scalar(
                    select(ScmLoteArticulo).where(
                        ScmLoteArticulo.lote_salida_pieza_color_id
                        == output.id
                    )
                )
                if lot_article is None:
                    lot_article = ScmLoteArticulo(
                        codigo=f"LOT-{op_number}-{output.id}".upper()[:64],
                        articulo_id=article_link.articulo_id,
                        lote_salida_pieza_color_id=output.id,
                    )
                    session.add(lot_article)
                    session.flush()
                color_name = (
                    output.pieza_color.color_produccion_rel.nombre
                    if output.pieza_color
                    and output.pieza_color.color_produccion_rel
                    else None
                )
                drafts.append({
                    "output": output,
                    "lot_article": lot_article,
                    "profile": profile_link.perfil,
                    "rule": revision_rule,
                    "container": container,
                    "objective": objective,
                    "capacity": capacity,
                    "mangas": int(math.ceil(objective / capacity)),
                    "article": article_link.articulo,
                    "color": color_name,
                })
        content = [{
            "salida_id": item["output"].id,
            "articulo_id": item["article"].id,
            "cantidad_objetivo_un": str(item["objective"]),
            "capacidad_efectiva_un": item["capacity"],
            "regla_revision_id": item["rule"].id,
            "regla_hash": item["rule"].content_hash,
        } for item in drafts]
        plan = ScmPlanMangaOp(
            orden_id=op_number,
            revision=revision,
            calculado_por_id=actor.id,
            operation_id=operation.operation_id,
            content_hash=_json_hash(content),
        )
        if previous:
            previous.estado = "SUPERADO"
        session.add(plan)
        session.flush()
        for item in drafts:
            rule = item["rule"]
            container = item["container"]
            session.add(ScmPlanMangaOpLinea(
                plan_id=plan.id,
                lote_salida_pieza_color_id=item["output"].id,
                lote_articulo_id=item["lot_article"].id,
                perfil_empacable_id=item["profile"].id,
                regla_revision_id=rule.id,
                tipo_contenedor_id=container.id,
                cantidad_objetivo_un=item["objective"],
                capacidad_efectiva_un=item["capacity"],
                mangas_propuestas=item["mangas"],
                peso_unitario_snapshot_g=(
                    item["output"].peso_unitario_snapshot_gr
                ),
                articulo_codigo_snapshot=item["article"].codigo,
                articulo_nombre_snapshot=item["article"].nombre,
                pieza_color_sku_snapshot=(
                    item["output"].pieza_color_sku
                ),
                color_snapshot=item["color"],
                regla_hash_snapshot=rule.content_hash,
                tara_nominal_g_snapshot=(
                    rule.tara_nominal_g_snapshot
                    if rule.tara_nominal_g_snapshot is not None
                    else container.tara_nominal_g
                ),
                tolerancia_tara_g_snapshot=(
                    rule.tolerancia_tara_g_snapshot
                    if rule.tolerancia_tara_g_snapshot is not None
                    else container.tolerancia_tara_g
                ),
                peso_bruto_max_kg_snapshot=(
                    rule.peso_bruto_max_kg_snapshot
                    if rule.peso_bruto_max_kg_snapshot is not None
                    else container.peso_bruto_max_kg
                ),
            ))
        session.flush()
        response = {"plan": _serialize_plan(plan)}
        session.add(_event(
            "PLAN_MANGA_OP", plan.id, "OP_MANGA_PLAN_CALCULATED",
            actor, operation, response["plan"],
        ))
        _complete_operation(operation, response)
        session.commit()
        return response
    except Exception:
        session.rollback()
        raise


def _load_fabrication_order(session, order_id, *, lock=False):
    statement = select(ScmOrdenOperacion).where(
        ScmOrdenOperacion.id == order_id,
        ScmOrdenOperacion.tipo == "FABRICACION",
    )
    if lock:
        statement = statement.with_for_update()
    order = session.scalar(statement)
    if order is None or order.fabricacion is None:
        raise ScmServiceError(
            "OF_NOT_FOUND",
            "La orden de fabricacion no existe.",
            status_code=404,
        )
    return order


def get_fabrication_manga_plan(session, *, actor_id, order_id):
    load_actor(session, actor_id, capability="PLAN_MANGA_VER")
    plan = session.scalar(
        select(ScmPlanMangaOp).where(
            ScmPlanMangaOp.orden_operacion_id == order_id,
            ScmPlanMangaOp.estado == "ACTIVO",
        )
    )
    return {"plan": _serialize_plan(plan) if plan else None}


def recalculate_fabrication_manga_plan(
    session,
    *,
    actor_id,
    order_id,
    operation_id,
    data,
):
    actor = load_actor(
        session,
        actor_id,
        capability="PLAN_MANGA_ADMINISTRAR",
    )
    endpoint = (
        f"/ordenes-fabricacion/{order_id}/plan-mangas/recalcular"
    )
    operation, replay = _reserve_operation(
        session,
        operation_id,
        endpoint,
        actor,
        data,
    )
    if replay is not None:
        return replay
    try:
        order = _load_fabrication_order(session, order_id, lock=True)
        if order.estado not in (
            "LIBERADA",
            "PROGRAMADA",
            "EN_EJECUCION",
        ):
            raise ScmServiceError(
                "OF_NOT_RELEASABLE",
                "La OF debe estar liberada antes de planificar mangas.",
                status_code=409,
            )
        previous = session.scalar(
            select(ScmPlanMangaOp)
            .where(
                ScmPlanMangaOp.orden_operacion_id == order.id,
                ScmPlanMangaOp.estado == "ACTIVO",
            )
            .with_for_update()
        )
        revision = (previous.revision + 1) if previous else 1
        drafts = []
        for run in order.fabricacion.corridas:
            if run.estado not in ("LIBERADA", "EN_EJECUCION"):
                continue
            color = (
                session.get(ColorProduccion, run.color_produccion_id)
                if run.color_produccion_id is not None
                else None
            )
            for output in run.salidas:
                article = output.articulo
                if article is None or not article.activo:
                    raise ScmServiceError(
                        "OF_NOT_RELEASABLE",
                        "Una salida no posee articulo SCM activo.",
                        status_code=422,
                        details={"salida_id": str(output.id)},
                    )
                if output.peso_unitario_snapshot_g is None:
                    raise ScmServiceError(
                        "OF_NOT_RELEASABLE",
                        "Una salida no posee peso unitario congelado.",
                        status_code=422,
                        details={"salida_id": str(output.id)},
                    )
                profile_link, revision_rule = _approved_manga_rule(
                    session,
                    article.id,
                )
                container = revision_rule.regla.tipo_contenedor
                result = calculate_packaging_capacity(
                    tara_nominal_g=Decimal(
                        revision_rule.tara_nominal_g_snapshot
                        if revision_rule.tara_nominal_g_snapshot is not None
                        else container.tara_nominal_g
                    ),
                    tolerancia_tara_g=Decimal(
                        revision_rule.tolerancia_tara_g_snapshot
                        if revision_rule.tolerancia_tara_g_snapshot
                        is not None
                        else container.tolerancia_tara_g
                    ),
                    peso_bruto_max_kg=Decimal(
                        revision_rule.peso_bruto_max_kg_snapshot
                        if revision_rule.peso_bruto_max_kg_snapshot
                        is not None
                        else container.peso_bruto_max_kg
                    ),
                    peso_neto_operativo_max_kg=Decimal(
                        revision_rule.peso_neto_operativo_max_kg
                    ),
                    margen_seguridad_kg=Decimal(
                        revision_rule.margen_seguridad_kg
                    ),
                    cantidad_objetivo_un=(
                        revision_rule.cantidad_objetivo_un
                    ),
                    cantidad_maxima_probada_un=(
                        revision_rule.cantidad_maxima_probada_un
                    ),
                    peso_unitario_snapshot_g=Decimal(
                        output.peso_unitario_snapshot_g
                    ),
                )
                objective = _decimal(
                    output.cantidad_objetivo,
                    "cantidad_objetivo",
                    integral=True,
                )
                capacity = result["capacidad_efectiva_un"]
                lot_article = session.scalar(
                    select(ScmLoteArticulo).where(
                        ScmLoteArticulo.orden_operacion_salida_id
                        == output.id
                    )
                )
                if lot_article is None:
                    lot_article = ScmLoteArticulo(
                        codigo=(
                            f"LOT-{order.codigo}-{run.secuencia}-"
                            f"{str(output.id)[:8]}"
                        ).upper()[:64],
                        articulo_id=article.id,
                        clase="SALIDA_ORDEN_OPERACION",
                        orden_operacion_salida_id=output.id,
                    )
                    session.add(lot_article)
                    session.flush()
                piece_sku = (
                    article.pieza_color.pieza_color_sku
                    if article.pieza_color is not None
                    else None
                )
                drafts.append({
                    "run": run,
                    "output": output,
                    "lot_article": lot_article,
                    "profile": profile_link.perfil,
                    "rule": revision_rule,
                    "container": container,
                    "objective": objective,
                    "capacity": capacity,
                    "mangas": int(math.ceil(objective / capacity)),
                    "article": article,
                    "piece_sku": piece_sku,
                    "color": color.nombre if color else None,
                })
        if not drafts:
            raise ScmServiceError(
                "OF_OUTPUT_REQUIRED",
                "La OF no tiene salidas liberadas para planificar.",
                status_code=422,
            )
        content = [{
            "corrida_id": str(item["run"].id),
            "salida_id": str(item["output"].id),
            "articulo_id": item["article"].id,
            "cantidad_objetivo_un": str(item["objective"]),
            "capacidad_efectiva_un": item["capacity"],
            "regla_revision_id": item["rule"].id,
            "regla_hash": item["rule"].content_hash,
        } for item in drafts]
        plan = ScmPlanMangaOp(
            orden_id=None,
            orden_operacion_id=order.id,
            revision=revision,
            calculado_por_id=actor.id,
            operation_id=operation.operation_id,
            content_hash=_json_hash(content),
        )
        if previous is not None:
            previous.estado = "SUPERADO"
        session.add(plan)
        session.flush()
        for item in drafts:
            rule = item["rule"]
            container = item["container"]
            session.add(ScmPlanMangaOpLinea(
                plan_id=plan.id,
                lote_salida_pieza_color_id=None,
                orden_operacion_salida_id=item["output"].id,
                lote_articulo_id=item["lot_article"].id,
                perfil_empacable_id=item["profile"].id,
                regla_revision_id=rule.id,
                tipo_contenedor_id=container.id,
                cantidad_objetivo_un=item["objective"],
                capacidad_efectiva_un=item["capacity"],
                mangas_propuestas=item["mangas"],
                peso_unitario_snapshot_g=(
                    item["output"].peso_unitario_snapshot_g
                ),
                articulo_codigo_snapshot=item["article"].codigo,
                articulo_nombre_snapshot=item["article"].nombre,
                pieza_color_sku_snapshot=item["piece_sku"],
                color_snapshot=item["color"],
                regla_hash_snapshot=rule.content_hash,
                tara_nominal_g_snapshot=(
                    rule.tara_nominal_g_snapshot
                    if rule.tara_nominal_g_snapshot is not None
                    else container.tara_nominal_g
                ),
                tolerancia_tara_g_snapshot=(
                    rule.tolerancia_tara_g_snapshot
                    if rule.tolerancia_tara_g_snapshot is not None
                    else container.tolerancia_tara_g
                ),
                peso_bruto_max_kg_snapshot=(
                    rule.peso_bruto_max_kg_snapshot
                    if rule.peso_bruto_max_kg_snapshot is not None
                    else container.peso_bruto_max_kg
                ),
            ))
        session.flush()
        response = {"plan": _serialize_plan(plan)}
        session.add(_event(
            "PLAN_MANGA_OF",
            plan.id,
            "OF_MANGA_PLAN_CALCULATED",
            actor,
            operation,
            response["plan"],
        ))
        _complete_operation(operation, response)
        session.commit()
        return response
    except Exception:
        session.rollback()
        raise


def _create_mangas(
    session,
    *,
    ot,
    line,
    assignment,
    quantity,
    actor,
    kind,
    work=None,
    personal_assignment=None,
    reason=None,
    requester_id=None,
    approver_id=None,
):
    capacity = Decimal(line.capacidad_efectiva_un)
    remaining = Decimal(quantity)
    created = []
    personal_assignment = (
        personal_assignment
        or _current_or_planned_work_assignment(work)
    )
    worker_id = (
        personal_assignment.trabajador_id
        if personal_assignment is not None
        else (ot.maquinista_previsto_id or ot.responsable_id)
    )
    if worker_id is None:
        raise ScmServiceError(
            "INVALID_WORKER",
            "La manga requiere un responsable previsto.",
            status_code=422,
        )
    if remaining > 0:
        # Historical identities and ordinary mangas share the OT numbering.
        # Read the current counter only after locking the row, even if the
        # caller already loaded this OT through a color work.
        ot.secuencia_siguiente_manga = session.scalar(
            select(RegistroDiarioProduccion.secuencia_siguiente_manga)
            .where(RegistroDiarioProduccion.id == ot.id)
            .with_for_update(of=RegistroDiarioProduccion)
        )
    while remaining > 0:
        amount = min(remaining, capacity)
        sequence = ot.secuencia_siguiente_manga
        ot.secuencia_siguiente_manga += 1
        order_code = (
            work.orden_operacion.codigo
            if work is not None
            else (
                ot.orden_operacion.codigo
                if ot.orden_operacion is not None
                else ot.orden_id
            )
        )
        manga = ScmManga(
            codigo=_manga_code(order_code, ot.codigo_ot, sequence),
            ot_id=ot.id,
            trabajo_ot_id=work.id if work is not None else None,
            asignacion_personal_trabajo_id=(
                personal_assignment.id
                if personal_assignment is not None else None
            ),
            plan_linea_id=line.id,
            asignacion_id=assignment.id if assignment else None,
            lote_articulo_id=line.lote_articulo_id,
            secuencia_ot=sequence,
            tipo=kind,
            cantidad_planificada_un=amount,
            cantidad_asignada_un=amount,
            maquinista_previsto_id=worker_id,
            articulo_codigo_snapshot=line.articulo_codigo_snapshot,
            articulo_nombre_snapshot=line.articulo_nombre_snapshot,
            pieza_color_sku_snapshot=line.pieza_color_sku_snapshot,
            color_snapshot=line.color_snapshot,
            regla_revision_id_snapshot=line.regla_revision_id,
            regla_hash_snapshot=line.regla_hash_snapshot,
            tipo_contenedor_codigo_snapshot=line.tipo_contenedor.codigo,
            tipo_contenedor_nombre_snapshot=line.tipo_contenedor.nombre,
            peso_unitario_snapshot_g=line.peso_unitario_snapshot_g,
            tara_nominal_g_snapshot=line.tara_nominal_g_snapshot,
            tolerancia_tara_g_snapshot=line.tolerancia_tara_g_snapshot,
            peso_bruto_max_kg_snapshot=line.peso_bruto_max_kg_snapshot,
            motivo_extra=reason,
            extra_solicitada_por_id=requester_id,
            extra_aprobada_por_id=approver_id,
            extra_aprobada_at=utc_now() if approver_id else None,
            created_by_id=actor.id,
        )
        session.add(manga)
        created.append(manga)
        remaining -= amount
    session.flush()
    return created


def _plan_line_belongs_to_ot(line, ot):
    if ot.orden_operacion_id is not None:
        return (
            line.plan.orden_operacion_id == ot.orden_operacion_id
            and line.salida_canonica is not None
            and line.salida_canonica.corrida_fabricacion_id
            == ot.corrida_fabricacion_id
        )
    return (
        ot.orden_id is not None
        and line.plan.orden_id == ot.orden_id
    )


def _uuid_value(value, *, field):
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError, AttributeError) as error:
        raise ScmServiceError(
            "INVALID_UUID",
            f"{field} debe ser un UUID valido.",
            status_code=400,
            details={"field": field},
        ) from error


def _load_color_work(session, work_id, *, lock=False):
    statement = select(ScmTrabajoOt).where(
        ScmTrabajoOt.id == work_id,
        ScmTrabajoOt.tipo == "COLOR",
    )
    if lock:
        statement = statement.with_for_update()
    work = session.scalar(statement)
    if work is None or work.trabajo_color is None:
        raise ScmServiceError(
            "TRABAJO_COLOR_NOT_FOUND",
            "El trabajo de color no existe.",
            status_code=404,
        )
    return work


def _plan_line_belongs_to_work(line, work):
    color = work.trabajo_color
    return (
        color is not None
        and line.plan.orden_operacion_id == work.orden_operacion_id
        and line.salida_canonica is not None
        and line.salida_canonica.corrida_fabricacion_id
        == color.corrida_fabricacion_id
    )


def _validate_work_parent(work):
    if work.orden_trabajo_id != work.orden_trabajo.id:
        raise ScmServiceError(
            "TRABAJO_NO_PERTENECE_A_OT",
            "El trabajo no pertenece a la OT indicada.",
            status_code=409,
        )


def _validate_color_worker(worker):
    if worker is None or not worker.activo:
        raise ScmServiceError(
            "INVALID_WORKER", "El maquinista no esta activo.", status_code=422
        )
    if not worker.tiene_capacidad("MANGA_PESAR"):
        raise ScmServiceError(
            "WORKER_NOT_ELIGIBLE",
            "El trabajador no esta habilitado para operar y pesar mangas.",
            status_code=422,
        )
    return worker


def _normalized_process(value):
    return str(value or "").strip().upper()


def _machine_processes(machine):
    machine_type = machine.tipo_maquina
    canonical = _normalized_process(
        machine_type.proceso if machine_type else None
    )
    if canonical:
        return {canonical}
    return {
        _normalized_process(value)
        for value in (
            machine_type.codigo if machine_type else None,
            machine_type.nombre if machine_type else None,
            machine.tipo,
        )
        if _normalized_process(value)
    }


def _resolve_machine_process(machine):
    processes = _machine_processes(machine)
    if len(processes) > 1:
        raise ScmServiceError(
            "MACHINE_PROCESS_AMBIGUOUS",
            "La maquina tiene aliases legacy de proceso incompatibles; "
            "corrija TipoMaquina.proceso.",
            status_code=422,
            details={
                "maquina_id": machine.id,
                "procesos_maquina": sorted(processes),
            },
        )
    return next(iter(processes), None)


def _validate_machine_for_operation(session, machine, order):
    if machine is None or not machine.activo or machine.estado != "OPERATIVA":
        raise ScmServiceError(
            "MACHINE_NOT_AVAILABLE",
            "La maquina de la OT no se encuentra OPERATIVA.",
            status_code=422,
            details={
                "maquina_id": machine.id if machine is not None else None,
                "estado": machine.estado if machine is not None else None,
            },
        )
    required_process, _, compatibility = resolve_order_process(order)
    if compatibility == "LEGACY_PENDIENTE":
        required_process = None
    if not required_process:
        raise ScmServiceError(
            "MACHINE_PROCESS_REQUIRED",
            "No se puede inferir el proceso de la OF para validar la maquina.",
            status_code=422,
        )
    actual_process = _resolve_machine_process(machine)
    if actual_process != required_process:
        raise ScmServiceError(
            "MACHINE_PROCESS_INCOMPATIBLE",
            "La maquina de la OT no corresponde al proceso de la OF.",
            status_code=422,
            details={
                "maquina_id": machine.id,
                "proceso_requerido": required_process,
                "proceso_maquina": actual_process,
                "procesos_maquina": sorted(_machine_processes(machine)),
            },
        )


def _resolve_color_work_for_ot(ot, raw_work_id=None, *, required=False):
    works = [item for item in ot.trabajos_ot if item.tipo == "COLOR"]
    if raw_work_id is not None:
        work_id = _uuid_value(raw_work_id, field="trabajo_color_id")
        work = next((item for item in works if item.id == work_id), None)
        if work is None:
            raise ScmServiceError(
                "TRABAJO_NO_PERTENECE_A_OT",
                "El trabajo no pertenece a la OT.",
                status_code=409,
            )
        return work
    if len(works) == 1:
        return works[0]
    if len(works) > 1 or required:
        raise ScmServiceError(
            "TRABAJO_COLOR_REQUIRED",
            "La OT contiene varios colores; indique el trabajo.",
            status_code=422,
        )
    return None


def create_fabrication_ot_header(
    session,
    *,
    actor_id,
    operation_id,
    data,
):
    """Create the machine/date/shift header without binding one color."""
    actor = load_actor(session, actor_id, capability="OT_CREAR")
    endpoint = "/ots/fabricacion"
    operation, replay = _reserve_operation(
        session, operation_id, endpoint, actor, data
    )
    if replay is not None:
        return replay
    reject_unknown_fields(
        data,
        allowed={
            "maquina_id",
            "fecha_operativa",
            "turno",
            "maquinista_predeterminado_id",
            "calidad_visitas_periodicas_previstas",
            "visitas_periodicas_previstas",
            "periodic_quota",
        },
    )
    try:
        machine = session.scalar(
            select(Maquina)
            .where(Maquina.id == data.get("maquina_id"))
            .with_for_update()
        )
        if machine is None or not machine.activo:
            raise ScmServiceError(
                "INVALID_MACHINE",
                "La maquina no esta activa.",
                status_code=422,
            )
        if machine.estado != "OPERATIVA":
            raise ScmServiceError(
                "MACHINE_NOT_AVAILABLE",
                "La maquina no se encuentra OPERATIVA.",
                status_code=422,
                details={"maquina_id": machine.id, "estado": machine.estado},
            )
        operational_date = _parse_date(data.get("fecha_operativa"))
        shift = required_text(
            data.get("turno"), field="turno", max_length=20
        ).upper()
        worker_id = data.get("maquinista_predeterminado_id")
        worker = session.get(Trabajador, worker_id) if worker_id else None
        if worker_id is not None:
            _validate_color_worker(worker)
        existing = session.scalar(
            select(RegistroDiarioProduccion)
            .where(
                RegistroDiarioProduccion.tipo_ot == "FABRICACION",
                RegistroDiarioProduccion.codigo_ot_sintetico.is_(False),
                RegistroDiarioProduccion.maquina_id == machine.id,
                RegistroDiarioProduccion.fecha == operational_date,
                RegistroDiarioProduccion.turno == shift,
                RegistroDiarioProduccion.estado != "ANULADA",
                RegistroDiarioProduccion.orden_id.is_(None),
                RegistroDiarioProduccion.orden_operacion_id.is_(None),
                RegistroDiarioProduccion.corrida_fabricacion_id.is_(None),
            )
            .with_for_update()
        )
        if existing is not None:
            raise ScmServiceError(
                "OT_MACHINE_SHIFT_ALREADY_EXISTS",
                "Ya existe una OT para la maquina, fecha y turno.",
                status_code=409,
                details={"ot_id": str(existing.public_id)},
            )
        ot = RegistroDiarioProduccion(
            public_id=uuid.uuid4(),
            codigo_ot=generar_codigo_catalogo(
                "ORDEN_TRABAJO", session=session
            ),
            codigo_ot_sintetico=False,
            estado="PLANIFICADA",
            tipo_ot="FABRICACION",
            orden_id=None,
            orden_operacion_id=None,
            corrida_fabricacion_id=None,
            maquina_id=machine.id,
            fecha=operational_date,
            turno=shift,
            created_by_id=actor.id,
            maquinista_previsto_id=worker.id if worker else None,
            maquina_codigo_snapshot=machine.codigo,
            maquina_nombre_snapshot=machine.nombre,
            calidad_visitas_periodicas_previstas=_quality_periodic_quota(
                data, default=None
            ),
        )
        session.add(ot)
        session.flush()
        response = {"ot": _serialize_ot(ot)}
        session.add(_event(
            "ORDEN_TRABAJO",
            ot.id,
            "FABRICATION_OT_HEADER_CREATED",
            actor,
            operation,
            response["ot"],
        ))
        _complete_operation(operation, response)
        session.commit()
        return response
    except IntegrityError as error:
        session.rollback()
        raise ScmServiceError(
            "OT_MACHINE_SHIFT_ALREADY_EXISTS",
            "Ya existe una OT para la maquina, fecha y turno.",
            status_code=409,
        ) from error
    except Exception:
        session.rollback()
        raise


def _create_color_work_model(
    session,
    *,
    ot,
    order,
    run,
    worker,
    actor,
    continues_from=None,
):
    _validate_color_worker(worker)
    sequence = ot.secuencia_siguiente_trabajo
    ot.secuencia_siguiente_trabajo += 1
    color = (
        session.get(ColorProduccion, run.color_produccion_id)
        if run.color_produccion_id else None
    )
    cavities = sum(
        (Decimal(item.cantidad_por_ciclo_snapshot or 0) for item in run.salidas),
        Decimal("0"),
    )
    net_weight = sum(
        (
            Decimal(item.cantidad_por_ciclo_snapshot or 0)
            * Decimal(item.peso_unitario_snapshot_g or 0)
            for item in run.salidas
        ),
        Decimal("0"),
    )
    work = ScmTrabajoOt(
        orden_trabajo_id=ot.id,
        codigo=f"{ot.codigo_ot}-TC{sequence:02d}",
        tipo="COLOR",
        secuencia=sequence,
        estado="PLANIFICADO",
        orden_operacion_id=order.id,
        continua_de_id=(continues_from.id if continues_from is not None else None),
        cantidad_objetivo_un=0,
        cantidad_confirmada_un=0,
        created_by_id=actor.id,
    )
    work.trabajo_color = ScmTrabajoColor(
        corrida_fabricacion_id=run.id,
        molde_codigo_snapshot=order.fabricacion.molde_id,
        color_id_snapshot=run.color_produccion_id,
        color_nombre_snapshot=color.nombre if color else None,
        receta_revision_id_snapshot=run.receta_revision_id,
        receta_hash_snapshot=run.receta_hash,
        cavidades_snapshot=int(cavities),
        peso_neto_snapshot_g=net_weight,
        peso_colada_snapshot_g=(run.snapshot_peso_colada_efectivo_gr or 0),
    )
    session.add(work)
    session.flush()
    personal = ScmAsignacionPersonalTrabajoOt(
        trabajo_ot_id=work.id,
        trabajador_id=worker.id,
        estado="PREVISTA",
        asignada_por_id=actor.id,
    )
    session.add(personal)
    session.flush()
    return work, personal


def _allocate_work_lines(
    session,
    *,
    work,
    plan,
    allocations,
    actor,
    personal_assignment,
):
    if not isinstance(allocations, list):
        raise ScmServiceError(
            "REQUIRED_FIELD",
            "asignaciones debe ser una lista.",
            status_code=400,
        )
    if not allocations:
        return []
    seen = set()
    created = []
    total = Decimal("0")
    for index, raw in enumerate(allocations):
        if not isinstance(raw, dict):
            raise ScmServiceError(
                "JSON_OBJECT_REQUIRED",
                "Cada asignacion debe ser un objeto.",
                status_code=400,
            )
        reject_unknown_fields(raw, allowed={"plan_linea_id", "cantidad_un"})
        line_id = raw.get("plan_linea_id")
        if line_id in seen:
            raise ScmServiceError(
                "DUPLICATE_PLAN_LINE",
                "Una linea no puede repetirse en el trabajo.",
                status_code=422,
            )
        seen.add(line_id)
        line = session.scalar(
            select(ScmPlanMangaOpLinea)
            .where(
                ScmPlanMangaOpLinea.id == line_id,
                ScmPlanMangaOpLinea.plan_id == plan.id,
            )
            .with_for_update()
        )
        if line is None or not _plan_line_belongs_to_work(line, work):
            raise ScmServiceError(
                "PLAN_LINE_NOT_FOUND",
                "La linea no pertenece a la corrida del trabajo.",
                status_code=404,
                details={"index": index},
            )
        quantity = _decimal(raw.get("cantidad_un"), "cantidad_un", integral=True)
        already = session.scalar(
            select(func.coalesce(
                func.sum(ScmAsignacionPlanMangaOt.cantidad_asignada_un), 0
            )).where(ScmAsignacionPlanMangaOt.plan_linea_id == line.id)
        )
        if Decimal(already) + quantity > Decimal(line.cantidad_objetivo_un):
            raise ScmServiceError(
                "PLAN_BALANCE_EXCEEDED",
                "La asignacion excede el saldo del plan.",
                status_code=409,
                details={"plan_linea_id": line.id},
            )
        count = int(math.ceil(quantity / Decimal(line.capacidad_efectiva_un)))
        assignment = session.scalar(
            select(ScmAsignacionPlanMangaOt)
            .where(
                ScmAsignacionPlanMangaOt.plan_linea_id == line.id,
                ScmAsignacionPlanMangaOt.trabajo_ot_id == work.id,
            )
            .with_for_update()
        )
        if assignment is None:
            assignment = ScmAsignacionPlanMangaOt(
                plan_linea_id=line.id,
                ot_id=work.orden_trabajo_id,
                trabajo_ot_id=work.id,
                cantidad_asignada_un=quantity,
                mangas_asignadas=count,
                asignada_por_id=actor.id,
            )
            session.add(assignment)
        else:
            assignment.cantidad_asignada_un = (
                Decimal(assignment.cantidad_asignada_un) + quantity
            )
            assignment.mangas_asignadas += count
        session.flush()
        created.extend(_create_mangas(
            session,
            ot=work.orden_trabajo,
            work=work,
            line=line,
            assignment=assignment,
            personal_assignment=personal_assignment,
            quantity=quantity,
            actor=actor,
            kind="NORMAL",
        ))
        total += quantity
    work.cantidad_objetivo_un = Decimal(work.cantidad_objetivo_un or 0) + total
    return created


_CONTINUITY_SHIFT_ORDER = {
    "DIA": 10,
    "DIURNO": 10,
    "NOCHE": 20,
    "NOCTURNO": 20,
    "EXTRA": 30,
}


def _continuity_target_is_later(source_ot, target_ot):
    if target_ot.fecha != source_ot.fecha:
        return target_ot.fecha > source_ot.fecha
    source_rank = _CONTINUITY_SHIFT_ORDER.get(
        str(source_ot.turno or "").strip().upper()
    )
    target_rank = _CONTINUITY_SHIFT_ORDER.get(
        str(target_ot.turno or "").strip().upper()
    )
    return (
        source_rank is not None
        and target_rank is not None
        and target_rank > source_rank
    )


def _validate_continuity_target(*, manga, segment, target_work):
    source_work = segment.trabajo
    source_ot = source_work.orden_trabajo
    target_ot = target_work.orden_trabajo
    if source_work.id == target_work.id or source_ot.id == target_ot.id:
        raise ScmServiceError(
            "CONTINUITY_TARGET_SAME_OT",
            "La continuidad requiere una OT de turno distinta.",
            status_code=409,
        )
    if not _continuity_target_is_later(source_ot, target_ot):
        raise ScmServiceError(
            "CONTINUITY_TARGET_PRECEDES_SOURCE",
            "La OT destino debe pertenecer a una fecha/turno posterior al corte.",
            status_code=409,
        )
    if source_ot.maquina_id != target_ot.maquina_id:
        raise ScmServiceError(
            "CONTINUITY_MACHINE_MISMATCH",
            "La manga debe continuar en la misma maquina durante el piloto.",
            status_code=409,
        )
    source_color = source_work.trabajo_color
    target_color = target_work.trabajo_color
    if (
        source_color is None
        or target_color is None
        or source_work.orden_operacion_id != target_work.orden_operacion_id
        or source_color.corrida_fabricacion_id
        != target_color.corrida_fabricacion_id
        or source_color.color_id_snapshot != target_color.color_id_snapshot
        or source_color.receta_revision_id_snapshot
        != target_color.receta_revision_id_snapshot
        or source_color.receta_hash_snapshot != target_color.receta_hash_snapshot
        or not _plan_line_belongs_to_work(manga.plan_linea, target_work)
    ):
        raise ScmServiceError(
            "CONTINUITY_CONTEXT_MISMATCH",
            "La OT destino no conserva la misma OF, corrida, color, receta y salida.",
            status_code=409,
        )


def _continuity_candidate_payload(manga):
    segment = _latest_manga_segment(manga)
    source_work = segment.trabajo if segment else manga.trabajo
    source_assignment = (
        segment.asignacion_personal_trabajo
        if segment else manga.asignacion_personal_trabajo
    )
    control = segment.control_peso if segment else None
    is_kg = (
        manga.lote_articulo is not None
        and manga.lote_articulo.articulo is not None
        and manga.lote_articulo.articulo.unidad_inventario == "KG"
    )
    assigned = Decimal(manga.cantidad_asignada_un)
    boundary = (
        Decimal(segment.cantidad_fin_kg)
        if is_kg and segment and segment.cantidad_fin_kg is not None
        else Decimal(segment.cantidad_fin_un or 0) if segment else Decimal("0")
    )
    return {
        "manga": _serialize_manga(manga),
        "origen": {
            "ot_id": str(source_work.orden_trabajo.public_id),
            "ot_codigo": source_work.orden_trabajo.codigo_ot,
            "fecha_operativa": source_work.orden_trabajo.fecha.isoformat(),
            "turno": source_work.orden_trabajo.turno,
            "trabajo_color_id": str(source_work.id),
            "trabajo_color_codigo": source_work.codigo,
            "maquinista": (
                source_assignment.trabajador.nombre_completo
                if source_assignment and source_assignment.trabajador else None
            ),
        },
        "control_frontera": control.to_dict() if control else None,
        "unidad_evidencia": "KG" if is_kg else "UN",
        "conteo_acumulado_un": None if is_kg else _compact_number(boundary),
        "cantidad_pendiente_un": None if is_kg else _compact_number(assigned - boundary),
        "frontera_kg": _compact_number(boundary) if is_kg else None,
        "qr_preservado": True,
    }


def list_pending_manga_continuities(
    session, *, actor_id, ot_id, corrida_fabricacion_id
):
    load_actor(session, actor_id, capability="OT_VER")
    target_ot = session.scalar(
        select(RegistroDiarioProduccion).where(
            RegistroDiarioProduccion.public_id == ot_id,
            RegistroDiarioProduccion.tipo_ot == "FABRICACION",
        )
    )
    if target_ot is None:
        raise ScmServiceError(
            "OT_NOT_FOUND", "La OT de fabricacion no existe.", status_code=404
        )
    if target_ot.estado not in {"PLANIFICADA", "EN_EJECUCION"}:
        return {"items": []}
    run_id = _uuid_value(
        corrida_fabricacion_id, field="corrida_fabricacion_id"
    )
    candidates = session.scalars(
        select(ScmManga)
        .join(ScmTrabajoOt, ScmTrabajoOt.id == ScmManga.trabajo_ot_id)
        .join(ScmTrabajoColor, ScmTrabajoColor.trabajo_ot_id == ScmTrabajoOt.id)
        .join(
            RegistroDiarioProduccion,
            RegistroDiarioProduccion.id == ScmTrabajoOt.orden_trabajo_id,
        )
        .where(
            ScmManga.estado == "CONTINUIDAD_PENDIENTE",
            ScmTrabajoColor.corrida_fabricacion_id == run_id,
            RegistroDiarioProduccion.maquina_id == target_ot.maquina_id,
            RegistroDiarioProduccion.id != target_ot.id,
            RegistroDiarioProduccion.fecha <= target_ot.fecha,
        )
        .order_by(ScmManga.created_at, ScmManga.id)
    ).unique().all()
    items = []
    for manga in candidates:
        segment = _latest_manga_segment(manga)
        is_kg = (
            manga.lote_articulo is not None
            and manga.lote_articulo.articulo is not None
            and manga.lote_articulo.articulo.unidad_inventario == "KG"
        )
        if segment is None or segment.estado != "CERRADO" or segment.control_peso is None:
            continue
        boundary = Decimal(
            segment.cantidad_fin_kg if is_kg else segment.cantidad_fin_un or 0
        )
        if (is_kg and boundary <= 0) or (
            not is_kg and boundary >= Decimal(manga.cantidad_asignada_un)
        ):
            continue
        if not _continuity_target_is_later(segment.trabajo.orden_trabajo, target_ot):
            continue
        items.append(_continuity_candidate_payload(manga))
    return {"items": items}


def _attach_continuity_mangas(
    session, *, work, personal_assignment, manga_ids, actor, operation
):
    if not isinstance(manga_ids, list) or not manga_ids:
        return []
    load_actor(session, actor.id, capability="MANGA_TRANSFERIR_OT")
    canonical_ids = [
        _uuid_value(value, field="continuidad_manga_ids")
        for value in manga_ids
    ]
    if len(set(canonical_ids)) != len(canonical_ids):
        raise ScmServiceError(
            "DUPLICATE_CONTINUITY_MANGA",
            "Una manga abierta no puede repetirse en la continuidad.",
            status_code=422,
        )
    attached = []
    for public_id in canonical_ids:
        manga = session.scalar(
            select(ScmManga)
            .where(ScmManga.public_id == public_id)
            .with_for_update()
        )
        if manga is None:
            raise ScmServiceError(
                "MANGA_NOT_FOUND", "La manga abierta no existe.", status_code=404
            )
        segments = session.scalars(
            select(ScmTramoMangaTrabajo)
            .where(ScmTramoMangaTrabajo.manga_id == manga.id)
            .order_by(ScmTramoMangaTrabajo.secuencia)
            .with_for_update()
        ).all()
        segment = segments[-1] if segments else None
        if (
            manga.estado != "CONTINUIDAD_PENDIENTE"
            or segment is None
            or segment.estado != "CERRADO"
            or segment.control_peso is None
        ):
            raise ScmServiceError(
                "MANGA_CONTINUITY_NOT_PENDING",
                "La manga no posee un corte vigente pendiente de continuidad.",
                status_code=409,
            )
        _validate_continuity_target(
            manga=manga, segment=segment, target_work=work
        )
        is_kg = (
            manga.lote_articulo is not None
            and manga.lote_articulo.articulo is not None
            and manga.lote_articulo.articulo.unidad_inventario == "KG"
        )
        boundary = (
            Decimal(segment.cantidad_fin_kg)
            if is_kg else Decimal(segment.cantidad_fin_un)
        )
        remaining = (
            None if is_kg
            else Decimal(manga.cantidad_asignada_un) - boundary
        )
        if not is_kg and remaining <= 0:
            raise ScmServiceError(
                "MANGA_ALREADY_COMPLETE",
                "El conteo de frontera ya completo la manga.",
                status_code=409,
            )
        source_plan_id = segment.asignacion_plan_id or manga.asignacion_id
        source_plan = (
            session.get(ScmAsignacionPlanMangaOt, source_plan_id)
            if not is_kg and source_plan_id is not None else None
        )
        if not is_kg and (
            source_plan is None
            or Decimal(source_plan.cantidad_asignada_un) < remaining
            or Decimal(segment.trabajo.cantidad_objetivo_un) < remaining
        ):
            raise ScmServiceError(
                "PLAN_ASSIGNMENT_INCONSISTENT",
                "El cupo del trabajo origen no permite transferir el remanente.",
                status_code=409,
            )
        target_plan = session.scalar(
            select(ScmAsignacionPlanMangaOt)
            .where(
                ScmAsignacionPlanMangaOt.plan_linea_id == manga.plan_linea_id,
                ScmAsignacionPlanMangaOt.trabajo_ot_id == work.id,
            )
            .with_for_update()
        )
        if target_plan is None and not is_kg:
            target_plan = ScmAsignacionPlanMangaOt(
                plan_linea_id=manga.plan_linea_id,
                ot_id=work.orden_trabajo_id,
                trabajo_ot_id=work.id,
                cantidad_asignada_un=Decimal("0"),
                mangas_asignadas=0,
                asignada_por_id=actor.id,
            )
            session.add(target_plan)
            session.flush()
        if not is_kg:
            source_plan.cantidad_asignada_un = (
                Decimal(source_plan.cantidad_asignada_un) - remaining
            )
            target_plan.cantidad_asignada_un = (
                Decimal(target_plan.cantidad_asignada_un) + remaining
            )
            segment.trabajo.cantidad_objetivo_un = (
                Decimal(segment.trabajo.cantidad_objetivo_un) - remaining
            )
            segment.trabajo.version += 1
            work.cantidad_objetivo_un = (
                Decimal(work.cantidad_objetivo_un or 0) + remaining
            )
        next_segment = ScmTramoMangaTrabajo(
            manga=manga,
            trabajo=work,
            asignacion_personal_trabajo=personal_assignment,
            asignacion_plan_id=target_plan.id if target_plan is not None else None,
            secuencia=segment.secuencia + 1,
            estado="PROGRAMADO",
            cantidad_inicio_un=Decimal("0") if is_kg else boundary,
            cantidad_atribuida_un=0,
            cantidad_inicio_kg=boundary if is_kg else None,
            cantidad_atribuida_kg=Decimal("0") if is_kg else None,
            calidad_evidencia_kg="MEDIDA_DIRECTA" if is_kg else None,
            created_by_id=actor.id,
            operation_id=operation.operation_id,
        )
        session.add(next_segment)
        manga.estado = "EN_LLENADO"
        manga.version += 1
        attached.append(manga)
    session.flush()
    return attached


def add_color_work(
    session,
    *,
    actor_id,
    ot_id,
    operation_id,
    data,
):
    actor = load_actor(session, actor_id, capability="OT_CREAR")
    endpoint = f"/ots/{ot_id}/trabajos-color"
    operation, replay = _reserve_operation(
        session, operation_id, endpoint, actor, data
    )
    if replay is not None:
        return replay
    # Continuity can change the physical segment that an audited KG
    # correction projects.  Serialize both writers before either reads its
    # eligibility state.
    acquire_kg_productive_write_lock(session)
    reject_unknown_fields(
        data,
        allowed={
            "corrida_fabricacion_id",
            "maquinista_id",
            "asignaciones",
            "continua_de_id",
            "continuidad_manga_ids",
        },
    )
    try:
        # Lock protocol is aggregate OF -> existing child work -> physical OT.
        # Read the OT identity first, then take the OF guard lock before the
        # ordered child/OT locks so this insertion cannot deadlock lifecycle.
        ot = session.scalar(
            select(RegistroDiarioProduccion)
            .where(RegistroDiarioProduccion.public_id == ot_id)
        )
        if (
            ot is None
            or ot.codigo_ot_sintetico
            or ot.tipo_ot != "FABRICACION"
        ):
            raise ScmServiceError(
                "OT_NOT_FOUND", "La OT de fabricacion no existe.", status_code=404
            )
        ensure_of_accepts_execution_write(session, ot.orden_operacion_id, action="crear trabajo")
        # Lifecycle commands lock the OF and then every existing child work
        # before touching the shared OT.  Acquire the same ordered child set
        # here; otherwise a pause holding work -> OT could deadlock an
        # insertion holding OT -> duplicate-work row.
        session.scalars(
            select(ScmTrabajoOt)
            .where(ScmTrabajoOt.orden_trabajo_id == ot.id)
            .order_by(ScmTrabajoOt.id)
            .with_for_update(of=ScmTrabajoOt)
        ).all()
        ot = session.scalar(
            select(RegistroDiarioProduccion)
            .where(RegistroDiarioProduccion.public_id == ot_id)
            .with_for_update()
        )
        if ot.estado not in ("PLANIFICADA", "EN_EJECUCION"):
            raise ScmServiceError(
                "INVALID_STATE_TRANSITION",
                "La OT no admite nuevos trabajos de color.",
                status_code=409,
            )
        run_id = _uuid_value(
            data.get("corrida_fabricacion_id"),
            field="corrida_fabricacion_id",
        )
        run = session.scalar(
            select(ScmCorridaFabricacion)
            .where(ScmCorridaFabricacion.id == run_id)
            # ColorProduccion usa eager LEFT JOIN. PostgreSQL no permite
            # FOR UPDATE sobre el lado nullable de ese join; el agregado que
            # se modifica y debe bloquearse es exclusivamente la corrida.
            .with_for_update(of=ScmCorridaFabricacion)
        )
        if run is None or run.estado not in ("LIBERADA", "EN_EJECUCION"):
            raise ScmServiceError(
                "OF_CORRIDA_REQUIRED",
                "La corrida no existe o no esta liberada.",
                status_code=422,
            )
        continues_from = None
        if data.get("continua_de_id") is not None:
            continues_from = _load_color_work(
                session,
                _uuid_value(data.get("continua_de_id"), field="continua_de_id"),
                lock=True,
            )
            if continues_from.orden_trabajo_id != ot.id:
                raise ScmServiceError(
                    "TRABAJO_NO_PERTENECE_A_OT",
                    "La continuacion debe permanecer en la misma OT.",
                    status_code=409,
                )
            if continues_from.estado not in {"PAUSADO", "COMPLETADO", "ANULADO"}:
                raise ScmServiceError(
                    "CONTINUATION_SOURCE_NOT_CLOSED",
                    "El trabajo anterior debe estar pausado o terminal.",
                    status_code=409,
                )
            previous_color = continues_from.trabajo_color
            if previous_color.color_id_snapshot != run.color_produccion_id:
                raise ScmServiceError(
                    "CONTINUATION_COLOR_MISMATCH",
                    "Una continuacion debe conservar el mismo color productivo.",
                    status_code=409,
                )
        duplicate = session.scalar(
            select(ScmTrabajoOt)
            .join(ScmTrabajoColor)
            .where(
                ScmTrabajoOt.orden_trabajo_id == ot.id,
                ScmTrabajoOt.estado != "ANULADO",
                ScmTrabajoColor.corrida_fabricacion_id == run.id,
            )
            .with_for_update()
        )
        if duplicate is not None and continues_from is None:
            raise ScmServiceError(
                "COLOR_WORK_ALREADY_EXISTS",
                "La corrida ya posee un trabajo en esta OT; reanudelo.",
                status_code=409,
                details={"trabajo_color_id": str(duplicate.id)},
            )
        order = _load_fabrication_order(
            session, run.orden_fabricacion_id, lock=True
        )
        machine = session.scalar(
            select(Maquina)
            .where(Maquina.id == ot.maquina_id)
            .with_for_update()
        )
        _validate_machine_for_operation(session, machine, order)
        if continues_from is not None:
            previous_color = continues_from.trabajo_color
            unchanged = (
                previous_color.corrida_fabricacion_id == run.id
                and previous_color.molde_codigo_snapshot
                == order.fabricacion.molde_id
                and previous_color.receta_revision_id_snapshot
                == run.receta_revision_id
                and previous_color.receta_hash_snapshot == run.receta_hash
            )
            if unchanged:
                raise ScmServiceError(
                    "COLOR_WORK_CONTEXT_UNCHANGED_USE_RESUME",
                    "El contexto no cambio; reanude el trabajo anterior.",
                    status_code=409,
                    details={"trabajo_color_id": str(continues_from.id)},
                )
        if order.estado not in ("LIBERADA", "PROGRAMADA", "EN_EJECUCION"):
            raise ScmServiceError(
                "OF_NOT_RELEASABLE",
                "La OF debe estar liberada para programar el trabajo.",
                status_code=409,
            )
        plan = session.scalar(
            select(ScmPlanMangaOp)
            .where(
                ScmPlanMangaOp.orden_operacion_id == order.id,
                ScmPlanMangaOp.estado == "ACTIVO",
            )
            .with_for_update()
        )
        if plan is None:
            raise ScmServiceError(
                "PACKAGING_RULE_MISSING",
                "La OF aun no tiene un plan de mangas activo.",
                status_code=422,
            )
        worker_id = data.get("maquinista_id") or ot.maquinista_previsto_id
        worker = session.get(Trabajador, worker_id)
        _validate_color_worker(worker)
        work, personal = _create_color_work_model(
            session,
            ot=ot,
            order=order,
            run=run,
            worker=worker,
            actor=actor,
            continues_from=continues_from,
        )
        allocations = data.get("asignaciones")
        continuity_ids = data.get("continuidad_manga_ids")
        if allocations is None:
            allocations = []
        if continuity_ids is None:
            continuity_ids = []
        if not isinstance(continuity_ids, list):
            raise ScmServiceError(
                "JSON_ARRAY_REQUIRED",
                "continuidad_manga_ids debe ser una lista.",
                status_code=400,
            )
        mangas = _allocate_work_lines(
            session,
            work=work,
            plan=plan,
            allocations=allocations,
            actor=actor,
            personal_assignment=personal,
        )
        inherited = _attach_continuity_mangas(
            session,
            work=work,
            personal_assignment=personal,
            manga_ids=continuity_ids,
            actor=actor,
            operation=operation,
        )
        if order.estado == "LIBERADA":
            order.estado = "PROGRAMADA"
            order.version += 1
            project_production_orders_for_operation(
                session,
                operation_order=order,
                actor=actor,
                operation=operation,
            )
        session.flush()
        session.expire(ot, ["trabajos_ot"])
        response = {
            "ot": _serialize_ot(ot),
            "trabajo_color": _serialize_color_work(work),
            "mangas": [
                _serialize_manga(item) for item in [*mangas, *inherited]
            ],
            "continuidades_vinculadas": [
                _serialize_manga(item) for item in inherited
            ],
        }
        session.add(_event(
            "TRABAJO_COLOR",
            work.id,
            "COLOR_WORK_ADDED",
            actor,
            operation,
            response["trabajo_color"],
        ))
        _complete_operation(operation, response)
        session.commit()
        return response
    except Exception:
        session.rollback()
        raise


def _terminal_manga_states():
    return {
        "PESADA",
        "ETIQUETADA_FINAL",
        "PENDIENTE_RECEPCION_ALMACEN",
        "RECIBIDA",
        "DESPACHADA_CLIENTE_MN31",
        "DESPACHO_MN31_REVERTIDO",
        "ANULADA",
    }


def _annul_unweighed_manga_model(manga, *, actor, reason):
    returned = Decimal("0")
    if manga.tipo == "NORMAL" and manga.asignacion is not None:
        returned = Decimal(manga.cantidad_asignada_un)
        manga.asignacion.cantidad_asignada_un = max(
            Decimal(manga.asignacion.cantidad_asignada_un) - returned,
            Decimal("0"),
        )
        manga.asignacion.mangas_asignadas = max(
            int(manga.asignacion.mangas_asignadas) - 1,
            0,
        )
        if manga.trabajo is not None:
            manga.trabajo.cantidad_objetivo_un = max(
                Decimal(manga.trabajo.cantidad_objetivo_un) - returned,
                Decimal("0"),
            )
            manga.trabajo.version += 1
    manga.estado = "ANULADA"
    manga.anulada_at = utc_now()
    manga.anulada_por_id = actor.id
    manga.motivo_anulacion = reason
    manga.version += 1
    for label in manga.etiquetas:
        if label.estado != "INVALIDADA":
            label.estado = "INVALIDADA"
            label.invalidada_por_id = actor.id
            label.invalidada_at = utc_now()
            label.motivo_invalidacion = f"Manga anulada: {reason}"
    return returned


def _activate_work_assignment(session, *, work, actor):
    current = _active_work_assignment(work)
    if current is not None:
        return current
    planned = next(
        (
            item for item in reversed(work.asignaciones_personal)
            if item.estado == "PREVISTA"
        ),
        None,
    )
    if planned is not None:
        planned.estado = "ACTIVA"
        planned.iniciada_at = utc_now()
        planned.version += 1
        return planned
    previous = next(
        (
            item for item in reversed(work.asignaciones_personal)
            if item.estado == "CERRADA"
        ),
        None,
    )
    worker_id = (
        previous.trabajador_id
        if previous is not None
        else work.orden_trabajo.maquinista_previsto_id
    )
    if worker_id is None:
        raise ScmServiceError(
            "INVALID_WORKER",
            "El trabajo requiere una asignacion personal antes de iniciar.",
            status_code=422,
        )
    current = ScmAsignacionPersonalTrabajoOt(
        trabajo_ot_id=work.id,
        trabajador_id=worker_id,
        estado="ACTIVA",
        asignada_por_id=actor.id,
        iniciada_at=utc_now(),
        motivo="Reanudacion del trabajo de color",
    )
    session.add(current)
    session.flush()
    return current


def _close_work_assignment(
    work, *, actor, cancelled=False, terminal=False, reason=None
):
    active = _active_work_assignment(work)
    if terminal:
        targets = [
            item for item in work.asignaciones_personal
            if item.estado in {"ACTIVA", "PREVISTA"}
        ]
    else:
        targets = [active] if active is not None else []
    for current in targets:
        current.estado = (
            "CANCELADA"
            if cancelled or current.estado == "PREVISTA"
            else "CERRADA"
        )
        current.finalizada_at = utc_now()
        current.finalizada_por_id = actor.id
        current.motivo = reason or current.motivo
        current.version += 1


def _recompute_parent_state(session, work):
    # Lifecycle commands serialize OF -> work -> OT.  Re-acquire the shared OT
    # row explicitly after the work lock so a sibling OF cannot observe or
    # overwrite a partially recomputed parent state.
    parent = session.scalar(
        select(RegistroDiarioProduccion)
        .where(RegistroDiarioProduccion.id == work.orden_trabajo_id)
        .with_for_update(of=RegistroDiarioProduccion)
    )
    if parent is None:
        raise ScmServiceError(
            "OT_NOT_FOUND",
            "La OT compartida ya no existe; no se puede recalcular su estado.",
            status_code=409,
        )
    states = session.scalars(
        select(ScmTrabajoOt.estado).where(
            ScmTrabajoOt.orden_trabajo_id == parent.id
        )
    ).all()
    if any(item == "EN_EJECUCION" for item in states):
        parent.estado = "EN_EJECUCION"
        parent.cerrada_at = None
    else:
        # A terminal/paused queue remains open so the supervisor may add a
        # later color in the same shift. Closing the physical OT is explicit.
        parent.estado = "EN_EJECUCION" if parent.iniciada_at else "PLANIFICADA"
        parent.cerrada_at = None
    parent.version += 1


def _active_prepared_reservations_for_work(session, work_id):
    return session.scalars(
        select(ScmReservaMaterialPreparado)
        .where(
            ScmReservaMaterialPreparado.trabajo_ot_id == work_id,
            ScmReservaMaterialPreparado.estado == "ACTIVA",
        )
        .order_by(ScmReservaMaterialPreparado.id)
        .with_for_update(of=ScmReservaMaterialPreparado)
    ).unique().all()


def _lock_prepared_reservations_for_work_cancel(session, work_id):
    previews = session.scalars(
        select(ScmReservaMaterialPreparado)
        .where(
            ScmReservaMaterialPreparado.trabajo_ot_id == work_id,
            ScmReservaMaterialPreparado.estado == "ACTIVA",
        )
        .order_by(ScmReservaMaterialPreparado.id)
    ).unique().all()
    if not previews:
        return []
    requirement_ids = sorted({value.requerimiento_id for value in previews})
    assignment_ids = sorted({value.asignacion_id for value in previews})
    location_ids = sorted({value.ubicacion_origen_id for value in previews})
    bag_ids = sorted({value.bolsa_id for value in previews})
    delivery_ids = sorted({
        value.emision.id for value in previews if value.emision is not None
    })
    session.scalars(
        select(ScmRequerimientoMaterialPreparado)
        .where(ScmRequerimientoMaterialPreparado.id.in_(requirement_ids))
        .order_by(ScmRequerimientoMaterialPreparado.id)
        .with_for_update(of=ScmRequerimientoMaterialPreparado)
    ).all()
    session.scalars(
        select(ScmAsignacionRequerimientoPreparacion)
        .where(ScmAsignacionRequerimientoPreparacion.id.in_(assignment_ids))
        .order_by(ScmAsignacionRequerimientoPreparacion.id)
        .with_for_update(of=ScmAsignacionRequerimientoPreparacion)
    ).all()
    session.scalars(
        select(ScmUbicacionInventario)
        .where(ScmUbicacionInventario.id.in_(location_ids))
        .order_by(ScmUbicacionInventario.id)
        .with_for_update(of=ScmUbicacionInventario)
    ).all()
    balance_filters = [
        and_(
            ScmSaldoMaterialPreparado.receta_revision_id
            == value.requerimiento.receta_revision_id,
            ScmSaldoMaterialPreparado.ubicacion_id
            == value.ubicacion_origen_id,
        )
        for value in previews
    ]
    session.scalars(
        select(ScmSaldoMaterialPreparado)
        .where(or_(*balance_filters))
        .order_by(ScmSaldoMaterialPreparado.id)
        .with_for_update(of=ScmSaldoMaterialPreparado)
    ).all()
    session.scalars(
        select(ScmBolsaMaterialPreparado)
        .where(ScmBolsaMaterialPreparado.id.in_(bag_ids))
        .order_by(ScmBolsaMaterialPreparado.id)
        .with_for_update(of=ScmBolsaMaterialPreparado)
    ).all()
    reservations = session.scalars(
        select(ScmReservaMaterialPreparado)
        .where(
            ScmReservaMaterialPreparado.id.in_([value.id for value in previews]),
            ScmReservaMaterialPreparado.estado == "ACTIVA",
        )
        .order_by(ScmReservaMaterialPreparado.id)
        .with_for_update(of=ScmReservaMaterialPreparado)
    ).unique().all()
    if delivery_ids:
        session.scalars(
            select(ScmEmisionMaterialPreparado)
            .where(ScmEmisionMaterialPreparado.id.in_(delivery_ids))
            .order_by(ScmEmisionMaterialPreparado.id)
            .with_for_update(of=ScmEmisionMaterialPreparado)
        ).all()
    return reservations


def _cancel_prepared_reservations_before_dispatch(
    session, *, work, actor, operation, reason,
):
    reservations = _lock_prepared_reservations_for_work_cancel(
        session, work.id
    )
    in_custody = [
        reservation
        for reservation in reservations
        if reservation.emision is not None
        and reservation.emision.estado in ("EN_TRANSITO", "RECIBIDA_MAQUINA")
    ]
    if in_custody:
        raise ScmServiceError(
            "PREPARED_RESERVATION_RETURN_REQUIRED",
            "Retorna las bolsas despachadas antes de anular el trabajo.",
            status_code=409,
            details={
                "reservas": [str(value.id) for value in in_custody],
                "entregas": [
                    str(value.emision.id) for value in in_custody
                ],
            },
        )
    for reservation in reservations:
        delivery = reservation.emision
        if delivery is not None and delivery.estado not in (
            "PREPARADA", "CANCELADA"
        ):
            raise ScmServiceError(
                "PREPARED_RESERVATION_NOT_RELEASABLE",
                "La reserva de material preparado requiere resolucion previa.",
                status_code=409,
                details={"reserva_id": str(reservation.id)},
            )
        requirement = reservation.requerimiento
        bag = session.scalar(
            select(ScmBolsaMaterialPreparado)
            .where(ScmBolsaMaterialPreparado.id == reservation.bolsa_id)
            .with_for_update(of=ScmBolsaMaterialPreparado)
        )
        balance = session.scalar(
            select(ScmSaldoMaterialPreparado)
            .where(
                ScmSaldoMaterialPreparado.receta_revision_id
                == requirement.receta_revision_id,
                ScmSaldoMaterialPreparado.ubicacion_id
                == reservation.ubicacion_origen_id,
            )
            .with_for_update(of=ScmSaldoMaterialPreparado)
        )
        quantity = Decimal(reservation.cantidad_kg)
        if (
            bag is None
            or bag.estado != "RESERVADA"
            or bag.ubicacion_id != reservation.ubicacion_origen_id
            or balance is None
            or Decimal(balance.cantidad_reservada_kg) < quantity
        ):
            raise ScmServiceError(
                "PREPARED_MATERIAL_BALANCE_INCONSISTENT",
                "La reserva no conserva una bolsa y saldo liberables.",
                status_code=409,
                details={"reserva_id": str(reservation.id)},
            )
        balance.cantidad_reservada_kg = (
            Decimal(balance.cantidad_reservada_kg) - quantity
        )
        balance.version += 1
        bag.estado = "DISPONIBLE"
        bag.version += 1
        reservation.estado = "CANCELADA"
        reservation.version += 1
        if delivery is not None:
            delivery.estado = "CANCELADA"
            delivery.closed_by_id = actor.id
            delivery.cancelled_at = utc_now()
            delivery.version += 1
        session.add(ScmMovimientoMaterialPreparado(
            saldo_id=balance.id,
            bolsa_id=bag.id,
            tipo="LIBERACION_RESERVA",
            delta_fisico_kg=Decimal("0.000"),
            delta_reservado_kg=-quantity,
            delta_no_disponible_kg=Decimal("0.000"),
            saldo_fisico_resultante_kg=balance.cantidad_fisica_kg,
            saldo_reservado_resultante_kg=balance.cantidad_reservada_kg,
            saldo_no_disponible_resultante_kg=(
                balance.cantidad_no_disponible_kg
            ),
            motivo=reason,
                actor_id=actor.id,
                operation_id=uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    f"{operation.operation_id}:AUTO-RELEASE:{reservation.id}",
                ),
            ))


def _pending_inline_reservations_for_work(
    session, work_id, *, lock=False
):
    statement = (
        select(ScmReservaWipSalida)
        .join(
            ScmSaldoWipSalida,
            ScmSaldoWipSalida.id == ScmReservaWipSalida.saldo_id,
        )
        .where(
            ScmSaldoWipSalida.trabajo_color_id == work_id,
            ScmReservaWipSalida.estado
            == "CREDITO_EN_LINEA_PENDIENTE",
        )
        .order_by(ScmReservaWipSalida.id)
    )
    if lock:
        statement = statement.with_for_update(of=ScmReservaWipSalida)
    return session.scalars(statement).all()


def transition_color_work(
    session,
    *,
    actor_id,
    work_id,
    operation_id,
    data,
    action,
):
    allowed_actions = {"iniciar", "pausar", "reanudar", "completar", "anular"}
    if action not in allowed_actions:
        raise ScmServiceError(
            "INVALID_ACTION", "La accion del trabajo no es valida.", status_code=404
        )
    capability = (
        "OT_INICIAR" if action in {"iniciar", "pausar", "reanudar"}
        else "OT_CERRAR"
    )
    actor = load_actor(session, actor_id, capability=capability)
    endpoint = f"/trabajos-color/{work_id}/{action}"
    operation, replay = _reserve_operation(
        session, operation_id, endpoint, actor, data
    )
    if replay is not None:
        return replay
    # A terminal Trabajo state is a correction blocker.  Share the same
    # transaction lock so correction and transition cannot both validate an
    # obsolete state.
    acquire_kg_productive_write_lock(session)
    reject_unknown_fields(data, allowed={"version", "motivo"})
    try:
        # Lock the aggregate OF before the child work.  Lifecycle commands
        # use the same order->work protocol; probing the FK first avoids a
        # work->OF deadlock while preserving the normal not-found response.
        operation_owner = session.scalar(
            select(ScmTrabajoOt.orden_operacion_id).where(
                ScmTrabajoOt.id == work_id,
                ScmTrabajoOt.tipo == "COLOR",
            )
        )
        if operation_owner is None:
            _load_color_work(session, work_id)
        ensure_of_accepts_execution_write(
            session,
            operation_owner,
            action=f"{action} trabajo",
        )
        work = _load_color_work(session, work_id, lock=True)
        _validate_work_parent(work)
        version = expected_version(data.get("version"))
        if work.version != version:
            raise ScmServiceError(
                "VERSION_CONFLICT",
                "El trabajo fue modificado por otra operacion.",
                status_code=409,
            )
        before = _serialize_color_work(work)
        now = utc_now()
        transition = {
            "iniciar": ({"PLANIFICADO"}, "EN_EJECUCION"),
            "pausar": ({"EN_EJECUCION"}, "PAUSADO"),
            "reanudar": ({"PAUSADO"}, "EN_EJECUCION"),
            # A paused color can be completed after its last deferred manga
            # is weighed while a different color keeps the machine running.
            "completar": ({"EN_EJECUCION", "PAUSADO"}, "COMPLETADO"),
        }
        if action == "anular":
            if work.estado not in {"PLANIFICADO", "PAUSADO"}:
                raise ScmServiceError(
                    "INVALID_STATE_TRANSITION",
                    "Solo un trabajo planificado o pausado puede anularse.",
                    status_code=409,
                )
            inherited_open = [
                item for item in (getattr(work, "tramos_manga", ()) or ())
                if item.secuencia > 1
                and item.estado in {"PROGRAMADO", "ACTIVO"}
            ]
            if inherited_open:
                raise ScmServiceError(
                    "WORK_HAS_OPEN_CONTINUITIES",
                    "El trabajo posee mangas heredadas; reprograme su continuidad antes de anularlo.",
                    status_code=409,
                    details={"pending": len(inherited_open)},
                )
            non_reversible = [
                manga for manga in work.mangas
                if manga.estado in _terminal_manga_states() - {"ANULADA"}
            ]
            if non_reversible:
                raise ScmServiceError(
                    "WORK_HAS_PRODUCTION_FACTS",
                    "El trabajo posee mangas pesadas o recibidas y no puede anularse.",
                    status_code=409,
                )
            pending_inline = _pending_inline_reservations_for_work(
                session, work.id, lock=True
            )
            if pending_inline:
                raise ScmServiceError(
                    "WORK_HAS_PENDING_INLINE_RESERVATIONS",
                    "Concilia o libera las reservas de producción en línea antes de anular el trabajo.",
                    status_code=409,
                    details={
                        "reservas": [
                            str(item.id) for item in pending_inline
                        ],
                    },
                )
            applied_inline = session.scalars(
                select(ScmReservaWipSalida)
                .join(
                    ScmSaldoWipSalida,
                    ScmSaldoWipSalida.id
                    == ScmReservaWipSalida.saldo_id,
                )
                .where(
                    ScmSaldoWipSalida.trabajo_color_id == work.id,
                    ScmReservaWipSalida.cantidad_aplicada > 0,
                )
                .order_by(ScmReservaWipSalida.id)
                .with_for_update(of=ScmReservaWipSalida)
            ).all()
            if applied_inline:
                raise ScmServiceError(
                    "WORK_HAS_PRODUCTION_FACTS",
                    "El trabajo ya acreditó salidas consumidas en Armado y no puede anularse.",
                    status_code=409,
                    details={
                        "reservas": [
                            str(item.id) for item in applied_inline
                        ],
                    },
                )
            reason = required_text(
                data.get("motivo"), field="motivo", max_length=500
            )
            _cancel_prepared_reservations_before_dispatch(
                session,
                work=work,
                actor=actor,
                operation=operation,
                reason=reason,
            )
            for manga in work.mangas:
                if manga.estado != "ANULADA":
                    _annul_unweighed_manga_model(
                        manga, actor=actor, reason=reason
                    )
            work.estado = "ANULADO"
            work.anulada_at = now
            work.anulada_por_id = actor.id
            work.motivo_anulacion = reason
            _close_work_assignment(
                work,
                actor=actor,
                cancelled=True,
                terminal=True,
                reason=reason,
            )
            event_type = "COLOR_WORK_CANCELLED"
        else:
            expected_states, target_state = transition[action]
            if work.estado not in expected_states:
                raise ScmServiceError(
                    "INVALID_STATE_TRANSITION",
                    "El trabajo no se encuentra en un estado valido para la accion.",
                    status_code=409,
                )
            if target_state == "EN_EJECUCION":
                # Serialize every start/resume by physical machine and parent
                # OT. This closes the race between two different headers that
                # both observe the machine as idle before either commits.
                session.scalar(
                    select(Maquina)
                    .where(Maquina.id == work.orden_trabajo.maquina_id)
                    .with_for_update()
                )
                session.scalar(
                    select(RegistroDiarioProduccion)
                    .where(
                        RegistroDiarioProduccion.id
                        == work.orden_trabajo_id
                    )
                    .with_for_update()
                )
                running_same_ot = session.scalar(
                    select(ScmTrabajoOt).where(
                        ScmTrabajoOt.orden_trabajo_id == work.orden_trabajo_id,
                        ScmTrabajoOt.id != work.id,
                        ScmTrabajoOt.estado == "EN_EJECUCION",
                    )
                )
                if running_same_ot is not None:
                    raise ScmServiceError(
                        "OT_WORK_ALREADY_RUNNING",
                        "La OT ya tiene otro trabajo en ejecucion.",
                        status_code=409,
                        details={"trabajo_color_id": str(running_same_ot.id)},
                    )
                running_machine = session.scalar(
                    select(ScmTrabajoOt)
                    .join(
                        RegistroDiarioProduccion,
                        RegistroDiarioProduccion.id
                        == ScmTrabajoOt.orden_trabajo_id,
                    )
                    .where(
                        RegistroDiarioProduccion.maquina_id
                        == work.orden_trabajo.maquina_id,
                        ScmTrabajoOt.id != work.id,
                        ScmTrabajoOt.estado == "EN_EJECUCION",
                    )
                )
                if running_machine is not None:
                    raise ScmServiceError(
                        "MACHINE_ALREADY_RUNNING",
                        "La maquina ya ejecuta otro trabajo.",
                        status_code=409,
                        details={"trabajo_color_id": str(running_machine.id)},
                    )
                current_personal = _activate_work_assignment(
                    session, work=work, actor=actor
                )
                for segment in getattr(work, "tramos_manga", ()) or ():
                    if segment.estado != "PROGRAMADO":
                        continue
                    segment.estado = "ACTIVO"
                    segment.iniciada_at = now
                    segment.asignacion_personal_trabajo_id = current_personal.id
                    segment.manga.estado = "EN_LLENADO"
                    segment.manga.version += 1
                work.iniciada_at = work.iniciada_at or now
                work.pausada_at = None
                work.orden_trabajo.iniciada_at = (
                    work.orden_trabajo.iniciada_at or now
                )
                work.orden_trabajo.estado = "EN_EJECUCION"
                work.trabajo_color.corrida.estado = "EN_EJECUCION"
                if work.orden_operacion.estado in {"LIBERADA", "PROGRAMADA"}:
                    work.orden_operacion.estado = "EN_EJECUCION"
                    work.orden_operacion.started_by_id = actor.id
                    work.orden_operacion.started_at = now
                    work.orden_operacion.version += 1
                event_type = (
                    "COLOR_WORK_STARTED"
                    if action == "iniciar" else "COLOR_WORK_RESUMED"
                )
            elif action == "pausar":
                work.pausada_at = now
                work.motivo_pausa = (
                    str(data.get("motivo") or "").strip()[:500] or None
                )
                # Close the operating interval. Mangas retain this assignment
                # as their immutable attribution and remain weighable.
                _close_work_assignment(
                    work,
                    actor=actor,
                    reason=work.motivo_pausa or "Pausa del trabajo de color",
                )
                event_type = "COLOR_WORK_PAUSED"
            else:
                active_prepared = _active_prepared_reservations_for_work(
                    session, work.id
                )
                if active_prepared:
                    raise ScmServiceError(
                        "WORK_HAS_ACTIVE_PREPARED_MATERIAL",
                        "Libera, consume o retorna el material preparado antes "
                        "de completar el trabajo.",
                        status_code=409,
                        details={
                            "reservas": [
                                str(value.id) for value in active_prepared
                            ],
                        },
                    )
                pending_inline = _pending_inline_reservations_for_work(
                    session, work.id, lock=True
                )
                if pending_inline:
                    raise ScmServiceError(
                        "WORK_HAS_PENDING_INLINE_RESERVATIONS",
                        "Concilia o libera las reservas de producción en línea antes de completar el trabajo.",
                        status_code=409,
                        details={
                            "reservas": [
                                str(item.id) for item in pending_inline
                            ],
                        },
                    )
                pending = [
                    manga for manga in _work_mangas(work)
                    if not _manga_resolved_for_work(manga, work)
                ]
                if pending:
                    raise ScmServiceError(
                        "WORK_HAS_PENDING_MANGAS",
                        "El trabajo conserva mangas sin pesar o anular.",
                        status_code=409,
                        details={"pending": len(pending)},
                    )
                work.completada_at = now
                work.cantidad_confirmada_un = _work_confirmed_quantity(work)
                _close_work_assignment(work, actor=actor, terminal=True)
                event_type = "COLOR_WORK_COMPLETED"
            work.estado = target_state
        work.version += 1
        _recompute_parent_state(session, work)
        if action in {"iniciar", "reanudar"}:
            project_production_orders_for_operation(
                session,
                operation_order=work.orden_operacion,
                actor=actor,
                operation=operation,
            )
        session.flush()
        after = _serialize_color_work(work)
        response = {
            "trabajo_color": after,
            "ot": _serialize_ot(work.orden_trabajo),
        }
        change_event = _event(
            "TRABAJO_COLOR", work.id, event_type,
            actor, operation, after,
        )
        change_event.before_json = before
        change_event.motivo = str(data.get("motivo") or "").strip() or None
        session.add(change_event)
        _complete_operation(operation, response)
        session.commit()
        return response
    except IntegrityError as error:
        session.rollback()
        raise ScmServiceError(
            "OT_WORK_ALREADY_RUNNING",
            "La OT ya tiene otro trabajo en ejecucion.",
            status_code=409,
        ) from error
    except Exception:
        session.rollback()
        raise


def add_work_mangas(
    session,
    *,
    actor_id,
    work_id,
    operation_id,
    data,
):
    actor = load_actor(session, actor_id, capability="MANGA_PLANIFICAR")
    endpoint = f"/trabajos-color/{work_id}/mangas"
    operation, replay = _reserve_operation(
        session, operation_id, endpoint, actor, data
    )
    if replay is not None:
        return replay
    reject_unknown_fields(data, allowed={"plan_linea_id", "cantidad_un"})
    try:
        operation_owner = session.scalar(
            select(ScmTrabajoOt.orden_operacion_id).where(
                ScmTrabajoOt.id == work_id,
                ScmTrabajoOt.tipo == "COLOR",
            )
        )
        if operation_owner is None:
            _load_color_work(session, work_id)
        ensure_of_accepts_execution_write(
            session, operation_owner, action="agregar mangas"
        )
        work = _load_color_work(session, work_id, lock=True)
        if work.estado not in {"PLANIFICADO", "EN_EJECUCION", "PAUSADO"}:
            raise ScmServiceError(
                "INVALID_STATE_TRANSITION",
                "El trabajo no admite nuevas mangas.",
                status_code=409,
            )
        line = session.scalar(
            select(ScmPlanMangaOpLinea)
            .join(ScmPlanMangaOp)
            .where(
                ScmPlanMangaOpLinea.id == data.get("plan_linea_id"),
                ScmPlanMangaOp.estado == "ACTIVO",
            )
            .with_for_update()
        )
        if line is None or not _plan_line_belongs_to_work(line, work):
            raise ScmServiceError(
                "PLAN_LINE_NOT_FOUND",
                "La linea no pertenece al trabajo de color.",
                status_code=404,
            )
        quantity = _decimal(data.get("cantidad_un"), "cantidad_un", integral=True)
        already = session.scalar(
            select(func.coalesce(
                func.sum(ScmAsignacionPlanMangaOt.cantidad_asignada_un), 0
            )).where(ScmAsignacionPlanMangaOt.plan_linea_id == line.id)
        )
        if Decimal(already) + quantity > Decimal(line.cantidad_objetivo_un):
            raise ScmServiceError(
                "PLAN_BALANCE_EXCEEDED",
                "La asignacion excede el saldo del plan.",
                status_code=409,
            )
        assignment = session.scalar(
            select(ScmAsignacionPlanMangaOt)
            .where(
                ScmAsignacionPlanMangaOt.plan_linea_id == line.id,
                ScmAsignacionPlanMangaOt.trabajo_ot_id == work.id,
            )
            .with_for_update()
        )
        count = int(math.ceil(quantity / Decimal(line.capacidad_efectiva_un)))
        if assignment is None:
            assignment = ScmAsignacionPlanMangaOt(
                plan_linea_id=line.id,
                ot_id=work.orden_trabajo_id,
                trabajo_ot_id=work.id,
                cantidad_asignada_un=quantity,
                mangas_asignadas=count,
                asignada_por_id=actor.id,
            )
            session.add(assignment)
            session.flush()
        else:
            assignment.cantidad_asignada_un += quantity
            assignment.mangas_asignadas += count
        mangas = _create_mangas(
            session,
            ot=work.orden_trabajo,
            work=work,
            line=line,
            assignment=assignment,
            personal_assignment=_current_or_planned_work_assignment(work),
            quantity=quantity,
            actor=actor,
            kind="NORMAL",
        )
        work.cantidad_objetivo_un += quantity
        work.version += 1
        response = {
            "trabajo_color": _serialize_color_work(work),
            "mangas": [_serialize_manga(item) for item in mangas],
        }
        for manga in mangas:
            session.add(_event(
                "MANGA", manga.id, "MANGA_PLANNED_FOR_COLOR_WORK",
                actor, operation, _serialize_manga(manga),
            ))
        _complete_operation(operation, response)
        session.commit()
        return response
    except Exception:
        session.rollback()
        raise


def _replace_prelabels_for_reassignment(session, mangas, *, actor, reason):
    targets = []
    for manga in mangas:
        current = next(
            (
                label for label in reversed(manga.etiquetas)
                if label.tipo == "PREPESAJE" and label.estado != "INVALIDADA"
            ),
            None,
        )
        if current is not None:
            targets.append((manga, current))
    jobs = []
    for offset in range(0, len(targets), 2):
        batch = targets[offset:offset + 2]
        replacements = []
        for manga, current in batch:
            version = max(
                (
                    label.version for label in manga.etiquetas
                    if label.tipo == "PREPESAJE"
                ),
                default=0,
            ) + 1
            label_id = uuid.uuid4()
            payload = _label_payload(manga, label_id, version)
            replacements.append((manga, current, label_id, version, payload))
        job = ScmTrabajoImpresionManga(
            plantilla_version=replacements[0][4]["template"]["version"],
            payload_hash=_json_hash([item[4] for item in replacements]),
            solicitado_por_id=actor.id,
        )
        session.add(job)
        session.flush()
        labels = []
        for manga, current, label_id, version, payload in replacements:
            replacement = ScmEtiquetaManga(
                public_id=label_id,
                manga_id=manga.id,
                trabajo_impresion_id=job.public_id,
                tipo="PREPESAJE",
                version=version,
                plantilla_version=payload["template"]["version"],
                payload_json=payload,
                payload_hash=_json_hash(payload),
            )
            session.add(replacement)
            session.flush()
            current.estado = "INVALIDADA"
            current.invalidada_por_id = actor.id
            current.invalidada_at = utc_now()
            current.motivo_invalidacion = (
                f"Relevo de maquinista: {reason}"
            )
            current.reemplazada_por_id = replacement.id
            labels.append(replacement)
        jobs.append({
            "print_job_id": str(job.public_id),
            "labels": [_serialize_label(label) for label in labels],
        })
    return jobs


def assign_color_work_worker(
    session,
    *,
    actor_id,
    work_id,
    operation_id,
    data,
):
    actor = load_actor(session, actor_id, capability="OT_CREAR")
    endpoint = f"/trabajos-color/{work_id}/asignaciones"
    operation, replay = _reserve_operation(
        session, operation_id, endpoint, actor, data
    )
    if replay is not None:
        return replay
    acquire_kg_productive_write_lock(session)
    # A relief may append a new physical segment and supersede the correction
    # overlay; serialize that decision with assignment correction.
    acquire_kg_productive_write_lock(session)
    reject_unknown_fields(
        data,
        allowed={
            "trabajador_id",
            "motivo",
            "version",
            "manga_ids",
            "manga_abierta",
            "conteo_frontera",
            "frontera_kg",
            "confirmacion_stickers_vacios",
        },
    )
    try:
        operation_owner = session.scalar(
            select(ScmTrabajoOt.orden_operacion_id).where(
                ScmTrabajoOt.id == work_id,
                ScmTrabajoOt.tipo == "COLOR",
            )
        )
        if operation_owner is None:
            _load_color_work(session, work_id)
        ensure_of_accepts_execution_write(
            session, operation_owner, action="asignar relevo"
        )
        work = _load_color_work(session, work_id, lock=True)
        if work.estado in {"COMPLETADO", "ANULADO"}:
            raise ScmServiceError(
                "INVALID_STATE_TRANSITION",
                "El trabajo cerrado no admite relevos.",
                status_code=409,
            )
        if work.version != expected_version(data.get("version")):
            raise ScmServiceError(
                "VERSION_CONFLICT",
                "El trabajo fue modificado por otra operacion.",
                status_code=409,
            )
        worker = session.get(Trabajador, data.get("trabajador_id"))
        _validate_color_worker(worker)
        reason = required_text(
            data.get("motivo"), field="motivo", max_length=500
        )
        raw_ids = data.get("manga_ids")
        open_relief = data.get("manga_abierta") is True
        if open_relief:
            load_actor(
                session,
                actor_id,
                capability="MANGA_REASIGNAR_MAQUINISTA",
            )
        eligible_states = {"PLANIFICADA", "PREETIQUETADA"}
        eligible = [
            manga for manga in work.mangas if manga.estado in eligible_states
        ]
        if open_relief:
            if not isinstance(raw_ids, list) or not raw_ids:
                raise ScmServiceError(
                    "INVALID_MANGA_SELECTION",
                    "Seleccione al menos una manga abierta para registrar el relevo.",
                    status_code=400,
                )
            requested = {
                _uuid_value(value, field="manga_ids") for value in raw_ids
            }
            selected = session.scalars(
                select(ScmManga)
                .where(ScmManga.public_id.in_(requested))
                .with_for_update()
            ).all()
            if len(selected) != len(requested):
                raise ScmServiceError(
                    "MANGA_NOT_ELIGIBLE_FOR_REASSIGNMENT",
                    "Una manga seleccionada no existe.",
                    status_code=404,
                )
            for manga in selected:
                segment = _latest_manga_segment(manga)
                if (
                    manga.estado != "CONTINUIDAD_PENDIENTE"
                    or segment is None
                    or segment.trabajo_ot_id != work.id
                    or segment.estado != "CERRADO"
                    or segment.control_peso is None
                ):
                    raise ScmServiceError(
                        "OPEN_MANGA_RELIEF_INCOMPATIBLE",
                        "La manga no posee un control vigente cerrado en este Trabajo.",
                        status_code=409,
                        details={"manga_id": str(manga.public_id)},
                    )
                is_kg = (
                    manga.lote_articulo is not None
                    and manga.lote_articulo.articulo is not None
                    and manga.lote_articulo.articulo.unidad_inventario == "KG"
                )
                boundary = Decimal(
                    segment.cantidad_fin_kg
                    if is_kg else segment.control_peso.conteo_acumulado_un
                )
                if not is_kg and boundary >= Decimal(manga.cantidad_asignada_un):
                    raise ScmServiceError(
                        "OPEN_MANGA_RELIEF_NOT_READY",
                        "La frontera ya alcanzó el total; corresponde cierre final.",
                        status_code=409,
                        details={"manga_id": str(manga.public_id)},
                    )
            if data.get("conteo_frontera") is not None:
                if len(selected) != 1:
                    raise ScmServiceError(
                        "INVALID_SHIFT_BOUNDARY_COUNT",
                        "No redigite una frontera común para varias mangas.",
                        status_code=422,
                    )
                persisted_count = Decimal(
                    _latest_manga_segment(selected[0])
                    .control_peso.conteo_acumulado_un
                )
                supplied_count = _decimal(
                    data.get("conteo_frontera"),
                    "conteo_frontera",
                    integral=True,
                )
                if supplied_count != persisted_count:
                    raise ScmServiceError(
                        "INVALID_SHIFT_BOUNDARY_COUNT",
                        "La frontera no coincide con el último control; no vuelva a escribirla.",
                        status_code=409,
                        details={
                            "conteo_control_un": _compact_number(
                                persisted_count
                            )
                        },
                    )
            if data.get("frontera_kg") is not None:
                if len(selected) != 1:
                    raise ScmServiceError(
                        "INVALID_SHIFT_BOUNDARY_KG",
                        "No redigite una frontera común para varias mangas.",
                        status_code=422,
                    )
                persisted_kg = Decimal(
                    _latest_manga_segment(selected[0]).cantidad_fin_kg or 0
                )
                supplied_kg = Decimal(str(data["frontera_kg"])).quantize(
                    Decimal("0.001")
                )
                if supplied_kg != persisted_kg:
                    raise ScmServiceError(
                        "KG_BOUNDARY_VERSION_CONFLICT",
                        "La frontera no coincide con el último control.",
                        status_code=409,
                    )
        elif raw_ids is not None:
            if not isinstance(raw_ids, list):
                raise ScmServiceError(
                    "INVALID_MANGA_SELECTION",
                    "manga_ids debe ser una lista.",
                    status_code=400,
                )
            requested = {_uuid_value(value, field="manga_ids") for value in raw_ids}
            selected = [manga for manga in eligible if manga.public_id in requested]
            if len(selected) != len(requested):
                foreign_manga = session.scalar(
                    select(ScmManga.id).where(
                        ScmManga.public_id.in_(requested),
                        ScmManga.trabajo_ot_id != work.id,
                    )
                )
                if foreign_manga is not None:
                    raise ScmServiceError(
                        "MULTI_SHIFT_BAG_NOT_ENABLED",
                        "Una manga no puede transferirse a otro trabajo u OT en este piloto.",
                        status_code=409,
                        details={"follow_up": "US-010K"},
                    )
                raise ScmServiceError(
                    "MANGA_NOT_ELIGIBLE_FOR_REASSIGNMENT",
                    "Una manga no pertenece al trabajo o ya fue pesada/anulada.",
                    status_code=409,
                )
        else:
            # Compatibilidad con clientes anteriores: omitir manga_ids
            # conserva la transferencia de todas las mangas elegibles. Los
            # clientes nuevos envían [] para registrar solo el intervalo de
            # responsabilidad, sin transferir stickers.
            selected = eligible
        active_assignment = _active_work_assignment(work)
        same_worker_mangas = []
        for manga in selected:
            responsible_assignment = (
                _latest_manga_segment(manga).asignacion_personal_trabajo
                if open_relief else manga.asignacion_personal_trabajo
            )
            if (
                responsible_assignment is not None
                and responsible_assignment.trabajador_id == worker.id
            ) or (not open_relief and manga.maquinista_previsto_id == worker.id):
                same_worker_mangas.append(manga.codigo)
        if (
            active_assignment is not None
            and active_assignment.trabajador_id == worker.id
        ) or same_worker_mangas:
            raise ScmServiceError(
                "WORKER_ALREADY_ASSIGNED",
                "El nuevo maquinista debe ser distinto del responsable actual.",
                status_code=422,
                details={"mangas_sin_cambio": same_worker_mangas},
            )
        if not selected and not (
            raw_ids == []
            and work.estado == "EN_EJECUCION"
            and active_assignment is not None
        ):
            raise ScmServiceError(
                "MANGA_NOT_ELIGIBLE_FOR_REASSIGNMENT",
                "El relevo sin stickers requiere un trabajo en ejecución y una asignación activa.",
                status_code=409,
            )
        if not open_relief and (
            data.get("conteo_frontera") is not None
            or data.get("frontera_kg") is not None
        ):
            raise ScmServiceError(
                "OPEN_MANGA_RELIEF_NOT_ALLOWED",
                "La frontera solo se usa al relevar una manga abierta ya controlada.",
                status_code=422,
            )
        selected_prelabels = [
            manga for manga in selected if manga.estado == "PREETIQUETADA"
        ]
        if (
            selected_prelabels
            and data.get("confirmacion_stickers_vacios") is not True
        ):
            raise ScmServiceError(
                "EMPTY_STICKER_CONFIRMATION_REQUIRED",
                "Confirme que las mangas preetiquetadas seleccionadas están vacías y sus stickers no fueron utilizados.",
                status_code=422,
            )
        before = {
            "trabajo_color": _serialize_color_work(work),
            "mangas": [_serialize_manga(item) for item in selected],
        }
        if active_assignment is not None:
            # A running machine has one principal operating interval. A
            # relief always closes that interval, even when only a subset of
            # its stickers is handed over.
            active_assignment.estado = "CERRADA"
            active_assignment.finalizada_at = utc_now()
            active_assignment.finalizada_por_id = actor.id
            active_assignment.motivo = reason
            active_assignment.version += 1
        else:
            # Before execution, different subsets may be planned for
            # different workers. Preserve a PREVISTA assignment while other
            # eligible mangas still reference it; cancel it only when its
            # complete pending subset moved away.
            selected_ids = {manga.id for manga in selected}
            planned_by_id = {
                manga.asignacion_personal_trabajo.id:
                    manga.asignacion_personal_trabajo
                for manga in selected
                if manga.asignacion_personal_trabajo is not None
                and manga.asignacion_personal_trabajo.estado == "PREVISTA"
            }
            for planned in planned_by_id.values():
                has_remaining = any(
                    manga.id not in selected_ids
                    and manga.estado in eligible_states
                    and manga.asignacion_personal_trabajo_id == planned.id
                    for manga in work.mangas
                )
                if not has_remaining:
                    planned.estado = "CANCELADA"
                    planned.finalizada_at = utc_now()
                    planned.finalizada_por_id = actor.id
                    planned.motivo = reason
                    planned.version += 1
        assignment = ScmAsignacionPersonalTrabajoOt(
            trabajo_ot_id=work.id,
            trabajador_id=worker.id,
            estado=(
                "ACTIVA"
                if work.estado == "EN_EJECUCION" or open_relief
                else "PREVISTA"
            ),
            iniciada_at=(
                utc_now()
                if work.estado == "EN_EJECUCION" or open_relief
                else None
            ),
            asignada_por_id=actor.id,
            motivo=reason,
        )
        session.add(assignment)
        session.flush()
        if open_relief:
            opened_segments = []
            for manga in selected:
                previous_segment = _latest_manga_segment(manga)
                is_kg = (
                    manga.lote_articulo is not None
                    and manga.lote_articulo.articulo is not None
                    and manga.lote_articulo.articulo.unidad_inventario == "KG"
                )
                frontier = Decimal(
                    previous_segment.cantidad_fin_kg
                    if is_kg else previous_segment.control_peso.conteo_acumulado_un
                )
                next_segment = ScmTramoMangaTrabajo(
                    manga_id=manga.id,
                    trabajo_ot_id=work.id,
                    asignacion_personal_trabajo_id=assignment.id,
                    asignacion_plan_id=previous_segment.asignacion_plan_id,
                    secuencia=previous_segment.secuencia + 1,
                    estado="ACTIVO",
                    cantidad_inicio_un=Decimal("0") if is_kg else frontier,
                    cantidad_atribuida_un=Decimal("0"),
                    cantidad_inicio_kg=frontier if is_kg else None,
                    cantidad_atribuida_kg=Decimal("0") if is_kg else None,
                    calidad_evidencia_kg="MEDIDA_DIRECTA" if is_kg else None,
                    iniciada_at=assignment.iniciada_at,
                    created_by_id=actor.id,
                    operation_id=operation.operation_id,
                )
                session.add(next_segment)
                manga.estado = "EN_LLENADO"
                manga.version += 1
                opened_segments.append(next_segment)
            work.estado = "EN_EJECUCION"
            work.pausada_at = None
            work.motivo_pausa = None
            session.flush()
            _recompute_parent_state(session, work)
        else:
            opened_segments = []
            for manga in selected:
                manga.asignacion_personal_trabajo_id = assignment.id
                manga.maquinista_previsto_id = worker.id
                manga.version += 1
        session.flush()
        replacement_jobs = (
            []
            if open_relief
            else _replace_prelabels_for_reassignment(
                session,
                selected,
                actor=actor,
                reason=reason,
            )
        )
        work.version += 1
        session.flush()
        response = {
            "trabajo_color": _serialize_color_work(work),
            "asignacion": _serialize_person_assignment(assignment),
            "mangas": [_serialize_manga(item) for item in selected],
            "trabajos_impresion_reemplazo": replacement_jobs,
            "transferencia_manga_abierta": (
                {
                    "continua_incompleta": True,
                    "qr_preservado": True,
                    "tramos_abiertos": [
                        _serialize_manga_segment(item)
                        for item in opened_segments
                    ],
                }
                if open_relief else None
            ),
            "relevo_sin_stickers": not selected or open_relief,
            "stickers_transferidos": 0 if open_relief else len(selected),
        }
        event = _event(
            "TRABAJO_COLOR",
            work.id,
            "COLOR_WORK_WORKER_REASSIGNED",
            actor,
            operation,
            response,
        )
        event.before_json = before
        event.motivo = reason
        session.add(event)
        _complete_operation(operation, response)
        session.commit()
        return response
    except Exception:
        session.rollback()
        raise


def create_ot(
    session, *, actor_id, op_number, operation_id, data
):
    actor = load_actor(session, actor_id, capability="OT_CREAR")
    endpoint = f"/ordenes-produccion/{op_number}/ots"
    operation, replay = _reserve_operation(
        session, operation_id, endpoint, actor, data
    )
    if replay is not None:
        return replay
    try:
        order = _load_executable_order(session, op_number, lock=True)
        plan = session.scalar(
            select(ScmPlanMangaOp)
            .where(
                ScmPlanMangaOp.orden_id == op_number,
                ScmPlanMangaOp.estado == "ACTIVO",
            )
            .with_for_update()
        )
        if plan is None:
            raise ScmServiceError(
                "PACKAGING_RULE_MISSING",
                "La OP aun no tiene un plan de mangas activo.",
                status_code=422,
            )
        machine_id = data.get("maquina_id", order.maquina_id)
        machine = session.scalar(
            select(Maquina)
            .where(Maquina.id == machine_id)
            .with_for_update()
        )
        worker = session.get(Trabajador, data.get("maquinista_id"))
        if machine is None or not machine.activo:
            raise ScmServiceError(
                "INVALID_MACHINE", "La maquina no esta activa.", status_code=422
            )
        if worker is None or not worker.activo:
            raise ScmServiceError(
                "INVALID_WORKER", "El maquinista no esta activo.", status_code=422
            )
        allocations = data.get("asignaciones")
        if not isinstance(allocations, list) or not allocations:
            raise ScmServiceError(
                "REQUIRED_FIELD",
                "Se requiere al menos una asignacion del plan.",
                status_code=400,
            )
        ot = RegistroDiarioProduccion(
            public_id=uuid.uuid4(),
            codigo_ot=generar_codigo_catalogo(
                "ORDEN_TRABAJO", session=session
            ),
            codigo_ot_sintetico=False,
            estado="PLANIFICADA",
            orden_id=order.numero_op,
            maquina_id=machine.id,
            fecha=_parse_date(data.get("fecha_operativa")),
            turno=required_text(
                data.get("turno"), field="turno", max_length=20
            ).upper(),
            created_by_id=actor.id,
            maquinista_previsto_id=worker.id,
            maquina_codigo_snapshot=machine.codigo,
            maquina_nombre_snapshot=machine.nombre,
            snapshot_peso_colada_gr=order.snapshot_peso_colada_gr,
            calidad_visitas_periodicas_previstas=_quality_periodic_quota(
                data, default=None
            ),
        )
        session.add(ot)
        session.flush()
        seen = set()
        for index, raw in enumerate(allocations):
            if not isinstance(raw, dict):
                raise ScmServiceError(
                    "JSON_OBJECT_REQUIRED",
                    "Cada asignacion debe ser un objeto.",
                    status_code=400,
                )
            line_id = raw.get("plan_linea_id")
            if line_id in seen:
                raise ScmServiceError(
                    "DUPLICATE_PLAN_LINE",
                    "Una linea no puede repetirse en la misma OT.",
                    status_code=422,
                )
            seen.add(line_id)
            line = session.scalar(
                select(ScmPlanMangaOpLinea)
                .where(
                    ScmPlanMangaOpLinea.id == line_id,
                    ScmPlanMangaOpLinea.plan_id == plan.id,
                )
                .with_for_update()
            )
            if line is None:
                raise ScmServiceError(
                    "PLAN_LINE_NOT_FOUND",
                    "La linea no pertenece al plan activo.",
                    status_code=404,
                    details={"index": index},
                )
            quantity = _decimal(
                raw.get("cantidad_un"), "cantidad_un", integral=True
            )
            already = session.scalar(
                select(func.coalesce(
                    func.sum(ScmAsignacionPlanMangaOt.cantidad_asignada_un),
                    0,
                )).where(
                    ScmAsignacionPlanMangaOt.plan_linea_id == line.id
                )
            )
            if Decimal(already) + quantity > Decimal(
                line.cantidad_objetivo_un
            ):
                raise ScmServiceError(
                    "PLAN_BALANCE_EXCEEDED",
                    "La asignacion excede el saldo del plan.",
                    status_code=409,
                    details={"plan_linea_id": line.id},
                )
            assignment = ScmAsignacionPlanMangaOt(
                plan_linea_id=line.id,
                ot_id=ot.id,
                cantidad_asignada_un=quantity,
                mangas_asignadas=int(math.ceil(
                    quantity / Decimal(line.capacidad_efectiva_un)
                )),
                asignada_por_id=actor.id,
            )
            session.add(assignment)
            session.flush()
            _create_mangas(
                session,
                ot=ot,
                line=line,
                assignment=assignment,
                quantity=quantity,
                actor=actor,
                kind="NORMAL",
            )
        session.flush()
        response = {"ot": _serialize_ot(ot)}
        session.add(_event(
            "ORDEN_TRABAJO", ot.id, "OT_CREATED",
            actor, operation, response["ot"],
        ))
        _complete_operation(operation, response)
        session.commit()
        return response
    except Exception:
        session.rollback()
        raise


def create_fabrication_ot(
    session,
    *,
    actor_id,
    order_id,
    operation_id,
    data,
):
    actor = load_actor(session, actor_id, capability="OT_CREAR")
    endpoint = f"/ordenes-fabricacion/{order_id}/ots"
    operation, replay = _reserve_operation(
        session,
        operation_id,
        endpoint,
        actor,
        data,
    )
    if replay is not None:
        return replay
    try:
        order = _load_fabrication_order(session, order_id, lock=True)
        if order.estado not in (
            "LIBERADA",
            "PROGRAMADA",
            "EN_EJECUCION",
        ):
            raise ScmServiceError(
                "OF_NOT_RELEASABLE",
                "La OF debe estar liberada para crear una OT.",
                status_code=409,
            )
        try:
            run_id = uuid.UUID(str(data.get("corrida_fabricacion_id")))
        except (TypeError, ValueError, AttributeError) as error:
            raise ScmServiceError(
                "OF_CORRIDA_REQUIRED",
                "La OT debe indicar una corrida valida.",
                status_code=422,
            ) from error
        run = session.scalar(_fabrication_run_for_update_query(
            run_id=run_id,
            order_id=order.id,
        ))
        if run is None or run.estado not in ("LIBERADA", "EN_EJECUCION"):
            raise ScmServiceError(
                "OF_CORRIDA_REQUIRED",
                "La corrida no pertenece a la OF o no esta liberada.",
                status_code=422,
            )
        plan = session.scalar(
            select(ScmPlanMangaOp)
            .where(
                ScmPlanMangaOp.orden_operacion_id == order.id,
                ScmPlanMangaOp.estado == "ACTIVO",
            )
            .with_for_update()
        )
        if plan is None:
            raise ScmServiceError(
                "PACKAGING_RULE_MISSING",
                "La OF aun no tiene un plan de mangas activo.",
                status_code=422,
            )
        machine_id = data.get(
            "maquina_id",
            order.fabricacion.maquina_prevista_id,
        )
        machine = session.scalar(
            select(Maquina)
            .where(Maquina.id == machine_id)
            .with_for_update()
        )
        worker = session.get(Trabajador, data.get("maquinista_id"))
        if machine is None or not machine.activo:
            raise ScmServiceError(
                "INVALID_MACHINE",
                "La maquina no esta activa.",
                status_code=422,
            )
        _validate_machine_for_operation(session, machine, order)
        _validate_color_worker(worker)
        allocations = data.get("asignaciones")
        if not isinstance(allocations, list) or not allocations:
            raise ScmServiceError(
                "REQUIRED_FIELD",
                "Se requiere al menos una asignacion del plan.",
                status_code=400,
            )
        operational_date = _parse_date(data.get("fecha_operativa"))
        shift = required_text(
            data.get("turno"), field="turno", max_length=20
        ).upper()
        ot = session.scalar(
            select(RegistroDiarioProduccion)
            .where(
                RegistroDiarioProduccion.tipo_ot == "FABRICACION",
                RegistroDiarioProduccion.codigo_ot_sintetico.is_(False),
                RegistroDiarioProduccion.maquina_id == machine.id,
                RegistroDiarioProduccion.fecha == operational_date,
                RegistroDiarioProduccion.turno == shift,
                RegistroDiarioProduccion.estado != "ANULADA",
                RegistroDiarioProduccion.orden_id.is_(None),
                RegistroDiarioProduccion.orden_operacion_id.is_(None),
                RegistroDiarioProduccion.corrida_fabricacion_id.is_(None),
            )
            .with_for_update()
        )
        header_created = ot is None
        if ot is None:
            ot = RegistroDiarioProduccion(
                public_id=uuid.uuid4(),
                codigo_ot=generar_codigo_catalogo(
                    "ORDEN_TRABAJO", session=session
                ),
                codigo_ot_sintetico=False,
                estado="PLANIFICADA",
                tipo_ot="FABRICACION",
                orden_id=None,
                orden_operacion_id=None,
                corrida_fabricacion_id=None,
                maquina_id=machine.id,
                fecha=operational_date,
                turno=shift,
                created_by_id=actor.id,
                maquinista_previsto_id=worker.id,
                maquina_codigo_snapshot=machine.codigo,
                maquina_nombre_snapshot=machine.nombre,
                calidad_visitas_periodicas_previstas=_quality_periodic_quota(
                    data, default=None
                ),
            )
            session.add(ot)
            session.flush()
        elif ot.estado not in {"PLANIFICADA", "EN_EJECUCION"}:
            raise ScmServiceError(
                "INVALID_STATE_TRANSITION",
                "La cabecera del turno ya esta cerrada.",
                status_code=409,
            )
        requested_quality_quota = _quality_periodic_quota(data)
        if requested_quality_quota is not _QUALITY_QUOTA_MISSING:
            if (
                ot.calidad_visitas_periodicas_previstas is not None
                and requested_quality_quota is not None
                and requested_quality_quota != ot.calidad_visitas_periodicas_previstas
            ):
                raise ScmServiceError(
                    "QUALITY_PERIODIC_QUOTA_CONFLICT",
                    "La OT ya tiene una cuota de Calidad configurada distinta.",
                    status_code=409,
                )
            ot.calidad_visitas_periodicas_previstas = requested_quality_quota
        duplicate = session.scalar(
            select(ScmTrabajoOt)
            .join(ScmTrabajoColor)
            .where(
                ScmTrabajoOt.orden_trabajo_id == ot.id,
                ScmTrabajoOt.estado != "ANULADO",
                ScmTrabajoColor.corrida_fabricacion_id == run.id,
            )
        )
        if duplicate is not None:
            raise ScmServiceError(
                "COLOR_WORK_ALREADY_EXISTS",
                "La corrida ya posee un trabajo en esta OT; reanudelo.",
                status_code=409,
                details={"trabajo_color_id": str(duplicate.id)},
            )
        work, personal = _create_color_work_model(
            session,
            ot=ot,
            order=order,
            run=run,
            worker=worker,
            actor=actor,
        )
        _allocate_work_lines(
            session,
            work=work,
            plan=plan,
            allocations=allocations,
            actor=actor,
            personal_assignment=personal,
        )
        if order.estado == "LIBERADA":
            order.estado = "PROGRAMADA"
            order.version += 1
            project_production_orders_for_operation(
                session,
                operation_order=order,
                actor=actor,
                operation=operation,
            )
        session.flush()
        session.expire(ot, ["trabajos_ot"])
        response = {
            "ot": _serialize_ot(ot),
            "trabajo_color": _serialize_color_work(work),
        }
        session.add(_event(
            "ORDEN_TRABAJO",
            ot.id,
            (
                "FABRICATION_OT_HEADER_CREATED_BY_LEGACY_FACADE"
                if header_created else "COLOR_WORK_ADDED_BY_LEGACY_FACADE"
            ),
            actor,
            operation,
            response["ot"],
        ))
        _complete_operation(operation, response)
        session.commit()
        return response
    except Exception:
        session.rollback()
        raise


def _empty_manga_summary():
    return {
        "total": 0,
        "cerradas": 0,
        "abiertas": 0,
        "etiqueta_generada": 0,
        "etiqueta_impresa": 0,
        "preetiqueta_sin_estado": 0,
        "pendientes": 0,
        "anuladas": 0,
        "por_estado": {},
    }


def _accumulate_manga_summary(summary, *, state, label_state, count):
    """Apply the same manga buckets used by the daily machine board."""
    amount = int(count or 0)
    state = str(state or "").upper()
    label_state = str(label_state or "").upper() or None
    summary["por_estado"][state or "SIN_ESTADO"] = (
        summary["por_estado"].get(state or "SIN_ESTADO", 0) + amount
    )
    if state == "BORRADA":
        return
    summary["total"] += amount
    if state in {
        "PESADA", "ETIQUETADA_FINAL", "PENDIENTE_RECEPCION_ALMACEN", "RECIBIDA", "DESPACHADA_CLIENTE_MN31", "DESPACHO_MN31_REVERTIDO",
    }:
        summary["cerradas"] += amount
    elif state in {"ABIERTA", "INCOMPLETA", "PESAJE_PARCIAL", "CONTINUIDAD_PENDIENTE", "EN_LLENADO"}:
        summary["abiertas"] += amount
    elif state == "PREETIQUETADA":
        if label_state in {"GENERADA", "PENDIENTE_IMPRESION"}:
            summary["etiqueta_generada"] += amount
        elif label_state == "IMPRESA":
            summary["etiqueta_impresa"] += amount
        else:
            summary["preetiqueta_sin_estado"] += amount
    elif state == "ANULADA":
        summary["anuladas"] += amount
    else:
        summary["pendientes"] += amount


def _summary_worker_name(worker):
    if worker is None:
        return None
    return getattr(worker, "nombre_completo", worker)


def _summary_article(article):
    if article is None:
        return None
    if isinstance(article, dict):
        return article
    return _serialize_article_summary(article)


def _serialize_ot_summary(
    ot, *, works, manga_summaries, assembly_context=None, quality=False,
    quality_visits=None,
):
    """Serialize the opt-in OT read model without touching ``_serialize_ot``."""
    work_payloads = []
    for work in works:
        work_id = work.id
        assignment = getattr(work, "asignacion_vigente", None)
        work_payload = {
            "id": str(work_id),
            "codigo": work.codigo,
            "secuencia": work.secuencia,
            "estado": work.estado,
            "version": work.version,
            "orden_fabricacion_id": (
                str(work.orden_fabricacion_id)
                if getattr(work, "orden_fabricacion_id", None) is not None
                else None
            ),
            "orden_fabricacion_codigo": getattr(work, "orden_fabricacion_codigo", None),
            "corrida_fabricacion_id": (
                str(work.corrida_fabricacion_id)
                if getattr(work, "corrida_fabricacion_id", None) is not None
                else None
            ),
            "corrida_codigo": getattr(work, "corrida_codigo", None),
            "color": getattr(work, "color", None),
            "color_hex": getattr(work, "color_hex", None),
            "articulos_salida": [
                _summary_article(article)
                for article in (getattr(work, "articulos_salida", None) or [])
            ],
            "cantidades": {
                "objetivo_un": _compact_number(getattr(work, "cantidad_objetivo_un", 0)),
                "confirmado_un": _compact_number(getattr(work, "cantidad_confirmada_un", 0)),
            },
            "asignacion_vigente": assignment,
            "mangas_resumen": manga_summaries.get(work_id, _empty_manga_summary()),
        }
        if quality:
            work_payload.update({
                "molde_id": getattr(work, "molde_id", None),
                "molde_nombre": getattr(work, "molde_nombre", None),
                "snapshot_tiempo_ciclo_seg": getattr(
                    work, "snapshot_tiempo_ciclo_seg", None
                ),
            })
        work_payloads.append(work_payload)

    ot_summary = manga_summaries.get(ot.id, _empty_manga_summary())
    center = getattr(ot, "centro_trabajo", None)
    center_payload = None
    if center is not None:
        center_payload = {
            "id": center.id,
            "codigo": center.codigo,
            "nombre": center.nombre,
            "tipo": getattr(center, "tipo", None),
        }
    machine = getattr(ot, "maquina", None)
    machine_name = getattr(ot, "maquina_nombre_snapshot", None) or (
        getattr(machine, "nombre", None) if machine is not None else None
    )
    machine_code = getattr(ot, "maquina_codigo_snapshot", None) or (
        getattr(machine, "codigo", None) if machine is not None else None
    )
    payload = {
        "public_id": str(ot.public_id),
        "codigo_ot": ot.codigo_ot,
        "estado": ot.estado,
        "tipo_ot": ot.tipo_ot,
        "version": ot.version,
        "fecha_operativa": ot.fecha.isoformat() if ot.fecha else None,
        "turno": ot.turno,
        "maquina_id": ot.maquina_id,
        "maquina": machine_name,
        "maquina_codigo": machine_code,
        "centro_trabajo": center_payload,
        "responsable_id": ot.responsable_id,
        "responsable": _summary_worker_name(getattr(ot, "responsable", None)),
        "maquinista_previsto_id": ot.maquinista_previsto_id,
        "maquinista_previsto": _summary_worker_name(getattr(ot, "maquinista_previsto", None)),
        "modo_ejecucion_ensamble": ot.modo_ejecucion_ensamble,
        "orden_operacion_id": (
            str(ot.orden_operacion_id) if ot.orden_operacion_id is not None else None
        ),
        "cantidad_objetivo": _compact_number(
            sum((Decimal(getattr(work, "cantidad_objetivo_un", 0) or 0) for work in works), Decimal("0"))
            if works else (ot.cantidad_objetivo or 0)
        ),
        "cantidad_confirmada": _compact_number(
            sum((Decimal(getattr(work, "cantidad_confirmada_un", 0) or 0) for work in works), Decimal("0"))
            if works else (ot.cantidad_confirmada or 0)
        ),
        "trabajos_color_resumen": work_payloads,
        "mangas_resumen": ot_summary,
    }
    if assembly_context is not None:
        payload.update(assembly_context)
    if quality:
        payload["calidad_visitas_periodicas_previstas"] = getattr(
            ot, "calidad_visitas_periodicas_previstas", None
        )
        payload["visitas_calidad_confirmadas"] = quality_visits or []
        payload["disponibilidad"] = {
            "maquina_id": ot.maquina_id,
            "maquina_activa": getattr(machine, "activo", None),
            "maquina_estado": getattr(machine, "estado", None),
            "fuente": "OT_CENTRAL",
        }
    return payload


def _summary_view(value):
    normalized = str(value or "").strip().lower()
    if not normalized:
        return None
    if normalized not in {"resumen", "calidad"}:
        raise ScmServiceError(
            "OT_VIEW_INVALID", "vista debe ser resumen o calidad.", status_code=400
        )
    return normalized


def _load_quality_read_actor(session, actor_id):
    """Allow the bounded projection to existing readers or quality writers."""
    actor = load_actor(session, actor_id)
    if actor.tiene_capacidad("CALIDAD_CONTROL_REGISTRAR"):
        return actor
    if actor.tiene_capacidad("OT_VER") and actor.tiene_capacidad("OF_VER"):
        return actor
    raise ScmServiceError(
        "CAPABILITY_REQUIRED",
        "El actor requiere Calidad o las capacidades OT_VER y OF_VER.",
        status_code=403,
        details={"capabilities_any": ["CALIDAD_CONTROL_REGISTRAR", "OT_VER+OF_VER"]},
    )


def _summary_machine_id(value):
    if value is None or not str(value).strip():
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError) as error:
        raise ScmServiceError(
            "INVALID_MACHINE", "maquina_id debe ser entero.", status_code=400
        ) from error
    if parsed <= 0:
        raise ScmServiceError(
            "INVALID_MACHINE", "maquina_id debe ser positivo.", status_code=400
        )
    return parsed


def _summary_manga_aggregates(session, *, ot_ids, work_ids):
    if not ot_ids:
        return {}
    latest_label = (
        select(
            ScmEtiquetaManga.manga_id.label("manga_id"),
            func.max(ScmEtiquetaManga.version).label("version"),
        )
        .where(
            ScmEtiquetaManga.tipo == "PREPESAJE",
            ScmEtiquetaManga.estado != "INVALIDADA",
        )
        .group_by(ScmEtiquetaManga.manga_id)
        .subquery()
    )
    label = aliased(ScmEtiquetaManga)
    ot_ownership = select(
        ScmManga.id.label("manga_id"),
        ScmManga.ot_id.label("ot_id"),
        ScmManga.ot_id.label("ot_key"),
        cast(literal(None), ScmManga.trabajo_ot_id.type).label("work_key"),
        literal("OT").label("scope"),
    ).where(ScmManga.ot_id.in_(ot_ids))
    work_ownership = select(
        ScmManga.id.label("manga_id"),
        ScmManga.ot_id.label("ot_id"),
        cast(literal(None), ScmManga.ot_id.type).label("ot_key"),
        ScmManga.trabajo_ot_id.label("work_key"),
        literal("WORK").label("scope"),
    ).where(
        ScmManga.trabajo_ot_id.in_(work_ids),
    ) if work_ids else None
    segment_ownership = select(
        ScmTramoMangaTrabajo.manga_id.label("manga_id"),
        ScmManga.ot_id.label("ot_id"),
        cast(literal(None), ScmManga.ot_id.type).label("ot_key"),
        ScmTramoMangaTrabajo.trabajo_ot_id.label("work_key"),
        literal("WORK").label("scope"),
    ).select_from(ScmTramoMangaTrabajo).join(
        ScmManga, ScmManga.id == ScmTramoMangaTrabajo.manga_id,
    ).where(
        ScmTramoMangaTrabajo.trabajo_ot_id.in_(work_ids),
    ) if work_ids else None
    ownership = ot_ownership
    if work_ownership is not None:
        ownership = union(ot_ownership, work_ownership, segment_ownership)
    ownership = ownership.subquery()
    statement = (
        select(
            ownership.c.ot_id,
            ownership.c.ot_key,
            ownership.c.work_key,
            ownership.c.scope,
            ScmManga.estado.label("manga_state"),
            label.estado.label("label_state"),
            func.count(ScmManga.id).label("amount"),
        )
        .select_from(ownership)
        .join(ScmManga, ScmManga.id == ownership.c.manga_id)
        .outerjoin(
            latest_label,
            latest_label.c.manga_id == ScmManga.id,
        )
        .outerjoin(
            label,
            and_(
                label.manga_id == latest_label.c.manga_id,
                label.version == latest_label.c.version,
                label.tipo == "PREPESAJE",
            ),
        )
        .where(ownership.c.scope.in_(("OT", "WORK")))
        .group_by(
            ownership.c.ot_id,
            ownership.c.ot_key,
            ownership.c.work_key,
            ownership.c.scope,
            ScmManga.estado,
            label.estado,
        )
    )
    summaries = {}
    for row in session.execute(statement).all():
        mapping = row._mapping
        state = mapping["manga_state"]
        label_state = mapping["label_state"]
        amount = mapping["amount"]
        key = mapping["ot_key"] if mapping["scope"] == "OT" else mapping["work_key"]
        if key is not None:
            summary = summaries.setdefault(key, _empty_manga_summary())
            _accumulate_manga_summary(
                summary, state=state, label_state=label_state, count=amount
            )
    return summaries


def _quality_confirmed_summary(session, ot_ids):
    if not ot_ids:
        return {}
    rows = session.execute(
        select(
            ScmVisitaCalidad.id,
            ScmVisitaCalidad.ot_id,
            ScmVisitaCalidad.tipo,
            ScmVisitaCalidad.numero,
            ScmVisitaCalidad.trabajo_ot_id,
            ScmTrabajoOt.codigo,
            ScmVisitaCalidad.confirmed_at,
        ).join(
            ScmTrabajoOt, ScmTrabajoOt.id == ScmVisitaCalidad.trabajo_ot_id,
        ).where(
            ScmVisitaCalidad.ot_id.in_(ot_ids),
            ScmVisitaCalidad.estado == "CONFIRMED",
        ).order_by(
            ScmVisitaCalidad.ot_id, ScmVisitaCalidad.numero,
        )
    ).all()
    grouped = {}
    for row in rows:
        grouped.setdefault(row.ot_id, []).append({
            "visita_id": str(row.id),
            "tipo": row.tipo,
            "numero": row.numero,
            "trabajo_id": str(row.trabajo_ot_id),
            "trabajo_codigo": row.codigo,
            "confirmado_at": row.confirmed_at.isoformat() if row.confirmed_at else None,
        })
    return grouped


def _summary_work_rows(session, ot_ids, *, quality=False):
    if not ot_ids:
        return [], {}
    assignment_id = (
        select(ScmAsignacionPersonalTrabajoOt.id)
        .where(
            ScmAsignacionPersonalTrabajoOt.trabajo_ot_id == ScmTrabajoOt.id,
            ScmAsignacionPersonalTrabajoOt.estado.in_(("ACTIVA", "PREVISTA")),
        )
        .order_by(
            case((ScmAsignacionPersonalTrabajoOt.estado == "ACTIVA", 0), else_=1),
            ScmAsignacionPersonalTrabajoOt.asignada_at.desc(),
            ScmAsignacionPersonalTrabajoOt.id.desc(),
        )
        .limit(1)
        .correlate(ScmTrabajoOt)
        .scalar_subquery()
    )
    assignment_worker_id = (
        select(ScmAsignacionPersonalTrabajoOt.trabajador_id)
        .where(ScmAsignacionPersonalTrabajoOt.id == assignment_id)
        .correlate(ScmTrabajoOt)
        .scalar_subquery()
    )
    assignment_worker_name = (
        select(func.trim(Trabajador.nombres + " " + Trabajador.apellidos))
        .where(Trabajador.id == assignment_worker_id)
        .correlate(ScmTrabajoOt)
        .scalar_subquery()
    )
    assignment_state = (
        select(ScmAsignacionPersonalTrabajoOt.estado)
        .where(ScmAsignacionPersonalTrabajoOt.id == assignment_id)
        .correlate(ScmTrabajoOt)
        .scalar_subquery()
    )
    assignment_version = (
        select(ScmAsignacionPersonalTrabajoOt.version)
        .where(ScmAsignacionPersonalTrabajoOt.id == assignment_id)
        .correlate(ScmTrabajoOt)
        .scalar_subquery()
    )
    statement = (
        select(
            ScmTrabajoOt.id.label("work_id"),
            ScmTrabajoOt.orden_trabajo_id.label("ot_id"),
            ScmTrabajoOt.codigo.label("work_code"),
            ScmTrabajoOt.secuencia,
            ScmTrabajoOt.estado.label("work_state"),
            ScmTrabajoOt.version.label("work_version"),
            ScmTrabajoOt.orden_operacion_id.label("operation_id"),
            ScmTrabajoOt.cantidad_objetivo_un,
            ScmTrabajoOt.cantidad_confirmada_un,
            ScmTrabajoColor.corrida_fabricacion_id.label("run_id"),
            ScmTrabajoColor.color_nombre_snapshot.label("color_snapshot"),
            ScmCorridaFabricacion.codigo.label("run_code"),
            ColorProduccion.hex_referencia.label("color_hex"),
            ColorBase.nombre.label("color_base"),
            FamiliaColor.nombre.label("color_family"),
            ScmOrdenOperacion.codigo.label("operation_code"),
            assignment_id.label("assignment_id"),
            assignment_worker_id.label("assignment_worker_id"),
            assignment_worker_name.label("assignment_worker_name"),
            assignment_state.label("assignment_state"),
            assignment_version.label("assignment_version"),
            ScmOrdenOperacionSalida.id.label("output_id"),
            ScmOrdenOperacionSalida.corrida_fabricacion_id.label("output_run_id"),
            ScmOrdenOperacionSalida.orden_operacion_id.label("output_operation_id"),
            ScmArticulo.id.label("article_id"),
            ScmArticulo.codigo.label("article_code"),
            ScmArticulo.nombre.label("article_name"),
            ScmArticulo.clase.label("article_class"),
            ScmArticulo.unidad_base.label("article_unit"),
        )
        .select_from(ScmTrabajoOt)
        .outerjoin(ScmTrabajoColor, ScmTrabajoColor.trabajo_ot_id == ScmTrabajoOt.id)
        .outerjoin(ScmCorridaFabricacion, ScmCorridaFabricacion.id == ScmTrabajoColor.corrida_fabricacion_id)
        .outerjoin(
            ColorProduccion,
            ColorProduccion.id == func.coalesce(
                ScmTrabajoColor.color_id_snapshot,
                ScmCorridaFabricacion.color_produccion_id,
            ),
        )
        .outerjoin(ColorBase, ColorBase.id == ColorProduccion.color_base_id)
        .outerjoin(FamiliaColor, FamiliaColor.id == ColorProduccion.familia_color_id)
        .outerjoin(ScmOrdenOperacion, ScmOrdenOperacion.id == ScmTrabajoOt.orden_operacion_id)
        .outerjoin(
            ScmOrdenOperacionSalida,
            or_(
                ScmOrdenOperacionSalida.corrida_fabricacion_id == ScmTrabajoColor.corrida_fabricacion_id,
                ScmOrdenOperacionSalida.orden_operacion_id == ScmTrabajoOt.orden_operacion_id,
            ),
        )
        .outerjoin(ScmArticulo, ScmArticulo.id == ScmOrdenOperacionSalida.articulo_scm_id)
        .where(ScmTrabajoOt.orden_trabajo_id.in_(ot_ids))
        .order_by(ScmTrabajoOt.orden_trabajo_id, ScmTrabajoOt.secuencia, ScmOrdenOperacionSalida.id)
    )
    if quality:
        statement = statement.outerjoin(
            ScmArticuloPiezaColor,
            ScmArticuloPiezaColor.articulo_id == ScmArticulo.id,
        ).outerjoin(
            PiezaColor,
            PiezaColor.sku == ScmArticuloPiezaColor.pieza_color_sku,
        ).outerjoin(
            ScmOrdenFabricacion,
            ScmOrdenFabricacion.orden_operacion_id == ScmTrabajoOt.orden_operacion_id,
        ).outerjoin(
            Molde,
            Molde.codigo == func.coalesce(
                ScmTrabajoColor.molde_codigo_snapshot,
                ScmOrdenFabricacion.molde_id,
            ),
        )
        statement = statement.add_columns(
            func.coalesce(
                ScmTrabajoColor.molde_codigo_snapshot,
                ScmOrdenFabricacion.molde_id,
            ).label("mold_id"),
            Molde.nombre.label("mold_name"),
            ScmOrdenFabricacion.snapshot_tiempo_ciclo_seg.label("cycle_seconds"),
            PiezaColor.pieza_id.label("piece_id"),
        )
    by_work = {}
    for row in session.execute(statement).all():
        mapping = row._mapping
        work_id = mapping["work_id"]
        work = by_work.setdefault(work_id, {
            "ot_id": mapping["ot_id"],
            "id": work_id,
            "codigo": mapping["work_code"],
            "secuencia": mapping["secuencia"],
            "estado": mapping["work_state"],
            "version": mapping["work_version"],
            "orden_fabricacion_id": mapping["operation_id"],
            "orden_fabricacion_codigo": mapping["operation_code"],
            "corrida_fabricacion_id": mapping["run_id"],
            "corrida_codigo": mapping["run_code"],
            "color": mapping["color_snapshot"] or (
                " ".join(item for item in (mapping["color_base"], mapping["color_family"]) if item)
                or None
            ),
            "color_hex": mapping["color_hex"],
            "cantidad_objetivo_un": mapping["cantidad_objetivo_un"],
            "cantidad_confirmada_un": mapping["cantidad_confirmada_un"],
            "asignacion_vigente": (
                {
                    "id": str(mapping["assignment_id"]),
                    "trabajador_id": mapping["assignment_worker_id"],
                    "trabajador": mapping["assignment_worker_name"],
                    "estado": mapping["assignment_state"],
                    "version": mapping["assignment_version"],
                }
                if mapping["assignment_id"] is not None else None
            ),
            "articulos_salida": [],
            "molde_id": mapping.get("mold_id") if quality else None,
            "molde_nombre": mapping.get("mold_name") if quality else None,
            "snapshot_tiempo_ciclo_seg": (
                _compact_number(mapping["cycle_seconds"])
                if quality and mapping.get("cycle_seconds") is not None else None
            ),
            "output_ids": set(),
            "run_outputs": [],
            "operation_outputs": [],
        })
        output_id = mapping["output_id"]
        if output_id is not None and output_id not in work["output_ids"] and mapping["article_id"] is not None:
            work["output_ids"].add(output_id)
            article = {
                "id": mapping["article_id"],
                "codigo": mapping["article_code"],
                "nombre": mapping["article_name"],
                "clase": mapping["article_class"],
                "unidad": mapping["article_unit"],
            }
            if quality:
                article["pieza_id"] = mapping.get("piece_id")
            # Keep the exact run as the preferred source.  The operation-level
            # fallback intentionally retains every operation output, matching
            # _batch_work_output_articles when a run has no own outputs.
            work["operation_outputs"].append(article)
            if (
                mapping["output_run_id"] is not None
                    and mapping["output_run_id"] == mapping["run_id"]
            ):
                work["run_outputs"].append(article)
    for item in by_work.values():
        item["articulos_salida"] = item["run_outputs"] or item["operation_outputs"]
    projected = []
    for item in by_work.values():
        projected.append(SimpleNamespace(**{
            key: value for key, value in item.items()
            if key not in {"ot_id", "output_ids", "run_outputs", "operation_outputs"}
        }))
    return projected, by_work


def _summary_assembly_contexts(session, ot_ids):
    assembly_ids = list(ot_ids)
    if not assembly_ids:
        return {}
    context_work = aliased(ScmTrabajoOt)
    context_ot = aliased(RegistroDiarioProduccion)
    context_color = aliased(ScmTrabajoColor)
    context_run = aliased(ScmCorridaFabricacion)
    context_catalog_color = aliased(ColorProduccion)
    context_operation = aliased(ScmOrdenOperacion)
    context_machine = aliased(Maquina)
    statement = (
        select(
            RegistroDiarioProduccion.id.label("ot_id"),
            ScmOrdenOperacion.id.label("order_id"),
            ScmOrdenOperacion.codigo.label("order_code"),
            ScmOrdenOperacionSalida.id.label("output_id"),
            ScmOrdenOperacionSalida.cantidad_objetivo.label("output_quantity"),
            ScmArticulo.id.label("article_id"),
            ScmArticulo.codigo.label("article_code"),
            ScmArticulo.nombre.label("article_name"),
            ScmArticulo.clase.label("article_class"),
            ScmArticulo.unidad_base.label("article_unit"),
            ScmSolicitudAbastecimiento.codigo.label("supply_code"),
            ScmSolicitudAbastecimiento.estado.label("supply_state"),
            context_ot.public_id.label("context_ot_public_id"),
            context_ot.codigo_ot.label("context_ot_code"),
            context_ot.estado.label("context_ot_state"),
            context_ot.fecha.label("context_ot_date"),
            context_machine.nombre.label("context_machine"),
            context_work.id.label("context_work_id"),
            context_work.codigo.label("context_work_code"),
            context_work.secuencia.label("context_work_sequence"),
            context_work.estado.label("context_work_state"),
            context_work.orden_operacion_id.label("context_operation_id"),
            context_operation.codigo.label("context_operation_code"),
            context_work.version.label("context_work_version"),
            context_color.corrida_fabricacion_id.label("context_run_id"),
            context_run.codigo.label("context_run_code"),
            context_color.color_nombre_snapshot.label("context_color_snapshot"),
            context_catalog_color.hex_referencia.label("context_color_hex"),
        )
        .select_from(RegistroDiarioProduccion)
        .outerjoin(ScmOrdenOperacion, ScmOrdenOperacion.id == RegistroDiarioProduccion.orden_operacion_id)
        .outerjoin(ScmSolicitudAbastecimiento, ScmSolicitudAbastecimiento.orden_trabajo_id == RegistroDiarioProduccion.id)
        .outerjoin(ScmOrdenOperacionSalida, ScmOrdenOperacionSalida.orden_operacion_id == RegistroDiarioProduccion.orden_operacion_id)
        .outerjoin(ScmArticulo, ScmArticulo.id == ScmOrdenOperacionSalida.articulo_scm_id)
        .outerjoin(context_work, context_work.id == RegistroDiarioProduccion.trabajo_color_contexto_id)
        .outerjoin(context_ot, context_ot.id == context_work.orden_trabajo_id)
        .outerjoin(context_operation, context_operation.id == context_work.orden_operacion_id)
        .outerjoin(context_color, context_color.trabajo_ot_id == context_work.id)
        .outerjoin(context_run, context_run.id == context_color.corrida_fabricacion_id)
        .outerjoin(
            context_catalog_color,
            context_catalog_color.id == func.coalesce(
                context_color.color_id_snapshot,
                context_run.color_produccion_id,
            ),
        )
        .outerjoin(context_machine, context_machine.id == context_ot.maquina_id)
        .where(RegistroDiarioProduccion.id.in_(assembly_ids))
        .order_by(RegistroDiarioProduccion.id, ScmOrdenOperacionSalida.id)
    )
    contexts = {}
    for row in session.execute(statement).all():
        mapping = row._mapping
        item = contexts.setdefault(mapping["ot_id"], {
            "orden_armado": {
                "id": str(mapping["order_id"]) if mapping["order_id"] else None,
                "codigo": mapping["order_code"],
                "salida": None,
            },
            "abastecimiento": (
                {"codigo": mapping["supply_code"], "estado": mapping["supply_state"]}
                if mapping["supply_code"] else None
            ),
            "ot_fabricacion_contexto": None,
            "trabajo_color_contexto": None,
        })
        if item["orden_armado"]["salida"] is None and mapping["article_id"] is not None:
            item["orden_armado"]["salida"] = {
                "articulo": {
                    "id": mapping["article_id"],
                    "codigo": mapping["article_code"],
                    "nombre": mapping["article_name"],
                    "clase": mapping["article_class"],
                    "unidad": mapping["article_unit"],
                },
                "cantidad_objetivo": _compact_number(mapping["output_quantity"] or 0),
            }
        if item["trabajo_color_contexto"] is None and mapping["context_work_id"] is not None:
            context_color_name = mapping["context_color_snapshot"]
            item["ot_fabricacion_contexto"] = {
                "public_id": str(mapping["context_ot_public_id"]),
                "codigo_ot": mapping["context_ot_code"],
                "estado": mapping["context_ot_state"],
                "fecha_operativa": mapping["context_ot_date"].isoformat() if mapping["context_ot_date"] else None,
                "maquina": mapping["context_machine"],
            }
            item["trabajo_color_contexto"] = {
                "id": str(mapping["context_work_id"]),
                "codigo": mapping["context_work_code"],
                "secuencia": mapping["context_work_sequence"],
                "estado": mapping["context_work_state"],
                "version": mapping["context_work_version"],
                "orden_fabricacion_id": str(mapping["context_operation_id"]) if mapping["context_operation_id"] else None,
                "orden_fabricacion_codigo": mapping["context_operation_code"],
                "corrida_fabricacion_id": str(mapping["context_run_id"]) if mapping["context_run_id"] else None,
                "corrida_codigo": mapping["context_run_code"],
                "color": context_color_name,
                "color_hex": mapping["context_color_hex"],
            }
    return contexts


def _list_ots_summary(
    session, *, actor_id, op_number=None, operation_order_id=None, tipo_ot=None,
    operational_date=None, machine_id=None, machine=None, shift=None,
    quality=False, fabrication_context_public_id=None,
):
    normalized_type = str(tipo_ot or "").strip().upper()
    if normalized_type and normalized_type not in ("FABRICACION", "ENSAMBLE"):
        raise ScmServiceError(
            "OT_TYPE_INVALID", "tipo_ot debe ser FABRICACION o ENSAMBLE.", status_code=400
        )
    if op_number and operation_order_id:
        raise ScmServiceError(
            "AMBIGUOUS_ORDER_FILTER",
            "Filtre las OT por OP legacy o por OF, no por ambas.", status_code=400,
        )
    parsed_date = _parse_date(operational_date) if operational_date else None
    parsed_machine = _summary_machine_id(machine_id)
    normalized_shift = required_text(shift, field="turno", max_length=20).upper() if shift else None
    if normalized_shift and normalized_shift not in {"DIA", "NOCHE", "EXTRA"}:
        raise ScmServiceError(
            "INVALID_SHIFT",
            "turno debe ser DIA, NOCHE o EXTRA.",
            status_code=400,
        )
    statement = select(
        RegistroDiarioProduccion.id.label("ot_id"),
        RegistroDiarioProduccion.public_id,
        RegistroDiarioProduccion.codigo_ot,
        RegistroDiarioProduccion.estado,
        RegistroDiarioProduccion.tipo_ot,
        RegistroDiarioProduccion.version,
        RegistroDiarioProduccion.fecha,
        RegistroDiarioProduccion.turno,
        RegistroDiarioProduccion.maquina_id,
        RegistroDiarioProduccion.maquina_nombre_snapshot,
        RegistroDiarioProduccion.maquina_codigo_snapshot,
        RegistroDiarioProduccion.centro_trabajo_id,
        RegistroDiarioProduccion.responsable_id,
        RegistroDiarioProduccion.maquinista_previsto_id,
        RegistroDiarioProduccion.modo_ejecucion_ensamble,
        RegistroDiarioProduccion.orden_operacion_id,
        RegistroDiarioProduccion.cantidad_objetivo,
        RegistroDiarioProduccion.cantidad_confirmada,
        RegistroDiarioProduccion.calidad_visitas_periodicas_previstas,
        RegistroDiarioProduccion.trabajo_color_contexto_id,
        RegistroDiarioProduccion.ot_fabricacion_contexto_id,
        Maquina.id.label("machine_row_id"), Maquina.nombre.label("machine_name"), Maquina.codigo.label("machine_code"), Maquina.activo.label("machine_active"), Maquina.estado.label("machine_state"),
        ScmCentroTrabajo.id.label("center_id"), ScmCentroTrabajo.codigo.label("center_code"), ScmCentroTrabajo.nombre.label("center_name"), ScmCentroTrabajo.tipo.label("center_type"),
    ).select_from(RegistroDiarioProduccion)
    # Use scalar worker lookups to retain one row per OT without ORM graph loading.
    responsible = aliased(Trabajador)
    planned = aliased(Trabajador)
    statement = statement.add_columns(
        func.trim(responsible.nombres + " " + responsible.apellidos).label("responsible_name"),
        func.trim(planned.nombres + " " + planned.apellidos).label("planned_name"),
    ).outerjoin(Maquina, Maquina.id == RegistroDiarioProduccion.maquina_id).outerjoin(
        ScmCentroTrabajo, ScmCentroTrabajo.id == RegistroDiarioProduccion.centro_trabajo_id
    ).outerjoin(responsible, responsible.id == RegistroDiarioProduccion.responsable_id).outerjoin(
        planned, planned.id == RegistroDiarioProduccion.maquinista_previsto_id
    )
    filters = [RegistroDiarioProduccion.codigo_ot_sintetico.is_(False)]
    if normalized_type:
        filters.append(RegistroDiarioProduccion.tipo_ot == normalized_type)
    if parsed_date:
        filters.append(RegistroDiarioProduccion.fecha == parsed_date)
    if parsed_machine is not None:
        filters.append(RegistroDiarioProduccion.maquina_id == parsed_machine)
    if machine:
        normalized_machine = str(machine).strip().upper()
        filters.append(or_(func.upper(RegistroDiarioProduccion.maquina_codigo_snapshot) == normalized_machine, func.upper(RegistroDiarioProduccion.maquina_nombre_snapshot) == normalized_machine))
    if normalized_shift:
        filters.append(RegistroDiarioProduccion.turno == normalized_shift)
    if fabrication_context_public_id is not None:
        filters.extend((
            RegistroDiarioProduccion.tipo_ot == "ENSAMBLE",
            RegistroDiarioProduccion.modo_ejecucion_ensamble == "CONCURRENTE",
            RegistroDiarioProduccion.ot_fabricacion_contexto_id == fabrication_context_public_id,
        ))
    if op_number:
        filters.append(RegistroDiarioProduccion.orden_id == op_number)
    if operation_order_id:
        try:
            canonical_id = uuid.UUID(str(operation_order_id))
        except (TypeError, ValueError, AttributeError) as error:
            raise ScmServiceError("INVALID_UUID", "orden_operacion_id debe ser un UUID valido.", status_code=400) from error
        filters.append(or_(RegistroDiarioProduccion.orden_operacion_id == canonical_id, RegistroDiarioProduccion.trabajos_ot.any(ScmTrabajoOt.orden_operacion_id == canonical_id)))
    rows = session.execute(statement.where(*filters).order_by(RegistroDiarioProduccion.fecha.desc(), RegistroDiarioProduccion.id.desc())).all()
    if not rows:
        return {"items": []}
    headers = []
    for row in rows:
        data = row._mapping
        headers.append(SimpleNamespace(
            id=data["ot_id"], public_id=data["public_id"], codigo_ot=data["codigo_ot"], estado=data["estado"], tipo_ot=data["tipo_ot"], version=data["version"], fecha=data["fecha"], turno=data["turno"], maquina_id=data["maquina_id"], maquina_nombre_snapshot=data["maquina_nombre_snapshot"] or data["machine_name"], maquina_codigo_snapshot=data["maquina_codigo_snapshot"] or data["machine_code"], maquina=SimpleNamespace(id=data["machine_row_id"], nombre=data["machine_name"], codigo=data["machine_code"], activo=data["machine_active"], estado=data["machine_state"]) if data["machine_row_id"] else None, centro_trabajo=SimpleNamespace(id=data["center_id"], codigo=data["center_code"], nombre=data["center_name"], tipo=data["center_type"]) if data["center_id"] else None, responsable_id=data["responsable_id"], responsable=data["responsible_name"], maquinista_previsto_id=data["maquinista_previsto_id"], maquinista_previsto=data["planned_name"], modo_ejecucion_ensamble=data["modo_ejecucion_ensamble"], orden_operacion_id=data["orden_operacion_id"], cantidad_objetivo=data["cantidad_objetivo"], cantidad_confirmada=data["cantidad_confirmada"], calidad_visitas_periodicas_previstas=data["calidad_visitas_periodicas_previstas"], trabajo_color_contexto_id=data["trabajo_color_contexto_id"], ot_fabricacion_contexto_id=data["ot_fabricacion_contexto_id"],
        ))
    ot_ids = [item.id for item in headers]
    works, _work_rows = _summary_work_rows(session, ot_ids, quality=quality)
    work_ids = [work.id for work in works]
    # Keep the mapping from the SQL row list without a second query.
    work_by_ot = {}
    work_by_id = {work.id: work for work in works}
    for work_id, raw in _work_rows.items():
        work_by_ot.setdefault(raw["ot_id"], []).append(work_by_id[work_id])
    summaries = _summary_manga_aggregates(session, ot_ids=ot_ids, work_ids=work_ids)
    quality_visits = _quality_confirmed_summary(session, ot_ids) if quality else {}
    assembly_contexts = _summary_assembly_contexts(session, [item.id for item in headers if item.tipo_ot == "ENSAMBLE"])
    items = []
    for header in headers:
        assembly = assembly_contexts.get(header.id)
        items.append(_serialize_ot_summary(
            header,
            works=work_by_ot.get(header.id, []),
            manga_summaries=summaries,
            assembly_context=assembly,
            quality=quality,
            quality_visits=quality_visits.get(header.id, []),
        ))
    return {"items": items}


def get_ot(session, *, actor_id, public_id, view=None):
    view_mode = _summary_view(view)
    if view_mode == "calidad":
        _load_quality_read_actor(session, actor_id)
    else:
        actor = load_actor(session, actor_id, capability="OT_VER")
    statement = select(RegistroDiarioProduccion).where(
        RegistroDiarioProduccion.public_id == public_id
    )
    if view_mode == "calidad":
        statement = statement.options(
            selectinload(RegistroDiarioProduccion.trabajos_ot)
            .selectinload(ScmTrabajoOt.trabajo_color)
            .selectinload(ScmTrabajoColor.corrida)
            .selectinload(ScmCorridaFabricacion.salidas)
            .selectinload(ScmOrdenOperacionSalida.articulo),
            selectinload(RegistroDiarioProduccion.trabajos_ot)
            .selectinload(ScmTrabajoOt.orden_operacion)
            .selectinload(ScmOrdenOperacion.salidas)
            .selectinload(ScmOrdenOperacionSalida.articulo),
            selectinload(RegistroDiarioProduccion.trabajos_ot)
            .selectinload(ScmTrabajoOt.mangas)
            .selectinload(ScmManga.lote_articulo)
            .selectinload(ScmLoteArticulo.articulo),
            selectinload(RegistroDiarioProduccion.trabajos_ot)
            .selectinload(ScmTrabajoOt.mangas)
            .selectinload(ScmManga.correccion_asignacion)
            .selectinload(ScmCorreccionAsignacionManga.origen_trabajo),
            selectinload(RegistroDiarioProduccion.trabajos_ot)
            .selectinload(ScmTrabajoOt.mangas)
            .selectinload(ScmManga.correccion_asignacion)
            .selectinload(ScmCorreccionAsignacionManga.destino_trabajo),
            selectinload(RegistroDiarioProduccion.trabajos_ot)
            .selectinload(ScmTrabajoOt.mangas)
            .selectinload(ScmManga.correccion_asignacion)
            .selectinload(ScmCorreccionAsignacionManga.destino_asignacion),
            selectinload(RegistroDiarioProduccion.trabajos_ot)
            .selectinload(ScmTrabajoOt.mangas)
            .selectinload(ScmManga.tramos_trabajo)
            .selectinload(ScmTramoMangaTrabajo.trabajo),
        )
    ot = session.scalar(statement)
    if ot is None or ot.codigo_ot_sintetico:
        raise ScmServiceError(
            "OT_NOT_FOUND", "La OT SCM no existe.", status_code=404
        )
    if view_mode == "calidad":
        return {"ot": _quality_ot_payload(session, ot=ot, actor_id=actor_id)}
    payload = _serialize_ot(ot)
    if actor.tiene_capacidad("MANGA_PESAJE_VER"):
        attach_regularized_weighings(session, ot_id=ot.id, payload=payload)
    return {"ot": payload}


def _quality_ot_payload(session, *, ot, actor_id):
    """Read-only quality projection for one OT, keeping legacy fields intact."""
    mangas = session.scalars(
        select(ScmManga)
        .options(
            selectinload(ScmManga.lote_articulo)
            .selectinload(ScmLoteArticulo.articulo),
            selectinload(ScmManga.correccion_asignacion)
            .selectinload(ScmCorreccionAsignacionManga.origen_trabajo),
            selectinload(ScmManga.correccion_asignacion)
            .selectinload(ScmCorreccionAsignacionManga.destino_trabajo),
            selectinload(ScmManga.correccion_asignacion)
            .selectinload(ScmCorreccionAsignacionManga.destino_asignacion),
            selectinload(ScmManga.tramos_trabajo)
            .selectinload(ScmTramoMangaTrabajo.trabajo),
        )
        .where(ScmManga.ot_id == ot.id)
        .order_by(ScmManga.secuencia_ot)
    ).all()
    serialization_context = _batch_ot_serialization_context(session, [ot])
    payload = _serialize_ot(
        ot,
        mangas=mangas,
        assembly_context=serialization_context["assembly_by_ot"].get(ot.id, (None, None)),
        color_context=serialization_context["color_context_by_ot"].get(ot.id),
        output_articles_by_work=serialization_context["output_articles_by_work"],
        quality_mangas=True,
    )
    works, _rows = _summary_work_rows(session, [ot.id], quality=True)
    by_work = {str(work.id): work for work in works}
    for work_payload in payload.get("trabajos_color", []):
        work = by_work.get(str(work_payload.get("id")))
        if work is None:
            continue
        work_payload.update({
            "molde_id": getattr(work, "molde_id", None),
            "molde_nombre": getattr(work, "molde_nombre", None),
            "snapshot_tiempo_ciclo_seg": getattr(
                work, "snapshot_tiempo_ciclo_seg", None
            ),
        })
        piece_ids = {
            article.get("id"): article.get("pieza_id")
            for article in (getattr(work, "articulos_salida", None) or [])
            if article.get("id") is not None
        }
        for article in work_payload.get("articulos_salida", []):
            article["pieza_id"] = piece_ids.get(article.get("id"))

    linked_assembly = _list_ots_summary(
        session,
        actor_id=actor_id,
        tipo_ot="ENSAMBLE",
        quality=True,
        fabrication_context_public_id=ot.public_id,
    )
    payload["ots_armado"] = linked_assembly["items"]
    quality_visits = session.scalars(
        select(ScmVisitaCalidad)
        .options(selectinload(ScmVisitaCalidad.trabajo))
        .where(ScmVisitaCalidad.ot_id == ot.id)
        .order_by(ScmVisitaCalidad.numero, ScmVisitaCalidad.recorded_at)
    ).all()
    payload["visitas_calidad"] = [item.to_dict() for item in quality_visits]
    return payload


def list_ots(
    session,
    *,
    actor_id,
    op_number=None,
    operation_order_id=None,
    tipo_ot=None,
    operational_date=None,
    machine_id=None,
    machine=None,
    shift=None,
    view=None,
):
    view_mode = _summary_view(view)
    if view_mode == "calidad":
        _load_quality_read_actor(session, actor_id)
    else:
        load_actor(session, actor_id, capability="OT_VER")
    if view_mode in {"resumen", "calidad"}:
        return _list_ots_summary(
            session,
            actor_id=actor_id,
            op_number=op_number,
            operation_order_id=operation_order_id,
            tipo_ot=tipo_ot,
            operational_date=operational_date,
            machine_id=machine_id,
            machine=machine,
            shift=shift,
            quality=view_mode == "calidad",
        )
    statement = (
        select(RegistroDiarioProduccion)
        .options(
            selectinload(RegistroDiarioProduccion.detalles),
            selectinload(
                RegistroDiarioProduccion.ot_fabricacion_contexto
            ),
        )
        .where(RegistroDiarioProduccion.codigo_ot_sintetico.is_(False))
    )
    normalized_type = str(tipo_ot or "").strip().upper()
    if normalized_type and normalized_type not in ("FABRICACION", "ENSAMBLE"):
        raise ScmServiceError(
            "OT_TYPE_INVALID",
            "tipo_ot debe ser FABRICACION o ENSAMBLE.",
            status_code=400,
        )
    if normalized_type:
        statement = statement.where(
            RegistroDiarioProduccion.tipo_ot == normalized_type
        )
    if operational_date:
        statement = statement.where(
            RegistroDiarioProduccion.fecha == _parse_date(operational_date)
        )
    if machine_id is not None and str(machine_id).strip():
        try:
            parsed_machine_id = int(machine_id)
        except (TypeError, ValueError) as error:
            raise ScmServiceError(
                "INVALID_MACHINE", "maquina_id debe ser entero.", status_code=400
            ) from error
        if parsed_machine_id <= 0:
            raise ScmServiceError(
                "INVALID_MACHINE", "maquina_id debe ser positivo.", status_code=400
            )
        statement = statement.where(
            RegistroDiarioProduccion.maquina_id == parsed_machine_id
        )
    if machine:
        normalized_machine = str(machine).strip().upper()
        statement = statement.where(or_(
            func.upper(RegistroDiarioProduccion.maquina_codigo_snapshot)
            == normalized_machine,
            func.upper(RegistroDiarioProduccion.maquina_nombre_snapshot)
            == normalized_machine,
        ))
    if shift:
        normalized_shift = required_text(
            shift, field="turno", max_length=20
        ).upper()
        statement = statement.where(
            RegistroDiarioProduccion.turno == normalized_shift
        )
    if op_number and operation_order_id:
        raise ScmServiceError(
            "AMBIGUOUS_ORDER_FILTER",
            "Filtre las OT por OP legacy o por OF, no por ambas.",
            status_code=400,
        )
    if op_number:
        statement = statement.where(
            RegistroDiarioProduccion.orden_id == op_number
        )
    if operation_order_id:
        try:
            canonical_id = uuid.UUID(str(operation_order_id))
        except (TypeError, ValueError, AttributeError) as error:
            raise ScmServiceError(
                "INVALID_UUID",
                "orden_operacion_id debe ser un UUID valido.",
                status_code=400,
            ) from error
        statement = statement.where(
            or_(
                RegistroDiarioProduccion.orden_operacion_id == canonical_id,
                RegistroDiarioProduccion.trabajos_ot.any(
                    ScmTrabajoOt.orden_operacion_id == canonical_id
                ),
            )
        )
    items = session.scalars(
        statement.order_by(
            RegistroDiarioProduccion.fecha.desc(),
            RegistroDiarioProduccion.id.desc(),
        )
    ).all()
    mangas_by_ot = {item.id: [] for item in items}
    if mangas_by_ot:
        for manga in session.scalars(
            select(ScmManga)
            .where(ScmManga.ot_id.in_(mangas_by_ot))
            .order_by(ScmManga.ot_id, ScmManga.secuencia_ot)
        ).all():
            mangas_by_ot[manga.ot_id].append(manga)
    serialization_context = _batch_ot_serialization_context(session, items)
    return {
        "items": [
            _serialize_ot(
                item,
                mangas=mangas_by_ot[item.id],
                assembly_context=serialization_context[
                    "assembly_by_ot"
                ].get(item.id, (None, None)),
                color_context=serialization_context[
                    "color_context_by_ot"
                ].get(item.id),
                output_articles_by_work=serialization_context[
                    "output_articles_by_work"
                ],
            )
            for item in items
        ]
    }


_ASSEMBLY_OT_ANNULMENT_LINKS = {
    ("scm_manga", "ot_id"),
    ("scm_asignacion_plan_manga_ot", "ot_id"),
    ("scm_solicitud_abastecimiento", "orden_trabajo_id"),
}
_ASSEMBLY_MANGA_ANNULMENT_LINKS = {
    ("scm_etiqueta_manga", "manga_id"),
    ("scm_reserva_wip_salida", "manga_id"),
}


def _has_fk_rows(session, foreign_key, value):
    return session.scalar(
        select(foreign_key.parent)
        .where(foreign_key.parent == value)
        .limit(1)
    ) is not None


def _assembly_ot_annulment_blocker(
    ot, *, session, lock=False, order=None, mangas=None,
    inspect_dependencies=True,
):
    """Check the narrow, history-preserving ENSAMBLE OT exception."""
    if ot.codigo_ot_sintetico or ot.estado != "PLANIFICADA" \
            or ot.iniciada_at or ot.cerrada_at:
        return "Solo se puede anular una OT de armado planificada que nunca haya iniciado."
    if ot.orden_operacion_id is None:
        return "La OT de armado no conserva una OA operativa resoluble."
    if order is None:
        order_statement = select(ScmOrdenOperacion).where(
            ScmOrdenOperacion.id == ot.orden_operacion_id,
        )
        if lock:
            order_statement = order_statement.with_for_update()
        order = session.scalar(order_statement)
    if order is None or order.tipo != "ENSAMBLE":
        return "La OT de armado no conserva una OA operativa resoluble."
    if ot.trabajos_ot:
        return "La OT tiene trabajos vinculados; no se anula en cascada."

    if mangas is None:
        manga_statement = select(ScmManga).where(
            ScmManga.ot_id == ot.id,
        ).order_by(ScmManga.secuencia_ot)
        if lock:
            manga_statement = manga_statement.with_for_update()
        mangas = session.scalars(manga_statement).all()
    if not mangas:
        return "La OT de armado debe conservar al menos una manga histórica anulada."
    if any(manga.estado != "ANULADA" for manga in mangas):
        return "Todas las mangas de la OT de armado deben estar anuladas."

    if not inspect_dependencies:
        return "La elegibilidad de anulación requiere verificación transaccional al anular."

    manga_ids = [manga.id for manga in mangas]
    # Keep label rows in the same deterministic manga order as the parent
    # rows.  Mutation callers pass lock=True, so a concurrent label state
    # change cannot slip between eligibility validation and the OT update.
    label_statement = select(ScmEtiquetaManga).where(
        ScmEtiquetaManga.manga_id.in_(manga_ids),
    ).order_by(
        ScmEtiquetaManga.manga_id,
        ScmEtiquetaManga.id,
    ).execution_options(populate_existing=True)
    if lock:
        label_statement = label_statement.with_for_update()
    labels = session.scalars(label_statement).all()
    if any(label.estado != "INVALIDADA" for label in labels):
        return "La OT conserva etiquetas de mangas que no fueron invalidadas."

    reservation_statement = select(ScmReservaWipSalida).where(
        ScmReservaWipSalida.manga_id.in_(manga_ids),
    ).order_by(ScmReservaWipSalida.id)
    if lock:
        reservation_statement = reservation_statement.with_for_update()
    reservations = session.scalars(reservation_statement).all()
    if any(
        reservation.estado != "CANCELADA"
        or Decimal(reservation.cantidad_aplicada or 0) != Decimal("0")
        for reservation in reservations
    ):
        return "La OT conserva reservas de armado activas o aplicadas."

    assignment_statement = select(ScmAsignacionPlanMangaOt).where(
        ScmAsignacionPlanMangaOt.ot_id == ot.id,
    ).order_by(ScmAsignacionPlanMangaOt.id)
    if lock:
        assignment_statement = assignment_statement.with_for_update()
    assignments = session.scalars(assignment_statement).all()
    if any(
        assignment.trabajo_ot_id is not None
        or Decimal(assignment.cantidad_asignada_un or 0) != Decimal("0")
        or assignment.mangas_asignadas != 0
        for assignment in assignments
    ):
        return "La OT conserva cuota de mangas activa o aplicada."

    request_statement = select(ScmSolicitudAbastecimiento).where(
        ScmSolicitudAbastecimiento.orden_trabajo_id == ot.id,
    ).order_by(ScmSolicitudAbastecimiento.created_at)
    if lock:
        request_statement = request_statement.with_for_update()
    requests = session.scalars(request_statement).all()
    if any(request.estado != "CANCELADA" for request in requests):
        return "La OT conserva una solicitud de abastecimiento operativa."

    # Enumerate every incoming FK and fail closed for links not explicitly
    # admitted above; this prevents future operational tables widening scope.
    target = RegistroDiarioProduccion.__table__
    for table in target.metadata.tables.values():
        for foreign_key in table.foreign_keys:
            if foreign_key.column is not target.c.id:
                continue
            link = (table.name, foreign_key.parent.name)
            if link not in _ASSEMBLY_OT_ANNULMENT_LINKS \
                    and _has_fk_rows(session, foreign_key, ot.id):
                return "La OT tiene registros operativos vinculados; conserva la jornada y revisa su historial."

    manga_table = ScmManga.__table__
    for manga_id in manga_ids:
        for table in target.metadata.tables.values():
            for foreign_key in table.foreign_keys:
                if foreign_key.column is not manga_table.c.id:
                    continue
                link = (table.name, foreign_key.parent.name)
                if link not in _ASSEMBLY_MANGA_ANNULMENT_LINKS \
                        and _has_fk_rows(session, foreign_key, manga_id):
                    return "La manga conserva hechos físicos u operativos; revisa su historial."
    return None


def _empty_ot_annulment_blocker(
    ot, *, session=None, lock=False, order=None, mangas=None,
    inspect_dependencies=True,
):
    if ot.tipo_ot == "ENSAMBLE":
        return _assembly_ot_annulment_blocker(
            ot,
            session=session or db.session,
            lock=lock,
            order=order,
            mangas=mangas,
            inspect_dependencies=inspect_dependencies,
        )
    if (ot.tipo_ot != "FABRICACION" or ot.codigo_ot_sintetico
            or ot.orden_id is not None or ot.orden_operacion_id is not None
            or ot.corrida_fabricacion_id is not None):
        return "Solo se pueden anular OT de fabricación normalizadas y vacías."
    if ot.estado != "PLANIFICADA" or ot.iniciada_at or ot.cerrada_at:
        return "Solo se puede anular una OT planificada que nunca haya iniciado."
    if ot.trabajos_ot:
        return "La OT tiene trabajos vinculados; no se anula en cascada."
    return None


def annul_empty_fabrication_ot(session, *, actor_id, public_id, operation_id, data):
    """M4: keep identity and journal; never cancel operational children."""
    try:
        actor = load_actor(session, actor_id, capability="OT_ANULAR")
        reject_unknown_fields(data, allowed={"version", "motivo"})
        version = expected_version(data.get("version"))
        reason = required_text(data.get("motivo"), field="motivo", max_length=250)
        operation, replay = _reserve_operation(
            session, operation_id, f"/ots/{public_id}/anular", actor, data,
        )
        if replay is not None:
            return replay
        ot = session.scalar(select(RegistroDiarioProduccion).where(
            RegistroDiarioProduccion.public_id == public_id,
        ).with_for_update(of=RegistroDiarioProduccion).execution_options(populate_existing=True))
        if ot is None:
            raise ScmServiceError("OT_NOT_FOUND", "La OT no existe.", status_code=404)
        if ot.version != version:
            raise ScmServiceError("VERSION_CONFLICT", "La OT cambió. Actualiza y revisa antes de anular.", status_code=409)
        blocker = _empty_ot_annulment_blocker(
            ot, session=session, lock=True
        )
        if blocker:
            raise ScmServiceError("OT_ANNULMENT_BLOCKED", blocker, status_code=409)
        # The assembly helper above performs the explicit allow-list census;
        # retain the original all-links guard unchanged for fabrication OT.
        if ot.tipo_ot != "ENSAMBLE":
            target = RegistroDiarioProduccion.__table__
            for table in target.metadata.tables.values():
                for foreign_key in table.foreign_keys:
                    if foreign_key.column is target.c.id:
                        linked = session.scalar(select(foreign_key.parent).where(
                            foreign_key.parent == ot.id,
                        ).limit(1))
                        if linked is not None:
                            raise ScmServiceError(
                                "OT_ANNULMENT_BLOCKED",
                                "La OT tiene registros operativos vinculados. Conserva la jornada y revisa su historial.",
                                status_code=409,
                            )
        before = ot.to_dict()
        ot.estado = "ANULADA"
        ot.version += 1
        event_type = (
            "ASSEMBLY_OT_HEADER_ANNULLED"
            if ot.tipo_ot == "ENSAMBLE"
            else "FABRICATION_OT_HEADER_ANNULLED"
        )
        event = _event("ORDEN_TRABAJO", ot.id, event_type,
                       actor, operation, ot.to_dict())
        event.before_json = before
        event.motivo = reason
        session.add(event)
        session.flush()
        response = {"ot": _serialize_ot(ot)}
        _complete_operation(operation, response)
        session.commit()
        return response
    except Exception:
        session.rollback()
        raise


def list_plant_journeys(
    session,
    *,
    actor_id,
    operational_date,
    shift,
    machine_id=None,
    view=None,
):
    """Aggregate both plant journey families in one authenticated request."""
    if _summary_view(view) == "calidad":
        _load_quality_read_actor(session, actor_id)
    else:
        load_actor(session, actor_id, capability="OT_VER")
    parsed_date = _parse_date(operational_date)
    normalized_shift = required_text(
        shift,
        field="turno",
        max_length=20,
    ).upper()
    machines = session.scalars(
        select(Maquina)
        .options(selectinload(Maquina.tipo_maquina))
        .order_by(Maquina.codigo)
    ).all()
    work_centers = session.scalars(
        select(ScmCentroTrabajo).order_by(ScmCentroTrabajo.codigo)
    ).all()
    journeys = list_ots(
        session,
        actor_id=actor_id,
        operational_date=parsed_date.isoformat(),
        machine_id=machine_id,
        shift=normalized_shift,
        view=view,
    )
    fabrication = []
    assembly = []
    for item in journeys["items"]:
        target = assembly if item["tipo_ot"] == "ENSAMBLE" else fabrication
        target.append(item)
    return {
        "fecha_operativa": parsed_date.isoformat(),
        "turno": normalized_shift,
        "maquinas": [item.to_dict() for item in machines],
        "centros_trabajo": [item.to_dict() for item in work_centers],
        "ots_fabricacion": fabrication,
        "ots_armado": assembly,
    }


def transition_ot(
    session, *, actor_id, public_id, operation_id, data, action
):
    capability = "OT_INICIAR" if action == "iniciar" else "OT_CERRAR"
    actor = load_actor(session, actor_id, capability=capability)
    if action == "cerrar":
        # Preserve the existing OT endpoint while selecting the kg evidence
        # closure before any UN projection can run.
        probe = session.scalar(
            select(RegistroDiarioProduccion)
            .where(RegistroDiarioProduccion.public_id == public_id)
        )
        has_kg_manga = bool(
            probe and any(
                manga.lote_articulo is not None
                and manga.lote_articulo.articulo is not None
                and manga.lote_articulo.articulo.unidad_inventario == "KG"
                for work in probe.trabajos_ot
                for manga in work.mangas
            )
        )
        has_kg_inline_context = bool(
            probe and any(
                reservation.manga is not None
                and reservation.manga.lote_articulo is not None
                and reservation.manga.lote_articulo.articulo is not None
                and reservation.manga.lote_articulo.articulo.unidad_inventario == "KG"
                for work in probe.trabajos_ot
                for saldo in getattr(work, "saldos_wip_salida", ())
                for reservation in getattr(saldo, "reservas", ())
            )
        )
        if has_kg_manga or has_kg_inline_context:
            from app.services.scm_kg_production_service import close_productive_document_kg

            return close_productive_document_kg(
                session,
                actor_id=actor.id,
                documento_tipo="OT",
                documento_id=public_id,
                operation_id=operation_id,
                data=data,
            )
    endpoint = f"/ots/{public_id}/{action}"
    operation, replay = _reserve_operation(
        session, operation_id, endpoint, actor, data
    )
    if replay is not None:
        return replay
    try:
        # Match OF lifecycle lock ordering: resolve the OT, lock its OF
        # aggregate, then lock the physical OT before changing its state.
        ot = session.scalar(
            select(RegistroDiarioProduccion)
            .where(RegistroDiarioProduccion.public_id == public_id)
        )
        if ot is None or ot.codigo_ot_sintetico:
            raise ScmServiceError(
                "OT_NOT_FOUND", "La OT SCM no existe.", status_code=404
            )
        ensure_of_accepts_execution_write(session, ot.orden_operacion_id, action="agregar mangas")
        ot = session.scalar(
            select(RegistroDiarioProduccion)
            .where(RegistroDiarioProduccion.public_id == public_id)
            # The initial probe above may have loaded a stale PLANIFICADA
            # instance while another transaction annulled the same OT.  The
            # row lock must refresh that identity-map entry before validating
            # version/state; otherwise iniciar can overwrite ANULADA after
            # waiting for the annulment transaction to commit.
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if ot.trabajos_ot and action != "cerrar":
            raise ScmServiceError(
                "USE_COLOR_WORK_ACTION",
                "Inicie, pause o complete el trabajo de color; la cabecera se proyecta automaticamente.",
                status_code=409,
            )
        version = expected_version(data.get("version"))
        if ot.version != version:
            raise ScmServiceError(
                "VERSION_CONFLICT",
                "La OT fue modificada por otra operacion.",
                status_code=409,
            )
        if ot.trabajos_ot and action == "cerrar":
            pending_works = [
                item for item in ot.trabajos_ot
                if item.estado not in {"COMPLETADO", "ANULADO"}
            ]
            if pending_works:
                raise ScmServiceError(
                    "OT_HAS_PENDING_COLOR_WORKS",
                    "La OT conserva trabajos de color sin completar o anular.",
                    status_code=409,
                    details={"pending": len(pending_works)},
                )
            ot.estado = "CERRADA"
            ot.cerrada_at = utc_now()
            ot.version += 1
            response = {"ot": _serialize_ot(ot)}
            session.add(_event(
                "ORDEN_TRABAJO", ot.id, "FABRICATION_OT_HEADER_CLOSED",
                actor, operation, response["ot"],
            ))
            _complete_operation(operation, response)
            session.commit()
            return response
        expected_state = "PLANIFICADA" if action == "iniciar" else "EN_EJECUCION"
        if ot.estado != expected_state:
            raise ScmServiceError(
                "INVALID_STATE_TRANSITION",
                f"La OT debe estar {expected_state}.",
                status_code=409,
            )
        if action == "cerrar":
            pending = session.scalar(select(func.count(ScmManga.id)).where(
                ScmManga.ot_id == ot.id,
                ScmManga.estado.notin_(("PESADA", "ANULADA")),
            ))
            if pending:
                raise ScmServiceError(
                    "OT_HAS_PENDING_MANGAS",
                    "La OT conserva mangas sin pesar o anular.",
                    status_code=409,
                    details={"pending": pending},
                )
            ot.estado = "CERRADA"
            ot.cerrada_at = utc_now()
            event_type = "OT_CLOSED"
        else:
            ot.estado = "EN_EJECUCION"
            ot.iniciada_at = utc_now()
            event_type = "OT_STARTED"
        ot.version += 1
        response = {"ot": _serialize_ot(ot)}
        session.add(_event(
            "ORDEN_TRABAJO", ot.id, event_type,
            actor, operation, response["ot"],
        ))
        _complete_operation(operation, response)
        session.commit()
        return response
    except Exception:
        session.rollback()
        raise


def request_extra_manga(
    session, *, actor_id, public_id, operation_id, data
):
    actor = load_actor(
        session, actor_id, capability="MANGA_EXTRA_SOLICITAR"
    )
    endpoint = f"/ots/{public_id}/mangas-extra/solicitudes"
    operation, replay = _reserve_operation(
        session, operation_id, endpoint, actor, data
    )
    if replay is not None:
        return replay
    try:
        ot = session.scalar(select(RegistroDiarioProduccion).where(
            RegistroDiarioProduccion.public_id == public_id
        ))
        if ot is None or ot.codigo_ot_sintetico:
            raise ScmServiceError(
                "OT_NOT_FOUND", "La OT SCM no existe.", status_code=404
            )
        work = _resolve_color_work_for_ot(
            ot, data.get("trabajo_color_id"), required=False
        )
        line = session.get(ScmPlanMangaOpLinea, data.get("plan_linea_id"))
        if line is None or (
            not _plan_line_belongs_to_work(line, work)
            if work is not None else not _plan_line_belongs_to_ot(line, ot)
        ):
            raise ScmServiceError(
                "PLAN_LINE_NOT_FOUND",
                "La linea no corresponde a la orden y corrida de la OT.",
                status_code=404,
            )
        request_item = ScmSolicitudMangaExtra(
            ot_id=ot.id,
            trabajo_ot_id=work.id if work is not None else None,
            plan_linea_id=line.id,
            cantidad_solicitada_un=_decimal(
                data.get("cantidad_un"), "cantidad_un", integral=True
            ),
            motivo=required_text(
                data.get("motivo"), field="motivo", max_length=250
            ),
            solicitada_por_id=actor.id,
        )
        session.add(request_item)
        session.flush()
        response = {"solicitud": _serialize_extra_request(request_item)}
        session.add(_event(
            "SOLICITUD_MANGA_EXTRA", request_item.id,
            "MANGA_EXTRA_REQUESTED", actor, operation,
            response["solicitud"],
        ))
        _complete_operation(operation, response)
        session.commit()
        return response
    except Exception:
        session.rollback()
        raise


def add_normal_mangas(
    session, *, actor_id, public_id, operation_id, data
):
    actor = load_actor(session, actor_id, capability="MANGA_PLANIFICAR")
    endpoint = f"/ots/{public_id}/mangas"
    operation, replay = _reserve_operation(
        session, operation_id, endpoint, actor, data
    )
    if replay is not None:
        return replay
    acquire_kg_productive_write_lock(session)
    try:
        ot = session.scalar(
            select(RegistroDiarioProduccion)
            .where(RegistroDiarioProduccion.public_id == public_id)
            .with_for_update()
        )
        if ot is None or ot.codigo_ot_sintetico:
            raise ScmServiceError(
                "OT_NOT_FOUND", "La OT SCM no existe.", status_code=404
            )
        if ot.estado not in ("PLANIFICADA", "EN_EJECUCION"):
            raise ScmServiceError(
                "INVALID_STATE_TRANSITION",
                "La OT no admite nuevas mangas normales.",
                status_code=409,
            )
        work = None
        color_works = [item for item in ot.trabajos_ot if item.tipo == "COLOR"]
        if color_works:
            requested_work_id = data.get("trabajo_color_id")
            if requested_work_id is not None:
                parsed_work_id = _uuid_value(
                    requested_work_id, field="trabajo_color_id"
                )
                work = next(
                    (item for item in color_works if item.id == parsed_work_id),
                    None,
                )
                if work is None:
                    raise ScmServiceError(
                        "TRABAJO_NO_PERTENECE_A_OT",
                        "El trabajo no pertenece a la OT.",
                        status_code=409,
                    )
            elif len(color_works) == 1:
                work = color_works[0]
            else:
                raise ScmServiceError(
                    "TRABAJO_COLOR_REQUIRED",
                    "La OT contiene varios colores; indique el trabajo.",
                    status_code=422,
                )
        line = session.scalar(
            select(ScmPlanMangaOpLinea)
            .join(ScmPlanMangaOp)
            .where(
                ScmPlanMangaOpLinea.id == data.get("plan_linea_id"),
                ScmPlanMangaOp.estado == "ACTIVO",
            )
            .with_for_update()
        )
        if line is None or (
            not _plan_line_belongs_to_work(line, work)
            if work is not None else not _plan_line_belongs_to_ot(line, ot)
        ):
            raise ScmServiceError(
                "PLAN_LINE_NOT_FOUND",
                "La linea no pertenece al plan activo de la orden y corrida.",
                status_code=404,
            )
        quantity = _decimal(
            data.get("cantidad_un"), "cantidad_un", integral=True
        )
        already = session.scalar(
            select(func.coalesce(
                func.sum(ScmAsignacionPlanMangaOt.cantidad_asignada_un), 0
            )).where(ScmAsignacionPlanMangaOt.plan_linea_id == line.id)
        )
        if Decimal(already) + quantity > Decimal(line.cantidad_objetivo_un):
            raise ScmServiceError(
                "PLAN_BALANCE_EXCEEDED",
                "La asignacion excede el saldo del plan.",
                status_code=409,
            )
        assignment = session.scalar(select(ScmAsignacionPlanMangaOt).where(
            ScmAsignacionPlanMangaOt.plan_linea_id == line.id,
            ScmAsignacionPlanMangaOt.ot_id == ot.id,
            ScmAsignacionPlanMangaOt.trabajo_ot_id
            == (work.id if work is not None else None),
        ))
        new_count = int(math.ceil(
            quantity / Decimal(line.capacidad_efectiva_un)
        ))
        if assignment is None:
            assignment = ScmAsignacionPlanMangaOt(
                plan_linea_id=line.id,
                ot_id=ot.id,
                trabajo_ot_id=work.id if work is not None else None,
                cantidad_asignada_un=quantity,
                mangas_asignadas=new_count,
                asignada_por_id=actor.id,
            )
            session.add(assignment)
            session.flush()
        else:
            assignment.cantidad_asignada_un += quantity
            assignment.mangas_asignadas += new_count
        mangas = _create_mangas(
            session, ot=ot, work=work, line=line, assignment=assignment,
            quantity=quantity, actor=actor, kind="NORMAL",
        )
        if work is not None:
            work.cantidad_objetivo_un += quantity
            work.version += 1
        response = {"mangas": [_serialize_manga(item) for item in mangas]}
        for manga in mangas:
            session.add(_event(
                "MANGA", manga.id, "MANGA_PLANNED",
                actor, operation, _serialize_manga(manga),
            ))
        _complete_operation(operation, response)
        session.commit()
        return response
    except Exception:
        session.rollback()
        raise


def _serialize_extra_request(item):
    return {
        "id": str(item.public_id),
        "ot_id": str(item.ot.public_id),
        "trabajo_color_id": (
            str(item.trabajo_ot_id) if item.trabajo_ot_id else None
        ),
        "plan_linea_id": item.plan_linea_id,
        "cantidad_solicitada_un": _compact_number(
            item.cantidad_solicitada_un
        ),
        "motivo": item.motivo,
        "estado": item.estado,
        "solicitada_por_id": item.solicitada_por_id,
        "resuelta_por_id": item.resuelta_por_id,
        "version": item.version,
    }


def list_extra_manga_requests(
    session,
    *,
    actor_id,
    op_number=None,
    operation_order_id=None,
    state=None,
):
    load_actor(session, actor_id, capability="OT_VER")
    statement = select(ScmSolicitudMangaExtra).join(
        RegistroDiarioProduccion,
        RegistroDiarioProduccion.id == ScmSolicitudMangaExtra.ot_id,
    )
    if op_number:
        statement = statement.where(
            RegistroDiarioProduccion.orden_id == op_number
        )
    if op_number and operation_order_id:
        raise ScmServiceError(
            "AMBIGUOUS_ORDER_FILTER",
            "Filtre las solicitudes por OP legacy o por OF, no por ambas.",
            status_code=400,
        )
    if operation_order_id:
        try:
            canonical_id = uuid.UUID(str(operation_order_id))
        except (TypeError, ValueError, AttributeError) as error:
            raise ScmServiceError(
                "INVALID_UUID",
                "orden_operacion_id debe ser un UUID valido.",
                status_code=400,
            ) from error
        statement = statement.where(
            or_(
                RegistroDiarioProduccion.orden_operacion_id == canonical_id,
                ScmSolicitudMangaExtra.trabajo.has(
                    ScmTrabajoOt.orden_operacion_id == canonical_id
                ),
            )
        )
    if state:
        normalized = str(state).strip().upper()
        if normalized not in {"PENDIENTE", "APROBADA", "RECHAZADA"}:
            raise ScmServiceError(
                "INVALID_EXTRA_REQUEST_STATE",
                "El estado de solicitud extra no es valido.",
                status_code=400,
            )
        statement = statement.where(
            ScmSolicitudMangaExtra.estado == normalized
        )
    items = session.scalars(
        statement.order_by(ScmSolicitudMangaExtra.id.desc())
    ).all()
    return {"items": [_serialize_extra_request(item) for item in items]}


def approve_extra_manga(
    session, *, actor_id, request_id, operation_id, data
):
    actor = load_actor(
        session, actor_id, capability="MANGA_EXTRA_APROBAR"
    )
    endpoint = f"/mangas-extra/solicitudes/{request_id}/aprobar"
    operation, replay = _reserve_operation(
        session, operation_id, endpoint, actor, data
    )
    if replay is not None:
        return replay
    try:
        item = session.scalar(
            select(ScmSolicitudMangaExtra)
            .where(ScmSolicitudMangaExtra.public_id == request_id)
            .with_for_update()
        )
        if item is None:
            raise ScmServiceError(
                "EXTRA_REQUEST_NOT_FOUND",
                "La solicitud no existe.",
                status_code=404,
            )
        if item.estado != "PENDIENTE":
            raise ScmServiceError(
                "INVALID_STATE_TRANSITION",
                "La solicitud ya fue resuelta.",
                status_code=409,
            )
        if item.solicitada_por_id == actor.id:
            raise ScmServiceError(
                "FOUR_EYES_REQUIRED",
                "Solicitante y aprobador deben ser personas distintas.",
                status_code=409,
            )
        item.estado = "APROBADA"
        item.resuelta_por_id = actor.id
        item.resuelta_at = utc_now()
        item.version += 1
        mangas = _create_mangas(
            session,
            ot=item.ot,
            work=item.trabajo,
            line=item.plan_linea,
            assignment=None,
            quantity=item.cantidad_solicitada_un,
            actor=actor,
            kind="EXTRA",
            reason=item.motivo,
            requester_id=item.solicitada_por_id,
            approver_id=actor.id,
        )
        response = {
            "solicitud": _serialize_extra_request(item),
            "mangas": [_serialize_manga(manga) for manga in mangas],
        }
        session.add(_event(
            "SOLICITUD_MANGA_EXTRA", item.id,
            "MANGA_EXTRA_APPROVED", actor, operation, response,
        ))
        _complete_operation(operation, response)
        session.commit()
        return response
    except Exception:
        session.rollback()
        raise


def _label_resources(ot):
    resource_ot = (
        ot.ot_fabricacion_contexto
        if ot.tipo_ot == "ENSAMBLE" and ot.ot_fabricacion_contexto is not None
        else ot
    )
    machine = resource_ot.maquina
    return {
        "maquina": (
            resource_ot.maquina_nombre_snapshot
            or (machine.nombre if machine else None)
            or resource_ot.maquina_codigo_snapshot
            or (machine.codigo if machine else None)
        ),
        "turno": ot.turno or resource_ot.turno,
    }


def _label_payload(manga, label_id, version):
    work = manga.trabajo
    canonical = work is not None or manga.ot.orden_operacion_id is not None
    operation_order = (
        work.orden_operacion if work is not None else manga.ot.orden_operacion
    )
    order_code = (
        operation_order.codigo
        if canonical
        else manga.ot.orden_id
    )
    template_version = "PREPESAJE_TSPL_6"
    personal = manga.asignacion_personal_trabajo
    worker = personal.trabajador if personal is not None else manga.maquinista_previsto
    estimated_kg = (
        Decimal(manga.cantidad_planificada_un)
        * Decimal(manga.peso_unitario_snapshot_g)
        / Decimal("1000")
    )
    piece_name = manga.articulo_nombre_snapshot
    article = manga.lote_articulo.articulo if manga.lote_articulo else None
    piece_link = article.pieza_color if article is not None else None
    piece_color = piece_link.pieza_color if piece_link is not None else None
    if piece_color is not None and piece_color.pieza_rel is not None:
        piece_name = piece_color.pieza_rel.nombre
    production_order = (
        operation_order.plan_produccion.orden_produccion
        if canonical
        and operation_order.plan_produccion is not None
        else None
    )
    op_code = (
        production_order.codigo
        if production_order is not None
        else (manga.ot.orden_id if not canonical else None)
    )
    qr = {
        "v": 1,
        "type": "SCM_MANGA_LABEL",
        "manga_id": str(manga.public_id),
        "label_id": str(label_id),
        "label_type": "PREPESAJE",
        "label_version": version,
        "trabajo_color_id": str(work.id) if work is not None else None,
    }
    return {
        "template": {
            "version": template_version,
            "barcode_contract": "MANGA_CODE128",
            "qr_required": False,
            "dpi": 203,
            "sheet_width_mm": 109,
            "sheet_height_mm": 50,
            "gap_mm": 3,
            "sticker_width_mm": 50,
            "columns_x_dots": [24, 464],
        },
        "generated_at": utc_now().isoformat(),
        "fecha_ot": manga.ot.fecha.isoformat(),
        "maquinista": worker.nombre_completo if worker else None,
        "operador": worker.nombre_completo if worker else None,
        **_label_resources(manga.ot),
        "ot": {
            "id": str(manga.ot.public_id),
            "codigo": manga.ot.codigo_ot,
        },
        "op": op_code,
        "trabajo_color": (
            {
                "id": str(work.id),
                "codigo": work.codigo,
                "corrida_fabricacion_id": str(
                    work.trabajo_color.corrida_fabricacion_id
                ),
            }
            if work is not None else None
        ),
        "responsable_tipo": (
            "RESPONSABLE_ARMADO"
            if manga.ot.tipo_ot == "ENSAMBLE" else "MAQUINISTA"
        ),
        "pieza_color": (
            (
                f"{manga.articulo_nombre_snapshot} "
                f"({manga.pieza_color_sku_snapshot})"
            )
            if manga.pieza_color_sku_snapshot
            else manga.articulo_nombre_snapshot
        ),
        "pieza": piece_name,
        "color": manga.color_snapshot,
        "codigo_manga": manga.codigo,
        "tipo_manga": manga.tipo,
        "cantidad_planificada_un": _compact_number(
            manga.cantidad_planificada_un
        ),
        "kg_estimados": format(estimated_kg, ".3f"),
        "kg_teoricos": format(estimated_kg, ".3f"),
        "qr": qr,
        **(
            {
                (
                    "oa_ot"
                    if manga.ot.tipo_ot == "ENSAMBLE"
                    else "of_ot"
                ): (
                    f"{order_code} - {manga.ot.codigo_ot}"
                )
            }
            if canonical
            else {"op_ot": f"{order_code} - {manga.ot.codigo_ot}"}
        ),
    }


def generate_prelabels(
    session, *, actor_id, manga_id, operation_id, data
):
    actor = load_actor(
        session, actor_id, capability="MANGA_ETIQUETA_PRE_GENERAR"
    )
    endpoint = f"/mangas/{manga_id}/etiquetas-prepesaje"
    operation, replay = _reserve_operation(
        session, operation_id, endpoint, actor, data
    )
    if replay is not None:
        return replay
    try:
        raw_ids = data.get("manga_ids", [str(manga_id)])
        if not isinstance(raw_ids, list) or not raw_ids:
            raise ScmServiceError(
                "LABEL_BATCH_SIZE",
                "Un trabajo de impresion contiene al menos una manga.",
                status_code=422,
            )
        ids = [uuid.UUID(str(value)) for value in raw_ids]
        if ids[0] != manga_id or len(set(ids)) != len(ids):
            raise ScmServiceError(
                "INVALID_LABEL_BATCH",
                "La primera manga debe coincidir con la ruta y no repetirse.",
                status_code=422,
            )
        # Lock identities in database order before checking their current
        # label. Two overlapping requests therefore serialize on the same
        # manga rows and cannot both reserve a new active label.
        mangas = session.scalars(
            select(ScmManga)
            .where(ScmManga.public_id.in_(ids))
            .order_by(ScmManga.id)
            .with_for_update()
        ).all()
        by_id = {manga.public_id: manga for manga in mangas}
        if len(by_id) != len(ids):
            raise ScmServiceError(
                "MANGA_NOT_FOUND", "Una manga no existe.", status_code=404
            )
        ordered = [by_id[item] for item in ids]
        if len({item.ot_id for item in ordered}) != 1:
            raise ScmServiceError(
                "INVALID_LABEL_BATCH",
                "Todas las mangas deben pertenecer a la misma OT.",
                status_code=422,
            )
        if len({item.trabajo_ot_id for item in ordered}) != 1:
            raise ScmServiceError(
                "MIXED_COLOR_WORK_LABEL_BATCH",
                "Todas las mangas deben pertenecer al mismo trabajo de color.",
                status_code=422,
            )
        ineligible = [
            manga for manga in ordered if manga.estado != "PLANIFICADA"
        ]
        if ineligible:
            raise ScmServiceError(
                "INVALID_MANGA_STATE",
                "Solo las mangas planificadas pueden recibir una preetiqueta.",
                status_code=409,
                details={"mangas": [
                    {
                        "manga_id": str(manga.public_id),
                        "codigo": manga.codigo,
                        "estado": manga.estado,
                    }
                    for manga in ineligible
                ]},
            )
        current_labels = session.scalars(
            select(ScmEtiquetaManga)
            .where(
                ScmEtiquetaManga.manga_id.in_([item.id for item in ordered]),
            )
            .order_by(
                ScmEtiquetaManga.manga_id,
                ScmEtiquetaManga.version.desc(),
                ScmEtiquetaManga.id.desc(),
            )
        ).all()
        active_by_manga = {}
        max_version_by_manga = {}
        for current in current_labels:
            max_version_by_manga[current.manga_id] = max(
                current.version,
                max_version_by_manga.get(current.manga_id, 0),
            )
            if current.estado in (
                "GENERADA",
                "IMPRESA",
                "FALLIDA_SIN_EMISION",
                "EMISION_INCIERTA",
            ):
                active_by_manga.setdefault(current.manga_id, current)
        labels = []
        for manga in ordered:
            active = active_by_manga.get(manga.id)
            if active is not None:
                raise ScmServiceError(
                    "LABEL_ALREADY_EMITTED",
                    "La manga ya posee una etiqueta vigente.",
                    status_code=409,
                    details={"manga_id": str(manga.public_id)},
                )
            version = max_version_by_manga.get(manga.id, 0) + 1
            label_id = uuid.uuid4()
            payload = _label_payload(manga, label_id, version)
            labels.append((manga, label_id, version, payload))
        job_hash = _json_hash([item[3] for item in labels])
        job = ScmTrabajoImpresionManga(
            plantilla_version=labels[0][3]["template"]["version"],
            payload_hash=job_hash,
            solicitado_por_id=actor.id,
        )
        session.add(job)
        session.flush()
        models = []
        for manga, label_id, version, payload in labels:
            label = ScmEtiquetaManga(
                public_id=label_id,
                manga_id=manga.id,
                trabajo_impresion_id=job.public_id,
                version=version,
                plantilla_version=payload["template"]["version"],
                payload_json=payload,
                payload_hash=_json_hash(payload),
            )
            manga.estado = "PREETIQUETADA"
            manga.version += 1
            session.add(label)
            models.append(label)
        session.flush()
        response = {
            "print_job_id": str(job.public_id),
            "template": labels[0][3]["template"],
            "labels": [_serialize_label(label) for label in models],
        }
        for label in models:
            session.add(_event(
                "ETIQUETA_MANGA", label.id, "PRE_LABEL_GENERATED",
                actor, operation, _serialize_label(label),
            ))
        _complete_operation(operation, response)
        session.commit()
        return response
    except (ValueError, AttributeError) as error:
        session.rollback()
        raise ScmServiceError(
            "INVALID_UUID", "Una identidad UUID no es valida.", status_code=400
        ) from error
    except Exception:
        session.rollback()
        raise


def annul_manga(
    session, *, actor_id, manga_id, operation_id, data
):
    actor = load_actor(session, actor_id, capability="MANGA_ANULAR")
    endpoint = f"/mangas/{manga_id}/anular"
    operation, replay = _reserve_operation(
        session, operation_id, endpoint, actor, data
    )
    if replay is not None:
        return replay
    try:
        manga = session.scalar(
            select(ScmManga)
            .where(ScmManga.public_id == manga_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if manga is None:
            raise ScmServiceError(
                "MANGA_NOT_FOUND", "La manga no existe.", status_code=404
            )
        if manga.estado not in {"PLANIFICADA", "PREETIQUETADA"}:
            raise ScmServiceError(
                "INVALID_STATE_TRANSITION",
                "Solo una manga aun no pesada puede anularse por esta accion.",
                status_code=409,
            )
        reason = required_text(
            data.get("motivo"), field="motivo", max_length=500
        )
        before = _serialize_manga(manga)
        inline_candidates = session.scalars(
            select(ScmReservaWipSalida)
            .where(
                ScmReservaWipSalida.manga_id == manga.id,
                ScmReservaWipSalida.estado
                == "CREDITO_EN_LINEA_PENDIENTE",
            )
            .order_by(ScmReservaWipSalida.id)
        ).all()
        inline_reservations = []
        for candidate in inline_candidates:
            saldo = session.get(ScmSaldoWipSalida, candidate.saldo_id)
            if saldo is None:
                raise ScmServiceError(
                    "INLINE_RESERVATION_CONTEXT_MISMATCH",
                    "La reserva en línea perdió su saldo de origen.",
                    status_code=409,
                )
            source_work = session.scalar(
                select(ScmTrabajoOt)
                .where(ScmTrabajoOt.id == saldo.trabajo_color_id)
                .with_for_update()
            )
            assignment = session.scalar(
                select(ScmAsignacionPlanMangaOt)
                .where(
                    ScmAsignacionPlanMangaOt.id
                    == candidate.asignacion_plan_id
                )
                .with_for_update()
            )
            reservation = session.scalar(
                select(ScmReservaWipSalida)
                .where(ScmReservaWipSalida.id == candidate.id)
                .with_for_update()
            )
            if (
                source_work is None
                or assignment is None
                or assignment.trabajo_ot_id != source_work.id
                or reservation is None
                or reservation.estado
                != "CREDITO_EN_LINEA_PENDIENTE"
            ):
                raise ScmServiceError(
                    "INLINE_RESERVATION_CONTEXT_MISMATCH",
                    "La reserva en línea ya no coincide con la cuota del TrabajoColor.",
                    status_code=409,
                )
            quantity = (
                Decimal(reservation.cantidad_reservada)
                - Decimal(reservation.cantidad_aplicada)
            )
            assigned = Decimal(assignment.cantidad_asignada_un)
            target = Decimal(source_work.cantidad_objetivo_un or 0)
            confirmed = Decimal(source_work.cantidad_confirmada_un or 0)
            if assigned < quantity or target - confirmed < quantity:
                raise ScmServiceError(
                    "INLINE_RESERVATION_CONTEXT_MISMATCH",
                    "La cuota reservada ya no permite cancelar la manga.",
                    status_code=409,
                )
            assignment.cantidad_asignada_un = assigned - quantity
            source_work.cantidad_objetivo_un = target - quantity
            source_work.version += 1
            reservation.estado = "CANCELADA"
            inline_reservations.append(reservation)
        returned = _annul_unweighed_manga_model(
            manga, actor=actor, reason=reason
        )
        if manga.trabajo is not None and manga.trabajo.estado == "COMPLETADO":
            manga.trabajo.estado = "PAUSADO"
            manga.trabajo.completada_at = None
            manga.trabajo.pausada_at = utc_now()
            _recompute_parent_state(session, manga.trabajo)
        response = {
            "manga": _serialize_manga(manga),
            "plan": {
                "plan_linea_id": manga.plan_linea_id,
                "trabajo_color_id": (
                    str(manga.trabajo_ot_id) if manga.trabajo_ot_id else None
                ),
                "cantidad_devuelta_un": _compact_number(returned),
            },
            "reservas_produccion_linea_canceladas": [
                str(item.id) for item in inline_reservations
            ],
        }
        event = _event(
            "MANGA", manga.id, "MANGA_CANCELLED",
            actor, operation, response["manga"],
        )
        event.before_json = before
        event.motivo = reason
        session.add(event)
        _complete_operation(operation, response)
        session.commit()
        return response
    except Exception:
        session.rollback()
        raise


def replace_prelabel(
    session, *, actor_id, label_id, operation_id, data
):
    actor = load_actor(
        session,
        actor_id,
        capability="MANGA_ETIQUETA_REEMPLAZAR_APROBAR",
    )
    endpoint = f"/etiquetas/{label_id}/reemplazos"
    operation, replay = _reserve_operation(
        session, operation_id, endpoint, actor, data
    )
    if replay is not None:
        return replay
    try:
        old_probe = session.scalar(
            select(ScmEtiquetaManga)
            .where(ScmEtiquetaManga.public_id == label_id)
            .execution_options(populate_existing=True)
        )
        if old_probe is None:
            raise ScmServiceError(
                "LABEL_NOT_FOUND", "La etiqueta no existe.", status_code=404
            )
        manga = session.scalar(
            select(ScmManga)
            .where(ScmManga.id == old_probe.manga_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        old = session.scalar(
            select(ScmEtiquetaManga)
            .where(
                ScmEtiquetaManga.id == old_probe.id,
                ScmEtiquetaManga.public_id == label_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if old is None or manga is None:
            raise ScmServiceError(
                "LABEL_NOT_FOUND", "La etiqueta no existe.", status_code=404
            )
        old.manga = manga
        if old.estado == "INVALIDADA":
            raise ScmServiceError(
                "LABEL_INVALIDATED",
                "La etiqueta ya fue invalidada.",
                status_code=409,
            )
        if manga.estado == "ANULADA":
            raise ScmServiceError(
                "INVALID_STATE_TRANSITION",
                "Una manga anulada no admite otra etiqueta.",
                status_code=409,
            )
        if old.tipo == "PREPESAJE" and old.manga.tramos_trabajo:
            raise ScmServiceError(
                "OPEN_MANGA_QR_MUST_BE_PRESERVED",
                "Una manga con contenido o continuidad conserva su preetiqueta y QR originales.",
                status_code=409,
            )
        reason = required_text(
            data.get("motivo"), field="motivo", max_length=500
        )
        new_id = uuid.uuid4()
        version = max(
            (
                item.version
                for item in manga.etiquetas
                if item.tipo == old.tipo
            ),
            default=0,
        ) + 1
        if old.tipo == "PREPESAJE":
            new_payload = _label_payload(manga, new_id, version)
        else:
            new_payload = copy.deepcopy(old.payload_json)
            new_payload["generated_at"] = utc_now().isoformat()
            if "qr" in new_payload:
                new_payload["qr"] = {
                    **new_payload["qr"],
                    "label_id": str(new_id),
                    "label_type": old.tipo,
                    "label_version": version,
                }
            else:
                new_payload["artifact_id"] = str(new_id)
                new_payload["artifact_version"] = version
        job = ScmTrabajoImpresionManga(
            payload_hash=_json_hash([new_payload]),
            solicitado_por_id=actor.id,
            plantilla_version=(
                new_payload["template"]["version"] if old.tipo == "PREPESAJE"
                else old.plantilla_version
            ),
        )
        session.add(job)
        session.flush()
        replacement = ScmEtiquetaManga(
            public_id=new_id,
            manga_id=old.manga_id,
            trabajo_impresion_id=job.public_id,
            tipo=old.tipo,
            version=version,
            plantilla_version=job.plantilla_version,
            payload_json=new_payload,
            payload_hash=_json_hash(new_payload),
        )
        session.add(replacement)
        session.flush()
        old.estado = "INVALIDADA"
        old.invalidada_por_id = actor.id
        old.invalidada_at = utc_now()
        old.motivo_invalidacion = reason
        old.reemplazada_por_id = replacement.id
        if old.tipo == "POSTPESAJE":
            manga.estado = "PESADA"
            manga.version += 1
        response = {
            "print_job_id": str(job.public_id),
            "label": _serialize_label(replacement),
            "invalidated_label_id": str(old.public_id),
        }
        session.add(_event(
            "ETIQUETA_MANGA", replacement.id, "LABEL_REPLACED",
            actor, operation, response,
        ))
        _complete_operation(operation, response)
        session.commit()
        return response
    except Exception:
        session.rollback()
        raise


def _print_job_status(job):
    return {
        "GENERADO": "PENDING",
        "PARCIAL": "PARTIAL",
        "PROCESADO": "PRINTED",
        "FALLIDO": "FAILED",
    }.get(job.estado, "FAILED")


def _serialize_print_job(job):
    printable = [
        label for label in job.etiquetas
        if _is_actionable_print_label(label)
    ]
    response = {
        "print_job_id": str(job.public_id),
        "status": _print_job_status(job),
        "estado": job.estado,
        "station_id": job.station_id,
        "plantilla_version": job.plantilla_version,
        "payload_hash": job.payload_hash,
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "processed_at": (
            job.processed_at.isoformat() if job.processed_at else None
        ),
        "labels": [_serialize_label(label) for label in printable],
    }
    # Multi-manga PREPESAJE jobs are consumed in 2-up rows by the newer
    # weighing station. Keep the complete batch available so a partial retry
    # does not lose rows that already reached the printer.
    all_labels = list(job.etiquetas)
    if _is_prelabel_batch_job(job):
        batch = []
        for label in all_labels:
            serialized = _serialize_label(label)
            if (
                label.manga is not None
                and label.manga.estado == "ANULADA"
            ):
                serialized["estado"] = "INVALIDADA"
            batch.append(serialized)
        response["prelabel_batch"] = batch
    return response


def _is_prelabel_batch_job(job):
    labels = list(job.etiquetas)
    return len(labels) > 2 and all(
        label.tipo == "PREPESAJE" for label in labels
    )


def _ensure_print_job_has_printable_manga(job, *, allow_no_actionable=False):
    printable = [
        label for label in job.etiquetas
        if _is_actionable_print_label(label)
    ]
    if printable:
        return
    if allow_no_actionable and (
        _is_prelabel_batch_job(job)
        or any(
            label.manga is not None and label.manga.estado != "ANULADA"
            for label in job.etiquetas
        )
    ):
        return
    if any(
        label.manga is not None and label.manga.estado != "ANULADA"
        for label in job.etiquetas
    ):
        raise ScmServiceError(
            "PRINT_JOB_NOT_ACTIONABLE",
            "El trabajo no contiene etiquetas pendientes de impresion.",
            status_code=409,
        )
    annulled = [label.manga for label in job.etiquetas if label.manga is not None]
    raise ScmServiceError(
        "MANGA_ANULADA",
        "El trabajo de impresion contiene una manga anulada.",
        status_code=409,
        details={"mangas": [
            {"id": str(manga.public_id), "codigo": manga.codigo}
            for manga in annulled
        ]},
    )


def _is_actionable_print_label(label):
    return (
        label.manga is not None
        and label.manga.estado != "ANULADA"
        and label.estado in {"GENERADA", "FALLIDA_SIN_EMISION"}
    )


def _print_job_has_actionable_labels():
    return ScmTrabajoImpresionManga.etiquetas.any(
        and_(
            ScmEtiquetaManga.estado.in_(
                ("GENERADA", "FALLIDA_SIN_EMISION")
            ),
            ScmEtiquetaManga.manga.has(ScmManga.estado != "ANULADA"),
        )
    )


def _reload_print_job_labels_for_update(session, job):
    """Reload the job graph after locking the parent, in a fixed order.

    ACK can arrive after a replacement or manga annulment was committed in a
    different session.  Eagerly loaded relationships would otherwise leave
    the identity map with the old label/manga state.  We discover the foreign
    keys without locks, lock mangas in id order, then lock labels in id order;
    this matches the manga-first mutation path used by annulment.
    """
    rows = session.execute(
        select(
            ScmEtiquetaManga.id,
            ScmEtiquetaManga.manga_id,
        )
        .where(ScmEtiquetaManga.trabajo_impresion_id == job.public_id)
        .order_by(ScmEtiquetaManga.id)
        .execution_options(populate_existing=True)
    ).all()
    mangas = {}
    for manga_id in sorted({row.manga_id for row in rows}):
        manga = session.scalar(
            select(ScmManga)
            .where(ScmManga.id == manga_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if manga is not None:
            mangas[manga_id] = manga
    labels = []
    for row in rows:
        label = session.scalar(
            select(ScmEtiquetaManga)
            .where(
                ScmEtiquetaManga.id == row.id,
                ScmEtiquetaManga.trabajo_impresion_id == job.public_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if label is None:
            continue
        manga = mangas.get(label.manga_id)
        if manga is not None:
            # Ensure serializers and actionability checks use the locked row.
            label.manga = manga
        labels.append(label)
    return labels


def list_control_print_jobs(session, *, actor_id, filters=None):
    """Read-only central outbox for production supervisors.

    Unlike the station inbox this view never claims a job and does not hide
    jobs already assigned to another station.
    """
    load_actor(session, actor_id, capability="OT_VER")
    filters = filters or {}
    normalized_status = str(filters.get("status") or "PENDING").strip().upper()
    normalized_type = str(filters.get("tipo") or "ALL").strip().upper()
    allowed_statuses = {"PENDING", "PARTIAL", "PRINTED", "FAILED", "ALL"}
    if normalized_status not in allowed_statuses:
        raise ScmServiceError(
            "INVALID_PRINT_JOB_STATUS",
            "El estado de impresion no es valido.",
            status_code=400,
        )
    if normalized_type not in {
        "PREPESAJE", "POSTPESAJE", "CONTROL_PESO", "ALL"
    }:
        raise ScmServiceError(
            "INVALID_PRINT_JOB_TYPE",
            "El tipo de etiqueta no es valido.",
            status_code=400,
        )
    try:
        limit = int(filters.get("limit") or 50)
    except (TypeError, ValueError) as error:
        raise ScmServiceError(
            "INVALID_LIMIT", "El limite debe ser numerico.", status_code=400,
        ) from error
    if not 1 <= limit <= 100:
        raise ScmServiceError(
            "INVALID_LIMIT", "El limite debe estar entre 1 y 100.", status_code=400,
        )

    query = (
        select(ScmTrabajoImpresionManga)
        .options(
            selectinload(ScmTrabajoImpresionManga.etiquetas)
            .selectinload(ScmEtiquetaManga.manga)
        )
        .order_by(
            ScmTrabajoImpresionManga.created_at.desc(),
            ScmTrabajoImpresionManga.public_id.desc(),
        )
        .limit(limit)
    )
    if normalized_status == "PENDING":
        query = query.where(
            ScmTrabajoImpresionManga.estado.in_(("GENERADO", "PARCIAL", "FALLIDO")),
            _print_job_has_actionable_labels(),
        )
    elif normalized_status != "ALL":
        query = query.where(
            ScmTrabajoImpresionManga.estado
            == {"PARTIAL": "PARCIAL", "PRINTED": "PROCESADO", "FAILED": "FALLIDO"}[
                normalized_status
            ]
        )
    if normalized_type != "ALL":
        query = query.where(
            ScmTrabajoImpresionManga.etiquetas.any(
                ScmEtiquetaManga.tipo == normalized_type
            )
        )
    search = str(filters.get("q") or "").strip()
    if search:
        like = f"%{search}%"
        query = query.where(
            or_(
                ScmTrabajoImpresionManga.etiquetas.any(
                    ScmEtiquetaManga.manga.has(ScmManga.codigo.ilike(like))
                ),
                ScmTrabajoImpresionManga.etiquetas.any(
                    ScmEtiquetaManga.public_id.cast(String).ilike(like)
                ),
            )
        )
    jobs = session.scalars(query).all()
    items = [_serialize_print_job(job) for job in jobs]
    return {
        "items": items,
        "count": len(items),
        "as_of": utc_now().isoformat(),
    }

def list_station_print_jobs(
    session, *, station_id, status="PENDING", limit=20
):
    """List actionable PREPESAJE and CONTROL_PESO jobs for one station.

    ``PENDING`` is an actionable inbox: it includes never-printed, partial and
    failed jobs while excluding fully printed jobs. Exact status filters remain
    available for diagnostics and history.
    """
    normalized_status = str(status or "PENDING").strip().upper()
    allowed_statuses = {"PENDING", "PARTIAL", "PRINTED", "FAILED", "ALL"}
    if normalized_status not in allowed_statuses:
        raise ScmServiceError(
            "INVALID_PRINT_JOB_STATUS",
            "El estado de bandeja de impresion no es valido.",
            status_code=400,
        )
    try:
        effective_limit = int(limit)
    except (TypeError, ValueError) as error:
        raise ScmServiceError(
            "INVALID_LIMIT",


            "El limite de la bandeja debe ser numerico.",
            status_code=400,
        ) from error
    if not 1 <= effective_limit <= 100:
        raise ScmServiceError(
            "INVALID_LIMIT",
            "El limite de la bandeja debe estar entre 1 y 100.",
            status_code=400,
        )

    query = (
        select(ScmTrabajoImpresionManga)
        .where(
            ScmTrabajoImpresionManga.etiquetas.any(
                ScmEtiquetaManga.tipo.in_(("PREPESAJE", "CONTROL_PESO"))
            ),
            or_(
                ScmTrabajoImpresionManga.station_id.is_(None),
                ScmTrabajoImpresionManga.station_id == station_id,
            ),
        )
        .options(
            selectinload(
                ScmTrabajoImpresionManga.etiquetas
            ).selectinload(ScmEtiquetaManga.manga)
        )
        .order_by(
            ScmTrabajoImpresionManga.created_at.desc(),
            ScmTrabajoImpresionManga.public_id.desc(),
        )
        .limit(effective_limit)
    )
    if normalized_status == "PENDING":
        query = query.where(
            ScmTrabajoImpresionManga.estado.in_(
                ("GENERADO", "PARCIAL", "FALLIDO")
            ),
            _print_job_has_actionable_labels(),
        )
    elif normalized_status != "ALL":
        query = query.where(
            ScmTrabajoImpresionManga.estado
            == {
                "PARTIAL": "PARCIAL",
                "PRINTED": "PROCESADO",
                "FAILED": "FALLIDO",
            }[normalized_status]
        )
    jobs = session.scalars(query).all()
    serialized = [_serialize_print_job(job) for job in jobs]
    return {"print_jobs": serialized, "count": len(serialized)}


def get_station_print_job(session, *, station_id, print_job_id):
    """Return preview data. This read must never reserve the print job."""
    job = session.scalar(
        select(ScmTrabajoImpresionManga)
        .where(ScmTrabajoImpresionManga.public_id == print_job_id)
        .options(
            selectinload(
                ScmTrabajoImpresionManga.etiquetas
            ).selectinload(ScmEtiquetaManga.manga)
        )
    )
    if job is None:
        raise ScmServiceError(
            "PRINT_JOB_NOT_FOUND",
            "El trabajo de impresion no existe.",
            status_code=404,
        )
    if job.station_id is not None and job.station_id != station_id:
        raise ScmServiceError(
            "PRINT_JOB_STATION_MISMATCH",
            "El trabajo pertenece a otra estacion.",
            status_code=403,
        )
    _ensure_print_job_has_printable_manga(
        job, allow_no_actionable=_is_prelabel_batch_job(job)
    )
    return _serialize_print_job(job)


def claim_station_print_job(session, *, station_id, print_job_id):
    """Atomically reserve a job immediately before physical printing."""
    job = session.scalar(
        select(ScmTrabajoImpresionManga)
        .where(ScmTrabajoImpresionManga.public_id == print_job_id)
        .options(
            selectinload(ScmTrabajoImpresionManga.etiquetas)
            .selectinload(ScmEtiquetaManga.manga)
        )
        .with_for_update()
    )
    if job is None:
        raise ScmServiceError(
            "PRINT_JOB_NOT_FOUND",
            "El trabajo de impresion no existe.",
            status_code=404,
        )
    if job.station_id not in (None, station_id):
        raise ScmServiceError(
            "PRINT_JOB_ALREADY_CLAIMED",
            "El trabajo ya fue reservado por otra estacion.",
            status_code=409,
        )
    _ensure_print_job_has_printable_manga(job)
    if job.estado == "PROCESADO":
        raise ScmServiceError(
            "PRINT_JOB_ALREADY_PROCESSED",
            "El trabajo ya fue impreso completamente.",
            status_code=409,
        )
    if job.station_id is None:
        job.station_id = station_id
        session.commit()
    return _serialize_print_job(job)


def acknowledge_station_print_job(
    session, *, station_id, print_job_id, data
):
    job = session.scalar(
        select(ScmTrabajoImpresionManga)
        .where(ScmTrabajoImpresionManga.public_id == print_job_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if job is None:
        raise ScmServiceError(
            "PRINT_JOB_NOT_FOUND",
            "El trabajo de impresion no existe.",
            status_code=404,
        )
    if job.station_id not in (None, station_id):
        raise ScmServiceError(
            "PRINT_JOB_STATION_MISMATCH",
            "El trabajo pertenece a otra estacion.",
            status_code=403,
        )
    locked_labels = _reload_print_job_labels_for_update(session, job)
    if not any(_is_actionable_print_label(label) for label in locked_labels):
        if not any(
            label.manga is not None and label.manga.estado != "ANULADA"
            for label in locked_labels
        ):
            annulled = [
                label.manga for label in locked_labels if label.manga is not None
            ]
            raise ScmServiceError(
                "MANGA_ANULADA",
                "El trabajo de impresion contiene una manga anulada.",
                status_code=409,
                details={"mangas": [
                    {"id": str(manga.public_id), "codigo": manga.codigo}
                    for manga in annulled
                ]},
            )
    results = data.get("results")
    if not isinstance(results, list) or not results:
        raise ScmServiceError(
            "REQUIRED_FIELD", "Se requieren resultados por etiqueta.",
            status_code=400,
        )
    allowed = {
        "IMPRESA", "FALLIDA_SIN_EMISION", "EMISION_INCIERTA"
    }
    for result in results:
        label_id = result.get("label_id")
        try:
            label_public_id = uuid.UUID(str(label_id))
        except (TypeError, ValueError, AttributeError):
            label_public_id = None
        label = next(
            (
                candidate for candidate in locked_labels
                if candidate.public_id == label_public_id
            ),
            None,
        )
        state = str(result.get("estado", "")).upper()
        if label is None:
            raise ScmServiceError(
                "INVALID_PRINT_RESULT",
                "El resultado no pertenece al trabajo o es invalido.",
                status_code=422,
            )
        manga = label.manga
        if manga is not None and manga.estado == "ANULADA":
            raise ScmServiceError(
                "MANGA_ANULADA",
                "La etiqueta pertenece a una manga anulada.",
                status_code=409,
            )
        if label.estado == "INVALIDADA":
            raise ScmServiceError(
                "IDEMPOTENCY_CONFLICT",
                "La etiqueta fue invalidada y no puede imprimirse.",
                status_code=409,
            )
        if state not in allowed:
            raise ScmServiceError(
                "INVALID_PRINT_RESULT",
                "El resultado no pertenece al trabajo o es invalido.",
                status_code=422,
            )
        if label.estado in {"IMPRESA", "EMISION_INCIERTA"}:
            if label.estado != state:
                raise ScmServiceError(
                    "IDEMPOTENCY_CONFLICT",
                    "La etiqueta ya tiene otro resultado.",
                    status_code=409,
                )
            continue
        if label.estado not in {"GENERADA", "FALLIDA_SIN_EMISION"}:
            raise ScmServiceError(
                "IDEMPOTENCY_CONFLICT",
                "La etiqueta ya no esta pendiente de impresion.",
                status_code=409,
            )
        # FALLIDA_SIN_EMISION confirms that no physical label was emitted.
        # Therefore the same immutable job may be attempted again. Its local
        # station log remains append-only while the central state advances.
        label.estado = state
        label.station_id = station_id
        label.printer_name = str(result.get("printer_name") or "")[:160] or None
        label.error_tecnico = str(result.get("error") or "")[:500] or None
        if state == "IMPRESA":
            label.printed_at = utc_now()
            if label.tipo == "POSTPESAJE":
                manga.estado = "PENDIENTE_RECEPCION_ALMACEN"
                manga.version += 1
        else:
            label.printed_at = None
    is_prelabel_batch = len(locked_labels) > 2 and all(
        label.tipo == "PREPESAJE" for label in locked_labels
    )
    states = {
        label.estado for label in locked_labels
        if label.manga is not None and label.manga.estado != "ANULADA"
    }
    job.station_id = station_id
    job.processed_at = utc_now()
    if is_prelabel_batch:
        active_labels = [
            label for label in locked_labels
            if label.manga is not None and label.manga.estado != "ANULADA"
        ]
        pending = any(_is_actionable_print_label(label) for label in active_labels)
        uncertain = any(
            label.estado == "EMISION_INCIERTA" for label in active_labels
        )
        if not pending and not uncertain:
            # INVALIDADA labels (including an annulled manga's effective
            # state) are terminal for a bulk job. Remaining printed rows may
            # therefore complete the original batch safely.
            job.estado = "PROCESADO"
        elif any(label.estado == "IMPRESA" for label in active_labels):
            job.estado = "PARCIAL"
        else:
            job.estado = "FALLIDO"
    elif states == {"IMPRESA"}:
        job.estado = "PROCESADO"
    elif "IMPRESA" in states:
        job.estado = "PARCIAL"
    else:
        job.estado = "FALLIDO"
    session.commit()
    return {
        "print_job_id": str(job.public_id),
        "estado": job.estado,
        "labels": [
            _serialize_label(label)
            for label in locked_labels
            if _is_actionable_print_label(label)
        ],
    }
