from decimal import Decimal
from uuid import UUID, uuid4

import pytest

from app import db
from app.models.scm_auditoria import ScmEvento
from app.models.scm_catalogos import ScmCapacidad
from app.models.scm_inventory_kg import (
    ScmExistenciaMangaKg,
    ScmMovimientoInventarioKg,
    ScmRetiroArmadoKg,
    ScmUnidadFisicaKg,
)
from app.models.scm_ot import (
    ScmEtiquetaManga,
    ScmManga,
    ScmPesajeManga,
    ScmTrabajoColor,
    ScmTrabajoOt,
    ScmTramoMangaTrabajo,
)
from app.services.scm_report_reassignment_service import (
    apply_report_reassignment,
    get_report_reassignment,
)
from app.services.scm_service_support import ScmServiceError
from app.services.scm_kg_custody_service import (
    configure_kg_measurement_context,
    reserve_kg_unit,
    withdraw_kg_unit,
)
from app.services.scm_kg_production_service import close_productive_document_kg
from app.services.scm_warehouse_service import decide_manga_quality
from test_scm_kg_custody import _grant_capabilities, _received


def _grant_report_capabilities(actor):
    _grant_capabilities(
        actor,
        (
            "PICKING_PREPARAR",
            "PICKING_DESPACHAR",
            "MANGA_REATRIBUIR_REPORTE_RETIRADO",
            "MANGA_PESAJE_VER",
            "ALMACEN_CONFIG_ADMINISTRAR",
        ),
    )


def _target_work(source, actor):
    target = ScmTrabajoOt(
        orden_trabajo_id=source.orden_trabajo_id,
        codigo=f"{source.codigo}-REPORTE-{uuid4().hex[:8]}",
        tipo="COLOR",
        secuencia=source.secuencia + 10,
        estado="PLANIFICADO",
        orden_operacion_id=source.orden_operacion_id,
        cantidad_objetivo_un=0,
        cantidad_confirmada_un=0,
        created_by_id=actor.id,
    )
    target_color = ScmTrabajoColor(
        trabajo=target,
        corrida_fabricacion_id=source.trabajo_color.corrida_fabricacion_id,
        molde_codigo_snapshot=source.trabajo_color.molde_codigo_snapshot,
        color_id_snapshot=source.trabajo_color.color_id_snapshot,
        color_nombre_snapshot=source.trabajo_color.color_nombre_snapshot,
        receta_revision_id_snapshot=source.trabajo_color.receta_revision_id_snapshot,
        receta_hash_snapshot=source.trabajo_color.receta_hash_snapshot,
        cavidades_snapshot=source.trabajo_color.cavidades_snapshot,
        peso_neto_snapshot_g=source.trabajo_color.peso_neto_snapshot_g,
        peso_colada_snapshot_g=source.trabajo_color.peso_colada_snapshot_g,
    )
    db.session.add_all([target, target_color])
    db.session.commit()
    return target


def _withdrawn_context(app):
    ctx = _received(app)
    actor = ctx["actor"]
    _grant_report_capabilities(actor)
    existence = ctx["existence"]
    released = decide_manga_quality(
        db.session,
        actor_id=actor.id,
        existence_id=existence.id,
        operation_id=uuid4(),
        data={"decision": "LIBERADA", "motivo": "Evidencia de prueba", "version": existence.version},
    )
    unit = db.session.get(ScmUnidadFisicaKg, UUID(released["existencia"]["unidad_fisica_kg_id"]))
    configured = configure_kg_measurement_context(
        db.session,
        actor_id=actor.id,
        unit_id=unit.id,
        operation_id=uuid4(),
        data={"version": unit.version, "modo_lectura": "NET_DIRECTO"},
    )
    reserved = reserve_kg_unit(
        db.session,
        actor_id=actor.id,
        unit_id=unit.id,
        operation_id=uuid4(),
        data={"version": configured["unit"]["version"], "documento_destino_tipo": "OA", "documento_destino_id": "OA-REPORT"},
    )
    withdraw_kg_unit(
        db.session,
        actor_id=actor.id,
        unit_id=unit.id,
        operation_id=uuid4(),
        data={"version": reserved["unit"]["version"]},
    )
    manga = ctx["manga"]
    source = manga.trabajo
    target = _target_work(source, actor)
    # Current production examples include legacy final mangas without a
    # tramo. This is still unambiguous because the canonical origin is known.
    for segment in list(manga.tramos_trabajo):
        db.session.delete(segment)
    db.session.commit()
    return ctx, actor, manga, source, target


