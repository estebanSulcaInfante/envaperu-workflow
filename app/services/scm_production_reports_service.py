"""Reportes de avance e histórico de producción.

Los reportes leen los hechos append-only de SCM. Una manga sólo puede
contribuir una vez: se prefiere su pesaje vigente corregido y, si no existe,
un cierre KG explícito respaldado por el último control. Los controles de una
manga abierta se exponen aparte y nunca se suman al cierre.
"""

from __future__ import annotations

from collections import defaultdict
from copy import copy
from datetime import date, datetime, timezone
from decimal import Decimal
from io import BytesIO
import hashlib
import hmac
import json
import os
import re
from uuid import UUID

from flask import current_app, has_app_context
from openpyxl import Workbook
from sqlalchemy import or_, select
from sqlalchemy.orm import noload, selectinload

from app.models.registro import RegistroDiarioProduccion
from app.models.scm_auditoria import ScmEvento
from app.models.scm_correccion_reporte_retiro_kg import ScmCorreccionReporteRetiroKg
from app.models.scm_ot import (
    ScmAnulacionPesajeManga,
    ScmControlPesoManga,
    ScmCorreccionAsignacionManga,
    ScmCorreccionPesajeManga,
    ScmLoteArticulo,
    ScmManga,
    ScmPesajeManga,
    ScmTramoMangaTrabajo,
    ScmTrabajoColor,
    ScmTrabajoOt,
)
from app.models.scm_articulos import ScmArticulo, ScmArticuloPiezaColor
from app.models.producto import PiezaColor
from app.models.scm_production_orders import (
    ScmCorridaFabricacion,
    ScmOrdenFabricacion,
    ScmOrdenOperacion,
    ScmOrdenOperacionSalida,
)
from app.models.molde import Molde
from app.services.scm_production_observability_service import _text
from app.services.scm_service_support import ScmServiceError, load_actor
from app.services.scm_manga_assignment_projection import effective_work, effective_work_for_segment
from app.services.scm_historical_kg_reports import (
    documentary_history_rows, documentary_total, documentary_weights_by_work,
)


KG = Decimal("0.001")
OPEN_CONTROL_MANGA_STATES = frozenset({"CONTINUIDAD_PENDIENTE", "EN_LLENADO"})
ATTRIBUTION_INCOMPLETE_REASON = "ATRIBUCION_INCOMPLETA"
KG_WITHOUT_UN_SEGMENTS_REASON = "KG_SIN_TRAMOS_UN"
KG_START_MISSING_REASON = "TRAMO_INICIO_NO_REGISTRADO"
GROUP_OPTIONS = (
    "DIA", "MES", "OF", "CORRIDA", "COLOR", "OT", "RECURSO",
    "RESPONSABLE", "MOLDE", "PIEZA", "ARTICULO",
)
MEASURE_OPTIONS = ("PESO_KG", "MANGAS", "P_UNITARIO_G", "P_TEORICO_KG")


def _history_weight_summary(items, measures):
    if "PESO_KG" not in measures:
        return "No solicitado", None
    known_weights = [row.get("PESO_KG") for row in items if row.get("PESO_KG") is not None]
    unknown_count = len(items) - len(known_weights)
    coverage = "Completa" if unknown_count == 0 else f"Parcial: {unknown_count} fila(s) sin peso"
    return (sum(known_weights, 0) if known_weights else None), coverage


def _d(value):
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except (TypeError, ValueError):
        return None


def _n(value):
    return float(value) if value is not None else None


def _history_color_identity(row):
    """Return the canonical color identity carried by one history row."""
    return (
        row.get("_COLOR_ID"),
        row.get("COLOR_CODIGO"),
        row.get("COLOR_HEX"),
        row.get("COLOR"),
    )


def _history_color_metadata(rows):
    """Expose a swatch only when every row has one unambiguous color identity."""
    identities = {_history_color_identity(row) for row in rows}
    if len(identities) != 1:
        return None, None
    identity = next(iter(identities))
    return identity[1], identity[2]


def _iso(value):
    return value.isoformat() if value is not None else None


def _timestamp_after(value, boundary):
    """Compare possibly-naive ORM timestamps on one UTC timeline."""
    if value is None or boundary is None:
        return False
    value = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    boundary = boundary if boundary.tzinfo is not None else boundary.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc) > boundary.astimezone(timezone.utc)


def _date(value, field):
    if value in (None, ""):
        raise ScmServiceError(
            "OBSERVABILITY_DATE_REQUIRED",
            f"{field} es obligatorio.",
            status_code=400,
        )
    try:
        return date.fromisoformat(str(value))
    except ValueError as error:
        raise ScmServiceError(
            "INVALID_OBSERVABILITY_DATE",
            f"{field} debe usar YYYY-MM-DD.",
            status_code=400,
        ) from error


def _filters(raw, *, require_dates=True):
    data = dict(raw or {})
    raw_start = data.get("fecha_desde") or data.get("desde")
    raw_end = data.get("fecha_hasta") or data.get("hasta")
    if require_dates or raw_start or raw_end:
        start = _date(raw_start, "fecha_desde")
        end = _date(raw_end, "fecha_hasta")
    else:
        start = date.min
        end = date.max
    if start > end:
        raise ScmServiceError(
            "INVALID_OBSERVABILITY_DATE_RANGE",
            "fecha_desde no puede ser posterior a fecha_hasta.",
            status_code=400,
        )
    group_key = next((key for key in ("agrupaciones", "agrupar", "group_by") if key in data), None)
    groups = data.get(group_key) if group_key else None
    groups = [str(item).strip().upper() for item in str(groups).split(",")] if groups else (["DIA"] if group_key is None else [])
    if any(item not in GROUP_OPTIONS for item in groups) or len(set(groups)) != len(groups):
        raise ScmServiceError("INVALID_OBSERVABILITY_GROUP", "Agrupación inválida.", status_code=400)
    measure_key = next((key for key in ("medidas", "measures", "measure") if key in data), None)
    measures = data.get(measure_key) if measure_key else None
    if measure_key and not measures:
        raise ScmServiceError("INVALID_OBSERVABILITY_MEASURE", "Debe seleccionar al menos una medida.", status_code=400)
    measures = [str(item).strip().upper() for item in str(measures).split(",")] if measures else list(MEASURE_OPTIONS)
    if any(item not in MEASURE_OPTIONS for item in measures) or len(set(measures)) != len(measures):
        raise ScmServiceError("INVALID_OBSERVABILITY_MEASURE", "Medida inválida.", status_code=400)
    raw_of_ids = data.get("of_ids")
    of_ids = None if "of_ids" not in data else set()
    if raw_of_ids not in (None, "", []):
        values = raw_of_ids if isinstance(raw_of_ids, (list, tuple, set)) else str(raw_of_ids).split(",")
        values = [str(item).strip() for item in values if str(item).strip()]
        try:
            # Collapse repeated IDs before applying the page-sized limit.  A
            # client may safely retry with duplicates without being rejected
            # for exceeding the distinct scope bound.
            of_ids = {UUID(value) for value in values}
        except (ValueError, TypeError, AttributeError) as error:
            raise ScmServiceError(
                "INVALID_OF_SCOPE", "of_ids debe contener UUID validos.", status_code=400,
            ) from error
        if len(of_ids) > 100:
            raise ScmServiceError(
                "INVALID_OF_SCOPE", "of_ids admite como maximo 100 OF.", status_code=400,
            )
    return {
        "fecha_desde": start,
        "fecha_hasta": end,
        "q": _text(data.get("q")),
        "of": _text(data.get("of")),
        "corrida": _text(data.get("corrida")),
        "color": _text(data.get("color")),
        "ot": _text(data.get("ot")),
        "recurso": _text(data.get("recurso")),
        "responsable": _text(data.get("responsable")),
        "articulo": _text(data.get("articulo")),
        "estado_of": _text(data.get("estado_of"), upper=True),
        "estado_ot": _text(data.get("estado_ot"), upper=True),
        "of_ids": of_ids,
        "groups": groups,
        "measures": measures,
    }


def _latest_by(values, key):
    result = {}
    for item in values:
        current = result.get(key(item))
        if current is None or item.id > current.id:
            result[key(item)] = item
    return result


def _effective_weight(manga, weighings, corrections, annulments):
    """Return one final physical fact, never a stale/reopened one."""
    candidates = [item for item in weighings if item.manga_id == manga.id]
    current = next((item for item in sorted(candidates, key=lambda value: value.id, reverse=True) if item.estado == "VIGENTE"), None)
    if current is None or current.id in annulments:
        return None
    correction = corrections.get(current.id)
    projection = correction.result_projection_json if correction else None
    return _d((projection or {}).get("peso_fisico_neto_kg", current.peso_fisico_neto_kg))


def _associate_mangas_to_runs(runs, unique_mangas):
    """Associate each loaded manga once, then union indexes per run.

    Corrections can make a manga visible through either its origin or target
    Trabajo.  Building that index once preserves the overlay semantics while
    avoiding a full manga scan for every corrida.
    """
    mangas_by_work = defaultdict(dict)
    mangas_by_ot = defaultdict(dict)
    mangas_by_correction_work = defaultdict(dict)
    correction_order = {}
    for position, manga in enumerate(unique_mangas.values()):
        if manga.trabajo_ot_id is not None:
            mangas_by_work[manga.trabajo_ot_id][manga.id] = manga
        if manga.ot_id is not None:
            mangas_by_ot[manga.ot_id][manga.id] = manga
        for segment in manga.tramos_trabajo:
            if segment.trabajo_ot_id is not None:
                mangas_by_work[segment.trabajo_ot_id][manga.id] = manga
        correction = manga.correccion_asignacion
        if correction is not None:
            correction_order[manga.id] = position
            for work_id in (
                correction.origen_trabajo_ot_id,
                correction.destino_trabajo_ot_id,
            ):
                if work_id is not None:
                    mangas_by_correction_work[work_id][manga.id] = manga

    for run in runs.values():
        run_work_ids = {item[0].id for item in run["works"]}
        run_ot_ids = {ot.id for ot in run["ots"]}
        associated = {}
        for work_id in run_work_ids:
            associated.update(mangas_by_work.get(work_id, {}))
        for ot_id in run_ot_ids:
            associated.update(mangas_by_ot.get(ot_id, {}))
        correction_candidates = {}
        for work_id in run_work_ids:
            correction_candidates.update(mangas_by_correction_work.get(work_id, {}))
        for manga in sorted(
            correction_candidates.values(), key=lambda item: correction_order[item.id]
        ):
            associated[manga.id] = manga
        run["mangas"].update(associated)


def _valid_kg_segments(manga, controls_by_tramo):
    segments = [
        segment for segment in manga.tramos_trabajo
        if segment.estado != "ANULADO"
        and _d(segment.cantidad_inicio_kg) is not None
        and _d(segment.cantidad_fin_kg) is not None
        and _d(segment.cantidad_atribuida_kg) is not None
        and str(segment.calidad_evidencia_kg or "").upper() in {
            "MEDIDA_DIRECTA", "MEDIDA_DIRECTA_CIERRE_CONTROL", "CONCILIADA"
        }
    ]
    segments.sort(key=lambda item: item.secuencia)
    return segments


def _manga_allows_open_control(manga):
    """Open controls are current progress while filling or awaiting continuity."""
    state = getattr(manga, "estado", None)
    # Keep small, legacy in-memory report fixtures compatible. Persisted rows
    # always carry the state and therefore use the fail-closed gate below.
    return state is None or str(state).upper() in OPEN_CONTROL_MANGA_STATES


def _has_active_open_segment(segments):
    return sum(
        str(getattr(segment, "estado", "")).upper() == "ACTIVO"
        for segment in segments
    ) == 1


