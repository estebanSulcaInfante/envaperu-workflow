"""Interfaz central autenticada para las estaciones de Mesa."""
import hashlib
import hmac
import os
from uuid import UUID

from flask import Blueprint, g, jsonify, request
from sqlalchemy import select

from app.extensions import db
from app.models.estacion_pesaje import EstacionPesaje
from app.models.trabajador import Trabajador
from app.services.scm_service_support import ScmServiceError


mesa_bp = Blueprint("mesa_central", __name__)


_STATION_PROFILES = {
    "MESA-ESTACION-1": {
        "actor_code": "ESTACION-1-INV",
        "station_identity": "ESTACION-1",
        "inventory_only": True,
    },
    "MESA-ESTACION-2": {
        "actor_code": "ESTACION-2",
        "station_identity": "ESTACION-2",
        "inventory_only": False,
    },
}
_INVENTORY_FLAG = "SCM_MESA_INVENTARIO_HABILITADO"
_RETURNS_FLAG = "SCM_MESA_RETORNOS_HABILITADOS"
_MOVEMENTS_FLAG = "SCM_MESA_MOVIMIENTOS_HABILITADOS"
_RETURNS_CLOSED_MESSAGE = (
    "Los retornos de Mesa están cerrados por configuración; "
    "verifica SCM_MESA_RETORNOS_HABILITADOS antes de reintentar."
)


def _returns_enabled():
    """Use the explicit return gate, falling back to the legacy gate once."""
    configured = os.environ.get(_RETURNS_FLAG)
    if configured is None:
        configured = os.environ.get(_MOVEMENTS_FLAG)
    return configured == "1"


def _invalid_credential():
    return jsonify(error="Credencial de estación de Mesa inválida."), 401


def _e1_inventory_route_allowed(path, method):
    """Keep E1 on the narrow inventory surface; E2 keeps its old surface."""
    if path == "/inventario/estado":
        return method == "GET"
    if method == "GET" and path.startswith("/inventario/etiqueta/"):
        return True
    if path == "/inventario/sesiones-repesaje":
        return method == "GET"
    if path == "/inventario/repesaje-candidato":
        return method == "POST"
    if method == "POST" and path == "/inventario/repesajes":
        return True
    if method == "GET" and path.startswith("/inventario/repesajes/") and path.endswith("/etiqueta"):
        return True
    return method == "POST" and path in {
        "/inventario/antiguas",
        "/inventario/pesajes",
        "/inventario/confirmaciones",
    }


@mesa_bp.before_request
def authenticate_device():
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        return _invalid_credential()
    stations = db.session.scalars(select(EstacionPesaje).where(
        EstacionPesaje.codigo.in_(_STATION_PROFILES),
    )).all()
    digest = hashlib.sha256(token.encode()).hexdigest()
    station = next((item for item in stations if hmac.compare_digest(item.token_hash, digest)), None)
    if station is None:
        return _invalid_credential()
    if station.estado_admin != "ACTIVA":
        return jsonify(error="Estación de Mesa deshabilitada."), 403
    profile = _STATION_PROFILES[station.codigo]
    actor = db.session.scalar(select(Trabajador).where(Trabajador.codigo == profile["actor_code"],
                                                        Trabajador.activo.is_(True)))
    if actor is None:
        return jsonify(error="Cuenta de Estación de Mesa deshabilitada."), 403
    g.mesa_actor_id = actor.id
    g.mesa_station_id = station.station_id
    g.mesa_station_code = station.codigo
    g.mesa_station_identity = profile["station_identity"]
    g.mesa_inventory_only = profile["inventory_only"]


@mesa_bp.errorhandler(ScmServiceError)
def handle_error(exc):
    db.session.rollback()
    return jsonify(error=exc.to_dict()), exc.status_code