def test_report_reassignment_is_append_only_and_replay_safe(app):
    with app.app_context():
        ctx, actor, manga, source, target = _withdrawn_context(app)
        counts_before = {
            "manga": ScmManga.query.count(),
            "pesaje": ScmPesajeManga.query.count(),
            "existencia": ScmExistenciaMangaKg.query.count(),
            "unidad": ScmUnidadFisicaKg.query.count(),
            "movimiento": ScmMovimientoInventarioKg.query.count(),
            "retiro": ScmRetiroArmadoKg.query.count(),
            "etiqueta": ScmEtiquetaManga.query.count(),
        }
        operation_id = uuid4()
        payload = {
            "destino_trabajo_ot_id": str(target.id),
            "version": manga.version,
            "motivo": "La manga retirada pertenece a la jornada correcta del reporte.",
        }
        response = apply_report_reassignment(
            db.session,
            actor_id=actor.id,
            manga_id=manga.public_id,
            operation_id=operation_id,
            data=payload,
        )
        assert response["mutaciones_productivas"] == {
            "manga": False,
            "pesaje": False,
            "inventario": False,
            "retiro": False,
            "etiquetas": False,
        }
        correction = response["correccion"]
        assert correction["destino"]["trabajo_id"] == str(target.id)
        assert correction["evidencia"]["retiro_estado"] == "ABIERTO"
        replay = apply_report_reassignment(
            db.session,
            actor_id=actor.id,
            manga_id=manga.public_id,
            operation_id=operation_id,
            data=payload,
        )
        assert replay == response
        assert counts_before == {
            "manga": ScmManga.query.count(),
            "pesaje": ScmPesajeManga.query.count(),
            "existencia": ScmExistenciaMangaKg.query.count(),
            "unidad": ScmUnidadFisicaKg.query.count(),
            "movimiento": ScmMovimientoInventarioKg.query.count(),
            "retiro": ScmRetiroArmadoKg.query.count(),
            "etiqueta": ScmEtiquetaManga.query.count(),
        }
        detail = get_report_reassignment(db.session, actor_id=actor.id, manga_id=manga.public_id)
        assert detail["correccion"]["id"] == correction["id"]
        assert ScmEvento.query.filter_by(tipo="MANGA_REPORTE_RETIRO_REATRIBUIDA").count() == 1


def test_report_reassignment_requires_explicit_capability(app):
    with app.app_context():
        ctx = _received(app)
        with pytest.raises(ScmServiceError) as denied:
            apply_report_reassignment(
                db.session,
                actor_id=ctx["actor"].id,
                manga_id=ctx["manga"].public_id,
                operation_id=uuid4(),
                data={
                    "destino_trabajo_ot_id": str(uuid4()),
                    "version": ctx["manga"].version,
                    "motivo": "No debe aplicar sin capacidad.",
                },
            )
        assert denied.value.code == "CAPABILITY_REQUIRED"
        assert denied.value.status_code == 403


def test_report_reassignment_rejects_incompatible_target_and_multitramos(app):
    with app.app_context():
        _ctx, actor, manga, source, target = _withdrawn_context(app)
        target.trabajo_color.color_id_snapshot = source.trabajo_color.color_id_snapshot + 1
        db.session.commit()
        with pytest.raises(ScmServiceError) as incompatible:
            apply_report_reassignment(
                db.session,
                actor_id=actor.id,
                manga_id=manga.public_id,
                operation_id=uuid4(),
                data={"destino_trabajo_ot_id": str(target.id), "version": manga.version, "motivo": "No debe aplicar"},
            )
        assert incompatible.value.code == "REPORT_REASSIGNMENT_INCOMPATIBLE"

        target.trabajo_color.color_id_snapshot = source.trabajo_color.color_id_snapshot
        # One coherent closed tramo is acceptable; two are deliberately not.
        assignment_id = manga.asignacion_personal_trabajo_id
        if assignment_id is None:
            db.session.rollback()
            pytest.fail("La manga de prueba no expuso asignacion personal para construir el caso multitramos")
        db.session.add(ScmTramoMangaTrabajo(
            manga_id=manga.id,
            asignacion_plan_id=manga.asignacion_id,
            trabajo_ot_id=source.id,
            asignacion_personal_trabajo_id=assignment_id,
            secuencia=1,
            estado="CERRADO",
            cantidad_inicio_un=0,
            cantidad_atribuida_un=0,
            created_by_id=actor.id,
        ))
        db.session.add(ScmTramoMangaTrabajo(
            manga_id=manga.id,
            asignacion_plan_id=manga.asignacion_id,
            trabajo_ot_id=source.id,
            asignacion_personal_trabajo_id=assignment_id,
            secuencia=2,
            estado="CERRADO",
            cantidad_inicio_un=0,
            cantidad_atribuida_un=0,
            created_by_id=actor.id,
        ))
        db.session.commit()
        with pytest.raises(ScmServiceError) as ambiguous:
            apply_report_reassignment(
                db.session,
                actor_id=actor.id,
                manga_id=manga.public_id,
                operation_id=uuid4(),
                data={"destino_trabajo_ot_id": str(target.id), "version": manga.version, "motivo": "No debe aplicar"},
            )
        assert ambiguous.value.code == "MANGA_MULTITRAMO_AMBIGUA"