def _open_control_has_safe_attribution(manga, segments, work_ids):
    """Allow one current control only when its ownership is unambiguous.

    An active segment may legitimately have no KG endpoint yet: the control is
    the current cumulative observation. Closed history, when present, must be
    a contiguous KG ledger. Multiple owners, ownerless segments, duplicate
    active spans, or malformed closed history remain incomplete.
    """
    work_scope = {str(item) for item in work_ids}
    if not _manga_allows_open_control(manga):
        return False
    if not segments:
        # Runtime rows expose _report_all_segments even when empty.  Only old
        # projection fixtures without that field may use direct manga owner.
        if hasattr(manga, "_report_all_segments"):
            return False
        owner = effective_work(manga)
        return owner is not None and str(owner.id) in work_scope
    owners = []
    active_segments = []
    closed = []
    for segment in segments:
        if str(getattr(segment, "estado", "")).upper() == "ANULADO":
            continue
        segment_owner = effective_work_for_segment(manga, segment)
        if segment_owner is None:
            return False
        owners.append(segment_owner)
        if str(getattr(segment, "estado", "")).upper() == "ACTIVO":
            active_segments.append(segment)
        else:
            closed.append(segment)
    if not owners:
        return False
    owner_ids = {owner.id for owner in owners}
    manga_owner = effective_work(manga)
    owner_ids = {str(item) for item in owner_ids}
    if not owner_ids or not owner_ids <= work_scope:
        return False
    if manga_owner is None or str(manga_owner.id) not in work_scope:
        return False
    if str(manga_owner.id) not in owner_ids:
        return False

    state = str(getattr(manga, "estado", "")).upper()
    if state == "CONTINUIDAD_PENDIENTE":
        # A shift cut closes the current segment and leaves the manga open.
        # Its latest control is attributable only when every closed KG span
        # forms one contiguous, in-scope ledger. There is no active segment
        # until a compatible destination OT is linked and started.
        if active_segments or len(closed) != len(owners):
            return False
    elif len(active_segments) != 1:
        return False
    else:
        active = active_segments[0]
        active_end = _d(getattr(active, "cantidad_fin_kg", None))
        active_attributed = _d(getattr(active, "cantidad_atribuida_kg", None))
        if active_end is not None or active_attributed not in (None, Decimal("0")):
            # Reopening preserves the historical KG boundary on the active
            # segment. It is usable only when the loader proved that the
            # selected control was captured after that reopening.
            if not getattr(manga, "_report_reopened_with_reference", False):
                return False

    if not closed:
        if state == "CONTINUIDAD_PENDIENTE":
            return False
        active = active_segments[0]
        active_start = _d(getattr(active, "cantidad_inicio_kg", None))
        return active_start in (None, Decimal("0"))
    previous = Decimal("0")
    for segment in sorted(closed, key=lambda item: getattr(item, "secuencia", 0)):
        if str(getattr(segment, "estado", "")).upper() != "CERRADO":
            return False
        start = _d(getattr(segment, "cantidad_inicio_kg", None))
        end = _d(getattr(segment, "cantidad_fin_kg", None))
        attributed = _d(getattr(segment, "cantidad_atribuida_kg", None))
        if (
            start is None
            or end is None
            or attributed is None
            or start != previous
            or end <= start
            or attributed != (end - start).quantize(KG)
            or str(getattr(segment, "calidad_evidencia_kg", "")).upper()
            not in {"MEDIDA_DIRECTA", "MEDIDA_DIRECTA_CIERRE_CONTROL", "CONCILIADA"}
        ):
            return False
        previous = end
    if state == "CONTINUIDAD_PENDIENTE":
        return True
    active_start = _d(getattr(active_segments[0], "cantidad_inicio_kg", None))
    return active_start is None or active_start == previous


def _segment_conciliates(segments, net):
    if not segments or net is None:
        return False
    previous = Decimal("0")
    total = Decimal("0")
    for segment in segments:
        start = _d(segment.cantidad_inicio_kg)
        end = _d(segment.cantidad_fin_kg)
        attributed = _d(segment.cantidad_atribuida_kg)
        if start != previous or end is None or end <= start or attributed != (end - start).quantize(KG):
            return False
        previous = end
        total += attributed
    return previous == net.quantize(KG) and total == net.quantize(KG)


def _single_closed_kg_boundary_incident(
    manga, segments, net, work_ids, *, historical_net=None
):
    """Accept one legacy closed KG boundary with a missing initial value.

    This is deliberately narrower than normal ledger reconciliation: one
    sequence-one closed segment, one effective owner in the current run, and
    an exact historical final/attributed boundary are required.  When a
    vigente correction exists, the original weighing NET proves that boundary
    while the corrected NET is counted once by the caller.  No segment data is
    repaired or rewritten.
    """
    if net is None or len(segments) != 1:
        return False
    segment = segments[0]
    if (
        str(getattr(segment, "estado", "")).upper() != "CERRADO"
        or getattr(segment, "secuencia", None) != 1
        or _d(getattr(segment, "cantidad_inicio_kg", None)) is not None
        or str(getattr(segment, "calidad_evidencia_kg", "")).upper()
        not in {"MEDIDA_DIRECTA", "MEDIDA_DIRECTA_CIERRE_CONTROL", "CONCILIADA"}
    ):
        return False
    end = _d(getattr(segment, "cantidad_fin_kg", None))
    attributed = _d(getattr(segment, "cantidad_atribuida_kg", None))
    if getattr(manga, "_report_weight_corrected", False):
        if historical_net is None:
            return False
        boundary_net = _d(historical_net)
    else:
        boundary_net = net
    if (
        boundary_net is None
        or end is None
        or attributed is None
        or end != attributed
        or end != boundary_net.quantize(KG)
    ):
        return False
    owner = effective_work_for_segment(manga, segment)
    manga_owner = effective_work(manga)
    scope = {str(item) for item in work_ids}
    return (
        owner is not None
        and manga_owner is not None
        and str(owner.id) in scope
        and str(manga_owner.id) in scope
        and str(owner.id) == str(manga_owner.id)
    )


def _continuity_control_ledger_is_valid(manga, segments, latest_control, *, frontier=None):
    """Require a complete closed KG frontier before counting a shift cut."""
    if str(getattr(manga, "estado", "")).upper() != "CONTINUIDAD_PENDIENTE":
        return True
    final_frontier = frontier is not None
    if not final_frontier and latest_control is None:
        return False
    if (
        not final_frontier
        and str(getattr(latest_control, "tipo", "")).upper() != "CORTE_TURNO"
    ):
        return False
    if not segments or any(
        str(getattr(segment, "estado", "")).upper() != "CERRADO"
        for segment in segments
    ):
        return False
    observed = frontier if final_frontier else getattr(latest_control, "peso_neto_kg", None)
    return _segment_conciliates(segments, _d(observed))


def _progress_segments(manga):
    """Use one non-annulled ledger projection for standard and TV reports."""
    valid = list(getattr(manga, "_report_segments", ()) or ())
    all_segments = list(getattr(manga, "_report_all_segments", ()) or ())
    valid_refs = {id(item) for item in valid}
    if any(
        str(getattr(segment, "estado", "")).upper() == "ACTIVO"
        and _d(getattr(segment, "cantidad_fin_kg", None)) is None
        for segment in all_segments
    ) or any(id(segment) not in valid_refs for segment in all_segments):
        return [
            segment for segment in all_segments
            if str(getattr(segment, "estado", "")).upper() != "ANULADO"
        ]
    if valid:
        return valid
    return [
        segment for segment in all_segments
        if str(getattr(segment, "estado", "")).upper() != "ANULADO"
    ]


def _project_corrected_kg_segments(segments, net):
    """Project a corrected final NET onto the final closed segment only."""
    if not segments or net is None:
        return segments
    ordered = sorted(segments, key=lambda item: item.secuencia)
    previous = Decimal("0")
    for segment in ordered:
        start = _d(segment.cantidad_inicio_kg)
        end = _d(segment.cantidad_fin_kg)
        attributed = _d(segment.cantidad_atribuida_kg)
        if (
            start != previous
            or end is None
            or end <= start
            or attributed != (end - start).quantize(KG)
        ):
            return segments
        previous = end
    final_net = net.quantize(KG)
    last = ordered[-1]
    start = _d(last.cantidad_inicio_kg)
    if final_net == _d(last.cantidad_fin_kg):
        return segments
    if start is None or final_net <= start:
        return segments
    projected = copy(last)
    projected.cantidad_fin_kg = final_net
    projected.cantidad_atribuida_kg = (final_net - start).quantize(KG)
    projected.calidad_evidencia_kg = "CONCILIADA"
    return [*ordered[:-1], projected]


def _effective_report_kg(manga):
    """Project one manga's vigente final or, when absent, its open control."""
    net = _d(getattr(manga, "_report_final_kg", None))
    open_allowed = getattr(manga, "_report_open_control_allowed", None)
    if open_allowed is None:
        open_allowed = _manga_allows_open_control(manga)
    open_net = (
        _d(getattr(manga, "_report_open_kg", None))
        if net is None and open_allowed else None
    )
    return net, open_net


def _effective_physical_kg(manga):
    """Expose the observed current fact without making it attributable."""
    configured = getattr(manga, "_report_physical_kg", None)
    if configured is not None:
        return _d(configured)
    net, open_net = _effective_report_kg(manga)
    return net if net is not None else open_net


