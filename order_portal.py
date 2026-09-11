"""
Order Portal — single-file edition
===================================
Everything from the multi-file starter (schema, backend, frontend) folded
into one script, for whenever one file is easier to read, share, or drop
into a repo than a whole project tree.

Setup:
    pip install flask pyjwt
Run:
    python3 order_portal.py            # creates+seeds portal.db next to this
                                        # file on first run, then serves on
                                        # http://localhost:5000
    python3 order_portal.py --reset    # wipes and reseeds the demo data

Demo accounts (password shown) — see seed_demo_data() below for the full list:
    admin@portal.local / admin123          (admin)
    ploy@portal.local / staff123           (staff, translation)
    somchai@example.com / password123      (individual customer)
    alex@globex.example / password123      (business admin, Globex)
"""

import hashlib
import json
import secrets
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path

import jwt
from flask import Flask, Response, g, jsonify, request

# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

BASE_DIR = Path(__file__).parent
DB_PATH = BASE_DIR / "portal.db"
JWT_SECRET_KEY = "dev-secret-change-me"  # override via env var in real deployments
TOKEN_TTL_HOURS = 12
PBKDF2_ITERATIONS = 200_000
STAFF_ROLES = ("staff", "admin")


# --------------------------------------------------------------------------
# Database schema
# --------------------------------------------------------------------------

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE organizations (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    name                 TEXT NOT NULL,
    billing_type         TEXT NOT NULL DEFAULT 'prepaid' CHECK (billing_type IN ('prepaid','invoice')),
    billing_terms_days   INTEGER NOT NULL DEFAULT 30,
    primary_contact_email TEXT,
    created_at           TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE users (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    name           TEXT NOT NULL,
    email          TEXT NOT NULL UNIQUE,
    password_hash  TEXT NOT NULL,
    password_salt  TEXT NOT NULL,
    role           TEXT NOT NULL CHECK (role IN ('individual','business_admin','business_user','staff','admin')),
    org_id         INTEGER REFERENCES organizations(id),
    skills         TEXT,
    created_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE invoices (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id        INTEGER NOT NULL REFERENCES organizations(id),
    period_start  TEXT NOT NULL,
    period_end    TEXT NOT NULL,
    total_amount  REAL NOT NULL DEFAULT 0,
    status        TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','sent','paid','overdue')),
    due_date      TEXT,
    created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE orders (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id        INTEGER NOT NULL REFERENCES users(id),
    org_id             INTEGER REFERENCES organizations(id),
    service_type       TEXT NOT NULL CHECK (service_type IN ('translation','hotel','venue','transport','scheduling')),
    status             TEXT NOT NULL DEFAULT 'requested'
                       CHECK (status IN ('requested','quoted','confirmed','in_progress','completed','closed','cancelled','on_hold')),
    assigned_staff_id  INTEGER REFERENCES users(id),
    total_amount       REAL NOT NULL DEFAULT 0,
    currency           TEXT NOT NULL DEFAULT 'THB',
    payment_status     TEXT NOT NULL DEFAULT 'unpaid' CHECK (payment_status IN ('unpaid','partially_paid','paid','refunded')),
    po_number          TEXT,
    invoice_id         INTEGER REFERENCES invoices(id),
    created_at         TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at         TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE order_details (
    order_id    INTEGER PRIMARY KEY REFERENCES orders(id),
    attributes  TEXT NOT NULL
);

CREATE TABLE status_history (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id    INTEGER NOT NULL REFERENCES orders(id),
    status      TEXT NOT NULL,
    changed_by  INTEGER REFERENCES users(id),
    note        TEXT,
    changed_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE payments (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id    INTEGER NOT NULL REFERENCES orders(id),
    amount      REAL NOT NULL,
    currency    TEXT NOT NULL DEFAULT 'THB',
    method      TEXT NOT NULL DEFAULT 'card',
    status      TEXT NOT NULL DEFAULT 'succeeded' CHECK (status IN ('succeeded','failed','refunded')),
    paid_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX idx_orders_customer ON orders(customer_id);
CREATE INDEX idx_orders_org ON orders(org_id);
CREATE INDEX idx_orders_status ON orders(status);
CREATE INDEX idx_orders_assigned ON orders(assigned_staff_id);
CREATE INDEX idx_status_history_order ON status_history(order_id);
CREATE INDEX idx_payments_order ON payments(order_id);
"""


# --------------------------------------------------------------------------
# Domain logic — polymorphic service-type fields + order status state machine
# --------------------------------------------------------------------------

SERVICE_TYPE_FIELDS = {
    "translation": ["source_language", "target_language", "word_count", "deadline"],
    "hotel": ["check_in", "check_out", "room_type", "guests"],
    "venue": ["event_date", "capacity", "catering"],
    "transport": ["pickup", "dropoff", "datetime", "vehicle_type"],
    "scheduling": ["appointment_time", "duration_minutes", "location"],
}

ALLOWED_TRANSITIONS = {
    "requested": {"quoted", "confirmed", "cancelled"},
    "quoted": {"confirmed", "cancelled"},
    "confirmed": {"in_progress", "on_hold", "cancelled"},
    "in_progress": {"completed", "on_hold", "cancelled"},
    "on_hold": {"in_progress", "cancelled"},
    "completed": {"closed"},
    "closed": set(),
    "cancelled": set(),
}


def validate_attributes(service_type, attributes):
    required = SERVICE_TYPE_FIELDS.get(service_type, [])
    return [f for f in required if f not in attributes or attributes[f] in ("", None)]


def can_transition(current_status, new_status):
    return new_status in ALLOWED_TRANSITIONS.get(current_status, set())


def compute_payment_status(total_amount, payments):
    paid_sum = sum(p["amount"] for p in payments if p["status"] == "succeeded")
    if paid_sum <= 0:
        return "unpaid"
    if paid_sum < total_amount:
        return "partially_paid"
    if total_amount > 0 and paid_sum >= total_amount:
        return "paid" if paid_sum >= 0 else "refunded"
    return "paid"


# --------------------------------------------------------------------------
# Auth — PBKDF2 password hashing + JWT, standard library only
# --------------------------------------------------------------------------

def hash_password(password):
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), PBKDF2_ITERATIONS)
    return digest.hex(), salt


def verify_password(password, password_hash, salt):
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), PBKDF2_ITERATIONS)
    return secrets.compare_digest(digest.hex(), password_hash)


def generate_token(user_row):
    payload = {
        "sub": user_row["id"],
        "name": user_row["name"],
        "role": user_row["role"],
        "org_id": user_row["org_id"],
        "exp": datetime.now(timezone.utc) + timedelta(hours=TOKEN_TTL_HOURS),
    }
    return jwt.encode(payload, JWT_SECRET_KEY, algorithm="HS256")


def decode_token(token):
    return jwt.decode(token, JWT_SECRET_KEY, algorithms=["HS256"])


def require_auth(f):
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
    def decorator(f):
        @wraps(f)
        def wrapper(*args, **kwargs):
            if g.current_user["role"] not in roles:
                return jsonify({"error": "You don't have permission to do that"}), 403
            return f(*args, **kwargs)

        return wrapper

    return decorator


# --------------------------------------------------------------------------
# Database helpers + demo seed data
# --------------------------------------------------------------------------

def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def seed_demo_data(conn):
    def add_user(name, email, password, role, org_id=None, skills=None):
        pw_hash, salt = hash_password(password)
        cur = conn.execute(
            "INSERT INTO users (name, email, password_hash, password_salt, role, org_id, skills) VALUES (?,?,?,?,?,?,?)",
            (name, email, pw_hash, salt, role, org_id, json.dumps(skills) if skills else None),
        )
        return cur.lastrowid

    def add_order(customer_id, org_id, service_type, attributes, status, assigned_staff_id=None,
                  total_amount=0, payment_status="unpaid"):
        cur = conn.execute(
            """INSERT INTO orders (customer_id, org_id, service_type, status, assigned_staff_id, total_amount, payment_status)
               VALUES (?,?,?,?,?,?,?)""",
            (customer_id, org_id, service_type, status, assigned_staff_id, total_amount, payment_status),
        )
        order_id = cur.lastrowid
        conn.execute("INSERT INTO order_details (order_id, attributes) VALUES (?, ?)", (order_id, json.dumps(attributes)))
        conn.execute("INSERT INTO status_history (order_id, status, changed_by, note) VALUES (?, 'requested', ?, 'Order submitted')",
                     (order_id, customer_id))
        if status != "requested":
            conn.execute("INSERT INTO status_history (order_id, status, changed_by, note) VALUES (?, ?, ?, 'Seed data')",
                         (order_id, status, assigned_staff_id or customer_id))
        return order_id

    globex_id = conn.execute(
        "INSERT INTO organizations (name, billing_type, billing_terms_days, primary_contact_email) VALUES (?,?,?,?)",
        ("Globex Trading Co.", "invoice", 30, "accounts@globex.example"),
    ).lastrowid

    admin_id = add_user("Nan (Admin)", "admin@portal.local", "admin123", "admin")
    staff1_id = add_user("Ploy", "ploy@portal.local", "staff123", "staff",
                          skills=["en-th translation", "th-en translation"])
    staff2_id = add_user("Beam", "beam@portal.local", "staff123", "staff",
                          skills=["has vehicle", "venue coordination"])
    individual_id = add_user("Somchai Customer", "somchai@example.com", "password123", "individual")
    biz_admin_id = add_user("Alex (Globex Admin)", "alex@globex.example", "password123", "business_admin", org_id=globex_id)
    biz_user_id = add_user("Jordan (Globex Staff)", "jordan@globex.example", "password123", "business_user", org_id=globex_id)

    add_order(individual_id, None, "translation",
              {"source_language": "English", "target_language": "Thai", "word_count": "2500", "deadline": "2026-09-20"},
              status="requested")
    add_order(individual_id, None, "translation",
              {"source_language": "Thai", "target_language": "English", "word_count": "800", "deadline": "2026-09-15"},
              status="in_progress", assigned_staff_id=staff1_id, total_amount=1600, payment_status="paid")
    add_order(biz_user_id, globex_id, "hotel",
              {"check_in": "2026-10-01", "check_out": "2026-10-04", "room_type": "Deluxe twin", "guests": "2"},
              status="confirmed", assigned_staff_id=staff2_id, total_amount=15000)
    add_order(biz_admin_id, globex_id, "venue",
              {"event_date": "2026-11-05", "capacity": "120", "catering": "Buffet lunch"},
              status="completed", assigned_staff_id=staff2_id, total_amount=85000)
    add_order(individual_id, None, "transport",
              {"pickup": "Suvarnabhumi Airport", "dropoff": "Sukhumvit Soi 11", "datetime": "2026-09-14 18:30", "vehicle_type": "Sedan"},
              status="requested")
    add_order(biz_user_id, globex_id, "scheduling",
              {"appointment_time": "2026-09-18 10:00", "duration_minutes": "60", "location": "Client HQ, BKK"},
              status="quoted", assigned_staff_id=staff1_id, total_amount=0)

    paid_order_id = conn.execute("SELECT id FROM orders WHERE status='in_progress'").fetchone()["id"]
    conn.execute("INSERT INTO payments (order_id, amount, method, status) VALUES (?, 1600, 'card', 'succeeded')", (paid_order_id,))

    print("Seeded demo data. Accounts (password shown):")
    print("  admin@portal.local / admin123        (admin)")
    print("  ploy@portal.local / staff123          (staff, translation)")
    print("  beam@portal.local / staff123          (staff, travel/venue)")
    print("  somchai@example.com / password123     (individual customer)")
    print("  alex@globex.example / password123     (business admin, Globex)")
    print("  jordan@globex.example / password123   (business user, Globex)")


def init_db(reset=False):
    if reset and DB_PATH.exists():
        DB_PATH.unlink()
    if DB_PATH.exists():
        return
    conn = get_db()
    conn.executescript(SCHEMA_SQL)
    conn.commit()
    seed_demo_data(conn)
    conn.commit()
    conn.close()


# --------------------------------------------------------------------------
# Order serialization + access-control helpers
# --------------------------------------------------------------------------

def row_to_order(db, row):
    detail = db.execute("SELECT attributes FROM order_details WHERE order_id = ?", (row["id"],)).fetchone()
    customer = db.execute("SELECT id, name, email FROM users WHERE id = ?", (row["customer_id"],)).fetchone()
    staff = None
    if row["assigned_staff_id"]:
        staff = db.execute("SELECT id, name FROM users WHERE id = ?", (row["assigned_staff_id"],)).fetchone()
    org = None
    if row["org_id"]:
        org = db.execute("SELECT id, name, billing_type FROM organizations WHERE id = ?", (row["org_id"],)).fetchone()
    return {
        "id": row["id"], "service_type": row["service_type"], "status": row["status"],
        "total_amount": row["total_amount"], "currency": row["currency"],
        "payment_status": row["payment_status"], "po_number": row["po_number"],
        "invoice_id": row["invoice_id"], "created_at": row["created_at"], "updated_at": row["updated_at"],
        "attributes": json.loads(detail["attributes"]) if detail else {},
        "customer": dict(customer) if customer else None,
        "assigned_staff": dict(staff) if staff else None,
        "organization": dict(org) if org else None,
    }


def can_view_order(user, order_row):
    if user["role"] in STAFF_ROLES:
        return True
    if order_row["customer_id"] == user["sub"]:
        return True
    if user["role"] == "business_admin" and user["org_id"] and order_row["org_id"] == user["org_id"]:
        return True
    return False


def can_view_org(user, org_id):
    return user["role"] in STAFF_ROLES or user["org_id"] == org_id


# --------------------------------------------------------------------------
# Flask app + API routes
# --------------------------------------------------------------------------

app = Flask(__name__)


@app.post("/api/auth/login")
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
    return jsonify({"token": token, "user": {"id": user["id"], "name": user["name"], "email": user["email"],
                    "role": user["role"], "org_id": user["org_id"]}})


@app.get("/api/auth/me")
@require_auth
def me():
    db = get_db()
    user = db.execute("SELECT id, name, email, role, org_id FROM users WHERE id = ?", (g.current_user["sub"],)).fetchone()
    org = None
    if user["org_id"]:
        org = db.execute("SELECT id, name, billing_type FROM organizations WHERE id = ?", (user["org_id"],)).fetchone()
    db.close()
    return jsonify({"id": user["id"], "name": user["name"], "email": user["email"],
                    "role": user["role"], "org": dict(org) if org else None})


@app.get("/api/orders")
@require_auth
def list_orders():
    db = get_db()
    user = g.current_user
    clauses, params = [], []

    if user["role"] in STAFF_ROLES:
        assigned_to = request.args.get("assigned_to")
        if assigned_to == "me":
            clauses.append("assigned_staff_id = ?"); params.append(user["sub"])
        elif assigned_to == "unassigned":
            clauses.append("assigned_staff_id IS NULL")
        elif assigned_to and assigned_to.isdigit():
            clauses.append("assigned_staff_id = ?"); params.append(int(assigned_to))
    elif user["role"] == "business_admin" and user["org_id"]:
        clauses.append("org_id = ?"); params.append(user["org_id"])
    else:
        clauses.append("customer_id = ?"); params.append(user["sub"])

    status = request.args.get("status")
    if status:
        clauses.append("status = ?"); params.append(status)
    service_type = request.args.get("service_type")
    if service_type:
        clauses.append("service_type = ?"); params.append(service_type)

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = db.execute(f"SELECT * FROM orders {where} ORDER BY created_at DESC", params).fetchall()
    result = [row_to_order(db, r) for r in rows]
    db.close()
    return jsonify(result)


@app.post("/api/orders")
@require_auth
def create_order():
    user = g.current_user
    data = request.get_json(silent=True) or {}
    service_type = data.get("service_type")
    attributes = data.get("attributes") or {}

    if service_type not in SERVICE_TYPE_FIELDS:
        return jsonify({"error": "Unknown service_type"}), 400
    missing = validate_attributes(service_type, attributes)
    if missing:
        return jsonify({"error": f"Missing required fields for {service_type}: {', '.join(missing)}"}), 400

    org_id = user["org_id"] if user["role"] in ("business_user", "business_admin") else None

    db = get_db()
    cur = db.execute(
        """INSERT INTO orders (customer_id, org_id, service_type, status, total_amount, currency, payment_status)
           VALUES (?, ?, ?, 'requested', 0, 'THB', 'unpaid')""",
        (user["sub"], org_id, service_type),
    )
    order_id = cur.lastrowid
    db.execute("INSERT INTO order_details (order_id, attributes) VALUES (?, ?)", (order_id, json.dumps(attributes)))
    db.execute("INSERT INTO status_history (order_id, status, changed_by, note) VALUES (?, 'requested', ?, 'Order submitted')",
               (order_id, user["sub"]))
    db.commit()
    result = row_to_order(db, db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone())
    db.close()
    return jsonify(result), 201


@app.get("/api/orders/<int:order_id>")
@require_auth
def get_order(order_id):
    db = get_db()
    row = db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if not row:
        db.close(); return jsonify({"error": "Order not found"}), 404
    if not can_view_order(g.current_user, row):
        db.close(); return jsonify({"error": "You don't have permission to view this order"}), 403
    result = row_to_order(db, row)
    db.close()
    return jsonify(result)


@app.patch("/api/orders/<int:order_id>")
@require_auth
@require_role(*STAFF_ROLES)
def update_order(order_id):
    data = request.get_json(silent=True) or {}
    db = get_db()
    row = db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if not row:
        db.close(); return jsonify({"error": "Order not found"}), 404

    total_amount = data.get("total_amount", row["total_amount"])
    po_number = data.get("po_number", row["po_number"])
    assigned_staff_id = data.get("assigned_staff_id", row["assigned_staff_id"])

    db.execute(
        "UPDATE orders SET total_amount = ?, po_number = ?, assigned_staff_id = ?, updated_at = datetime('now') WHERE id = ?",
        (total_amount, po_number, assigned_staff_id, order_id),
    )
    if assigned_staff_id != row["assigned_staff_id"]:
        staff = db.execute("SELECT name FROM users WHERE id = ?", (assigned_staff_id,)).fetchone() if assigned_staff_id else None
        note = f"Reassigned to {staff['name']}" if staff else "Unassigned"
        db.execute("INSERT INTO status_history (order_id, status, changed_by, note) VALUES (?, ?, ?, ?)",
                   (order_id, row["status"], g.current_user["sub"], note))
    db.commit()
    result = row_to_order(db, db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone())
    db.close()
    return jsonify(result)


@app.post("/api/orders/<int:order_id>/claim")
@require_auth
@require_role(*STAFF_ROLES)
def claim_order(order_id):
    db = get_db()
    row = db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if not row:
        db.close(); return jsonify({"error": "Order not found"}), 404
    db.execute("UPDATE orders SET assigned_staff_id = ?, updated_at = datetime('now') WHERE id = ?",
               (g.current_user["sub"], order_id))
    db.execute("INSERT INTO status_history (order_id, status, changed_by, note) VALUES (?, ?, ?, ?)",
               (order_id, row["status"], g.current_user["sub"], f"Claimed by {g.current_user['name']}"))
    db.commit()
    result = row_to_order(db, db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone())
    db.close()
    return jsonify(result)


@app.post("/api/orders/<int:order_id>/status")
@require_auth
@require_role(*STAFF_ROLES)
def change_status(order_id):
    data = request.get_json(silent=True) or {}
    new_status = data.get("status")
    note = data.get("note", "")
    db = get_db()
    row = db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if not row:
        db.close(); return jsonify({"error": "Order not found"}), 404
    if not can_transition(row["status"], new_status):
        db.close(); return jsonify({"error": f"Can't move from '{row['status']}' to '{new_status}'"}), 400
    db.execute("UPDATE orders SET status = ?, updated_at = datetime('now') WHERE id = ?", (new_status, order_id))
    db.execute("INSERT INTO status_history (order_id, status, changed_by, note) VALUES (?, ?, ?, ?)",
               (order_id, new_status, g.current_user["sub"], note))
    db.commit()
    result = row_to_order(db, db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone())
    db.close()
    return jsonify(result)


@app.get("/api/orders/<int:order_id>/history")
@require_auth
def get_history(order_id):
    db = get_db()
    row = db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if not row:
        db.close(); return jsonify({"error": "Order not found"}), 404
    if not can_view_order(g.current_user, row):
        db.close(); return jsonify({"error": "You don't have permission to view this order"}), 403
    rows = db.execute(
        """SELECT h.*, u.name AS changed_by_name FROM status_history h
           LEFT JOIN users u ON u.id = h.changed_by WHERE h.order_id = ? ORDER BY h.changed_at ASC""",
        (order_id,),
    ).fetchall()
    db.close()
    return jsonify([dict(r) for r in rows])


@app.get("/api/orders/<int:order_id>/payments")
@require_auth
def list_payments(order_id):
    db = get_db()
    row = db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if not row:
        db.close(); return jsonify({"error": "Order not found"}), 404
    if not can_view_order(g.current_user, row):
        db.close(); return jsonify({"error": "You don't have permission to view this order"}), 403
    rows = db.execute("SELECT * FROM payments WHERE order_id = ? ORDER BY paid_at ASC", (order_id,)).fetchall()
    db.close()
    return jsonify([dict(r) for r in rows])


@app.post("/api/orders/<int:order_id>/payments")
@require_auth
@require_role(*STAFF_ROLES)
def record_payment(order_id):
    data = request.get_json(silent=True) or {}
    amount = data.get("amount")
    method = data.get("method", "card")
    if amount is None:
        return jsonify({"error": "amount is required"}), 400
    db = get_db()
    row = db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if not row:
        db.close(); return jsonify({"error": "Order not found"}), 404
    db.execute("INSERT INTO payments (order_id, amount, currency, method, status) VALUES (?, ?, ?, ?, 'succeeded')",
               (order_id, amount, row["currency"], method))
    payments = db.execute("SELECT amount, status FROM payments WHERE order_id = ?", (order_id,)).fetchall()
    new_payment_status = compute_payment_status(row["total_amount"], [dict(p) for p in payments])
    db.execute("UPDATE orders SET payment_status = ?, updated_at = datetime('now') WHERE id = ?", (new_payment_status, order_id))
    db.commit()
    result = row_to_order(db, db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone())
    db.close()
    return jsonify(result), 201


@app.get("/api/users")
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


@app.get("/api/organizations")
@require_auth
@require_role(*STAFF_ROLES)
def list_organizations():
    db = get_db()
    rows = db.execute("SELECT * FROM organizations ORDER BY name").fetchall()
    db.close()
    return jsonify([dict(r) for r in rows])


@app.get("/api/organizations/<int:org_id>")
@require_auth
def get_organization(org_id):
    if not can_view_org(g.current_user, org_id):
        return jsonify({"error": "You don't have permission to view this organization"}), 403
    db = get_db()
    row = db.execute("SELECT * FROM organizations WHERE id = ?", (org_id,)).fetchone()
    db.close()
    if not row:
        return jsonify({"error": "Organization not found"}), 404
    return jsonify(dict(row))


@app.get("/api/organizations/<int:org_id>/invoices")
@require_auth
def list_invoices(org_id):
    if not can_view_org(g.current_user, org_id):
        return jsonify({"error": "You don't have permission to view this organization"}), 403
    db = get_db()
    invoices = db.execute("SELECT * FROM invoices WHERE org_id = ? ORDER BY period_start DESC", (org_id,)).fetchall()
    result = []
    for inv in invoices:
        line_items = db.execute("SELECT id, service_type, total_amount, created_at FROM orders WHERE invoice_id = ?", (inv["id"],)).fetchall()
        d = dict(inv)
        d["orders"] = [dict(li) for li in line_items]
        result.append(d)
    db.close()
    return jsonify(result)


@app.post("/api/organizations/<int:org_id>/invoices/generate")
@require_auth
@require_role(*STAFF_ROLES)
def generate_invoice(org_id):
    data = request.get_json(silent=True) or {}
    period_start = data.get("period_start")
    period_end = data.get("period_end")
    if not period_start or not period_end:
        return jsonify({"error": "period_start and period_end are required (YYYY-MM-DD)"}), 400

    db = get_db()
    org = db.execute("SELECT * FROM organizations WHERE id = ?", (org_id,)).fetchone()
    if not org:
        db.close(); return jsonify({"error": "Organization not found"}), 404
    if org["billing_type"] != "invoice":
        db.close(); return jsonify({"error": "This organization is not set up for invoice billing"}), 400

    orders = db.execute(
        """SELECT * FROM orders WHERE org_id = ? AND invoice_id IS NULL AND status IN ('completed','closed')
           AND date(created_at) BETWEEN date(?) AND date(?)""",
        (org_id, period_start, period_end),
    ).fetchall()
    if not orders:
        db.close(); return jsonify({"error": "No unbilled completed orders found in that period"}), 400

    total = sum(o["total_amount"] for o in orders)
    due_date = data.get("due_date")
    cur = db.execute(
        "INSERT INTO invoices (org_id, period_start, period_end, total_amount, status, due_date) VALUES (?, ?, ?, ?, 'sent', ?)",
        (org_id, period_start, period_end, total, due_date),
    )
    invoice_id = cur.lastrowid
    for o in orders:
        db.execute("UPDATE orders SET invoice_id = ? WHERE id = ?", (invoice_id, o["id"]))
    db.commit()
    invoice = db.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    db.close()
    result = dict(invoice)
    result["orders"] = [{"id": o["id"], "service_type": o["service_type"], "total_amount": o["total_amount"]} for o in orders]
    return jsonify(result), 201


@app.get("/api/meta/service-types")
def service_types():
    return jsonify(SERVICE_TYPE_FIELDS)


# --------------------------------------------------------------------------
# Frontend — inlined CSS/JS/HTML, served as plain strings (no build step,
# no static folder; everything lives in this one file)
# --------------------------------------------------------------------------

STYLE_CSS = '''
:root {
  --bg: #FAFAF8; --surface: #FFFFFF; --ink: #1C2321; --muted: #6B7280; --border: #E3E1D9;
  --accent: #2F5D50; --accent-ink: #FFFFFF;
  --st-requested-bg: #EEF0EF;   --st-requested-ink: #52605C;
  --st-quoted-bg: #FDF3E3;      --st-quoted-ink: #92620F;
  --st-confirmed-bg: #E7F0FD;   --st-confirmed-ink: #1D4E8F;
  --st-in_progress-bg: #EFEBFB; --st-in_progress-ink: #5B3FA6;
  --st-completed-bg: #E6F4EC;   --st-completed-ink: #216B45;
  --st-closed-bg: #E9E9E6;      --st-closed-ink: #4B4B47;
  --st-cancelled-bg: #FBEAEA;   --st-cancelled-ink: #9B2C2C;
  --st-on_hold-bg: #FDECDD;     --st-on_hold-ink: #A0511C;
  --pay-unpaid-bg: #FBEAEA;         --pay-unpaid-ink: #9B2C2C;
  --pay-partially_paid-bg: #FDF3E3; --pay-partially_paid-ink: #92620F;
  --pay-paid-bg: #E6F4EC;           --pay-paid-ink: #216B45;
  --pay-refunded-bg: #E9E9E6;       --pay-refunded-ink: #4B4B47;
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--ink); font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif; font-size: 15px; line-height: 1.5; }
a { color: var(--accent); text-decoration: none; }
a:hover { text-decoration: underline; }
h1, h2, h3 { line-height: 1.2; margin: 0 0 0.4em; font-weight: 600; }
h1 { font-size: 22px; } h2 { font-size: 18px; } h3 { font-size: 15px; color: var(--muted); font-weight: 600; }
.topbar { display: flex; align-items: center; justify-content: space-between; padding: 14px 28px; border-bottom: 1px solid var(--border); background: var(--surface); }
.topbar .brand { font-weight: 600; font-size: 16px; }
.topbar .nav { display: flex; align-items: center; gap: 20px; font-size: 14px; }
.topbar .nav .who { color: var(--muted); }
.page { max-width: 980px; margin: 0 auto; padding: 32px 28px 80px; }
.page-head { display: flex; align-items: baseline; justify-content: space-between; margin-bottom: 20px; gap: 12px; flex-wrap: wrap; }
button, .btn { font: inherit; cursor: pointer; border: 1px solid var(--border); background: var(--surface); color: var(--ink); border-radius: 8px; padding: 8px 14px; }
button:hover, .btn:hover { border-color: #C9C6BA; }
button.primary { background: var(--accent); color: var(--accent-ink); border-color: var(--accent); }
button.primary:hover { opacity: 0.92; }
button.small { padding: 5px 10px; font-size: 13px; }
button:disabled { opacity: 0.5; cursor: not-allowed; }
label { display: block; font-size: 13px; color: var(--muted); margin: 12px 0 4px; }
input, select, textarea { width: 100%; font: inherit; padding: 8px 10px; border: 1px solid var(--border); border-radius: 6px; background: var(--surface); color: var(--ink); }
input:focus, select:focus, textarea:focus { outline: 2px solid var(--accent); outline-offset: 1px; }
.field-error { color: var(--pay-unpaid-ink); font-size: 13px; margin-top: 8px; }
.card { background: var(--surface); border: 1px solid var(--border); border-radius: 12px; padding: 20px; }
.card + .card { margin-top: 16px; }
.order-row { display: grid; grid-template-columns: 1fr auto auto auto; gap: 16px; align-items: center; padding: 14px 4px; border-bottom: 1px solid var(--border); }
.order-row:last-child { border-bottom: none; }
.order-row .service { font-weight: 600; text-transform: capitalize; }
.order-row .meta { color: var(--muted); font-size: 13px; }
.order-row .amount { font-variant-numeric: tabular-nums; text-align: right; min-width: 90px; }
.empty-state { text-align: center; color: var(--muted); padding: 48px 12px; }
.badge { display: inline-block; padding: 3px 10px; border-radius: 100px; font-size: 12.5px; font-weight: 500; white-space: nowrap; }
.tabs { display: flex; gap: 4px; margin-bottom: 18px; border-bottom: 1px solid var(--border); }
.tabs button { border: none; background: none; border-radius: 0; padding: 8px 14px; color: var(--muted); border-bottom: 2px solid transparent; }
.tabs button.active { color: var(--ink); border-bottom-color: var(--accent); font-weight: 600; }
.timeline { list-style: none; margin: 0; padding: 0; }
.timeline li { padding: 10px 0 10px 20px; border-left: 2px solid var(--border); margin-left: 6px; position: relative; }
.timeline li::before { content: ""; position: absolute; left: -6px; top: 14px; width: 9px; height: 9px; border-radius: 50%; background: var(--accent); }
.timeline li:last-child { border-left-color: transparent; }
.timeline .ts-status { font-weight: 600; text-transform: capitalize; }
.timeline .ts-meta { color: var(--muted); font-size: 13px; }
.grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
.muted { color: var(--muted); }
.section-title { margin-top: 28px; }
.login-shell { min-height: 100vh; display: flex; align-items: center; justify-content: center; background: var(--bg); }
.login-card { width: 340px; }
.login-card p.hint { color: var(--muted); font-size: 13px; margin-top: 16px; }
.error-banner { background: var(--pay-unpaid-bg); color: var(--pay-unpaid-ink); padding: 10px 14px; border-radius: 8px; font-size: 14px; margin-bottom: 14px; }
'''

API_JS = '''
const TOKEN_KEY = "portal_token";
function getToken() { return localStorage.getItem(TOKEN_KEY); }
function setToken(token) { localStorage.setItem(TOKEN_KEY, token); }
function clearToken() { localStorage.removeItem(TOKEN_KEY); }

async function api(path, options = {}) {
  const headers = { "Content-Type": "application/json", ...(options.headers || {}) };
  const token = getToken();
  if (token) headers["Authorization"] = `Bearer ${token}`;
  const res = await fetch(path, { ...options, headers });
  if (res.status === 401) { clearToken(); window.location.href = "/login.html"; return null; }
  const body = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(body.error || `Request failed (${res.status})`);
  return body;
}

async function requireAuth() {
  if (!getToken()) { window.location.href = "/login.html"; return null; }
  try { return await api("/api/auth/me"); }
  catch (e) { window.location.href = "/login.html"; return null; }
}

function isStaff(user) { return user && (user.role === "staff" || user.role === "admin"); }
function logout() { clearToken(); window.location.href = "/login.html"; }

function renderTopbar(user, activeHref) {
  const nav = document.getElementById("topbar-nav");
  if (!nav) return;
  const links = [];
  if (isStaff(user)) links.push(["/staff.html", "Staff queue"]);
  else links.push(["/orders.html", "My orders"]);
  nav.innerHTML =
    links.map(([href, label]) =>
      `<a href="${href}" style="${href === activeHref ? "font-weight:600;color:var(--ink);text-decoration:none;" : ""}">${label}</a>`
    ).join("") +
    `<span class="who">${user.name} &middot; ${user.role.replace("_", " ")}</span>` +
    `<button class="small" onclick="logout()">Log out</button>`;
}

const STATUS_LABELS = { requested: "Requested", quoted: "Quoted", confirmed: "Confirmed", in_progress: "In progress",
  completed: "Completed", closed: "Closed", cancelled: "Cancelled", on_hold: "On hold" };
function statusBadge(status) {
  return `<span class="badge" style="background:var(--st-${status}-bg);color:var(--st-${status}-ink)">${STATUS_LABELS[status] || status}</span>`;
}
const PAYMENT_LABELS = { unpaid: "Unpaid", partially_paid: "Partially paid", paid: "Paid", refunded: "Refunded" };
function paymentBadge(status) {
  return `<span class="badge" style="background:var(--pay-${status}-bg);color:var(--pay-${status}-ink)">${PAYMENT_LABELS[status] || status}</span>`;
}
function formatMoney(amount, currency) {
  return `${currency || "THB"} ${Number(amount).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}
function formatDate(isoString) {
  if (!isoString) return "";
  const d = new Date(isoString.replace(" ", "T") + "Z");
  return d.toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" });
}
function escapeHtml(str) {
  const div = document.createElement("div");
  div.textContent = str ?? "";
  return div.innerHTML;
}
'''

LOGIN_TEMPLATE = '''<!doctype html>
<html lang="en"><head><meta charset="utf-8" /><meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Sign in — Order Portal</title><style>/*STYLE_PLACEHOLDER*/</style></head>
<body>
  <div class="login-shell">
    <div class="card login-card">
      <h1>Order Portal</h1>
      <p class="muted" style="margin-top:-8px;">Sign in to continue</p>
      <div id="error" style="display:none" class="error-banner"></div>
      <form id="login-form">
        <label for="email">Email</label>
        <input id="email" type="email" required autocomplete="username" />
        <label for="password">Password</label>
        <input id="password" type="password" required autocomplete="current-password" />
        <button type="submit" class="primary" style="width:100%;margin-top:18px;">Sign in</button>
      </form>
      <p class="hint">Demo accounts &mdash; staff: <code>ploy@portal.local</code> / <code>staff123</code>. Customer: <code>somchai@example.com</code> / <code>password123</code>.</p>
    </div>
  </div>
  <script>/*API_JS_PLACEHOLDER*/</script>
  <script>
    document.getElementById("login-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const errorEl = document.getElementById("error");
      errorEl.style.display = "none";
      const email = document.getElementById("email").value.trim();
      const password = document.getElementById("password").value;
      try {
        const res = await fetch("/api/auth/login", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ email, password }) });
        const body = await res.json();
        if (!res.ok) throw new Error(body.error || "Sign in failed");
        setToken(body.token);
        window.location.href = (body.user.role === "staff" || body.user.role === "admin") ? "/staff.html" : "/orders.html";
      } catch (err) { errorEl.textContent = err.message; errorEl.style.display = "block"; }
    });
    (async () => {
      if (getToken()) {
        try { const user = await api("/api/auth/me"); window.location.href = isStaff(user) ? "/staff.html" : "/orders.html"; }
        catch (e) { clearToken(); }
      }
    })();
  </script>
</body></html>'''

ORDERS_TEMPLATE = '''<!doctype html>
<html lang="en"><head><meta charset="utf-8" /><meta name="viewport" content="width=device-width, initial-scale=1" />
<title>My orders — Order Portal</title><style>/*STYLE_PLACEHOLDER*/</style></head>
<body>
  <div class="topbar"><div class="brand">Order Portal</div><div class="nav" id="topbar-nav"></div></div>
  <div class="page">
    <div class="page-head"><h1 id="page-title">My orders</h1><button class="primary" id="new-order-btn">New order</button></div>
    <div class="card" id="new-order-card" style="display:none; margin-bottom:20px;">
      <h2>New order</h2>
      <div id="new-order-error" class="field-error" style="display:none"></div>
      <label for="service-type">Service type</label>
      <select id="service-type"></select>
      <div id="dynamic-fields"></div>
      <div style="margin-top:16px; display:flex; gap:8px;">
        <button class="primary" id="submit-order-btn">Submit order</button>
        <button id="cancel-order-btn">Cancel</button>
      </div>
    </div>
    <div class="card" id="orders-card"><div id="orders-list">Loading&hellip;</div></div>
  </div>
  <script>/*API_JS_PLACEHOLDER*/</script>
  <script>
    let serviceTypeFields = {}; let currentUser = null;
    function fieldInputType(name) {
      if (/date|deadline|check_in|check_out|_date$/.test(name)) return "date";
      if (/time/.test(name)) return "datetime-local";
      if (/count|guests|capacity|duration_minutes/.test(name)) return "number";
      return "text";
    }
    function fieldLabel(name) { return name.replace(/_/g, " ").replace(/\\b\\w/g, (c) => c.toUpperCase()); }
    function renderDynamicFields(serviceType) {
      const container = document.getElementById("dynamic-fields");
      const fields = serviceTypeFields[serviceType] || [];
      container.innerHTML = fields.map((f) => `<label for="f-${f}">${fieldLabel(f)}</label><input id="f-${f}" type="${fieldInputType(f)}" data-field="${f}" />`).join("");
    }
    async function loadOrders() {
      const orders = await api("/api/orders");
      const list = document.getElementById("orders-list");
      if (orders.length === 0) { list.innerHTML = `<div class="empty-state">No orders yet. Click "New order" to submit your first request.</div>`; return; }
      list.innerHTML = orders.map((o) => `
        <a class="order-row" href="/order.html?id=${o.id}" style="text-decoration:none;color:inherit;">
          <div><div class="service">${o.service_type}</div><div class="meta">Order #${o.id} &middot; ${formatDate(o.created_at)}</div></div>
          <div>${statusBadge(o.status)}</div><div>${paymentBadge(o.payment_status)}</div>
          <div class="amount">${o.total_amount > 0 ? formatMoney(o.total_amount, o.currency) : "—"}</div>
        </a>`).join("");
    }
    document.getElementById("new-order-btn").addEventListener("click", () => {
      document.getElementById("new-order-card").style.display = "block";
      document.getElementById("new-order-btn").style.display = "none";
    });
    document.getElementById("cancel-order-btn").addEventListener("click", () => {
      document.getElementById("new-order-card").style.display = "none";
      document.getElementById("new-order-btn").style.display = "inline-block";
    });
    document.getElementById("service-type").addEventListener("change", (e) => renderDynamicFields(e.target.value));
    document.getElementById("submit-order-btn").addEventListener("click", async () => {
      const errorEl = document.getElementById("new-order-error"); errorEl.style.display = "none";
      const service_type = document.getElementById("service-type").value;
      const attributes = {};
      document.querySelectorAll("#dynamic-fields [data-field]").forEach((input) => { attributes[input.dataset.field] = input.value; });
      try {
        await api("/api/orders", { method: "POST", body: JSON.stringify({ service_type, attributes }) });
        document.getElementById("new-order-card").style.display = "none";
        document.getElementById("new-order-btn").style.display = "inline-block";
        await loadOrders();
      } catch (e) { errorEl.textContent = e.message; errorEl.style.display = "block"; }
    });
    (async () => {
      currentUser = await requireAuth(); if (!currentUser) return;
      if (isStaff(currentUser)) { window.location.href = "/staff.html"; return; }
      renderTopbar(currentUser, "/orders.html");
      if (currentUser.org) document.getElementById("page-title").textContent = `${currentUser.org.name} — orders`;
      serviceTypeFields = await api("/api/meta/service-types");
      const select = document.getElementById("service-type");
      select.innerHTML = Object.keys(serviceTypeFields).map((t) => `<option value="${t}">${fieldLabel(t)}</option>`).join("");
      renderDynamicFields(select.value);
      await loadOrders();
    })();
  </script>
</body></html>'''

STAFF_TEMPLATE = '''<!doctype html>
<html lang="en"><head><meta charset="utf-8" /><meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Staff queue — Order Portal</title><style>/*STYLE_PLACEHOLDER*/</style></head>
<body>
  <div class="topbar"><div class="brand">Order Portal</div><div class="nav" id="topbar-nav"></div></div>
  <div class="page">
    <div class="page-head"><h1>Staff queue</h1></div>
    <div class="tabs">
      <button data-filter="unassigned" class="active">Unassigned</button>
      <button data-filter="me">Mine</button>
      <button data-filter="all">All orders</button>
    </div>
    <div class="card"><div id="orders-list">Loading&hellip;</div></div>
  </div>
  <script>/*API_JS_PLACEHOLDER*/</script>
  <script>
    let activeFilter = "unassigned";
    async function loadOrders() {
      const params = new URLSearchParams();
      if (activeFilter === "unassigned") params.set("assigned_to", "unassigned");
      if (activeFilter === "me") params.set("assigned_to", "me");
      const orders = await api(`/api/orders?${params.toString()}`);
      const list = document.getElementById("orders-list");
      if (orders.length === 0) { list.innerHTML = `<div class="empty-state">Nothing here.</div>`; return; }
      list.innerHTML = orders.map((o) => {
        const customerLabel = o.organization ? `${o.customer.name} · ${o.organization.name}` : o.customer.name;
        const assignedLabel = o.assigned_staff ? o.assigned_staff.name : "Unassigned";
        const claimBtn = !o.assigned_staff ? `<button class="small" onclick="claimOrder(event, ${o.id})">Claim</button>` : "";
        return `
          <a class="order-row" href="/order.html?id=${o.id}" style="grid-template-columns: 1.4fr 1fr auto auto auto; text-decoration:none; color:inherit;">
            <div><div class="service">${o.service_type}</div><div class="meta">Order #${o.id} &middot; ${customerLabel}</div></div>
            <div class="meta">${assignedLabel}</div><div>${statusBadge(o.status)}</div>
            <div class="amount">${o.total_amount > 0 ? formatMoney(o.total_amount, o.currency) : "—"}</div>
            <div>${claimBtn}</div>
          </a>`;
      }).join("");
    }
    async function claimOrder(event, orderId) {
      event.preventDefault(); event.stopPropagation();
      await api(`/api/orders/${orderId}/claim`, { method: "POST" });
      await loadOrders();
    }
    document.querySelectorAll(".tabs button").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll(".tabs button").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active"); activeFilter = btn.dataset.filter; loadOrders();
      });
    });
    (async () => {
      const user = await requireAuth(); if (!user) return;
      if (!isStaff(user)) { window.location.href = "/orders.html"; return; }
      renderTopbar(user, "/staff.html");
      await loadOrders();
    })();
  </script>
</body></html>'''

ORDER_TEMPLATE = '''<!doctype html>
<html lang="en"><head><meta charset="utf-8" /><meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Order detail — Order Portal</title><style>/*STYLE_PLACEHOLDER*/</style></head>
<body>
  <div class="topbar"><div class="brand">Order Portal</div><div class="nav" id="topbar-nav"></div></div>
  <div class="page">
    <p><a href="#" id="back-link">&larr; Back</a></p>
    <div class="page-head"><h1 id="order-title">Loading&hellip;</h1><div id="order-badges"></div></div>
    <div class="card" id="details-card"></div>
    <div class="card section-title" id="staff-controls" style="display:none;">
      <h2>Staff controls</h2>
      <div class="grid-2">
        <div><label for="assign-select">Assigned to</label><select id="assign-select"></select></div>
        <div><label for="total-amount">Total amount (THB)</label><input id="total-amount" type="number" step="0.01" /></div>
      </div>
      <button class="small" style="margin-top:12px;" id="save-assignment-btn">Save</button>
      <div id="assignment-error" class="field-error" style="display:none"></div>
      <div style="margin-top:22px; border-top:1px solid var(--border); padding-top:16px;">
        <label for="status-select">Move to status</label>
        <select id="status-select"></select>
        <label for="status-note">Note (optional)</label>
        <input id="status-note" type="text" placeholder="e.g. Quoted at 5,000 THB" />
        <button class="small primary" style="margin-top:12px;" id="update-status-btn">Update status</button>
        <div id="status-error" class="field-error" style="display:none"></div>
      </div>
      <div style="margin-top:22px; border-top:1px solid var(--border); padding-top:16px;">
        <label for="payment-amount">Record a payment</label>
        <div class="grid-2">
          <input id="payment-amount" type="number" step="0.01" placeholder="Amount" />
          <select id="payment-method">
            <option value="card">Card</option><option value="bank_transfer">Bank transfer</option>
            <option value="cash">Cash</option><option value="refund">Refund (use negative amount)</option>
          </select>
        </div>
        <button class="small" style="margin-top:12px;" id="record-payment-btn">Record payment</button>
        <div id="payment-error" class="field-error" style="display:none"></div>
      </div>
    </div>
    <div class="card section-title"><h2>Payments</h2><div id="payments-list" class="muted">Loading&hellip;</div></div>
    <div class="card section-title"><h2>Status history</h2><ul class="timeline" id="history-list"></ul></div>
  </div>
  <script>/*API_JS_PLACEHOLDER*/</script>
  <script>
    const ALLOWED_TRANSITIONS = {
      requested: ["quoted", "confirmed", "cancelled"], quoted: ["confirmed", "cancelled"],
      confirmed: ["in_progress", "on_hold", "cancelled"], in_progress: ["completed", "on_hold", "cancelled"],
      on_hold: ["in_progress", "cancelled"], completed: ["closed"], closed: [], cancelled: [],
    };
    const params = new URLSearchParams(window.location.search);
    const orderId = params.get("id");
    let currentUser = null; let currentOrder = null;
    function fieldLabel(name) { return name.replace(/_/g, " ").replace(/\\b\\w/g, (c) => c.toUpperCase()); }
    function renderOrder(order) {
      currentOrder = order;
      document.getElementById("order-title").textContent = `${fieldLabel(order.service_type)} — Order #${order.id}`;
      document.getElementById("order-badges").innerHTML = statusBadge(order.status) + " " + paymentBadge(order.payment_status);
      const attrRows = Object.entries(order.attributes).map(([k, v]) => `<div><span class="muted">${fieldLabel(k)}:</span> ${escapeHtml(v)}</div>`).join("");
      document.getElementById("details-card").innerHTML = `
        <div class="grid-2">
          <div><h3>Customer</h3><div>${order.customer.name}</div><div class="muted">${order.customer.email}</div>
            ${order.organization ? `<div class="muted">${order.organization.name} (${order.organization.billing_type} billing)</div>` : ""}</div>
          <div><h3>Order info</h3><div>Submitted ${formatDate(order.created_at)}</div>
            <div>Assigned to: ${order.assigned_staff ? order.assigned_staff.name : "Unassigned"}</div>
            <div>Total: ${order.total_amount > 0 ? formatMoney(order.total_amount, order.currency) : "Not quoted yet"}</div>
            ${order.po_number ? `<div>PO: ${escapeHtml(order.po_number)}</div>` : ""}</div>
        </div>
        <h3 class="section-title">Details</h3>${attrRows}`;
      if (isStaff(currentUser)) {
        document.getElementById("staff-controls").style.display = "block";
        document.getElementById("total-amount").value = order.total_amount || "";
        const statusSelect = document.getElementById("status-select");
        const nextOptions = ALLOWED_TRANSITIONS[order.status] || [];
        statusSelect.innerHTML = nextOptions.length ? nextOptions.map((s) => `<option value="${s}">${fieldLabel(s)}</option>`).join("") : `<option disabled selected>No further transitions</option>`;
        document.getElementById("update-status-btn").disabled = nextOptions.length === 0;
      }
    }
    async function loadPayments() {
      const payments = await api(`/api/orders/${orderId}/payments`);
      const list = document.getElementById("payments-list");
      if (payments.length === 0) { list.innerHTML = `<div class="muted">No payments recorded yet.</div>`; return; }
      list.innerHTML = payments.map((p) => `
        <div class="order-row" style="grid-template-columns: 1fr auto auto;">
          <div>${fieldLabel(p.method)}</div><div class="muted">${formatDate(p.paid_at)}</div>
          <div class="amount">${formatMoney(p.amount, p.currency)}</div>
        </div>`).join("");
    }
    async function loadHistory() {
      const history = await api(`/api/orders/${orderId}/history`);
      document.getElementById("history-list").innerHTML = history.map((h) => `
        <li><div class="ts-status">${fieldLabel(h.status)}</div>
          <div class="ts-meta">${formatDate(h.changed_at)}${h.changed_by_name ? " &middot; " + h.changed_by_name : ""}${h.note ? " &middot; " + escapeHtml(h.note) : ""}</div>
        </li>`).join("");
    }
    async function loadStaffList() {
      if (!isStaff(currentUser)) return;
      const staff = await api("/api/users");
      const select = document.getElementById("assign-select");
      select.innerHTML = `<option value="">Unassigned</option>` + staff.map((s) => `<option value="${s.id}">${s.name}</option>`).join("");
      if (currentOrder.assigned_staff) select.value = currentOrder.assigned_staff.id;
    }
    document.getElementById("save-assignment-btn").addEventListener("click", async () => {
      const errorEl = document.getElementById("assignment-error"); errorEl.style.display = "none";
      const assigned = document.getElementById("assign-select").value;
      const total = document.getElementById("total-amount").value;
      try {
        const updated = await api(`/api/orders/${orderId}`, { method: "PATCH", body: JSON.stringify({ assigned_staff_id: assigned ? Number(assigned) : null, total_amount: total ? Number(total) : 0 }) });
        renderOrder(updated); await loadHistory();
      } catch (e) { errorEl.textContent = e.message; errorEl.style.display = "block"; }
    });
    document.getElementById("update-status-btn").addEventListener("click", async () => {
      const errorEl = document.getElementById("status-error"); errorEl.style.display = "none";
      const status = document.getElementById("status-select").value;
      const note = document.getElementById("status-note").value;
      try {
        const updated = await api(`/api/orders/${orderId}/status`, { method: "POST", body: JSON.stringify({ status, note }) });
        renderOrder(updated); document.getElementById("status-note").value = ""; await loadHistory();
      } catch (e) { errorEl.textContent = e.message; errorEl.style.display = "block"; }
    });
    document.getElementById("record-payment-btn").addEventListener("click", async () => {
      const errorEl = document.getElementById("payment-error"); errorEl.style.display = "none";
      const amount = Number(document.getElementById("payment-amount").value);
      const method = document.getElementById("payment-method").value;
      if (!amount) { errorEl.textContent = "Enter a non-zero amount first"; errorEl.style.display = "block"; return; }
      try {
        const updated = await api(`/api/orders/${orderId}/payments`, { method: "POST", body: JSON.stringify({ amount, method }) });
        renderOrder(updated); document.getElementById("payment-amount").value = ""; await loadPayments();
      } catch (e) { errorEl.textContent = e.message; errorEl.style.display = "block"; }
    });
    (async () => {
      currentUser = await requireAuth(); if (!currentUser) return;
      renderTopbar(currentUser, isStaff(currentUser) ? "/staff.html" : "/orders.html");
      document.getElementById("back-link").href = isStaff(currentUser) ? "/staff.html" : "/orders.html";
      try {
        const order = await api(`/api/orders/${orderId}`);
        renderOrder(order); await loadStaffList(); await loadPayments(); await loadHistory();
      } catch (e) {
        document.getElementById("order-title").textContent = "Order not found";
        document.getElementById("details-card").innerHTML = `<div class="error-banner">${e.message}</div>`;
      }
    })();
  </script>
</body></html>'''


def render_page(template):
    return template.replace("/*STYLE_PLACEHOLDER*/", STYLE_CSS).replace("/*API_JS_PLACEHOLDER*/", API_JS)


LOGIN_PAGE = render_page(LOGIN_TEMPLATE)
ORDERS_PAGE = render_page(ORDERS_TEMPLATE)
STAFF_PAGE = render_page(STAFF_TEMPLATE)
ORDER_PAGE = render_page(ORDER_TEMPLATE)


@app.get("/")
def root():
    return Response(LOGIN_PAGE, mimetype="text/html")


@app.get("/login.html")
def login_page():
    return Response(LOGIN_PAGE, mimetype="text/html")


@app.get("/orders.html")
def orders_page():
    return Response(ORDERS_PAGE, mimetype="text/html")


@app.get("/staff.html")
def staff_page():
    return Response(STAFF_PAGE, mimetype="text/html")


@app.get("/order.html")
def order_page():
    return Response(ORDER_PAGE, mimetype="text/html")


@app.errorhandler(404)
def not_found(e):
    if request.path.startswith("/api/"):
        return jsonify({"error": "Not found"}), 404
    return Response(LOGIN_PAGE, mimetype="text/html")


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------

if __name__ == "__main__":
    init_db(reset="--reset" in sys.argv)
    app.run(debug=True, port=5000)
