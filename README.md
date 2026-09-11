# Order-system-webportal

A customer + staff web portal for a small services business: individual and
business customers submit orders across several service lines (translation,
hotel, venue, transport, scheduling), staff work them through a shared queue,
and money follows either a pay-now or bill-monthly path.

**Stack:** Python + Flask + SQLite, vanilla HTML/CSS/JS frontend, no build step.

## Run it

```bash
pip install -r requirements.txt
python3 order_portal.py              # creates + seeds portal.db, serves http://localhost:5000
python3 order_portal.py --reset      # wipe and reseed the demo data
python3 order_portal.py --selftest   # end-to-end API test suite (79 checks)
python3 order_portal.py --port 8080  # serve somewhere else
```

Environment overrides: `PORTAL_SECRET_KEY` (set this in production — the
built-in dev key is printed as a warning on start), `PORTAL_DB`,
`PORTAL_TOKEN_TTL`.

### Demo accounts

| Email | Password | Role |
|---|---|---|
| admin@portal.local | admin123 | admin |
| ploy@portal.local | staff123 | staff (translation) |
| beam@portal.local | staff123 | staff (travel/venue) |
| somchai@example.com | password123 | individual customer |
| alex@globex.example | password123 | business admin (Globex, invoice-billed) |
| jordan@globex.example | password123 | business user (Globex) |

New individual customers can also sign themselves up from the login screen.

## What it does

- **Polymorphic orders.** One `orders` table plus a JSON detail row per order,
  so a new service type is a dictionary entry in `SERVICE_TYPES` — no
  migration, and the order form, validation and filters all pick it up.
- **A lifecycle both sides drive.** Staff move an order through the full
  state machine; customers accept or decline their quote and can pull a
  request that hasn't been worked yet. Illegal jumps are refused server-side
  and every change lands in `status_history`.
- **Quote → accept → pay.** Staff price an order in one action, the customer
  is notified, accepts, and pays their own balance (a simulated gateway).
  Payment status is always derived from the payment rows, refunds included.
- **Invoice billing for organisations.** Delivered orders for an
  invoice-billed org accrue into a generated monthly invoice; settling the
  invoice settles its line items, so an order's payment state never disagrees
  with the invoice it was billed on.
- **Vendors.** Hotel/venue/transport orders carry a supplier and a cost, which
  gives staff a per-order margin and a revenue dashboard that nets it off.
- **Messages per order,** with staff-only internal notes, replacing the
  email thread that usually lives outside the system.
- **In-app notifications** on new orders, quotes, status changes, messages,
  payments and invoices, with a topbar bell.
- **Staff queue** with search, filters, sorting and pagination, plus a
  dashboard: open work, what's due, revenue, margin, outstanding money, team
  load and what needs attention.
- **Roles:** individual, business_user, business_admin, staff, admin. JWT
  auth, PBKDF2 password hashing, stdlib only.

## Layout

`order_portal.py` is the whole application — schema, domain rules, API,
frontend and test suite in one file, in that order. The sections are:

| Section | What's in it |
|---|---|
| Config + schema | env overrides, `SCHEMA_SQL`, `COLUMN_ADDITIONS` |
| Domain logic | service types, status machine, money rules, validation |
| Auth + database | hashing, JWT, request-scoped connections, `ensure_schema` |
| Seed data | one org, six users, three vendors, an order per lifecycle stage |
| API routes | `/api/*` — auth, orders, messages, payments, vendors, invoices, notifications, stats |
| Frontend | CSS, shared JS, and the eight pages, served as strings |
| Self-test | `--selftest`, the end-to-end suite |

`ensure_schema()` runs on every start: new tables and columns are added to an
existing `portal.db` in place, so upgrading doesn't mean `--reset`.

Pages: `/login.html`, `/orders.html` (customer), `/staff.html` (queue),
`/order.html` (detail), `/dashboard.html`, `/invoices.html`, `/vendors.html`,
`/account.html`.

### `work-order-portal/`

The original multi-file version of the same app (`app.py`, `routes/`,
`static/`, …), kept as a reference for how this splits into modules. It has
**not** been updated with the features above — `order_portal.py` is the
current one.

## Not yet built

- File attachments on orders (source documents, signed quotes).
- Email/SMS delivery — notifications are in-app only; `notify()` is the one
  place a provider would hook in.
- A real payment gateway: `POST /api/orders/:id/pay` simulates a successful
  charge rather than redirecting and waiting on a webhook.
- Multi-currency conversion (the schema carries a currency per order and
  payment, but every rate is 1:1).
- Admin screens for creating staff and business accounts — those are seeded
  or inserted directly today.

## Testing

`python3 order_portal.py --selftest` spins the API up against a throwaway
database and covers auth and registration, per-role visibility, the order
lifecycle from both sides, quoting, payments and refunds, messages and
internal notes, vendors, invoice generation and settlement, notifications,
stats, every page rendering, and the schema upgrade path. Run it after any
change in here.