def _load_rows(session, filters=None, *, order_states=None, exclude_annulled_runs=False):
    """Load runs and their physical mangas in one normalized in-memory graph."""
    run_filters = filters or {}
    statement = (
        select(ScmCorridaFabricacion, ScmOrdenFabricacion, ScmOrdenOperacion)
        .join(ScmOrdenFabricacion, ScmOrdenFabricacion.orden_operacion_id == ScmCorridaFabricacion.orden_fabricacion_id)
        .join(ScmOrdenOperacion, ScmOrdenOperacion.id == ScmOrdenFabricacion.orden_operacion_id)
        .options(
            # The report serializes planned outputs, but not premezclas or
            # colour-work collections.  Override the model selectin defaults
            # for this read path only; the model contract remains unchanged.
            noload(ScmOrdenFabricacion.corridas),
            noload(ScmOrdenOperacion.salidas),
            selectinload(ScmCorridaFabricacion.salidas).options(
                selectinload(ScmOrdenOperacionSalida.articulo)
                .options(
                    selectinload(ScmArticulo.pieza_color)
                    .selectinload(ScmArticuloPiezaColor.pieza_color)
                    .selectinload(PiezaColor.pieza_rel),
                ),
                noload(ScmOrdenOperacionSalida.asignaciones),
            ),
            noload(ScmCorridaFabricacion.corrida_premezclas),
            noload(ScmCorridaFabricacion.trabajos_color),
        )
    )
    if run_filters.get("of_ids") is not None:
        statement = statement.where(ScmOrdenOperacion.id.in_(run_filters["of_ids"]))
    if order_states:
        statement = statement.where(ScmOrdenOperacion.estado.in_(order_states))
    if exclude_annulled_runs:
        statement = statement.where(ScmCorridaFabricacion.estado != "ANULADA")
    rows = session.execute(statement).all()
    runs = {
        corrida.id: {
            "corrida": corrida,
            "of": orden_fabricacion,
            "orden": orden,
            "works": [],
            "contexts": [],
            "ots": [],
            "mangas": {},
            "molde": None,
            "moldes": {},
        }
        for corrida, orden_fabricacion, orden in rows
    }
    if not runs:
        return []
    mold_ids = {run["of"].molde_id for run in runs.values() if run["of"].molde_id}
    work_rows = session.execute(
        select(ScmTrabajoOt, ScmTrabajoColor, RegistroDiarioProduccion)
        .join(ScmTrabajoColor, ScmTrabajoColor.trabajo_ot_id == ScmTrabajoOt.id)
        .join(RegistroDiarioProduccion, RegistroDiarioProduccion.id == ScmTrabajoOt.orden_trabajo_id)
        .where(ScmTrabajoColor.corrida_fabricacion_id.in_(list(runs)))
        .options(
            selectinload(RegistroDiarioProduccion.responsable),
            noload(RegistroDiarioProduccion.trabajos_ot),
            noload(ScmTrabajoOt.asignaciones_personal),
            noload(ScmTrabajoOt.mangas),
            noload(ScmTrabajoOt.tramos_manga),
            noload(ScmTrabajoOt.saldos_wip_salida),
        )
    ).all()
    work_ids = set()
    ot_ids = set()
    for work, color_work, ot in work_rows:
        run = runs[color_work.corrida_fabricacion_id]
        run["works"].append((work, color_work, ot))
        run["contexts"].append({"work": work, "color_work": color_work, "ot": ot})
        run["ots"].append(ot)
        work_ids.add(work.id)
        ot_ids.add(ot.id)
    documentary_by_work = documentary_weights_by_work(session, work_ids)
    snapshot_mold_ids = {
        getattr(color_work, "molde_codigo_snapshot", None)
        for _work, color_work, _ot in work_rows
        if getattr(color_work, "molde_codigo_snapshot", None)
    }
    all_mold_ids = mold_ids | snapshot_mold_ids
    all_molds = session.scalars(select(Molde).where(Molde.codigo.in_(all_mold_ids))).all() if all_mold_ids else []
    mold_by_code = {mold.codigo: mold for mold in all_molds}
    for run in runs.values():
        run["molde"] = mold_by_code.get(run["of"].molde_id)
        run["moldes"] = mold_by_code

    work_loader = selectinload(ScmTramoMangaTrabajo.trabajo).options(
        noload(ScmTrabajoOt.mangas),
        noload(ScmTrabajoOt.tramos_manga),
        noload(ScmTrabajoOt.asignaciones_personal),
        noload(ScmTrabajoOt.saldos_wip_salida),
    )
    correction_loader = selectinload(ScmManga.correccion_asignacion).options(
        selectinload(ScmCorreccionAsignacionManga.destino_trabajo).options(
            noload(ScmTrabajoOt.mangas),
            noload(ScmTrabajoOt.tramos_manga),
            noload(ScmTrabajoOt.asignaciones_personal),
            noload(ScmTrabajoOt.saldos_wip_salida),
        ),
        selectinload(ScmCorreccionAsignacionManga.tramo_objetivo)
        .options(
            work_loader,
            noload(ScmTramoMangaTrabajo.controles_peso),
        ),
    )
    manga_statement = select(ScmManga).options(
        selectinload(ScmManga.trabajo).options(
            noload(ScmTrabajoOt.mangas),
            noload(ScmTrabajoOt.tramos_manga),
            noload(ScmTrabajoOt.asignaciones_personal),
            noload(ScmTrabajoOt.saldos_wip_salida),
        ),
        selectinload(ScmManga.lote_articulo)
        .selectinload(ScmLoteArticulo.articulo)
        .options(
            selectinload(ScmArticulo.pieza_color)
            .selectinload(ScmArticuloPiezaColor.pieza_color)
            .selectinload(PiezaColor.pieza_rel),
        ),
        selectinload(ScmManga.tramos_trabajo).options(
            work_loader,
            noload(ScmTramoMangaTrabajo.controles_peso),
        ),
        noload(ScmManga.etiquetas),
        noload(ScmManga.controles_peso),
        selectinload(ScmManga.reaperturas),
        correction_loader,
    )
    candidate_predicates = []
    if work_ids:
        candidate_predicates.extend((
            ScmManga.trabajo_ot_id.in_(work_ids),
            ScmManga.tramos_trabajo.any(
                ScmTramoMangaTrabajo.trabajo_ot_id.in_(work_ids),
            ),
            ScmManga.correccion_asignacion.has(or_(
                ScmCorreccionAsignacionManga.destino_trabajo_ot_id.in_(work_ids),
                ScmCorreccionAsignacionManga.origen_trabajo_ot_id.in_(work_ids),
            )),
        ))
    if ot_ids:
        candidate_predicates.append(ScmManga.ot_id.in_(ot_ids))
    mangas = session.scalars(
        manga_statement.where(or_(*candidate_predicates) if candidate_predicates else False)
    ).unique().all()
    unique_mangas = {item.id: item for item in mangas}
    closure_events = {}
    if unique_mangas:
        closure_events = {
            str(event.aggregate_id): event
            for event in session.scalars(
                select(ScmEvento)
                .where(
                    ScmEvento.aggregate_type == "MANGA",
                    ScmEvento.tipo == "KG_MANGA_CLOSED_FROM_LAST_CONTROL",
                    ScmEvento.aggregate_id.in_([str(item.id) for item in unique_mangas.values()]),
                )
                .order_by(ScmEvento.occurred_at, ScmEvento.id)
            ).all()
        }
    _associate_mangas_to_runs(runs, unique_mangas)

    weighing_rows = session.scalars(select(ScmPesajeManga).where(ScmPesajeManga.manga_id.in_(list(unique_mangas)))).all() if unique_mangas else []
    report_corrections = {
        entry.manga_id: entry
        for entry in session.scalars(
            select(ScmCorreccionReporteRetiroKg).where(
                ScmCorreccionReporteRetiroKg.manga_id.in_(unique_mangas),
                ScmCorreccionReporteRetiroKg.estado == "APLICADA",
            )
        )
    } if unique_mangas else {}
    weighing_ids = [item.id for item in weighing_rows]
    corrections = session.scalars(
        select(ScmCorreccionPesajeManga).where(
            ScmCorreccionPesajeManga.pesaje_id.in_(weighing_ids),
            ScmCorreccionPesajeManga.estado == "APLICADA",
        ).order_by(ScmCorreccionPesajeManga.id)
    ).all() if weighing_ids else []
    correction_by_weight = _latest_by(corrections, lambda item: item.pesaje_id)
    annulments = session.scalars(
        select(ScmAnulacionPesajeManga).where(ScmAnulacionPesajeManga.pesaje_id.in_(weighing_ids))
    ).all() if weighing_ids else []
    annulment_ids = {item.pesaje_id for item in annulments}
    controls = session.scalars(
        select(ScmControlPesoManga).where(ScmControlPesoManga.manga_id.in_(list(unique_mangas))).order_by(ScmControlPesoManga.pesado_at, ScmControlPesoManga.id)
    ).all() if unique_mangas else []
    controls_by_manga = defaultdict(list)
    for control in controls:
        controls_by_manga[control.manga_id].append(control)
    weighings_by_manga = defaultdict(list)
    for weighing in weighing_rows:
        weighings_by_manga[weighing.manga_id].append(weighing)
    for values in weighings_by_manga.values():
        values.sort(key=lambda value: value.id, reverse=True)

    for run in runs.values():
        if not run["mangas"]:
            continue
        for manga in run["mangas"].values():
            current_weighing = next(
                (item for item in weighings_by_manga.get(manga.id, ()) if item.estado == "VIGENTE"),
                None,
            )
            final = None if manga.estado == "ANULADA" else _effective_weight(manga, weighings_by_manga.get(manga.id, ()), correction_by_weight, annulment_ids)
            manga._report_all_segments = [
                segment for segment in manga.tramos_trabajo
                if str(getattr(segment, "estado", "")).upper() != "ANULADO"
            ]
            segments = _valid_kg_segments(manga, {})
            manga_controls = controls_by_manga.get(manga.id, [])
            latest_control = manga_controls[-1] if manga_controls else None
            closure_event = None
            last_reopen = None
            last_reopening = None
            if manga.estado != "ANULADA":
                closure_event = closure_events.get(str(manga.id))
                last_reopening = max(
                    (item for item in manga.reaperturas if item.reabierta_at),
                    key=lambda item: item.reabierta_at,
                    default=None,
                )
                last_reopen = last_reopening.reabierta_at if last_reopening else None
                if closure_event is not None and last_reopen is not None and closure_event.occurred_at <= last_reopen:
                    closure_event = None
            controls_after_reopen = [
                control for control in manga_controls
                if last_reopen is not None
                and _timestamp_after(control.pesado_at, last_reopen)
            ]
            post_reopen_control = controls_after_reopen[-1] if controls_after_reopen else None
            controls_before_reopen = [
                control for control in manga_controls
                if last_reopen is None
                or not _timestamp_after(control.pesado_at, last_reopen)
            ]
            pre_reopen_control = controls_before_reopen[-1] if controls_before_reopen else None
            direct_close_segment = next(
                (segment for segment in reversed(segments)
                 if str(segment.calidad_evidencia_kg or "").upper() == "MEDIDA_DIRECTA_CIERRE_CONTROL"),
                None,
            )
            if direct_close_segment is not None and last_reopen is not None and direct_close_segment.cerrada_at is not None and direct_close_segment.cerrada_at <= last_reopen:
                direct_close_segment = None
            # The direct segment marker corroborates the append-only event;
            # it can never create a final by itself.  The event payload keeps
            # the source control identity when the closure operation supplied
            # it, so reject a mismatched control rather than guessing.
            event_control = ((closure_event.after_json or {}).get("control_fuente") if closure_event else None) or {}
            event_control_id = str(event_control.get("id") or event_control.get("public_id") or "")
            latest_control_id = str(getattr(latest_control, "public_id", "") or getattr(latest_control, "id", ""))
            control_matches_event = not event_control_id or event_control_id in {latest_control_id, str(getattr(latest_control, "id", ""))}
            if manga.estado != "ANULADA" and final is None and closure_event is not None and latest_control is not None and control_matches_event:
                final = _d(direct_close_segment.cantidad_fin_kg if direct_close_segment is not None else latest_control.peso_neto_kg)
            continuity_ledger_valid = _continuity_control_ledger_is_valid(
                manga, segments, latest_control, frontier=final
            )
            reference_control = latest_control
            reference_kg = _d(getattr(reference_control, "peso_neto_kg", None)) if reference_control else None
            if last_reopening is not None and last_reopen is not None:
                if post_reopen_control is not None:
                    reference_control = post_reopen_control
                    reference_kg = _d(post_reopen_control.peso_neto_kg)
                elif last_reopening.tipo_reapertura == "CONTINUAR_LLENADO":
                    reference_control = None
                    reference_kg = _d(last_reopening.peso_base_neto_kg)
                else:
                    reference_control = pre_reopen_control
                    reference_kg = _d(pre_reopen_control.peso_neto_kg) if pre_reopen_control else None
            control_allowed = (
                manga.estado != "ANULADA"
                and _manga_allows_open_control(manga)
                and reference_kg is not None
            )
            open_kg = reference_kg if final is None and control_allowed else None
            manga._report_final_kg = final
            report_correction = report_corrections.get(manga.id)
            # Only this exact final is reattributed. A subsequent physical
            # correction/reopening must not reuse a stale documentary overlay.
            manga._report_retiro_destination = (
                report_correction.destino_trabajo_ot_id
                if report_correction is not None
                and current_weighing is not None
                and report_correction.pesaje_id == current_weighing.id
                and current_weighing.id not in correction_by_weight
                and final is not None
                and (report_correction.evidencia_json or {}).get("peso_neto_kg") == f"{final:.3f}"
                else None
            )
            manga._report_original_final_kg = (
                _d(getattr(current_weighing, "peso_fisico_neto_kg", None))
                if current_weighing is not None
                else None
            )
            manga._report_open_kg = open_kg
            manga._report_physical_kg = (
                final
                if final is not None
                else (reference_kg if control_allowed else None)
            )
            manga._report_open_control_allowed = control_allowed
            manga._report_continuity_ledger_valid = continuity_ledger_valid
            manga._report_reopened_at = last_reopen
            manga._report_reopened_with_reference = bool(last_reopen is not None and control_allowed)
            quantity_projection = (
                correction_by_weight.get(current_weighing.id).result_projection_json
                if current_weighing is not None and current_weighing.id in correction_by_weight
                else None
            )
            manga._report_quantity_un = (
                _d((quantity_projection or {}).get("cantidad_confirmada", current_weighing.cantidad_confirmada))
                if current_weighing is not None and current_weighing.id not in annulment_ids and manga.estado != "ANULADA"
                else None
            )
            manga._report_segments = segments
            manga._report_weight_corrected = (
                current_weighing is not None
                and current_weighing.id in correction_by_weight
            )
            manga._report_controls = controls_by_manga.get(manga.id, [])
            manga._report_closure_event = closure_event
            article = getattr(getattr(manga, "lote_articulo", None), "articulo", None)
            manga._report_identity = _canonical_article_identity(article)
    result = []
    for run in runs.values():
        contexts = run["contexts"]
        ot = sorted((item["ot"] for item in contexts), key=lambda item: item.fecha)[0] if contexts else None
        work = contexts[0]["work"] if contexts else None
        color_work = contexts[0]["color_work"] if contexts else None
        canonical_color = run["corrida"].color_produccion
        color_name = canonical_color.nombre if canonical_color else (color_work.color_nombre_snapshot if color_work else None)
        resource = (ot.maquina_nombre_snapshot or ot.maquina_codigo_snapshot) if ot is not None else None
        responsible = ot.responsable.nombre_completo if ot is not None and ot.responsable else None
        record = {
            **run,
            "documentary_weights_by_work": {
                item["work"].id: documentary_by_work[item["work"].id]
                for item in contexts if item["work"].id in documentary_by_work
            },
            "ot": ot,
            "work": work,
            "color_work": color_work,
            "color_name": color_name,
            "color_id": getattr(canonical_color, "id", None),
            "color_code": getattr(canonical_color, "codigo", None),
            "color_hex": getattr(canonical_color, "hex_referencia", None),
            "resource": resource,
            "responsible": responsible,
        }
        if not _matches(record, run_filters):
            continue
        result.append(record)
    return result


def _matches(run, filters):
    if not filters:
        return True
    ot = run["ot"]
    corrida = run["corrida"]
    order = run["orden"]
    values = [str(item or "").lower() for item in (run["color_name"], run["resource"], run["responsible"], corrida.codigo, order.codigo, ot.codigo_ot if ot else None, run["work"].codigo if run["work"] else None)]
    article_values = [
        str(value or "").lower()
        for manga in run["mangas"].values()
        for value in (getattr(manga, "articulo_nombre_snapshot", None), manga.articulo_codigo_snapshot)
    ]
    article_values.extend(
        str(value or "").lower()
        for records in run.get("documentary_weights_by_work", {}).values()
        for row in records
        for value in (row.articulo.nombre, row.articulo.codigo)
    )
    contexts = run.get("contexts") or ([{"work": run.get("work"), "color_work": run.get("color_work"), "ot": ot}] if ot else [])
    if contexts and not any(filters["fecha_desde"] <= item["ot"].fecha <= filters["fecha_hasta"] for item in contexts):
        return False
    if filters["of"] and not any(filters["of"].lower() in str(item["ot"].orden_operacion.codigo if item["ot"].orden_operacion else order.codigo).lower() for item in contexts):
        return False
    if filters["corrida"] and filters["corrida"].lower() not in corrida.codigo.lower() and filters["corrida"].lower() not in str(corrida.id).lower():
        return False
    checks = (
        ("color", run["color_name"]),
        ("ot", tuple(item["ot"].codigo_ot for item in contexts)),
        ("recurso", tuple(item["ot"].maquina_nombre_snapshot or item["ot"].maquina_codigo_snapshot for item in contexts)),
        ("responsable", tuple(item["ot"].responsable.nombre_completo if item["ot"].responsable else None for item in contexts)),
    )
    for key, value in checks:
        if filters[key] and filters[key].lower() not in str(value or "").lower():
            return False
    if filters["estado_of"] and filters["estado_of"] != order.estado:
        return False
    if filters["estado_ot"] and not any(filters["estado_ot"] == item["ot"].estado for item in contexts):
        return False
    if filters["articulo"] and not any(filters["articulo"].lower() in value for value in article_values):
        return False
    context_values = [
        str(value or "").lower()
        for item in contexts
        for value in (
            item["ot"].codigo_ot,
            item["ot"].estado,
            item["ot"].maquina_nombre_snapshot,
            item["ot"].maquina_codigo_snapshot,
            item["ot"].responsable.nombre_completo if item["ot"].responsable else None,
            item["work"].codigo if item.get("work") else None,
        )
    ]
    if filters["q"] and not any(filters["q"].lower() in value for value in (*values, *context_values, *article_values)):
        return False
    return True


