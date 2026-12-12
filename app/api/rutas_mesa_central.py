"""Interfaz central autenticada para las estaciones de Mesa."""
import hashlib
import hmac
import os
import re
from uuid import UUID

from flask import Blueprint, g, jsonify, request
from sqlalchemy import select

from app.extensions import db
from app.models.estacion_pesaje import EstacionPesaje
from app.models.trabajador import Trabajador
from app.services.scm_service_support import ScmServiceError
from app.services.scm_station_access_service import get_station_access


mesa_bp = Blueprint("mesa_central", __name__)


_STATION_PROFILES = {
    "MESA-ESTACION-1": {
        "actor_code": "ESTACION-1-INV",
        "station_identity": "ESTACION-1",
    },
    "MESA-ESTACION-2": {
        "actor_code": "ESTACION-2",
        "station_identity": "ESTACION-2",
    },
}
_INVENTORY_FLAG = "SCM_MESA_INVENTARIO_HABILITADO"
_RETURNS_FLAG = "SCM_MESA_RETORNOS_HABILITADOS"
_MOVEMENTS_FLAG = "SCM_MESA_MOVIMIENTOS_HABILITADOS"
_RETURNS_CLOSED_MESSAGE = (
    "Los retornos de Mesa están cerrados por configuración; "
    "verifica SCM_MESA_RETORNOS_HABILITADOS antes de reintentar."
)
_MAX_PAGE = 2_147_483_647
_ASCII_INTEGER = re.compile(r"^[0-9]+$")


def _inventory_state_query():
    """Parse the demand-loaded inventory contract without silent fallbacks."""
    args = request.args
    known = {"vista", "codigo", "sesion_id", "zona"}
    unknown = set(args) - known
    if unknown:
        raise ScmServiceError("INVALID_STATE_QUERY", "La consulta de estado contiene parámetros no reconocidos.", status_code=400)

    def one(name):
        values = args.getlist(name)
        if len(values) > 1:
            raise ScmServiceError("DUPLICATE_PARAMETER", f"El parámetro {name} no puede repetirse.", status_code=400)
        return values[0] if values else None

    view = one("vista")
    code = one("codigo")
    session_id = one("sesion_id")
    zone = one("zona")
    if view not in (None, "resumen", "articulos", "pendientes"):
        raise ScmServiceError("INVALID_VIEW", "La vista solicitada no existe.", status_code=400)
    if view is not None:
        if code is not None or session_id is not None or zone is not None:
            raise ScmServiceError("INVALID_STATE_QUERY", "vista no se puede mezclar con una identidad escaneada.", status_code=400)
        return view, None, None, None
    if code is None:
        if session_id is not None or zone is not None:
            raise ScmServiceError("INVALID_STATE_QUERY", "sesion_id y zona requieren codigo.", status_code=400)
        return None, None, None, None
    if (session_id is None) != (zone is None):
        raise ScmServiceError("INVALID_STATE_QUERY", "sesion_id y zona deben enviarse juntos.", status_code=400)
    return None, code, session_id, zone


def _state_query():
    """Validate state views without silently falling back to legacy reads."""
    args = request.args
    known = {"vista", "codigo", "page", "per_page"}
    unknown = set(args) - known
    if unknown:
        raise ScmServiceError("INVALID_STATE_QUERY", "La consulta de estado contiene parámetros no reconocidos.", status_code=400)

    def one(name):
        values = args.getlist(name)
        if len(values) > 1:
            raise ScmServiceError("DUPLICATE_PARAMETER", f"El parámetro {name} no puede repetirse.", status_code=400)
        return values[0] if values else None

    view = one("vista")
    code = one("codigo")
    raw_page = one("page")
    raw_per_page = one("per_page")
    if view not in (None, "uniones-pendientes", "historial"):
        raise ScmServiceError("INVALID_VIEW", "La vista solicitada no existe.", status_code=400)
    if view is None:
        if raw_page is not None or raw_per_page is not None:
            raise ScmServiceError("INVALID_STATE_QUERY", "page y per_page sólo aplican a historial.", status_code=400)
    elif view == "uniones-pendientes":
        if code is not None or raw_page is not None or raw_per_page is not None:
            raise ScmServiceError("INVALID_STATE_QUERY", "uniones-pendientes no admite código ni paginación.", status_code=400)
    elif code is not None:
        raise ScmServiceError("INVALID_STATE_QUERY", "historial no admite codigo; consulte el historial paginado.", status_code=400)

    def integer(name, raw, default, minimum, maximum=None):
        if raw is None:
            return default
        if not _ASCII_INTEGER.fullmatch(raw):
            raise ScmServiceError("INVALID_PAGINATION", f"{name} debe ser entero.", status_code=400)
        try:
            value = int(raw)
        except (TypeError, ValueError, OverflowError):
            raise ScmServiceError("INVALID_PAGINATION", f"{name} debe ser entero.", status_code=400)
        if value < minimum or (maximum is not None and value > maximum):
            bound = f" entre {minimum} y {maximum}" if maximum is not None else f" >= {minimum}"
            raise ScmServiceError("INVALID_PAGINATION", f"{name} debe ser{bound}.", status_code=400)
        return value

    return view, code, integer("page", raw_page, 1, 1, _MAX_PAGE), integer("per_page", raw_per_page, 20, 1, 50)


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


@mesa_bp.errorhandler(ScmServiceError)
def handle_error(exc):
    db.session.rollback()
    return jsonify(error=exc.to_dict()), exc.status_code


@mesa_bp.route("/<path:operation>", methods=["GET", "POST", "DELETE"])
def mesa_operation(operation):
    from app.services import scm_mesa_inventory as inventory
    from app.services import scm_mesa_returns as returns

    path = "/" + operation
    if request.method == "GET" and path == "/accesos":
        return jsonify(get_station_access(
            db.session,
            station_id=g.mesa_station_identity.replace("ESTACION-", "E"),
        ))
    if g.mesa_station_identity == "ESTACION-1" and not _e1_inventory_route_allowed(path, request.method):
        return_read = request.method == "GET" and (
            path == "/state" or re.fullmatch(r"/retornos/etiqueta/[^/]+", path)
        )
        return_write = request.method == "POST" and path in ("/receive", "/unions")
        if not (return_read or return_write):
            return jsonify(error="Operación fuera del perfil de Estación 1."), 403
        returns.require_return_actor(db.session, g.mesa_actor_id)
    if request.method == "GET":
        if path == "/state":
            vista, codigo, page, per_page = _state_query()
            payload = returns.vista_state(
                db.session, g.mesa_actor_id, consultado=codigo,
                vista=vista, page=page, per_page=per_page,
            )
            enabled = _returns_enabled()
            payload["retornos_habilitados"] = enabled
            payload["retornos_mensaje"] = None if enabled else _RETURNS_CLOSED_MESSAGE
            return jsonify(payload)
        if path == "/inventario/estado":
            vista, codigo, sesion_id, zona = _inventory_state_query()
            if vista == "resumen":
                return jsonify(inventory.vista_state_resumen(db.session, g.mesa_actor_id))
            if vista == "articulos":
                return jsonify(inventory.vista_state_articulos(db.session, g.mesa_actor_id))
            if vista == "pendientes":
                return jsonify(inventory.vista_state_pendientes(db.session, g.mesa_actor_id))
            if codigo is not None:
                return jsonify(inventory.vista_state_identidad(
                    db.session, g.mesa_actor_id, codigo,
                    sesion_id=sesion_id, zona=zona,
                    station_id=g.mesa_station_identity,
                ))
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
