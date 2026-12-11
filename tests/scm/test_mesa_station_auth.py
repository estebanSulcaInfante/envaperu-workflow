"""Central Mesa station authentication and scope contract tests."""
import hashlib
import uuid

import pytest

from app.extensions import db
from app.models.estacion_pesaje import EstacionPesaje
from app.models.scm_catalogos import ScmCapacidad
from app.models.scm_inventory import ScmUbicacionInventario
from app.models.scm_inventory_operations import ScmAlmacen
from app.models.trabajador import RolOperativo, Trabajador
from app.services.scm_mesa_inventory import _weigh
from app.services.scm_service_support import ScmServiceError


def _station(app, *, station_code, actor_code, token, capabilities):
    with app.app_context():
        caps = []
        for code in capabilities:
            cap = ScmCapacidad.query.filter_by(codigo=code).one_or_none()
            if cap is None:
                cap = ScmCapacidad(codigo=code, nombre=code)
                db.session.add(cap)
            caps.append(cap)
        role = RolOperativo(
            codigo=f"TEST_{actor_code}", nombre=f"Test {actor_code}", capacidades=caps,
        )
        actor = Trabajador(
            codigo=actor_code, nombres="Estación", apellidos=actor_code,
            nombre_corto=actor_code, roles=[role],
        )
        station = EstacionPesaje(
            station_id=str(uuid.uuid4()), codigo=station_code,
            nombre=station_code, ubicacion="Mesa", estado_admin="ACTIVA",
            token_hash=hashlib.sha256(token.encode()).hexdigest(),
        )
        db.session.add_all([role, actor, station])
        db.session.commit()
        return station.station_id


@pytest.fixture
def mesa_tokens(app):
    e1 = "e1-inventory-token-" + "x" * 32
    e2 = "e2-inventory-token-" + "y" * 32
    e1_station_id = _station(
        app, station_code="MESA-ESTACION-1", actor_code="ESTACION-1-INV",
        token=e1, capabilities=("INVENTARIO_VER", "INVENTARIO_AJUSTAR"),
    )
    e2_station_id = _station(
        app, station_code="MESA-ESTACION-2", actor_code="ESTACION-2",
        token=e2, capabilities=("INVENTARIO_VER", "INVENTARIO_AJUSTAR", "INVENTARIO_CONTEO_C66", "RETORNO_RECIBIR"),
    )
    return {"e1": e1, "e2": e2, "e1_station_id": e1_station_id, "e2_station_id": e2_station_id}


def _headers(token, *, key=True):
    result = {"Authorization": f"Bearer {token}"}
    if key:
        result["Idempotency-Key"] = str(uuid.uuid4())
    return result


def test_e1_is_limited_to_inventory_and_cannot_use_generic_station_api(app, client, mesa_tokens, monkeypatch):
    monkeypatch.delenv("SCM_MESA_INVENTARIO_HABILITADO", raising=False)
    monkeypatch.delenv("SCM_MESA_MOVIMIENTOS_HABILITADOS", raising=False)
    monkeypatch.setenv("SCM_MESA_RETORNOS_HABILITADOS", "1")
    e1 = _headers(mesa_tokens["e1"])

    assert client.get("/api/integration/v1/mesa/inventario/estado", headers=e1).status_code == 200
    assert client.get("/api/integration/v1/mesa/inventario/sesiones-repesaje", headers=e1).status_code != 403
    assert client.post("/api/integration/v1/mesa/inventario/repesaje-candidato", headers=e1, json={}).status_code != 403
    assert client.post("/api/integration/v1/mesa/inventario/antiguas", headers=e1, json={}).status_code == 409
    assert client.post("/api/integration/v1/mesa/inventario/repesajes", headers=e1, json={}).status_code == 409

    for path, method in (
        ("state", "get"),
        ("retornos/etiqueta/RET-1", "get"),
        ("unions", "post"),
        ("inventario/sesiones", "post"),
        ("inventario/faltantes", "post"),
        ("inventario/revision", "post"),
        ("inventario/revision/sesiones/00000000-0000-0000-0000-000000000001/aprobar", "post"),
    ):
        response = getattr(client, method)(f"/api/integration/v1/mesa/{path}", headers=e1, json={})
        assert response.status_code == 403, (path, response.get_json())

    generic = client.post(
        f"/api/integration/v1/stations/{mesa_tokens['e1_station_id']}/kg-return-units/resolve",
        headers={
            "Authorization": f"Bearer {mesa_tokens['e1']}",
            "X-Station-Version": "test",
            "X-Correlation-Id": str(uuid.uuid4()),
        }, json={"actor_id": 1, "code": "X"},
    )
    assert generic.status_code == 403