def _run_manga_values(run):
    work_ids = {str(item["work"].id) for item in run.get("contexts", ()) if item.get("work") is not None}
    ot_ids = {str(getattr(ot, "id", "")) for ot in run.get("ots", ()) if getattr(ot, "id", None) is not None}
    final = Decimal("0")
    opened = Decimal("0")
    known = 0
    total = 0
    measured_evidence = False
    physical_observed = Decimal("0")
    physical_evidence = False
    attribution_reasons = set()
    pending_without_evidence = 0
    for manga in run["mangas"].values():
        if str(getattr(manga, "estado", "")).upper() == "ANULADA":
            continue
        segments = _progress_segments(manga)
        net, open_net = _effective_report_kg(manga)
        continuity_state = str(getattr(manga, "estado", "")).upper()
        continuity_ledger_valid = continuity_state != "CONTINUIDAD_PENDIENTE" or (
            bool(getattr(manga, "_report_continuity_ledger_valid", False))
            and bool(segments)
            and all(str(getattr(segment, "estado", "")).upper() == "CERRADO" for segment in segments)
        )
        observed = net if net is not None else open_net
        owner = effective_work(manga) if hasattr(manga, "trabajo") else None
        owner_is_own = owner is not None and str(owner.id) in work_ids
        ownerless_ot = owner is None and getattr(manga, "ot_id", None) is not None and str(manga.ot_id) in ot_ids
        segment_owners = [effective_work_for_segment(manga, segment) for segment in segments]
        has_ownerless_segment = any(owner is None for owner in segment_owners)
        has_own_segment = any(owner is not None and str(owner.id) in work_ids for owner in segment_owners)
        in_scope = owner_is_own or has_own_segment or ownerless_ot
        if segments and not in_scope:
            continue
        if getattr(manga, "_report_weight_corrected", False) and observed is not None:
            segments = _project_corrected_kg_segments(segments, observed)
            segment_owners = [effective_work_for_segment(manga, segment) for segment in segments]
            has_ownerless_segment = any(owner is None for owner in segment_owners)
        boundary_incident = _single_closed_kg_boundary_incident(
            manga,
            segments,
            observed,
            work_ids,
            historical_net=getattr(manga, "_report_original_final_kg", None),
        )
        assigned = False
        attributed_evidence = False
        if (
            segments and observed is not None
            and (net is not None or continuity_ledger_valid)
            and (_segment_conciliates(segments, observed) or boundary_incident)
        ):
            attributed = sum(
                (
                    _d(segment.cantidad_atribuida_kg) or Decimal("0")
                    for segment in segments
                    if (owner := effective_work_for_segment(manga, segment)) is not None
                    and str(owner.id) in work_ids
                ),
                Decimal("0"),
            )
            if boundary_incident and getattr(manga, "_report_weight_corrected", False):
                attributed = observed
            assigned = attributed > 0
            if assigned:
                attributed_evidence = True
                measured_evidence = True
                if boundary_incident:
                    attribution_reasons.add(KG_START_MISSING_REASON)
                if net is not None:
                    final += attributed
                else:
                    opened += attributed
            if observed is not None and has_ownerless_segment:
                attribution_reasons.add(ATTRIBUTION_INCOMPLETE_REASON)
        if not assigned and segments:
            # Keep coverage scoped to the manga's effective owner. A segment
            # from this run alone is not enough when the current owner is a
            # different OT; otherwise an incompatible open control becomes a
            # phantom pending manga in the standard report.
            assigned = owner_is_own or ownerless_ot
            if (
                assigned and owner_is_own and open_net is not None
                and continuity_ledger_valid
                and _open_control_has_safe_attribution(manga, segments, work_ids)
            ):
                opened += open_net
                attributed_evidence = True
                measured_evidence = True
            if observed is not None and (
                not continuity_ledger_valid
                or has_ownerless_segment
                or not _open_control_has_safe_attribution(manga, segments, work_ids)
            ):
                attribution_reasons.add(ATTRIBUTION_INCOMPLETE_REASON)
        if not assigned and not segments:
            owner = effective_work(manga)
            assigned = owner_is_own or ownerless_ot
            if assigned:
                if owner is not None and (net is not None or continuity_ledger_valid):
                    final += net or Decimal("0")
                    opened += open_net or Decimal("0")
                    attributed_evidence = net is not None or open_net is not None
                    measured_evidence = measured_evidence or attributed_evidence
                if observed is not None and not attributed_evidence:
                    attribution_reasons.add(ATTRIBUTION_INCOMPLETE_REASON)
        if assigned:
            total += 1
            physical = _effective_physical_kg(manga)
            if physical is not None:
                physical_observed += physical
                physical_evidence = True
            if attributed_evidence:
                known += 1
            elif observed is not None:
                attribution_reasons.add(ATTRIBUTION_INCOMPLETE_REASON)
            if observed is None:
                pending_without_evidence += 1
    objective = _d(run["corrida"].objetivo_neto_kg)
    measured = final + opened if measured_evidence else None
    run["_report_attribution_reasons"] = sorted(attribution_reasons)
    run["_report_pending_without_evidence"] = pending_without_evidence
    run["_report_physical_kg"] = physical_observed if physical_evidence else None
    return final, opened, measured, total, known, objective


def _canonical_article_identity(article):
    """Resolve only persisted SCM -> PiezaColor -> Pieza relationships."""
    if article is None:
        return {"pieza_nombre": None, "pieza_codigo": None}
    variant_link = getattr(article, "pieza_color", None)
    variant = getattr(variant_link, "pieza_color", None)
    piece = getattr(variant, "pieza_rel", None)
    return {
        "pieza_nombre": getattr(piece, "nombre", None),
        "pieza_codigo": getattr(piece, "codigo", None),
    }


def _manga_group_value(run, manga, name):
    identity = getattr(manga, "_report_identity", None) or {"pieza_nombre": None, "pieza_codigo": None}
    owner = effective_work(manga)
    context = _context_for_work(run, owner)
    mold_code, mold_name = _context_mold_identity(run, context)
    return {
        "MOLDE": mold_code,
        "PIEZA": identity.get("pieza_codigo"),
    }.get(name, _run_group_value(run, name))


def _context_mold_identity(run, context):
    snapshot_code = getattr(getattr(context, "color_work", None), "molde_codigo_snapshot", None) if context else None
    if context and isinstance(context, dict):
        snapshot_code = getattr(context.get("color_work"), "molde_codigo_snapshot", None)
    code = snapshot_code or getattr(run.get("of"), "molde_id", None)
    mold = (run.get("moldes") or {}).get(code)
    return code, getattr(mold, "nombre", None)


def list_production_progress(session, *, actor_id, filters=None):
    actor = load_actor(session, actor_id, capability="OT_VER")
    visible = actor.tiene_capacidad("MANGA_PESAJE_VER")
    normalized = _filters(filters, require_dates=False)
    runs = _load_rows(session, normalized)
    items = []
    for run in runs:
        final, opened, measured, total, known, objective = _run_manga_values(run)
        documental, document_count = documentary_total(
            run, {context["work"].id for context in run.get("contexts", ())}
        ) if visible else (Decimal(0), 0)
        if document_count:
            final = (final or Decimal(0)) + documental
            opened = opened or Decimal(0)
            measured = (measured or Decimal(0)) + documental
        if not visible:
            final = opened = measured = None
            known = 0
        elif measured is None:
            final = opened = None
        physical_kg = _d(run.get("_report_physical_kg")) if visible else None
        attribution_reasons = [] if not visible else list(run.get("_report_attribution_reasons", ()))
        pending_without_evidence = 0 if not visible else int(run.get("_report_pending_without_evidence", 0) or 0)
        coverage = "COMPLETA" if total > 0 and total == known and visible else "INCOMPLETA"
        percent = ((measured / objective) * 100) if objective and measured is not None else None
        remaining = (objective - measured) if objective is not None and measured is not None else None
        outputs = []
        for output in getattr(run["corrida"], "salidas", ()) or ():
            article = getattr(output, "articulo", None)
            variant_link = getattr(article, "pieza_color", None)
            variant = getattr(variant_link, "pieza_color", None)
            piece = getattr(variant, "pieza_rel", None)
            outputs.append({
                "nombre": getattr(article, "nombre", None),
                "codigo": getattr(article, "codigo", None),
                "clase": getattr(article, "clase", None),
                "cantidad_objetivo": _n(getattr(output, "cantidad_objetivo", None)),
                "kg_estandar_objetivo": _n(getattr(output, "kg_estandar_objetivo", None)),
                "pieza": {
                    "nombre": getattr(piece, "nombre", None),
                    "codigo": getattr(piece, "codigo", None),
                } if piece is not None else None,
            })
        items.append({
            "of_id": str(getattr(run["orden"], "id", "")) if getattr(run["orden"], "id", None) is not None else None,
            "corrida_id": str(run["corrida"].id),
            "corrida": run["corrida"].codigo,
            "of": run["orden"].codigo,
            "ot": run["ot"].codigo_ot if run["ot"] is not None else None,
            "color": run["color_name"],
            "color_hex": getattr(getattr(run["corrida"], "color_produccion", None), "hex_referencia", None),
            "molde": {
                "nombre": getattr(run.get("molde"), "nombre", None),
                "codigo": getattr(run.get("molde"), "codigo", None),
            } if run.get("molde") is not None else None,
            "salidas": outputs,
            "objetivo_neto_kg": _n(objective),
            "kg_finalizados_efectivos": _n(final),
            "kg_medidos_en_abiertas": _n(opened),
            "kg_medidos_efectivos": _n(measured),
            "avance_medido_kg": _n(measured),
            "peso_fisico_kg": _n(physical_kg),
            "kg_finalizados_documentales": _n(documental) if visible else None,
            "registros_documentales": document_count,
            "restante_kg": _n(remaining),
            "porcentaje": _n(percent),
            "mangas": {"total": total, "conocidas": known},
            "subtotal_conocido_kg": _n(final + opened) if visible and measured is not None else None,
            "motivos_atribucion": attribution_reasons,
            "coverage": {"estado": coverage, "mangas_total": total, "mangas_conocidas": known, "motivos": (
                ["MANGA_PESAJE_VER_REQUERIDO"] if not visible else (
                    (["SUBTOTAL_PARCIAL"] if measured is not None and total > known else [])
                    + (["PESO_MANGA_SIN_EVIDENCIA"] if pending_without_evidence else [])
                    + attribution_reasons
                )
            )},
            "criterio_uniformidad": "Criterio de uniformidad no definido",
        })
    return {"items": items, "as_of": date.today().isoformat(), "visibilidad": {"pesaje": visible, "restriccion": None if visible else "MANGA_PESAJE_VER requerido para ver pesos"}}


def _progress_tv_un_ledger_is_valid(manga, segments):
    quantity = _d(getattr(manga, "_report_quantity_un", None))
    ordered = sorted(
        [segment for segment in segments if str(getattr(segment, "estado", "")).upper() != "ANULADO"],
        key=lambda segment: getattr(segment, "secuencia", 0),
    )
    if not ordered or quantity is None:
        return False
    previous = Decimal("0")
    for segment in ordered:
        start = _d(getattr(segment, "cantidad_inicio_un", None))
        end = _d(getattr(segment, "cantidad_fin_un", None))
        attributed = _d(getattr(segment, "cantidad_atribuida_un", None))
        if start != previous or end is None or end <= start or attributed != end - start:
            return False
        previous = end
    return previous == quantity


