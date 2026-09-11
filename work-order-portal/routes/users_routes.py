import json

from flask import Blueprint, g, jsonify

from auth import STAFF_ROLES, require_auth, require_role
from database import get_db

bp = Blueprint("users", __name__, url_prefix="/api/users")


@bp.get("")
@require_auth
@require_role(*STAFF_ROLES)
def list_staff():
    db = get_db()
    rows = db.execute("SELECT id, name, email, role, skills FROM users WHERE role IN ('staff','admin') ORDER BY name").fetchall()
    db.close()
    result = []
    for r in rows:
        d = dict(r)
        d["skills"] = json.loads(d["skills"]) if d["skills"] else []
        result.append(d)
    return jsonify(result)
