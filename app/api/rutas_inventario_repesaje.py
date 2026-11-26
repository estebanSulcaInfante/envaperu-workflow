"""Station-2 reweigh endpoints.

Candidate resolution is deliberately read-only.  Observation writes are
accepted only through the authenticated Estación 2 bridge; the existing
named-count review endpoint remains the sole approval boundary.
"""

from flask import Blueprint, g, jsonify, request

from app.extensions import db
from app.services import scm_mesa_inventory as inventory
from app.services.scm_service_support import ScmServiceError, load_actor, load_actor_any


repesaje_bp = Blueprint("inventario_repesaje", __name__)


@repesaje_bp.before_request
def authorize():
    if request.method == "OPTIONS":
        return None
    actor_id = getattr(g, "scm_actor_id", None)
    if actor_id is None:
        raise ScmServiceError("AUTH_REQUIRED", "Inicia sesión en SCM.", status_code=401)
    # No route under this bridge can approve a count.  Approval is exposed by
    # /inventario-c66/revision and requires INVENTARIO_AJUSTAR plus a distinct
    # reviewer, while station accounts only receive count/read capabilities.
    if request.method == "GET":
        load_actor_any(db.session, actor_id, capabilities=("INVENTARIO_VER", "INVENTARIO_CONTEO_C66"))
    else:
        # POST candidate/repesajes is the station capture capability.  It is
        # intentionally not INVENTARIO_AJUSTAR, so this bridge can never
        # approve a count or write central stock.
        load_actor(db.session, actor_id, capability="INVENTARIO_CONTEO_C66")


@repesaje_bp.errorhandler(ScmServiceError)
def service_error(exc):
    db.session.rollback()
    return jsonify(error=exc.to_dict()), exc.status_code


def _body(fields):
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or set(body) - fields:
        raise ScmServiceError("INVALID_BODY", "Revisa los datos del repesaje.", status_code=400)
    return body


@repesaje_bp.get("/sesiones-repesaje")
def sessions():
    return jsonify(inventory.vista_sesiones_repesaje(db.session, g.scm_actor_id))


@repesaje_bp.post("/repesaje-candidato")
def candidate():
    body = _body({"codigo", "sesion_id", "zona"})
    return jsonify(inventory.candidato_repesaje(db.session, g.scm_actor_id, body))


@repesaje_bp.get("/repesajes/<uuid:repesaje_id>/etiqueta")
def label(repesaje_id):
    return jsonify(inventory.repesaje_etiqueta(db.session, g.scm_actor_id, repesaje_id))