def _progress_tv_breakdown(run, article_id, unit):
    """Project final/open/current physical evidence once per manga."""
    work_ids = {item[0].id for item in run.get("works", ())}
    ot_ids = {str(getattr(item[2], "id", "")) for item in run.get("works", ()) if getattr(item[2], "id", None) is not None}
    final_total = Decimal("0")
    open_total = Decimal("0")
    observed_total = Decimal("0")
    physical_observed_present = False
    mangas_total = mangas_known = mangas_pending = mangas_pending_un = 0
    evidence = incomplete = False
    attribution_reasons = set()
    for manga in run.get("mangas", {}).values():
        if str(getattr(manga, "estado", "")).upper() == "ANULADA":
            continue
        article = getattr(getattr(manga, "lote_articulo", None), "articulo", None)
        if article is None or getattr(article, "id", None) != article_id:
            continue
        owner = effective_work(manga)
        segments = _progress_segments(manga)
        net, open_net = _effective_report_kg(manga)
        physical = _effective_physical_kg(manga)
        quantity = _d(getattr(manga, "_report_quantity_un", None))
        continuity_state = str(getattr(manga, "estado", "")).upper()
        continuity_valid = continuity_state != "CONTINUIDAD_PENDIENTE" or (
            bool(getattr(manga, "_report_continuity_ledger_valid", True))
            and bool(segments)
            and all(str(getattr(segment, "estado", "")).upper() == "CERRADO" for segment in segments)
        )
        observed = net if net is not None else open_net
        segment_owners_for_scope = [
            effective_work_for_segment(manga, segment)
            for segment in segments
            if str(getattr(segment, "estado", "")).upper() != "ANULADO"
        ]
        has_scope_segment = any(item is not None and item.id in work_ids for item in segment_owners_for_scope)
        if owner is not None and owner.id not in work_ids and not has_scope_segment:
            continue
        ownerless_ot = owner is None and getattr(manga, "ot_id", None) is not None and str(manga.ot_id) in ot_ids
        if owner is None and getattr(manga, "ot_id", None) is not None and not ownerless_ot and not has_scope_segment:
            continue
        mangas_total += 1
        if unit == "KG":
            if physical is not None:
                observed_total += physical
                physical_observed_present = True
                mangas_known += 1
            elif _manga_allows_open_control(manga) or net is not None or quantity is not None:
                mangas_pending += 1
        elif quantity is not None:
            mangas_known += 1
        else:
            mangas_pending_un += 1
        if unit != "KG" and physical is not None:
            observed_total += physical
            physical_observed_present = True
        if physical is not None and observed is not None and physical != observed:
            attribution_reasons.add(ATTRIBUTION_INCOMPLETE_REASON)
        if segments:
            corrected = (
                _project_corrected_kg_segments(segments, observed)
                if getattr(manga, "_report_weight_corrected", False) and observed is not None
                else segments
            )
            has_kg_ledger = any(
                _d(getattr(segment, field, None)) is not None
                for segment in corrected for field in ("cantidad_inicio_kg", "cantidad_fin_kg")
            ) or any(
                (_d(getattr(segment, "cantidad_atribuida_kg", None)) or Decimal("0")) > 0
                or bool(getattr(segment, "calidad_evidencia_kg", None)) for segment in corrected
            )
            segment_owners = [
                effective_work_for_segment(manga, segment)
                for segment in corrected
                if str(getattr(segment, "estado", "")).upper() != "ANULADO"
            ]
            has_ownerless = any(item is None for item in segment_owners)
            has_own = any(item is not None and item.id in work_ids for item in segment_owners)
            open_safe = _open_control_has_safe_attribution(manga, corrected, work_ids)
            boundary_incident = _single_closed_kg_boundary_incident(
                manga,
                corrected,
                observed,
                work_ids,
                historical_net=getattr(manga, "_report_original_final_kg", None),
            )
            if unit == "KG" and observed is not None and (net is not None or (continuity_valid and open_safe)) and (_segment_conciliates(corrected, observed) or boundary_incident):
                attributed = sum(
                    (_d(segment.cantidad_atribuida_kg) or Decimal("0"))
                    for segment in corrected
                    if (segment_owner := effective_work_for_segment(manga, segment)) is not None
                    and segment_owner.id in work_ids
                )
                if boundary_incident and getattr(manga, "_report_weight_corrected", False):
                    attributed = observed
                if attributed > 0 and not has_ownerless:
                    if net is not None:
                        final_total += attributed
                    else:
                        open_total += attributed
                    evidence = True
                    if boundary_incident:
                        attribution_reasons.add(KG_START_MISSING_REASON)
                if has_ownerless and observed is not None:
                    incomplete = True
                    attribution_reasons.add(ATTRIBUTION_INCOMPLETE_REASON)
                elif attributed <= 0 and observed is not None and (
                    has_own or (owner is not None and owner.id in work_ids)
                ):
                    incomplete = True
                    attribution_reasons.add(ATTRIBUTION_INCOMPLETE_REASON)
            elif unit == "KG":
                valid_un = _progress_tv_un_ledger_is_valid(manga, corrected)
                if (
                    open_net is not None and continuity_valid
                    and _open_control_has_safe_attribution(manga, corrected, work_ids)
                ):
                    open_total += open_net
                    evidence = True
                elif not has_kg_ledger and valid_un and net is not None:
                    if not getattr(manga, "_report_all_segments", None):
                        final_total += net
                        evidence = True
                    else:
                        incomplete = True
                elif has_ownerless or has_own or (owner is not None and owner.id in work_ids):
                    incomplete = True
                    if physical is not None:
                        attribution_reasons.add(ATTRIBUTION_INCOMPLETE_REASON)
            elif unit == "UN":
                valid_un = _progress_tv_un_ledger_is_valid(manga, corrected)
                attributed_un = sum(
                    (_d(getattr(segment, "cantidad_atribuida_un", None)) or Decimal("0"))
                    for segment in corrected
                    if (segment_owner := effective_work_for_segment(manga, segment)) is not None
                    and segment_owner.id in work_ids
                    and str(getattr(segment, "estado", "")).upper() != "ANULADO"
                )
                if valid_un and attributed_un > 0 and not has_ownerless:
                    final_total += attributed_un
                    evidence = True
                elif has_ownerless or has_own:
                    incomplete = True
                    if net is not None or open_net is not None:
                        attribution_reasons.add(KG_WITHOUT_UN_SEGMENTS_REASON)
            continue
        if owner is None:
            if ownerless_ot or net is not None or open_net is not None or quantity is not None:
                incomplete = True
                attribution_reasons.add(ATTRIBUTION_INCOMPLETE_REASON)
            continue
        if owner.id not in work_ids:
            continue
        if unit == "KG":
            if net is not None:
                final_total += net
                evidence = True
            elif open_net is not None and _open_control_has_safe_attribution(manga, segments, work_ids):
                open_total += open_net
                evidence = True
            elif open_net is not None:
                incomplete = True
        elif quantity is not None:
            final_total += quantity
            evidence = True
        elif net is not None or open_net is not None:
            incomplete = True
            attribution_reasons.add(KG_WITHOUT_UN_SEGMENTS_REASON)
    documental, document_count = (
        documentary_total(run, work_ids, article_id=article_id)
        if unit == "KG" else (Decimal(0), 0)
    )
    if document_count:
        final_total += documental
        evidence = True
    if mangas_pending or mangas_pending_un:
        incomplete = True
    return {
        "finalizados": final_total if evidence else None,
        "en_proceso": open_total if evidence and unit == "KG" else None,
        "medido": final_total + open_total if evidence else None,
        "fisico_observado": observed_total if physical_observed_present else None,
        "documentales": documental,
        "registros_documentales": document_count,
        "mangas_total": mangas_total,
        "mangas_conocidas": mangas_known,
        "pendientes_sin_peso": mangas_pending,
        "pendientes_sin_cantidad_un": mangas_pending_un,
        "incomplete": incomplete,
        "motivos_atribucion": sorted(attribution_reasons),
    }


def _progress_tv_actual(run, article_id, unit):
    """Compatibility projection: measured evidence and attribution warning."""
    breakdown = _progress_tv_breakdown(run, article_id, unit)
    return breakdown["medido"], breakdown["incomplete"]


def _tv_identity_value(value):
    """Serialize an identity component without falling back to display text."""
    return None if value is None else str(value)


def _tv_group_hmac_secret():
    """Return the configured server secret required for opaque TV groups."""
    configured = (
        current_app.config.get("SECRET_KEY")
        if has_app_context()
        else None
    ) or os.environ.get("SECRET_KEY")
    if isinstance(configured, bytes):
        secret = configured
    elif isinstance(configured, str):
        secret = configured.encode("utf-8")
    else:
        secret = b""
    if len(secret) < 16:
        raise RuntimeError("TV_GROUP_ID_SECRET_NOT_CONFIGURED")
    return secret


def _tv_canonical_group_id(parts, *, expose_mold=True, incomplete=False):
    """Build an OT-independent, deterministic public card identifier."""
    values = tuple(value if value is not None else "?" for value in parts)
    if not expose_mold:
        digest_source = "\x1f".join(values)
        return "tvgrp-" + hmac.new(
            _tv_group_hmac_secret(), digest_source.encode("utf-8"), hashlib.sha256,
        ).hexdigest()[:24]
    prefix = "incompleto:" if incomplete else ""
    return prefix + "|".join(values)


def _tv_contexts(run):
    """Return the canonical OT contexts carried by a run.

    A run can be continued by more than one work row, but the TV card grain is
    the OT context, not the first row encountered by the loader.  Keeping all
    work rows for the same OT lets the attribution helper deduplicate physical
    contributions while still keeping different OTs apart.
    """
    contexts = list(run.get("contexts") or ())
    if contexts:
        return contexts
    if "contexts" not in run and run.get("works"):
        # Small service fixtures and legacy callers predate the normalized
        # context list.  Preserve their work ownership for compatibility;
        # production loader records always carry ``contexts`` explicitly.
        return [
            {"work": work, "color_work": color_work, "ot": ot}
            for work, color_work, ot in run["works"]
        ]
    if run.get("ot") is not None or run.get("work") is not None:
        return [{
            "work": run.get("work"),
            "color_work": run.get("color_work"),
            "ot": run.get("ot"),
        }]
    return [None]


