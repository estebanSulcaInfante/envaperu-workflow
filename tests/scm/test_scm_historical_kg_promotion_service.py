from uuid import UUID, uuid4

import pytest

from app import db
from app.models.scm_articulos import ScmArticulo
from app.models.scm_auditoria import ScmEvento, ScmOperacion
from app.models.scm_catalogos import ScmCapacidad
from app.models.scm_inventory_kg import (
    ScmExistenciaMangaKg,
    ScmMovimientoInventarioKg,
)
from app.models.scm_ot import ScmPesajeManga
from app.models.scm_production_orders import ScmOrdenOperacionSalida
from app.models.scm_pesaje_historico import ScmPesajeHistoricoDocumental
from app.services import scm_historical_kg_promotion_service as promotion
from app.services.scm_historical_kg_promotion_service import (
    validate_historical_documentary_weighing,
    get_historical_documentary_weighing,
)
from app.services.scm_historical_weighing_service import (
    register_historical_documentary_weighing,
)
from app.services.scm_service_support import ScmServiceError
from test_scm_ot_service import _seed_aggregate_color_work


def _grant(actor, code, name):
    capability = ScmCapacidad.query.filter_by(codigo=code).first()
    if capability is None:
        capability = ScmCapacidad(codigo=code, nombre=name)
        db.session.add(capability)
        db.session.flush()
    role = actor.roles[0]
    if capability not in role.capacidades:
        role.capacidades.append(capability)
    db.session.flush()


def _prepare(app):
    actor, _approver, _order, _run, _output, line, _header, created = (
        _seed_aggregate_color_work(operational_date="2026-08-11")
    )
    salida = db.session.get(
        ScmOrdenOperacionSalida,
        UUID(line["orden_operacion_salida_id"]),
    )
    article = db.session.get(ScmArticulo, salida.articulo_scm_id)
    article.unidad_inventario = "KG"
    _grant(actor, "PESAJE_HISTORICO_REGISTRAR", "Registrar pesaje historico")
    _grant(actor, "PESAJE_HISTORICO_VALIDAR_DOCUMENTAL", "Validar pesaje historico")
    work = created["trabajo_color"]
    register_historical_documentary_weighing(
        db.session,
        actor_id=actor.id,
        operation_id=uuid4(),
        data={
            "trabajo_ot_id": work["id"],
            "salida_id": line["orden_operacion_salida_id"],
            "fecha_local_pesaje": "2026-08-11",
            "turno": "DIA",
            "peso_bruto_kg": "23.400",
            "tara_kg": "0.000",
            "fuente_documental_id": "INC-2026-11-16-PROMO",
            "linea_fuente": "LINEA-01",
            "motivo": "Regularizacion de pesaje informado en hoja fisica.",
        },
    )
    return actor, ScmPesajeHistoricoDocumental.query.one()


def _command(row, **overrides):
    payload = {
        "pesaje_historico_id": str(row.public_id),
        "disposicion": "SOLO_DOCUMENTAL",
        "version_esperada": row.version,
        "motivo_validacion": "Produccion confirma que ya fue enviado a Armado.",
    }
    payload.update(overrides)
    return payload


def test_valida_solo_documental_sin_stock_ni_etiqueta(app):
    with app.app_context():
        actor, row = _prepare(app)
        before = (
            ScmPesajeManga.query.count(),
            ScmExistenciaMangaKg.query.count(),
            ScmMovimientoInventarioKg.query.count(),
        )

        response = validate_historical_documentary_weighing(
            db.session,
            actor_id=actor.id,
            operation_id=uuid4(),
            data=_command(row),
        )

        db.session.expire_all()
        updated = db.session.get(ScmPesajeHistoricoDocumental, row.id)
        assert updated.estado == "VALIDADA_DOCUMENTAL"
        assert updated.disposicion == "SOLO_DOCUMENTAL"
        assert updated.version == 2
        assert updated.validada_por_id == actor.id
        assert updated.validacion_operation_id is not None
        assert updated.validada_at is not None
        assert response["mutaciones_productivas"] == {
            "manga_creada": False,
            "pesaje_final_creado": False,
            "inventario_modificado": False,
            "etiqueta_creada": False,
            "avance_productivo_modificado": False,
        }
        assert response["avance_documental_incorporado"] is True
        assert (
            ScmPesajeManga.query.count(),
            ScmExistenciaMangaKg.query.count(),
            ScmMovimientoInventarioKg.query.count(),
        ) == before
        assert ScmEvento.query.filter_by(
            tipo="PESAJE_HISTORICO_VALIDADO_DOCUMENTAL"
        ).count() == 1
        assert get_historical_documentary_weighing(
            db.session, public_id=row.public_id
        )["pesaje_historico"]["estado"] == "VALIDADA_DOCUMENTAL"


