from flask import Blueprint, jsonify, request

from app.extensions import db
from app.services.scm_auth import request_actor_id
from app.services.scm_service_support import ScmServiceError
from app.services.scm_station_access_service import (
    list_station_accesses,
    update_station_access,
)


station_access_bp = Blueprint("scm_station_access", __name__)


def _actor_id():
    try:
        return request_actor_id()
    except ValueError as error:
        raise ScmServiceError(
            "ACTOR_HEADER_REQUIRED",
            "X-Actor-Id debe identificar un trabajador valido.",
            status_code=400,
        ) from error


@station_access_bp.errorhandler(ScmServiceError)
def handle_station_access_error(error):
    db.session.rollback()
    return jsonify({"error": error.to_dict()}), error.status_code


@station_access_bp.get("/estaciones/accesos")
def station_accesses_list():
    return jsonify(list_station_accesses(db.session, actor_id=_actor_id()))


@station_access_bp.put("/estaciones/<station_id>/accesos")
def station_access_update(station_id):
    return jsonify(update_station_access(
        db.session,
        station_id=station_id,
        actor_id=_actor_id(),
        data=request.get_json(silent=True),
    ))
