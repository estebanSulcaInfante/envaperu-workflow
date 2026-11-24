"""Report-only reassignment for a final KG manga already withdrawn."""

from decimal import Decimal
from uuid import UUID

from sqlalchemy import select

from app.extensions import db
from app.models.scm_auditoria import ScmEvento
from app.models.scm_inventory_kg import (
    ScmDivisionUnidadKg,
    ScmExistenciaMangaKg,
    ScmMedicionUnidadKg,
    ScmRetiroArmadoKg,
    ScmRetiroArmadoKgItem,
    ScmUnidadFisicaKg,
)
from app.models.scm_ot import ScmManga, ScmPesajeManga, ScmTrabajoOt
from app.models.scm_ot import ScmCorreccionAsignacionManga, ScmCorreccionPesajeManga
from app.models.scm_correccion_reporte_retiro_kg import (
    ScmCorreccionReporteRetiroKg,
)
from app.services.scm_ot_service import _complete_operation, _event, _reserve_operation
from app.services.scm_service_support import (
    ScmServiceError,
    acquire_kg_productive_write_lock,
    expected_version,
    load_actor,
    reject_unknown_fields,
    required_text,
)


CAPABILITY = "MANGA_REATRIBUIR_REPORTE_RETIRADO"
READ_CAPABILITY = "MANGA_PESAJE_VER"
_FINAL_STATES = {
    "PESADA",
    "ETIQUETADA_FINAL",
    "PENDIENTE_RECEPCION_ALMACEN",
    "RECIBIDA",
}
_OPEN_WORK_STATES = {"PLANIFICADO", "EN_EJECUCION", "PAUSADO", "COMPLETADO"}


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


def _load_manga(session, manga_id, *, lock=False):
    query = select(ScmManga).where(ScmManga.public_id == manga_id)
    if lock:
        query = query.with_for_update()
    manga = session.scalar(query)
    if manga is None:
        raise ScmServiceError("MANGA_NOT_FOUND", "La manga no existe.", status_code=404)
    return manga


def _compatibility(source, target, manga):
    source_color = source.trabajo_color
    target_color = target.trabajo_color
    source_article = manga.lote_articulo.articulo_id if manga.lote_articulo else None
    target_article_ids = {
        salida.articulo_scm_id
        for salida in target.orden_operacion.salidas
        if salida.corrida_fabricacion_id == target_color.corrida_fabricacion_id
    }
    checks = {
        "maquina_id": [source.orden_trabajo.maquina_id, target.orden_trabajo.maquina_id],
        "orden_operacion_id": [str(source.orden_operacion_id), str(target.orden_operacion_id)],
        "corrida_fabricacion_id": [str(source_color.corrida_fabricacion_id), str(target_color.corrida_fabricacion_id)],
        "color_id": [source_color.color_id_snapshot, target_color.color_id_snapshot],
        "receta_revision_id": [source_color.receta_revision_id_snapshot, target_color.receta_revision_id_snapshot],
        "receta_hash": [source_color.receta_hash_snapshot, target_color.receta_hash_snapshot],
        "articulo_scm_id": [source_article, source_article if source_article in target_article_ids else None],
    }
    return checks, [field for field, values in checks.items() if values[0] != values[1]]


def _load_withdrawal_evidence(session, manga, weighing):
    existence = session.scalar(
        select(ScmExistenciaMangaKg).where(ScmExistenciaMangaKg.manga_id == manga.id)
    )
    if existence is None or existence.unidad_fisica_kg_id is None:
        raise ScmServiceError(
            "KG_RETIRO_EVIDENCE_REQUIRED",
            "La manga no conserva una identidad KG vinculada a su retiro.",
            status_code=409,
        )
    unit = session.get(ScmUnidadFisicaKg, existence.unidad_fisica_kg_id)
    item = None
    if unit is not None:
        item = session.scalar(
            select(ScmRetiroArmadoKgItem)
            .where(ScmRetiroArmadoKgItem.unidad_id == unit.id)
            .join(ScmRetiroArmadoKg)
            .where(ScmRetiroArmadoKg.estado == "ABIERTO")
        )
    if (
        unit is None
        or unit.estado != "ACTIVA"
        or unit.estado_logistico != "RETIRADA_ARMADO"
        or item is None
        or item.retiro is None
    ):
        raise ScmServiceError(
            "KG_RETIRO_EVIDENCE_REQUIRED",
            "Se requiere un retiro KG abierto y vigente para la manga.",
            status_code=409,
        )
    if existence.pesaje_public_id and existence.pesaje_public_id != weighing.public_id:
        raise ScmServiceError(
            "KG_RETIRO_EVIDENCE_REQUIRED",
            "La existencia retirada no corresponde al pesaje final vigente de la manga.",
            status_code=409,
        )
    if Decimal(item.neto_entregado_kg) != Decimal(weighing.peso_fisico_neto_kg):
        raise ScmServiceError(
            "KG_RETIRO_WEIGHT_MISMATCH",
            "El retiro no coincide con el peso final vigente de la manga.",
            status_code=409,
        )
    if session.scalar(
        select(ScmDivisionUnidadKg.id).where(ScmDivisionUnidadKg.padre_id == unit.id)
    ) or session.scalar(
        select(ScmMedicionUnidadKg.id).where(ScmMedicionUnidadKg.unidad_id == unit.id)
    ):
        raise ScmServiceError(
            "KG_RETIRO_GENEALOGIA_AMBIGUA",
            "La identidad retirada tiene división o medición posterior.",
            status_code=409,
        )
    return existence, unit, item


