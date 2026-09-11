-- Work Order / Payment / Status Tracking Portal — schema
-- SQLite for local dev; column types/constraints translate directly to Postgres later.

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
    skills         TEXT,          -- JSON array, staff only e.g. ["en-th translation","has vehicle"]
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
    attributes  TEXT NOT NULL   -- JSON blob, shape depends on service_type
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
    amount      REAL NOT NULL,   -- negative amount = refund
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