@mesa_bp.route("/<path:operation>", methods=["GET", "POST", "DELETE"])
def mesa_operation(operation):
    from app.services import scm_mesa_inventory as inventory
    from app.services import scm_mesa_returns as returns

    path = "/" + operation
    if getattr(g, "mesa_inventory_only", False) and not _e1_inventory_route_allowed(path, request.method):
        return jsonify(error="La cuenta de esta estación solo puede operar Inventario de Mesa."), 403
    if request.method == "GET":
        if path == "/state":
            if "codigo" in request.args:
                payload = returns.vista_state(
                    db.session, g.mesa_actor_id, consultado=request.args.get("codigo"),
                )
            else:
                payload = returns.vista_state(db.session, g.mesa_actor_id)
            enabled = _returns_enabled()
            payload["retornos_habilitados"] = enabled
            payload["retornos_mensaje"] = None if enabled else _RETURNS_CLOSED_MESSAGE
            return jsonify(payload)
        if path == "/inventario/estado":
            vista = request.args.get("vista")
            if vista == "pendientes":
                return jsonify(inventory.vista_state_pendientes(db.session, g.mesa_actor_id))
            if vista is not None:
                raise ScmServiceError("INVALID_VIEW", "La vista solicitada no existe.", status_code=400)
            return jsonify(inventory.vista_state(db.session, g.mesa_actor_id))
        if path == "/inventario/sesiones-repesaje":
            return jsonify(inventory.vista_sesiones_repesaje(db.session, g.mesa_actor_id))
        parts = operation.split("/")
        if len(parts) == 4 and parts[0] == "inventario" and parts[1] == "repesajes" and parts[3] == "etiqueta":
            return jsonify(inventory.repesaje_etiqueta(db.session, g.mesa_actor_id, parts[2]))
        if len(parts) == 3 and parts[1] == "etiqueta" and parts[0] in ("inventario", "retornos"):
            service = inventory if parts[0] == "inventario" else returns
            return jsonify(service.label(db.session, g.mesa_actor_id, parts[2]))
        return jsonify(error="Consulta de estación desconocida."), 404
    # Candidate lookup is read-only and must remain available while the
    # productive movement gate is closed.
    if path == "/inventario/repesaje-candidato":
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify(error="Solicitud de estación inválida."), 422
        try:
            return jsonify(inventory.candidato_repesaje(
                db.session, g.mesa_actor_id, body,
                station_id=g.mesa_station_identity,
            ))
        except ScmServiceError:
            raise
    if (
        request.method == "POST"
        and path.startswith("/inventario/revision/sesiones/")
        and path.endswith("/aprobar")
    ):
        raise ScmServiceError(
            "STATION_APPROVAL_FORBIDDEN",
            "La cuenta de Estación 2 no puede aprobar revisiones de conteo.",
            status_code=403,
        )
    if path.startswith("/inventario/") and os.environ.get(_INVENTORY_FLAG) != "1":
        return jsonify(error="El Inventario de Mesa está en puesta en marcha. Los registros se habilitarán tras validar la captura y la impresora."), 409
    if path == "/inventario/faltantes" and os.environ.get(_MOVEMENTS_FLAG) != "1":
        return jsonify(error="Los ajustes directos de C66 están cerrados; usa la aprobación de sesión."), 409
    if path in ("/unions", "/receive") and not _returns_enabled():
        return jsonify(error=_RETURNS_CLOSED_MESSAGE), 409
    try:
        key = UUID(request.headers["Idempotency-Key"])
    except (KeyError, ValueError):
        return jsonify(error="Se requiere una clave de operación válida."), 422
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or set(body) & {"actor_id", "station_id", "ubicacion_codigo"}:
        return jsonify(error="Solicitud de estación inválida."), 422
    if path.startswith("/inventario/"):
        result = inventory.dispatch(
            db.session, g.mesa_actor_id, request.method, path[len("/inventario"):], body, key,
            station_id=g.mesa_station_identity,
        )
    elif request.method == "POST" and path in ("/unions", "/receive"):
        result = returns.dispatch(db.session, g.mesa_actor_id, g.mesa_station_id, path, body, key)
    else:
        return jsonify(error="Operación de estación desconocida."), 404
    payload, status = result if isinstance(result, tuple) else (result, 200)
    return jsonify(payload), status