def _validate(session, manga, target_work_id, version, *, lock=False):
    if manga.estado not in _FINAL_STATES:
        raise ScmServiceError(
            "MANGA_FINAL_REQUIRED",
            "Solo se puede corregir una manga con pesaje final vigente.",
            status_code=409,
        )
    if manga.version != version:
        raise ScmServiceError(
            "VERSION_CONFLICT",
            "La manga fue modificada por otra operacion.",
            status_code=409,
        )
    if manga.trabajo is None or manga.lote_articulo is None:
        raise ScmServiceError("MANGA_IDENTITY_INCOMPLETE", "La manga no conserva identidad de Trabajo y articulo.", status_code=409)
    article = manga.lote_articulo.articulo
    if article is None or str(article.unidad_inventario or "").upper() != "KG":
        raise ScmServiceError(
            "KG_ARTICLE_REQUIRED",
            "La reatribucion documental solo aplica a mangas de fabricacion KG.",
            status_code=409,
        )
    source = manga.trabajo
    target = session.get(ScmTrabajoOt, target_work_id)
    if target is None:
        raise ScmServiceError("TARGET_WORK_NOT_FOUND", "El Trabajo destino no existe.", status_code=404)
    if source.id == target.id:
        raise ScmServiceError("SAME_WORK", "El destino debe ser distinto del origen.", status_code=409)
    if source.tipo != "COLOR" or target.tipo != "COLOR" or source.trabajo_color is None or target.trabajo_color is None:
        raise ScmServiceError("COLOR_WORK_REQUIRED", "Origen y destino deben ser Trabajos de color.", status_code=409)
    if source.estado not in _OPEN_WORK_STATES or target.estado not in _OPEN_WORK_STATES:
        raise ScmServiceError("WORK_TERMINAL", "Origen y destino deben conservar un Trabajo no anulado.", status_code=409)
    if source.orden_trabajo.tipo_ot != "FABRICACION" or target.orden_trabajo.tipo_ot != "FABRICACION":
        raise ScmServiceError("FABRICATION_OT_REQUIRED", "La correccion solo aplica a OTs de fabricacion.", status_code=409)
    if source.orden_trabajo.estado == "ANULADA" or target.orden_trabajo.estado == "ANULADA":
        raise ScmServiceError("OT_TERMINAL", "La OT origen y destino no puede estar anulada.", status_code=409)
    segments = [item for item in manga.tramos_trabajo if str(item.estado).upper() != "ANULADO"]
    if len(segments) > 1:
        raise ScmServiceError("MANGA_MULTITRAMO_AMBIGUA", "La manga no tiene un unico tramo fisico del origen.", status_code=409)
    if len(segments) == 1 and (
        segments[0].trabajo_ot_id != source.id
        or str(segments[0].estado).upper() != "CERRADO"
    ):
        raise ScmServiceError("MANGA_MULTITRAMO_AMBIGUA", "El tramo fisico no es un unico cierre coherente del origen.", status_code=409)
    if len(segments) == 0 and getattr(manga, "controles_peso", None):
        raise ScmServiceError("MANGA_HISTORY_AMBIGUOUS", "La manga sin tramo conserva controles que requieren conciliacion.", status_code=409)
    weighing = session.scalar(
        select(ScmPesajeManga)
        .where(ScmPesajeManga.manga_id == manga.id, ScmPesajeManga.estado == "VIGENTE")
        .order_by(ScmPesajeManga.id.desc())
    )
    if weighing is None:
        raise ScmServiceError("FINAL_WEIGHING_REQUIRED", "La manga no tiene un pesaje final vigente.", status_code=409)
    existence, unit, item = _load_withdrawal_evidence(session, manga, weighing)
    checks, mismatches = _compatibility(source, target, manga)
    if mismatches:
        raise ScmServiceError(
            "REPORT_REASSIGNMENT_INCOMPATIBLE",
            "El destino no conserva la identidad tecnica de la manga.",
            status_code=409,
            details={"mismatches": mismatches, "checks": checks},
        )
    if session.scalar(
        select(ScmCorreccionAsignacionManga.id).where(
            ScmCorreccionAsignacionManga.manga_id == manga.id
        )
    ):
        raise ScmServiceError(
            "KG5_CORRECTION_ALREADY_APPLIED",
            "La manga ya tiene una correccion KG-005; no se encadenan atribuciones.",
            status_code=409,
        )
    if session.scalar(
        select(ScmCorreccionPesajeManga.id).where(
            ScmCorreccionPesajeManga.pesaje_id == weighing.id,
            ScmCorreccionPesajeManga.estado == "APLICADA",
        )
    ):
        raise ScmServiceError(
            "WEIGHING_CORRECTION_ALREADY_APPLIED",
            "El pesaje tiene una correccion vigente incompatible con esta atribucion.",
            status_code=409,
        )
    existing = session.scalar(
        select(ScmCorreccionReporteRetiroKg).where(ScmCorreccionReporteRetiroKg.manga_id == manga.id)
    )
    if existing is not None:
        raise ScmServiceError(
            "REPORT_REASSIGNMENT_ALREADY_APPLIED",
            "La manga ya tiene una correccion de reporte.",
            status_code=409,
            details={"correccion": existing.to_dict()},
        )
    return {
        "source": source,
        "target": target,
        "weighing": weighing,
        "existence": existence,
        "unit": unit,
        "item": item,
        "checks": checks,
    }


