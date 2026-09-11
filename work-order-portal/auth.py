import hashlib
import os
import secrets
from datetime import datetime, timedelta, timezone
from functools import wraps

import jwt
from flask import g, jsonify, request

# In production, set JWT_SECRET_KEY as a real environment variable/secret.
SECRET_KEY = os.environ.get("JWT_SECRET_KEY", "dev-secret-change-me")
TOKEN_TTL_HOURS = 12
PBKDF2_ITERATIONS = 200_000


def hash_password(password: str) -> tuple[str, str]:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), PBKDF2_ITERATIONS)
    return digest.hex(), salt


def verify_password(password: str, password_hash: str, salt: str) -> bool:
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), PBKDF2_ITERATIONS)
    return secrets.compare_digest(digest.hex(), password_hash)


def generate_token(user_row) -> str:
    payload = {
        "sub": user_row["id"],
        "name": user_row["name"],
        "role": user_row["role"],
        "org_id": user_row["org_id"],
        "exp": datetime.now(timezone.utc) + timedelta(hours=TOKEN_TTL_HOURS),
    }
    return jwt.encode(payload, SECRET_KEY, algorithm="HS256")


def decode_token(token: str) -> dict:
    return jwt.decode(token, SECRET_KEY, algorithms=["HS256"])


def require_auth(f):
    """Decorator: requires a valid Bearer token, sets g.current_user."""

    @wraps(f)
    def wrapper(*args, **kwargs):
        header = request.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            return jsonify({"error": "Missing or malformed Authorization header"}), 401
        token = header.removeprefix("Bearer ").strip()
        try:
            payload = decode_token(token)
        except jwt.ExpiredSignatureError:
            return jsonify({"error": "Token expired, please log in again"}), 401
        except jwt.InvalidTokenError:
            return jsonify({"error": "Invalid token"}), 401
        g.current_user = payload
        return f(*args, **kwargs)

    return wrapper


def require_role(*roles):
    """Decorator: requires g.current_user.role to be one of the given roles.
    Must be applied after (i.e. below) @require_auth."""

    def decorator(f):
        @wraps(f)
        def wrapper(*args, **kwargs):
            if g.current_user["role"] not in roles:
                return jsonify({"error": "You don't have permission to do that"}), 403
            return f(*args, **kwargs)

        return wrapper

    return decorator


STAFF_ROLES = ("staff", "admin")
