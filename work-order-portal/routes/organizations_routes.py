from flask import Blueprint, g, jsonify, request

from auth import STAFF_ROLES, require_auth, require_role
from database import get_db

bp = Blueprint("organizations", __name__, url_prefix="/api/organizations")


def _can_view_org(user, org_id) -> bool:
    return user["role"] in STAFF_ROLES or user["org_id"] == org_id


@bp.get("")
@require_auth
@require_role(*STAFF_ROLES)
def list_organizations():
    db = get_db()
    rows = db.execute("SELECT * FROM organizations ORDER BY name").fetchall()
    db.close()
    return jsonify([dict(r) for r in rows])


@bp.get("/<int:org_id>")
@require_auth
def get_organization(org_id):
    if not _can_view_org(g.current_user, org_id):
        return jsonify({"error": "You don't have permission to view this organization"}), 403
    db = get_db()
    row = db.execute("SELECT * FROM organizations WHERE id = ?", (org_id,)).fetchone()
    db.close()
    if not row:
        return jsonify({"error": "Organization not found"}), 404
    return jsonify(dict(row))


@bp.get("/<int:org_id>/invoices")
@require_auth
def list_invoices(org_id):
    if not _can_view_org(g.current_user, org_id):
        return jsonify({"error": "You don't have permission to view this organization"}), 403
    db = get_db()
    invoices = db.execute("SELECT * FROM invoices WHERE org_id = ? ORDER BY period_start DESC", (org_id,)).fetchall()
    result = []
    for inv in invoices:
        line_items = db.execute(
            "SELECT id, service_type, total_amount, created_at FROM orders WHERE invoice_id = ?", (inv["id"],)
        ).fetchall()
        d = dict(inv)
        d["orders"] = [dict(li) for li in line_items]
        result.append(d)
    db.close()
    return jsonify(result)


@bp.post("/<int:org_id>/invoices/generate")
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
        db.close()
        return jsonify({"error": "Organization not found"}), 404
    if org["billing_type"] != "invoice":
        db.close()
        return jsonify({"error": "This organization is not set up for invoice billing"}), 400

    # Bundle completed, not-yet-invoiced orders from this org within the period.
    orders = db.execute(
        """SELECT * FROM orders WHERE org_id = ? AND invoice_id IS NULL AND status IN ('completed','closed')
           AND date(created_at) BETWEEN date(?) AND date(?)""",
        (org_id, period_start, period_end),
    ).fetchall()

    if not orders:
        db.close()
        return jsonify({"error": "No unbilled completed orders found in that period"}), 400

    total = sum(o["total_amount"] for o in orders)
    due_date = data.get("due_date")

    cur = db.execute(
        """INSERT INTO invoices (org_id, period_start, period_end, total_amount, status, due_date)
           VALUES (?, ?, ?, ?, 'sent', ?)""",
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
