import json

from flask import Blueprint, g, jsonify, request

from auth import STAFF_ROLES, require_auth, require_role
from database import get_db
from domain import can_transition, compute_payment_status, validate_attributes

bp = Blueprint("orders", __name__, url_prefix="/api/orders")


def _row_to_order(db, row) -> dict:
    detail = db.execute("SELECT attributes FROM order_details WHERE order_id = ?", (row["id"],)).fetchone()
    customer = db.execute("SELECT id, name, email FROM users WHERE id = ?", (row["customer_id"],)).fetchone()
    staff = None
    if row["assigned_staff_id"]:
        staff = db.execute("SELECT id, name FROM users WHERE id = ?", (row["assigned_staff_id"],)).fetchone()
    org = None
    if row["org_id"]:
        org = db.execute("SELECT id, name, billing_type FROM organizations WHERE id = ?", (row["org_id"],)).fetchone()

    return {
        "id": row["id"],
        "service_type": row["service_type"],
        "status": row["status"],
        "total_amount": row["total_amount"],
        "currency": row["currency"],
        "payment_status": row["payment_status"],
        "po_number": row["po_number"],
        "invoice_id": row["invoice_id"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "attributes": json.loads(detail["attributes"]) if detail else {},
        "customer": dict(customer) if customer else None,
        "assigned_staff": dict(staff) if staff else None,
        "organization": dict(org) if org else None,
    }


def _can_view_order(user, order_row) -> bool:
    if user["role"] in STAFF_ROLES:
        return True
    if order_row["customer_id"] == user["sub"]:
        return True
    if user["role"] == "business_admin" and user["org_id"] and order_row["org_id"] == user["org_id"]:
        return True
    return False


@bp.get("")
@require_auth
def list_orders():
    db = get_db()
    user = g.current_user
    clauses = []
    params = []

    if user["role"] in STAFF_ROLES:
        assigned_to = request.args.get("assigned_to")
        if assigned_to == "me":
            clauses.append("assigned_staff_id = ?")
            params.append(user["sub"])
        elif assigned_to == "unassigned":
            clauses.append("assigned_staff_id IS NULL")
        elif assigned_to and assigned_to.isdigit():
            clauses.append("assigned_staff_id = ?")
            params.append(int(assigned_to))
    elif user["role"] == "business_admin" and user["org_id"]:
        clauses.append("org_id = ?")
        params.append(user["org_id"])
    else:
        clauses.append("customer_id = ?")
        params.append(user["sub"])

    status = request.args.get("status")
    if status:
        clauses.append("status = ?")
        params.append(status)

    service_type = request.args.get("service_type")
    if service_type:
        clauses.append("service_type = ?")
        params.append(service_type)

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = db.execute(f"SELECT * FROM orders {where} ORDER BY created_at DESC", params).fetchall()
    result = [_row_to_order(db, r) for r in rows]
    db.close()
    return jsonify(result)


@bp.post("")
@require_auth
def create_order():
    user = g.current_user
    data = request.get_json(silent=True) or {}
    service_type = data.get("service_type")
    attributes = data.get("attributes") or {}

    if service_type not in ("translation", "hotel", "venue", "transport", "scheduling"):
        return jsonify({"error": "Unknown service_type"}), 400

    missing = validate_attributes(service_type, attributes)
    if missing:
        return jsonify({"error": f"Missing required fields for {service_type}: {', '.join(missing)}"}), 400

    # Business users/admins order on behalf of their own org only; individuals have no org.
    org_id = user["org_id"] if user["role"] in ("business_user", "business_admin") else None

    db = get_db()
    cur = db.execute(
        """INSERT INTO orders (customer_id, org_id, service_type, status, total_amount, currency, payment_status)
           VALUES (?, ?, ?, 'requested', 0, 'THB', 'unpaid')""",
        (user["sub"], org_id, service_type),
    )
    order_id = cur.lastrowid
    db.execute("INSERT INTO order_details (order_id, attributes) VALUES (?, ?)",
               (order_id, json.dumps(attributes)))
    db.execute("INSERT INTO status_history (order_id, status, changed_by, note) VALUES (?, 'requested', ?, ?)",
               (order_id, user["sub"], "Order submitted"))
    db.commit()

    row = db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    result = _row_to_order(db, row)
    db.close()
    return jsonify(result), 201


@bp.get("/<int:order_id>")
@require_auth
def get_order(order_id):
    db = get_db()
    row = db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if not row:
        db.close()
        return jsonify({"error": "Order not found"}), 404
    if not _can_view_order(g.current_user, row):
        db.close()
        return jsonify({"error": "You don't have permission to view this order"}), 403
    result = _row_to_order(db, row)
    db.close()
    return jsonify(result)


@bp.patch("/<int:order_id>")
@require_auth
@require_role(*STAFF_ROLES)
def update_order(order_id):
    data = request.get_json(silent=True) or {}
    db = get_db()
    row = db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if not row:
        db.close()
        return jsonify({"error": "Order not found"}), 404

    total_amount = data.get("total_amount", row["total_amount"])
    po_number = data.get("po_number", row["po_number"])
    assigned_staff_id = data.get("assigned_staff_id", row["assigned_staff_id"])

    db.execute(
        """UPDATE orders SET total_amount = ?, po_number = ?, assigned_staff_id = ?, updated_at = datetime('now')
           WHERE id = ?""",
        (total_amount, po_number, assigned_staff_id, order_id),
    )

    if assigned_staff_id != row["assigned_staff_id"]:
        staff = db.execute("SELECT name FROM users WHERE id = ?", (assigned_staff_id,)).fetchone() if assigned_staff_id else None
        note = f"Reassigned to {staff['name']}" if staff else "Unassigned"
        db.execute("INSERT INTO status_history (order_id, status, changed_by, note) VALUES (?, ?, ?, ?)",
                   (order_id, row["status"], g.current_user["sub"], note))

    db.commit()
    result = _row_to_order(db, db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone())
    db.close()
    return jsonify(result)


@bp.post("/<int:order_id>/claim")
@require_auth
@require_role(*STAFF_ROLES)
def claim_order(order_id):
    db = get_db()
    row = db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if not row:
        db.close()
        return jsonify({"error": "Order not found"}), 404

    db.execute("UPDATE orders SET assigned_staff_id = ?, updated_at = datetime('now') WHERE id = ?",
               (g.current_user["sub"], order_id))
    db.execute("INSERT INTO status_history (order_id, status, changed_by, note) VALUES (?, ?, ?, ?)",
               (order_id, row["status"], g.current_user["sub"], f"Claimed by {g.current_user['name']}"))
    db.commit()
    result = _row_to_order(db, db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone())
    db.close()
    return jsonify(result)


@bp.post("/<int:order_id>/status")
@require_auth
@require_role(*STAFF_ROLES)
def change_status(order_id):
    data = request.get_json(silent=True) or {}
    new_status = data.get("status")
    note = data.get("note", "")

    db = get_db()
    row = db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if not row:
        db.close()
        return jsonify({"error": "Order not found"}), 404

    if not can_transition(row["status"], new_status):
        db.close()
        return jsonify({"error": f"Can't move from '{row['status']}' to '{new_status}'"}), 400

    db.execute("UPDATE orders SET status = ?, updated_at = datetime('now') WHERE id = ?", (new_status, order_id))
    db.execute("INSERT INTO status_history (order_id, status, changed_by, note) VALUES (?, ?, ?, ?)",
               (order_id, new_status, g.current_user["sub"], note))
    db.commit()
    result = _row_to_order(db, db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone())
    db.close()
    return jsonify(result)


@bp.get("/<int:order_id>/history")
@require_auth
def get_history(order_id):
    db = get_db()
    row = db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if not row:
        db.close()
        return jsonify({"error": "Order not found"}), 404
    if not _can_view_order(g.current_user, row):
        db.close()
        return jsonify({"error": "You don't have permission to view this order"}), 403

    rows = db.execute(
        """SELECT h.*, u.name AS changed_by_name FROM status_history h
           LEFT JOIN users u ON u.id = h.changed_by
           WHERE h.order_id = ? ORDER BY h.changed_at ASC""",
        (order_id,),
    ).fetchall()
    db.close()
    return jsonify([dict(r) for r in rows])


@bp.get("/<int:order_id>/payments")
@require_auth
def list_payments(order_id):
    db = get_db()
    row = db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if not row:
        db.close()
        return jsonify({"error": "Order not found"}), 404
    if not _can_view_order(g.current_user, row):
        db.close()
        return jsonify({"error": "You don't have permission to view this order"}), 403

    rows = db.execute("SELECT * FROM payments WHERE order_id = ? ORDER BY paid_at ASC", (order_id,)).fetchall()
    db.close()
    return jsonify([dict(r) for r in rows])


@bp.post("/<int:order_id>/payments")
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
        db.close()
        return jsonify({"error": "Order not found"}), 404

    db.execute("INSERT INTO payments (order_id, amount, currency, method, status) VALUES (?, ?, ?, ?, 'succeeded')",
               (order_id, amount, row["currency"], method))

    payments = db.execute("SELECT amount, status FROM payments WHERE order_id = ?", (order_id,)).fetchall()
    new_payment_status = compute_payment_status(row["total_amount"], [dict(p) for p in payments])
    db.execute("UPDATE orders SET payment_status = ?, updated_at = datetime('now') WHERE id = ?",
               (new_payment_status, order_id))
    db.commit()

    result = _row_to_order(db, db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone())
    db.close()
    return jsonify(result), 201