def apply_report_reassignment(session, *, actor_id, manga_id, operation_id, data):
    actor = load_actor(session, actor_id, capability=CAPABILITY)
    endpoint = f"/mangas/{manga_id}/correcciones-reporte-retiro"
    operation, replay = _reserve_operation(session, operation_id, endpoint, actor, data)
    if replay is not None:
        return replay
    reject_unknown_fields(data, allowed={"destino_trabajo_ot_id", "version", "motivo"})
    target_work_id = _uuid(data.get("destino_trabajo_ot_id"), field="destino_trabajo_ot_id")
    version = expected_version(data.get("version"))
    reason = required_text(data.get("motivo"), field="motivo", max_length=500)
    acquire_kg_productive_write_lock(session)
    manga = _load_manga(session, manga_id, lock=True)
    result = _validate(session, manga, target_work_id, version, lock=True)
    source, target = result["source"], result["target"]
    evidence = {
        "manga_version": version,
        "pesaje_id": result["weighing"].id,
        "peso_neto_kg": f"{Decimal(result['weighing'].peso_fisico_neto_kg):.3f}",
        "unidad_id": str(result["unit"].id),
        "retiro_id": str(result["item"].retiro_id),
        "retiro_item_id": str(result["item"].id),
        "retiro_estado": result["item"].retiro.estado,
        "compatibilidad": result["checks"],
    }
    correction = ScmCorreccionReporteRetiroKg(
        manga_id=manga.id,
        pesaje_id=result["weighing"].id,
        unidad_id=result["unit"].id,
        retiro_id=result["item"].retiro_id,
        retiro_item_id=result["item"].id,
        origen_ot_id=source.orden_trabajo_id,
        origen_trabajo_ot_id=source.id,
        destino_ot_id=target.orden_trabajo_id,
        destino_trabajo_ot_id=target.id,
        manga_version_observada=version,
        motivo=reason,
        evidencia_json=evidence,
        actor_id=actor.id,
        operation_id=operation.operation_id,
    )
    session.add(correction)
    session.flush()
    response = {
        "correccion": correction.to_dict(),
        "mutaciones_productivas": {
            "manga": False,
            "pesaje": False,
            "inventario": False,
            "retiro": False,
            "etiquetas": False,
        },
    }
    session.add(_event("SCM_MANGA", manga.public_id, "MANGA_REPORTE_RETIRO_REATRIBUIDA", actor, operation, response))
    _complete_operation(operation, response)
    session.commit()
    return response


def get_report_reassignment(session, *, actor_id, manga_id):
    load_actor(session, actor_id, capability=READ_CAPABILITY)
    manga = _load_manga(session, manga_id)
    correction = session.scalar(
        select(ScmCorreccionReporteRetiroKg).where(ScmCorreccionReporteRetiroKg.manga_id == manga.id)
    )
    if correction is None:
        raise ScmServiceError("REPORT_REASSIGNMENT_NOT_FOUND", "La manga no tiene correccion de reporte.", status_code=404)
    return {"correccion": correction.to_dict()}