def test_both_stations_use_demand_loaded_inventory_views_and_fail_closed_queries(app, client, mesa_tokens, monkeypatch):
    monkeypatch.delenv("SCM_MESA_INVENTARIO_HABILITADO", raising=False)
    for token in (mesa_tokens["e1"], mesa_tokens["e2"]):
        headers = _headers(token, key=False)
        assert client.get("/api/integration/v1/mesa/inventario/estado?vista=resumen", headers=headers).get_json() == {"por_pesar": 0}
        assert set(client.get("/api/integration/v1/mesa/inventario/estado?vista=articulos", headers=headers).get_json()) == {"articulos", "zonas"}
        assert client.get("/api/integration/v1/mesa/inventario/estado?codigo=NO-EXISTE", headers=headers).status_code == 404
        assert client.get("/api/integration/v1/mesa/inventario/estado?codigo=X&zona=Z", headers=headers).status_code == 400
        assert client.get("/api/integration/v1/mesa/inventario/estado?codigo=X&codigo=Y", headers=headers).status_code == 400


def test_e2_gates_remain_separate_from_inventory_flag(app, client, mesa_tokens, monkeypatch):
    monkeypatch.setenv("SCM_MESA_INVENTARIO_HABILITADO", "1")
    monkeypatch.delenv("SCM_MESA_MOVIMIENTOS_HABILITADOS", raising=False)
    e2 = _headers(mesa_tokens["e2"])
    response = client.post("/api/integration/v1/mesa/unions", headers=e2, json={})
    assert response.status_code == 409
    response = client.post("/api/integration/v1/mesa/inventario/faltantes", headers=e2, json={})
    assert response.status_code == 409

    monkeypatch.setenv("SCM_MESA_MOVIMIENTOS_HABILITADOS", "1")
    monkeypatch.delenv("SCM_MESA_INVENTARIO_HABILITADO", raising=False)
    response = client.post("/api/integration/v1/mesa/inventario/antiguas", headers=e2, json={})
    assert response.status_code == 409


def test_return_flag_is_scoped_and_overrides_legacy_gate(app, client, mesa_tokens, monkeypatch):
    """Return writes have an explicit gate without opening legacy adjustments."""
    monkeypatch.setenv("SCM_MESA_INVENTARIO_HABILITADO", "1")
    monkeypatch.setenv("SCM_MESA_MOVIMIENTOS_HABILITADOS", "1")
    monkeypatch.setenv("SCM_MESA_RETORNOS_HABILITADOS", "0")
    e2 = _headers(mesa_tokens["e2"])

    for path in ("unions", "receive"):
        blocked = client.post(f"/api/integration/v1/mesa/{path}", headers=e2, json={})
        assert blocked.status_code == 409
        assert "retorno" in blocked.get_json()["error"].lower()

    state = client.get("/api/integration/v1/mesa/state", headers=e2)
    assert state.status_code == 200
    assert state.get_json()["retornos_habilitados"] is False
    assert "retorno" in state.get_json()["retornos_mensaje"].lower()


def test_return_flag_opens_only_returns_and_keeps_legacy_adjustment_closed(app, client, mesa_tokens, monkeypatch):
    monkeypatch.setenv("SCM_MESA_INVENTARIO_HABILITADO", "1")
    monkeypatch.delenv("SCM_MESA_MOVIMIENTOS_HABILITADOS", raising=False)
    monkeypatch.setenv("SCM_MESA_RETORNOS_HABILITADOS", "1")
    e2 = _headers(mesa_tokens["e2"])

    # The return gate is open: this reaches payload validation instead of the
    # station rollout 409, without requiring a real union fixture here.
    opened = client.post("/api/integration/v1/mesa/unions", headers=e2, json={})
    assert opened.status_code == 422

    legacy = client.post("/api/integration/v1/mesa/inventario/faltantes", headers=e2, json={})
    assert legacy.status_code == 409
    assert "ajustes directos" in legacy.get_json()["error"].lower()

    state = client.get("/api/integration/v1/mesa/state", headers=e2)
    assert state.status_code == 200
    assert state.get_json()["retornos_habilitados"] is True


def test_return_flag_falls_back_to_legacy_for_existing_deployments(app, client, mesa_tokens, monkeypatch):
    monkeypatch.delenv("SCM_MESA_RETORNOS_HABILITADOS", raising=False)
    monkeypatch.setenv("SCM_MESA_MOVIMIENTOS_HABILITADOS", "1")
    e2 = _headers(mesa_tokens["e2"])

    opened = client.post("/api/integration/v1/mesa/unions", headers=e2, json={})
    assert opened.status_code == 422

    state = client.get("/api/integration/v1/mesa/state", headers=e2)
    assert state.status_code == 200
    assert state.get_json()["retornos_habilitados"] is True


