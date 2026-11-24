from decimal import Decimal
from uuid import UUID, uuid4

import pytest

from app import db
from app.models.scm_auditoria import ScmEvento, ScmOperacion
from app.models.scm_catalogos import ScmCapacidad
from app.models.scm_articulos import ScmArticulo
from app.models.scm_ot import ScmPesajeManga
from app.models.scm_inventory_kg import (
    ScmExistenciaMangaKg,
    ScmMovimientoInventarioKg,
)
from app.models.scm_production_orders import ScmOrdenOperacionSalida
from app.models.scm_pesaje_historico import ScmPesajeHistoricoDocumental
from app.services.scm_historical_weighing_service import (
    register_historical_documentary_weighing,
)
from app.services.scm_service_support import ScmServiceError
from test_scm_ot_service import _seed_aggregate_color_work


def _grant(actor):
    capability = ScmCapacidad.query.filter_by(
        codigo="PESAJE_HISTORICO_REGISTRAR"
    ).first()
    if capability is None:
        capability = ScmCapacidad(
            codigo="PESAJE_HISTORICO_REGISTRAR",
            nombre="Registrar pesaje historico documental",
        )
        db.session.add(capability)
        db.session.flush()
    role = actor.roles[0]
    if capability not in role.capacidades:
        role.capacidades.append(capability)
    db.session.flush()


def _payload(work, line, **overrides):
    payload = {
        "trabajo_ot_id": work["id"],
        "salida_id": line["orden_operacion_salida_id"],
        "fecha_local_pesaje": "2026-08-11",
        "turno": "DIA",
        "peso_bruto_kg": "23.400",
        "tara_kg": "0.000",
        "fuente_documental_id": "INC-2026-11-16-PLATOS",
        "linea_fuente": "PLATO-PATTY-TURQUESA-01",
        "motivo": "Regularizacion de pesaje informado en hoja fisica.",
    }
    payload.update(overrides)
    return payload


def _make_output_kg(line):
    salida = db.session.get(
        ScmOrdenOperacionSalida, UUID(line["orden_operacion_salida_id"])
    )
    article = db.session.get(ScmArticulo, salida.articulo_scm_id)
    article.unidad_inventario = "KG"
    db.session.commit()


def test_registra_linea_documental_idempotente_sin_crear_pesaje_final(app):
    with app.app_context():
        actor, _approver, _order, _run, _output, line, _header, created = (
            _seed_aggregate_color_work(operational_date="2026-08-11")
        )
        _make_output_kg(line)
        _grant(actor)
        work = created["trabajo_color"]
        operation_id = uuid4()

        response = register_historical_documentary_weighing(
            db.session,
            actor_id=actor.id,
            operation_id=operation_id,
            data=_payload(work, line),
        )

        row = ScmPesajeHistoricoDocumental.query.one()
        assert response["pesaje_historico"]["tara_kg"] == "0.000"
        assert response["pesaje_historico"]["peso_neto_kg"] == "23.400"
        assert row.estado == "PENDIENTE_REVISION"
        assert row.ot_id == response["identidad"]["ot_id"]
        assert ScmPesajeManga.query.count() == 0
        assert ScmEvento.query.filter_by(
            tipo="PESAJE_HISTORICO_DOCUMENTAL_REGISTRADO"
        ).count() == 1
        assert response["mutaciones_productivas"] == {
            "manga_creada": False,
            "pesaje_final_creado": False,
            "inventario_modificado": False,
            "avance_productivo_modificado": False,
        }

        replay = register_historical_documentary_weighing(
            db.session,
            actor_id=actor.id,
            operation_id=operation_id,
            data=_payload(work, line),
        )
        assert replay == response
        assert ScmPesajeHistoricoDocumental.query.count() == 1
        assert ScmOperacion.query.filter_by(operation_id=operation_id).one().estado_http == 201


def test_rechaza_turno_distinto_al_de_la_ot(app):
    with app.app_context():
        actor, _approver, _order, _run, _output, line, _header, created = (
            _seed_aggregate_color_work(operational_date="2026-08-11")
        )
        _make_output_kg(line)
        _grant(actor)
        with pytest.raises(ScmServiceError) as error:
            register_historical_documentary_weighing(
                db.session,
                actor_id=actor.id,
                operation_id=uuid4(),
                data=_payload(created["trabajo_color"], line, turno="NOCHE"),
            )
        assert error.value.code == "SHIFT_MISMATCH"
        assert ScmPesajeHistoricoDocumental.query.count() == 0


def test_rechaza_linea_documental_repetida_con_otra_operacion(app):
    with app.app_context():
        actor, _approver, _order, _run, _output, line, _header, created = (
            _seed_aggregate_color_work(operational_date="2026-08-11")
        )
        _make_output_kg(line)
        _grant(actor)
        work = created["trabajo_color"]
        payload = _payload(work, line)
        register_historical_documentary_weighing(
            db.session, actor_id=actor.id, operation_id=uuid4(), data=payload
        )
        with pytest.raises(ScmServiceError) as error:
            register_historical_documentary_weighing(
                db.session,
                actor_id=actor.id,
                operation_id=uuid4(),
                data=payload,
            )
        assert error.value.code == "DOCUMENTARY_LINE_ALREADY_EXISTS"
        assert ScmPesajeHistoricoDocumental.query.count() == 1


def test_capacidad_es_obligatoria_en_ruta_y_no_hay_mutaciones_productivas(
    app, client
):
    with app.app_context():
        actor, _approver, _order, _run, _output, line, _header, created = (
            _seed_aggregate_color_work(operational_date="2026-08-11")
        )
        _make_output_kg(line)
        payload = _payload(created["trabajo_color"], line, linea_fuente="RUTA-01")
        before = {
            "mangas": ScmPesajeManga.query.count(),
            "existencias": ScmExistenciaMangaKg.query.count(),
            "movimientos": ScmMovimientoInventarioKg.query.count(),
        }
        denied = client.post(
            "/api/scm/v1/pesajes-historicos-documentales",
            json=payload,
            headers={
                "X-Actor-Id": str(actor.id),
                "Idempotency-Key": str(uuid4()),
            },
        )
        assert denied.status_code == 403
        assert denied.json["error"]["code"] == "CAPABILITY_REQUIRED"
        assert ScmPesajeHistoricoDocumental.query.count() == 0
        assert before == {
            "mangas": ScmPesajeManga.query.count(),
            "existencias": ScmExistenciaMangaKg.query.count(),
            "movimientos": ScmMovimientoInventarioKg.query.count(),
        }


@pytest.mark.parametrize(
    ("field", "value", "code"),
    [
        ("peso_bruto_kg", "1.2345", "INVALID_QUANTITY_SCALE"),
        ("peso_bruto_kg", "1.000", "INVALID_NET_WEIGHT"),
    ],
)
def test_valida_escala_y_neto_antes_de_guardar(app, field, value, code):
    with app.app_context():
        actor, _approver, _order, _run, _output, line, _header, created = (
            _seed_aggregate_color_work(operational_date="2026-08-11")
        )
        _make_output_kg(line)
        _grant(actor)
        payload = _payload(created["trabajo_color"], line)
        if code == "INVALID_NET_WEIGHT":
            payload["tara_kg"] = "23.400"
        else:
            payload[field] = value
        with pytest.raises(ScmServiceError) as error:
            register_historical_documentary_weighing(
                db.session, actor_id=actor.id, operation_id=uuid4(), data=payload
            )
        assert error.value.code == code
        assert ScmPesajeHistoricoDocumental.query.count() == 0

