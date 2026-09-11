from flask import Blueprint, jsonify

from domain import SERVICE_TYPE_FIELDS

bp = Blueprint("meta", __name__, url_prefix="/api/meta")


@bp.get("/service-types")
def service_types():
    return jsonify(SERVICE_TYPE_FIELDS)
