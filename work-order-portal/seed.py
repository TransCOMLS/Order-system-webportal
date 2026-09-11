"""Populates a fresh database with realistic demo data so you can log in and
see the whole system working immediately. Run: python3 seed.py"""
import json

from auth import hash_password
from database import get_db, init_db


def add_user(db, name, email, password, role, org_id=None, skills=None):
    pw_hash, salt = hash_password(password)
    cur = db.execute(
        "INSERT INTO users (name, email, password_hash, password_salt, role, org_id, skills) VALUES (?,?,?,?,?,?,?)",
        (name, email, pw_hash, salt, role, org_id, json.dumps(skills) if skills else None),
    )
    return cur.lastrowid


def add_order(db, customer_id, org_id, service_type, attributes, status, assigned_staff_id=None,
              total_amount=0, payment_status="unpaid"):
    cur = db.execute(
        """INSERT INTO orders (customer_id, org_id, service_type, status, assigned_staff_id, total_amount, payment_status)
           VALUES (?,?,?,?,?,?,?)""",
        (customer_id, org_id, service_type, status, assigned_staff_id, total_amount, payment_status),
    )
    order_id = cur.lastrowid
    db.execute("INSERT INTO order_details (order_id, attributes) VALUES (?, ?)", (order_id, json.dumps(attributes)))
    db.execute("INSERT INTO status_history (order_id, status, changed_by, note) VALUES (?, ?, ?, 'Order submitted')",
               (order_id, "requested", customer_id))
    if status != "requested":
        db.execute("INSERT INTO status_history (order_id, status, changed_by, note) VALUES (?, ?, ?, 'Seed data')",
                   (order_id, status, assigned_staff_id or customer_id))
    return order_id


def main():
    init_db(reset=True)
    db = get_db()

    # -- Organizations --
    globex_id = db.execute(
        "INSERT INTO organizations (name, billing_type, billing_terms_days, primary_contact_email) VALUES (?,?,?,?)",
        ("Globex Trading Co.", "invoice", 30, "accounts@globex.example"),
    ).lastrowid

    # -- Users --
    admin_id = add_user(db, "Nan (Admin)", "admin@portal.local", "admin123", "admin")
    staff1_id = add_user(db, "Ploy", "ploy@portal.local", "staff123", "staff",
                          skills=["en-th translation", "th-en translation"])
    staff2_id = add_user(db, "Beam", "beam@portal.local", "staff123", "staff",
                          skills=["has vehicle", "venue coordination"])

    individual_id = add_user(db, "Somchai Customer", "somchai@example.com", "password123", "individual")
    biz_admin_id = add_user(db, "Alex (Globex Admin)", "alex@globex.example", "password123", "business_admin",
                             org_id=globex_id)
    biz_user_id = add_user(db, "Jordan (Globex Staff)", "jordan@globex.example", "password123", "business_user",
                            org_id=globex_id)

    # -- Sample orders spanning every service type and a few statuses --
    add_order(db, individual_id, None, "translation",
              {"source_language": "English", "target_language": "Thai", "word_count": "2500",
               "deadline": "2026-09-20"},
              status="requested")

    add_order(db, individual_id, None, "translation",
              {"source_language": "Thai", "target_language": "English", "word_count": "800",
               "deadline": "2026-09-15"},
              status="in_progress", assigned_staff_id=staff1_id, total_amount=1600, payment_status="paid")

    add_order(db, biz_user_id, globex_id, "hotel",
              {"check_in": "2026-10-01", "check_out": "2026-10-04", "room_type": "Deluxe twin", "guests": "2"},
              status="confirmed", assigned_staff_id=staff2_id, total_amount=15000)

    add_order(db, biz_admin_id, globex_id, "venue",
              {"event_date": "2026-11-05", "capacity": "120", "catering": "Buffet lunch"},
              status="completed", assigned_staff_id=staff2_id, total_amount=85000)

    add_order(db, individual_id, None, "transport",
              {"pickup": "Suvarnabhumi Airport", "dropoff": "Sukhumvit Soi 11", "datetime": "2026-09-14 18:30",
               "vehicle_type": "Sedan"},
              status="requested")

    add_order(db, biz_user_id, globex_id, "scheduling",
              {"appointment_time": "2026-09-18 10:00", "duration_minutes": "60", "location": "Client HQ, BKK"},
              status="quoted", assigned_staff_id=staff1_id, total_amount=0)

    order_paid = db.execute("SELECT id FROM orders WHERE status='in_progress'").fetchone()["id"]
    db.execute("INSERT INTO payments (order_id, amount, method, status) VALUES (?, 1600, 'card', 'succeeded')",
               (order_paid,))

    db.commit()
    db.close()

    print("Seed complete. Demo accounts (all passwords shown):")
    print("  admin@portal.local / admin123        (admin)")
    print("  ploy@portal.local / staff123          (staff, translation)")
    print("  beam@portal.local / staff123          (staff, travel/venue)")
    print("  somchai@example.com / password123     (individual customer)")
    print("  alex@globex.example / password123     (business admin, Globex)")
    print("  jordan@globex.example / password123   (business user, Globex)")


if __name__ == "__main__":
    main()
