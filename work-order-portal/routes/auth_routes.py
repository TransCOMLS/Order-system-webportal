from flask import Blueprint, g, jsonify, request

from auth import generate_token, require_auth, verify_password
from database import get_db

bp = Blueprint("auth", __name__, url_prefix="/api/auth")


@bp.post("/login")
def login():
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""

    if not email or not password:
        return jsonify({"error": "Email and password are required"}), 400

    db = get_db()
    user = db.execute("SELECT * FROM users WHERE lower(email) = ?", (email,)).fetchone()
    db.close()

    if not user or not verify_password(password, user["password_hash"], user["password_salt"]):
        return jsonify({"error": "Incorrect email or password"}), 401

    token = generate_token(user)
    return jsonify({
        "token": token,
        "user": {
            "id": user["id"],
            "name": user["name"],
            "email": user["email"],
            "role": user["role"],
            "org_id": user["org_id"],
        },
    })


@bp.get("/me")
@require_auth
def me():
    db = get_db()
    user = db.execute("SELECT id, name, email, role, org_id, skills FROM users WHERE id = ?",
                       (g.current_user["sub"],)).fetchone()
    org = None
    if user["org_id"]:
        org = db.execute("SELECT id, name, billing_type FROM organizations WHERE id = ?",
                          (user["org_id"],)).fetchone()
    db.close()
    return jsonify({
        "id": user["id"],
        "name": user["name"],
        "email": user["email"],
        "role": user["role"],
        "org": dict(org) if org else None,
    })