def test_validacion_documental_es_idempotente_y_no_duplica_evento(app):
    with app.app_context():
        actor, row = _prepare(app)
        operation_id = uuid4()
        command = _command(row)
        first = validate_historical_documentary_weighing(
            db.session,
            actor_id=actor.id,
            operation_id=operation_id,
            data=command,
        )
        replay = validate_historical_documentary_weighing(
            db.session,
            actor_id=actor.id,
            operation_id=operation_id,
            data=command,
        )
        assert replay == first
        assert ScmEvento.query.filter_by(
            tipo="PESAJE_HISTORICO_VALIDADO_DOCUMENTAL"
        ).count() == 1
        assert ScmOperacion.query.filter_by(
            operation_id=operation_id
        ).one().estado_http == 201


def test_rechaza_en_stock_sin_crear_operacion_ni_stock(app):
    with app.app_context():
        actor, row = _prepare(app)
        operation_id = uuid4()
        with pytest.raises(ScmServiceError) as error:
            validate_historical_documentary_weighing(
                db.session,
                actor_id=actor.id,
                operation_id=operation_id,
                data=_command(row, disposicion="EN_STOCK_VERIFICADO"),
            )
        assert error.value.code == "HISTORICAL_STOCK_PROMOTION_NOT_IMPLEMENTED"
        assert error.value.details["required_schema"]["physical_timestamp"] is None
        assert ScmOperacion.query.filter_by(operation_id=operation_id).count() == 0
        assert ScmPesajeHistoricoDocumental.query.one().estado == "PENDIENTE_REVISION"


def test_rechaza_version_obsoleta_sin_mutar(app):
    with app.app_context():
        actor, row = _prepare(app)
        with pytest.raises(ScmServiceError) as error:
            validate_historical_documentary_weighing(
                db.session,
                actor_id=actor.id,
                operation_id=uuid4(),
                data=_command(row, version_esperada=2),
            )
        assert error.value.code == "HISTORICAL_VERSION_CONFLICT"
        assert ScmPesajeHistoricoDocumental.query.one().estado == "PENDIENTE_REVISION"


def test_verifica_duplicado_dentro_del_bloqueo_de_pesaje(app, monkeypatch):
    with app.app_context():
        actor, row = _prepare(app)
        calls = []

        def lock(session):
            calls.append("lock")

        def conflicting_final(session, document):
            assert document.id == row.id
            assert calls == ["lock"]
            raise ScmServiceError("HISTORICAL_WEIGHT_ALREADY_IN_PRODUCTION", "Duplicado", status_code=409)

        monkeypatch.setattr(promotion, "acquire_kg_productive_write_lock", lock)
        monkeypatch.setattr(promotion, "_assert_not_duplicate_final", conflicting_final)
        with pytest.raises(ScmServiceError) as error:
            validate_historical_documentary_weighing(
                db.session, actor_id=actor.id, operation_id=uuid4(), data=_command(row),
            )
        assert error.value.code == "HISTORICAL_WEIGHT_ALREADY_IN_PRODUCTION"
        assert row.estado == "PENDIENTE_REVISION"


def test_rechaza_retiro_en_validacion_documental(app):
    with app.app_context():
        actor, row = _prepare(app)
        with pytest.raises(ScmServiceError) as error:
            validate_historical_documentary_weighing(
                db.session, actor_id=actor.id, operation_id=uuid4(),
                data=_command(row, retiro_armado_item_id=str(uuid4())),
            )
        assert error.value.code == "DOCUMENTARY_RETIREMENT_LINK_NOT_IMPLEMENTED"
        assert row.estado == "PENDIENTE_REVISION"
