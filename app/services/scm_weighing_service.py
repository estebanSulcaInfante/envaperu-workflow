"""TS-010D core: connected weighing of a simple SCM manga."""

import json
import re
import uuid
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.models.scm_auditoria import ScmOperacion
from app.models.scm_inventory import (
    ScmMovimientoInventario,
    ScmSaldoInventario,
)
from app.models.scm_ot import (
    ScmAnulacionPesajeManga,
    ScmAsignacionPersonalTrabajoOt,
    ScmAsignacionPlanMangaOt,
    ScmEtiquetaManga,
    ScmCorreccionPesajeManga,
    ScmCorreccionAsignacionManga,
    ScmControlPesoManga,
    ScmManga,
    ScmPesajeManga,
    ScmAtribucionProduccionKg,
    ScmReaperturaManga,
    ScmReaperturaControlPesoKg,
    ScmTrabajoImpresionManga,
    ScmTramoMangaTrabajo,
    utc_now,
)
from app.models.scm_warehouse import ScmExistenciaManga
from app.models.scm_inventory_kg import (
    ScmDivisionUnidadKg,
    ScmEtiquetaUnidadKg,
    ScmExistenciaMangaKg,
    ScmMedicionUnidadKg,
    ScmMovimientoInventarioKg,
    ScmReservaUnidadKg,
    ScmRetiroArmadoKgItem,
    ScmSaldoInventarioKg,
    ScmUnidadFisicaKg,
)
from app.models.scm_mesa_inventory import ScmMesaInventarioManga
from app.models.scm_mesa_returns import ScmMesaRetornoUnion
from app.models.scm_articulos import ScmArticulo
from app.services.scm_ot_service import (
    _complete_operation,
    _event,
    _json_hash,
    _latest_manga_segment,
    _label_resources,
    _close_work_assignment,
    _reserve_operation,
    _recompute_parent_state,
    _serialize_label,
    _serialize_manga,
)
from app.services.scm_alert_service import (
    current_alert_rule,
    upsert_operational_alert,
)
from app.services.scm_color_identity import serialize_color_identity
from app.services.scm_postpesaje_identity import build_postpesaje_identity
from app.services.scm_regularized_weighing_projection import get_regularized_final_weighing
from app.services.scm_service_support import (
    ScmServiceError,
    acquire_kg_productive_write_lock,
    expected_version,
    load_actor,
    load_actor_any,
    reject_unknown_fields,
    required_text,
)
from app.services.scm_manga_assignment_projection import (
    effective_assignment,
    effective_assignment_for_segment,
    effective_plan_assignment,
    effective_work,
    effective_work_for_segment,
)


KG_QUANTUM = Decimal("0.001")
UNIT_QUANTUM = Decimal("0.001")


def _active_kg_existence(session, manga_id):
    """Lock and return an active KG receipt for a manga, if one exists."""
    return session.scalar(
        select(ScmExistenciaMangaKg)
        .where(
            ScmExistenciaMangaKg.manga_id == manga_id,
            ScmExistenciaMangaKg.estado_logistico != "REVERSADA",
        )
        .with_for_update()
    )


def _reject_active_kg_receipt(session, manga_id):
    existence = _active_kg_existence(session, manga_id)
    if existence is not None and existence.estado_logistico == "RECIBIDA_ALMACEN":
        raise ScmServiceError(
            "KG_OPERATION_NOT_ENABLED",
            "La manga ya fue recibida en KG; la correccion requiere su ruta compensatoria.",
            status_code=409,
            details={"existencia_id": str(existence.id)},
        )
    return None


