"""HTTP boundary for the shared SCM count (device credentials have a different API)."""
import hashlib
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from flask import Flask, g
from app.api.rutas_inventario_c66 import conteo_c66_bp
from app.api.rutas_inventario_repesaje import repesaje_bp
from app.api.rutas_mesa_central import mesa_bp
from app.api.rutas_mesa_central import mesa_operation


@pytest.fixture
def http_app():
    app = Flask(__name__)
    app.register_blueprint(conteo_c66_bp, url_prefix="/conteo")
    return app


def test_no_web_identity_cannot_read_or_write_even_with_actor_header(http_app):
    c = http_app.test_client()
    assert c.get("/conteo/estado", headers={"X-Actor-Id":"1"}).status_code == 401
    assert c.post("/conteo/sesiones", json={}).status_code == 401


def test_web_uses_operation_key_and_keeps_adjustment_explicit(http_app):
    @http_app.before_request
    def fixture_verified_session():
        g.scm_actor_id = 73

    c = http_app.test_client()
    path = "app.api.rutas_inventario_c66"
    with patch(path + ".load_actor") as authorize, patch(path + ".warehouse_scope", return_value={"configured": False}), patch(path + ".inventory.dispatch", return_value=({"id":"test"}, 201)) as command:
        key = uuid4()
        body = {"nombre": "Conteo mañana", "zona": "Z1", "articulo_ids": ["12"]}
        assert c.post("/conteo/sesiones", json=body).status_code == 422
        assert c.post("/conteo/sesiones", json=body, headers={"Idempotency-Key":str(key)}).status_code == 201
        assert command.call_args.args[1:] == (73, "POST", "/sesiones", {**body, "clave":str(key)}, key)
        assert authorize.call_args.kwargs == {"capability":"INVENTARIO_CONTEO_C66"}
        for op in ("pesajes", "confirmaciones", "receive"):
            assert c.post("/conteo/"+op, json={}).status_code == 404


def test_web_rejects_new_legacy_name_scope_with_clear_upgrade_message(http_app):
    @http_app.before_request
    def fixture_verified_session():
        g.scm_actor_id = 73

    c = http_app.test_client()
    path = "app.api.rutas_inventario_c66"
    with patch(path + ".load_actor"), patch(path + ".warehouse_scope", return_value={"configured": False}), \
            patch(path + ".inventory.legacy_session_replay_available", return_value=False):
        response = c.post(
            "/conteo/sesiones",
            json={"nombre": "Conteo antiguo", "zona": "Z1", "piezas": ["Tapa"]},
            headers={"Idempotency-Key": str(uuid4())},
        )
    assert response.status_code == 422
    assert response.get_json()["error"]["code"] == "ARTICLE_SCOPE_REQUIRED"
    assert response.get_json()["error"]["message"] == "Actualiza el C66 y selecciona la pieza y el color."


def test_web_replays_materialised_legacy_name_scope(http_app):
    @http_app.before_request
    def fixture_verified_session():
        g.scm_actor_id = 73

    c = http_app.test_client()
    path = "app.api.rutas_inventario_c66"
    with patch(path + ".load_actor"), patch(path + ".warehouse_scope", return_value={"configured": False}), \
            patch(path + ".inventory.legacy_session_replay_available", return_value=True), \
            patch(path + ".inventory.dispatch", return_value=({"id": "historical"}, 201)) as command:
        key = uuid4()
        body = {"nombre": "Conteo antiguo", "zona": "Z1", "piezas": ["Tapa"]}
        response = c.post("/conteo/sesiones", json=body, headers={"Idempotency-Key": str(key)})
    assert response.status_code == 201
    assert command.call_args.args[1:] == (73, "POST", "/sesiones", {**body, "clave": str(key)}, key)


def test_web_accepts_explicit_article_scope_and_rejects_mixed_scope(http_app):
    @http_app.before_request
    def fixture_verified_session():
        g.scm_actor_id = 73

    c = http_app.test_client()
    path = "app.api.rutas_inventario_c66"
    with patch(path + ".load_actor"), patch(path + ".warehouse_scope", return_value={"configured": False}), \
            patch(path + ".inventory.dispatch", return_value=({"id": "test"}, 201)) as command:
        key = uuid4()
        body = {"nombre": "Solo azul", "zona": "Z1", "articulo_ids": ["12"]}
        assert c.post("/conteo/sesiones", json=body, headers={"Idempotency-Key": str(key)}).status_code == 201
        assert command.call_args.args[1:] == (73, "POST", "/sesiones", {**body, "clave": str(key)}, key)
        assert c.post("/conteo/sesiones", json={
            "nombre": "Mixto", "zona": "Z1", "piezas": ["Tapa"], "articulo_ids": ["12"],
        }, headers={"Idempotency-Key": str(uuid4())}).status_code == 422


