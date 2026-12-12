from datetime import datetime, timezone

from sqlalchemy import select, update

from app.models.scm_auditoria import ScmEvento
from app.models.scm_estacion_acceso import ScmEstacionAcceso
from app.services.scm_service_support import (
    ScmServiceError,
    actor_snapshot,
    load_actor,
    reject_unknown_fields,
)


FEATURE_KEYS = (
    "production_weighing",
    "print_queue",
    "inventory",
    "assembly_returns",
    "assembly_dispatch",
)
SUPPORTED_BY_STATION = {
    "E1": list(FEATURE_KEYS),
    "E2": ["inventory", "assembly_returns", "assembly_dispatch"],
}


def _ensure_station(station_id):
    if station_id not in SUPPORTED_BY_STATION:
        raise ScmServiceError(
            "STATION_NOT_FOUND",
            "La estación solicitada no existe.",
            status_code=404,
        )


def _row(session, station_id):
    row = session.get(ScmEstacionAcceso, station_id)
    if row is None:
        raise ScmServiceError(
            "STATION_ACCESS_NOT_CONFIGURED",
            "La configuración de acceso de la estación no existe.",
            status_code=500,
        )
    return row


def list_station_accesses(session, *, actor_id):
    load_actor(session, actor_id, capability="AUTORIZACION_SCM_ADMINISTRAR")
    return {
        "stations": [
            row.to_dict()
            for row in session.scalars(
                select(ScmEstacionAcceso).order_by(ScmEstacionAcceso.station_id)
            ).all()
        ]
    }


def get_station_access(session, *, station_id):
    _ensure_station(station_id)
    return _row(session, station_id).to_dict()


def _validate_payload(data, *, station_id):
    if not isinstance(data, dict):
        raise ScmServiceError(
            "JSON_OBJECT_REQUIRED",
            "Se requiere un objeto JSON.",
            status_code=400,
        )
    reject_unknown_fields(data, allowed={"revision", "features"})
    if set(data) != {"revision", "features"}:
        raise ScmServiceError(
            "INVALID_ACCESS_PAYLOAD",
            "revision y features son obligatorios.",
            status_code=400,
        )
    revision = data["revision"]
    if not isinstance(revision, int) or isinstance(revision, bool) or revision < 0:
        raise ScmServiceError(
            "REVISION_REQUIRED",
            "revision debe ser un entero no negativo.",
            status_code=400,
        )
    features = data["features"]
    if not isinstance(features, dict) or set(features) != set(FEATURE_KEYS):
        raise ScmServiceError(
            "FEATURES_EXACT_REQUIRED",
            "features debe contener exactamente las cinco tareas conocidas.",
            status_code=400,
            details={"features": list(FEATURE_KEYS)},
        )
    if any(type(value) is not bool for value in features.values()):
        raise ScmServiceError(
            "FEATURE_BOOLEAN_REQUIRED",
            "Cada acceso debe ser booleano.",
            status_code=400,
        )
    unsupported = sorted(
        key for key in FEATURE_KEYS
        if key not in SUPPORTED_BY_STATION[station_id] and features[key]
    )
    if unsupported:
        raise ScmServiceError(
            "FEATURE_NOT_SUPPORTED",
            "La estación no soporta una o más tareas solicitadas.",
            status_code=400,
            details={"features": unsupported},
        )
    return revision, dict(features)


def update_station_access(session, *, station_id, actor_id, data):
    _ensure_station(station_id)
    expected_revision, features = _validate_payload(data, station_id=station_id)
    actor = load_actor(session, actor_id, capability="AUTORIZACION_SCM_ADMINISTRAR")
    current = _row(session, station_id)
    before = current.to_dict()
    now = datetime.now(timezone.utc)
    result = session.execute(
        update(ScmEstacionAcceso)
        .where(
            ScmEstacionAcceso.station_id == station_id,
            ScmEstacionAcceso.revision == expected_revision,
        )
        .values(
            revision=expected_revision + 1,
            features=features,
            updated_by_id=actor.id,
            updated_at=now,
        )
    )
    if result.rowcount != 1:
        session.rollback()
        raise ScmServiceError(
            "STALE_REVISION",
            "La configuración cambió; vuelve a cargar la estación antes de guardar.",
            status_code=409,
        )
    after = {
        "station_id": station_id,
        "revision": expected_revision + 1,
        "features": features,
        "supported": list(SUPPORTED_BY_STATION[station_id]),
    }
    session.add(ScmEvento(
        aggregate_type="ESTACION_ACCESO",
        aggregate_id=station_id,
        tipo="ESTACION_ACCESO_ACTUALIZADO",
        actor_id=actor.id,
        actor_snapshot=actor_snapshot(actor),
        before_json=before,
        after_json=after,
        occurred_at=now,
    ))
    session.commit()
    return after