def test_state_query_is_authenticated_and_rejects_unknown_identity_without_writes(app, client, mesa_tokens, monkeypatch):
    monkeypatch.setenv("SCM_MESA_RETORNOS_HABILITADOS", "1")
    e2 = _headers(mesa_tokens["e2"], key=False)

    state = client.get("/api/integration/v1/mesa/state", headers=e2)
    assert state.status_code == 200
    assert set((state.get_json() or {})) >= {"units", "receipts", "pending_unions", "retornos_habilitados"}
    assert "resolved_code" not in state.get_json()

    missing = client.get(
        "/api/integration/v1/mesa/state?codigo=NO-EXISTE",
        headers=e2,
    )
    assert missing.status_code == 404
    assert missing.get_json()["error"]["code"] == "QR_NOT_FOUND"

    too_long = client.get(
        "/api/integration/v1/mesa/state?codigo=" + ("X" * 161),
        headers=e2,
    )
    assert too_long.status_code == 422
    assert too_long.get_json()["error"]["code"] == "FIELD_TOO_LONG"


def test_capture_station_and_kg_base_are_bound_to_authenticated_station(app, mesa_tokens):
    with app.app_context():
        actor = Trabajador.query.filter_by(codigo="ESTACION-1-INV").one()
        body = {
            "codigo": "NO-EXISTE",
            "bruto": "5.000",
            "tara": "1.000",
            "clave": "capture-test",
            "captura": {
                "token": "opaque", "codigo": "NO-EXISTE", "kg": "5.000",
                "base": "KG", "captured_at": "2026-11-26T10:00:00Z",
                "reading_id": "e1-reading", "station_id": "ESTACION-1",
            },
        }
        with pytest.raises(ScmServiceError) as missing:
            _weigh(db.session, actor.id, body, uuid.uuid4(), station_id="ESTACION-1")
        assert missing.value.code != "CAPTURE_INVALID"

        body["captura"]["station_id"] = "ESTACION-2"
        with pytest.raises(ScmServiceError) as spoof:
            _weigh(db.session, actor.id, body, uuid.uuid4(), station_id="ESTACION-1")
        assert spoof.value.code == "CAPTURE_STATION_CONFLICT"

        body["captura"]["station_id"] = "ESTACION-2"
        with pytest.raises(ScmServiceError) as e2_base:
            _weigh(db.session, actor.id, body, uuid.uuid4(), station_id="ESTACION-2")
        assert e2_base.value.code == "CAPTURE_INVALID"


def test_e1_provision_accepts_digest_and_is_idempotent_without_storing_secret(app):
    from scripts.provision_mesa_estacion1 import provision

    digest = "a" * 64
    with app.app_context():
        warehouse = ScmAlmacen(
            codigo="WH-E1-PROVISION", nombre="Mesa E1", tipo="PIEZAS_WIP",
        )
        db.session.add(warehouse)
        db.session.flush()
        db.session.add(ScmUbicacionInventario(
            codigo="PRODUCCION_KG", nombre="Producción KG", tipo="PUNTO_PRODUCCION",
            permite_saldo_libre=True, clases_articulo_json=["PIEZA_COLOR"], almacen_id=warehouse.id,
        ))
        db.session.add_all([
            ScmCapacidad(codigo="INVENTARIO_VER", nombre="Inventario ver"),
            ScmCapacidad(codigo="INVENTARIO_AJUSTAR", nombre="Inventario ajustar"),
        ])
        db.session.commit()

        provision(db.session, digest, is_sha256=True)
        provision(db.session, digest, is_sha256=True)
        station = EstacionPesaje.query.filter_by(codigo="MESA-ESTACION-1").one()
        actor = Trabajador.query.filter_by(codigo="ESTACION-1-INV").one()
        role = actor.roles[0]
        assert station.token_hash == digest
        assert {cap.codigo for cap in role.capacidades} == {"INVENTARIO_VER", "INVENTARIO_AJUSTAR"}
        assert actor.codigo not in station.token_hash
        db.session.add(ScmCapacidad(codigo="RETORNO_RECIBIR", nombre="Recibir retorno"))
        db.session.commit()
        provision(db.session, digest, is_sha256=True, habilitar_retornos=True)
        provision(db.session, digest, is_sha256=True)
        assert {cap.codigo for cap in role.capacidades} == {"RETORNO_RECIBIR", "INVENTARIO_VER", "INVENTARIO_AJUSTAR"}
        assert station.token_hash == digest
        other = Trabajador(codigo="OTRO", nombres="Otro", apellidos="Operario", roles=[role])
        db.session.add(other)
        db.session.commit()
        with pytest.raises(RuntimeError, match="otro trabajador"):
            provision(db.session, digest, is_sha256=True, habilitar_retornos=True)