def _lock_manga_inventory_authority(session, *, manga_id=None, manga_public_id=None):
    """Acquire article then manga locks, matching KG receipt lock order."""
    probe = session.scalar(
        select(ScmManga).where(
            ScmManga.id == manga_id if manga_id is not None
            else ScmManga.public_id == manga_public_id
        )
    )
    if probe is None:
        return None, None
    article_id = probe.lote_articulo.articulo.id
    article = session.scalar(
        select(ScmArticulo)
        .where(ScmArticulo.id == article_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    manga = session.scalar(
        select(ScmManga)
        .where(ScmManga.id == probe.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if manga is not None and manga.estado in {"DESPACHADA_CLIENTE_MN31", "DESPACHO_MN31_REVERTIDO"}:
        raise ScmServiceError(
            "MN31_MANGA_TERMINAL",
            "La manga ya fue despachada a cliente y no admite pesajes, reapertura ni correcciones.",
            status_code=409,
        )
    return article, manga


def _elapsed_hours(later, earlier):
    """Return a timezone-safe Decimal duration for SQLite and PostgreSQL."""
    if later.tzinfo is None:
        later = later.replace(tzinfo=ZoneInfo("UTC"))
    if earlier.tzinfo is None:
        earlier = earlier.replace(tzinfo=ZoneInfo("UTC"))
    return Decimal(str((later - earlier).total_seconds() / 3600))


def _active_manga_weighing(manga_id):
    """Return the only final that still closes the physical manga."""
    return ScmPesajeManga.query.filter_by(
        manga_id=manga_id,
        estado="VIGENTE",
    ).one_or_none()


def _latest_weight_reference(manga):
    """Return the latest comparable cumulative NET retained for the manga."""
    candidates = []
    for control in manga.controles_peso:
        candidates.append((
            control.created_at or control.pesado_at,
            control.id,
            SimpleNamespace(
                fuente="CONTROL_PESO",
                peso_neto_kg=Decimal(control.peso_neto_kg).quantize(KG_QUANTUM),
                tara_kg=Decimal(control.tara_kg).quantize(KG_QUANTUM),
                tara_fuente=control.tara_fuente,
                pesado_at=control.pesado_at,
            ),
        ))
    for reopening in manga.reaperturas:
        if reopening.peso_base_neto_kg is None:
            continue
        candidates.append((
            reopening.reabierta_at,
            reopening.id,
            SimpleNamespace(
                fuente="CIERRE_REABIERTO",
                peso_neto_kg=Decimal(reopening.peso_base_neto_kg).quantize(
                    KG_QUANTUM
                ),
                tara_kg=Decimal(reopening.pesaje.tara_kg).quantize(KG_QUANTUM),
                tara_fuente=reopening.pesaje.tara_fuente,
                pesado_at=reopening.reabierta_at,
            ),
        ))
    for reopening in getattr(manga, "reaperturas_control_kg", ()) or ():
        control = reopening.control
        if control is None:
            continue
        candidates.append((
            reopening.reabierta_at,
            reopening.id,
            SimpleNamespace(
                fuente="CIERRE_CONTROL_REABIERTO",
                peso_neto_kg=Decimal(reopening.peso_base_neto_kg).quantize(
                    KG_QUANTUM
                ),
                tara_kg=Decimal(control.tara_kg).quantize(KG_QUANTUM),
                tara_fuente=control.tara_fuente,
                pesado_at=reopening.reabierta_at,
            ),
        ))
    if not candidates:
        return None

    def timeline_key(candidate):
        timestamp = candidate[0]
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)
        else:
            timestamp = timestamp.astimezone(timezone.utc)
        return timestamp, candidate[1]

    return max(candidates, key=timeline_key)[2]


def _serialize_weight_reference(reference):
    if reference is None:
        return None
    timestamp = reference.pesado_at
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    else:
        timestamp = timestamp.astimezone(timezone.utc)
    return {
        "fuente": reference.fuente,
        "peso_neto_kg": format(reference.peso_neto_kg, "f"),
        "tara_kg": format(reference.tara_kg, "f"),
        "tara_fuente": reference.tara_fuente,
        "pesado_at": timestamp.isoformat(),
    }


def _exceeds_alert_threshold(session, code, value):
    revision = current_alert_rule(session, code)
    return revision is not None and Decimal(str(value)) > Decimal(revision.umbral)


def _late_annulment_alert(session, *, actor_id, manga, weighing, annulment):
    """Create the configured late correction/annulment alert, if applicable."""
    delay_hours = _elapsed_hours(annulment.anulada_at, weighing.pesada_at)
    if not _exceeds_alert_threshold(
        session, "CORRECCION_PESAJE_TARDIA", delay_hours
    ):
        return None
    return upsert_operational_alert(
        session,
        rule_code="CORRECCION_PESAJE_TARDIA",
        aggregate_type="ANULACION_PESAJE_MANGA",
        aggregate_id=annulment.public_id,
        condition_key=f"anulada:{weighing.public_id}",
        summary=f"Anulacion tardia del pesaje de {manga.codigo}",
        detail={
            "manga": manga.codigo,
            "pesaje_id": str(weighing.public_id),
            "anulacion_id": str(annulment.public_id),
            "motivo": annulment.motivo,
            "evidencia": annulment.evidencia,
            "actor_id": actor_id,
            "trabajo_ot_id": str(manga.trabajo_ot_id) if manga.trabajo_ot_id else None,
            "orden_trabajo_id": (
                str(manga.trabajo.orden_trabajo_id)
                if manga.trabajo is not None and manga.trabajo.orden_trabajo_id
                else None
            ),
            "orden_operacion_id": (
                str(manga.trabajo.orden_operacion_id)
                if manga.trabajo is not None and manga.trabajo.orden_operacion_id
                else None
            ),
            "pesada_at": weighing.pesada_at.isoformat(),
            "anulada_at": annulment.anulada_at.isoformat(),
            "horas_transcurridas": format(
                delay_hours.quantize(Decimal("0.001")), "f"
            ),
        },
        actor_id=actor_id,
    )


def _kg(value, field, *, allow_zero=False):
    try:
        parsed = Decimal(str(value))
        quantized = parsed.quantize(KG_QUANTUM)
    except (InvalidOperation, TypeError, ValueError) as error:
        raise ScmServiceError(
            "INVALID_WEIGHT",
            f"{field} debe expresarse en kg con hasta tres decimales.",
            status_code=422,
            details={"field": field},
        ) from error
    if (
        not parsed.is_finite()
        or parsed != quantized
        or (quantized < 0 if allow_zero else quantized <= 0)
    ):
        raise ScmServiceError(
            "INVALID_WEIGHT",
            f"{field} debe expresarse en kg con hasta tres decimales.",
            status_code=422,
            details={"field": field},
        )
    return quantized


def _units(value, field):
    try:
        parsed = Decimal(str(value))
        quantized = parsed.quantize(UNIT_QUANTUM)
    except (InvalidOperation, TypeError, ValueError) as error:
        raise ScmServiceError(
            "INVALID_QUANTITY",
            f"{field} debe ser una cantidad positiva con hasta tres decimales.",
            status_code=422,
            details={"field": field},
        ) from error
    if not parsed.is_finite() or parsed != quantized or quantized <= 0:
        raise ScmServiceError(
            "INVALID_QUANTITY",
            f"{field} debe ser una cantidad positiva con hasta tres decimales.",
            status_code=422,
            details={"field": field},
        )
    return quantized


def _assert_final_weight_cumulative(session, manga, net):
    if not manga.tramos_trabajo:
        return
    previous_reference = _latest_weight_reference(manga)
    if (
        previous_reference is not None
        and net <= Decimal(previous_reference.peso_neto_kg)
    ):
        raise ScmServiceError(
            "FINAL_WEIGHT_NOT_CUMULATIVE",
            "El pesaje final debe contener el peso acumulado total de la misma manga y superar la última referencia aceptada.",
            status_code=409,
            details={
                "ultimo_control_neto_kg": format(
                    Decimal(previous_reference.peso_neto_kg), "f"
                ),
                "peso_final_neto_kg": format(net, "f"),
            },
        )


def _aware_datetime(value, field="pesada_at"):
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError) as error:
        raise ScmServiceError(
            "INVALID_DATETIME",
            f"{field} debe ser un timestamp ISO-8601.",
            status_code=422,
        ) from error
    if parsed.tzinfo is None:
        raise ScmServiceError(
            "TIMEZONE_REQUIRED",
            f"{field} debe incluir zona horaria.",
            status_code=422,
        )
    return parsed


def _local_label_timestamp(value, timezone_name):
    """Serialize a weighing instant in the plant timezone for a label.

    Station captures are sent as UTC.  SQLite drops the offset when it binds a
    timezone-aware ``DateTime`` column, so a naive value read back from SQLite
    is the stored UTC wall clock and must be made aware as UTC before the
    timezone snapshot is applied.  PostgreSQL retains the aware value and is
    normalized through the same conversion.
    """
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(ZoneInfo(timezone_name or "UTC")).isoformat()


def _correction_label_timestamp(manga, current_projection, proposed):
    """Keep the latest effective timestamp for a replacement label.

    The current label is the durable local-time snapshot.  Prefer it when a
    correction only changes weight so SQLite cannot reinterpret the original
    stored wall clock; old labels without this field retain the projection
    fallback for backward compatibility.
    """
    if "pesada_at" in proposed:
        return _aware_datetime(proposed["pesada_at"])
    label = _current_label(manga, "POSTPESAJE")
    payload = getattr(label, "payload_json", None) if label is not None else None
    if isinstance(payload, dict) and payload.get("pesada_at"):
        return payload["pesada_at"]
    return current_projection["pesada_at"]


def _current_label(manga, label_type):
    return next(
        (
            label
            for label in reversed(manga.etiquetas)
            if label.tipo == label_type and label.estado != "INVALIDADA"
        ),
        None,
    )


def current_postpesaje_source(session, manga):
    """Return current POSTPESAJE plus the real VIGENTE weighing, if both exist."""
    if manga is None or manga.estado == "ANULADA":
        return None
    post_labels = [label for label in (getattr(manga, "etiquetas", ()) or ()) if label.tipo == "POSTPESAJE"]
    label = max(post_labels, key=lambda item: (item.version, item.id), default=None)
    if label is None or label.estado != "IMPRESA" or label.printed_at is None:
        return None
    weighing = session.scalar(
        select(ScmPesajeManga)
        .where(ScmPesajeManga.manga_id == manga.id, ScmPesajeManga.estado == "VIGENTE")
        .order_by(ScmPesajeManga.id.desc())
        .limit(1)
    )
    if label is None or weighing is None:
        return None
    if session.scalar(select(ScmAnulacionPesajeManga.id).where(ScmAnulacionPesajeManga.pesaje_id == weighing.id)) is not None:
        return None
    return {
        "label": _serialize_label(label),
        "pesaje": {"public_id": str(weighing.public_id), "estado": weighing.estado},
    }


def _order_ot_identity(manga):
    if manga.trabajo is not None:
        work = manga.trabajo
        return {
            "of_ot": (
                f"{work.orden_operacion.codigo} - {manga.ot.codigo_ot}"
            ),
            "ot_id": str(manga.ot.public_id),
            "trabajo_color_id": str(work.id),
            "trabajo_color_codigo": work.codigo,
            "corrida_fabricacion_id": str(
                work.trabajo_color.corrida_fabricacion_id
            ),
        }
    if manga.ot.orden_operacion_id is not None:
        return {
            (
                "oa_ot"
                if manga.ot.tipo_ot == "ENSAMBLE"
                else "of_ot"
            ): (
                f"{manga.ot.orden_operacion.codigo} - "
                f"{manga.ot.codigo_ot}"
            )
        }
    return {"op_ot": f"{manga.ot.orden_id} - {manga.ot.codigo_ot}"}


def _piece_color_label(manga):
    if manga.pieza_color_sku_snapshot:
        return (
            f"{manga.articulo_nombre_snapshot} "
            f"({manga.pieza_color_sku_snapshot})"
        )
    return manga.articulo_nombre_snapshot


def _article_image_path(article):
    """Return a catalog route only when the canonical article has an image."""
    if article.clase == "PIEZA_COLOR" and article.pieza_color is not None:
        piece_color = article.pieza_color.pieza_color
        if piece_color is not None and (
            piece_color.imagen_storage_key or piece_color.imagen_data
        ):
            return f"/api/piezas-color/{piece_color.sku}/imagen"
    if article.clase == "PRODUCTO_TERMINADO" and article.producto is not None:
        product = article.producto.producto_terminado
        if product is not None and (
            product.imagen_storage_key or product.imagen_data
        ):
            return f"/api/productos/{product.cod_sku_pt}/imagen"
    return None


def _weighing_color_identity(manga, current_work):
    """Project the catalog color without inventing a visual reference."""
    color_work = (
        current_work.trabajo_color
        if current_work is not None else None
    )
    catalog_color = (
        color_work.corrida.color_produccion
        if color_work is not None and color_work.corrida is not None
        else None
    )
    identity = serialize_color_identity(
        catalog_color,
        color_id=(color_work.color_id_snapshot if color_work else None),
        name_snapshot=(
            color_work.color_nombre_snapshot
            if color_work is not None else manga.color_snapshot
        ),
    )
    if identity is None:
        return None

    base_name = (identity.get("base") or {}).get("nombre")
    family_name = (identity.get("familia") or {}).get("nombre")
    if (
        base_name
        and family_name
        and base_name.strip().casefold() == family_name.strip().casefold()
    ):
        # Transparente/Transparente is one human identity, not two labels.
        identity = {**identity, "nombre": base_name.strip()}
    return identity


def _weighing_block_reason(*, manga_state, label_type, label_state,
                           has_weighing, work_state, segment_state,
                           is_assembly, action):
    """Explain a denied capability; never grants permission or changes state."""
    responsible = "CENTRAL"
    if manga_state == "ANULADA":
        code, message, recovery = (
            "MANGA_ANULADA", "Manga anulada",
            "No utilice esta manga. Solicite a Central revisar su identificación.",
        )
    elif has_weighing or manga_state in {
        "PESADA", "ETIQUETADA", "PENDIENTE_RECEPCION_ALMACEN", "RECIBIDA",
    }:
        code, message, recovery = (
            "MANGA_CERRADA", "Manga cerrada",
            "Escanee otra manga. Si el cierre fue incorrecto, solicite revisión en Central.",
        )
    elif label_type != "PREPESAJE":
        code, message, recovery = (
            "PREETIQUETA_REQUERIDA", "Este QR no es una preetiqueta",
            "Escanee el QR de PREPESAJE de la manga.",
        )
        responsible = "ESTACION"
    elif label_state != "IMPRESA":
        code, message, recovery = (
            "ETIQUETA_NO_IMPRESA", "Preetiqueta sin impresión confirmada",
            "Revise la impresión de la preetiqueta y vuelva a escanear. Si persiste, avise a Central.",
        )
        responsible = "ESTACION"
    elif manga_state == "CONTINUIDAD_PENDIENTE":
        code, message, recovery = (
            "CONTINUIDAD_PENDIENTE", "Continuidad pendiente de vinculación",
            "Solicite a Central revisar el vínculo al Trabajo que continuará la manga. Conserve el mismo QR.",
        )
    elif segment_state == "PROGRAMADO":
        code, message, recovery = (
            "CONTINUIDAD_NO_INICIADA", "Continuidad aún no iniciada",
            "Solicite a Central iniciar el Trabajo vinculado y vuelva a escanear el mismo QR.",
        )
    elif work_state in {"PLANIFICADO", "PROGRAMADO"}:
        code, message, recovery = (
            "TRABAJO_NO_INICIADO", "Trabajo de la OT sin iniciar",
            "Solicite a Central iniciar el Trabajo de la OT y vuelva a escanear.",
        )
    elif work_state and work_state not in {"EN_EJECUCION", "PAUSADO"}:
        code, message, recovery = (
            "TRABAJO_NO_HABILITADO", "Trabajo de la OT no habilitado para pesar",
            "Solicite a Central revisar el estado del Trabajo antes de volver a escanear.",
        )
    elif is_assembly and action == "registrar_avance_kg":
        code, message, recovery = (
            "CONTROL_ARMADO_NO_DISPONIBLE", "Control de avance no disponible para Armado",
            "Use el pesaje final cuando la manga esté cerrada por Armado.",
        )
    elif is_assembly and manga_state != "CERRADA_ARMADO_PENDIENTE_PESAJE":
        code, message, recovery = (
            "ARMADO_PENDIENTE_CIERRE", "Manga de Armado pendiente de cierre",
            "Solicite revisar el cierre en Armado desde Central y vuelva a escanear.",
        )
    else:
        code, message, recovery = (
            "MANGA_NO_HABILITADA", "Manga no habilitada para pesar",
            "Solicite a Central revisar el estado de la manga y su Trabajo. No genere otra manga para resolver el bloqueo.",
        )
    return {"codigo": code, "mensaje": message, "recuperacion": recovery,
            "responsable": responsible}


def _resolve_payload(label):
    manga = label.manga
    article = manga.lote_articulo.articulo
    weighing = _active_manga_weighing(manga.id)
    is_assembly = manga.ot.tipo_ot == "ENSAMBLE"
    expected_state = (
        "CERRADA_ARMADO_PENDIENTE_PESAJE"
        if is_assembly else "PREETIQUETADA"
    )
    quantity = (
        manga.cantidad_confirmada_un
        if is_assembly else manga.cantidad_asignada_un
    )
    current_segment = _latest_manga_segment(manga)
    current_work = effective_work(manga)
    current_ot = current_work.orden_trabajo if current_work else manga.ot
    personal = effective_assignment(manga)
    worker = personal.trabajador if personal is not None else manga.maquinista_previsto
    work_ready = (
        current_work is None
        or current_work.estado in {"EN_EJECUCION", "PAUSADO"}
    )
    continuity_final_ready = (
        not is_assembly
        and manga.estado == "EN_LLENADO"
        and current_segment is not None
        and current_segment.estado == "ACTIVO"
        and work_ready
    )
    initial_final_ready = manga.estado == expected_state and work_ready
    usable_prelabel = label.tipo == "PREPESAJE" and label.estado == "IMPRESA"
    can_finalize = (
        usable_prelabel
        and weighing is None
        and (initial_final_ready or continuity_final_ready)
    )
    can_cut_shift = (
        not is_assembly
        and usable_prelabel
        and weighing is None
        and work_ready
        and (
            (manga.estado == "PREETIQUETADA" and current_segment is None)
            or (
                manga.estado == "EN_LLENADO"
                and current_segment is not None
                and current_segment.estado == "ACTIVO"
            )
        )
    )
    latest_control = (
        manga.controles_peso[-1] if manga.controles_peso else None
    )
    latest_weight_reference = _latest_weight_reference(manga)
    latest_shift_control = next(
        (
            control
            for control in reversed(manga.controles_peso)
            if control.tipo == "CORTE_TURNO"
        ),
        None,
    )
    accumulated = (
        Decimal(latest_shift_control.conteo_acumulado_un)
        if latest_shift_control is not None else Decimal("0")
    )
    assigned = Decimal(manga.cantidad_asignada_un)
    color_identity = _weighing_color_identity(manga, current_work)
    color_name = (
        color_identity["nombre"]
        if color_identity is not None else manga.color_snapshot
    )
    fabricated_theoretical_kg = _fabricated_theoretical_kg(manga)
    blockers = {
        action: None if allowed else _weighing_block_reason(
            manga_state=manga.estado, label_type=label.tipo,
            label_state=label.estado, has_weighing=weighing is not None,
            work_state=current_work.estado if current_work else None,
            segment_state=current_segment.estado if current_segment else None,
            is_assembly=is_assembly, action=action,
        )
        for action, allowed in (
            ("completar_final", can_finalize),
            ("registrar_avance_kg", can_cut_shift),
        )
    }
    return {
        "label": _serialize_label(label),
        "manga": {
            "public_id": str(manga.public_id),
            "codigo": manga.codigo,
            "estado": manga.estado,
            "tipo": manga.tipo,
            "cantidad_asignada_un": format(
                Decimal(manga.cantidad_asignada_un).normalize(), "f"
            ),
            "cantidad_confirmada_un": (
                format(Decimal(quantity).normalize(), "f")
                if quantity is not None else None
            ),
            "cantidad_fuente": (
                "RESPONSABLE_ARMADO"
                if is_assembly else "PLAN_CONFIRMADO_POR_PESAJE"
            ),
            "cantidad_editable": False,
            "tipo_manga": manga.tipo_contenedor_nombre_snapshot,
            "tara_nominal_kg": format(
                (Decimal(manga.tara_nominal_g_snapshot) / 1000).quantize(
                    KG_QUANTUM
                ),
                "f",
            ),
            "peso_bruto_max_kg": format(
                Decimal(manga.peso_bruto_max_kg_snapshot), "f"
            ),
            "peso_fabricado_teorico_kg": (
                format(fabricated_theoretical_kg, "f")
                if fabricated_theoretical_kg is not None else None
            ),
            "fecha_operativa": current_ot.fecha.isoformat(),
            "maquinista": worker.nombre_completo if worker else None,
            "ot": {
                "id": str(current_ot.public_id),
                "codigo": current_ot.codigo_ot,
                "estado": current_ot.estado,
                "maquina": (
                    current_ot.maquina_nombre_snapshot
                    or (current_ot.maquina.nombre if current_ot.maquina else None)
                ),
                "turno": current_ot.turno,
            },
            "ot_origen": {
                "id": str(manga.ot.public_id),
                "codigo": manga.ot.codigo_ot,
                "fecha_operativa": manga.ot.fecha.isoformat(),
                "turno": manga.ot.turno,
            },
            "trabajo_color": (
                {
                    "id": str(current_work.id),
                    "codigo": current_work.codigo,
                    "estado": current_work.estado,
                    "orden_fabricacion": current_work.orden_operacion.codigo,
                    "corrida": current_work.trabajo_color.corrida.codigo,
                    "color": color_name,
                    "color_hex": (
                        color_identity["hex"] if color_identity else None
                    ),
                    "color_identidad": color_identity,
                }
                if current_work is not None else None
            ),
            "asignacion_vigente": (
                {
                    "id": str(personal.id),
                    "estado": personal.estado,
                    "maquinista_id": personal.trabajador_id,
                    "maquinista": (
                        personal.trabajador.nombre_completo
                        if personal.trabajador else None
                    ),
                }
                if personal is not None else None
            ),
            "asignacion_personal_trabajo_id": (
                str(personal.id) if personal else None
            ),
            "articulo_clase": article.clase,
            "articulo_codigo": article.codigo,
            "imagen_path": _article_image_path(article),
            "pieza_color": _piece_color_label(manga),
            "color": color_name,
            "color_hex": color_identity["hex"] if color_identity else None,
            "color_identidad": color_identity,
            **_order_ot_identity(manga),
        },
        "weighing": weighing.to_dict() if weighing else None,
        "continuidad": {
            "estado": (
                "PENDIENTE_VINCULO"
                if manga.estado == "CONTINUIDAD_PENDIENTE"
                else (
                    current_segment.estado if current_segment else "SIN_CORTE"
                )
            ),
            "tramo_actual": (
                current_segment.to_dict() if current_segment else None
            ),
            "ultimo_control": (
                latest_control.to_dict() if latest_control else None
            ),
            "ultima_referencia_peso": _serialize_weight_reference(
                latest_weight_reference
            ),
            "conteo_acumulado_un": format(accumulated.normalize(), "f"),
            "cantidad_pendiente_un": format(
                max(assigned - accumulated, Decimal("0")).normalize(), "f"
            ),
            "qr_preservado": bool(current_segment),
        },
        "acciones": {
            "registrar_corte_turno": can_cut_shift,
            "registrar_avance_kg": can_cut_shift,
            "completar_final": can_finalize,
        },
        "can_weigh": can_finalize,
        "can_register_shift_cut": can_cut_shift,
        "can_register_weight_control": can_cut_shift,
        "bloqueos_pesaje": blockers,
    }


def resolve_manga_label(session, *, label_id):
    label = session.scalar(
        select(ScmEtiquetaManga).where(
            ScmEtiquetaManga.public_id == label_id
        )
    )
    if label is None:
        raise ScmServiceError(
            "LABEL_NOT_FOUND", "La etiqueta no existe.", status_code=404
        )
    if label.manga is not None and label.manga.estado == "ANULADA":
        raise ScmServiceError(
            "MANGA_ANULADA",
            "La manga fue anulada y no puede utilizarse.",
            status_code=409,
            details={
                "manga_id": str(label.manga.public_id),
                "manga_codigo": label.manga.codigo,
            },
        )
    if label.estado == "INVALIDADA":
        current = _current_label(label.manga, label.tipo)
        raise ScmServiceError(
            "LABEL_INVALIDATED",
            "La etiqueta fue invalidada y no puede utilizarse.",
            status_code=409,
            details={
                "current_label_id": str(current.public_id) if current else None
            },
        )
    return _resolve_payload(label)


def resolve_manga_label_by_code(session, *, code):
    """A Code128 identifies the sleeve. Versioned QR scans keep their own UUID."""
    if len(code) <= 80 and re.fullmatch(r"[A-Z0-9]+-OT[0-9]+-M[0-9]+", code):
        manga = session.scalar(select(ScmManga).where(ScmManga.codigo == code))
        if manga is not None:
            label = _current_label(manga, "PREPESAJE")
            if label is not None:
                return resolve_manga_label(session, label_id=label.public_id)
    raise ScmServiceError(
        "LABEL_NOT_FOUND", "No se encontró una preetiqueta vigente para esa manga.", status_code=404
    )


def _historical_manga_web_ficha(session, code):
    from app.services.scm_historical_manga_service import get_historical_manga_by_code

    row = get_historical_manga_by_code(session, code)
    if row is None:
        return None
    status = row["estado_logistico"]
    return {
        "entrada": {"tipo": "MANGA_CODE", "label_id": None, "codigo": row["codigo"]},
        "manga": {
            "id": row["id"], "codigo": row["codigo"], "tipo": "HISTORICA", "estado": status,
            "version": 1, "articulo_codigo": row["articulo_codigo"], "articulo_nombre": row["articulo_nombre"],
            "pieza_color_sku": None, "color": None, "tipo_manga": None, "cantidad_asignada_un": None,
        },
        "etiqueta": {"id": None, "estado": None, "sustituida": False},
        "pesaje": {
            "estado": "VALIDADA_DOCUMENTAL", "final_vigente": False, "final_documental_vigente": True,
            "origen": "PESAJE_HISTORICO_DOCUMENTAL",
            "peso_neto_kg": row["peso_neto_kg"], "ultimo_control_neto_kg": None,
        },
        "inventario_kg": {"estado_logistico": None, "unidad_estado_logistico": None,
                          "estado_calidad": None, "unidad_id": None},
        "estado_produccion": {"cerrada": True, "estado_manga": status, "dominio": "SCM_MANGA_HISTORICA"},
        "acciones": {},
        "regularizacion_historica": {**row, "estado_entrega": "ENTREGA_ARMADO_DOCUMENTADA"},
    }


def _mesa_catalog_identity(article, *, piece_sku=None, color=None):
    """Project catalog color only when it is attached to the scanned article."""
    variant = getattr(article, "pieza_color", None) if article is not None else None
    piece_color = getattr(variant, "pieza_color", None) if variant is not None else None
    color_rel = getattr(piece_color, "color_produccion_rel", None) if piece_color is not None else None
    resolved_sku = piece_sku or getattr(variant, "pieza_color_sku", None)
    resolved_color = color or getattr(color_rel, "nombre", None)
    identity = None
    if resolved_color:
        identity = {
            "id": getattr(color_rel, "id", None),
            "nombre": resolved_color,
            "hex": getattr(color_rel, "hex_referencia", None),
            "base": None,
            "familia": None,
        }
    return resolved_sku, resolved_color, identity


def _resolve_mesa_web_ficha(session, *, actor, raw):
    """Resolve Mesa identities for the read-only Manga Ficha contract.

    ``INV-MESA-*`` and ``UNION-*`` are operational aliases of one canonical
    KG unit.  The resolver never creates a shadow, derives production data or
    exposes commands; it only projects the latest identity/custody facts.
    """
    source_row = None
    source_kind = None
    label_id = None
    scanned_label = None
    if raw.startswith("{"):
        try:
            payload = json.loads(raw)
            label_id = uuid.UUID(str(payload.get("label_id"))) if isinstance(payload, dict) and payload.get("label_id") else None
        except (TypeError, ValueError, json.JSONDecodeError, AttributeError):
            return None
        if label_id is None:
            return None
        scanned_label = session.scalar(select(ScmEtiquetaUnidadKg).where(ScmEtiquetaUnidadKg.public_id == label_id))
        if scanned_label is None:
            return None
        # Custody's parser enforces current-version and printable-state rules.
        from app.services.scm_kg_custody_service import _unit_by_code as custody_resolver
        unit = custody_resolver(session, raw, actor=actor)
        if unit is None:
            return None
        # A logistical KG QR from Production is not a Mesa ficha.  Only a
        # unit already represented by a Mesa shadow or return union may enter
        # this projection; the regular manga QR path handles production.
        source_row = session.scalar(
            select(ScmMesaRetornoUnion)
            .where(ScmMesaRetornoUnion.unidad_fisica_id == unit.id)
            .order_by(ScmMesaRetornoUnion.ciclo.desc(), ScmMesaRetornoUnion.created_at.desc())
        )
        if source_row is None:
            source_row = session.scalar(
                select(ScmMesaInventarioManga)
                .where(ScmMesaInventarioManga.unidad_fisica_id == unit.id)
                .order_by(ScmMesaInventarioManga.updated_at.desc(), ScmMesaInventarioManga.created_at.desc())
            )
        if source_row is None:
            return None
        source_kind = "MESA"
    else:
        source_row = session.scalar(select(ScmMesaInventarioManga).where(ScmMesaInventarioManga.codigo == raw))
        if source_row is not None:
            unit = session.get(ScmUnidadFisicaKg, source_row.unidad_fisica_id)
            source_kind = "MESA"
        else:
            source_row = session.scalar(
                select(ScmMesaRetornoUnion)
                .where(ScmMesaRetornoUnion.codigo == raw)
                .order_by(ScmMesaRetornoUnion.ciclo.desc(), ScmMesaRetornoUnion.created_at.desc())
            )
            if source_row is not None:
                unit = session.get(ScmUnidadFisicaKg, source_row.unidad_fisica_id)
                source_kind = "MESA"
            else:
                return None
    if unit is None:
        raise ScmServiceError("KG_IDENTITY_MISSING", "La identidad KG no tiene unidad física vigente.", status_code=409)
    # The visible number identifies the physical unit for consultation, even
    # when the sticker is void. The QR branch above validates its issuance.
    from app.services.scm_kg_custody_service import _scope_unit
    _scope_unit(session, actor, unit)

    # A production-linked receipt wins over any historical Mesa shadow.  This
    # keeps production OF/OT/M and its QR on the production Ficha contract.
    production_receipt = session.scalar(
        select(ScmExistenciaMangaKg.id)
        .where(
            ScmExistenciaMangaKg.unidad_fisica_kg_id == unit.id,
            ScmExistenciaMangaKg.manga_id.is_not(None),
            ScmExistenciaMangaKg.estado_logistico != "REVERSADA",
        )
        .limit(1)
    )
    if production_receipt is not None:
        return None

    current_receipt = None
    if unit.recepcion_vigente_id is not None:
        current_receipt = session.scalar(
            select(ScmExistenciaMangaKg).where(
                ScmExistenciaMangaKg.id == unit.recepcion_vigente_id,
                ScmExistenciaMangaKg.estado_logistico != "REVERSADA",
            )
        )
    current_label = session.scalar(
        select(ScmEtiquetaUnidadKg)
        .where(ScmEtiquetaUnidadKg.unidad_id == unit.id)
        .order_by(ScmEtiquetaUnidadKg.version.desc(), ScmEtiquetaUnidadKg.id.desc())
    )

    # The unit is the canonical source.  Mesa shadows/unions may retain the
    # historical weight, but a consumed/reversed identity must project NULL.
    net = None
    if unit.estado == "ACTIVA" and unit.estado_logistico != "REVERSADA":
        net = (
            current_receipt.cantidad_fisica_kg
            if current_receipt is not None
            else unit.kg_verificados
        )
        if net is None and unit.estado_logistico == "RETIRADA_ARMADO":
            net = unit.kg_entregado
            if net is not None:
                source_kind = "RETIRO_A_ARMADO"
    logistics_state = unit.estado_logistico
    quality_state = unit.estado_calidad
    active_kg = current_receipt
    net = format(Decimal(net).quantize(KG_QUANTUM), "f") if net is not None else None
    article = unit.articulo
    piece_sku, color_name, color_identity = _mesa_catalog_identity(
        article
    )
    # All Mesa aliases and the current KG QR expose one canonical code.
    code = unit.codigo
    state = unit.estado_logistico
    return {
        "entrada": {
            "tipo": "QR_KG" if label_id is not None else "MESA_CODE",
            "label_id": str(label_id) if label_id is not None else None,
            "codigo": code,
        },
        "manga": {
            "id": str(unit.public_id), "codigo": code, "tipo": "KG",
            "estado": state, "version": unit.version,
            "articulo_codigo": article.codigo if article is not None else None,
            "articulo_nombre": article.nombre if article is not None else None,
            "pieza_color_sku": piece_sku, "color": color_name,
            "color_identidad": color_identity, "tipo_manga": None,
            "cantidad_asignada_un": None,
        },
        "etiqueta": {
            "id": str(current_label.public_id) if current_label is not None else None,
            "estado": current_label.estado if current_label is not None else None,
            "sustituida": False,
        },
        "pesaje": {
            "estado": state, "final_vigente": False, "origen": source_kind,
            "peso_neto_kg": net, "ultimo_control_neto_kg": None,
        },
        "inventario_kg": {
            "estado_logistico": active_kg.estado_logistico if active_kg is not None else unit.estado_logistico,
            "estado_calidad": quality_state,
            "unidad_estado_logistico": logistics_state, "unidad_id": str(unit.public_id),
        },
        "estado_produccion": {
            "cerrada": False, "estado_manga": state, "dominio": "SCM_MESA_KG",
        },
        # Mesa identities are read-only here.  Retiro, retorno, reapertura and
        # production weighing stay on their own capability-gated endpoints.
        "acciones": {},
    }


def resolve_manga_web_ficha(session, *, actor_id, entrada):
    """Resolve a manga web ficha without creating an operational intention.

    Physical prelabels contain either the compact ``{"v": 1, "label_id":
    "..."}`` envelope or the older JSON payload with the same ``label_id``.
    The manual fallback is the canonical unique manga code (for example
    ``OF000001-OT002-M001``). This adapter is strictly read-only.
    """
    # La ficha es una consulta operativa compacta.  No debe obligar al PDA a
    # tener acceso a la historia privada de pesajes: cualquiera de las
    # capacidades de lectura SCM autorizadas habilita la misma proyección.
    actor = load_actor_any(
        session,
        actor_id,
        capabilities=(
            "MANGA_PESAJE_VER",
            "INVENTARIO_VER",
            "INVENTARIO_CONTEO_C66",
        ),
    )
    raw = str(entrada or "").strip()
    if not raw or len(raw) > 512:
        raise ScmServiceError(
            "MANGA_IDENTIFIER_INVALID",
            "entrada debe contener el QR JSON o código de manga.",
            status_code=422,
        )

    mesa_ficha = _resolve_mesa_web_ficha(session, actor=actor, raw=raw)
    if mesa_ficha is not None:
        return mesa_ficha

    source = None
    label_id = None
    manga = None
    if raw.startswith("{"):
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError, json.JSONDecodeError) as error:
            raise ScmServiceError(
                "MANGA_IDENTIFIER_INVALID",
                "El QR no contiene un JSON válido.",
                status_code=422,
            ) from error
        if not isinstance(payload, dict) or not payload.get("label_id"):
            raise ScmServiceError(
                "MANGA_IDENTIFIER_INVALID",
                "El QR JSON requiere label_id.",
                status_code=422,
            )
        if payload.get("v") not in (None, 1, "1"):
            raise ScmServiceError(
                "MANGA_IDENTIFIER_VERSION_UNSUPPORTED",
                "La versión del QR no está soportada.",
                status_code=422,
            )
        try:
            label_id = uuid.UUID(str(payload["label_id"]))
        except (TypeError, ValueError, AttributeError) as error:
            raise ScmServiceError(
                "MANGA_IDENTIFIER_INVALID",
                "label_id debe ser un UUID válido.",
                status_code=422,
            ) from error
        source = "QR_JSON"
    else:
        try:
            label_id = uuid.UUID(raw)
            source = "LABEL_UUID"
        except (TypeError, ValueError, AttributeError):
            source = "MANGA_CODE"
            manga = session.scalar(
                select(ScmManga).where(ScmManga.codigo == raw.upper())
            )
            if manga is None:
                historical = _historical_manga_web_ficha(session, raw)
                if historical is not None:
                    return historical
                raise ScmServiceError(
                    "MANGA_NOT_FOUND",
                    "No existe una manga con ese código.",
                    status_code=404,
                )

    if label_id is not None:
        label = session.scalar(
            select(ScmEtiquetaManga).where(
                ScmEtiquetaManga.public_id == label_id
            )
        )
        if label is None:
            raise ScmServiceError(
                "LABEL_NOT_FOUND", "La etiqueta no existe.", status_code=404
            )
        manga = label.manga
        if manga is None:
            raise ScmServiceError(
                "MANGA_NOT_FOUND", "La manga no existe.", status_code=404
            )
        if manga.estado == "ANULADA":
            raise ScmServiceError(
                "MANGA_ANULADA", "La manga fue anulada y no puede utilizarse.",
                status_code=409,
            )
        if label.estado == "INVALIDADA":
            current = _current_label(manga, label.tipo)
            raise ScmServiceError(
                "LABEL_INVALIDATED",
                "La etiqueta fue invalidada y no puede utilizarse.",
                status_code=409,
                details={
                    "current_label_id": (
                        str(current.public_id) if current else None
                    )
                },
            )

    active_kg = session.scalar(
        select(ScmExistenciaMangaKg)
        .where(
            ScmExistenciaMangaKg.manga_id == manga.id,
            ScmExistenciaMangaKg.estado_logistico != "REVERSADA",
        )
        .order_by(ScmExistenciaMangaKg.recibida_at.desc())
    )
    kg_unit = (
        session.get(ScmUnidadFisicaKg, active_kg.unidad_fisica_kg_id)
        if active_kg is not None and active_kg.unidad_fisica_kg_id is not None
        else None
    )
    current_prelabel = next(
        (
            item for item in reversed(manga.etiquetas)
            if item.tipo == "PREPESAJE" and item.estado != "INVALIDADA"
        ),
        None,
    )
    active_weighing = session.scalar(
        select(ScmPesajeManga)
        .where(
            ScmPesajeManga.manga_id == manga.id,
            ScmPesajeManga.estado == "VIGENTE",
        )
        .order_by(ScmPesajeManga.id.desc())
    )
    latest_weighing = active_weighing or session.scalar(
        select(ScmPesajeManga)
        .where(ScmPesajeManga.manga_id == manga.id)
        .order_by(ScmPesajeManga.id.desc())
    )
    current_projection = (
        _effective_projection(active_weighing)
        if active_weighing is not None else None
    )
    latest_control = session.scalar(
        select(ScmControlPesoManga)
        .where(ScmControlPesoManga.manga_id == manga.id)
        .order_by(
            ScmControlPesoManga.created_at.desc(),
            ScmControlPesoManga.id.desc(),
        )
    )
    segments = session.scalars(
        select(ScmTramoMangaTrabajo)
        .where(ScmTramoMangaTrabajo.manga_id == manga.id)
        .order_by(ScmTramoMangaTrabajo.secuencia)
    ).all()
    latest_segment = segments[-1] if segments else None
    active_segment_control = None
    if latest_segment is not None:
        active_segment_control = session.scalar(
            select(ScmControlPesoManga)
            .where(
                ScmControlPesoManga.manga_id == manga.id,
                ScmControlPesoManga.tramo_id == latest_segment.id,
                ScmControlPesoManga.unidad_evidencia == "KG",
            )
            .order_by(
                ScmControlPesoManga.created_at.desc(),
                ScmControlPesoManga.id.desc(),
            )
        )
        if active_segment_control is not None:
            latest_control = active_segment_control
    latest_control_reopen = session.scalar(
        select(ScmReaperturaControlPesoKg)
        .where(ScmReaperturaControlPesoKg.manga_id == manga.id)
        .order_by(
            ScmReaperturaControlPesoKg.reabierta_at.desc(),
            ScmReaperturaControlPesoKg.id.desc(),
        )
    )
    latest_regular_reopen = session.scalar(
        select(ScmReaperturaManga)
        .where(ScmReaperturaManga.manga_id == manga.id)
        .order_by(
            ScmReaperturaManga.reabierta_at.desc(),
            ScmReaperturaManga.id.desc(),
        )
    )

    def _reference_time(value):
        if value is None:
            return datetime.min.replace(tzinfo=timezone.utc)
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    reference_net = None
    reference_origin = None
    if active_weighing is not None and current_projection is not None:
        reference_net = current_projection.get("peso_fisico_neto_kg")
        reference_origin = (
            "CORRECCION_AUTORIZADA"
            if reference_net != format(active_weighing.peso_fisico_neto_kg, "f")
            else "PESAJE_FINAL"
        )
    elif latest_control_reopen is not None and (
        latest_control is None
        or _reference_time(latest_control_reopen.reabierta_at)
        >= _reference_time(latest_control.created_at or latest_control.pesado_at)
    ):
        reference_net = format(latest_control_reopen.peso_base_neto_kg, "f")
        reference_origin = "CONTROL_REABIERTO"
    elif latest_regular_reopen is not None and (
        latest_regular_reopen.tipo_reapertura == "CONTINUAR_LLENADO"
        and (
            latest_control is None
            or _reference_time(latest_regular_reopen.reabierta_at)
            >= _reference_time(latest_control.created_at or latest_control.pesado_at)
        )
    ):
        reference_net = format(latest_regular_reopen.peso_base_neto_kg, "f")
        reference_origin = "REAPERTURA_CONTINUAR_LLENADO"
    elif latest_control is not None:
        reference_net = format(latest_control.peso_neto_kg, "f")
        if (
            latest_segment is not None
            and latest_segment.calidad_evidencia_kg
            == "MEDIDA_DIRECTA_CIERRE_CONTROL"
        ):
            reference_origin = "CONTROL_CIERRE"
        else:
            reference_origin = "CONTROL_PESO"
    regular_reopen_reason = None
    control_reopen_reason = None
    close_from_control_reason = None
    is_kg = (
        manga.lote_articulo is not None
        and manga.lote_articulo.articulo is not None
        and manga.lote_articulo.articulo.unidad_inventario == "KG"
    )
    if not actor.tiene_capacidad("MANGA_REABRIR"):
        regular_reopen_reason = control_reopen_reason = "CAPABILITY_REQUIRED"
    elif manga.ot.tipo_ot != "FABRICACION" or manga.tipo != "NORMAL":
        regular_reopen_reason = control_reopen_reason = "MANGA_REOPEN_NOT_AVAILABLE"
    elif active_weighing is not None:
        if manga.estado not in {
            "PESADA", "ETIQUETADA_FINAL", "PENDIENTE_RECEPCION_ALMACEN"
        }:
            regular_reopen_reason = "MANGA_REOPEN_NOT_AVAILABLE"
        elif active_kg is not None and (
            active_kg.estado_logistico != "DISPONIBLE_PRODUCCION"
            or Decimal(active_kg.cantidad_reservada_kg or 0) != 0
            or kg_unit is None
            or kg_unit.estado != "ACTIVA"
            or kg_unit.estado_logistico != "DISPONIBLE_PRODUCCION"
            or kg_unit.saldo_id is None
            or kg_unit.ubicacion_id is None
        ):
            regular_reopen_reason = "KG_REOPEN_DOWNSTREAM_REQUIRED"
        elif not is_kg and session.scalar(
            select(ScmExistenciaManga)
            .where(
                ScmExistenciaManga.manga_id == manga.id,
                ScmExistenciaManga.estado_logistico != "REVERSADA",
            )
        ) is not None:
            regular_reopen_reason = "RECEIPT_REVERSAL_REQUIRED"
        if is_kg and regular_reopen_reason is None and active_kg is not None and kg_unit is not None:
            if session.scalar(select(ScmReservaUnidadKg.id).where(
                ScmReservaUnidadKg.unidad_id == kg_unit.id,
                ScmReservaUnidadKg.estado == "ACTIVA",
            )) is not None or session.scalar(select(ScmRetiroArmadoKgItem.id).where(
                ScmRetiroArmadoKgItem.unidad_id == kg_unit.id,
            )) is not None or session.scalar(select(ScmMedicionUnidadKg.id).where(
                ScmMedicionUnidadKg.unidad_id == kg_unit.id,
            )) is not None or session.scalar(select(ScmDivisionUnidadKg.id).where(
                ScmDivisionUnidadKg.padre_id == kg_unit.id,
            )) is not None:
                regular_reopen_reason = "KG_REOPEN_DOWNSTREAM_REQUIRED"
        control_reopen_reason = regular_reopen_reason
    else:
        regular_reopen_reason = "WEIGHING_NOT_ACTIVE"
        is_control_closure = (
            is_kg
            and manga.estado == "PENDIENTE_RECEPCION_ALMACEN"
            and latest_segment is not None
            and latest_segment.estado == "CERRADO"
            and latest_segment.calidad_evidencia_kg == "MEDIDA_DIRECTA_CIERRE_CONTROL"
        )
        if is_control_closure:
            if (
                active_kg is None
                or kg_unit is None
                or active_kg.estado_logistico != "DISPONIBLE_PRODUCCION"
                or Decimal(active_kg.cantidad_reservada_kg or 0) != 0
                or kg_unit.estado != "ACTIVA"
                or kg_unit.estado_logistico != "DISPONIBLE_PRODUCCION"
                or kg_unit.saldo_id is None
                or kg_unit.ubicacion_id is None
                or session.scalar(select(ScmReservaUnidadKg.id).where(
                    ScmReservaUnidadKg.unidad_id == kg_unit.id,
                    ScmReservaUnidadKg.estado == "ACTIVA",
                )) is not None
                or session.scalar(select(ScmRetiroArmadoKgItem.id).where(
                    ScmRetiroArmadoKgItem.unidad_id == kg_unit.id,
                )) is not None
                or session.scalar(select(ScmMedicionUnidadKg.id).where(
                    ScmMedicionUnidadKg.unidad_id == kg_unit.id,
                )) is not None
                or session.scalar(select(ScmDivisionUnidadKg.id).where(
                    ScmDivisionUnidadKg.padre_id == kg_unit.id,
                )) is not None
            ):
                control_reopen_reason = "KG_REOPEN_DOWNSTREAM_REQUIRED"
            else:
                control_reopen_reason = None
        else:
            control_reopen_reason = "MANGA_REOPEN_NOT_AVAILABLE"

    if not actor.tiene_capacidad("MANGA_FINALIZAR_PARCIAL"):
        close_from_control_reason = "CAPABILITY_REQUIRED"
    elif not is_kg:
        close_from_control_reason = "KG_ARTICLE_REQUIRED"
    elif manga.estado != "EN_LLENADO":
        close_from_control_reason = "MANGA_CLOSE_FROM_CONTROL_NOT_ALLOWED"
    elif latest_segment is None or latest_segment.estado != "ACTIVO":
        close_from_control_reason = "KG_CONTROL_SEGMENT_REQUIRED"
    elif active_segment_control is None:
        close_from_control_reason = "KG_CONTROL_REQUIRED"
    elif active_kg is not None and (
        active_kg.estado_logistico != "EN_PRODUCCION"
        or Decimal(active_kg.cantidad_reservada_kg or 0) != 0
        or kg_unit is None
        or kg_unit.estado != "ACTIVA"
        or kg_unit.estado_logistico != "EN_PRODUCCION"
        or kg_unit.saldo_id is None
        or kg_unit.ubicacion_id is None
        or session.scalar(select(ScmReservaUnidadKg.id).where(
            ScmReservaUnidadKg.unidad_id == kg_unit.id,
            ScmReservaUnidadKg.estado == "ACTIVA",
        )) is not None
        or session.scalar(select(ScmRetiroArmadoKgItem.id).where(
            ScmRetiroArmadoKgItem.unidad_id == kg_unit.id,
        )) is not None
        or session.scalar(select(ScmMedicionUnidadKg.id).where(
            ScmMedicionUnidadKg.unidad_id == kg_unit.id,
        )) is not None
        or session.scalar(select(ScmDivisionUnidadKg.id).where(
            ScmDivisionUnidadKg.padre_id == kg_unit.id,
        )) is not None
    ):
        close_from_control_reason = "KG_CLOSE_DOWNSTREAM_REQUIRED"
    elif Decimal(active_segment_control.peso_neto_kg) <= Decimal(
        latest_segment.cantidad_inicio_kg or 0
    ):
        close_from_control_reason = "CONTROL_WEIGHT_NOT_MONOTONIC"
    compact_pesaje = {
        "estado": manga.estado,
        "final_vigente": active_weighing is not None,
        "origen": reference_origin,
        "peso_neto_kg": reference_net,
        "ultimo_control_neto_kg": (
            format(latest_control.peso_neto_kg, "f")
            if latest_control is not None else None
        ),
    }
    closed_states = {
        "PESADA",
        "ETIQUETADA_FINAL",
        "PENDIENTE_RECEPCION_ALMACEN",
        "RECIBIDA",
        "DESPACHADA_CLIENTE_MN31",
        "DESPACHO_MN31_REVERTIDO",
    }
    can_reopen = actor.tiene_capacidad("MANGA_REABRIR")
    reopen_reason = (
        control_reopen_reason
        if regular_reopen_reason == "WEIGHING_NOT_ACTIVE"
        else (
            control_reopen_reason
            if control_reopen_reason is None
            else regular_reopen_reason
        )
    )
    return {
        "entrada": {
            "tipo": source,
            "label_id": str(label_id) if label_id is not None else None,
            "codigo": manga.codigo,
        },
        "manga": {
            "id": str(manga.public_id),
            "codigo": manga.codigo,
            "tipo": manga.tipo,
            "estado": manga.estado,
            "version": manga.version,
            "articulo_codigo": manga.articulo_codigo_snapshot,
            "articulo_nombre": manga.articulo_nombre_snapshot,
            "pieza_color_sku": manga.pieza_color_sku_snapshot,
            "color": manga.color_snapshot,
            "tipo_manga": manga.tipo_contenedor_nombre_snapshot,
            "cantidad_asignada_un": format(Decimal(manga.cantidad_asignada_un), "f"),
        },
        "etiqueta": {
            "id": str(current_prelabel.public_id) if current_prelabel else None,
            "estado": current_prelabel.estado if current_prelabel else None,
            "sustituida": current_prelabel is None,
        },
        "pesaje": compact_pesaje,
        "inventario_kg": {
            "estado_logistico": active_kg.estado_logistico if active_kg else None,
            "estado_calidad": active_kg.estado_calidad if active_kg else None,
            "unidad_estado_logistico": kg_unit.estado_logistico if kg_unit else None,
            "unidad_id": str(kg_unit.public_id) if kg_unit else None,
        },
        "estado_produccion": {
            "cerrada": manga.estado in closed_states,
            "estado_manga": manga.estado,
            "dominio": "SCM_PRODUCCION_MANGA",
        },
        "acciones": {
            "reabrir": {
                "permitida_por_capacidad": can_reopen,
                "elegible": (
                    can_reopen
                    and (
                        regular_reopen_reason is None
                        or control_reopen_reason is None
                    )
                ),
                "razon": reopen_reason,
                "permiso": "MANGA_REABRIR",
                "endpoint": f"/api/scm/v1/mangas/{manga.public_id}/reabrir",
                "version": manga.version,
                "motivo_requerido": True,
                "tipos": ["CIERRE_ACCIDENTAL", "CONTINUAR_LLENADO"],
                "por_tipo": [
                    {
                        "tipo": "CIERRE_ACCIDENTAL",
                        "elegible": can_reopen and regular_reopen_reason is None,
                        "razon": regular_reopen_reason,
                    },
                    {
                        "tipo": "CONTINUAR_LLENADO",
                        "elegible": can_reopen and (
                            control_reopen_reason is None
                            or regular_reopen_reason is None
                        ),
                        "razon": (
                            control_reopen_reason
                            if control_reopen_reason is not None
                            else regular_reopen_reason
                        ),
                    },
                ],
            },
            "cerrar_desde_control": {
                "permitida_por_capacidad": actor.tiene_capacidad(
                    "MANGA_FINALIZAR_PARCIAL"
                ),
                "elegible": close_from_control_reason is None,
                "razon": close_from_control_reason,
                "permiso": "MANGA_FINALIZAR_PARCIAL",
                "endpoint": f"/api/scm/v1/mangas/{manga.public_id}/cerrar-desde-control",
                "version": manga.version,
                "motivo_requerido": True,
            },
            "pesaje": {
                "derivar_a": "PESAJE_1",
                "identidad": str(manga.public_id),
                "requiere_lectura_estable": True,
            },
        },
    }


def register_manga_weighing_control(
    session,
    *,
    station_id,
    operation_id,
    actor_id,
    data,
):
    """Register a shift boundary or a repeatable kg-only progress control."""
    actor = load_actor(
        session, actor_id, capability="MANGA_CONTROL_PESO_REGISTRAR"
    )
    endpoint = "/integration/v1/manga-weighing-controls"
    operation, replay = _reserve_operation(
        session, operation_id, endpoint, actor, data
    )
    if replay is not None:
        if str(data.get("control_type") or "").strip().upper() == "AVANCE_KG":
            return {**replay, "idempotent_replay": True}
        return replay
    acquire_kg_productive_write_lock(session)
    reject_unknown_fields(
        data,
        allowed={
            "label_id",
            "capture_id",
            "peso_bruto_kg",
            "tara_kg",
            "tara_fuente",
            "pesada_at",
            "pesado_por_id",
            "reading_stable",
            "control_type",
            "conteo_acumulado_un",
            "motivo",
        },
    )
    try:
        control_type = str(
            data.get("control_type") or "CORTE_TURNO"
        ).strip().upper()
        if control_type not in {"CORTE_TURNO", "AVANCE_KG"}:
            raise ScmServiceError(
                "INVALID_CONTROL_TYPE",
                "control_type debe ser CORTE_TURNO o AVANCE_KG.",
                status_code=422,
            )
        is_weight_progress = control_type == "AVANCE_KG"
        if data.get("reading_stable") is not True:
            raise ScmServiceError(
                "SCALE_READING_UNSTABLE",
                "El control requiere una lectura estable de la balanza.",
                status_code=422,
            )
        try:
            label_id = uuid.UUID(str(data.get("label_id")))
            capture_id = uuid.UUID(str(data.get("capture_id")))
        except (TypeError, ValueError, AttributeError) as error:
            raise ScmServiceError(
                "INVALID_UUID",
                "label_id y capture_id deben ser UUID validos.",
                status_code=422,
            ) from error
        label = session.scalar(
            select(ScmEtiquetaManga)
            .where(ScmEtiquetaManga.public_id == label_id)
            .with_for_update()
        )
        if label is None:
            raise ScmServiceError(
                "LABEL_NOT_FOUND", "La etiqueta no existe.", status_code=404
            )
        # Refresh the article decision after the global productive lock. A
        # concurrent KG opt-in must not let this final capture use a stale UN
        # classification; the helper locks article before manga.
        article, manga = _lock_manga_inventory_authority(
            session, manga_id=label.manga_id
        )
        if manga.estado == "ANULADA":
            raise ScmServiceError(
                "MANGA_ANULADA",
                "La manga fue anulada y no puede utilizarse.",
                status_code=409,
            )
        is_kg = article is not None and article.unidad_inventario == "KG"
        if (
            label.tipo != "PREPESAJE"
            or label.estado != "IMPRESA"
            or manga.ot.tipo_ot != "FABRICACION"
        ):
            raise ScmServiceError(
                "MANGA_NOT_READY",
                "El control requiere una preetiqueta de fabricacion impresa y vigente.",
                status_code=409,
            )
        if _active_manga_weighing(manga.id):
            raise ScmServiceError(
                "MANGA_ALREADY_WEIGHED",
                "La manga ya posee un pesaje final.",
                status_code=409,
            )

        segments = session.scalars(
            select(ScmTramoMangaTrabajo)
            .where(ScmTramoMangaTrabajo.manga_id == manga.id)
            .order_by(ScmTramoMangaTrabajo.secuencia)
            .with_for_update()
        ).all()
        segment = segments[-1] if segments else None
        if segment is None:
            if manga.estado != "PREETIQUETADA":
                raise ScmServiceError(
                    "MANGA_NOT_READY",
                    "La manga no esta abierta para registrar un control.",
                    status_code=409,
                )
            work = effective_work(manga)
            personal = effective_assignment(manga)
            if work is None or personal is None:
                raise ScmServiceError(
                    "ASSIGNMENT_WORK_MISMATCH",
                    "La manga no tiene Trabajo de color y responsable validos.",
                    status_code=409,
                )
            segment = ScmTramoMangaTrabajo(
                manga=manga,
                trabajo=work,
                asignacion_personal_trabajo=personal,
                asignacion_plan_id=(
                    effective_plan_assignment(manga).id
                    if effective_plan_assignment(manga) is not None else manga.asignacion_id
                ),
                secuencia=1,
                estado="ACTIVO",
                cantidad_inicio_un=Decimal("0"),
                cantidad_atribuida_un=Decimal("0"),
                cantidad_inicio_kg=Decimal("0") if is_kg else None,
                cantidad_atribuida_kg=Decimal("0") if is_kg else None,
                iniciada_at=personal.iniciada_at or work.iniciada_at or utc_now(),
                created_by_id=actor.id,
                operation_id=operation.operation_id,
            )
            session.add(segment)
            session.flush()
        else:
            work = effective_work(manga)
            personal = effective_assignment(manga)
            if manga.estado != "EN_LLENADO" or segment.estado != "ACTIVO":
                raise ScmServiceError(
                    "MANGA_CONTINUITY_NOT_ACTIVE",
                    "La continuidad debe estar vinculada e iniciada antes de otro control.",
                    status_code=409,
                )
        if work.estado not in {"EN_EJECUCION", "PAUSADO"}:
            raise ScmServiceError(
                "COLOR_WORK_NOT_WEIGHABLE",
                "El Trabajo de color debe estar en ejecucion o pausado.",
                status_code=409,
            )

        count = None
        if not is_weight_progress and not is_kg:
            count = _units(
                data.get("conteo_acumulado_un"), "conteo_acumulado_un"
            )
            if count != count.to_integral_value():
                raise ScmServiceError(
                    "INVALID_QUANTITY",
                    "El conteo acumulado de piezas debe ser entero.",
                    status_code=422,
                )
            assigned = Decimal(manga.cantidad_asignada_un).quantize(
                UNIT_QUANTUM
            )
            start = Decimal(segment.cantidad_inicio_un).quantize(UNIT_QUANTUM)
            if count <= start or count >= assigned:
                raise ScmServiceError(
                    "INVALID_SHIFT_BOUNDARY_COUNT",
                    "El corte debe avanzar sobre el tramo y ser menor al total asignado; el total se cierra con F2.",
                    status_code=422,
                    details={
                        "cantidad_inicio_un": format(start, "f"),
                        "cantidad_asignada_un": format(assigned, "f"),
                    },
                )
        gross = _kg(data.get("peso_bruto_kg"), "peso_bruto_kg")
        tare = _kg(data.get("tara_kg"), "tara_kg", allow_zero=True)
        net = (gross - tare).quantize(KG_QUANTUM)
        if net <= 0:
            raise ScmServiceError(
                "INVALID_TARE", "La tara debe ser menor que el bruto.", status_code=422
            )
        tare_source = str(data.get("tara_fuente") or "").upper()
        nominal_tare = (
            Decimal(manga.tara_nominal_g_snapshot) / 1000
        ).quantize(KG_QUANTUM)
        if tare_source == "TIPO_MANGA" and tare != nominal_tare:
            raise ScmServiceError(
                "INVALID_TARE",
                "La tara no coincide con el snapshot del tipo de manga.",
                status_code=422,
            )
        if tare_source not in {"TIPO_MANGA", "MEDIDA_AUTORIZADA"}:
            raise ScmServiceError(
                "INVALID_TARE", "La fuente de tara no es valida.", status_code=422
            )
        if tare_source == "MEDIDA_AUTORIZADA":
            load_actor(session, actor_id, capability="PESAJE_TARA_OVERRIDE")
        previous_reference = _latest_weight_reference(manga)
        previous_net = Decimal("0.000")
        if previous_reference is not None:
            if (
                tare != Decimal(previous_reference.tara_kg)
                or tare_source != previous_reference.tara_fuente
            ):
                raise ScmServiceError(
                    "CONTROL_TARE_NOT_COMPARABLE",
                    "La tara o su fuente cambió desde el control anterior; concilie la manga antes de publicar un aporte.",
                    status_code=409,
                    details={
                        "tara_anterior_kg": format(
                            Decimal(previous_reference.tara_kg), "f"
                        ),
                        "tara_actual_kg": format(tare, "f"),
                        "tara_fuente_anterior": previous_reference.tara_fuente,
                        "tara_fuente_actual": tare_source,
                    },
                )
            previous_net = Decimal(previous_reference.peso_neto_kg).quantize(
                KG_QUANTUM
            )
            if net <= previous_net:
                raise ScmServiceError(
                    "CONTROL_WEIGHT_NOT_MONOTONIC",
                    "El peso acumulado no puede disminuir; revise la manga antes de transferirla.",
                    status_code=409,
                )
        contribution = (net - previous_net).quantize(KG_QUANTUM)

        weighed_at = _aware_datetime(data.get("pesada_at"))
        timezone_name = work.orden_trabajo.timezone_snapshot or "America/Lima"
        local_date = weighed_at.astimezone(ZoneInfo(timezone_name)).date()
        if local_date < work.orden_trabajo.fecha:
            raise ScmServiceError(
                "OPERATIONAL_DATE_IN_FUTURE",
                "No se puede registrar el corte antes de la fecha de la OT vigente.",
                status_code=422,
            )
        reason = (
            "MANGA_INCOMPLETA"
            if is_weight_progress
            else required_text(data.get("motivo"), field="motivo", max_length=500)
        )
        control = ScmControlPesoManga(
            manga=manga,
            tramo=segment,
            operation_id=operation.operation_id,
            source_system="SCM_STATION",
            station_id=station_id,
            capture_id=capture_id,
            tipo=control_type,
            peso_bruto_kg=gross,
            tara_kg=tare,
            peso_neto_kg=net,
            aporte_desde_control_anterior_kg=contribution,
            tara_fuente=tare_source,
            conteo_acumulado_un=count,
            unidad_evidencia="KG" if is_kg else "UN",
            calidad_evidencia="MEDIDA_DIRECTA",
            motivo=reason,
            pesado_at=weighed_at,
            timezone_snapshot=timezone_name,
            fecha_local_pesaje=local_date,
            pesado_por_id=actor.id,
        )
        session.add(control)
        if is_weight_progress:
            manga.estado = "EN_LLENADO"
        else:
            segment.estado = "CERRADO"
            if is_kg:
                segment.cantidad_fin_kg = net
                segment.cantidad_atribuida_kg = (
                    net - Decimal(segment.cantidad_inicio_kg or 0)
                ).quantize(KG_QUANTUM)
                segment.calidad_evidencia_kg = "MEDIDA_DIRECTA"
            else:
                segment.cantidad_fin_un = count
            segment.cerrada_at = weighed_at
            segment.motivo_cierre = reason
            manga.estado = "CONTINUIDAD_PENDIENTE"
        manga.version += 1
        if not is_weight_progress and work.estado == "EN_EJECUCION":
            work.estado = "PAUSADO"
            work.pausada_at = weighed_at
            work.motivo_pausa = reason
            work.version += 1
            _close_work_assignment(work, actor=actor, reason=reason)
            _recompute_parent_state(session, work)
        session.flush()
        label_version = max(
            (
                item.version
                for item in manga.etiquetas
                if item.tipo == "CONTROL_PESO"
            ),
            default=0,
        ) + 1
        control_label_id = uuid.uuid4()
        payload = _control_label_payload(
            manga,
            control,
            control_label_id,
            label_version,
        )
        job = ScmTrabajoImpresionManga(
            plantilla_version=payload["template"]["version"],
            payload_hash=_json_hash([payload]),
            solicitado_por_id=actor.id,
            station_id=station_id,
        )
        session.add(job)
        session.flush()
        control_label = ScmEtiquetaManga(
            public_id=control_label_id,
            manga_id=manga.id,
            trabajo_impresion_id=job.public_id,
            tipo="CONTROL_PESO",
            version=label_version,
            plantilla_version=payload["template"]["version"],
            payload_json=payload,
            payload_hash=_json_hash(payload),
        )
        session.add(control_label)
        session.flush()
        control.etiqueta_id = control_label.id
        session.flush()
        kg_inventory = None
        if is_kg:
            from app.services.scm_kg_production_service import sync_kg_production_inventory
            kg_inventory = sync_kg_production_inventory(
                session,
                actor_id=actor.id,
                manga=manga,
                net_kg=net,
                operation_id=operation.operation_id,
                source_type="CONTROL_PESO",
                source_id=control.public_id,
                source_at=weighed_at,
                final=False,
            )
        response = {
            "control": control.to_dict(),
            "manga": _serialize_manga(manga),
            "produccion_confirmada_un": "0",
            "inventario_creado": bool(kg_inventory),
            "inventario_kg": (
                {
                    "delta_kg": kg_inventory["delta_kg"],
                    "ubicacion_codigo": kg_inventory["ubicacion_codigo"],
                    "atributo_proceso": kg_inventory["atributo_proceso"],
                }
                if kg_inventory else None
            ),
            "print_job_id": str(job.public_id),
            "print_template_version": payload["template"]["version"],
            "control_label": _serialize_label(control_label),
            "qr_preservado": True,
            "continuidad_estado": (
                "ACTIVA" if is_weight_progress else "PENDIENTE_RELEVO"
            ),
            "idempotent_replay": False,
        }
        session.add(_event(
            "MANGA",
            manga.id,
            (
                "MANGA_WEIGHT_PROGRESS_RECORDED"
                if is_weight_progress
                else "MANGA_SHIFT_CONTROL_RECORDED"
            ),
            actor, operation, response,
        ))
        _complete_operation(operation, response)
        session.commit()
        return response
    except Exception:
        session.rollback()
        raise


def _control_label_payload(manga, control, label_id, version):
    segment = control.tramo
    work = effective_work_for_segment(manga, segment)
    personal = effective_assignment_for_segment(manga, segment)
    worker = personal.trabajador if personal is not None else None
    current_ot = work.orden_trabajo
    order_identity = _order_ot_identity(manga)
    if work is not manga.trabajo:
        order_identity = {
            "of_ot": f"{work.orden_operacion.codigo} - {current_ot.codigo_ot}",
            "ot_id": str(current_ot.public_id),
            "trabajo_color_id": str(work.id),
            "trabajo_color_codigo": work.codigo,
            "corrida_fabricacion_id": str(
                work.trabajo_color.corrida_fabricacion_id
            ),
        }
    is_weight_progress = control.tipo == "AVANCE_KG"
    return {
        "document_type": "CONTROL_PESO",
        "template": {
            "version": (
                "CONTROL_PESO_TSPL_3"
                if is_weight_progress else "CONTROL_PESO_TSPL_1"
            ),
            "dpi": 203,
            "sheet_width_mm": 109,
            "sheet_height_mm": 50,
            "gap_mm": 3,
            "sticker_width_mm": 50,
            "columns_x_dots": [24, 464],
            "qr_required": False,
        },
        "generated_at": utc_now().isoformat(),
        "pesada_at": _local_label_timestamp(
            control.pesado_at, control.timezone_snapshot
        ),
        "fecha_ot": current_ot.fecha.isoformat(),
        **_label_resources(current_ot),
        "maquinista": worker.nombre_completo if worker else None,
        "codigo_manga": manga.codigo,
        "pieza_color": _piece_color_label(manga),
        "color": manga.color_snapshot,
        "tipo_manga": manga.tipo,
        "cantidad_acumulada_un": (
            None
            if control.conteo_acumulado_un is None
            else format(
                Decimal(control.conteo_acumulado_un).normalize(), "f"
            )
        ),
        "peso_neto_real_kg": format(
            Decimal(control.peso_neto_kg), "f"
        ),
        "aporte_desde_control_anterior_kg": format(
            Decimal(control.aporte_desde_control_anterior_kg), "f"
        ),
        "peso_estandar_segun_unidades_kg": (
            None
            if control.conteo_acumulado_un is None
            else format(
                (
                    Decimal(control.conteo_acumulado_un)
                    * Decimal(manga.peso_unitario_snapshot_g)
                    / Decimal("1000")
                ).quantize(KG_QUANTUM),
                "f",
            )
        ),
            "manga_id": str(manga.public_id),
            "artifact_id": str(label_id),
        "artifact_version": version,
        "qr_required": False,
        **order_identity,
    }


def _fabricated_theoretical_kg(manga, weighing=None):
    """Return only mass attributable to pieces fabricated in the current flow."""
    if manga.ot.tipo_ot != "ENSAMBLE":
        if weighing is not None:
            return Decimal(weighing.kg_produccion_ot).quantize(KG_QUANTUM)
        return (
            Decimal(manga.cantidad_asignada_un)
            * Decimal(manga.peso_unitario_snapshot_g)
            / Decimal("1000")
        ).quantize(KG_QUANTUM)
    confirmation = manga.confirmacion_armado
    if confirmation is None:
        return None
    total = Decimal("0")
    for consumption in confirmation.consumos:
        if consumption.procedencia != "PRODUCIDO_OT_ACTUAL":
            continue
        reservation = consumption.reserva_wip_salida
        source_output = (
            reservation.saldo.orden_operacion_salida
            if reservation is not None and reservation.saldo is not None
            else None
        )
        unit_weight_g = (
            source_output.peso_unitario_snapshot_g
            if source_output is not None else None
        )
        if unit_weight_g is None:
            return None
        total += (
            Decimal(consumption.cantidad_incorporada)
            * Decimal(unit_weight_g)
            / Decimal("1000")
        )
    return total.quantize(KG_QUANTUM) if total > 0 else None


def _post_label_payload(manga, weighing, label_id, version):
    latest_segment = _latest_manga_segment(manga)
    closing_work = effective_work(manga)
    closing_ot = (
        closing_work.orden_trabajo
        if closing_work is not None else manga.ot
    )
    personal = effective_assignment(manga)
    worker = personal.trabajador if personal is not None else manga.maquinista_previsto
    confirmed_quantity = Decimal(
        getattr(
            weighing,
            "cantidad_confirmada",
            manga.cantidad_confirmada_un or manga.cantidad_asignada_un,
        )
    )
    is_kg = (
        manga.lote_articulo is not None
        and manga.lote_articulo.articulo is not None
        and manga.lote_articulo.articulo.unidad_inventario == "KG"
    )
    fabricated_theoretical_kg = _fabricated_theoretical_kg(manga, weighing)
    previous_reference = _latest_weight_reference(manga)
    payload = {
        "document_type": "POSTPESAJE",
        "template": {
            "version": "POSTPESAJE_TSPL_6",
            "dpi": 203,
            "sheet_width_mm": 109,
            "sheet_height_mm": 50,
            "gap_mm": 3,
            "sticker_width_mm": 50,
            "columns_x_dots": [24, 464],
            "qr_required": False,
        },
        "generated_at": utc_now().isoformat(),
        "pesada_at": _local_label_timestamp(
            weighing.pesada_at, weighing.timezone_snapshot
        ),
        "fecha_ot": closing_ot.fecha.isoformat(),
        **_label_resources(closing_ot),
        "ot_cierre": closing_ot.codigo_ot,
        "maquinista": worker.nombre_completo if worker else None,
        "trabajo_color": (
            {
                "id": str(closing_work.id),
                "codigo": closing_work.codigo,
            }
            if closing_work is not None else None
        ),
        "pieza_color": _piece_color_label(manga),
        "color": manga.color_snapshot,
        "codigo_manga": manga.codigo,
        "tipo_manga": manga.tipo,
        "cantidad_planificada_un": format(
            Decimal(manga.cantidad_planificada_un).normalize(), "f"
        ),
        "cantidad_confirmada_un": (
            None if is_kg else format(confirmed_quantity.normalize(), "f")
        ),
        "fuente_cantidad": weighing.fuente_cantidad,
        "cierre_parcial": (
            False if is_kg else
            manga.tipo == "NORMAL"
            and confirmed_quantity < Decimal(manga.cantidad_asignada_un)
        ),
        "kg_fisico": format(weighing.peso_fisico_neto_kg, "f"),
        "kg_produccion_ot": format(weighing.kg_produccion_ot, "f"),
        "peso_neto_real_kg": format(weighing.peso_fisico_neto_kg, "f"),
        "peso_estandar_segun_unidades_kg": (
            None if is_kg else format(weighing.kg_produccion_ot, "f")
        ),
        "aporte_desde_control_anterior_kg": format(
            (
                Decimal(weighing.peso_fisico_neto_kg)
                - Decimal(previous_reference.peso_neto_kg)
                if previous_reference is not None else
                Decimal(weighing.peso_fisico_neto_kg)
            ).quantize(KG_QUANTUM),
            "f",
        ),
        "manga_id": str(manga.public_id),
        "pesaje_id": str(weighing.public_id),
        "artifact_id": str(label_id),
        "artifact_version": version,
        "qr_required": False,
        **_order_ot_identity(manga),
    }
    payload["identidad_producto"] = build_postpesaje_identity(
        manga,
        payload["generated_at"],
        current_work=closing_work,
    )
    if fabricated_theoretical_kg is not None:
        payload["peso_fabricado_teorico_kg"] = format(
            fabricated_theoretical_kg, "f"
        )
    return payload


def confirm_manga_weighing(
    session,
    *,
    station_id,
    operation_id,
    actor_id,
    data,
):
    actor = load_actor(session, actor_id)
    endpoint = "/integration/v1/manga-weighings"
    operation, replay = _reserve_operation(
        session, operation_id, endpoint, actor, data
    )
    if replay is not None:
        return replay
    acquire_kg_productive_write_lock(session)
    try:
        if data.get("reading_stable") is not True:
            raise ScmServiceError(
                "SCALE_READING_UNSTABLE",
                "F2 requiere una lectura estable de la balanza.",
                status_code=422,
            )
        try:
            label_id = uuid.UUID(str(data.get("label_id")))
            capture_id = uuid.UUID(str(data.get("capture_id")))
        except (TypeError, ValueError, AttributeError) as error:
            raise ScmServiceError(
                "INVALID_UUID",
                "label_id y capture_id deben ser UUID validos.",
                status_code=422,
            ) from error
        label = session.scalar(
            select(ScmEtiquetaManga)
            .where(ScmEtiquetaManga.public_id == label_id)
            .with_for_update()
        )
        if label is None:
            raise ScmServiceError(
                "LABEL_NOT_FOUND", "La etiqueta no existe.", status_code=404
            )
        # Refresh the article decision after the global productive lock. A
        # concurrent KG opt-in must not let this final capture use a stale UN
        # classification; the helper locks article before manga.
        article, manga = _lock_manga_inventory_authority(
            session, manga_id=label.manga_id
        )
        if manga.estado == "ANULADA":
            raise ScmServiceError(
                "MANGA_ANULADA",
                "La manga fue anulada y no puede utilizarse.",
                status_code=409,
            )
        if label.estado == "INVALIDADA":
            raise ScmServiceError(
                "LABEL_INVALIDATED",
                "La etiqueta fue invalidada.",
                status_code=409,
            )
        if label.tipo != "PREPESAJE" or label.estado != "IMPRESA":
            raise ScmServiceError(
                "MANGA_NOT_READY",
                "Se requiere una etiqueta PREPESAJE impresa y vigente.",
                status_code=409,
            )
        is_kg = article is not None and article.unidad_inventario == "KG"
        is_assembly = manga.ot.tipo_ot == "ENSAMBLE"
        segments = session.scalars(
            select(ScmTramoMangaTrabajo)
            .where(ScmTramoMangaTrabajo.manga_id == manga.id)
            .order_by(ScmTramoMangaTrabajo.secuencia)
            .with_for_update()
        ).all()
        current_segment = segments[-1] if segments else None
        # A correction is an overlay.  The physical segment remains the
        # original ledger row, while every new weighing snapshots the
        # effective destination work and assignment.
        current_work = effective_work(manga)
        current_personal = effective_assignment(manga)
        expected_state = (
            "CERRADA_ARMADO_PENDIENTE_PESAJE"
            if is_assembly and not is_kg else "PREETIQUETADA"
        )
        kg_assembly_state = is_kg and is_assembly and manga.estado in {
            "PREETIQUETADA", "EN_ARMADO", "CERRADA_ARMADO_PENDIENTE_PESAJE"
        }
        continuity_ready = (
            not is_assembly
            and manga.estado == "EN_LLENADO"
            and current_segment is not None
            and current_segment.estado == "ACTIVO"
        )
        if manga.estado != expected_state and not continuity_ready and not kg_assembly_state:
            code = (
                "MANGA_ALREADY_WEIGHED"
                if manga.estado in {
                    "PESADA",
                    "ETIQUETADA_FINAL",
                    "PENDIENTE_RECEPCION_ALMACEN",
                }
                else "MANGA_NOT_READY"
            )
            raise ScmServiceError(
                code,
                "La manga no se encuentra lista para pesaje.",
                status_code=409,
            )
        if current_work is not None:
            if current_work.estado not in {"EN_EJECUCION", "PAUSADO"}:
                raise ScmServiceError(
                    "COLOR_WORK_NOT_WEIGHABLE",
                    "El trabajo debe estar en ejecucion o pausado para pesar.",
                    status_code=409,
                )
            if (
                current_personal is None
                or current_personal.trabajo_ot_id != current_work.id
            ):
                raise ScmServiceError(
                    "ASSIGNMENT_WORK_MISMATCH",
                    "La manga no tiene una asignacion valida de su trabajo.",
                    status_code=409,
                )

        gross = _kg(data.get("peso_bruto_kg"), "peso_bruto_kg")
        tare = _kg(data.get("tara_kg"), "tara_kg", allow_zero=True)
        net = (gross - tare).quantize(KG_QUANTUM)
        if net <= 0:
            raise ScmServiceError(
                "INVALID_TARE",
                "La tara debe ser menor que el peso bruto.",
                status_code=422,
            )
        tare_source = str(data.get("tara_fuente") or "").upper()
        nominal_tare = (
            Decimal(manga.tara_nominal_g_snapshot) / 1000
        ).quantize(KG_QUANTUM)
        if tare_source == "TIPO_MANGA" and tare != nominal_tare:
            raise ScmServiceError(
                "INVALID_TARE",
                "La tara no coincide con el snapshot del tipo de manga.",
                status_code=422,
            )
        if tare_source not in {"TIPO_MANGA", "MEDIDA_AUTORIZADA"}:
            raise ScmServiceError(
                "INVALID_TARE",
                "La fuente de tara no es valida para el pesaje inicial.",
                status_code=422,
            )
        if tare_source == "MEDIDA_AUTORIZADA":
            load_actor(session, actor_id, capability="PESAJE_TARA_OVERRIDE")
        if current_segment is not None:
            _assert_final_weight_cumulative(session, manga, net)

        weighed_at = _aware_datetime(data.get("pesada_at"))
        current_ot = current_work.orden_trabajo if current_work else manga.ot
        timezone_name = current_ot.timezone_snapshot or "America/Lima"
        local_date = weighed_at.astimezone(ZoneInfo(timezone_name)).date()
        drift = (local_date - current_ot.fecha).days
        if drift < 0:
            raise ScmServiceError(
                "OPERATIONAL_DATE_IN_FUTURE",
                "No se puede pesar antes de la fecha operativa de la OT.",
                status_code=422,
            )
        drift_reason = (data.get("motivo_desfase") or "").strip()
        late_operational_date = _exceeds_alert_threshold(
            session, "PESAJE_FECHA_OPERATIVA_DIFERENTE", drift
        )

        assigned_quantity = (
            Decimal("0") if is_kg else Decimal(
                manga.cantidad_confirmada_un
                if is_assembly else manga.cantidad_asignada_un
            ).quantize(UNIT_QUANTUM)
        )
        requested_quantity = data.get("cantidad_confirmada_un")
        partial_reason_value = data.get("motivo_cierre_parcial")
        if is_kg and requested_quantity is not None:
            raise ScmServiceError(
                "KG_UNITS_NOT_ALLOWED",
                "El pesaje KG no acepta ni confirma cantidades UN.",
                status_code=422,
            )
        if is_assembly and not is_kg and (
            requested_quantity is not None or partial_reason_value is not None
        ):
            raise ScmServiceError(
                "PARTIAL_CLOSE_NOT_AVAILABLE",
                "El cierre parcial supervisado solo aplica a mangas de fabricación.",
                status_code=422,
            )
        if is_kg:
            quantity = Decimal("0.000")
        elif requested_quantity is None:
            if partial_reason_value is not None:
                raise ScmServiceError(
                    "PARTIAL_QUANTITY_REQUIRED",
                    "Indique la cantidad real para cerrar una manga incompleta.",
                    status_code=422,
                )
            quantity = assigned_quantity
        else:
            quantity = _units(
                requested_quantity, "cantidad_confirmada_un"
            )
        if not is_kg and quantity > assigned_quantity:
            raise ScmServiceError(
                "QUANTITY_EXCEEDS_ASSIGNED",
                "La cantidad confirmada no puede superar la cantidad asignada a la manga.",
                status_code=422,
                details={
                    "cantidad_asignada_un": format(assigned_quantity, "f"),
                },
            )
        partial_close = not is_kg and not is_assembly and quantity < assigned_quantity
        if partial_close and current_segment is not None:
            raise ScmServiceError(
                "PARTIAL_CLOSE_NOT_AVAILABLE_AFTER_CONTINUITY",
                "Una manga continuada debe cerrarse con su cantidad total; el cierre parcial definitivo no redistribuye tramos.",
                status_code=409,
            )
        partial_reason = None
        returned_quantity = Decimal("0.000")
        plan_assignment = None
        if partial_close:
            load_actor(
                session,
                actor_id,
                capability="MANGA_FINALIZAR_PARCIAL",
            )
            partial_reason = required_text(
                partial_reason_value,
                field="motivo_cierre_parcial",
                max_length=500,
            )
            if manga.tipo != "NORMAL" or manga.asignacion_id is None:
                raise ScmServiceError(
                    "PARTIAL_CLOSE_NOT_AVAILABLE",
                    "Solo una manga normal asignada al plan puede cerrarse parcialmente.",
                    status_code=409,
                )
            plan_assignment = session.scalar(
                select(ScmAsignacionPlanMangaOt)
                .where(ScmAsignacionPlanMangaOt.id == manga.asignacion_id)
                .with_for_update()
            )
            returned_quantity = assigned_quantity - quantity
            if (
                plan_assignment is None
                or Decimal(plan_assignment.cantidad_asignada_un)
                < returned_quantity
                or manga.trabajo is None
                or Decimal(manga.trabajo.cantidad_objetivo_un)
                < returned_quantity
            ):
                raise ScmServiceError(
                    "PLAN_ASSIGNMENT_INCONSISTENT",
                    "La asignación del plan no permite devolver el saldo de la manga.",
                    status_code=409,
                )
        else:
            load_actor(session, actor_id, capability="MANGA_PESAR")
        production_kg = (
            net if is_kg else quantity * Decimal(manga.peso_unitario_snapshot_g) / 1000
        ).quantize(KG_QUANTUM)
        weighing = ScmPesajeManga(
            manga_id=manga.id,
            operation_id=operation.operation_id,
            source_system="SCM_STATION",
            station_id=station_id,
            capture_id=capture_id,
            peso_bruto_kg=gross,
            tara_kg=tare,
            peso_fisico_neto_kg=net,
            tara_fuente=tare_source,
            cantidad_confirmada=quantity,
            fuente_cantidad=(
                "RESPONSABLE_ARMADO"
                if is_assembly or is_kg
                else (
                    "CIERRE_PARCIAL_SUPERVISADO"
                    if partial_close
                    else "PLAN_CONFIRMADO_POR_PESAJE"
                )
            ),
            kg_produccion_ot=production_kg,
            pesada_at=weighed_at,
            timezone_snapshot=timezone_name,
            fecha_local_pesaje=local_date,
            dias_desfase_operativo=drift,
            alerta_fecha=late_operational_date,
            motivo_desfase_texto=drift_reason or None,
            pesado_por_id=actor.id,
            asignacion_personal_trabajo_id=(
                current_personal.id if current_personal else None
            ),
            snapshots_json={
                **_order_ot_identity(manga),
                "trabajo_color_actual_id": (
                    str(current_work.id) if current_work else None
                ),
                "ot_actual_id": str(current_ot.public_id),
                "ot_actual_codigo": current_ot.codigo_ot,
                "maquinista_previsto_id": manga.maquinista_previsto_id,
                "asignacion_personal_trabajo_id": (
                    str(current_personal.id) if current_personal else None
                ),
                "pieza_color_sku": manga.pieza_color_sku_snapshot,
                "color": manga.color_snapshot,
                "tipo_manga": manga.tipo_contenedor_nombre_snapshot,
                "peso_unitario_g": format(
                    manga.peso_unitario_snapshot_g, "f"
                ),
                "cierre_parcial": partial_close,
                "cantidad_asignada_original_un": format(
                    assigned_quantity, "f"
                ),
                "cantidad_devuelta_plan_un": format(
                    returned_quantity, "f"
                ),
                "motivo_cierre_parcial": partial_reason,
                "cierre_parcial_autorizado_por_id": (
                    actor.id if partial_close else None
                ),
            },
        )
        session.add(weighing)
        if not is_assembly and not is_kg:
            manga.cantidad_confirmada_un = quantity
        if not is_kg:
            manga.cantidad_contenida_un = quantity
        manga.estado = "PESADA"
        manga.version += 1
        if partial_close:
            plan_assignment.cantidad_asignada_un = (
                Decimal(plan_assignment.cantidad_asignada_un)
                - returned_quantity
            )
            manga.trabajo.cantidad_objetivo_un = (
                Decimal(manga.trabajo.cantidad_objetivo_un)
                - returned_quantity
            )
        if current_segment is not None:
            current_segment.estado = "CERRADO"
            if is_kg:
                current_segment.cantidad_fin_kg = net
                current_segment.cantidad_atribuida_kg = (
                    net - Decimal(current_segment.cantidad_inicio_kg or 0)
                ).quantize(KG_QUANTUM)
                current_segment.calidad_evidencia_kg = "MEDIDA_DIRECTA"
            else:
                current_segment.cantidad_fin_un = quantity
            current_segment.cerrada_at = weighed_at
            current_segment.motivo_cierre = "PESAJE_FINAL"
            expected_start = Decimal("0.000")
            attributed_total = Decimal("0.000")
            for segment in segments:
                if is_kg:
                    start = Decimal(segment.cantidad_inicio_kg or 0).quantize(KG_QUANTUM)
                    end = Decimal(segment.cantidad_fin_kg or 0).quantize(KG_QUANTUM)
                    if start != expected_start or end <= start:
                        raise ScmServiceError(
                            "CONTINUITY_SEGMENTS_INCONSISTENT",
                            "Los tramos KG no forman una secuencia acumulada valida.",
                            status_code=409,
                        )
                    delta = end - start
                    segment.cantidad_atribuida_kg = delta
                    segment.calidad_evidencia_kg = "MEDIDA_DIRECTA"
                    attributed_total += delta
                    expected_start = end
                    continue
                start = Decimal(segment.cantidad_inicio_un).quantize(
                    UNIT_QUANTUM
                )
                end = Decimal(segment.cantidad_fin_un or 0).quantize(
                    UNIT_QUANTUM
                )
                if start != expected_start or end <= start:
                    raise ScmServiceError(
                        "CONTINUITY_SEGMENTS_INCONSISTENT",
                        "Los tramos de la manga no forman una secuencia acumulada valida.",
                        status_code=409,
                    )
                delta = end - start
                segment.cantidad_atribuida_un = delta
                segment_work = (
                    effective_work_for_segment(manga, segment)
                    or segment.trabajo
                )
                segment_work.cantidad_confirmada_un = (
                    Decimal(segment_work.cantidad_confirmada_un or 0)
                    + delta
                )
                segment_work.version += 1
                attributed_total += delta
                expected_start = end
            if attributed_total != (net if is_kg else quantity):
                raise ScmServiceError(
                    "CONTINUITY_ATTRIBUTION_MISMATCH",
                    "La atribucion por turnos no coincide con el total final de la manga.",
                    status_code=409,
                )
        elif current_work is not None and not is_kg:
            current_work.cantidad_confirmada_un = (
                Decimal(current_work.cantidad_confirmada_un or 0) + quantity
            )
            current_work.version += 1
        session.flush()
        if is_kg:
            # The physical weighing itself is the authoritative NET evidence.
            # BOM attribution, when an approved concurrent structure can be
            # resolved later, enriches this row without creating inventory or
            # UN facts.
            session.add(ScmAtribucionProduccionKg(
                manga_id=manga.id,
                pesaje_id=weighing.id,
                tramo_id=(current_segment.id if current_segment is not None else None),
                trabajo_ot_id=(
                    current_work.id
                    if current_work is not None else manga.trabajo_ot_id
                ),
                tipo="NETO_MEDIDO",
                cantidad_kg=net,
                calidad="MEDIDA_DIRECTA",
                base_json={
                    "fuente": "PESAJE_FINAL",
                    "pesaje_public_id": str(weighing.public_id),
                    "pesada_at": weighed_at.isoformat(),
                    "bom": "PENDIENTE",
                },
                actor_id=actor.id,
                operation_id=operation.operation_id,
            ))
            weighing.atribucion_kg_estado = "PENDIENTE_BOM"
            weighing.atribucion_kg_base_json = {
                "neto_medido_kg": format(net, "f"),
                "base": "PENDIENTE_BOM",
            }
            # When the approved OA/WIP structure is resolvable, enrich the
            # same transaction with estimates.  The measured NET row remains
            # append-only; only the projection and separate estimate rows are
            # added, so a retry cannot double-credit production.
            from app.services.scm_kg_production_service import (
                _persist_bom_estimate,
                _resolve_frozen_bom_basis,
                preview_kg_attribution,
            )

            try:
                attribution = preview_kg_attribution(
                    net_kg=net,
                    # The station command never supplies a BOM snapshot.  The
                    # approved OA/OT structure is the only source of truth;
                    # ad-hoc client proportions cannot authorize attribution.
                    bom_basis=_resolve_frozen_bom_basis(session, manga, {}),
                )
            except ScmServiceError as error:
                if error.code != "KG_BOM_ATTRIBUTION_PENDING":
                    raise
                attribution = {
                    "estado": "PENDIENTE_BOM",
                    "kg_fabricacion_estimado": None,
                    "kg_previo_estimado": None,
                }
            _persist_bom_estimate(
                session,
                weighing=weighing,
                manga=manga,
                actor_id=actor.id,
                operation_id=operation.operation_id,
                attribution=attribution,
            )
        session.flush()

        kg_inventory = None
        if is_kg:
            from app.services.scm_kg_production_service import sync_kg_production_inventory
            kg_inventory = sync_kg_production_inventory(
                session,
                actor_id=actor.id,
                manga=manga,
                net_kg=net,
                operation_id=operation.operation_id,
                source_type="PESAJE_FINAL",
                source_id=weighing.public_id,
                source_at=weighed_at,
                final=True,
            )

        label_version = max(
            (
                item.version
                for item in manga.etiquetas
                if item.tipo == "POSTPESAJE"
            ),
            default=0,
        ) + 1
        post_label_id = uuid.uuid4()
        payload = _post_label_payload(
            manga, weighing, post_label_id, label_version
        )
        job = ScmTrabajoImpresionManga(
            plantilla_version=payload["template"]["version"],
            payload_hash=_json_hash([payload]),
            solicitado_por_id=actor.id,
            station_id=station_id,
        )
        session.add(job)
        session.flush()
        post_label = ScmEtiquetaManga(
            public_id=post_label_id,
            manga_id=manga.id,
            trabajo_impresion_id=job.public_id,
            tipo="POSTPESAJE",
            version=label_version,
            plantilla_version=payload["template"]["version"],
            payload_json=payload,
            payload_hash=_json_hash(payload),
        )
        session.add(post_label)
        session.flush()

        generated_alerts = []
        prelabel_reference = label.printed_at or label.generated_at
        prelabel_delay_hours = _elapsed_hours(weighed_at, prelabel_reference)
        if _exceeds_alert_threshold(
            session, "PESAJE_TARDIO_PREETIQUETA", prelabel_delay_hours
        ):
            alert = upsert_operational_alert(
                session,
                rule_code="PESAJE_TARDIO_PREETIQUETA",
                aggregate_type="PESAJE_MANGA",
                aggregate_id=weighing.public_id,
                condition_key=f"preetiqueta:{label.public_id}",
                summary=f"Pesaje tardio de la manga {manga.codigo}",
                detail={
                    "manga": manga.codigo,
                    "preetiqueta_id": str(label.public_id),
                    "referencia_at": prelabel_reference.isoformat(),
                    "pesada_at": weighed_at.isoformat(),
                    "horas_transcurridas": format(prelabel_delay_hours.quantize(Decimal('0.001')), "f"),
                },
                actor_id=actor.id,
            )
            if alert:
                generated_alerts.append(str(alert.id))
        if late_operational_date:
            alert = upsert_operational_alert(
                session,
                rule_code="PESAJE_FECHA_OPERATIVA_DIFERENTE",
                aggregate_type="PESAJE_MANGA",
                aggregate_id=weighing.public_id,
                condition_key=f"fecha:{weighing.fecha_local_pesaje.isoformat()}",
                summary=f"Pesaje fuera de fecha operativa de {manga.codigo}",
                detail={
                    "manga": manga.codigo,
                    "fecha_ot": current_ot.fecha.isoformat(),
                    "fecha_pesaje": weighing.fecha_local_pesaje.isoformat(),
                    "dias_diferencia": drift,
                },
                actor_id=actor.id,
            )
            if alert:
                generated_alerts.append(str(alert.id))

        response = {
            "weighing": weighing.to_dict(),
            "post_label": _serialize_label(post_label),
            "print_job_id": str(job.public_id),
            "alertas_generadas": generated_alerts,
            "cierre_parcial": partial_close,
            "cantidad_devuelta_plan_un": format(
                returned_quantity.normalize(), "f"
            ),
            "atribucion_turnos": [
                segment.to_dict() for segment in segments
            ],
            "inventario_creado": bool(kg_inventory),
            "inventario_kg": (
                {
                    "delta_kg": kg_inventory["delta_kg"],
                    "ubicacion_codigo": kg_inventory["ubicacion_codigo"],
                    "atributo_proceso": kg_inventory["atributo_proceso"],
                }
                if kg_inventory else None
            ),
            "idempotent_replay": False,
        }
        session.add(
            _event(
                "MANGA",
                manga.id,
                "MANGA_WEIGHING_CONFIRMED",
                actor,
                operation,
                response,
            )
        )
        _complete_operation(operation, response)
        session.commit()
        return response
    except Exception:
        session.rollback()
        raise


def annul_manga_weighing(
    session, *, actor_id, weighing_id, operation_id, data
):
    """Anula el pesaje conservando el hecho y liberando su cupo de plan."""
    reject_unknown_fields(data, allowed={"motivo", "evidencia"})
    actor = load_actor(session, actor_id, capability="ANULAR_PESAJE")
    reason = required_text(data.get("motivo"), field="motivo", max_length=500)
    evidence = str(data.get("evidencia") or "").strip()[:500] or None
    command = {"motivo": reason, "evidencia": evidence}
    endpoint = f"/pesajes/{weighing_id}/anular"
    operation, replay = _reserve_operation(
        session, operation_id, endpoint, actor, command
    )
    if replay is not None:
        return replay
    acquire_kg_productive_write_lock(session)
    try:
        weighing = session.scalar(
            select(ScmPesajeManga).where(ScmPesajeManga.public_id == weighing_id)
        )
        if weighing is None:
            raise ScmServiceError(
                "WEIGHING_NOT_FOUND", "El pesaje SCM no existe.", status_code=404
            )
        article, manga = _lock_manga_inventory_authority(
            session, manga_id=weighing.manga_id
        )
        if session.scalar(select(ScmCorreccionAsignacionManga.id).where(
            ScmCorreccionAsignacionManga.manga_id == manga.id
        )) is not None:
            raise ScmServiceError(
                "MANGA_ASSIGNMENT_ALREADY_CORRECTED",
                "El pesaje pertenece a una manga ya reatribuida; no puede anularse.",
                status_code=409,
            )
        is_kg = article is not None and article.unidad_inventario == "KG"
        weighing = session.scalar(
            select(ScmPesajeManga)
            .where(ScmPesajeManga.id == weighing.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        _ensure_operational_order_mutable(manga)
        if (
            weighing.estado != "VIGENTE"
            or manga.estado == "ANULADA"
            or weighing.anulacion is not None
        ):
            raise ScmServiceError(
                "WEIGHING_ALREADY_ANNULLED",
                "El pesaje ya fue anulado.",
                status_code=409,
            )
        _reject_active_kg_receipt(session, manga.id)
        existence = session.scalar(
            select(ScmExistenciaManga)
            .where(
                ScmExistenciaManga.manga_id == manga.id,
                ScmExistenciaManga.estado_logistico != "REVERSADA",
            )
            .with_for_update()
        )
        if existence is not None:
            raise ScmServiceError(
                "RECEIPT_REVERSAL_REQUIRED",
                "La manga ya ingreso a Almacen; primero debe aprobarse la reversa de recepcion.",
                status_code=409,
                details={"existencia_id": str(existence.id)},
            )
        kg_existence = session.scalar(
            select(ScmExistenciaMangaKg)
            .where(
                ScmExistenciaMangaKg.manga_id == manga.id,
                ScmExistenciaMangaKg.estado_logistico != "REVERSADA",
            )
            .with_for_update()
        )
        kg_inventory_reversal = None
        if kg_existence is not None:
            if kg_existence.estado_logistico == "RECIBIDA_ALMACEN":
                raise ScmServiceError(
                    "RECEIPT_REVERSAL_REQUIRED",
                    "La manga KG ya ingresó a Almacén; primero debe aprobarse la reversa de recepción.",
                    status_code=409,
                    details={"existencia_id": str(kg_existence.id)},
                )
            balance_kg = session.scalar(
                select(ScmSaldoInventarioKg).where(ScmSaldoInventarioKg.id == kg_existence.saldo_id).with_for_update()
            )
            amount_kg = Decimal(kg_existence.cantidad_fisica_kg).quantize(KG_QUANTUM)
            if balance_kg is None:
                raise ScmServiceError("INVENTORY_CONFLICT", "El saldo KG de la manga no existe.", status_code=409)
            resulting_kg = (Decimal(balance_kg.cantidad_fisica_kg) - amount_kg).quantize(KG_QUANTUM)
            if resulting_kg < 0 or Decimal(balance_kg.cantidad_reservada_kg) > resulting_kg:
                raise ScmServiceError("INVENTORY_CONFLICT", "El saldo KG no permite anular la producción.", status_code=409)
            balance_kg.cantidad_fisica_kg = resulting_kg
            balance_kg.version += 1
            movement_kg = ScmMovimientoInventarioKg(
                saldo_id=balance_kg.id,
                tipo="AJUSTE_NEGATIVO",
                cantidad_delta_kg=-amount_kg,
                saldo_fisico_resultante_kg=resulting_kg,
                motivo=f"Anulación del pesaje KG de {manga.codigo}: {reason}",
                referencia_tipo="ANULACION_PESAJE_MANGA",
                referencia_id=str(weighing.public_id),
                actor_id=actor.id,
                operation_id=operation.operation_id,
                pesaje_public_id=weighing.public_id,
                projection_sha256="0" * 64,
                peso_neto_snapshot_kg=amount_kg,
                pesada_at_snapshot=weighing.pesada_at,
                fuente_tipo="KG_ANULACION",
                atributo_proceso=kg_existence.atributo_proceso,
            )
            session.add(movement_kg)
            session.flush()
            kg_existence.estado_logistico = "REVERSADA"
            kg_existence.version += 1
            unit_kg = kg_existence.unidad_fisica_kg
            if unit_kg is not None:
                unit_kg.estado = "HISTORICA"
                unit_kg.estado_logistico = "REVERSADA"
                unit_kg.saldo_id = None
                unit_kg.ubicacion_id = None
                unit_kg.recepcion_vigente_id = None
                unit_kg.version += 1
                kg_inventory_reversal = {
                    "movimiento_id": movement_kg.id,
                    "cantidad_delta_kg": amount_kg,
                }
            if is_kg:
                # KG availability has no UN plan credit to return.  Keep the
                # measured reversal and append-only audit, then finish the
                # same weighing annulment lifecycle without touching UN
                # segment/assignment quantities (which are intentionally zero
                # for KG articles).
                now = utc_now()
                manga.estado = "ANULADA"
                manga.anulada_at = now
                manga.anulada_por_id = actor.id
                manga.motivo_anulacion = reason
                manga.version += 1
                weighing.estado = "ANULADO"
                for label in manga.etiquetas:
                    if label.estado != "INVALIDADA":
                        label.estado = "INVALIDADA"
                        label.invalidada_por_id = actor.id
                        label.invalidada_at = now
                        label.motivo_invalidacion = f"Pesaje anulado: {reason}"
                pending_corrections = session.scalars(
                    select(ScmCorreccionPesajeManga).where(
                        ScmCorreccionPesajeManga.pesaje_id == weighing.id,
                        ScmCorreccionPesajeManga.estado == "PENDIENTE",
                    )
                ).all()
                for correction in pending_corrections:
                    correction.estado = "RECHAZADA"
                    correction.resolved_by_id = actor.id
                    correction.resolved_at = now
                    correction.resolution_reason = (
                        "Rechazada automaticamente por anulacion del pesaje."
                    )
                segments = session.scalars(
                    select(ScmTramoMangaTrabajo)
                    .where(ScmTramoMangaTrabajo.manga_id == manga.id)
                    .with_for_update()
                ).all()
                for segment in segments:
                    # Preserve measured boundaries and audit facts; ANULADO
                    # removes the contribution from productive projections.
                    segment.estado = "ANULADO"
                annulment = ScmAnulacionPesajeManga(
                    pesaje_id=weighing.id,
                    motivo=reason,
                    evidencia=evidence,
                    anulada_por_id=actor.id,
                    operation_id=operation.operation_id,
                    cantidad_devuelta_plan_un=Decimal("0"),
                    ot_reabierta=False,
                )
                session.add(annulment)
                session.flush()
                alert = _late_annulment_alert(
                    session,
                    actor_id=actor.id,
                    manga=manga,
                    weighing=weighing,
                    annulment=annulment,
                )
                response = {
                    "anulacion": annulment.to_dict(),
                    "manga": _serialize_manga(manga),
                    "plan": {
                        "cantidad_devuelta_un": "0.000",
                        "cantidad_asignada_un": "0.000",
                        "mangas_asignadas": 0,
                        "asignaciones": [],
                    },
                    "ot_reabierta": False,
                    "trabajo_color_reabierto": False,
                    "trabajo_color_id": (
                        str(manga.trabajo_ot_id) if manga.trabajo_ot_id else None
                    ),
                    "alertas_generadas": [str(alert.id)] if alert else [],
                    "anulacion_inventario_kg": (
                        {
                            "movimiento_id": str(kg_inventory_reversal["movimiento_id"]),
                            "cantidad_delta_kg": format(kg_inventory_reversal["cantidad_delta_kg"], "f"),
                        }
                        if kg_inventory_reversal else None
                    ),
                }
                session.add(_event(
                    "PESAJE_MANGA", weighing.id, "MANGA_WEIGHING_ANNULLED",
                    actor, operation, response,
                ))
                _complete_operation(operation, response)
                session.commit()
                return response
        if manga.tipo != "NORMAL" or manga.asignacion_id is None:
            raise ScmServiceError(
                "NORMAL_REPLACEMENT_NOT_AVAILABLE",
                "Solo un pesaje de manga normal puede devolver cupo al plan.",
                status_code=409,
            )
        quantity = Decimal(manga.cantidad_asignada_un)
        segments = session.scalars(
            select(ScmTramoMangaTrabajo)
            .where(ScmTramoMangaTrabajo.manga_id == manga.id)
            .order_by(ScmTramoMangaTrabajo.secuencia)
            .with_for_update()
        ).all()
        now = utc_now()
        plan_projections = []
        work_reopened = False
        if segments:
            for segment in segments:
                amount = (
                    Decimal(segment.cantidad_fin_un)
                    - Decimal(segment.cantidad_inicio_un)
                ).quantize(UNIT_QUANTUM)
                assignment = session.get(
                    ScmAsignacionPlanMangaOt, segment.asignacion_plan_id
                )
                if (
                    assignment is None
                    or Decimal(assignment.cantidad_asignada_un) < amount
                    or (segment.secuencia == 1 and assignment.mangas_asignadas < 1)
                ):
                    raise ScmServiceError(
                        "PLAN_ASSIGNMENT_INCONSISTENT",
                        "Los cupos por tramo no permiten anular el pesaje final.",
                        status_code=409,
                    )
                assignment.cantidad_asignada_un = (
                    Decimal(assignment.cantidad_asignada_un) - amount
                )
                if segment.secuencia == 1:
                    assignment.mangas_asignadas -= 1
                segment.trabajo.cantidad_objetivo_un = max(
                    Decimal(segment.trabajo.cantidad_objetivo_un) - amount,
                    Decimal("0"),
                )
                segment.trabajo.cantidad_confirmada_un = max(
                    Decimal(segment.trabajo.cantidad_confirmada_un)
                    - Decimal(segment.cantidad_atribuida_un or 0),
                    Decimal("0"),
                )
                segment.trabajo.version += 1
                segment.estado = "ANULADO"
                plan_projections.append({
                    "asignacion_plan_id": assignment.id,
                    "cantidad_devuelta_un": format(amount, "f"),
                    "cantidad_asignada_un": format(
                        assignment.cantidad_asignada_un, "f"
                    ),
                    "mangas_asignadas": assignment.mangas_asignadas,
                })
            assignment = session.get(
                ScmAsignacionPlanMangaOt, manga.asignacion_id
            )
        else:
            assignment = session.scalar(
                select(ScmAsignacionPlanMangaOt)
                .where(ScmAsignacionPlanMangaOt.id == manga.asignacion_id)
                .with_for_update()
            )
            if (
                assignment is None
                or Decimal(assignment.cantidad_asignada_un) < quantity
                or assignment.mangas_asignadas < 1
            ):
                raise ScmServiceError(
                    "PLAN_ASSIGNMENT_INCONSISTENT",
                    "La asignacion del plan no permite devolver el cupo.",
                    status_code=409,
                )
            assignment.cantidad_asignada_un = (
                Decimal(assignment.cantidad_asignada_un) - quantity
            )
            assignment.mangas_asignadas -= 1
            plan_projections.append({
                "asignacion_plan_id": assignment.id,
                "cantidad_devuelta_un": format(quantity, "f"),
                "cantidad_asignada_un": format(
                    assignment.cantidad_asignada_un, "f"
                ),
                "mangas_asignadas": assignment.mangas_asignadas,
            })
        if manga.trabajo is not None and not segments:
            manga.trabajo.cantidad_objetivo_un = max(
                Decimal(manga.trabajo.cantidad_objetivo_un) - quantity,
                Decimal("0"),
            )
            manga.trabajo.cantidad_confirmada_un = max(
                Decimal(manga.trabajo.cantidad_confirmada_un) - quantity,
                Decimal("0"),
            )
            work_reopened = manga.trabajo.estado == "COMPLETADO"
            if work_reopened:
                manga.trabajo.estado = "PAUSADO"
                manga.trabajo.completada_at = None
                manga.trabajo.pausada_at = now
            has_replacement_assignment = any(
                item.estado in {"PREVISTA", "ACTIVA"}
                for item in manga.trabajo.asignaciones_personal
            )
            previous_personal = manga.asignacion_personal_trabajo
            if not has_replacement_assignment and previous_personal is not None:
                session.add(ScmAsignacionPersonalTrabajoOt(
                    trabajo_ot_id=manga.trabajo.id,
                    trabajador_id=previous_personal.trabajador_id,
                    estado="PREVISTA",
                    asignada_por_id=actor.id,
                    motivo="Reposicion requerida por anulacion de pesaje",
                ))
            manga.trabajo.version += 1
        ot_reopened = not segments and manga.ot.estado == "CERRADA"
        if ot_reopened:
            manga.ot.estado = "EN_EJECUCION"
            manga.ot.cerrada_at = None
            manga.ot.version += 1
        elif work_reopened:
            _recompute_parent_state(session, manga.trabajo)
        manga.estado = "ANULADA"
        manga.anulada_at = now
        manga.anulada_por_id = actor.id
        manga.motivo_anulacion = reason
        manga.version += 1
        weighing.estado = "ANULADO"
        for label in manga.etiquetas:
            if label.estado != "INVALIDADA":
                label.estado = "INVALIDADA"
                label.invalidada_por_id = actor.id
                label.invalidada_at = now
                label.motivo_invalidacion = f"Pesaje anulado: {reason}"
        pending_corrections = session.scalars(
            select(ScmCorreccionPesajeManga).where(
                ScmCorreccionPesajeManga.pesaje_id == weighing.id,
                ScmCorreccionPesajeManga.estado == "PENDIENTE",
            )
        ).all()
        for correction in pending_corrections:
            correction.estado = "RECHAZADA"
            correction.resolved_by_id = actor.id
            correction.resolved_at = now
            correction.resolution_reason = "Rechazada automaticamente por anulacion del pesaje."
        annulment = ScmAnulacionPesajeManga(
            pesaje_id=weighing.id,
            motivo=reason,
            evidencia=evidence,
            anulada_por_id=actor.id,
            operation_id=operation.operation_id,
            cantidad_devuelta_plan_un=quantity,
            ot_reabierta=ot_reopened,
        )
        session.add(annulment)
        session.flush()
        alert = _late_annulment_alert(
            session,
            actor_id=actor.id,
            manga=manga,
            weighing=weighing,
            annulment=annulment,
        )
        response = {
            "anulacion": annulment.to_dict(),
            "manga": _serialize_manga(manga),
            "plan": {
                "cantidad_devuelta_un": format(quantity, "f"),
                "cantidad_asignada_un": format(assignment.cantidad_asignada_un, "f"),
                "mangas_asignadas": assignment.mangas_asignadas,
                "asignaciones": plan_projections,
            },
            "ot_reabierta": ot_reopened,
            "trabajo_color_reabierto": work_reopened,
            "trabajo_color_id": (
                str(manga.trabajo_ot_id) if manga.trabajo_ot_id else None
            ),
            "alertas_generadas": [str(alert.id)] if alert else [],
            "anulacion_inventario_kg": (
                {
                    "movimiento_id": str(kg_inventory_reversal["movimiento_id"]),
                    "cantidad_delta_kg": format(kg_inventory_reversal["cantidad_delta_kg"], "f"),
                }
                if kg_inventory_reversal else None
            ),
        }
        session.add(_event(
            "PESAJE_MANGA", weighing.id, "MANGA_WEIGHING_ANNULLED",
            actor, operation, response,
        ))
        _complete_operation(operation, response)
        session.commit()
        return response
    except Exception:
        session.rollback()
        raise


def get_operation_result(session, *, operation_id):
    operation = session.get(ScmOperacion, operation_id)
    if operation is None or operation.response_json is None:
        raise ScmServiceError(
            "OPERATION_NOT_FOUND",
            "La operacion no existe o aun no tiene resultado.",
            status_code=404,
        )
    return {
        "operation_id": str(operation.operation_id),
        "status": operation.estado_http,
        "response": operation.response_json,
    }


def get_label_print_payload(session, *, label_id):
    label = session.scalar(
        select(ScmEtiquetaManga).where(
            ScmEtiquetaManga.public_id == label_id
        )
    )
    if label is None:
        raise ScmServiceError(
            "LABEL_NOT_FOUND", "La etiqueta no existe.", status_code=404
        )
    if label.manga is not None and label.manga.estado == "ANULADA":
        raise ScmServiceError(
            "MANGA_ANULADA",
            "La manga fue anulada y no puede utilizarse.",
            status_code=409,
        )
    if label.estado == "INVALIDADA":
        raise ScmServiceError(
            "LABEL_INVALIDATED",
            "La etiqueta fue invalidada.",
            status_code=409,
        )
    return _serialize_label(label)


def _effective_projection(weighing):
    applied = (
        ScmCorreccionPesajeManga.query.filter_by(
            pesaje_id=weighing.id,
            estado="APLICADA",
        )
        .order_by(ScmCorreccionPesajeManga.id.desc())
        .first()
    )
    if applied is not None:
        return dict(applied.result_projection_json)
    weighed_at = weighing.pesada_at
    if weighed_at.tzinfo is None:
        # SQLite strips the offset from timezone-aware DateTime values.
        # The weighing snapshot keeps the operational timezone needed to
        # recover an unambiguous value without weakening API validation.
        weighed_at = weighed_at.replace(
            tzinfo=ZoneInfo(weighing.timezone_snapshot)
        )
    return {
        "peso_bruto_kg": format(weighing.peso_bruto_kg, "f"),
        "tara_kg": format(weighing.tara_kg, "f"),
        "peso_fisico_neto_kg": format(
            weighing.peso_fisico_neto_kg, "f"
        ),
        "cantidad_confirmada": format(
            weighing.cantidad_confirmada, "f"
        ),
        "kg_produccion_ot": format(weighing.kg_produccion_ot, "f"),
        "pesada_at": weighed_at.isoformat(),
        "fecha_local_pesaje": weighing.fecha_local_pesaje.isoformat(),
        "dias_desfase_operativo": weighing.dias_desfase_operativo,
        "alerta_fecha": weighing.alerta_fecha,
    }


def _ensure_operational_order_mutable(manga):
    operation_order = (
        manga.trabajo.orden_operacion
        if manga.trabajo is not None
        else manga.ot.orden_operacion
    )
    if operation_order is not None and operation_order.estado == "CERRADA":
        raise ScmServiceError(
            "OPERATION_REOPEN_REQUIRED",
            "La orden operativa ya fue cerrada. Reábrala de forma "
            "controlada antes de corregir o anular el pesaje.",
            status_code=409,
            details={
                "orden_operacion_id": str(operation_order.id),
                "codigo": operation_order.codigo,
            },
        )


def _reopen_kg_control_close(
    session, *, actor, manga, article, operation, reason, evidence, version
):
    """Reopen a KG close sourced from a measured control, not a pesaje."""
    if article is None or article.unidad_inventario != "KG":
        raise ScmServiceError(
            "WEIGHING_NOT_ACTIVE",
            "La manga no tiene un pesaje final vigente para reabrir.",
            status_code=409,
        )
    if manga.estado != "PENDIENTE_RECEPCION_ALMACEN":
        raise ScmServiceError(
            "MANGA_REOPEN_NOT_AVAILABLE",
            "La manga no posee un cierre KG desde control vigente.",
            status_code=409,
        )
    segments = session.scalars(
        select(ScmTramoMangaTrabajo)
        .where(ScmTramoMangaTrabajo.manga_id == manga.id)
        .order_by(ScmTramoMangaTrabajo.secuencia)
        .with_for_update()
    ).all()
    current_segment = segments[-1] if segments else None
    if (
        current_segment is None
        or current_segment.estado != "CERRADO"
        or current_segment.calidad_evidencia_kg != "MEDIDA_DIRECTA_CIERRE_CONTROL"
    ):
        raise ScmServiceError(
            "MANGA_REOPEN_NOT_AVAILABLE",
            "El cierre no proviene de un control KG medido vigente.",
            status_code=409,
        )
    control = session.scalar(
        select(ScmControlPesoManga)
        .where(
            ScmControlPesoManga.manga_id == manga.id,
            ScmControlPesoManga.id == current_segment.controles_peso[-1].id,
            ScmControlPesoManga.unidad_evidencia == "KG",
        )
        .with_for_update()
    ) if current_segment.controles_peso else None
    if control is None:
        control = session.scalar(
            select(ScmControlPesoManga)
            .where(
                ScmControlPesoManga.manga_id == manga.id,
                ScmControlPesoManga.unidad_evidencia == "KG",
            )
            .order_by(ScmControlPesoManga.pesado_at.desc(), ScmControlPesoManga.id.desc())
            .with_for_update()
        )
    if control is None:
        raise ScmServiceError(
            "KG_CONTROL_REQUIRED",
            "No existe un control KG medido para reabrir.",
            status_code=409,
        )
    base = Decimal(control.peso_neto_kg).quantize(KG_QUANTUM)
    if Decimal(current_segment.cantidad_fin_kg or 0).quantize(KG_QUANTUM) != base:
        raise ScmServiceError(
            "MANGA_REOPEN_NOT_AVAILABLE",
            "El cierre y el control fuente no concilian.",
            status_code=409,
        )

    existence = session.scalar(
        select(ScmExistenciaMangaKg)
        .where(
            ScmExistenciaMangaKg.manga_id == manga.id,
            ScmExistenciaMangaKg.estado_logistico != "REVERSADA",
        )
        .with_for_update()
    )
    unit = None
    if existence is not None and existence.unidad_fisica_kg_id is not None:
        unit = session.scalar(
            select(ScmUnidadFisicaKg)
            .where(ScmUnidadFisicaKg.id == existence.unidad_fisica_kg_id)
            .with_for_update()
        )
    if existence is None or unit is None:
        raise ScmServiceError(
            "KG_REOPEN_NOT_AVAILABLE",
            "La existencia KG canónica no está disponible para reabrir.",
            status_code=409,
        )
    downstream = (
        existence.estado_logistico != "DISPONIBLE_PRODUCCION"
        or existence.cantidad_reservada_kg != 0
        or unit.estado != "ACTIVA"
        or unit.estado_logistico != "DISPONIBLE_PRODUCCION"
        or unit.saldo_id is None
        or unit.ubicacion_id is None
        or session.scalar(select(ScmReservaUnidadKg.id).where(
            ScmReservaUnidadKg.unidad_id == unit.id,
            ScmReservaUnidadKg.estado == "ACTIVA",
        )) is not None
        or session.scalar(select(ScmRetiroArmadoKgItem.id).where(
            ScmRetiroArmadoKgItem.unidad_id == unit.id,
        )) is not None
        or session.scalar(select(ScmMedicionUnidadKg.id).where(
            ScmMedicionUnidadKg.unidad_id == unit.id,
        )) is not None
        or session.scalar(select(ScmDivisionUnidadKg.id).where(
            ScmDivisionUnidadKg.padre_id == unit.id,
        )) is not None
    )
    if downstream:
        raise ScmServiceError(
            "KG_REOPEN_DOWNSTREAM_REQUIRED",
            "La existencia KG tiene reserva, retiro, división o custodia posterior; primero debe resolverse ese flujo.",
            status_code=409,
        )
    work = effective_work(manga)
    personal = effective_assignment(manga)
    plan = effective_plan_assignment(manga)
    if work is None or personal is None or plan is None or work.estado not in {"EN_EJECUCION", "PAUSADO"}:
        raise ScmServiceError(
            "MANGA_REOPEN_NOT_AVAILABLE",
            "El Trabajo y el responsable deben seguir habilitados para continuar la manga.",
            status_code=409,
        )
    next_segment = ScmTramoMangaTrabajo(
        manga=manga,
        trabajo=work,
        asignacion_personal_trabajo=personal,
        asignacion_plan_id=plan.id,
        secuencia=current_segment.secuencia + 1,
        estado="ACTIVO",
        cantidad_inicio_un=Decimal("0"),
        cantidad_atribuida_un=Decimal("0"),
        cantidad_inicio_kg=base,
        cantidad_atribuida_kg=Decimal("0"),
        iniciada_at=control.pesado_at,
        created_by_id=actor.id,
        operation_id=operation.operation_id,
    )
    session.add(next_segment)
    existence.estado_logistico = "EN_PRODUCCION"
    existence.estado_calidad = "SIN_CONTROL"
    existence.atributo_proceso = "PROCESO"
    existence.version += 1
    unit.estado_logistico = "EN_PRODUCCION"
    unit.estado_calidad = "SIN_CONTROL"
    unit.atributo_proceso = "PROCESO"
    unit.version += 1
    manga.estado = "EN_LLENADO"
    manga.version += 1
    session.flush()
    reopening = ScmReaperturaControlPesoKg(
        manga=manga,
        control=control,
        peso_base_neto_kg=base,
        motivo=reason,
        evidencia=evidence,
        reabierta_por_id=actor.id,
        reabierta_at=utc_now(),
        operation_id=operation.operation_id,
    )
    session.add(reopening)
    session.flush()
    response = {
        "manga": _serialize_manga(manga),
        "pesaje_invalidado": None,
        "control_fuente": control.to_dict(),
        "reapertura": reopening.to_dict(),
        "postetiquetas_invalidadas": [],
        "linea_base": {
            "fuente": "CONTROL_PESO",
            "peso_neto_kg": format(base, "f"),
            "control_id": str(control.public_id),
        },
        "idempotent_replay": False,
    }
    session.add(_event(
        "MANGA", manga.id, "MANGA_REOPENED_FOR_CONTINUED_FILLING_FROM_CONTROL",
        actor, operation, response,
    ))
    _complete_operation(operation, response)
    session.commit()
    return response


def _assert_kg_reopen_downstream_clear(session, manga_id):
    """Lock and validate the canonical KG identity before reopening it."""
    existence = session.scalar(
        select(ScmExistenciaMangaKg)
        .where(
            ScmExistenciaMangaKg.manga_id == manga_id,
            ScmExistenciaMangaKg.estado_logistico != "REVERSADA",
        )
        .with_for_update()
    )
    if existence is None or existence.unidad_fisica_kg_id is None:
        return None
    unit = session.scalar(
        select(ScmUnidadFisicaKg)
        .where(ScmUnidadFisicaKg.id == existence.unidad_fisica_kg_id)
        .with_for_update()
    )
    blocked = (
        existence.estado_logistico != "DISPONIBLE_PRODUCCION"
        or existence.cantidad_reservada_kg != 0
        or unit is None
        or unit.estado != "ACTIVA"
        or unit.estado_logistico != "DISPONIBLE_PRODUCCION"
        or unit.saldo_id is None
        or unit.ubicacion_id is None
        or session.scalar(select(ScmReservaUnidadKg.id).where(
            ScmReservaUnidadKg.unidad_id == unit.id,
            ScmReservaUnidadKg.estado == "ACTIVA",
        )) is not None
        or session.scalar(select(ScmRetiroArmadoKgItem.id).where(
            ScmRetiroArmadoKgItem.unidad_id == unit.id,
        )) is not None
        or session.scalar(select(ScmMedicionUnidadKg.id).where(
            ScmMedicionUnidadKg.unidad_id == unit.id,
        )) is not None
        or session.scalar(select(ScmDivisionUnidadKg.id).where(
            ScmDivisionUnidadKg.padre_id == unit.id,
        )) is not None
    )
    if blocked:
        raise ScmServiceError(
            "KG_REOPEN_DOWNSTREAM_REQUIRED",
            "La identidad KG tiene reserva, retiro, división o custodia posterior; primero debe resolverse ese flujo.",
            status_code=409,
        )
    return existence, unit


def reopen_manga_after_accidental_close(
    session, *, actor_id, manga_id, operation_id, data
):
    """Invalidate one final while preserving the physical manga and its history."""
    reject_unknown_fields(
        data,
        allowed={"version", "motivo", "evidencia", "tipo_reapertura"},
    )
    actor = load_actor(session, actor_id, capability="MANGA_REABRIR")
    version = expected_version(data.get("version"))
    reason = required_text(data.get("motivo"), field="motivo", max_length=500)
    evidence = str(data.get("evidencia") or "").strip()[:500] or None
    reopening_type = str(
        data.get("tipo_reapertura") or "CIERRE_ACCIDENTAL"
    ).strip().upper()
    if reopening_type not in {"CIERRE_ACCIDENTAL", "CONTINUAR_LLENADO"}:
        raise ScmServiceError(
            "INVALID_REOPENING_TYPE",
            "tipo_reapertura debe ser CIERRE_ACCIDENTAL o CONTINUAR_LLENADO.",
            status_code=422,
        )
    command = {"version": version, "motivo": reason, "evidencia": evidence}
    if "tipo_reapertura" in data:
        command["tipo_reapertura"] = reopening_type
    endpoint = f"/mangas/{manga_id}/reabrir"
    operation, replay = _reserve_operation(
        session, operation_id, endpoint, actor, command
    )
    if replay is not None:
        return replay

    acquire_kg_productive_write_lock(session)
    try:
        article, manga = _lock_manga_inventory_authority(
            session, manga_public_id=manga_id
        )
        if manga is None:
            raise ScmServiceError(
                "MANGA_NOT_FOUND", "La manga no existe.", status_code=404
            )
        if manga.version != version:
            raise ScmServiceError(
                "MANGA_VERSION_CONFLICT",
                "La manga cambió. Actualice y revise su estado antes de reabrir.",
                status_code=409,
                details={"version_actual": manga.version},
            )
        _ensure_operational_order_mutable(manga)
        if manga.ot.tipo_ot != "FABRICACION" or manga.tipo != "NORMAL":
            raise ScmServiceError(
                "MANGA_REOPEN_NOT_AVAILABLE",
                "Este corte solo permite reabrir mangas normales de Fabricación.",
                status_code=409,
            )
        weighing = session.scalar(
            select(ScmPesajeManga)
            .where(
                ScmPesajeManga.manga_id == manga.id,
                ScmPesajeManga.estado == "VIGENTE",
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if weighing is None:
            if reopening_type == "CONTINUAR_LLENADO":
                return _reopen_kg_control_close(
                    session,
                    actor=actor,
                    manga=manga,
                    article=article,
                    operation=operation,
                    reason=reason,
                    evidence=evidence,
                    version=version,
                )
            raise ScmServiceError(
                "WEIGHING_NOT_ACTIVE",
                "La manga no tiene un pesaje final vigente para reabrir.",
                status_code=409,
            )
        _reject_active_kg_receipt(session, manga.id)
        existence = session.scalar(
            select(ScmExistenciaManga)
            .where(
                ScmExistenciaManga.manga_id == manga.id,
                ScmExistenciaManga.estado_logistico != "REVERSADA",
            )
            .with_for_update()
        )
        if existence is not None:
            raise ScmServiceError(
                "RECEIPT_REVERSAL_REQUIRED",
                "La manga ya ingresó a Almacén; primero debe aprobarse la reversa de recepción.",
                status_code=409,
                details={"existencia_id": str(existence.id)},
            )
        if manga.estado not in {
            "PESADA", "ETIQUETADA_FINAL", "PENDIENTE_RECEPCION_ALMACEN"
        }:
            raise ScmServiceError(
                "MANGA_REOPEN_NOT_AVAILABLE",
                "La manga no posee un cierre vigente que pueda reabrirse.",
                status_code=409,
            )

        is_kg = article is not None and article.unidad_inventario == "KG"
        if (
            not is_kg
            and weighing.fuente_cantidad != "PLAN_CONFIRMADO_POR_PESAJE"
        ):
            raise ScmServiceError(
                "MANGA_REOPEN_NOT_AVAILABLE",
                "El cierre no es normal; use la recuperación supervisada de su origen.",
                status_code=409,
            )
        if is_kg:
            _assert_kg_reopen_downstream_clear(session, manga.id)
        segments = session.scalars(
            select(ScmTramoMangaTrabajo)
            .where(ScmTramoMangaTrabajo.manga_id == manga.id)
            .order_by(ScmTramoMangaTrabajo.secuencia)
            .with_for_update()
        ).all()
        current_segment = segments[-1] if segments else None
        current_work = effective_work(manga)
        current_personal = effective_assignment(manga)
        current_plan = effective_plan_assignment(manga)
        if (
            current_work is None
            or current_personal is None
            or current_plan is None
            or current_work.estado not in {"EN_EJECUCION", "PAUSADO"}
        ):
            raise ScmServiceError(
                "MANGA_REOPEN_NOT_AVAILABLE",
                "El Trabajo y su maquinista deben seguir habilitados para continuar la manga.",
                status_code=409,
            )

        if segments:
            if (
                current_segment.estado != "CERRADO"
                or current_segment.motivo_cierre != "PESAJE_FINAL"
            ):
                raise ScmServiceError(
                    "MANGA_REOPEN_NOT_AVAILABLE",
                    "El último tramo no corresponde al cierre final vigente.",
                    status_code=409,
                )
            for segment in segments:
                attributed = Decimal(
                    segment.cantidad_atribuida_un or 0
                ).quantize(UNIT_QUANTUM)
                confirmed = Decimal(
                    segment.trabajo.cantidad_confirmada_un or 0
                ).quantize(UNIT_QUANTUM)
                if attributed > confirmed:
                    raise ScmServiceError(
                        "CONTINUITY_ATTRIBUTION_MISMATCH",
                        "La atribución vigente no permite invalidar el cierre de forma segura.",
                        status_code=409,
                    )
                if attributed:
                    segment.trabajo.cantidad_confirmada_un = confirmed - attributed
                    segment.trabajo.version += 1
                segment.cantidad_atribuida_un = Decimal("0.000")
            current_segment.estado = "ACTIVO"
            current_segment.cantidad_fin_un = None
            current_segment.cerrada_at = None
            current_segment.motivo_cierre = None
        else:
            quantity = Decimal(weighing.cantidad_confirmada).quantize(UNIT_QUANTUM)
            confirmed = Decimal(
                current_work.cantidad_confirmada_un or 0
            ).quantize(UNIT_QUANTUM)
            if quantity > confirmed:
                raise ScmServiceError(
                    "PLAN_ASSIGNMENT_INCONSISTENT",
                    "El Trabajo no permite invalidar la cantidad del cierre.",
                    status_code=409,
                )
            current_work.cantidad_confirmada_un = confirmed - quantity
            current_work.version += 1
            current_segment = ScmTramoMangaTrabajo(
                manga=manga,
                trabajo=current_work,
                asignacion_personal_trabajo=current_personal,
                asignacion_plan_id=current_plan.id,
                secuencia=1,
                estado="ACTIVO",
                cantidad_inicio_un=Decimal("0.000"),
                cantidad_atribuida_un=Decimal("0.000"),
                iniciada_at=current_personal.iniciada_at or current_work.iniciada_at,
                created_by_id=actor.id,
                operation_id=operation.operation_id,
            )
            session.add(current_segment)

        invalidated_labels = []
        now = utc_now()
        for label in manga.etiquetas:
            if label.tipo == "POSTPESAJE" and label.estado != "INVALIDADA":
                label.estado = "INVALIDADA"
                label.invalidada_por_id = actor.id
                label.invalidada_at = now
                label.motivo_invalidacion = f"Manga reabierta: {reason}"
                invalidated_labels.append(str(label.public_id))
        pending_corrections = session.scalars(
            select(ScmCorreccionPesajeManga).where(
                ScmCorreccionPesajeManga.pesaje_id == weighing.id,
                ScmCorreccionPesajeManga.estado == "PENDIENTE",
            )
        ).all()
        for correction in pending_corrections:
            correction.estado = "RECHAZADA"
            correction.resolved_by_id = actor.id
            correction.resolved_at = now
            correction.resolution_reason = (
                "Rechazada automáticamente por reapertura de la manga."
            )

        weighing.estado = "REABIERTO"
        # A production KG existence follows the reopened manga back into the
        # filling state.  This preserves the withdrawal guard and avoids
        # leaving a stale DISPONIBLE_PRODUCCION identity while a new control
        # is still pending.
        kg_existence_reopen = session.scalar(
            select(ScmExistenciaMangaKg)
            .where(
                ScmExistenciaMangaKg.manga_id == manga.id,
                ScmExistenciaMangaKg.estado_logistico != "REVERSADA",
            )
            .with_for_update()
        )
        if kg_existence_reopen is not None:
            kg_existence_reopen.estado_logistico = "EN_PRODUCCION"
            kg_existence_reopen.estado_calidad = "SIN_CONTROL"
            kg_existence_reopen.atributo_proceso = "PROCESO"
            kg_existence_reopen.version += 1
            if kg_existence_reopen.unidad_fisica_kg_id:
                kg_unit_reopen = session.scalar(
                    select(ScmUnidadFisicaKg)
                    .where(ScmUnidadFisicaKg.id == kg_existence_reopen.unidad_fisica_kg_id)
                    .with_for_update()
                )
                if kg_unit_reopen is not None:
                    kg_unit_reopen.estado_logistico = "EN_PRODUCCION"
                    kg_unit_reopen.estado_calidad = "SIN_CONTROL"
                    kg_unit_reopen.atributo_proceso = "PROCESO"
                    kg_unit_reopen.version += 1
        manga.estado = "EN_LLENADO"
        manga.cantidad_confirmada_un = None
        manga.cantidad_contenida_un = None
        manga.version += 1
        effective_weight = _effective_projection(weighing)
        effective_base_kg = Decimal(
            str(effective_weight["peso_fisico_neto_kg"])
        ).quantize(KG_QUANTUM)
        reopening = ScmReaperturaManga(
            manga=manga,
            pesaje=weighing,
            motivo=reason,
            evidencia=evidence,
            tipo_reapertura=reopening_type,
            peso_base_neto_kg=(
                effective_base_kg
                if reopening_type == "CONTINUAR_LLENADO" else None
            ),
            reabierta_por_id=actor.id,
            reabierta_at=now,
            operation_id=operation.operation_id,
        )
        session.add(reopening)
        session.flush()

        response = {
            "manga": _serialize_manga(manga),
            "pesaje_invalidado": weighing.to_dict(),
            "reapertura": reopening.to_dict(),
            "postetiquetas_invalidadas": invalidated_labels,
            "idempotent_replay": False,
        }
        session.add(_event(
            "MANGA",
            manga.id,
            (
                "MANGA_REOPENED_FOR_CONTINUED_FILLING"
                if reopening_type == "CONTINUAR_LLENADO"
                else "MANGA_REOPENED_AFTER_ACCIDENTAL_CLOSE"
            ),
            actor,
            operation,
            response,
        ))
        _complete_operation(operation, response)
        session.commit()
        return response
    except Exception:
        session.rollback()
        raise


def get_manga_weighing(session, *, actor_id, manga_id):
    load_actor(session, actor_id, capability="MANGA_PESAJE_VER")
    manga = session.scalar(
        select(ScmManga).where(ScmManga.public_id == manga_id)
    )
    if manga is None:
        regularized = get_regularized_final_weighing(session, manga_id)
        if regularized is not None:
            return regularized
        raise ScmServiceError(
            "MANGA_NOT_FOUND", "La manga no existe.", status_code=404
        )
    weighings = ScmPesajeManga.query.filter_by(
        manga_id=manga.id
    ).order_by(ScmPesajeManga.id).all()
    active_weighing = next(
        (item for item in reversed(weighings) if item.estado == "VIGENTE"),
        None,
    )
    weighing = active_weighing or (weighings[-1] if weighings else None)
    current_source = current_postpesaje_source(session, manga)
    corrections = []
    if weighing is not None:
        corrections = (
            ScmCorreccionPesajeManga.query.filter_by(
                pesaje_id=weighing.id
            )
            .order_by(ScmCorreccionPesajeManga.id)
            .all()
        )
    return {
        "manga_id": str(manga.public_id),
        "manga_codigo": manga.codigo,
        "manga_version": manga.version,
        "estado_manga": manga.estado,
        "estado_inventario": "NO_INGRESADA",
        "ubicacion_id": None,
        "original": weighing.to_dict() if weighing else None,
        "anulacion": (
            weighing.anulacion.to_dict()
            if weighing and weighing.anulacion else None
        ),
        "reapertura": (
            weighing.reapertura.to_dict()
            if weighing and weighing.reapertura else None
        ),
        "vigente": (
            _effective_projection(active_weighing)
            if active_weighing is not None else None
        ),
        "current_source": current_source,
        "historial": [
            {
                "pesaje": item.to_dict(),
                "anulacion": item.anulacion.to_dict() if item.anulacion else None,
                "reapertura": item.reapertura.to_dict() if item.reapertura else None,
            }
            for item in weighings
        ],
        "correcciones": [item.to_dict() for item in corrections],
        "correccion_asignacion": (
            manga.correccion_asignacion.to_dict()
            if manga.correccion_asignacion else None
        ),
        "etiquetas_postpesaje": [
            _serialize_label(label)
            for label in manga.etiquetas
            if label.tipo == "POSTPESAJE"
        ],
    }


def request_weighing_correction(
    session, *, actor_id, weighing_id, operation_id, data
):
    actor = load_actor(
        session, actor_id, capability="PESAJE_CORRECCION_SOLICITAR"
    )
    endpoint = f"/pesajes/{weighing_id}/correcciones"
    operation, replay = _reserve_operation(
        session, operation_id, endpoint, actor, data
    )
    if replay is not None:
        return replay
    acquire_kg_productive_write_lock(session)
    try:
        weighing = session.scalar(
            select(ScmPesajeManga).where(
                ScmPesajeManga.public_id == weighing_id
            )
        )
        if weighing is None:
            raise ScmServiceError(
                "WEIGHING_NOT_FOUND",
                "El pesaje SCM no existe.",
                status_code=404,
            )
        _article, manga = _lock_manga_inventory_authority(
            session, manga_id=weighing.manga_id
        )
        if session.scalar(select(ScmCorreccionAsignacionManga.id).where(
            ScmCorreccionAsignacionManga.manga_id == manga.id
        )) is not None:
            raise ScmServiceError(
                "MANGA_ASSIGNMENT_ALREADY_CORRECTED",
                "La manga ya fue reatribuida; no admite una nueva correccion de pesaje.",
                status_code=409,
            )
        weighing = session.scalar(
            select(ScmPesajeManga)
            .where(ScmPesajeManga.id == weighing.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        _ensure_operational_order_mutable(manga)
        _reject_active_kg_receipt(session, manga.id)
        proposed = data.get("proposed")
        if (
            weighing.estado != "VIGENTE"
            or weighing.anulacion is not None
            or weighing.manga.estado == "ANULADA"
        ):
            raise ScmServiceError(
                "WEIGHING_ANNULLED",
                "Un pesaje anulado no admite correcciones.",
                status_code=409,
            )
        if not isinstance(proposed, dict) or not proposed:
            raise ScmServiceError(
                "CORRECTION_CHANGES_REQUIRED",
                "La correccion requiere al menos un valor propuesto.",
                status_code=400,
            )
        if (
            "cantidad_confirmada" in proposed
            and weighing.manga.tramos_trabajo
        ):
            raise ScmServiceError(
                "CONTINUITY_QUANTITY_CORRECTION_REQUIRES_BOUNDARY_FLOW",
                "La cantidad de una manga continuada se corrige mediante el flujo de fronteras; este formulario solo puede corregir peso o fecha.",
                status_code=409,
            )
        allowed = {
            "peso_bruto_kg",
            "tara_kg",
            "cantidad_confirmada",
            "pesada_at",
        }
        unknown = sorted(set(proposed) - allowed)
        if unknown:
            raise ScmServiceError(
                "UNKNOWN_FIELDS",
                "La correccion contiene campos no permitidos.",
                status_code=400,
                details={"fields": unknown},
            )
        normalized = {}
        if "peso_bruto_kg" in proposed:
            normalized["peso_bruto_kg"] = format(
                _kg(proposed["peso_bruto_kg"], "peso_bruto_kg"), "f"
            )
        if "tara_kg" in proposed:
            normalized["tara_kg"] = format(
                _kg(proposed["tara_kg"], "tara_kg", allow_zero=True), "f"
            )
        if "cantidad_confirmada" in proposed:
            normalized["cantidad_confirmada"] = format(
                _kg(
                    proposed["cantidad_confirmada"],
                    "cantidad_confirmada",
                ),
                "f",
            )
        if "pesada_at" in proposed:
            normalized["pesada_at"] = _aware_datetime(
                proposed["pesada_at"]
            ).isoformat()
        reason = required_text(
            data.get("motivo"), field="motivo", max_length=500
        )
        evidence = (data.get("evidencia") or "").strip()[:500] or None
        correction = ScmCorreccionPesajeManga(
            pesaje_id=weighing.id,
            proposed_json=normalized,
            reason=reason,
            evidence_reference=evidence,
            requested_by_id=actor.id,
            request_operation_id=operation.operation_id,
        )
        session.add(correction)
        session.flush()
        response = {"correction": correction.to_dict()}
        session.add(_event(
            "PESAJE_MANGA",
            weighing.id,
            "WEIGHING_CORRECTION_REQUESTED",
            actor,
            operation,
            response,
        ))
        _complete_operation(operation, response)
        session.commit()
        return response
    except Exception:
        session.rollback()
        raise


def approve_weighing_correction(
    session, *, actor_id, correction_id, operation_id, data
):
    actor = load_actor(
        session, actor_id, capability="PESAJE_CORRECCION_APROBAR"
    )
    endpoint = f"/correcciones-pesaje/{correction_id}/aprobar"
    operation, replay = _reserve_operation(
        session, operation_id, endpoint, actor, data
    )
    if replay is not None:
        return replay
    acquire_kg_productive_write_lock(session)
    try:
        correction = session.scalar(
            select(ScmCorreccionPesajeManga)
            .where(ScmCorreccionPesajeManga.public_id == correction_id)
        )
        if correction is None:
            raise ScmServiceError(
                "CORRECTION_NOT_FOUND",
                "La correccion no existe.",
                status_code=404,
            )
        weighing_probe = session.get(ScmPesajeManga, correction.pesaje_id)
        if weighing_probe is None:
            raise ScmServiceError(
                "WEIGHING_NOT_FOUND", "El pesaje SCM no existe.", status_code=404
            )
        article, manga = _lock_manga_inventory_authority(
            session, manga_id=weighing_probe.manga_id
        )
        if session.scalar(select(ScmCorreccionAsignacionManga.id).where(
            ScmCorreccionAsignacionManga.manga_id == manga.id
        )) is not None:
            raise ScmServiceError(
                "MANGA_ASSIGNMENT_ALREADY_CORRECTED",
                "La manga ya fue reatribuida; la correccion de pesaje no puede aprobarse.",
                status_code=409,
            )
        is_kg = article is not None and article.unidad_inventario == "KG"
        weighing = session.scalar(
            select(ScmPesajeManga)
            .where(ScmPesajeManga.id == weighing_probe.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        correction = session.scalar(
            select(ScmCorreccionPesajeManga)
            .where(ScmCorreccionPesajeManga.id == correction.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if correction.estado != "PENDIENTE":
            raise ScmServiceError(
                "CORRECTION_ALREADY_RESOLVED",
                "La correccion ya fue resuelta.",
                status_code=409,
            )
        _ensure_operational_order_mutable(manga)
        _reject_active_kg_receipt(session, manga.id)
        current = _effective_projection(weighing)
        previous_manga_quantity = Decimal(
            manga.cantidad_confirmada_un or current["cantidad_confirmada"]
        )
        proposed = correction.proposed_json
        if "cantidad_confirmada" in proposed and manga.tramos_trabajo:
            raise ScmServiceError(
                "CONTINUITY_QUANTITY_CORRECTION_REQUIRES_BOUNDARY_FLOW",
                "La cantidad de una manga continuada no puede redistribuirse desde esta aprobacion.",
                status_code=409,
            )
        if (
            weighing.estado != "VIGENTE"
            or weighing.anulacion is not None
            or manga.estado == "ANULADA"
        ):
            raise ScmServiceError(
                "WEIGHING_ANNULLED",
                "Un pesaje anulado no admite correcciones.",
                status_code=409,
            )
        gross = _kg(
            proposed.get("peso_bruto_kg", current["peso_bruto_kg"]),
            "peso_bruto_kg",
        )
        tare = _kg(
            proposed.get("tara_kg", current["tara_kg"]),
            "tara_kg",
            allow_zero=True,
        )
        net = (gross - tare).quantize(KG_QUANTUM)
        if net <= 0:
            raise ScmServiceError(
                "INVALID_TARE",
                "La tara corregida debe ser menor que el bruto.",
                status_code=422,
            )
        _assert_final_weight_cumulative(session, manga, net)
        quantity = _kg(
            proposed.get(
                "cantidad_confirmada", current["cantidad_confirmada"]
            ),
            "cantidad_confirmada",
            allow_zero=is_kg,
        )
        # Resolve this before invalidating the current POSTPESAJE label: its
        # frozen payload is the reliable local-time snapshot for a correction
        # that changes only weight, including SQLite rows whose offset was
        # discarded on read.
        weighed_at = _aware_datetime(
            _correction_label_timestamp(manga, current, proposed)
        )
        local_date = weighed_at.astimezone(
            ZoneInfo(weighing.timezone_snapshot)
        ).date()
        drift = (local_date - manga.ot.fecha).days
        if drift < 0:
            raise ScmServiceError(
                "OPERATIONAL_DATE_IN_FUTURE",
                "La correccion no puede quedar antes de la fecha OT.",
                status_code=422,
            )
        production_kg = (
            net if is_kg else (
                quantity * Decimal(manga.peso_unitario_snapshot_g) / 1000
            )
        ).quantize(KG_QUANTUM)
        projection = {
            "peso_bruto_kg": format(gross, "f"),
            "tara_kg": format(tare, "f"),
            "peso_fisico_neto_kg": format(net, "f"),
            "cantidad_confirmada": format(quantity, "f"),
            "kg_produccion_ot": format(production_kg, "f"),
            "pesada_at": weighed_at.isoformat(),
            "fecha_local_pesaje": local_date.isoformat(),
            "dias_desfase_operativo": drift,
            "alerta_fecha": drift > 1,
        }
        kg_inventory_adjustment = None
        kg_existence = _active_kg_existence(session, manga.id)
        if kg_existence is not None and kg_existence.estado_logistico != "RECIBIDA_ALMACEN":
            from app.services.scm_kg_production_service import sync_kg_production_inventory
            kg_inventory_adjustment = sync_kg_production_inventory(
                session,
                actor_id=actor.id,
                manga=manga,
                net_kg=net,
                operation_id=operation.operation_id,
                source_type="PESAJE_FINAL",
                source_id=weighing.public_id,
                source_at=weighed_at,
                correction_id=correction.public_id,
                final=True,
            )
        existence = session.scalar(
            select(ScmExistenciaManga)
            .where(
                ScmExistenciaManga.manga_id == manga.id,
                ScmExistenciaManga.estado_logistico == "RECIBIDA_ALMACEN",
            )
            .with_for_update()
        )
        inventory_adjustment = None
        if existence is not None:
            balance = session.scalar(
                select(ScmSaldoInventario)
                .where(ScmSaldoInventario.id == existence.saldo_id)
                .with_for_update()
            )
            previous_quantity = Decimal(existence.cantidad_fisica)
            quantity_delta = (quantity - previous_quantity).quantize(
                KG_QUANTUM
            )
            if quantity < Decimal(existence.cantidad_reservada):
                raise ScmServiceError(
                    "RECEIVED_MANGA_QUANTITY_RESERVED",
                    "La correccion deja la manga por debajo de su reserva.",
                    status_code=409,
                )
            resulting_physical = (
                Decimal(balance.cantidad_fisica) + quantity_delta
            ).quantize(KG_QUANTUM)
            resulting_unavailable = Decimal(
                balance.cantidad_no_disponible
            )
            if existence.estado_calidad != "LIBERADA":
                resulting_unavailable = (
                    resulting_unavailable + quantity_delta
                ).quantize(KG_QUANTUM)
            if (
                resulting_physical < 0
                or resulting_unavailable < 0
                or Decimal(balance.cantidad_reservada)
                + resulting_unavailable > resulting_physical
            ):
                raise ScmServiceError(
                    "RECEIVED_MANGA_INVENTORY_CONFLICT",
                    "El Kardex posee reservas o bloqueos incompatibles con la correccion.",
                    status_code=409,
                )
            balance.cantidad_fisica = resulting_physical
            balance.cantidad_no_disponible = resulting_unavailable
            balance.version += 1
            existence.cantidad_fisica = quantity
            existence.peso_neto_snapshot_kg = net
            existence.version += 1
            if quantity_delta != 0:
                movement = ScmMovimientoInventario(
                    saldo=balance,
                    tipo=(
                        "AJUSTE_POSITIVO"
                        if quantity_delta > 0 else "AJUSTE_NEGATIVO"
                    ),
                    cantidad_delta=quantity_delta,
                    saldo_fisico_resultante=resulting_physical,
                    motivo=(
                        "Compensacion por correccion autorizada del pesaje "
                        f"de {manga.codigo}"
                    ),
                    referencia_tipo="CORRECCION_PESAJE_MANGA",
                    referencia_id=str(correction.public_id),
                    actor_id=actor.id,
                    operation_id=operation.operation_id,
                )
                session.add(movement)
                session.flush()
                inventory_adjustment = {
                    "movimiento_id": str(movement.id),
                    "cantidad_delta": format(quantity_delta, "f"),
                    "saldo_fisico_resultante": format(
                        resulting_physical, "f"
                    ),
                }
        correction.estado = "APLICADA"
        correction.resolved_by_id = actor.id
        correction.resolved_at = utc_now()
        correction.approval_operation_id = operation.operation_id
        correction.resolution_reason = (
            (data.get("motivo_aprobacion") or "").strip()[:500] or None
        )
        correction.result_projection_json = projection
        manga.cantidad_confirmada_un = quantity
        manga.cantidad_contenida_un = quantity
        manga.estado = "RECIBIDA" if existence is not None else "PESADA"
        manga.version += 1
        if manga.trabajo is not None:
            delta = quantity - previous_manga_quantity
            manga.trabajo.cantidad_confirmada_un = max(
                Decimal(manga.trabajo.cantidad_confirmada_un or 0) + delta,
                Decimal("0"),
            )
            manga.trabajo.version += 1
        for label in manga.etiquetas:
            if (
                label.tipo == "POSTPESAJE"
                and label.estado != "INVALIDADA"
            ):
                label.estado = "INVALIDADA"
                label.invalidada_por_id = actor.id
                label.invalidada_at = utc_now()
                label.motivo_invalidacion = (
                    f"Correccion de pesaje: {correction.reason}"
                )

        version = max(
            (
                label.version
                for label in manga.etiquetas
                if label.tipo == "POSTPESAJE"
            ),
            default=0,
        ) + 1
        label_id = uuid.uuid4()
        projected_weighing = SimpleNamespace(
            public_id=weighing.public_id,
            peso_fisico_neto_kg=net,
            kg_produccion_ot=production_kg,
            cantidad_confirmada=quantity,
            fuente_cantidad="CORRECCION_AUTORIZADA",
            # A replacement label must retain the effective measured instant.
            # If the correction explicitly changes it, use that aware value;
            # otherwise reuse the current projection so a later correction
            # cannot regress to the original weighing timestamp.
            pesada_at=weighed_at,
            timezone_snapshot=weighing.timezone_snapshot,
        )
        payload = _post_label_payload(
            manga, projected_weighing, label_id, version
        )
        job = ScmTrabajoImpresionManga(
            plantilla_version=payload["template"]["version"],
            payload_hash=_json_hash([payload]),
            solicitado_por_id=actor.id,
            station_id=weighing.station_id,
        )
        session.add(job)
        session.flush()
        label = ScmEtiquetaManga(
            public_id=label_id,
            manga_id=manga.id,
            trabajo_impresion_id=job.public_id,
            tipo="POSTPESAJE",
            version=version,
            plantilla_version=payload["template"]["version"],
            payload_json=payload,
            payload_hash=_json_hash(payload),
        )
        session.add(label)
        session.flush()
        generated_alerts = []
        correction_delay_hours = _elapsed_hours(correction.resolved_at, weighing.pesada_at)
        if _exceeds_alert_threshold(
            session, "CORRECCION_PESAJE_TARDIA", correction_delay_hours
        ):
            alert = upsert_operational_alert(
                session,
                rule_code="CORRECCION_PESAJE_TARDIA",
                aggregate_type="CORRECCION_PESAJE_MANGA",
                aggregate_id=correction.public_id,
                condition_key=f"aplicada:{correction.resolved_at.isoformat()}",
                summary=f"Correccion tardia del pesaje de {manga.codigo}",
                detail={
                    "manga": manga.codigo,
                    "pesaje_id": str(weighing.public_id),
                    "pesada_at": weighing.pesada_at.isoformat(),
                    "corregida_at": correction.resolved_at.isoformat(),
                    "horas_transcurridas": format(correction_delay_hours.quantize(Decimal('0.001')), "f"),
                },
                actor_id=actor.id,
            )
            if alert:
                generated_alerts.append(str(alert.id))
        response = {
            "correction": correction.to_dict(),
            "print_job_id": str(job.public_id),
            "post_label": _serialize_label(label),
            "alertas_generadas": generated_alerts,
            "ajuste_inventario": inventory_adjustment,
            "ajuste_inventario_kg": (
                {
                    "delta_kg": kg_inventory_adjustment["delta_kg"],
                    "ubicacion_codigo": kg_inventory_adjustment["ubicacion_codigo"],
                    "atributo_proceso": kg_inventory_adjustment["atributo_proceso"],
                }
                if kg_inventory_adjustment else None
            ),
        }
        session.add(_event(
            "PESAJE_MANGA",
            weighing.id,
            "WEIGHING_CORRECTION_APPLIED",
            actor,
            operation,
            response,
        ))
        _complete_operation(operation, response)
        session.commit()
        return response
    except Exception:
        session.rollback()
        raise
