# Order Portal — working starter

A running implementation of the system we designed: individual and business
customers submit orders across multiple service types (translation, hotel,
venue, transport, scheduling), staff work them through a shared queue, and
payments/invoicing follow either a pay-now (individual) or bill-monthly
(business) path.

**Stack:** Python + Flask + SQLite, vanilla HTML/CSS/JS frontend (no build
step). Chosen deliberately so you can run this immediately with nothing to
install beyond Python — see "Why this stack" below if you want to swap in
Postgres/React/Node later, which the code is structured to make easy.

## Run it

```bash
pip install -r requirements.txt   # Flask, PyJWT — that's it
python3 seed.py                   # creates instance/portal.db with demo data
python3 app.py                    # starts the server on http://localhost:5000
```

Open `http://localhost:5000` in a browser. Demo accounts (see `seed.py` for
the full list):

| Email | Password | Role |
|---|---|---|
| admin@portal.local | admin123 | admin |
| ploy@portal.local | staff123 | staff (translation) |
| beam@portal.local | staff123 | staff (travel/venue) |
| somchai@example.com | password123 | individual customer |
| alex@globex.example | password123 | business admin (Globex org, invoice-billed) |
| jordan@globex.example | password123 | business user (Globex org) |

Log in as a customer to submit an order and watch it appear in the staff
queue. Log in as staff to claim it, quote a price, move it through statuses,
and record a payment. Log in as the business admin to see invoice-billed
orders and generated invoices instead of a pay-now flow.

## What's implemented

- **Polymorphic order model** — one `orders` table + a JSON `order_details`
  table per the ERD we discussed, so new service types don't need schema
  migrations. Add one to `domain.py`'s `SERVICE_TYPE_FIELDS` and it flows
  through the API and the "new order" form automatically.
- **Status lifecycle with validated transitions** — `domain.py`'s
  `ALLOWED_TRANSITIONS` is the single source of truth; illegal jumps
  (e.g. `requested` → `completed`) are rejected server-side, and every change
  is logged to `status_history` for the audit trail / timeline view.
- **Two payment paths** — individual/prepaid orders get paid directly against
  the order (`payment_status` is derived from the sum of `payments` rows);
  Globex (invoice-billed) orders accrue and get bundled into a generated
  invoice via `POST /api/organizations/:id/invoices/generate`.
- **Role-based access** — `individual`, `business_user`, `business_admin`,
  `staff`, `admin`. Customers only see their own (or their org's) orders;
  staff see everything and share one unassigned queue rather than
  department-siloed inboxes, matching the small generalist team you described.
- **JWT auth** with PBKDF2 password hashing (`auth.py`) — stdlib only, no
  external crypto dependency.

## Project layout

```
app.py                  Flask app factory, registers routes, serves static/
database.py             SQLite connection + schema init
schema.sql              Table definitions (maps directly to the ERD)
domain.py               Service-type field defs + status state machine
auth.py                 Password hashing, JWT issue/verify, decorators
seed.py                 Demo data — orgs, users, one order per service type
routes/
  auth_routes.py        POST /api/auth/login, GET /api/auth/me
  orders_routes.py      Order CRUD, claim, status, payments, history
  organizations_routes.py  Org info + invoice generation
  users_routes.py        Staff directory (for the assignment dropdown)
  meta_routes.py         Exposes SERVICE_TYPE_FIELDS so the frontend form
                          and backend validation never drift apart
static/
  login.html / orders.html / staff.html / order.html
  css/style.css, js/api.js
```

## Why this stack (and how to graduate off it)

This sandbox has no network access, so `npm install` / `pip install` against
the real registries isn't possible here — that ruled out Node/Prisma/React
for a version I could actually run and test for you today. Flask, PyJWT, and
SQLite are all either pre-installed or in Python's standard library, so
everything above has been executed end-to-end (seed → server → every API
route → every page) rather than just written and hoped for.

Nothing here is a dead end:
- **SQLite → Postgres**: `schema.sql` uses portable SQL; swap `database.py`'s
  `sqlite3` calls for `psycopg2`/SQLAlchemy and the schema carries over
  almost unchanged.
- **Vanilla JS → React**: the backend is already a clean JSON API under
  `/api/*`, so a React (or any) frontend can replace `static/` without
  touching a single route.
- **Flask dev server → production**: put Gunicorn or uWSGI in front of
  `app.py`'s `create_app()` factory.

## Not yet built (natural next steps)

- Vendor management (the `vendor` table from the ERD) — hotel/venue/transport
  orders don't yet link to a supplier record.
- Email/SMS notifications on status change.
- Real payment gateway integration (payments are currently recorded
  manually by staff, simulating a charge that already succeeded).
- Multi-currency conversion (the schema has a `currency` column per
  order/payment, but no conversion logic).