def test_web_exposes_review_queue_and_commands_with_separate_capability(http_app):
    @http_app.before_request
    def fixture_verified_session():
        g.scm_actor_id = 73

    c = http_app.test_client()
    path = "app.api.rutas_inventario_c66"
    with patch(path + ".load_actor") as authorize, \
            patch(path + ".warehouse_scope", return_value={"configured": False}), \
            patch(path + ".inventory.vista_state_revision", return_value={"revision": {"candidatas": []}}) as view, \
            patch(path + ".inventory.dispatch", return_value=({"token": "review-1"}, 201)) as command:
        assert c.get("/conteo/revision").status_code == 200
        assert view.call_args.args == (view.call_args.args[0], 73)
        assert authorize.call_args.kwargs == {"capability": "INVENTARIO_VER"}

        key = uuid4()
        body = {"codigo": "INV-MESA-001", "cobertura": True,
                "movimientos_revisados": True, "busqueda": True}
        response = c.post("/conteo/revision", json=body,
                          headers={"Idempotency-Key": str(key)})
        assert response.status_code == 201
        assert command.call_args.args[1:] == (73, "POST", "/revision", body, key)

        authorize.reset_mock()
        key = uuid4()
        body = {"codigo": "INV-MESA-001", "token": "review-1",
                "motivo": "Búsqueda dirigida completada", "clave": "ajuste-1"}
        response = c.post("/conteo/faltantes", json=body,
                          headers={"Idempotency-Key": str(key)})
        assert response.status_code == 201
        assert authorize.call_args.kwargs == {"capability": "INVENTARIO_AJUSTAR"}
        assert command.call_args.args[1:] == (73, "POST", "/faltantes", body, key)


def test_reweigh_http_contract_exposes_candidate_without_c66_read(http_app):
    http_app.register_blueprint(repesaje_bp, url_prefix="/inventario")

    @http_app.before_request
    def fixture_verified_session():
        g.scm_actor_id = 73

    c = http_app.test_client()
    path = "app.api.rutas_inventario_repesaje"
    with patch(path + ".load_actor_any"), patch(path + ".load_actor"), \
            patch(path + ".inventory.vista_sesiones_repesaje", return_value={"sesiones": [], "zonas": []}) as sessions, \
            patch(path + ".inventory.candidato_repesaje", return_value={"codigo": "OF-1"}) as candidate:
        assert c.get("/inventario/sesiones-repesaje").status_code == 200
        assert sessions.call_args.args[1] == 73
        response = c.post("/inventario/repesaje-candidato", json={"codigo": "OF-1", "sesion_id": str(uuid4()), "zona": "Z1"})
        assert response.status_code == 200
        assert candidate.call_args.args[1] == 73


def test_station_cannot_approve_revision_even_when_account_has_adjust_capability(app):
    station_token = "station-secret"
    station = SimpleNamespace(
        token_hash=hashlib.sha256(station_token.encode()).hexdigest(),
        estado_admin="ACTIVA", station_id="station-2",
    )
    actor = SimpleNamespace(id=73, codigo="ESTACION-2", activo=True)
    path = "app.api.rutas_mesa_central"
    station.codigo = "MESA-ESTACION-2"
    with patch(path + ".db.session.scalars", return_value=SimpleNamespace(all=lambda: [station])), \
            patch(path + ".db.session.scalar", return_value=actor):
        response = app.test_client().post(
            "/api/integration/v1/mesa/inventario/revision/sesiones/00000000-0000-0000-0000-000000000001/aprobar",
            headers={"Authorization": f"Bearer {station_token}", "Idempotency-Key": str(uuid4())},
            json={"version_revision": "0" * 64, "codigos": []},
        )
    assert response.status_code == 403
    assert response.get_json()["error"]["code"] == "STATION_APPROVAL_FORBIDDEN"


@pytest.mark.parametrize("station_identity", ["ESTACION-1", "ESTACION-2"])
def test_central_pending_view_uses_small_projection_without_full_state(http_app, station_identity):
    from flask import g

    with patch("app.services.scm_mesa_inventory.vista_state_pendientes", return_value={"pendientes": [{"codigo": "P-1"}]}) as pending, \
            patch("app.services.scm_mesa_inventory.vista_state") as full:
        with http_app.test_request_context("/mesa/inventario/estado?vista=pendientes"):
            g.mesa_actor_id = 73
            g.mesa_station_identity = station_identity
            response = mesa_operation("inventario/estado")
        assert response.get_json() == {"pendientes": [{"codigo": "P-1"}]}
        assert pending.call_args.args[1] == 73
        full.assert_not_called()
