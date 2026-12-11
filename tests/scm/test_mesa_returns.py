"""Focused contract checks for the Estación 2 real-return adapter."""

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app.services.scm_service_support import ScmServiceError
from app.services.scm_mesa_returns import _capture_values, capture_id


def _payload(**capture):
    return {"captura": {"token": "edge-token-1", "codigo": "RET-1", **capture}}


def test_nt_capture_uses_attested_net_without_proration():
    marker = SimpleNamespace(codigo="RET-1")
    token, base, measured, gross, tare, net, captured_at = _capture_values(
        {**_payload(kg="3.250", base="NT", captured_at="2026-11-19T10:00:00Z"), "tara": "0.750", "bruto": "4.000"},
        marker,
    )
    assert token == "edge-token-1"
    assert base == "NT"
    assert str(measured) == "3.250"
    assert str(net) == "3.250"
    assert str(gross) == "4.000"
    assert captured_at.tzinfo is not None


def test_gross_capture_requires_bruto_to_match_edge_weight():
    marker = SimpleNamespace(codigo="RET-1")
    with pytest.raises(ScmServiceError) as error:
        _capture_values(
            {**_payload(kg="4.000", base="GS", captured_at="2026-11-19T10:00:00Z"), "bruto": "4.100", "tara": "0.500"},
            marker,
        )
    assert error.value.code == "CAPTURE_WEIGHT_CONFLICT"


def test_capture_token_is_deterministic_for_recovery():
    assert capture_id("edge-token-1") == capture_id("edge-token-1")
    assert capture_id("edge-token-1") != capture_id("edge-token-2")


def test_label_binding_uses_custody_resolver_for_current_identity(monkeypatch):
    from uuid import uuid4

    from app.services import scm_kg_custody_service
    from app.services.scm_mesa_returns import _assert_current_label

    label_id = uuid4()
    unit = SimpleNamespace(id=uuid4())
    calls = []

    def resolve(_session, qr):
        calls.append(qr)
        return unit

    monkeypatch.setattr(scm_kg_custody_service, "_unit_by_code", resolve)
    _assert_current_label(SimpleNamespace(), unit, label_id)
    assert calls == [f'{{"label_id":"{label_id}","v":1}}']

    monkeypatch.setattr(scm_kg_custody_service, "_unit_by_code", lambda _session, _qr: None)
    with pytest.raises(ScmServiceError) as error:
        _assert_current_label(SimpleNamespace(), unit, label_id)
    assert error.value.code == "LABEL_NOT_CURRENT"


def test_label_exposes_compact_qr_for_current_kg_identity(app):
    from uuid import uuid4

    from app import db
    from app.models.scm_articulos import ScmArticulo
    from app.models.scm_inventory_kg import ScmEtiquetaUnidadKg, ScmUnidadFisicaKg
    from app.services.scm_mesa_returns import _aliases_by_unit, _unit_by_code, label

    with app.app_context():
        actor = _state_actor(db, uuid4)
        article = ScmArticulo(
            codigo=f"PC-{uuid4().hex[:8]}".upper(),
            nombre="Pieza retorno",
            clase="PIEZA_COLOR",
            unidad_inventario="KG",
        )
        unit = ScmUnidadFisicaKg(
            public_id=uuid4(), codigo="UNION-LABEL-1", articulo=article,
            estado="ACTIVA", estado_logistico="PENDIENTE_VERIFICACION",
            estado_calidad="SIN_CONTROL",
        )
        db.session.add(unit)
        db.session.flush()
        unit.unidad_raiz_id = unit.id
        old_label_id = uuid4()
        db.session.add(ScmEtiquetaUnidadKg(
            public_id=old_label_id, unidad_id=unit.id, version=1,
            payload_json={"v": 1, "label_id": str(old_label_id), "qr_value": "legacy"},
            payload_hash="a" * 64, estado="GENERADA",
        ))
        label_id = uuid4()
        current_label = ScmEtiquetaUnidadKg(
            public_id=label_id, unidad_id=unit.id, version=2,
            payload_json={"v": 1, "label_id": str(label_id)},
            payload_hash="b" * 64, estado="GENERADA",
        )
        db.session.add(current_label)
        db.session.commit()

        payload = label(db.session, actor.id, unit.codigo)

        assert payload["qr_value"] == f'{{"label_id":"{label_id}","v":1}}'
        assert label(db.session, actor.id, payload["qr_value"])["qr_value"] == payload["qr_value"]

        current_label.estado = "INVALIDADA"
        db.session.commit()
        assert "qr_value" not in label(db.session, actor.id, unit.codigo)
        for scan in (unit.codigo, payload["qr_value"], f"L1|{label_id}"):
            with pytest.raises(ScmServiceError) as invalidated:
                _unit_by_code(db.session, scan)
            assert invalidated.value.code == "KG_LABEL_NOT_PRINTABLE"
        assert _aliases_by_unit(db.session, [unit.id])[unit.id] == []
        for stale in (f'{{"label_id":"{old_label_id}","v":1}}', f"L1|{old_label_id}"):
            with pytest.raises(ScmServiceError) as error:
                _unit_by_code(db.session, stale)
            assert error.value.code == "KG_LABEL_VERSION_CONFLICT"