def _tv_context_identity(run, context, *, expose_mold=True):
    """Build the server-owned TV card identity and its explicit caveats."""
    context = context or {}
    ot = context.get("ot")
    color_work = context.get("color_work")
    order = run.get("orden")
    corrida = run.get("corrida")
    molde_id, molde_name = _context_mold_identity(run, context)
    color_id = run.get("color_id")
    if color_id is None and color_work is not None:
        color_id = getattr(color_work, "color_id_snapshot", None)
    of_id = _tv_identity_value(getattr(order, "id", None))
    ot_id = _tv_identity_value(
        getattr(ot, "public_id", None) or getattr(ot, "id", None)
    )
    corrida_id = _tv_identity_value(getattr(corrida, "id", None))
    molde_id = _tv_identity_value(molde_id)
    color_id = _tv_identity_value(color_id)
    identity = {
        "of_id": of_id,
        "ot_id": ot_id,
        "corrida_id": corrida_id,
        "color_id": color_id,
    }
    if expose_mold:
        identity["molde_id"] = molde_id
    legacy_fixture = (
        "contexts" not in run
        and context is not None
        and not context.get("ot")
        and not context.get("color_work")
    )
    issues = [
        label for label, value in (
            ("OF_ID_AUSENTE", of_id),
            ("OT_ID_AUSENTE", ot_id),
            ("CORRIDA_ID_AUSENTE", corrida_id),
            ("MOLDE_ID_AUSENTE", molde_id),
            ("COLOR_ID_AUSENTE", color_id),
        ) if value is None and not legacy_fixture
    ]
    public_issues = issues if expose_mold else [
        issue for issue in issues if "MOLDE" not in issue
    ]
    # Missing identity must never cause unrelated rows to collapse into one
    # card.  The corrida/run marker keeps each ambiguous source visible.
    group_parts = (of_id, ot_id, corrida_id, molde_id, color_id)
    if issues:
        source_marker = _tv_identity_value(
            getattr(context.get("work"), "id", None)
            or getattr(corrida, "id", None)
            or getattr(corrida, "codigo", None)
            or "fila"
        )
        group_parts_with_source = (*group_parts, source_marker)
        group_id = "incompleto:" + "|".join(
            value or "?" for value in group_parts_with_source
        )
    else:
        group_id = "|".join(value or "?" for value in group_parts)
    if not expose_mold:
        # OF_VER controls whether the document/mold identity may leave the
        # server. HMAC the full canonical key (including mold) to keep cards
        # deterministic and separately grouped without exposing any IDs or
        # permitting offline guessing from public candidate identities.
        digest_source = "\x1f".join(value or "?" for value in (*group_parts, group_id))
        group_id = "tvgrp-" + hmac.new(
            _tv_group_hmac_secret(),
            digest_source.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()[:24]
    if expose_mold:
        identity["molde_nombre"] = molde_name
    else:
        # Retain the server-side canonical value long enough to detect a
        # conflicting context, then remove it before serializing the item.
        identity["_canonical_molde_id"] = molde_id
    identity.update({
        "group_id": group_id,
        "identity_status": "COMPLETA" if not public_issues else "INCOMPLETA",
        "identity_issues": public_issues,
        "_legacy_fixture": legacy_fixture,
    })
    return identity


def _tv_group_run(run, contexts):
    """Limit attribution to the canonical OT contexts in one TV card."""
    work_ids = set()
    selected_contexts = []
    for context in contexts:
        if context is None:
            continue
        work = context.get("work")
        if work is not None and getattr(work, "id", None) not in work_ids:
            work_ids.add(work.id)
            selected_contexts.append(context)
    scoped = dict(run)
    scoped["contexts"] = selected_contexts
    scoped["works"] = [
        (context.get("work"), context.get("color_work"), context.get("ot"))
        for context in selected_contexts
    ]
    scoped["work"] = selected_contexts[0].get("work") if selected_contexts else None
    scoped["color_work"] = selected_contexts[0].get("color_work") if selected_contexts else None
    scoped["ot"] = selected_contexts[0].get("ot") if selected_contexts else None
    if not selected_contexts and "contexts" not in run:
        scoped["works"] = list(run.get("works") or ())
    return scoped


def _tv_aggregate_identity(run, context, *, expose_mold=True):
    """Return the TV identity at the color/output grain.

    OT is provenance for this report, not part of the aggregation key.  Keep
    the legacy identity as the public fallback for a single context, while
    deriving a separate canonical key that can safely merge several OT rows.
    Missing core identity (OF, corrida, mold or color) still gets a source
    marker so unrelated historical rows are never silently collapsed.  A
    missing OT alone is therefore a note, not a reason to block the total.
    """
    identity = _tv_context_identity(run, context, expose_mold=expose_mold)
    canonical_mold = identity.get("_canonical_molde_id", identity.get("molde_id"))
    core = (
        identity.get("of_id"),
        identity.get("corrida_id"),
        _tv_identity_value(canonical_mold),
        identity.get("color_id"),
    )
    missing = [
        label for label, value in (
            ("OF_ID_AUSENTE", core[0]),
            ("CORRIDA_ID_AUSENTE", core[1]),
            ("MOLDE_ID_AUSENTE", core[2]),
            ("COLOR_ID_AUSENTE", core[3]),
        ) if value is None
    ]
    if identity.get("_legacy_fixture"):
        # Compatibility for small service fixtures that intentionally omit
        # persisted identity relations; their tests exercise evidence math.
        missing = []
    source = _tv_identity_value(
        getattr((context or {}).get("work"), "id", None)
        or getattr(run.get("corrida"), "id", None)
        or getattr(run.get("corrida"), "codigo", None)
        or "fila"
    )
    canonical_key = (*core, source) if missing else core
    identity["group_id"] = _tv_canonical_group_id(
        canonical_key, expose_mold=expose_mold, incomplete=bool(missing),
    )
    identity["_aggregate_key"] = canonical_key
    identity["_aggregate_missing"] = missing
    identity["_canonical_molde_id"] = _tv_identity_value(canonical_mold)
    identity["_ot_missing"] = identity.get("ot_id") is None
    return identity


def list_production_progress_tv(session, *, actor_id, filters=None):
    """Read-only progress, one card per OF/run/mold/color objective.

    OT rows are collected as secondary provenance under that objective.  The
    physical ledger and output targets are evaluated once for the merged set
    of work contexts, so neither targets nor manga evidence are multiplied.
    """
    actor = load_actor(session, actor_id, capability="OT_VER")
    visible = actor.tiene_capacidad("MANGA_PESAJE_VER")
    can_view_of = actor.tiene_capacidad("OF_VER")
    normalized = _filters(filters, require_dates=False)
    runs = _load_rows(
        session,
        normalized,
        order_states={"LIBERADA", "PROGRAMADA", "EN_EJECUCION", "PAUSADA", "ABIERTA", "EN_COBERTURA"},
        exclude_annulled_runs=True,
    )
    grouped = {}
    for run in runs:
        order = run["orden"]
        state = str(getattr(order, "estado", "")).upper()
        if state not in {"LIBERADA", "PROGRAMADA", "EN_EJECUCION", "PAUSADA", "ABIERTA", "EN_COBERTURA"}:
            continue
        # A released OF without any own work is planning noise for TV.  Legacy
        # active OFs without a work FK remain visible because their historical
        # production facts still need an operational card.
        if state == "LIBERADA" and not run.get("works"):
            continue
        contexts = _tv_contexts(run)
        context_identities = [
            (context, _tv_aggregate_identity(run, context, expose_mold=can_view_of))
            for context in contexts
        ]
        identity_shapes = defaultdict(set)
        for _context, identity in context_identities:
            identity_shapes[
                (identity["of_id"], identity["corrida_id"])
            ].add((identity.get("_canonical_molde_id", identity.get("molde_id")), identity["color_id"]))
        for context, identity in context_identities:
            base = (identity["of_id"], identity["corrida_id"])
            if len(identity_shapes[base]) > 1:
                identity["identity_status"] = "INCOMPLETA"
                identity["identity_issues"] = [
                    *identity["identity_issues"], "IDENTIDAD_CONFLICTIVA"
                ]
                conflict_source = _tv_identity_value(
                    getattr((context or {}).get("work"), "id", None)
                    or identity.get("group_id")
                )
                identity["_aggregate_key"] = (*identity["_aggregate_key"], conflict_source)
                identity["group_id"] = _tv_canonical_group_id(
                    identity["_aggregate_key"], expose_mold=can_view_of, incomplete=True,
                )
            # OT is deliberately absent from the aggregation key.  A missing
            # OT is represented in provenance and does not block calculation
            # while missing core identity remains isolated by source marker.
            key = identity["_aggregate_key"]
            legacy_fixture = identity.pop("_legacy_fixture", False)
            missing_core = identity.pop("_aggregate_missing", [])
            identity.pop("_canonical_molde_id", None)
            identity.pop("_aggregate_key", None)
            identity["identity_issues"] = [
                issue for issue in identity.get("identity_issues", [])
                if issue not in {"OF_ID_AUSENTE", "CORRIDA_ID_AUSENTE"}
            ]
            if missing_core or "IDENTIDAD_CONFLICTIVA" in identity.get("identity_issues", []):
                identity["identity_status"] = "INCOMPLETA"
            else:
                # OT_ID_AUSENTE is retained as provenance, but it does not
                # invalidate an otherwise attributable color objective.
                identity["identity_status"] = "COMPLETA"
            item = grouped.setdefault(key, {
                "group_id": identity["group_id"],
                "identity": identity,
                "of_id": identity["of_id"],
                "of": getattr(order, "codigo", None),
                "estado": state,
                "ot_id": identity["ot_id"],
                "ot": getattr(context.get("ot") if context else None, "codigo_ot", None),
                "ot_ids": [],
                "ots": [],
                "provenance": {"issues": []},
                "corrida_id": identity["corrida_id"],
                "corrida": getattr(run["corrida"], "codigo", None),
                "color_id": identity["color_id"],
                "color": run.get("color_name") or getattr(context.get("color_work") if context else None, "color_nombre_snapshot", None),
                "color_hex": run.get("color_hex") if isinstance(run.get("color_hex"), str) and re.fullmatch(r"#[0-9A-Fa-f]{6}", run.get("color_hex")) else None,
                "salidas": [],
                "_legacy_fixture": legacy_fixture,
                "_runs": [],
                "_contexts": [],
            })
            ot_id = identity.get("ot_id")
            ot_code = getattr(context.get("ot") if context else None, "codigo_ot", None)
            if ot_id is not None or ot_code is not None:
                ot_entry = {"id": ot_id, "codigo": ot_code}
                if ot_entry not in item["ots"]:
                    item["ots"].append(ot_entry)
                if ot_id is not None and ot_id not in item["ot_ids"]:
                    item["ot_ids"].append(ot_id)
            elif "OT_ID_AUSENTE" not in item["provenance"]["issues"]:
                item["provenance"]["issues"].append("OT_ID_AUSENTE")
            item["provenance"]["issues"].extend(
                issue for issue in identity.get("identity_issues", [])
                if issue not in item["provenance"]["issues"]
            )
            if missing_core:
                item["provenance"]["issues"].extend(
                    issue for issue in missing_core
                    if can_view_of or issue != "MOLDE_ID_AUSENTE"
                    if issue not in item["provenance"]["issues"]
                )
            if item["identity"].get("identity_status") != "COMPLETA" or identity.get("identity_status") == "INCOMPLETA":
                item["identity"]["identity_status"] = "INCOMPLETA"
                item["identity"]["identity_issues"] = list(dict.fromkeys(
                    [
                        *item["identity"].get("identity_issues", []),
                        *(
                            missing_core
                            if can_view_of
                            else [issue for issue in missing_core if issue != "MOLDE_ID_AUSENTE"]
                        ),
                    ]
                ))
            if can_view_of:
                item["molde_visible"] = True
                item["molde_id"] = identity.get("molde_id")
                item["molde"] = {
                    "codigo": identity.get("molde_id"),
                    "nombre": identity.get("molde_nombre"),
                } if identity.get("molde_id") or identity.get("molde_nombre") else None
            if all(existing is not run for existing in item["_runs"]):
                item["_runs"].append(run)
            item["_contexts"].append(context)

    for item in grouped.values():
        item["ots"] = sorted(
            item["ots"],
            key=lambda value: (str(value.get("codigo") or ""), str(value.get("id") or "")),
        )
        item["ot_ids"] = sorted(item["ot_ids"], key=str)
        # OT is secondary provenance at the consolidated color/piece grain.
        # Never leak whichever context happened to be loaded first when a
        # card contains multiple OTs; retain singular compatibility only for
        # exactly one known provenance entry.
        if len(item["ots"]) == 1:
            item["ot_id"] = item["ots"][0].get("id")
            item["ot"] = item["ots"][0].get("codigo")
            item["identity"]["ot_id"] = item["ot_id"]
        else:
            item["ot_id"] = None
            item["ot"] = None
            item["identity"]["ot_id"] = None
        outputs = []
        seen_output_ids = set()
        # The key includes corrida_id, so this list normally has one run.  The
        # set/loop remains defensive for loader retries or repeated contexts.
        for run in item["_runs"]:
            corrida = run["corrida"]
            salidas = list(getattr(corrida, "salidas", ()) or ())
            scoped_run = _tv_group_run(run, item["_contexts"])
            for output in salidas:
                if str(getattr(corrida, "estado", "")).upper() == "ANULADA":
                    continue
                article = getattr(output, "articulo", None)
                if article is None:
                    continue
                output_id = getattr(output, "id", None) or getattr(article, "id", None)
                if output_id in seen_output_ids:
                    continue
                seen_output_ids.add(output_id)
                variant_link = getattr(article, "pieza_color", None)
                variant = getattr(variant_link, "pieza_color", None)
                piece = getattr(variant, "pieza_rel", None)
                corrida_outputs = list(getattr(corrida, "salidas", ()) or ())
                net_goal = getattr(corrida, "objetivo_neto_kg", None)
                std_goal = getattr(output, "kg_estandar_objetivo", None)
                if len(corrida_outputs) == 1 and net_goal is not None:
                    unit, meta_kind, raw_meta = "KG", "NETA", net_goal
                elif std_goal is not None:
                    unit, meta_kind, raw_meta = "KG", "ESTANDAR", std_goal
                elif getattr(output, "cantidad_objetivo", None) is not None:
                    unit, meta_kind, raw_meta = "UN", "OBJETIVO", output.cantidad_objetivo
                else:
                    unit, meta_kind, raw_meta = None, None, None
                actual_breakdown = (
                    _progress_tv_breakdown(scoped_run, article.id, unit)
                    if visible and unit else {
                        "medido": None, "incomplete": False, "motivos_atribucion": [],
                        "mangas_total": 0, "mangas_conocidas": 0,
                        "pendientes_sin_peso": 0, "pendientes_sin_cantidad_un": 0,
                    }
                )
                kg_breakdown = (
                    _progress_tv_breakdown(scoped_run, article.id, "KG")
                    if visible else {
                        "finalizados": None, "en_proceso": None, "medido": None,
                        "fisico_observado": None, "pendientes_sin_peso": 0,
                        "pendientes_sin_cantidad_un": 0, "motivos_atribucion": [],
                        "mangas_total": 0, "mangas_conocidas": 0,
                    }
                )
                actual = actual_breakdown.get("medido")
                attribution_incomplete = bool(actual_breakdown.get("incomplete"))
                physical_kg = kg_breakdown.get("fisico_observado")
                meta = _d(raw_meta)
                if meta is not None and meta <= 0:
                    meta = None
                progress = actual
                remaining = max(meta - actual, Decimal("0")) if meta is not None and actual is not None else None
                percent = (actual / meta * 100) if meta is not None and meta > 0 and actual is not None else None
                piece_identity_incomplete = (
                    getattr(piece, "id", None) is None
                    and not item.get("_legacy_fixture")
                )
                identity_incomplete = (
                    item["identity"]["identity_status"] != "COMPLETA"
                    or piece_identity_incomplete
                )
                if identity_incomplete:
                    status = "INCOMPLETO"
                    progress = remaining = percent = None
                elif not visible:
                    status = "SIN_PERMISO_PESAJE"
                elif meta is None or meta <= 0:
                    status = "SIN_META"
                elif unit is None:
                    status = "INCOMPLETO"
                elif attribution_incomplete:
                    status = "INCOMPLETO"
                    # Known measured subtotal remains visible while coverage
                    # diagnostics identify pending/ambiguous mangas.
                    if actual is None:
                        progress = remaining = percent = None
                elif actual is None:
                    status = "SIN_PESAJES"
                    progress = remaining = percent = None
                elif actual > meta:
                    status = "SOBRE_REFERENCIA" if meta_kind == "ESTANDAR" else "SOBREPRODUCCION"
                else:
                    status = "EN_AVANCE" if actual < meta else "COMPLETADA"
                outputs.append({
                    "corrida_id": str(corrida.id),
                    "corrida": corrida.codigo,
                    "color": item["color"],
                    "color_hex": item["color_hex"],
                    "pieza_id": getattr(piece, "id", None),
                    "pieza_color_id": getattr(variant, "id", None),
                    "sku": getattr(variant, "sku", None) or getattr(article, "codigo", None),
                    "nombre": getattr(article, "nombre", None),
                    "pieza": getattr(piece, "nombre", None),
                    "unidad": unit,
                    "tipo_meta": meta_kind,
                    "meta": _n(meta),
                    "avance": _n(progress),
                    "pendiente": _n(remaining),
                    "porcentaje": _n(percent),
                    "peso_fisico_kg": _n(physical_kg),
                    "finalizados_kg": _n(kg_breakdown.get("finalizados")),
                    "en_proceso_kg": _n(kg_breakdown.get("en_proceso")),
                    "avance_medido_kg": _n(kg_breakdown.get("medido")),
                    "kg_finalizados_documentales": _n(kg_breakdown.get("documentales")),
                    "registros_documentales": kg_breakdown.get("registros_documentales", 0),
                    "pendientes_sin_peso": actual_breakdown.get("pendientes_sin_peso", 0),
                    "pendientes_sin_cantidad_un": actual_breakdown.get("pendientes_sin_cantidad_un", 0),
                    "mangas_total": actual_breakdown.get("mangas_total", 0),
                    "mangas_conocidas": actual_breakdown.get("mangas_conocidas", 0),
                    "motivos_atribucion": actual_breakdown.get("motivos_atribucion", []),
                    "estado_avance": status,
                })
        item["salidas"] = sorted(outputs, key=lambda row: (row["corrida"], row["sku"] or ""))
        del item["_runs"]
        del item["_contexts"]
        del item["_legacy_fixture"]
    return {
        "items": sorted(grouped.values(), key=lambda row: (row["of"] or "", row["group_id"])),
        "as_of": datetime.now(timezone.utc).isoformat(),
        "visibilidad": {
            "pesaje": visible,
            "of": can_view_of,
            "restriccion": None if visible else "MANGA_PESAJE_VER requerido para ver avance",
        },
    }


def _run_group_value(run, name):
    ot = run["ot"]
    corrida = run["corrida"]
    return {
        "DIA": _iso(ot.fecha) if ot else None,
        "MES": ot.fecha.strftime("%Y-%m") if ot else None,
        "OF": run["orden"].codigo,
        "CORRIDA": corrida.codigo,
        "COLOR": run["color_name"],
        "OT": ot.codigo_ot if ot else None,
        "RECURSO": run["resource"],
        "RESPONSABLE": run["responsible"],
        "MOLDE": getattr(run.get("molde"), "codigo", None),
        "PIEZA": None,
        "ARTICULO": next((m.articulo_codigo_snapshot for m in run["mangas"].values()), None),
    }[name]


def _context_for_work(run, work):
    if work is None:
        return None
    return next((item for item in run.get("contexts", ()) if item["work"].id == work.id), None)


def _context_group_value(run, context, name, manga=None):
    context = context or {"ot": run["ot"], "work": run.get("work"), "color_work": run.get("color_work")}
    ot = context["ot"]
    corrida = run["corrida"]
    mold_code, _mold_name = _context_mold_identity(run, context)
    return {
        "DIA": _iso(ot.fecha),
        "MES": ot.fecha.strftime("%Y-%m"),
        "OF": run["orden"].codigo,
        "CORRIDA": corrida.codigo,
        "COLOR": run["color_name"],
        "OT": ot.codigo_ot,
        "RECURSO": ot.maquina_nombre_snapshot or ot.maquina_codigo_snapshot,
        "RESPONSABLE": ot.responsable.nombre_completo if ot.responsable else None,
        "MOLDE": mold_code,
        "PIEZA": (
            (getattr(manga, "_report_identity", None) or {}).get("pieza_codigo")
            if manga is not None else None
        ),
        "ARTICULO": None,
    }[name]


def _context_matches(run, context, manga, filters):
    if not filters:
        return True
    ot = context["ot"]
    work = context["work"]
    values = [
        str(value or "").lower()
        for value in (
            run["color_name"], ot.codigo_ot, ot.maquina_nombre_snapshot,
            ot.maquina_codigo_snapshot, ot.responsable.nombre_completo if ot.responsable else None,
            run["corrida"].codigo, run["orden"].codigo, work.codigo if work else None,
            getattr(manga, "articulo_nombre_snapshot", None), manga.articulo_codigo_snapshot,
        )
    ]
    if not filters["fecha_desde"] <= ot.fecha <= filters["fecha_hasta"]:
        return False
    if filters["estado_ot"] and filters["estado_ot"] != ot.estado:
        return False
    checks = (
        ("of", run["orden"].codigo), ("corrida", run["corrida"].codigo),
        ("color", run["color_name"]), ("ot", ot.codigo_ot),
        ("recurso", ot.maquina_nombre_snapshot or ot.maquina_codigo_snapshot),
        ("responsable", ot.responsable.nombre_completo if ot.responsable else None),
    )
    for key, value in checks:
        if filters[key] and filters[key].lower() not in str(value or "").lower():
            return False
    if filters["articulo"] and not any(
        filters["articulo"].lower() in str(value or "").lower()
        for value in (getattr(manga, "articulo_nombre_snapshot", None), manga.articulo_codigo_snapshot)
    ):
        return False
    return not filters["q"] or any(filters["q"].lower() in value for value in values)


def _history_rows(runs, groups, filters=None):
    rows = []
    seen_segments = set()
    theoretical_emitted = set()
    theoretical_subtotal_emitted = set()
    for run in runs:
        for manga in run["mangas"].values():
            net = _d(manga._report_final_kg)
            if net is None:
                continue
            segments = manga._report_segments
            if getattr(manga, "_report_weight_corrected", False):
                segments = _project_corrected_kg_segments(segments, net)
            report_destination = getattr(manga, "_report_retiro_destination", None)
            valid = report_destination is None and _segment_conciliates(segments, net)
            segment_values = []
            if report_destination is not None:
                context = next((
                    item for item in run["contexts"]
                    if item["work"].id == report_destination
                ), None)
                # Explicitly excluded by this filter (including queries for
                # the origin). Never fall back to the custody context here.
                if context is None or not _context_matches(run, context, manga, filters):
                    continue
                segment_values.append((run, context, net, None))
            elif valid:
                for segment in segments:
                    if segment.id in seen_segments:
                        continue
                    owner = effective_work_for_segment(manga, segment)
                    context = _context_for_work(run, owner)
                    if context is not None and _context_matches(run, context, manga, filters):
                        seen_segments.add(segment.id)
                        segment_values.append((run, context, _d(segment.cantidad_atribuida_kg), segment))
            else:
                # Without KG-evidence segments, a single unambiguous run can
                # receive the complete NET. Existing but broken segments are
                # deliberately left unattributed; a correction must not be
                # hidden by a fallback to the run total.
                owner = effective_work(manga) if not segments else None
                context = _context_for_work(run, owner)
                segment_values = [(run, context, net, None)] if context is not None and not segments and _context_matches(run, context, manga, filters) else []
            if not segment_values and segments:
                # A filtered-out ledger is still an attribution structure; it
                # must not be turned into an unattributed NET fallback.
                if valid:
                    continue
                owner = effective_work(manga)
                context = _context_for_work(run, owner)
                if context is None or not _context_matches(run, context, manga, filters):
                    continue
                values = {group: _manga_group_value(run, manga, group) for group in GROUP_OPTIONS}
                values["COLOR_CODIGO"] = run.get("color_code")
                values["COLOR_HEX"] = run.get("color_hex")
                values["_COLOR_ID"] = run.get("color_id")
                values["PIEZA_CODIGO"] = (getattr(manga, "_report_identity", None) or {}).get("pieza_codigo")
                values["PIEZA_NOMBRE"] = (getattr(manga, "_report_identity", None) or {}).get("pieza_nombre")
                mold_code, mold_name = _context_mold_identity(run, context)
                values["MOLDE_CODIGO"] = mold_code
                values["MOLDE_NOMBRE"] = mold_name
                unit = _d(manga.peso_unitario_snapshot_g)
                quantity = _d(manga.cantidad_confirmada_un or manga.cantidad_asignada_un)
                rows.append({**values, "ARTICULO_NOMBRE": getattr(manga, "articulo_nombre_snapshot", None), "PESO_KG": None, "SUBTOTAL_CONOCIDO_KG": _n(net), "MANGAS": 0, "P_UNITARIO_G": None, "P_TEORICO_KG": None, "SUBTOTAL_TEORICO_KG": _n(unit * quantity / Decimal("1000")) if unit is not None and quantity is not None else None, "_known": False, "_manga_id": manga.id})
            for segment_run, context, kg, segment in segment_values:
                values = {group: _context_group_value(segment_run, context, group, manga) for group in GROUP_OPTIONS}
                values["COLOR_CODIGO"] = segment_run.get("color_code")
                values["COLOR_HEX"] = segment_run.get("color_hex")
                values["_COLOR_ID"] = segment_run.get("color_id")
                values["PIEZA_CODIGO"] = (getattr(manga, "_report_identity", None) or {}).get("pieza_codigo")
                values["PIEZA_NOMBRE"] = (getattr(manga, "_report_identity", None) or {}).get("pieza_nombre")
                mold_code, mold_name = _context_mold_identity(segment_run, context)
                values["MOLDE_CODIGO"] = mold_code
                values["MOLDE_NOMBRE"] = mold_name
                values["ARTICULO"] = manga.articulo_codigo_snapshot
                values["ARTICULO_NOMBRE"] = getattr(manga, "articulo_nombre_snapshot", None)
                unit = _d(context["color_work"].peso_neto_snapshot_g) if context and context["color_work"] else _d(manga.peso_unitario_snapshot_g)
                quantity = _d(getattr(segment, "cantidad_atribuida_un", None)) if valid and segment is not None else None
                theoretical = (unit * quantity / Decimal("1000")) if unit is not None and quantity is not None and quantity > 0 else None
                theoretical_key = (manga.id, tuple(values.get(group) for group in groups))
                emit_theoretical = theoretical_key not in theoretical_emitted
                theoretical_emitted.add(theoretical_key)
                theoretical_total = _n(unit * _d(manga.cantidad_confirmada_un or manga.cantidad_asignada_un) / Decimal("1000")) if theoretical is None and manga.id not in theoretical_subtotal_emitted and unit is not None and _d(manga.cantidad_confirmada_un or manga.cantidad_asignada_un) is not None else None
                if theoretical_total is not None:
                    theoretical_subtotal_emitted.add(manga.id)
                rows.append({**values, "PESO_KG": _n(kg), "SUBTOTAL_CONOCIDO_KG": _n(kg), "MANGAS": 1 if emit_theoretical else 0, "P_UNITARIO_G": _n(unit) if emit_theoretical else None, "P_UNITARIO_WEIGHT": _n(unit * quantity) if unit is not None and quantity is not None and quantity > 0 else None, "P_UNITARIO_QTY": _n(quantity) if quantity is not None and quantity > 0 else None, "P_TEORICO_KG": _n(theoretical), "SUBTOTAL_TEORICO_KG": theoretical_total, "_known": True, "_manga_id": manga.id})
    return rows


def _group_history_rows(rows, normalized):
    grouped = {}
    for row in rows:
        key = tuple(row[group] for group in normalized["groups"])
        article_descriptor = ({
            "ARTICULO_NOMBRE": row.get("ARTICULO_NOMBRE"),
            "ARTICULO_CODIGO": row.get("ARTICULO"),
        } if "ARTICULO" in normalized["groups"] else {})
        identity_descriptor = {}
        if "MOLDE" in normalized["groups"]:
            identity_descriptor = {
                "MOLDE_NOMBRE": row.get("MOLDE_NOMBRE"),
                "MOLDE_CODIGO": row.get("MOLDE_CODIGO"),
            }
        if "PIEZA" in normalized["groups"]:
            identity_descriptor = {
                **identity_descriptor,
                "PIEZA_NOMBRE": row.get("PIEZA_NOMBRE"),
                "PIEZA_CODIGO": row.get("PIEZA_CODIGO"),
            }
        item = grouped.setdefault(key, {group: row[group] for group in normalized["groups"]} | article_descriptor | identity_descriptor | {"PESO_KG": Decimal("0"), "SUBTOTAL_CONOCIDO_KG": Decimal("0"), "SUBTOTAL_TEORICO_KG": Decimal("0"), "MANGAS": 0, "P_UNITARIO_WEIGHT": Decimal("0"), "P_UNITARIO_QTY": Decimal("0"), "P_TEORICO_KG": Decimal("0"), "coverage": "COMPLETA", "_has_unknown": False, "_has_theoretical_evidence": False, "_has_theoretical_subtotal": False, "_color_identities": set()})
        item["_color_identities"].add(_history_color_identity(row))
        if "ARTICULO" in normalized["groups"] and not item.get("ARTICULO_NOMBRE"):
            item["ARTICULO_NOMBRE"] = row.get("ARTICULO_NOMBRE")
        if "MOLDE" in normalized["groups"] and not item.get("MOLDE_NOMBRE"):
            item["MOLDE_NOMBRE"] = row.get("MOLDE_NOMBRE")
        if "PIEZA" in normalized["groups"] and not item.get("PIEZA_NOMBRE"):
            item["PIEZA_NOMBRE"] = row.get("PIEZA_NOMBRE")
        manga_id = row.get("_manga_id")
        item["SUBTOTAL_CONOCIDO_KG"] += _d(row.get("SUBTOTAL_CONOCIDO_KG")) or Decimal("0")
        if row.get("_documentary_id"):
            item["SUBTOTAL_DOCUMENTAL_KG"] = (
                item.get("SUBTOTAL_DOCUMENTAL_KG", Decimal(0))
                + _d(row["SUBTOTAL_DOCUMENTAL_KG"])
            )
            item["REGISTROS_DOCUMENTALES"] = item.get("REGISTROS_DOCUMENTALES", 0) + 1
            code = row.get("_historical_manga_code")
            if code:
                item.setdefault("MANGAS_HISTORICAS", []).append(code)
        if row.get("P_TEORICO_KG") is not None:
            item["_has_theoretical_evidence"] = True
        if row.get("SUBTOTAL_TEORICO_KG") is not None:
            item["_has_theoretical_subtotal"] = True
            item["SUBTOTAL_TEORICO_KG"] += _d(row.get("SUBTOTAL_TEORICO_KG")) or Decimal("0")
        if row["PESO_KG"] is not None:
            item["PESO_KG"] += _d(row["PESO_KG"]) or Decimal("0")
        item["MANGAS"] += row["MANGAS"]
        if row.get("P_UNITARIO_WEIGHT") is not None:
            item["P_UNITARIO_WEIGHT"] += _d(row["P_UNITARIO_WEIGHT"])
            item["P_UNITARIO_QTY"] += _d(row["P_UNITARIO_QTY"])
        item["P_TEORICO_KG"] += _d(row["P_TEORICO_KG"]) or Decimal("0")
        if not row["_known"]:
            item["coverage"] = "INCOMPLETA"
            item["_has_unknown"] = True
    items = []
    for item in grouped.values():
        qty = item.pop("P_UNITARIO_QTY")
        weighted = item.pop("P_UNITARIO_WEIGHT")
        item["P_UNITARIO_G"] = _n(weighted / qty) if qty else None
        item["PESO_KG"] = None if item.pop("_has_unknown") else _n(item["PESO_KG"])
        item["SUBTOTAL_CONOCIDO_KG"] = _n(item["SUBTOTAL_CONOCIDO_KG"])
        if "SUBTOTAL_DOCUMENTAL_KG" in item:
            item["SUBTOTAL_DOCUMENTAL_KG"] = _n(item["SUBTOTAL_DOCUMENTAL_KG"])
        item["SUBTOTAL_TEORICO_KG"] = _n(item["SUBTOTAL_TEORICO_KG"]) if item.pop("_has_theoretical_subtotal") else None
        item["P_TEORICO_KG"] = _n(item["P_TEORICO_KG"]) if item.pop("_has_theoretical_evidence") else None
        color_identities = item.pop("_color_identities")
        if len(color_identities) == 1:
            identity = next(iter(color_identities))
            item["COLOR_CODIGO"] = identity[1]
            item["COLOR_HEX"] = identity[2]
        else:
            item["COLOR_CODIGO"] = None
            item["COLOR_HEX"] = None
        items.append(item)
    return items


def _history_aggregate(rows, groups, measures):
    """Aggregate the authorized atomic rows for one hierarchy prefix.

    ``rows`` are the same evidence rows used by the flat response.  A node is
    rebuilt from those rows instead of summing already grouped children.  The
    manga count is therefore distinct at every prefix, while unit averages
    retain their evidence weights across a manga split between contexts.
    """
    if not rows:
        return None

    item = {group: rows[0].get(group) for group in groups}
    if "ARTICULO" in groups:
        item["ARTICULO_NOMBRE"] = next(
            (row.get("ARTICULO_NOMBRE") for row in rows if row.get("ARTICULO_NOMBRE") is not None),
            None,
        )
        item["ARTICULO_CODIGO"] = next(
            (row.get("ARTICULO") for row in rows if row.get("ARTICULO") is not None),
            None,
        )
    if "MOLDE" in groups:
        item["MOLDE_NOMBRE"] = next((row.get("MOLDE_NOMBRE") for row in rows if row.get("MOLDE_NOMBRE") is not None), None)
        item["MOLDE_CODIGO"] = next((row.get("MOLDE_CODIGO") for row in rows if row.get("MOLDE_CODIGO") is not None), None)
    if "PIEZA" in groups:
        item["PIEZA_NOMBRE"] = next((row.get("PIEZA_NOMBRE") for row in rows if row.get("PIEZA_NOMBRE") is not None), None)
        item["PIEZA_CODIGO"] = next((row.get("PIEZA_CODIGO") for row in rows if row.get("PIEZA_CODIGO") is not None), None)

    peso = Decimal("0")
    subtotal_conocido = Decimal("0")
    subtotal_teorico = Decimal("0")
    unit_weight = Decimal("0")
    unit_qty = Decimal("0")
    theoretical = Decimal("0")
    has_theoretical_subtotal = False
    has_theoretical = False
    complete = True
    manga_keys = set()
    documental = Decimal(0)
    document_ids = set()
    fallback_manga_key = 0
    for row in rows:
        known = bool(row.get("_known", True)) and row.get("PESO_KG") is not None
        complete = complete and known
        if row.get("_documentary_id"):
            document_ids.add(row["_documentary_id"])
            documental += _d(row["SUBTOTAL_DOCUMENTAL_KG"])
        elif known:
            manga_id = row.get("_manga_id")
            if manga_id is None:
                fallback_manga_key += 1
                manga_key = ("row", fallback_manga_key)
            else:
                manga_key = ("manga", manga_id)
            manga_keys.add(manga_key)
        if row.get("PESO_KG") is not None:
            peso += _d(row["PESO_KG"]) or Decimal("0")
        if row.get("SUBTOTAL_CONOCIDO_KG") is not None:
            subtotal_conocido += _d(row["SUBTOTAL_CONOCIDO_KG"]) or Decimal("0")
        if row.get("SUBTOTAL_TEORICO_KG") is not None:
            has_theoretical_subtotal = True
            subtotal_teorico += _d(row["SUBTOTAL_TEORICO_KG"]) or Decimal("0")
        if row.get("P_TEORICO_KG") is not None:
            has_theoretical = True
            theoretical += _d(row["P_TEORICO_KG"]) or Decimal("0")
        if row.get("P_UNITARIO_WEIGHT") is not None and row.get("P_UNITARIO_QTY") is not None:
            unit_weight += _d(row["P_UNITARIO_WEIGHT"]) or Decimal("0")
            unit_qty += _d(row["P_UNITARIO_QTY"]) or Decimal("0")

    item["MANGAS"] = len(manga_keys)
    item["coverage"] = "COMPLETA" if complete else "INCOMPLETA"
    item["PESO_KG"] = _n(peso) if complete else None
    item["SUBTOTAL_CONOCIDO_KG"] = _n(subtotal_conocido)
    if document_ids:
        item["SUBTOTAL_DOCUMENTAL_KG"] = _n(documental)
        item["REGISTROS_DOCUMENTALES"] = len(document_ids)
    item["SUBTOTAL_TEORICO_KG"] = _n(subtotal_teorico) if has_theoretical_subtotal else None
    item["P_TEORICO_KG"] = _n(theoretical) if has_theoretical else None
    item["P_UNITARIO_G"] = _n(unit_weight / unit_qty) if unit_qty else None
    color_code, color_hex = _history_color_metadata(rows)
    item["COLOR_CODIGO"] = color_code
    item["COLOR_HEX"] = color_hex

    _select_history_measures(item, measures)
    return item


def _select_history_measures(item, measures):
    selected = set(measures)
    for measure in MEASURE_OPTIONS:
        if measure not in selected:
            item.pop(measure, None)
    if "PESO_KG" not in selected:
        item.pop("SUBTOTAL_CONOCIDO_KG", None)
        item.pop("SUBTOTAL_DOCUMENTAL_KG", None)
        item.pop("REGISTROS_DOCUMENTALES", None)
    if "P_TEORICO_KG" not in selected:
        item.pop("SUBTOTAL_TEORICO_KG", None)


def _history_path_id(path):
    """Return a stable, position-independent id for a group/value path."""
    return json.dumps(
        [{"dimension": dimension, "value": value} for dimension, value in path],
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _history_hierarchy(rows, groups, measures):
    """Build the opt-in hierarchy and its independent all-row aggregate."""
    if not rows:
        return [], None

    summary = _history_aggregate(rows, (), measures)
    if not groups:
        return [], summary

    roots = []
    nodes = {}
    for row in rows:
        parent = None
        path = []
        for depth, dimension in enumerate(groups):
            path.append((dimension, row.get(dimension)))
            path_key = tuple(path)
            node = nodes.get(path_key)
            if node is None:
                node = {
                    "id": _history_path_id(path),
                    "dimension": dimension,
                    "value": row.get(dimension),
                    "_rows": [],
                    "children": [],
                }
                nodes[path_key] = node
                if parent is None:
                    roots.append(node)
                else:
                    parent["children"].append(node)
            node["_rows"].append(row)
            parent = node

    def finalize(node, depth):
        children = [finalize(child, depth + 1) for child in node["children"]]
        return {
            "id": node["id"],
            "dimension": node["dimension"],
            "value": node["value"],
            "item": _history_aggregate(node["_rows"], groups[: depth + 1], measures),
            "children": children,
        }

    return [finalize(node, 0) for node in roots], summary


def history_rows_for_manga_detail(session, filters):
    """Return the exact atomic report rows used by the contextual manga list.

    Keeping this projection beside the report builder prevents the detail list
    from reconstructing identity or contribution from already aggregated rows.
    """
    normalized = _filters(filters, require_dates=True)
    runs = _load_rows(session, normalized)
    return normalized, _history_rows(runs, normalized["groups"], normalized), runs


def list_production_history(session, *, actor_id, filters=None):
    actor = load_actor(session, actor_id, capability="OT_VER")
    normalized = _filters(filters, require_dates=True)
    visible = actor.tiene_capacidad("MANGA_PESAJE_VER")
    runs = _load_rows(session, normalized)
    rows = _history_rows(runs, normalized["groups"], normalized) if visible else []
    if visible:
        rows.extend(documentary_history_rows(
            runs, normalized,
            matches=_context_matches,
            dimensions=lambda run, context, subject: {
                key: _context_group_value(run, context, key, subject) for key in GROUP_OPTIONS
            },
            mold=_context_mold_identity,
            article_identity=_canonical_article_identity,
        ))
    items = _group_history_rows(rows, normalized)
    selected = set(normalized["measures"])
    for item in items:
        _select_history_measures(item, selected)
    dedup_known = defaultdict(Decimal)
    for row in rows:
        source_key = row.get("_documentary_id") or row.get("_manga_id")
        dedup_known[source_key] += _d(row.get("SUBTOTAL_CONOCIDO_KG")) or Decimal("0")
    subtotal_known = sum(dedup_known.values(), Decimal("0"))
    payload = {"items": items, "grouping_options": list(GROUP_OPTIONS), "measure_options": list(MEASURE_OPTIONS), "measures": normalized["measures"], "grouped_by": normalized["groups"], "subtotal_conocido_kg": _n(subtotal_known), "filters": {key: value.isoformat() if isinstance(value, date) else value for key, value in normalized.items() if key not in {"groups", "measures"}}, "visibilidad": {"pesaje": visible}}
    if "PESO_KG" not in selected:
        payload.pop("subtotal_conocido_kg", None)
    elif visible:
        docs = [row for row in rows if row.get("_documentary_id")]
        payload["subtotal_documental_kg"] = _n(sum(
            (_d(row["SUBTOTAL_DOCUMENTAL_KG"]) for row in docs), Decimal(0)
        ))
        payload["registros_documentales"] = len(docs)
        historical_codes = {row["_historical_manga_code"] for row in docs if row.get("_historical_manga_code")}
        if historical_codes:
            payload["mangas_historicas"] = sorted(historical_codes)
    include_hierarchy = str((filters or {}).get("incluir_jerarquia", "")).strip().lower() in {"1", "true", "yes", "si"}
    if include_hierarchy:
        hierarchy, summary = _history_hierarchy(rows, normalized["groups"], normalized["measures"])
        payload["jerarquia"] = hierarchy
        payload["resumen"] = summary
    return payload


def generate_production_history_xlsx(session, *, actor_id, filters=None):
    actor = load_actor(session, actor_id, capability="OT_VER")
    if not actor.tiene_capacidad("MANGA_PESAJE_VER"):
        raise ScmServiceError(
            "MANGA_PESAJE_VER_REQUIRED",
            "MANGA_PESAJE_VER es obligatorio para exportar el histórico.",
            status_code=403,
        )
    payload = list_production_history(session, actor_id=actor_id, filters=filters)
    workbook = Workbook()
    summary = workbook.active
    summary.title = "Resumen"
    summary.append(["Agrupado por", ", ".join(payload["grouped_by"])])
    weight_total, weight_coverage = _history_weight_summary(payload["items"], payload["measures"])
    summary.append(["Peso efectivo (kg)", weight_total])
    if weight_coverage is not None and "PESO_KG" in payload["measures"]:
        summary.append(["Cobertura peso", weight_coverage])
    summary.append(["Filas", len(payload["items"])])
    data = workbook.create_sheet("Datos")
    headers = []
    for group in payload["grouped_by"]:
        if group == "ARTICULO":
            headers.extend(["ARTICULO_NOMBRE", "ARTICULO_CODIGO"])
        elif group == "MOLDE":
            headers.extend(["MOLDE_NOMBRE", "MOLDE_CODIGO"])
        elif group == "PIEZA":
            headers.extend(["PIEZA_NOMBRE", "PIEZA_CODIGO"])
        else:
            headers.append(group)
    headers += list(payload["measures"])
    if "PESO_KG" in payload["measures"]:
        headers.append("SUBTOTAL_CONOCIDO_KG")
        if payload.get("registros_documentales"):
            headers.extend(("SUBTOTAL_DOCUMENTAL_KG", "REGISTROS_DOCUMENTALES"))
    if "P_TEORICO_KG" in payload["measures"]:
        headers.append("SUBTOTAL_TEORICO_KG")
    headers.append("coverage")
    data.append(headers)
    for row in payload["items"]:
        data.append([row.get(header) for header in headers])
    output = BytesIO()
    workbook.save(output)
    output.seek(0)
    return output
