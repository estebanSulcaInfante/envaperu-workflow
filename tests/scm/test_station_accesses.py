import hashlib
from uuid import uuid4

from app.extensions import db
from app.models.estacion_pesaje import EstacionPesaje
from app.models.scm_auditoria import ScmEvento
from app.models.scm_catalogos import ScmCapacidad
from app.models.scm_estacion_acceso import ScmEstacionAcceso
from app.models.trabajador import RolOperativo, Trabajador


FEATURES = {
    "production_weighing": True,
    "print_queue": True,
    "inventory": True,
    "assembly_returns": True,
    "assembly_dispatch": False,
}


def _admin_headers(app):
    with app.app_context():
        actor = Trabajador.query.filter_by(codigo="TRB-01").one()
        role = actor.roles[0]
        capability = ScmCapacidad(
            codigo="AUTORIZACION_SCM_ADMINISTRAR",
            nombre="Administrar autorizaciones SCM",
        )
        role.capacidades.append(capability)
        db.session.add(capability)
        db.session.commit()
        return {"X-Actor-Id": str(actor.id)}


def _mesa_station(app, *, code, station_id, actor_code, token):
    with app.app_context():
        role = RolOperativo(codigo=f"ROLE-{code}", nombre=f"Role {code}")
        actor = Trabajador(
            codigo=actor_code,
            nombres=code,
            apellidos="Mesa",
            activo=True,
            roles=[role],
        )
        station = EstacionPesaje(
            station_id=station_id,
            codigo=code,
            nombre=code,
            ubicacion="TEST",
            estado_admin="ACTIVA",
            token_hash=hashlib.sha256(token.encode()).hexdigest(),
        )
        db.session.add_all([actor, station])
        db.session.commit()


def _seed_accesses(app):
    with app.app_context():
        db.session.add_all([
            ScmEstacionAcceso(
                station_id="E1",
                revision=0,
                features=dict(FEATURES),
                supported=[
                    "production_weighing",
                    "print_queue",
                    "inventory",
                    "assembly_returns",
                    "assembly_dispatch",
                ],
            ),
            ScmEstacionAcceso(
                station_id="E2",
                revision=0,
                features={
                    "production_weighing": False,
                    "print_queue": False,
                    "inventory": True,
                    "assembly_returns": True,
                    "assembly_dispatch": True,
                },
                supported=["inventory", "assembly_returns", "assembly_dispatch"],
            ),
        ])
        db.session.commit()


def test_admin_lists_and_updates_station_accesses_with_audit(app, client):
    _seed_accesses(app)
    headers = _admin_headers(app)

    listed = client.get("/api/scm/estaciones/accesos", headers=headers)
    assert listed.status_code == 200, listed.get_json()
    assert [row["station_id"] for row in listed.get_json()["stations"]] == ["E1", "E2"]
    assert listed.get_json()["stations"][1]["supported"] == [
        "inventory",
        "assembly_returns",
        "assembly_dispatch",
    ]

    updated = client.put(
        "/api/scm/estaciones/E1/accesos",
        headers=headers,
        json={"revision": 0, "features": FEATURES},
    )
    assert updated.status_code == 200, updated.get_json()
    assert updated.get_json()["revision"] == 1
    assert updated.get_json()["features"] == FEATURES

    with app.app_context():
        event = ScmEvento.query.filter_by(
            aggregate_type="ESTACION_ACCESO", aggregate_id="E1"
        ).one()
        assert event.actor_id == int(headers["X-Actor-Id"])
        assert event.occurred_at is not None
        assert event.after_json["revision"] == 1


def test_station_accesses_validate_exact_features_and_optimistic_revision(app, client):
    _seed_accesses(app)
    headers = _admin_headers(app)
    invalid = client.put(
        "/api/scm/estaciones/E2/accesos",
        headers=headers,
        json={
            "revision": 0,
            "features": {**FEATURES, "extra": True},
        },
    )
    assert invalid.status_code == 400

    unsupported = client.put(
        "/api/scm/estaciones/E2/accesos",
        headers=headers,
        json={"revision": 0, "features": FEATURES},
    )
    assert unsupported.status_code == 400

    updated = client.put(
        "/api/scm/estaciones/E1/accesos",
        headers=headers,
        json={"revision": 0, "features": FEATURES},
    )
    assert updated.status_code == 200
    stale = client.put(
        "/api/scm/estaciones/E1/accesos",
        headers=headers,
        json={"revision": 0, "features": FEATURES},
    )
    assert stale.status_code == 409


def test_mesa_accesses_returns_only_station_row_from_bearer_token(app, client):
    _seed_accesses(app)
    _mesa_station(
        app,
        code="MESA-ESTACION-1",
        station_id="mesa-e1",
        actor_code="ESTACION-1-INV",
        token="e1-token",
    )
    _mesa_station(
        app,
        code="MESA-ESTACION-2",
        station_id="mesa-e2",
        actor_code="ESTACION-2",
        token="e2-token",
    )

    response = client.get(
        "/api/integration/v1/mesa/accesos",
        headers={"Authorization": "Bearer e1-token"},
    )
    assert response.status_code == 200, response.get_json()
    assert response.get_json()["station_id"] == "E1"
    other = client.get(
        "/api/integration/v1/mesa/accesos?station_id=E1",
        headers={"Authorization": "Bearer e2-token"},
    )
    assert other.status_code == 200
    assert other.get_json()["station_id"] == "E2"
    assert client.get("/api/integration/v1/mesa/accesos").status_code == 401

    headers = _admin_headers(app)
    changed = client.put(
        "/api/scm/estaciones/E1/accesos", headers=headers,
        json={"revision": 0, "features": {**FEATURES, "assembly_dispatch": True}},
    )
    assert changed.status_code == 200
    assert client.get(
        "/api/integration/v1/mesa/accesos", headers={"Authorization": "Bearer e1-token"}
    ).get_json() == changed.get_json()
    assert client.get(
        "/api/integration/v1/mesa/accesos", headers={"Authorization": "Bearer e2-token"}
    ).get_json() == other.get_json()


def test_station_accesses_require_admin_capability(app, client):
    with app.app_context():
        actor = Trabajador.query.filter_by(codigo="TRB-01").one()
        actor_id = actor.id
    response = client.get(
        "/api/scm/estaciones/accesos",
        headers={"X-Actor-Id": str(actor_id)},
    )
    assert response.status_code == 403


def test_supabase_guard_denies_read_and_write_without_capability(app, client):
    class FakeVerifier:
        def verify(self, _token):
            return {"sub": str(auth_user_id)}

    auth_user_id = uuid4()
    with app.app_context():
        actor = Trabajador.query.filter_by(codigo="TRB-01").one()
        actor.auth_user_id = auth_user_id
        db.session.commit()
    app.config["SCM_AUTH_MODE"] = "supabase"
    app.extensions["scm_token_verifier"] = FakeVerifier()
    headers = {"Authorization": "Bearer valido"}

    denied_read = client.get("/api/scm/estaciones/accesos", headers=headers)
    denied_write = client.put(
        "/api/scm/estaciones/E1/accesos",
        headers=headers,
        json={"revision": 0, "features": FEATURES},
    )
    assert denied_read.status_code == 403
    assert denied_write.status_code == 403
    assert denied_read.get_json()["error"]["code"] == "CAPABILITY_REQUIRED"
    assert denied_write.get_json()["error"]["code"] == "CAPABILITY_REQUIRED"