def test_mesa_endpoint_exposes_compact_qr_from_persisted_kg_label(app, client):
    import hashlib
    from uuid import uuid4

    from app import db
    from app.models.estacion_pesaje import EstacionPesaje
    from app.models.scm_articulos import ScmArticulo
    from app.models.scm_inventory_kg import ScmEtiquetaUnidadKg, ScmUnidadFisicaKg

    with app.app_context():
        actor = _state_actor(db, uuid4)
        token = "mesa-endpoint-token"
        db.session.add(EstacionPesaje(
            station_id="mesa-endpoint-station", codigo="MESA-ESTACION-2",
            nombre="Mesa", ubicacion="Mesa", token_hash=hashlib.sha256(token.encode()).hexdigest(),
        ))
        article = ScmArticulo(
            codigo="PC-ENDPOINT-QR", nombre="Pieza endpoint",
            clase="PIEZA_COLOR", unidad_inventario="KG",
        )
        unit = ScmUnidadFisicaKg(
            public_id=uuid4(), codigo="ENDPOINT-QR-1",
            articulo=article, estado="ACTIVA", estado_logistico="PENDIENTE_VERIFICACION",
            estado_calidad="SIN_CONTROL",
        )
        db.session.add_all([article, unit])
        db.session.flush()
        unit.unidad_raiz_id = unit.id
        label_id = uuid4()
        db.session.add(ScmEtiquetaUnidadKg(
            public_id=label_id, unidad_id=unit.id, version=1,
            payload_json={"v": 1, "label_id": str(label_id)},
            payload_hash="c" * 64, estado="GENERADA",
        ))
        db.session.commit()

    response = client.get(
        f"/api/integration/v1/mesa/retornos/etiqueta/ENDPOINT-QR-1",
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 200
    assert response.get_json()["qr_value"] == f'{{"label_id":"{label_id}","v":1}}'


def test_pending_union_revalidates_label_id_before_receiving(app):
    from uuid import uuid4

    from app import db
    from app.models.scm_articulos import ScmArticulo
    from app.models.scm_auditoria import ScmOperacion
    from app.models.scm_catalogos import ScmCapacidad
    from app.models.scm_inventory_kg import (
        ScmReservaUnidadKg, ScmRetiroArmadoKg, ScmRetiroArmadoKgItem,
        ScmUnidadFisicaKg,
    )
    from app.models.trabajador import RolOperativo, Trabajador
    from app.services.scm_mesa_returns import dispatch, label

    with app.app_context():
        capability = ScmCapacidad(codigo="RETORNO_RECIBIR", nombre="Retorno Mesa")
        role = RolOperativo(codigo=f"MESA-{uuid4().hex[:8]}", nombre="Mesa")
        role.capacidades.append(capability)
        actor = Trabajador(codigo="ESTACION-2", nombres="Mesa", apellidos="Dos", activo=True)
        actor.roles.append(role)
        article = ScmArticulo(
            codigo=f"PC-UNION-{uuid4().hex[:8]}".upper(), nombre="Pieza unión",
            clase="PIEZA_COLOR", unidad_inventario="KG",
        )
        db.session.add_all([capability, role, actor, article])
        db.session.flush()
        units = []
        for index in (1, 2):
            unit = ScmUnidadFisicaKg(
                public_id=uuid4(), codigo=f"UNION-SOURCE-{index}",
                articulo_scm_id=article.id, estado="ACTIVA",
                estado_logistico="RETIRADA_ARMADO", estado_calidad="SIN_CONTROL",
            )
            db.session.add(unit)
            db.session.flush()
            unit.unidad_raiz_id = unit.id
            operation = ScmOperacion(
                operation_id=uuid4(), endpoint=f"fixture-union-{index}", actor_id=actor.id,
                request_sha256=str(index) * 64, response_json={}, estado_http=201,
            )
            db.session.add(operation)
            db.session.flush()
            withdrawal = ScmRetiroArmadoKg(
                codigo=f"RET-UNION-{index}", actor_id=actor.id,
                operation_id=operation.operation_id,
            )
            db.session.add(withdrawal)
            db.session.flush()
            reservation = ScmReservaUnidadKg(
                unidad_id=unit.id, cantidad_snapshot_kg="2.000", estado="RETIRADA",
                actor_id=actor.id, operation_id=operation.operation_id,
            )
            db.session.add(reservation)
            db.session.flush()
            db.session.add(ScmRetiroArmadoKgItem(
                retiro_id=withdrawal.id, unidad_id=unit.id,
                reserva_id=reservation.id, neto_entregado_kg="2.000",
            ))
            units.append(unit)
        db.session.commit()

        pending, status = dispatch(
            db.session, actor.id, "ESTACION-2", "/unions",
            {"origenes": [units[0].codigo, units[1].codigo]}, uuid4(),
        )
        assert status == 201
        printed = label(db.session, actor.id, pending["codigo"])
        assert printed["union_id"] == pending["id"]
        assert printed["union_operation_id"] == pending["union_operation_id"]
        assert printed["receipt_operation_id"] is None
        with pytest.raises(ScmServiceError) as error:
            dispatch(
                db.session, actor.id, "ESTACION-2", "/receive",
                {
                    "codigo": pending["codigo"], "label_id": str(uuid4()),
                    "captura": {
                        "token": "wrong-pending-label", "codigo": pending["codigo"],
                        "kg": "3.000", "base": "NT", "captured_at": "2026-11-19T10:00:00Z",
                    },
                }, uuid4(),
            )
        assert error.value.code == "LABEL_NOT_CURRENT"

        from app.models.scm_inventory_kg import ScmEtiquetaUnidadKg, ScmUnidadFisicaKg
        pending_unit = db.session.query(ScmUnidadFisicaKg).filter_by(codigo=pending["codigo"]).one()
        pending_label = db.session.query(ScmEtiquetaUnidadKg).filter_by(unidad_id=pending_unit.id).one()
        pending_label.estado = "INVALIDADA"
        db.session.commit()
        with pytest.raises(ScmServiceError) as invalidated:
            dispatch(db.session, actor.id, "ESTACION-2", "/receive", {
                "codigo": pending["codigo"],
                "captura": {
                    "token": "invalidated-barcode", "codigo": pending["codigo"],
                    "kg": "3.000", "base": "NT", "captured_at": "2026-11-19T10:00:00Z",
                },
            }, uuid4())
        assert invalidated.value.code == "KG_LABEL_NOT_PRINTABLE"


@pytest.mark.parametrize("station_code,actor_code", [
    ("MESA-ESTACION-1", "ESTACION-1-INV"),
    ("MESA-ESTACION-2", "ESTACION-2"),
])
def test_http_union_and_receive_state_use_distinct_operation_keys_and_receipt_time(app, client, monkeypatch, station_code, actor_code):
    import hashlib
    from uuid import uuid4

    from app import db
    from app.models.estacion_pesaje import EstacionPesaje
    from app.models.scm_articulos import ScmArticulo
    from app.models.scm_auditoria import ScmOperacion
    from app.models.scm_catalogos import ScmCapacidad
    from app.models.scm_inventory import ScmUbicacionInventario
    from app.models.scm_inventory_kg import (
        ScmReservaUnidadKg, ScmRetiroArmadoKg, ScmRetiroArmadoKgItem,
        ScmUnidadFisicaKg,
    )
    from app.models.scm_inventory_operations import ScmAlmacen, ScmAlmacenTrabajador
    from app.models.scm_mesa_returns import ScmMesaRetornoRecibo, ScmMesaRetornoUnion
    from app.models.trabajador import RolOperativo, Trabajador

    token = "mesa-http-return-token"
    with app.app_context():
        capability = ScmCapacidad(codigo="RETORNO_RECIBIR", nombre="Retorno Mesa")
        role = RolOperativo(codigo=f"MESA-{uuid4().hex[:8]}", nombre="Mesa")
        role.capacidades.append(capability)
        actor = Trabajador(codigo=actor_code, nombres="Mesa", apellidos="Prueba", activo=True)
        actor.roles.append(role)
        article = ScmArticulo(
            codigo=f"PC-HTTP-{uuid4().hex[:8]}".upper(), nombre="Pieza HTTP",
            clase="PIEZA_COLOR", unidad_inventario="KG",
        )
        warehouse = ScmAlmacen(codigo=f"WH-HTTP-{uuid4().hex[:8]}".upper(), nombre="Produccion", tipo="PIEZAS_WIP")
        location = ScmUbicacionInventario(
            codigo="PRODUCCION_KG", nombre="Produccion KG", almacen=warehouse, tipo="POSICION",
        )
        station = EstacionPesaje(
            station_id=str(uuid4()), codigo=station_code, nombre="Mesa", ubicacion="Mesa",
            token_hash=hashlib.sha256(token.encode()).hexdigest(),
        )
        other_code = "MESA-ESTACION-2" if station_code == "MESA-ESTACION-1" else "MESA-ESTACION-1"
        other_actor = Trabajador(
            codigo="ESTACION-2" if other_code == "MESA-ESTACION-2" else "ESTACION-1-INV",
            nombres="Otra", apellidos="Mesa", activo=True, roles=[role],
        )
        other_station = EstacionPesaje(
            station_id=str(uuid4()), codigo=other_code, nombre="Otra mesa", ubicacion="Otra mesa",
            token_hash=hashlib.sha256(b"other-station").hexdigest(),
        )
        db.session.add_all([other_actor, other_station])
        db.session.add_all([capability, role, actor, article, warehouse, location, station])
        db.session.flush()
        db.session.add(ScmAlmacenTrabajador(
            almacen_id=warehouse.id, trabajador_id=actor.id,
            clases_articulo_json=["PIEZA_COLOR"], asignado_por_id=actor.id,
        ))
        units = []
        for index in (1, 2):
            unit = ScmUnidadFisicaKg(
                public_id=uuid4(), codigo=f"HTTP-SOURCE-{index}", articulo_scm_id=article.id,
                estado="ACTIVA", estado_logistico="RETIRADA_ARMADO", estado_calidad="SIN_CONTROL",
                kg_entregado=2, almacen_responsable_id=warehouse.id,
            )
            db.session.add(unit)
            db.session.flush()
            unit.unidad_raiz_id = unit.id
            withdrawal_op = ScmOperacion(
                operation_id=uuid4(), endpoint=f"http-fixture-{index}", actor_id=actor.id,
                request_sha256=str(index) * 64, response_json={}, estado_http=201,
            )
            db.session.add(withdrawal_op)
            db.session.flush()
            withdrawal = ScmRetiroArmadoKg(
                codigo=f"HTTP-RET-{index}", actor_id=actor.id,
                almacen_responsable_id=warehouse.id, operation_id=withdrawal_op.operation_id,
            )
            db.session.add(withdrawal)
            db.session.flush()
            reservation = ScmReservaUnidadKg(
                unidad_id=unit.id, cantidad_snapshot_kg=2, estado="RETIRADA",
                actor_id=actor.id, operation_id=withdrawal_op.operation_id,
            )
            db.session.add(reservation)
            db.session.flush()
            db.session.add(ScmRetiroArmadoKgItem(
                retiro_id=withdrawal.id, unidad_id=unit.id,
                reserva_id=reservation.id, neto_entregado_kg=2,
            ))
            units.append(unit)
        db.session.commit()

    monkeypatch.setenv("SCM_MESA_RETORNOS_HABILITADOS", "1")
    headers = {"Authorization": f"Bearer {token}"}
    union_key = uuid4()
    headers["Idempotency-Key"] = str(union_key)
    union_response = client.post(
        "/api/integration/v1/mesa/unions", headers=headers,
        json={"origenes": ["HTTP-SOURCE-1", "HTTP-SOURCE-2"]},
    )
    assert union_response.status_code == 201
    pending = union_response.get_json()
    assert pending["union_operation_id"] == str(union_key)
    state_url = "/api/integration/v1/mesa/state"
    foreign_headers = {"Authorization": "Bearer other-station"}
    pending_list = client.get(state_url, headers=foreign_headers, query_string={"vista": "uniones-pendientes"})
    assert pending_list.status_code == 200
    assert pending_list.get_json()["pending_unions"] == []
    foreign_scan = client.get(state_url, headers=foreign_headers, query_string={"codigo": pending["codigo"]})
    assert foreign_scan.status_code == 409
    foreign_label = client.get(f"/api/integration/v1/mesa/retornos/etiqueta/{pending['codigo']}", headers=foreign_headers)
    assert foreign_label.status_code == 409
    foreign_capture = {
        "token": "other-reading", "codigo": pending["codigo"], "kg": "3.000", "base": "NT",
        "captured_at": "2026-11-28T22:00:00Z", "source": "PESAJE-PLANTA-01/shared-read-only", "reading_id": "frame-for-test", "purpose": "RETORNO",
    }
    foreign_receive = client.post("/api/integration/v1/mesa/receive",
        headers={**foreign_headers, "Idempotency-Key": str(uuid4())},
        json={"codigo": pending["codigo"], "captura": foreign_capture},
    )
    assert foreign_receive.status_code == 404

    receive_key = uuid4()
    headers["Idempotency-Key"] = str(receive_key)
    proof = {"reading_id": "frame-e1-104", "source": "PESAJE-PLANTA-01/shared-read-only", "purpose": "RETORNO"} if actor_code == "ESTACION-1-INV" else {}
    if proof:
        unverified = client.post("/api/integration/v1/mesa/receive", headers=headers, json={
            "codigo": pending["codigo"], "captura": {
                "token": "captura-incompleta", "codigo": pending["codigo"], "kg": "3.000", "base": "NT",
                "captured_at": "2026-11-28T22:00:00Z", **proof, "purpose": "INVENTARIO",
            },
        })
        assert unverified.status_code == 422
    receive_response = client.post(
        "/api/integration/v1/mesa/receive", headers=headers,
        json={
            "codigo": pending["codigo"],
            "captura": {
                "token": "http-receive-capture", "codigo": pending["codigo"],
                "kg": "3.000", "base": "NT", "captured_at": "2026-11-28T22:00:00Z", **proof,
            },
        },
    )
    assert receive_response.status_code == 201
    received = receive_response.get_json()
    assert received["operation_id"] == str(receive_key)
    assert receive_key != union_key

    with app.app_context():
        receipt = db.session.query(ScmMesaRetornoRecibo).one()
        union = db.session.get(ScmMesaRetornoUnion, receipt.union_id)
        from app.models.scm_inventory_kg import ScmMovimientoInventarioKg
        movement = db.session.get(ScmMovimientoInventarioKg, receipt.movimiento_id)
        assert movement.motivo == f"Retorno Mesa Estación {station_code[-1]} medido"
        if proof:
            assert union.captura_reading_id == proof["reading_id"]
        state_response = client.get("/api/integration/v1/mesa/state", headers={"Authorization": f"Bearer {token}"})
        assert state_response.status_code == 200
        state_receipt = state_response.get_json()["receipts"][0]
        assert pending["codigo"] in state_receipt["aliases"]
        sticker = client.get(f"/api/integration/v1/mesa/retornos/etiqueta/{pending['codigo']}", headers=headers)
        assert sticker.get_json()["qr_value"] in state_receipt["aliases"]
        assert state_receipt["operation_id"] == str(receipt.operation_id) == str(receive_key)
        receipt_at = receipt.created_at.replace(tzinfo=timezone.utc) if receipt.created_at.tzinfo is None else receipt.created_at.astimezone(timezone.utc)
        assert state_receipt["created_at"] == receipt_at.isoformat()
        assert received["created_at"] == state_receipt["created_at"]
        assert received["receipt_id"] == state_receipt["receipt_id"]
        assert receipt.created_at != union.created_at

        history_response = client.get(
            "/api/integration/v1/mesa/state?vista=historial&page=1&per_page=1",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert history_response.status_code == 200
        history = history_response.get_json()
        assert history["page"] == 1 and history["per_page"] == 1
        assert history["has_more"] is False
        assert history["receipts"][0]["can_reprint"] is True
        assert history["receipts"][0]["origins"]
        assert history["receipts"][0]["origenes"]
        assert "contexto" in history["receipts"][0]


def test_union_return_uses_one_shared_100g_margin_over_all_origins(app):
    """A union gets 0.100 kg once over the sum of its Armado deliveries."""
    from uuid import uuid4

    from app import db
    from app.models.estacion_pesaje import EstacionPesaje
    from app.models.scm_articulos import ScmArticulo
    from app.models.scm_auditoria import ScmOperacion
    from app.models.scm_catalogos import ScmCapacidad
    from app.models.scm_inventory import ScmUbicacionInventario
    from app.models.scm_inventory_kg import (
        ScmReservaUnidadKg, ScmRetiroArmadoKg, ScmRetiroArmadoKgItem,
        ScmSaldoInventarioKg, ScmUnidadFisicaKg,
    )
    from app.models.scm_inventory_operations import ScmAlmacen, ScmAlmacenTrabajador
    from app.models.trabajador import RolOperativo, Trabajador
    from app.services.scm_mesa_returns import dispatch

    with app.app_context():
        capability = ScmCapacidad(codigo="RETORNO_RECIBIR", nombre="Retorno Mesa")
        role = RolOperativo(codigo=f"MESA-MARGIN-{uuid4().hex[:8]}", nombre="Mesa")
        role.capacidades.append(capability)
        actor = Trabajador(codigo="ESTACION-2", nombres="Mesa", apellidos="Margen", activo=True)
        actor.roles.append(role)
        article = ScmArticulo(codigo=f"PC-MARGIN-{uuid4().hex[:8]}".upper(), nombre="Pieza unión margen", clase="PIEZA_COLOR", unidad_inventario="KG")
        warehouse = ScmAlmacen(codigo=f"WH-MARGIN-{uuid4().hex[:8]}".upper(), nombre="Produccion margen", tipo="PIEZAS_WIP")
        location = ScmUbicacionInventario(codigo="PRODUCCION_KG", nombre="Produccion KG", almacen=warehouse, tipo="POSICION")
        station = EstacionPesaje(station_id="ESTACION-2", codigo="MESA-ESTACION-2", nombre="Mesa margen", ubicacion="Mesa", token_hash="margin")
        db.session.add_all([capability, role, actor, article, warehouse, location, station])
        db.session.flush()
        db.session.add(ScmAlmacenTrabajador(almacen_id=warehouse.id, trabajador_id=actor.id, clases_articulo_json=["PIEZA_COLOR"], asignado_por_id=actor.id))
        units = []
        for index in (1, 2):
            unit = ScmUnidadFisicaKg(
                public_id=uuid4(), codigo=f"MARGIN-SOURCE-{index}", articulo_scm_id=article.id,
                estado="ACTIVA", estado_logistico="RETIRADA_ARMADO", estado_calidad="SIN_CONTROL",
                kg_entregado="2.000", almacen_responsable_id=warehouse.id,
            )
            db.session.add(unit)
            db.session.flush()
            unit.unidad_raiz_id = unit.id
            withdrawal_op = ScmOperacion(operation_id=uuid4(), endpoint=f"margin-fixture-{index}", actor_id=actor.id, request_sha256=str(index) * 64, response_json={}, estado_http=201)
            db.session.add(withdrawal_op)
            db.session.flush()
            withdrawal = ScmRetiroArmadoKg(codigo=f"MARGIN-RET-{index}", actor_id=actor.id, almacen_responsable_id=warehouse.id, operation_id=withdrawal_op.operation_id)
            db.session.add(withdrawal)
            db.session.flush()
            reservation = ScmReservaUnidadKg(unidad_id=unit.id, cantidad_snapshot_kg="2.000", estado="RETIRADA", actor_id=actor.id, operation_id=withdrawal_op.operation_id)
            db.session.add(reservation)
            db.session.flush()
            db.session.add(ScmRetiroArmadoKgItem(retiro_id=withdrawal.id, unidad_id=unit.id, reserva_id=reservation.id, neto_entregado_kg="2.000"))
            units.append(unit)
        db.session.commit()

        pending, status = dispatch(
            db.session, actor.id, station.station_id, "/unions",
            {"origenes": [units[0].codigo, units[1].codigo]}, uuid4(),
        )
        assert status == 201
        with pytest.raises(ScmServiceError) as over:
            dispatch(
                db.session, actor.id, station.station_id, "/receive",
                {"codigo": pending["codigo"], "captura": {"token": "margin-over", "codigo": pending["codigo"], "kg": "4.101", "base": "NT", "captured_at": "2026-12-04T20:00:00Z"}},
                uuid4(),
            )
        assert over.value.code == "RETURN_EXCEEDS_PENDING"
        assert "4.100 kg permitidos" in str(over.value)
        assert "incluye 100 g de margen" in str(over.value)
        assert ScmSaldoInventarioKg.query.count() == 0

        received, status = dispatch(
            db.session, actor.id, station.station_id, "/receive",
            {"codigo": pending["codigo"], "captura": {"token": "margin-valid", "codigo": pending["codigo"], "kg": "4.100", "base": "NT", "captured_at": "2026-12-04T20:01:00Z"}},
            uuid4(),
        )
        assert status == 201
        assert received["net_kg"] == "4.100"
        from decimal import Decimal
        assert ScmSaldoInventarioKg.query.one().cantidad_fisica_kg == Decimal("4.100")


def test_simple_mesa_return_uses_margin_and_replays_without_duplicate_entry(app):
    """The Estación 2 simple-return path shares the same 100 g boundary."""
    from decimal import Decimal
    from uuid import uuid4

    from app import db
    from app.models.estacion_pesaje import EstacionPesaje
    from app.models.scm_articulos import ScmArticulo
    from app.models.scm_auditoria import ScmOperacion
    from app.models.scm_catalogos import ScmCapacidad
    from app.models.scm_inventory import ScmUbicacionInventario
    from app.models.scm_inventory_kg import (
        ScmReservaUnidadKg, ScmRetiroArmadoKg, ScmRetiroArmadoKgItem,
        ScmSaldoInventarioKg, ScmUnidadFisicaKg,
    )
    from app.models.scm_inventory_operations import ScmAlmacen, ScmAlmacenTrabajador
    from app.models.scm_mesa_returns import ScmMesaRetornoRecibo
    from app.models.trabajador import RolOperativo, Trabajador
    from app.services.scm_mesa_returns import dispatch

    with app.app_context():
        capability = ScmCapacidad(codigo="RETORNO_RECIBIR", nombre="Retorno Mesa")
        role = RolOperativo(codigo=f"MESA-SIMPLE-{uuid4().hex[:8]}", nombre="Mesa")
        role.capacidades.append(capability)
        actor = Trabajador(codigo="ESTACION-2", nombres="Mesa", apellidos="Simple", activo=True)
        actor.roles.append(role)
        article = ScmArticulo(codigo=f"PC-SIMPLE-{uuid4().hex[:8]}".upper(), nombre="Pieza simple margen", clase="PIEZA_COLOR", unidad_inventario="KG")
        warehouse = ScmAlmacen(codigo=f"WH-SIMPLE-{uuid4().hex[:8]}".upper(), nombre="Produccion simple", tipo="PIEZAS_WIP")
        location = ScmUbicacionInventario(codigo="PRODUCCION_KG", nombre="Produccion KG", almacen=warehouse, tipo="POSICION")
        station = EstacionPesaje(station_id="ESTACION-2", codigo="MESA-ESTACION-2", nombre="Mesa simple", ubicacion="Mesa", token_hash="simple")
        db.session.add_all([capability, role, actor, article, warehouse, location, station])
        db.session.flush()
        db.session.add(ScmAlmacenTrabajador(almacen_id=warehouse.id, trabajador_id=actor.id, clases_articulo_json=["PIEZA_COLOR"], asignado_por_id=actor.id))
        unit = ScmUnidadFisicaKg(
            public_id=uuid4(), codigo="SIMPLE-MARGIN-SOURCE", articulo_scm_id=article.id,
            estado="ACTIVA", estado_logistico="RETIRADA_ARMADO", estado_calidad="SIN_CONTROL",
            kg_entregado="5.000", almacen_responsable_id=warehouse.id,
        )
        db.session.add(unit)
        db.session.flush()
        unit.unidad_raiz_id = unit.id
        withdrawal_op = ScmOperacion(operation_id=uuid4(), endpoint="simple-margin-fixture", actor_id=actor.id, request_sha256="s" * 64, response_json={}, estado_http=201)
        db.session.add(withdrawal_op)
        db.session.flush()
        withdrawal = ScmRetiroArmadoKg(codigo="SIMPLE-MARGIN-RET", actor_id=actor.id, almacen_responsable_id=warehouse.id, operation_id=withdrawal_op.operation_id)
        db.session.add(withdrawal)
        db.session.flush()
        reservation = ScmReservaUnidadKg(unidad_id=unit.id, cantidad_snapshot_kg="5.000", estado="RETIRADA", actor_id=actor.id, operation_id=withdrawal_op.operation_id)
        db.session.add(reservation)
        db.session.flush()
        db.session.add(ScmRetiroArmadoKgItem(retiro_id=withdrawal.id, unidad_id=unit.id, reserva_id=reservation.id, neto_entregado_kg="5.000"))
        db.session.commit()

        with pytest.raises(ScmServiceError) as over:
            dispatch(
                db.session, actor.id, station.station_id, "/receive",
                {"codigo": unit.codigo, "captura": {"token": "simple-over", "codigo": unit.codigo, "kg": "5.101", "base": "NT", "captured_at": "2026-12-04T20:10:00Z"}},
                uuid4(),
            )
        assert over.value.code == "RETURN_EXCEEDS_PENDING"
        assert "5.100 kg permitidos" in str(over.value)
        assert ScmSaldoInventarioKg.query.count() == 0

        operation_id = uuid4()
        payload = {"codigo": unit.codigo, "captura": {"token": "simple-valid", "codigo": unit.codigo, "kg": "5.100", "base": "NT", "captured_at": "2026-12-04T20:11:00Z"}}
        received, status = dispatch(db.session, actor.id, station.station_id, "/receive", payload, operation_id)
        replay, replay_status = dispatch(db.session, actor.id, station.station_id, "/receive", payload, operation_id)
        assert status == replay_status == 201
        assert replay == received
        assert ScmSaldoInventarioKg.query.one().cantidad_fisica_kg == Decimal("5.100")
        assert ScmMesaRetornoRecibo.query.count() == 1


def test_confirmed_receive_operation_replays_even_after_source_state_changes(app):
    from uuid import uuid4

    from app import db
    from app.models.scm_auditoria import ScmOperacion
    from app.services.scm_mesa_returns import _operation

    with app.app_context():
        actor = _state_actor(db, uuid4)
        operation_id = uuid4()
        payload = {"codigo": "RET-REPLAY", "label_id": str(uuid4()), "captura": {"token": "replay", "base": "NT", "kg": "1.000", "captured_at": "2026-11-19T10:00:00+00:00"}}
        _operation(db.session, operation_id, "POST /receive", actor.id, payload)
        operation = db.session.get(ScmOperacion, operation_id)
        operation.response_json = {"code": "RET-REPLAY", "net_kg": "1.000"}
        operation.estado_http = 201
        db.session.commit()

        _, replay, status = _operation(db.session, operation_id, "POST /receive", actor.id, payload)
        assert replay == {"code": "RET-REPLAY", "net_kg": "1.000"}
        assert status == 201


def _state_actor(db, uuid4):
    from app.models.scm_catalogos import ScmCapacidad
    from app.models.trabajador import RolOperativo, Trabajador

    capability = ScmCapacidad(codigo="RETORNO_RECIBIR", nombre="Retorno Mesa")
    role = RolOperativo(codigo=f"STATE-{uuid4().hex[:8]}", nombre="Mesa")
    role.capacidades.append(capability)
    actor = Trabajador(codigo="ESTACION-2", nombres="Mesa", apellidos="Dos", activo=True)
    actor.roles.append(role)
    db.session.add_all([capability, role, actor])
    db.session.flush()
    return actor


def test_vista_state_empty_is_a_safe_station_contract(app):
    from uuid import uuid4

    from app import db
    from app.services.scm_mesa_returns import vista_state

    with app.app_context():
        actor = _state_actor(db, uuid4)
        db.session.commit()
        state = vista_state(db.session, actor.id)
        assert state == {"units": [], "receipts": [], "pending_unions": []}


def test_vista_state_pending_view_is_an_envelope_without_history_or_catalog(app):
    """The pending-union view must not hydrate the legacy return catalogue."""
    from uuid import uuid4

    from app import db
    from app.models.scm_articulos import ScmArticulo
    from app.models.scm_auditoria import ScmOperacion
    from app.models.scm_inventory_kg import ScmUnidadFisicaKg
    from app.models.scm_mesa_returns import ScmMesaRetornoUnion
    from app.services.scm_mesa_returns import vista_state

    with app.app_context():
        actor = _state_actor(db, uuid4)
        article = ScmArticulo(
            codigo=f"PC-{uuid4().hex[:8]}".upper(), nombre="Pieza pendiente",
            clase="PIEZA_COLOR", unidad_inventario="KG",
        )
        db.session.add(article)
        db.session.flush()
        unit = ScmUnidadFisicaKg(
            public_id=uuid4(), codigo="RET-VIEW-PENDING", articulo_scm_id=article.id,
            estado="ACTIVA", estado_logistico="PENDIENTE_VERIFICACION", estado_calidad="SIN_CONTROL",
        )
        db.session.add(unit)
        db.session.flush()
        unit.unidad_raiz_id = unit.id
        operation = ScmOperacion(
            operation_id=uuid4(), endpoint="state-pending-view", actor_id=actor.id,
            request_sha256="p" * 64, response_json=None,
        )
        db.session.add(operation)
        db.session.flush()
        db.session.add(ScmMesaRetornoUnion(
            codigo=unit.codigo, ciclo=1, articulo_scm_id=article.id,
            pieza_color_sku="SKU-PENDING", color="ROJO", unidad_fisica_id=unit.id,
            station_id="station-2", actor_id=actor.id, operation_id=operation.operation_id,
        ))
        db.session.commit()

        state = vista_state(db.session, actor.id, vista="uniones-pendientes")

        assert set(state) >= {"units", "receipts", "pending_unions"}
        assert state["units"] == []
        assert state["receipts"] == []
        assert state["pending_unions"][0]["code"] == unit.codigo
        assert state["pending_unions"][0]["origenes"] == []
        assert state["pending_unions"][0]["origins"] == []
        assert "contexto" in state["pending_unions"][0]


def test_vista_state_history_is_paginated_and_exposes_reprint_flag(app):
    from uuid import uuid4

    from app import db
    from app.services.scm_mesa_returns import vista_state

    with app.app_context():
        actor = _state_actor(db, uuid4)
        db.session.commit()

        state = vista_state(db.session, actor.id, vista="historial", page=1, per_page=20)

        assert state["units"] == []
        assert state["pending_unions"] == []
        assert state["receipts"] == []
        assert state["page"] == 1
        assert state["per_page"] == 20
        assert state["has_more"] is False


def test_state_rejects_invalid_view_pagination_and_duplicates(app, client, monkeypatch):
    import hashlib
    import uuid

    from app import db
    from app.models.estacion_pesaje import EstacionPesaje
    from app.models.scm_catalogos import ScmCapacidad
    from app.models.trabajador import RolOperativo, Trabajador
    token = "state-query-token-" + "z" * 32
    with app.app_context():
        capability = ScmCapacidad(codigo="RETORNO_RECIBIR", nombre="Retorno Mesa")
        role = RolOperativo(codigo=f"STATE-QUERY-{uuid.uuid4().hex[:8]}", nombre="Mesa")
        role.capacidades.append(capability)
        actor = Trabajador(codigo="ESTACION-2", nombres="Mesa", apellidos="Dos", activo=True)
        actor.roles.append(role)
        db.session.add_all([capability, role, actor, EstacionPesaje(
            station_id=str(uuid.uuid4()), codigo="MESA-ESTACION-2", nombre="Mesa",
            ubicacion="Mesa", estado_admin="ACTIVA",
            token_hash=hashlib.sha256(token.encode()).hexdigest(),
        )])
        db.session.commit()
    monkeypatch.setenv("SCM_MESA_RETORNOS_HABILITADOS", "1")
    headers = {"Authorization": f"Bearer {token}"}

    for query in (
        "vista=otra",
        "vista=historial&page=0",
        "vista=historial&page=2147483648",
        "vista=historial&page=1_0",
        "vista=historial&page=-1",
        "vista=historial&per_page=51",
        "vista=historial&page=1&page=2",
        "vista=uniones-pendientes&codigo=X",
    ):
        response = client.get(f"/api/integration/v1/mesa/state?{query}", headers=headers)
        assert response.status_code == 400, (query, response.get_json())


def test_vista_state_lists_two_pending_unions_with_aliases(app):
    import json
    from uuid import uuid4

    from app import db
    from app.models.scm_articulos import ScmArticulo
    from app.models.scm_auditoria import ScmOperacion
    from app.models.scm_inventory_kg import ScmUnidadFisicaKg
    from app.models.scm_mesa_returns import ScmMesaRetornoUnion
    from app.services.scm_mesa_returns import vista_state

    with app.app_context():
        actor = _state_actor(db, uuid4)
        article = ScmArticulo(codigo=f"PC-{uuid4().hex[:8]}".upper(), nombre="Pieza visible", clase="PIEZA_COLOR", unidad_inventario="KG")
        db.session.add(article)
        db.session.flush()
        units = []
        unions = []
        for index in (1, 2):
            unit = ScmUnidadFisicaKg(public_id=uuid4(), codigo=f"RET-P-{index}", articulo_scm_id=article.id,
                                     estado="ACTIVA", estado_logistico="PENDIENTE_VERIFICACION", estado_calidad="SIN_CONTROL")
            db.session.add(unit)
            db.session.flush()
            unit.unidad_raiz_id = unit.id
            operation = ScmOperacion(operation_id=uuid4(), endpoint=f"state-{index}", actor_id=actor.id,
                                     request_sha256=(str(index) * 64), response_json=None)
            db.session.add(operation)
            db.session.flush()
            union = ScmMesaRetornoUnion(codigo=unit.codigo, ciclo=1, articulo_scm_id=article.id,
                                        pieza_color_sku=f"SKU-{index}", color="ROJO", unidad_fisica_id=unit.id,
                                        station_id="station-2", actor_id=actor.id, operation_id=operation.operation_id)
            db.session.add(union)
            unions.append(union)
        db.session.commit()
        state = vista_state(db.session, actor.id)
        json.dumps(state)
        assert len(state["units"]) == 2
        assert {item["code"] for item in state["units"]} == {"RET-P-1", "RET-P-2"}
        assert all(item["status"] == "pending" and item["aliases"] == [item["code"]] for item in state["units"])
        assert all("label_id" not in item for item in state["units"])
        assert all("aliases" not in item and "label_id" not in item for item in state["pending_unions"])
        assert all(item["color_hex"] is None for item in state["units"])


def test_vista_state_consulted_filters_to_related_unit_without_materializing_catalog(app):
    from uuid import uuid4

    from app import db
    from app.models.scm_articulos import ScmArticulo
    from app.models.scm_auditoria import ScmOperacion
    from app.models.scm_inventory_kg import ScmUnidadFisicaKg
    from app.models.scm_mesa_returns import ScmMesaRetornoUnion
    from app.services.scm_mesa_returns import vista_state

    with app.app_context():
        actor = _state_actor(db, uuid4)
        article = ScmArticulo(
            codigo=f"PC-{uuid4().hex[:8]}".upper(), nombre="Pieza consultada",
            clase="PIEZA_COLOR", unidad_inventario="KG",
        )
        db.session.add(article)
        db.session.flush()
        for index in (1, 2):
            unit = ScmUnidadFisicaKg(
                public_id=uuid4(), codigo=f"RET-C-{index}", articulo_scm_id=article.id,
                estado="ACTIVA", estado_logistico="PENDIENTE_VERIFICACION",
                estado_calidad="SIN_CONTROL",
            )
            db.session.add(unit)
            db.session.flush()
            unit.unidad_raiz_id = unit.id
            operation = ScmOperacion(
                operation_id=uuid4(), endpoint=f"state-consulted-{index}", actor_id=actor.id,
                request_sha256=(str(index) * 64), response_json=None,
            )
            db.session.add(operation)
            db.session.flush()
            db.session.add(ScmMesaRetornoUnion(
                codigo=unit.codigo, ciclo=index, articulo_scm_id=article.id,
                pieza_color_sku=f"SKU-{index}", color="ROJO", unidad_fisica_id=unit.id,
                station_id="station-2", actor_id=actor.id, operation_id=operation.operation_id,
            ))
        db.session.commit()

        before = (len(db.session.new), len(db.session.dirty), len(db.session.deleted))
        state = vista_state(db.session, actor.id, consultado="RET-C-1")
        after = (len(db.session.new), len(db.session.dirty), len(db.session.deleted))

        assert {item["code"] for item in state["units"]} == {"RET-C-1"}
        assert {item["code"] for item in state["pending_unions"]} == {"RET-C-1"}
        assert state["receipts"] == []
        assert before == after == (0, 0, 0)


def test_vista_state_consulted_rejects_unknown_and_overlong_identity(app):
    from uuid import uuid4

    from app import db
    from app.services.scm_mesa_returns import vista_state
    from app.services.scm_service_support import ScmServiceError

    with app.app_context():
        actor = _state_actor(db, uuid4)
        db.session.commit()

        with pytest.raises(ScmServiceError) as missing:
            vista_state(db.session, actor.id, consultado="NO-EXISTE")
        assert missing.value.code == "QR_NOT_FOUND"
        assert missing.value.status_code == 404

        with pytest.raises(ScmServiceError) as too_long:
            vista_state(db.session, actor.id, consultado="X" * 161)
        assert too_long.value.code == "FIELD_TOO_LONG"
        assert too_long.value.status_code == 422


def test_vista_state_consulted_returns_persisted_code_for_consumed_origin_by_code_and_qr(app):
    from uuid import uuid4

    from app import db
    from app.models.scm_articulos import ScmArticulo
    from app.models.scm_auditoria import ScmOperacion
    from app.models.scm_inventory_kg import ScmEtiquetaUnidadKg, ScmUnidadFisicaKg
    from app.models.scm_mesa_returns import ScmMesaRetornoOrigen, ScmMesaRetornoUnion
    from app.services.scm_mesa_returns import vista_state

    with app.app_context():
        actor = _state_actor(db, uuid4)
        article = ScmArticulo(
            codigo=f"PC-{uuid4().hex[:8]}".upper(), nombre="Pieza origen consumido",
            clase="PIEZA_COLOR", unidad_inventario="KG",
        )
        db.session.add(article)
        db.session.flush()
        source = ScmUnidadFisicaKg(
            public_id=uuid4(), codigo="SRC-CONSULTED-1", articulo_scm_id=article.id,
            estado="HISTORICA", estado_logistico="REVERSADA", estado_calidad="SIN_CONTROL",
        )
        target = ScmUnidadFisicaKg(
            public_id=uuid4(), codigo="UNION-CONSULTED-1", articulo_scm_id=article.id,
            estado="ACTIVA", estado_logistico="PENDIENTE_VERIFICACION", estado_calidad="SIN_CONTROL",
        )
        db.session.add_all([source, target])
        db.session.flush()
        source.unidad_raiz_id = source.id
        target.unidad_raiz_id = target.id
        label_id = uuid4()
        db.session.add(ScmEtiquetaUnidadKg(
            public_id=label_id, unidad_id=source.id, version=1,
            payload_json={"v": 1, "label_id": str(label_id)},
            payload_hash="d" * 64, estado="GENERADA",
        ))
        operation = ScmOperacion(
            operation_id=uuid4(), endpoint="state-consulted-origin", actor_id=actor.id,
            request_sha256="s" * 64, response_json=None,
        )
        db.session.add(operation)
        db.session.flush()
        union = ScmMesaRetornoUnion(
            codigo=target.codigo, ciclo=1, articulo_scm_id=article.id,
            pieza_color_sku="SKU-CONSULTED", color="ROJO", unidad_fisica_id=target.id,
            station_id="station-2", actor_id=actor.id, operation_id=operation.operation_id,
        )
        db.session.add(union)
        db.session.flush()
        db.session.add(ScmMesaRetornoOrigen(
            union_id=union.id, unidad_fisica_id=source.id, ciclo=1,
            neto_retirado_kg="2.000", pieza_color_sku="SKU-CONSULTED", color="ROJO",
            actor_id=actor.id,
        ))
        db.session.commit()

        for scan in (source.codigo, f'{{"v":1,"label_id":"{label_id}"}}'):
            state = vista_state(db.session, actor.id, consultado=scan)
            assert state["resolved_code"] == source.codigo
            assert {item["code"] for item in state["units"]} == {target.codigo}
            assert {item["code"] for item in state["pending_unions"]} == {target.codigo}


def test_vista_state_exposes_matching_variant_hex_for_normal_and_pending_units(app):
    from uuid import uuid4

    from app import db
    from app.models.producto import ColorBase, ColorProduccion, FamiliaColor, PiezaColor
    from app.models.scm_articulos import ScmArticulo
    from app.models.scm_auditoria import ScmOperacion
    from app.models.scm_inventory_kg import (
        ScmReservaUnidadKg,
        ScmRetiroArmadoKg,
        ScmRetiroArmadoKgItem,
        ScmUnidadFisicaKg,
    )
    from app.models.scm_mesa_returns import ScmMesaRetornoUnion
    from app.services.scm_mesa_returns import vista_state

    with app.app_context():
        actor = _state_actor(db, uuid4)
        family = FamiliaColor(codigo=uuid4().int % 1000000, nombre=f"FAM-{uuid4().hex[:8]}")
        base = ColorBase(nombre=f"BASE-{uuid4().hex[:8]}")
        production = ColorProduccion(color_base_rel=base, familia_color_rel=family, hex_referencia="#12AB34")
        variant = PiezaColor(sku=f"PC-H-{uuid4().hex[:8]}".upper(), piezas="Pieza hex", color_produccion_rel=production)
        db.session.add_all([family, base, production, variant])
        db.session.flush()
        article = db.session.query(ScmArticulo).filter_by(codigo=variant.sku).one()

        normal = ScmUnidadFisicaKg(public_id=uuid4(), codigo="RET-H-NORMAL", articulo_scm_id=article.id,
                                   estado="ACTIVA", estado_logistico="RETIRADA_ARMADO", estado_calidad="SIN_CONTROL")
        pending = ScmUnidadFisicaKg(public_id=uuid4(), codigo="RET-H-PENDING", articulo_scm_id=article.id,
                                    estado="ACTIVA", estado_logistico="PENDIENTE_VERIFICACION", estado_calidad="SIN_CONTROL")
        db.session.add_all([normal, pending])
        db.session.flush()
        normal.unidad_raiz_id = normal.id
        pending.unidad_raiz_id = pending.id

        operation = ScmOperacion(operation_id=uuid4(), endpoint="state-hex", actor_id=actor.id,
                                  request_sha256="h" * 64, response_json=None)
        db.session.add(operation)
        db.session.flush()
        withdrawal = ScmRetiroArmadoKg(codigo=f"RET-H-{uuid4().hex[:8]}", actor_id=actor.id,
                                       operation_id=operation.operation_id)
        db.session.add(withdrawal)
        db.session.flush()
        reservation = ScmReservaUnidadKg(unidad_id=normal.id, cantidad_snapshot_kg=1,
                                         estado="RETIRADA", actor_id=actor.id,
                                         operation_id=operation.operation_id)
        db.session.add(reservation)
        db.session.flush()
        db.session.add(ScmRetiroArmadoKgItem(retiro_id=withdrawal.id, unidad_id=normal.id,
                                             reserva_id=reservation.id, neto_entregado_kg=1))
        union = ScmMesaRetornoUnion(codigo=pending.codigo, ciclo=1, articulo_scm_id=article.id,
                                    pieza_color_sku=variant.sku, color=production.nombre,
                                    unidad_fisica_id=pending.id, station_id="station-2",
                                    actor_id=actor.id, operation_id=operation.operation_id)
        db.session.add(union)
        db.session.commit()

        state = vista_state(db.session, actor.id)
        by_code = {item["code"]: item for item in state["units"]}
        assert by_code[normal.codigo]["color"] == production.nombre
        assert by_code[normal.codigo]["color_hex"] == "#12AB34"
        assert by_code[pending.codigo]["color"] == production.nombre
        assert by_code[pending.codigo]["color_hex"] == "#12AB34"

        union.color = "LEGACY SNAPSHOT"
        db.session.commit()
        state = vista_state(db.session, actor.id)
        pending_payload = next(item for item in state["units"] if item["code"] == pending.codigo)
        assert pending_payload["color"] == "LEGACY SNAPSHOT"
        assert pending_payload["color_hex"] is None


def test_simple_return_can_complete_a_second_cycle(app):
    """The same canonical QR is reusable only after a new physical withdrawal."""
    from uuid import uuid4

    from app import db
    from app.models.estacion_pesaje import EstacionPesaje
    from app.models.scm_auditoria import ScmOperacion
    from app.models.scm_catalogos import ScmCapacidad
    from app.models.scm_articulos import ScmArticulo
    from app.models.scm_inventory import ScmUbicacionInventario
    from app.models.scm_inventory_kg import (
        ScmReservaUnidadKg,
        ScmRetiroArmadoKg,
        ScmRetiroArmadoKgItem,
        ScmUnidadFisicaKg,
    )
    from app.models.scm_inventory_operations import ScmAlmacen, ScmAlmacenTrabajador
    from app.models.scm_mesa_returns import ScmMesaRetornoRecibo, ScmMesaRetornoUnion
    from app.models.trabajador import RolOperativo, Trabajador
    from app.services.scm_mesa_returns import dispatch, label, vista_state

    with app.app_context():
        capability = ScmCapacidad(codigo="RETORNO_RECIBIR", nombre="Retorno Mesa")
        role = RolOperativo(codigo=f"MESA-{uuid4().hex[:8]}", nombre="Mesa")
        role.capacidades.append(capability)
        actor = Trabajador(codigo="ESTACION-2", nombres="Mesa", apellidos="Dos", activo=True)
        actor.roles.append(role)
        article = ScmArticulo(codigo=f"PC-{uuid4().hex[:8]}".upper(), nombre="Pieza", clase="PIEZA_COLOR", unidad_inventario="KG")
        warehouse = ScmAlmacen(codigo=f"WH-{uuid4().hex[:8]}".upper(), nombre="Produccion", tipo="PIEZAS_WIP")
        location = ScmUbicacionInventario(codigo="PRODUCCION_KG", nombre="Produccion KG", almacen=warehouse, tipo="POSICION")
        station = EstacionPesaje(station_id=str(uuid4()), codigo="MESA-ESTACION-2", nombre="Mesa", ubicacion="Mesa", token_hash=uuid4().hex)
        db.session.add_all([capability, role, actor, article, warehouse, location, station])
        db.session.flush()
        db.session.add(ScmAlmacenTrabajador(almacen_id=warehouse.id, trabajador_id=actor.id,
                                            clases_articulo_json=["PIEZA_COLOR"], asignado_por_id=actor.id))
        unit = ScmUnidadFisicaKg(public_id=uuid4(), codigo="BOLSA-1", articulo_scm_id=article.id,
                                 estado="ACTIVA", estado_logistico="RETIRADA_ARMADO", estado_calidad="SIN_CONTROL",
                                 kg_entregado=5, almacen_responsable_id=warehouse.id, version=1)
        db.session.add(unit)
        db.session.flush()
        unit.unidad_raiz_id = unit.id
        withdrawal_op = ScmOperacion(operation_id=uuid4(), endpoint="fixture", actor_id=actor.id, request_sha256="a" * 64, response_json={}, estado_http=201)
        db.session.add(withdrawal_op)
        db.session.flush()
        withdrawal = ScmRetiroArmadoKg(codigo="RET-1", actor_id=actor.id, almacen_responsable_id=warehouse.id, operation_id=withdrawal_op.operation_id)
        db.session.add(withdrawal)
        db.session.flush()
        reservation = ScmReservaUnidadKg(unidad_id=unit.id, cantidad_snapshot_kg=5, estado="RETIRADA", actor_id=actor.id, operation_id=withdrawal_op.operation_id)
        db.session.add(reservation)
        db.session.flush()
        db.session.add(ScmRetiroArmadoKgItem(retiro_id=withdrawal.id, unidad_id=unit.id, reserva_id=reservation.id, neto_entregado_kg=5))
        db.session.commit()

        station_id = station.station_id
        from app.services.scm_service_support import ScmServiceError
        location.activo = False
        db.session.commit()
        with pytest.raises(ScmServiceError) as inactive:
            dispatch(db.session, actor.id, station_id, "/receive", {
                "code": unit.codigo, "net_kg": "4.000",
                "captura": {"token": "inactive", "codigo": unit.codigo, "kg": "4.000", "base": "NT", "captured_at": "2026-11-19T09:00:00Z"},
            }, uuid4())
        assert inactive.value.code == "LOCATION_NOT_FOUND"
        location.activo = True
        assignment = db.session.query(ScmAlmacenTrabajador).filter_by(almacen_id=warehouse.id, trabajador_id=actor.id).one()
        db.session.delete(assignment)
        db.session.commit()
        with pytest.raises(ScmServiceError) as out_of_scope:
            dispatch(db.session, actor.id, station_id, "/receive", {
                "code": unit.codigo, "net_kg": "4.000",
                "captura": {"token": "out-of-scope", "codigo": unit.codigo, "kg": "4.000", "base": "NT", "captured_at": "2026-11-19T09:30:00Z"},
            }, uuid4())
        assert out_of_scope.value.code == "LOCATION_NOT_FOUND"
        db.session.add(ScmAlmacenTrabajador(almacen_id=warehouse.id, trabajador_id=actor.id,
                                            clases_articulo_json=["PIEZA_COLOR"], asignado_por_id=actor.id))
        db.session.commit()
        first = dispatch(db.session, actor.id, station_id, "/receive", {
            "code": unit.codigo, "net_kg": "4.000",
            "captura": {"token": "cycle-1", "codigo": unit.codigo, "kg": "4.000", "base": "NT", "captured_at": "2026-11-19T10:00:00Z"},
        }, uuid4())
        assert first[0]["neto"] == "4.000"
        assert unit.estado == "ACTIVA"
        assert unit.estado_logistico == "RECIBIDA_ALMACEN"

        # New real withdrawal of the same canonical unit.
        unit.estado_logistico = "RETIRADA_ARMADO"
        unit.saldo_id = None
        unit.ubicacion_id = None
        unit.recepcion_vigente_id = None
        unit.kg_entregado = 4
        unit.kg_verificados = None
        withdrawal2_op = ScmOperacion(operation_id=uuid4(), endpoint="fixture-2", actor_id=actor.id, request_sha256="b" * 64, response_json={}, estado_http=201)
        db.session.add(withdrawal2_op)
        db.session.flush()
        withdrawal2 = ScmRetiroArmadoKg(codigo="RET-2", actor_id=actor.id, almacen_responsable_id=warehouse.id, operation_id=withdrawal2_op.operation_id)
        db.session.add(withdrawal2)
        db.session.flush()
        reservation2 = ScmReservaUnidadKg(unidad_id=unit.id, cantidad_snapshot_kg=4, estado="RETIRADA", actor_id=actor.id, operation_id=withdrawal2_op.operation_id)
        db.session.add(reservation2)
        db.session.flush()
        db.session.add(ScmRetiroArmadoKgItem(retiro_id=withdrawal2.id, unidad_id=unit.id, reserva_id=reservation2.id, neto_entregado_kg=4))
        db.session.commit()

        second = dispatch(db.session, actor.id, station_id, "/receive", {
            "code": unit.codigo, "net_kg": "3.000",
            "captura": {"token": "cycle-2", "codigo": unit.codigo, "kg": "3.000", "base": "NT", "captured_at": "2026-11-19T11:00:00Z"},
        }, uuid4())
        assert second[0]["neto"] == "3.000"
        assert second[0]["operation_id"] != first[0]["operation_id"]
        assert db.session.query(ScmMesaRetornoRecibo).count() == 2
        state = vista_state(db.session, actor.id)
        assert {item["operation_id"] for item in state["receipts"]} == {
            str(row.operation_id) for row in db.session.query(ScmMesaRetornoRecibo).all()
        }
        latest_label = label(db.session, actor.id, unit.codigo)
        assert latest_label["receipt_operation_id"] == second[0]["operation_id"]
        history = vista_state(db.session, actor.id, vista="historial", page=1, per_page=1)
        assert history["has_more"] is True
        assert history["receipts"][0]["can_reprint"] is True
        older = vista_state(db.session, actor.id, vista="historial", page=2, per_page=1)
        assert older["receipts"][0]["can_reprint"] is False

        # A newer pending cycle supersedes the received identity for QR-based
        # printing; history must not point the station at the wrong operation.
        pending_op = ScmOperacion(
            operation_id=uuid4(), endpoint="pending-cycle-3", actor_id=actor.id,
            request_sha256="c" * 64, response_json={}, estado_http=201,
        )
        db.session.add(pending_op)
        db.session.flush()
        db.session.add(ScmMesaRetornoUnion(
            codigo=unit.codigo, ciclo=3, articulo_scm_id=article.id,
            pieza_color_sku=article.codigo, color=None, unidad_fisica_id=unit.id,
            station_id=station_id, actor_id=actor.id, operation_id=pending_op.operation_id,
        ))
        db.session.commit()
        newest_received = vista_state(db.session, actor.id, vista="historial", page=1, per_page=1)
        assert newest_received["receipts"][0]["can_reprint"] is False
