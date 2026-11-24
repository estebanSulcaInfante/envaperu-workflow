from uuid import UUID, uuid4

import pytest

from app import db
from app.models.registro import RegistroDiarioProduccion
from app.services.scm_historical_kg_promotion_service import validate_historical_documentary_weighing
from app.services.scm_historical_manga_service import register_historical_mangas
from app.services.scm_kg_custody_service import resolve_kg_outgoing, resolve_kg_return
from app.models.scm_ot import ScmPesajeManga
from app.services.scm_ot_service import _manga_code, get_ot
from app.services.scm_production_reports_service import list_production_history
from app.services.scm_service_support import ScmServiceError
from app.services.scm_weighing_service import get_manga_weighing, resolve_manga_web_ficha
from test_scm_historical_kg_promotion_service import _command, _grant, _prepare


@pytest.mark.parametrize(("ot", "short"), (("OT-000570", "570"), ("OT-001388", "1388")))
def test_manga_code_preserves_significant_ot_digits(ot, short):
    assert _manga_code("OF-000154", ot, 3) == f"OF000154-OT{short}-M003"


def test_historical_registration_requires_both_write_capabilities(app):
    with app.app_context():
        actor, document = _prepare(app)
        _grant(actor, "PESAJE_CORRECCION_APROBAR", "Aprobar corrección de pesaje")
        for role in actor.roles:
            role.capacidades[:] = [cap for cap in role.capacidades if cap.codigo != "OPERACION_CORREGIR"]
        db.session.flush()
        with pytest.raises(ScmServiceError) as refusal:
            register_historical_mangas(db.session, actor_id=actor.id, operation_id=uuid4(), data={
                "pesajes": [{"pesaje_historico_id": str(document.public_id), "version": document.version}],
                "motivo": "Entrega histórica a Armado confirmada por Producción.",
            })
        assert refusal.value.status_code == 403
        assert refusal.value.details == {"capability": "OPERACION_CORREGIR"}


def test_historical_manga_is_searchable_by_code_with_weight_and_no_physical_actions(app):
    with app.app_context():
        actor, document = _prepare(app)
        for code in (
            "PESAJE_CORRECCION_APROBAR", "OPERACION_CORREGIR", "MANGA_PESAJE_VER", "OT_VER",
            "ABASTECIMIENTO_VER", "PICKING_PREPARAR", "PICKING_DESPACHAR",
        ):
            _grant(actor, code, code)
        validate_historical_documentary_weighing(db.session, actor_id=actor.id, operation_id=uuid4(), data=_command(document))
        result = register_historical_mangas(db.session, actor_id=actor.id, operation_id=uuid4(), data={
            "pesajes": [{"pesaje_historico_id": str(document.public_id), "version": document.version}],
            "motivo": "Entrega histórica a Armado confirmada por Producción.",
        })
        manga = result["mangas"][0]
        ficha = resolve_manga_web_ficha(db.session, actor_id=actor.id, entrada=manga["codigo"])
        assert ficha["manga"]["codigo"] == manga["codigo"]
        assert ficha["manga"]["id"] == manga["id"]
        assert ficha["pesaje"]["peso_neto_kg"] == "23.400"
        assert ficha["inventario_kg"]["estado_logistico"] is None
        assert ficha["inventario_kg"]["unidad_id"] is None
        assert ficha["regularizacion_historica"]["linea_fuente"] == document.linea_fuente
        assert ficha["regularizacion_historica"]["estado_entrega"] == "ENTREGA_ARMADO_DOCUMENTADA"
        assert ficha["acciones"] == {}
        ot_public_id = db.session.get(RegistroDiarioProduccion, document.ot_id).public_id
        ot = get_ot(db.session, actor_id=actor.id, public_id=ot_public_id)["ot"]
        work = next(work for work in ot["trabajos_color"] if work["id"] == str(document.trabajo_ot_id))
        row = work["mangas_regularizadas"][0]
        assert row["public_id"] == manga["id"]
        assert row["kg_medido"] == "23.400"
        assert row["estado"] == "RETIRADA_ARMADO"
        assert all(existing["public_id"] != manga["id"] for existing in work["mangas"])
        weighing = get_manga_weighing(db.session, actor_id=actor.id, manga_id=UUID(manga["id"]))
        assert weighing["regularizado"] is True
        assert weighing["vigente"]["fecha_local_pesaje"] == "2026-08-11"
        assert weighing["vigente"]["tara_kg"] == "0.000"
        assert weighing["vigente"]["pesada_at"] is None
        assert ScmPesajeManga.query.count() == 0
        history = list_production_history(db.session, actor_id=actor.id, filters={
            "agrupar": "OT", "fecha_desde": "2026-08-11", "fecha_hasta": "2026-08-11",
        })
        assert history["subtotal_documental_kg"] == history["subtotal_conocido_kg"] == 23.4
        assert history["registros_documentales"] == 1
        assert history["mangas_historicas"] == [manga["codigo"]]
        for resolve in (resolve_kg_return, resolve_kg_outgoing):
            with pytest.raises(ScmServiceError) as refusal:
                resolve(db.session, actor_id=actor.id, code=manga["codigo"])
            assert refusal.value.code == "KG_UNIT_NOT_FOUND"
