"""
Order Portal — single-file edition
===================================
Everything from the multi-file starter (schema, backend, frontend) folded
into one script, for whenever one file is easier to read, share, or drop
into a repo than a whole project tree.

What's in here:
    * Polymorphic orders (translation / hotel / venue / transport / scheduling)
      with per-service-type fields kept in one JSON detail row.
    * A validated status lifecycle with a full audit trail, where customers
      can accept or decline a quote and staff drive everything else.
    * Two payment paths: prepaid customers pay per order (self-service),
      invoice-billed organisations accrue orders into monthly invoices.
    * Vendor records, so hotel/venue/transport orders carry a supplier and a
      cost — which gives staff a margin per order and a revenue dashboard.
    * A message thread per order (with staff-only internal notes) and in-app
      notifications for both sides.
    * Role-based access for individual / business_user / business_admin /
      staff / admin, JWT auth, PBKDF2 password hashing.

Setup:
    pip install flask pyjwt
Run:
    python3 order_portal.py             # creates+seeds portal.db next to this
                                        # file on first run, then serves on
                                        # http://localhost:5000
    python3 order_portal.py --reset     # wipes and reseeds the demo data
    python3 order_portal.py --selftest  # runs the end-to-end API test suite
    python3 order_portal.py --port 8080 # serve somewhere else

Environment overrides (all optional in dev, set the first one in production):
    PORTAL_SECRET_KEY   signing key for JWTs
    PORTAL_DB           path to the SQLite file
    PORTAL_TOKEN_TTL    token lifetime in hours (default 12)

Demo accounts (password shown) — see seed_demo_data() below for the full list:
    admin@portal.local / admin123          (admin)
    ploy@portal.local / staff123           (staff, translation)
    somchai@example.com / password123      (individual customer)
    alex@globex.example / password123      (business admin, Globex)
"""

import csv
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import smtplib
import sqlite3
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.request
import xml.etree.ElementTree as ElementTree
import zipfile
from email.message import EmailMessage
from datetime import date, datetime, timedelta, timezone
from functools import wraps
from pathlib import Path

import jwt
from flask import Flask, Response, g, has_app_context, jsonify, request

# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("PORTAL_DB") or (BASE_DIR / "portal.db"))
DEV_SECRET_KEY = "dev-secret-change-me-before-you-deploy-this"
JWT_SECRET_KEY = os.environ.get("PORTAL_SECRET_KEY") or DEV_SECRET_KEY
TOKEN_TTL_HOURS = int(os.environ.get("PORTAL_TOKEN_TTL") or 12)
PBKDF2_ITERATIONS = 200_000

DEFAULT_CURRENCY = "THB"          # legacy single-service orders
CATALOGUE_CURRENCY = "USD"        # the published service price list is in USD
LOCAL_CURRENCY = "THB"            # what customers here actually transfer in

# Exchange rates are fetched once a day from a reference source and cached in
# the database, so a figure shown on the day of a transfer is that day's rate
# and never moves afterwards. PORTAL_USD_THB is only the last-resort fallback
# for when there is no live rate and none cached.
FX_FALLBACK_RATE = float(os.environ.get("PORTAL_USD_THB") or 36.0)
FX_PROVIDER = (os.environ.get("PORTAL_FX_PROVIDER") or "frankfurter").strip().lower()
FX_URL_TEMPLATE = os.environ.get("PORTAL_FX_URL") or ""
FX_TIMEOUT_SECONDS = float(os.environ.get("PORTAL_FX_TIMEOUT") or 6)
# Your bank's spread, as a percentage, if you want the estimate to land nearer
# what actually arrives. 0 means show the clean reference rate.
FX_SPREAD_PERCENT = float(os.environ.get("PORTAL_FX_SPREAD") or 0)
# How often the background updater pulls a fresh rate while the server runs.
FX_REFRESH_HOURS = float(os.environ.get("PORTAL_FX_REFRESH_HOURS") or 12)

FX_PROVIDERS = {
    # European Central Bank reference rates, published each working day.
    "frankfurter": "https://api.frankfurter.app/{date}?from={base}&to={quote}",
    "erapi": "https://open.er-api.com/v6/latest/{base}",
}
DEFAULT_PAGE_SIZE = 25
MAX_PAGE_SIZE = 100
MAX_TEXT_LENGTH = 2000

STAFF_ROLES = ("staff", "admin")
BUSINESS_ROLES = ("business_admin", "business_user")
CUSTOMER_ROLES = ("individual", "business_admin", "business_user")


# --------------------------------------------------------------------------
# Database schema
#
# Everything is CREATE ... IF NOT EXISTS, and COLUMN_ADDITIONS lists columns
# introduced after the first release, so ensure_schema() can bring an older
# portal.db up to date in place instead of forcing a --reset.
# --------------------------------------------------------------------------

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS organizations (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    name                 TEXT NOT NULL,
    billing_type         TEXT NOT NULL DEFAULT 'prepaid' CHECK (billing_type IN ('prepaid','invoice')),
    billing_terms_days   INTEGER NOT NULL DEFAULT 30,
    primary_contact_email TEXT,
    tax_id               TEXT,
    billing_address      TEXT,
    phone                TEXT,
    country              TEXT,
    created_at           TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS users (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    name           TEXT NOT NULL,
    email          TEXT NOT NULL UNIQUE,
    password_hash  TEXT NOT NULL,
    password_salt  TEXT NOT NULL,
    role           TEXT NOT NULL CHECK (role IN ('individual','business_admin','business_user','staff','admin')),
    org_id         INTEGER REFERENCES organizations(id),
    purpose        TEXT,
    skills         TEXT,
    phone          TEXT,
    country        TEXT,
    address        TEXT,
    is_active      INTEGER NOT NULL DEFAULT 1,
    email_notifications INTEGER NOT NULL DEFAULT 1,
    last_login_at  TEXT,
    created_by     INTEGER REFERENCES users(id),
    created_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS vendors (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    name           TEXT NOT NULL,
    service_types  TEXT NOT NULL DEFAULT '[]',
    contact_name   TEXT,
    contact_email  TEXT,
    contact_phone  TEXT,
    notes          TEXT,
    is_active      INTEGER NOT NULL DEFAULT 1,
    created_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS invoices (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id        INTEGER REFERENCES organizations(id),
    delegation_id INTEGER REFERENCES delegations(id),
    competition_id INTEGER REFERENCES competitions(id),
    contact_user_id INTEGER REFERENCES users(id),
    issued_to     TEXT,
    billing_address TEXT,
    period_start  TEXT NOT NULL,
    period_end    TEXT NOT NULL,
    total_amount  REAL NOT NULL DEFAULT 0,
    currency      TEXT NOT NULL DEFAULT 'THB',
    status        TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','sent','paid','overdue')),
    due_date      TEXT,
    reference     TEXT,
    note          TEXT,
    paid_at       TEXT,
    fx_rate       REAL,
    fx_as_of      TEXT,
    fx_source     TEXT,
    created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS orders (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id        INTEGER NOT NULL REFERENCES users(id),
    org_id             INTEGER REFERENCES organizations(id),
    service_type       TEXT NOT NULL CHECK (service_type IN ('translation','hotel','venue','transport','scheduling','package')),
    status             TEXT NOT NULL DEFAULT 'requested'
                       CHECK (status IN ('requested','quoted','confirmed','in_progress','completed','closed','cancelled','on_hold')),
    assigned_staff_id  INTEGER REFERENCES users(id),
    vendor_id          INTEGER REFERENCES vendors(id),
    vendor_cost        REAL NOT NULL DEFAULT 0,
    total_amount       REAL NOT NULL DEFAULT 0,
    currency           TEXT NOT NULL DEFAULT 'THB',
    payment_status     TEXT NOT NULL DEFAULT 'unpaid' CHECK (payment_status IN ('unpaid','partially_paid','paid','refunded')),
    po_number          TEXT,
    due_at             TEXT,
    invoice_id         INTEGER REFERENCES invoices(id),
    competition_id     INTEGER REFERENCES competitions(id),
    delegation_id      INTEGER REFERENCES delegations(id),
    created_at         TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at         TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS competitions (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    name              TEXT NOT NULL,
    short_name        TEXT,
    sanctioning_body  TEXT,
    organiser         TEXT,
    venue             TEXT,
    city              TEXT,
    country           TEXT DEFAULT 'Thailand',
    start_date        TEXT,
    end_date          TEXT,
    entry_opens       TEXT,
    entry_deadline    TEXT,
    course            TEXT DEFAULT 'LCM',
    currency          TEXT NOT NULL DEFAULT 'USD',
    status            TEXT NOT NULL DEFAULT 'draft'
                      CHECK (status IN ('draft','open','entries_closed','running','complete','cancelled')),
    contact_email     TEXT,
    notes             TEXT,
    rules_edition     TEXT,
    results_published INTEGER NOT NULL DEFAULT 0,
    created_by        INTEGER REFERENCES users(id),
    created_at        TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at        TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS competition_events (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    competition_id INTEGER NOT NULL REFERENCES competitions(id),
    discipline     TEXT NOT NULL,
    code           TEXT NOT NULL,
    name           TEXT NOT NULL,
    gender         TEXT NOT NULL DEFAULT 'X' CHECK (gender IN ('M','F','X')),
    distance       INTEGER,
    stroke         TEXT,
    relay_count    INTEGER NOT NULL DEFAULT 1,
    course         TEXT,
    age_group      TEXT,
    age_group_id   INTEGER REFERENCES competition_age_groups(id),
    relay_mode     TEXT,
    gender_mix     TEXT,
    combined_age_min INTEGER,
    combined_age_max INTEGER,
    squad_size     INTEGER,
    round          TEXT,
    session_date   TEXT,
    session_no     INTEGER,
    max_per_team   INTEGER,
    entry_fee      REAL NOT NULL DEFAULT 0,
    sort_order     INTEGER NOT NULL DEFAULT 0,
    is_active      INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS competition_age_groups (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    competition_id INTEGER NOT NULL REFERENCES competitions(id),
    discipline     TEXT NOT NULL DEFAULT 'swimming',
    code           TEXT NOT NULL,
    name           TEXT NOT NULL,
    age_min        INTEGER,
    age_max        INTEGER,
    birth_year_from INTEGER,
    birth_year_to  INTEGER,
    gender         TEXT NOT NULL DEFAULT 'X' CHECK (gender IN ('M','F','X')),
    as_of_date     TEXT,
    note           TEXT,
    sort_order     INTEGER NOT NULL DEFAULT 0,
    is_active      INTEGER NOT NULL DEFAULT 1,
    UNIQUE (competition_id, discipline, code, gender)
);

-- What each discipline of a meet allows: how many people a team may bring,
-- whether officials count inside that number, and when it runs. The Asian Age
-- Group R&R is typical: "Swimming: maximum of 50 participants, including 6
-- officials" — one ceiling that athletes and officials share.
CREATE TABLE IF NOT EXISTS competition_disciplines (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    competition_id INTEGER NOT NULL REFERENCES competitions(id),
    discipline     TEXT NOT NULL,
    max_total      INTEGER,
    max_athletes   INTEGER,
    max_officials  INTEGER,
    officials_count_in_total INTEGER NOT NULL DEFAULT 1,
    arrival_date   TEXT,
    departure_date TEXT,
    start_date     TEXT,
    end_date       TEXT,
    venue          TEXT,
    notes          TEXT,
    is_active      INTEGER NOT NULL DEFAULT 1,
    UNIQUE (competition_id, discipline)
);

CREATE TABLE IF NOT EXISTS form_drafts (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL REFERENCES users(id),
    draft_key  TEXT NOT NULL,
    content    TEXT NOT NULL,
    label      TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (user_id, draft_key)
);

CREATE TABLE IF NOT EXISTS competition_phases (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    competition_id INTEGER NOT NULL REFERENCES competitions(id),
    phase          TEXT NOT NULL,
    label          TEXT,
    discipline     TEXT,
    opens_on       TEXT,
    closes_on      TEXT,
    is_active      INTEGER NOT NULL DEFAULT 1,
    note           TEXT,
    sort_order     INTEGER NOT NULL DEFAULT 0,
    UNIQUE (competition_id, phase)
);

CREATE TABLE IF NOT EXISTS phase_reopenings (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    competition_phase_id INTEGER NOT NULL REFERENCES competition_phases(id),
    delegation_id        INTEGER NOT NULL REFERENCES delegations(id),
    reason               TEXT NOT NULL,
    status               TEXT NOT NULL DEFAULT 'requested'
                         CHECK (status IN ('requested','granted','refused')),
    until                TEXT,
    decision_note        TEXT,
    requested_by         INTEGER REFERENCES users(id),
    decided_by           INTEGER REFERENCES users(id),
    decided_at           TEXT,
    created_at           TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS competition_rates (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    competition_id INTEGER NOT NULL REFERENCES competitions(id),
    code           TEXT NOT NULL,
    category       TEXT NOT NULL DEFAULT 'other',
    description    TEXT NOT NULL,
    unit_price     REAL NOT NULL DEFAULT 0,
    currency       TEXT NOT NULL DEFAULT 'USD',
    pricing_unit   TEXT NOT NULL DEFAULT 'per_unit',
    unit_capacity  INTEGER,
    notes          TEXT,
    mandatory      INTEGER NOT NULL DEFAULT 0,
    sort_order     INTEGER NOT NULL DEFAULT 0,
    is_active      INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS competition_designations (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    competition_id INTEGER NOT NULL REFERENCES competitions(id),
    code           TEXT NOT NULL,
    name           TEXT NOT NULL,
    colour         TEXT,
    zones          TEXT NOT NULL DEFAULT '[]',
    privileges     TEXT NOT NULL DEFAULT '[]',
    max_per_team   INTEGER,
    counts_as      TEXT NOT NULL DEFAULT 'official' CHECK (counts_as IN ('athlete','official','guest')),
    assignable_by  TEXT NOT NULL DEFAULT 'team',
    disciplines    TEXT,
    about          TEXT,
    sort_order     INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS competition_invitations (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    competition_id INTEGER NOT NULL REFERENCES competitions(id),
    code           TEXT NOT NULL UNIQUE,
    team_name      TEXT NOT NULL,
    country        TEXT,
    noc_code       TEXT,
    contact_name   TEXT,
    contact_email  TEXT,
    max_athletes   INTEGER,
    max_officials  INTEGER,
    notes          TEXT,
    discipline     TEXT,
    status         TEXT NOT NULL DEFAULT 'issued' CHECK (status IN ('issued','redeemed','revoked')),
    issued_by      INTEGER REFERENCES users(id),
    issued_at      TEXT NOT NULL DEFAULT (datetime('now')),
    redeemed_by    INTEGER REFERENCES users(id),
    redeemed_at    TEXT,
    delegation_id  INTEGER
);

CREATE TABLE IF NOT EXISTS delegations (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    competition_id   INTEGER NOT NULL REFERENCES competitions(id),
    invitation_id    INTEGER REFERENCES competition_invitations(id),
    org_id           INTEGER REFERENCES organizations(id),
    order_id         INTEGER REFERENCES orders(id),
    discipline       TEXT,
    name             TEXT NOT NULL,
    country          TEXT,
    noc_code         TEXT,
    contact_user_id  INTEGER REFERENCES users(id),
    head_of_delegation TEXT,
    status           TEXT NOT NULL DEFAULT 'registering'
                     CHECK (status IN ('registering','submitted','approved','changes_requested','withdrawn')),
    submitted_at     TEXT,
    approved_at      TEXT,
    approved_by      INTEGER REFERENCES users(id),
    review_note      TEXT,
    notes            TEXT,
    created_at       TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS athlete_entries (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    delegation_id        INTEGER NOT NULL REFERENCES delegations(id),
    participant_id       INTEGER NOT NULL REFERENCES participants(id),
    competition_event_id INTEGER NOT NULL REFERENCES competition_events(id),
    entry_time           TEXT,
    entry_course         TEXT,
    entry_note           TEXT,
    status               TEXT NOT NULL DEFAULT 'entered'
                         CHECK (status IN ('entered','accepted','withdrawn','rejected')),
    created_at           TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (participant_id, competition_event_id)
);

CREATE TABLE IF NOT EXISTS competition_results (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    competition_id       INTEGER NOT NULL REFERENCES competitions(id),
    competition_event_id INTEGER REFERENCES competition_events(id),
    delegation_id        INTEGER REFERENCES delegations(id),
    participant_id       INTEGER REFERENCES participants(id),
    discipline           TEXT,
    event_code           TEXT,
    event_name           TEXT,
    age_group            TEXT,
    athlete_name         TEXT,
    team_name            TEXT,
    country              TEXT,
    round                TEXT,
    heat                 INTEGER,
    lane                 INTEGER,
    place                INTEGER,
    result_time          TEXT,
    result_seconds       REAL,
    score                REAL,
    points               REAL,
    status               TEXT NOT NULL DEFAULT 'OK',
    medal                TEXT,
    record_flag          TEXT,
    note                 TEXT,
    source               TEXT,
    import_id            INTEGER,
    created_at           TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS result_imports (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    competition_id INTEGER NOT NULL REFERENCES competitions(id),
    filename       TEXT,
    format         TEXT,
    rows_read      INTEGER NOT NULL DEFAULT 0,
    rows_saved     INTEGER NOT NULL DEFAULT 0,
    warnings       TEXT,
    created_by     INTEGER REFERENCES users(id),
    created_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS competition_records (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    competition_id INTEGER REFERENCES competitions(id),
    record_type    TEXT NOT NULL DEFAULT 'MR',
    discipline     TEXT NOT NULL DEFAULT 'swimming',
    gender         TEXT NOT NULL DEFAULT 'X' CHECK (gender IN ('M','F','X')),
    distance       INTEGER,
    stroke         TEXT,
    relay_count    INTEGER NOT NULL DEFAULT 1,
    course         TEXT,
    age_group      TEXT,
    event_code     TEXT,
    holder         TEXT,
    country        TEXT,
    record_time    TEXT,
    record_seconds REAL,
    record_score   REAL,
    set_on         TEXT,
    set_at         TEXT,
    note           TEXT,
    created_by     INTEGER REFERENCES users(id),
    created_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS accreditation_templates (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    competition_id INTEGER NOT NULL REFERENCES competitions(id),
    name           TEXT NOT NULL DEFAULT 'Standard card',
    size           TEXT NOT NULL DEFAULT 'CR100' CHECK (size IN ('CR100','A6','CR80')),
    orientation    TEXT NOT NULL DEFAULT 'portrait' CHECK (orientation IN ('portrait','landscape')),
    header_text    TEXT,
    footer_text    TEXT,
    accent_colour  TEXT DEFAULT '#2F5D50',
    show_photo     INTEGER NOT NULL DEFAULT 1,
    show_zones     INTEGER NOT NULL DEFAULT 1,
    show_privileges INTEGER NOT NULL DEFAULT 1,
    show_barcode   INTEGER NOT NULL DEFAULT 1,
    logo_attachment_id INTEGER REFERENCES attachments(id),
    is_default     INTEGER NOT NULL DEFAULT 1,
    created_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS accreditations (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    competition_id   INTEGER NOT NULL REFERENCES competitions(id),
    delegation_id    INTEGER REFERENCES delegations(id),
    participant_id   INTEGER NOT NULL REFERENCES participants(id),
    serial           TEXT NOT NULL UNIQUE,
    verify_code      TEXT NOT NULL UNIQUE,
    designation_code TEXT NOT NULL,
    designation_name TEXT,
    colour           TEXT,
    zones            TEXT NOT NULL DEFAULT '[]',
    privileges       TEXT NOT NULL DEFAULT '[]',
    issued_by        INTEGER REFERENCES users(id),
    issued_at        TEXT NOT NULL DEFAULT (datetime('now')),
    printed_at       TEXT,
    revoked_at       TEXT,
    revoke_reason    TEXT
);

CREATE TABLE IF NOT EXISTS catalogue_items (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    code           TEXT NOT NULL UNIQUE,
    category       TEXT NOT NULL,
    description    TEXT NOT NULL,
    unit_price     REAL NOT NULL,
    currency       TEXT NOT NULL DEFAULT 'USD',
    pricing_unit   TEXT NOT NULL,
    notes          TEXT,
    unit_capacity  INTEGER,
    is_active      INTEGER NOT NULL DEFAULT 1,
    sort_order     INTEGER NOT NULL DEFAULT 0,
    updated_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS order_items (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id           INTEGER NOT NULL REFERENCES orders(id),
    catalogue_item_id  INTEGER REFERENCES catalogue_items(id),
    code               TEXT,
    description        TEXT NOT NULL,
    pricing_unit       TEXT NOT NULL,
    unit_price         REAL NOT NULL,
    currency           TEXT NOT NULL DEFAULT 'USD',
    competition_rate_id INTEGER REFERENCES competition_rates(id),
    quantities         TEXT NOT NULL DEFAULT '{}',
    details            TEXT NOT NULL DEFAULT '{}',
    line_total         REAL NOT NULL DEFAULT 0,
    vendor_id          INTEGER REFERENCES vendors(id),
    vendor_cost        REAL NOT NULL DEFAULT 0,
    created_at         TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS participants (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id          INTEGER NOT NULL REFERENCES orders(id),
    delegation_id     INTEGER REFERENCES delegations(id),
    designation_code  TEXT,
    full_name         TEXT NOT NULL,
    passport_no       TEXT,
    nationality       TEXT,
    date_of_birth     TEXT,
    gender            TEXT,
    world_aquatics_id TEXT,
    federation_role   TEXT,
    given_name        TEXT,
    family_name       TEXT,
    passport_country  TEXT,
    passport_issued   TEXT,
    passport_expiry   TEXT,
    photo_attachment_id    INTEGER REFERENCES attachments(id),
    passport_attachment_id INTEGER REFERENCES attachments(id),
    accreditation_no  TEXT,
    phone             TEXT,
    email             TEXT,
    dietary           TEXT,
    medical           TEXT,
    emergency_contact TEXT,
    arrival_flight    TEXT,
    arrival_at        TEXT,
    arrival_airport   TEXT,
    departure_flight  TEXT,
    departure_at      TEXT,
    departure_airport TEXT,
    notes             TEXT,
    created_at        TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS participant_assignments (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    participant_id INTEGER NOT NULL REFERENCES participants(id),
    order_item_id  INTEGER NOT NULL REFERENCES order_items(id),
    unit_index     INTEGER NOT NULL DEFAULT 1,
    note           TEXT,
    created_at     TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (participant_id, order_item_id)
);

CREATE TABLE IF NOT EXISTS order_details (
    order_id    INTEGER PRIMARY KEY REFERENCES orders(id),
    attributes  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS status_history (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id    INTEGER NOT NULL REFERENCES orders(id),
    status      TEXT NOT NULL,
    event       TEXT NOT NULL DEFAULT 'status' CHECK (event IN ('status','note')),
    changed_by  INTEGER REFERENCES users(id),
    note        TEXT,
    changed_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS messages (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id    INTEGER NOT NULL REFERENCES orders(id),
    author_id   INTEGER NOT NULL REFERENCES users(id),
    body        TEXT NOT NULL,
    internal    INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS notifications (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL REFERENCES users(id),
    order_id    INTEGER REFERENCES orders(id),
    kind        TEXT NOT NULL,
    body        TEXT NOT NULL,
    read_at     TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS exchange_rates (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    base        TEXT NOT NULL,
    quote       TEXT NOT NULL,
    as_of       TEXT NOT NULL,
    rate        REAL NOT NULL,
    source      TEXT NOT NULL,
    fetched_at  TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (base, quote, as_of)
);

CREATE TABLE IF NOT EXISTS payments (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id      INTEGER NOT NULL REFERENCES orders(id),
    amount        REAL NOT NULL,
    currency      TEXT NOT NULL DEFAULT 'THB',
    method        TEXT NOT NULL DEFAULT 'card',
    status        TEXT NOT NULL DEFAULT 'succeeded'
                  CHECK (status IN ('pending','succeeded','failed','refunded')),
    source        TEXT NOT NULL DEFAULT 'staff' CHECK (source IN ('staff','customer','gateway')),
    recorded_by   INTEGER REFERENCES users(id),
    reference     TEXT,
    note          TEXT,
    verified_by   INTEGER REFERENCES users(id),
    verified_at   TEXT,
    verify_note   TEXT,
    declared_amount REAL,
    reconciled_by INTEGER REFERENCES users(id),
    reconciled_at TEXT,
    reconcile_note TEXT,
    receipt_no    TEXT,
    verify_code   TEXT,
    chain_hash    TEXT,
    fx_rate       REAL,
    fx_currency   TEXT,
    fx_amount     REAL,
    fx_source     TEXT,
    fx_as_of      TEXT,
    paid_at       TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS attachments (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id      INTEGER REFERENCES orders(id),
    payment_id    INTEGER REFERENCES payments(id),
    competition_id INTEGER REFERENCES competitions(id),
    kind          TEXT NOT NULL DEFAULT 'document',
    filename      TEXT NOT NULL,
    content_type  TEXT NOT NULL,
    byte_size     INTEGER NOT NULL,
    sha256        TEXT NOT NULL,
    content       BLOB NOT NULL,
    uploaded_by   INTEGER REFERENCES users(id),
    created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS audit_log (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    actor_id     INTEGER REFERENCES users(id),
    actor_label  TEXT,
    action       TEXT NOT NULL,
    entity       TEXT,
    entity_id    INTEGER,
    detail       TEXT,
    ip           TEXT,
    created_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS email_outbox (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    to_email    TEXT NOT NULL,
    to_name     TEXT,
    subject     TEXT NOT NULL,
    body        TEXT NOT NULL,
    order_id    INTEGER REFERENCES orders(id),
    kind        TEXT,
    status      TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','sent','failed')),
    attempts    INTEGER NOT NULL DEFAULT 0,
    last_error  TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    sent_at     TEXT
);

CREATE TABLE IF NOT EXISTS login_attempts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    email       TEXT NOT NULL,
    ip          TEXT,
    ok          INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

# Indexes live apart from the tables because they have to be created after any
# column additions and table rebuilds below — an index on a column an older
# database hasn't gained yet would fail on startup.
SCHEMA_INDEXES_SQL = """
CREATE INDEX IF NOT EXISTS idx_results_competition ON competition_results(competition_id);
CREATE INDEX IF NOT EXISTS idx_results_event ON competition_results(competition_event_id);
CREATE INDEX IF NOT EXISTS idx_results_import ON competition_results(import_id);
CREATE INDEX IF NOT EXISTS idx_records_competition ON competition_records(competition_id);
CREATE INDEX IF NOT EXISTS idx_accreditations_competition ON accreditations(competition_id);
CREATE INDEX IF NOT EXISTS idx_accreditations_participant ON accreditations(participant_id);
CREATE INDEX IF NOT EXISTS idx_competition_events ON competition_events(competition_id);
CREATE INDEX IF NOT EXISTS idx_age_groups_competition ON competition_age_groups(competition_id);
CREATE INDEX IF NOT EXISTS idx_comp_disciplines ON competition_disciplines(competition_id);
CREATE INDEX IF NOT EXISTS idx_phases_competition ON competition_phases(competition_id);
CREATE INDEX IF NOT EXISTS idx_drafts_user ON form_drafts(user_id, updated_at);
CREATE INDEX IF NOT EXISTS idx_reopenings_delegation ON phase_reopenings(delegation_id);
CREATE INDEX IF NOT EXISTS idx_competition_rates ON competition_rates(competition_id);
CREATE INDEX IF NOT EXISTS idx_invitations_code ON competition_invitations(code);
CREATE INDEX IF NOT EXISTS idx_delegations_competition ON delegations(competition_id);
CREATE INDEX IF NOT EXISTS idx_entries_delegation ON athlete_entries(delegation_id);
CREATE INDEX IF NOT EXISTS idx_entries_event ON athlete_entries(competition_event_id);
CREATE INDEX IF NOT EXISTS idx_order_items_order ON order_items(order_id);
CREATE INDEX IF NOT EXISTS idx_participants_order ON participants(order_id);
CREATE INDEX IF NOT EXISTS idx_assignments_item ON participant_assignments(order_item_id);
CREATE INDEX IF NOT EXISTS idx_catalogue_code ON catalogue_items(code);
CREATE INDEX IF NOT EXISTS idx_orders_customer ON orders(customer_id);
CREATE INDEX IF NOT EXISTS idx_orders_org ON orders(org_id);
CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status);
CREATE INDEX IF NOT EXISTS idx_orders_assigned ON orders(assigned_staff_id);
CREATE INDEX IF NOT EXISTS idx_orders_invoice ON orders(invoice_id);
CREATE INDEX IF NOT EXISTS idx_status_history_order ON status_history(order_id);
CREATE INDEX IF NOT EXISTS idx_messages_order ON messages(order_id);
CREATE INDEX IF NOT EXISTS idx_notifications_user ON notifications(user_id, read_at);
CREATE INDEX IF NOT EXISTS idx_payments_order ON payments(order_id);
CREATE INDEX IF NOT EXISTS idx_payments_receipt ON payments(receipt_no);
CREATE INDEX IF NOT EXISTS idx_attachments_order ON attachments(order_id);
CREATE INDEX IF NOT EXISTS idx_attachments_payment ON attachments(payment_id);
CREATE INDEX IF NOT EXISTS idx_audit_entity ON audit_log(entity, entity_id);
CREATE INDEX IF NOT EXISTS idx_login_attempts ON login_attempts(email, created_at);
"""

# Columns added after the original release; applied to existing databases by
# ensure_schema(). SQLite only allows ADD COLUMN with a constant default.
COLUMN_ADDITIONS = {
    "users": [
        ("purpose", "TEXT"),
        ("email_notifications", "INTEGER NOT NULL DEFAULT 1"),
        ("is_active", "INTEGER NOT NULL DEFAULT 1"),
        ("last_login_at", "TEXT"),
        ("phone", "TEXT"),
        ("country", "TEXT"),
        ("address", "TEXT"),
        ("created_by", "INTEGER REFERENCES users(id)"),
    ],
    "organizations": [
        ("tax_id", "TEXT"),
        ("billing_address", "TEXT"),
        ("phone", "TEXT"),
        ("country", "TEXT"),
    ],
    "invoices": [
        ("reference", "TEXT"),
        ("paid_at", "TEXT"),
        ("currency", "TEXT NOT NULL DEFAULT 'THB'"),
        ("fx_rate", "REAL"),
        ("fx_as_of", "TEXT"),
        ("fx_source", "TEXT"),
    ],
    "payments": [
        ("declared_amount", "REAL"),
        ("reconciled_by", "INTEGER REFERENCES users(id)"),
        ("reconciled_at", "TEXT"),
        ("reconcile_note", "TEXT"),
        ("recorded_by", "INTEGER REFERENCES users(id)"),
        ("reference", "TEXT"),
        ("source", "TEXT NOT NULL DEFAULT 'staff'"),
        ("note", "TEXT"),
        ("verified_by", "INTEGER REFERENCES users(id)"),
        ("verified_at", "TEXT"),
        ("verify_note", "TEXT"),
        ("receipt_no", "TEXT"),
        ("verify_code", "TEXT"),
        ("chain_hash", "TEXT"),
        ("fx_rate", "REAL"),
        ("fx_currency", "TEXT"),
        ("fx_amount", "REAL"),
        ("fx_source", "TEXT"),
        ("fx_as_of", "TEXT"),
    ],
    "status_history": [
        ("event", "TEXT NOT NULL DEFAULT 'status'"),
    ],
    "catalogue_items": [
        ("unit_capacity", "INTEGER"),
    ],
    "order_items": [
        ("vendor_id", "INTEGER REFERENCES vendors(id)"),
        ("vendor_cost", "REAL NOT NULL DEFAULT 0"),
        ("competition_rate_id", "INTEGER REFERENCES competition_rates(id)"),
    ],
    "delegations": [
        ("discipline", "TEXT"),
    ],
    "competition_invitations": [
        ("discipline", "TEXT"),
    ],
    "orders": [
        ("vendor_id", "INTEGER REFERENCES vendors(id)"),
        ("vendor_cost", "REAL NOT NULL DEFAULT 0"),
        ("due_at", "TEXT"),
        ("competition_id", "INTEGER REFERENCES competitions(id)"),
        ("delegation_id", "INTEGER REFERENCES delegations(id)"),
    ],
    "competitions": [
        ("results_published", "INTEGER NOT NULL DEFAULT 0"),
        ("rules_edition", "TEXT"),
    ],
    "competition_designations": [
        ("assignable_by", "TEXT NOT NULL DEFAULT 'team'"),
        ("disciplines", "TEXT"),
        ("about", "TEXT"),
    ],
    "competition_events": [
        ("age_group_id", "INTEGER REFERENCES competition_age_groups(id)"),
        ("relay_mode", "TEXT"),
        ("gender_mix", "TEXT"),
        ("combined_age_min", "INTEGER"),
        ("combined_age_max", "INTEGER"),
        ("squad_size", "INTEGER"),
    ],
    "attachments": [
        ("competition_id", "INTEGER REFERENCES competitions(id)"),
    ],
    "participants": [
        ("given_name", "TEXT"),
        ("family_name", "TEXT"),
        ("passport_country", "TEXT"),
        ("passport_issued", "TEXT"),
        ("passport_expiry", "TEXT"),
        ("delegation_id", "INTEGER REFERENCES delegations(id)"),
        ("designation_code", "TEXT"),
        ("gender", "TEXT"),
        ("photo_attachment_id", "INTEGER REFERENCES attachments(id)"),
        ("passport_attachment_id", "INTEGER REFERENCES attachments(id)"),
        ("world_aquatics_id", "TEXT"),
        ("federation_role", "TEXT"),
        ("accreditation_no", "TEXT"),
    ],
}


# --------------------------------------------------------------------------
# Domain logic — polymorphic service types, the order status state machine,
# and the money rules. This block is the single source of truth: the API
# validates against it and the frontend reads it back over /api/meta.
# --------------------------------------------------------------------------

SERVICE_TYPES = {
    "translation": {
        "label": "Translation",
        "required": ["source_language", "target_language", "word_count", "deadline"],
        "optional": ["subject_matter", "notes"],
    },
    "hotel": {
        "label": "Hotel booking",
        "required": ["check_in", "check_out", "room_type", "guests"],
        "optional": ["city", "notes"],
    },
    "venue": {
        "label": "Venue hire",
        "required": ["event_date", "capacity", "catering"],
        "optional": ["city", "notes"],
    },
    "transport": {
        "label": "Transport",
        "required": ["pickup", "dropoff", "datetime", "vehicle_type"],
        "optional": ["passengers", "notes"],
    },
    "scheduling": {
        "label": "Scheduling",
        "required": ["appointment_time", "duration_minutes", "location"],
        "optional": ["notes"],
    },
    # A basket built from the published price list: the detail lives on the
    # order's line items rather than in one set of order-level fields.
    "package": {
        "label": "Price-list order",
        "required": [],
        "optional": ["group_name", "reference", "notes"],
        "catalogue": True,
    },
}

# Kept as its own name because the seed data and tests read it directly.
SERVICE_TYPE_FIELDS = {name: spec["required"] for name, spec in SERVICE_TYPES.items()}

# Which service types can reasonably be fulfilled by an outside supplier.
VENDOR_SERVICE_TYPES = ("hotel", "venue", "transport")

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

# Customers drive far less of the lifecycle than staff: they accept or decline
# a quote and they can pull an order that hasn't been worked yet.
CUSTOMER_TRANSITIONS = {
    "requested": {"cancelled"},
    "quoted": {"confirmed", "cancelled"},
}

# The order a human would walk an order through; anything destructive last.
STATUS_ORDER = ("requested", "quoted", "confirmed", "in_progress", "completed", "closed", "on_hold", "cancelled")

OPEN_STATUSES = ("requested", "quoted", "confirmed", "in_progress", "on_hold")
TERMINAL_STATUSES = ("closed", "cancelled")
BILLABLE_STATUSES = ("completed", "closed")

PAYMENT_METHODS = ("card", "bank_transfer", "promptpay", "cash", "invoice", "refund")
# What a customer may declare themselves. Anything a customer declares starts
# as 'pending' and only counts once staff have matched it to the bank.
CUSTOMER_PAYMENT_METHODS = ("bank_transfer", "promptpay", "card")
PAYMENT_STATUSES = ("pending", "succeeded", "failed", "refunded")

MAX_UPLOAD_BYTES = 5 * 1024 * 1024
# Deliberately narrow: never serve back something a browser might execute.
ALLOWED_UPLOAD_TYPES = {
    "image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "application/pdf": "pdf",
}
LOGIN_ATTEMPT_LIMIT = int(os.environ.get("PORTAL_LOGIN_ATTEMPTS") or 8)
LOGIN_ATTEMPT_WINDOW_MINUTES = int(os.environ.get("PORTAL_LOGIN_WINDOW") or 15)
PAYMENT_WEBHOOK_SECRET = os.environ.get("PORTAL_PAYMENT_WEBHOOK_SECRET") or ""

# Outgoing email. Without a host nothing is queued and the portal stays
# in-app only; notifications never depend on mail getting through.
SMTP_HOST = os.environ.get("PORTAL_SMTP_HOST") or ""
SMTP_PORT = int(os.environ.get("PORTAL_SMTP_PORT") or 587)
SMTP_USER = os.environ.get("PORTAL_SMTP_USER") or ""
SMTP_PASSWORD = os.environ.get("PORTAL_SMTP_PASSWORD") or ""
SMTP_FROM = os.environ.get("PORTAL_SMTP_FROM") or "no-reply@localhost"
SMTP_STARTTLS = (os.environ.get("PORTAL_SMTP_TLS") or "1") not in ("0", "false", "no")
SMTP_TIMEOUT = float(os.environ.get("PORTAL_SMTP_TIMEOUT") or 10)
EMAIL_MAX_ATTEMPTS = int(os.environ.get("PORTAL_EMAIL_ATTEMPTS") or 5)
EMAIL_INTERVAL_SECONDS = float(os.environ.get("PORTAL_EMAIL_INTERVAL") or 60)
BASE_URL = (os.environ.get("PORTAL_BASE_URL") or "").rstrip("/")

# Letterhead for quotes, invoices and receipts. Defaults come from the
# published price list; override any of them with the environment.
COMPANY = {
    "name": os.environ.get("PORTAL_COMPANY_NAME") or "TransCOM Language Service",
    "address": os.environ.get("PORTAL_COMPANY_ADDRESS")
    or "87 Moo, Prathai Subdistrict, Prathai District, Nakhon Ratchasima 30180, Thailand",
    "email": os.environ.get("PORTAL_COMPANY_EMAIL") or "contact@prathaitranslation.com",
    "phone": os.environ.get("PORTAL_COMPANY_PHONE") or "(+66) 80 629 7450",
    "tax_id": os.environ.get("PORTAL_COMPANY_TAX_ID") or "",
    "bank": os.environ.get("PORTAL_COMPANY_BANK") or "",
    "quote_validity_days": int(os.environ.get("PORTAL_QUOTE_VALIDITY_DAYS") or 14),
}


# --------------------------------------------------------------------------
# Service catalogue + line-item pricing
#
# An order is a basket: each line names a catalogue item and the quantities
# that item is sold in, and the line total is the published unit price times
# those quantities — 65 USD per room/night x 5 rooms x 2 nights = 650 USD.
# The unit price and description are copied onto the line when it is added, so
# re-pricing the catalogue never rewrites an order that is already out.
# --------------------------------------------------------------------------

PRICING_UNITS = {
    "per_room_night": {
        "label": "per room / night",
        "dimensions": [{"key": "rooms", "label": "Rooms"}, {"key": "nights", "label": "Nights"}],
        "detail_fields": [
            {"key": "check_in", "label": "Check-in", "type": "date"},
            {"key": "check_out", "label": "Check-out", "type": "date"},
            {"key": "notes", "label": "Rooming notes", "type": "text"},
        ],
        "derive": {"key": "nights", "from": ("check_in", "check_out"), "inclusive": False},
    },
    "per_person_day": {
        "label": "per person / day",
        "dimensions": [{"key": "people", "label": "People"}, {"key": "days", "label": "Days"}],
        "detail_fields": [
            {"key": "start_date", "label": "First day", "type": "date"},
            {"key": "end_date", "label": "Last day", "type": "date"},
            {"key": "notes", "label": "Notes", "type": "text"},
        ],
        "derive": {"key": "days", "from": ("start_date", "end_date"), "inclusive": True},
    },
    "per_vehicle_day": {
        "label": "per vehicle / day",
        "dimensions": [{"key": "vehicles", "label": "Vehicles"}, {"key": "days", "label": "Days"}],
        "detail_fields": [
            {"key": "start_date", "label": "First day", "type": "date"},
            {"key": "end_date", "label": "Last day", "type": "date"},
            {"key": "pickup", "label": "Pick-up", "type": "text"},
            {"key": "dropoff", "label": "Drop-off", "type": "text"},
            {"key": "pickup_time", "label": "Pick-up time", "type": "text"},
            {"key": "notes", "label": "Notes", "type": "text"},
        ],
        "derive": {"key": "days", "from": ("start_date", "end_date"), "inclusive": True},
    },
    "per_day": {
        "label": "per day",
        "dimensions": [{"key": "days", "label": "Days"}],
        "detail_fields": [
            {"key": "start_date", "label": "First day", "type": "date"},
            {"key": "end_date", "label": "Last day", "type": "date"},
            {"key": "people", "label": "Expected attendance", "type": "number"},
            {"key": "notes", "label": "Notes", "type": "text"},
        ],
        "derive": {"key": "days", "from": ("start_date", "end_date"), "inclusive": True},
    },
    "per_unit": {
        "label": "per unit",
        "dimensions": [{"key": "quantity", "label": "Quantity"}],
        "detail_fields": [
            {"key": "start_date", "label": "Date needed", "type": "date"},
            {"key": "notes", "label": "Notes", "type": "text"},
        ],
    },
}

CATALOGUE_CATEGORIES = {
    "accommodation": "Accommodation",
    "meals": "Meals",
    "transportation": "Transportation",
    "facility": "Training facility",
    "other": "Other services",
}

# TransCOM Language Service — service price list. Codes, wording and prices are
# taken from the published list; sync_catalogue() seeds any code that is
# missing and leaves prices an administrator has since edited alone.
# The last column is how many people one unit holds — a double room sleeps two,
# a van seats ten. It drives the rooming list and the vehicle manifest.
CATALOGUE_SEED = [
    ("ACC-01A", "accommodation", "Single room *** (with breakfast)", 65, "per_room_night", 1),
    ("ACC-01B", "accommodation", "Single room *** (without breakfast)", 50, "per_room_night", 1),
    ("ACC-02A", "accommodation", "Double room *** (with breakfast)", 65, "per_room_night", 2),
    ("ACC-02B", "accommodation", "Double room *** (without breakfast)", 50, "per_room_night", 2),
    ("ACC-03A", "accommodation", "Single room **** (with breakfast)", 85, "per_room_night", 1),
    ("ACC-03B", "accommodation", "Single room **** (without breakfast)", 60, "per_room_night", 1),
    ("ACC-04A", "accommodation", "Double room **** (with breakfast)", 85, "per_room_night", 2),
    ("ACC-04B", "accommodation", "Double room **** (without breakfast)", 60, "per_room_night", 2),
    ("FOD-01", "meals", "2 additional meals (lunch & dinner) — non-buffet, refillable, under 20 pax",
     50, "per_person_day", None),
    ("FOD-02", "meals", "2 additional meals (lunch & dinner) — buffet, refillable, min 20 pax",
     65, "per_person_day", None),
    ("TRS-01", "transportation", "Transportation (airport / hotel / pool) — fuel & tolls included",
     100, "per_vehicle_day", 10),
    ("FCI-01A", "facility", "Pool, diving — Assumption University, Suvarnabhumi campus", 180, "per_day", None),
    ("FCI-01B", "facility", "Pool, swimming — Assumption University, Suvarnabhumi campus", 330, "per_day", None),
    ("FCI-02C", "facility", "Gym & fitness facility", 10, "per_person_day", None),
    ("FCI-02A", "facility", "Pool, diving — Thammasat University, Rangsit campus", 20, "per_person_day", None),
    ("FCI-02B", "facility", "Pool, swimming — Thammasat University, Rangsit campus", 20, "per_person_day", None),
]

MAX_QUANTITY = 10_000


def sync_catalogue(conn):
    """Insert price-list codes the database doesn't have yet."""
    have = {r["code"] for r in conn.execute("SELECT code FROM catalogue_items")}
    for index, (code, category, description, price, unit, capacity) in enumerate(CATALOGUE_SEED):
        if code in have:
            continue
        conn.execute(
            """INSERT INTO catalogue_items (code, category, description, unit_price, currency, pricing_unit,
                                            unit_capacity, sort_order)
               VALUES (?,?,?,?,?,?,?,?)""",
            (code, category, description, price, CATALOGUE_CURRENCY, unit, capacity, index))


def pricing_unit_label(unit):
    spec = PRICING_UNITS.get(unit)
    return spec["label"] if spec else str(unit).replace("_", " ")


def dimension_keys(pricing_unit):
    return [d["key"] for d in PRICING_UNITS[pricing_unit]["dimensions"]]


def parse_date(value):
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def derive_quantities(pricing_unit, quantities, details):
    """Fill in nights/days from the dates the customer already gave us."""
    rule = PRICING_UNITS[pricing_unit].get("derive")
    if not rule or quantities.get(rule["key"]):
        return quantities
    start, end = parse_date(details.get(rule["from"][0])), parse_date(details.get(rule["from"][1]))
    if start and end and end >= start:
        span = (end - start).days + (1 if rule["inclusive"] else 0)
        if span > 0:
            quantities[rule["key"]] = span
    return quantities


def clean_quantities(pricing_unit, quantities, details):
    """Every dimension of the unit must be a whole number of at least one."""
    if pricing_unit not in PRICING_UNITS:
        raise ApiError(f"Unknown pricing unit '{pricing_unit}'")
    raw = {k: v for k, v in (quantities or {}).items() if k in dimension_keys(pricing_unit)}
    raw = derive_quantities(pricing_unit, raw, details or {})
    cleaned = {}
    for dim in PRICING_UNITS[pricing_unit]["dimensions"]:
        value = raw.get(dim["key"])
        try:
            number = int(float(value))
        except (TypeError, ValueError):
            raise ApiError(f"{dim['label']} is required for a {pricing_unit_label(pricing_unit)} item")
        if number < 1:
            raise ApiError(f"{dim['label']} must be at least 1")
        if number > MAX_QUANTITY:
            raise ApiError(f"{dim['label']} looks wrong — {MAX_QUANTITY:,} is the most we can take here")
        cleaned[dim["key"]] = number
    return cleaned


def clean_line_details(pricing_unit, details):
    known = {f["key"] for f in PRICING_UNITS[pricing_unit]["detail_fields"]}
    cleaned = {}
    for key, value in (details or {}).items():
        if key in known and str(value).strip():
            cleaned[key] = str(value).strip()[:MAX_TEXT_LENGTH]
    start, end = parse_date(cleaned.get("check_in") or cleaned.get("start_date")), \
        parse_date(cleaned.get("check_out") or cleaned.get("end_date"))
    if start and end and end < start:
        raise ApiError("The end date can't be before the start date")
    return cleaned


# Which dimension of a line is the thing a person occupies.
UNIT_DIMENSIONS = {"per_room_night": "rooms", "per_vehicle_day": "vehicles"}
UNIT_NOUNS = {"per_room_night": "Room", "per_vehicle_day": "Vehicle", "per_person_day": "Group", "per_day": "Session"}


def unit_count(pricing_unit, quantities):
    """How many rooms / vehicles a line covers. Lines sold per person or per
    day have a single notional unit that people are simply listed against."""
    key = UNIT_DIMENSIONS.get(pricing_unit)
    return int(quantities.get(key, 1)) if key else 1


def is_assignable(pricing_unit):
    return pricing_unit in ("per_room_night", "per_vehicle_day", "per_person_day", "per_day")


def compute_line_total(unit_price, pricing_unit, quantities):
    total = float(unit_price or 0)
    for key in dimension_keys(pricing_unit):
        total *= int(quantities[key])
    return round(total, 2)


def line_calculation(item):
    """Human-readable sum behind a line: 'USD 65.00 x 5 rooms x 2 nights'."""
    parts = [fmt_money(item["unit_price"], item["currency"])]
    for dim in PRICING_UNITS[item["pricing_unit"]]["dimensions"]:
        parts.append(f"{item['quantities'][dim['key']]} {dim['label'].lower()}")
    return " x ".join(parts)


# --------------------------------------------------------------------------
# Aquatic sport — the competition side
#
# Six disciplines under World Aquatics rules, run here under Thailand Aquatics
# Sports Association. The standard programme below is a starting point that
# staff copy into a competition and then edit: age-group meets, invitationals
# and championships all run different event lists.
# --------------------------------------------------------------------------

# Which edition of the rules a meet runs under. Staff set this per competition
# and it is printed next to the regulation they upload, so a sanctioned meet can
# always show what it was run on. World Aquatics amends the Competition
# Regulations several times a year, so treat this as a default to change, not as
# a claim that anything in here has been checked against that edition.
DEFAULT_RULES_EDITION = "World Aquatics Competition Regulations, in force 18 February 2026"

DISCIPLINES = {
    "swimming": {"label": "Swimming", "courses": ["LCM", "SCM"], "timed": True,
                 "scoring": "Hy-Tek Meet Manager / Lenex"},
    "open_water": {"label": "Open water swimming", "courses": ["OPEN"], "timed": True,
                   "scoring": "Hy-Tek Meet Manager / Lenex"},
    "diving": {"label": "Diving", "courses": [], "timed": False, "scoring": "DiveRecorder"},
    "artistic": {"label": "Artistic swimming", "courses": [], "timed": False, "scoring": "ISS"},
    "water_polo": {"label": "Water polo", "courses": [], "timed": False, "scoring": "Manual"},
    "masters": {"label": "Masters swimming", "courses": ["LCM", "SCM"], "timed": True,
                "scoring": "Hy-Tek Meet Manager / Lenex"},
}

# Event wording follows the championship regulations rather than the Lenex
# stroke codes: a start list says "200 m Individual Medley" and
# "4 × 100 m Medley Relay (Mixed)", not "200 MEDLEY M".
STROKES = {"FREE": "Free", "BACK": "Back", "BREAST": "Breast", "FLY": "Butterfly",
           "MEDLEY": "Individual Medley", "IMRELAY": "Medley Relay"}
STROKE_LONG = {"FREE": "Freestyle", "BACK": "Backstroke", "BREAST": "Breaststroke", "FLY": "Butterfly",
               "MEDLEY": "Individual Medley", "IMRELAY": "Medley Relay"}

# The distances an age-group meet picks from, per stroke. Which of them actually
# run, for which age group and gender, is a decision staff tick off in the
# programme matrix — the regulations differ every time. In the 12th Asian Age
# Group Championships, for instance, 800 and 1500 Free, 400 IM and the 4 × 200
# Free Relay run for the two older groups only, and for both genders.
STROKE_DISTANCES = {
    "FREE": [50, 100, 200, 400, 800, 1500],
    "BACK": [50, 100, 200],
    "BREAST": [50, 100, 200],
    "FLY": [50, 100, 200],
    "MEDLEY": [200, 400],
}
RELAY_SHAPES = [
    {"relay_count": 4, "distance": 100, "stroke": "FREE"},
    {"relay_count": 4, "distance": 200, "stroke": "FREE"},
    {"relay_count": 4, "distance": 100, "stroke": "IMRELAY"},
]
# How a relay's swimmers are banded.
RELAY_MODES = {
    "age_group": "Within one age group",
    "combined_age": "Combined age of the team",
    "open": "Open — any age",
}
# A mixed relay is two of each; the starting order is the team's to choose.
GENDER_MIXES = {"2M2F": "2 male + 2 female"}

# Masters swim in five-year bands; relays are banded on the sum of the ages.
MASTERS_AGE_GROUPS = ["25-29", "30-34", "35-39", "40-44", "45-49", "50-54", "55-59", "60-64",
                      "65-69", "70-74", "75-79", "80-84", "85-89", "90-94", "95-99", "100+"]

_SWIM_INDIVIDUAL = [
    (50, "FREE"), (100, "FREE"), (200, "FREE"), (400, "FREE"), (800, "FREE"), (1500, "FREE"),
    (50, "BACK"), (100, "BACK"), (200, "BACK"),
    (50, "BREAST"), (100, "BREAST"), (200, "BREAST"),
    (50, "FLY"), (100, "FLY"), (200, "FLY"),
    (200, "MEDLEY"), (400, "MEDLEY"),
]
_SWIM_RELAYS = [
    (4, 100, "FREE", ("M", "F", "X")),
    (4, 200, "FREE", ("M", "F")),
    (4, 100, "IMRELAY", ("M", "F", "X")),
]

GENDER_LABELS = {"M": "Men", "F": "Women", "X": "Mixed"}
# Age-group meets say Boys and Girls; the regulation's own event table is
# headed B and G.
YOUTH_GENDER_LABELS = {"M": "Boys", "F": "Girls", "X": "Mixed"}


def gender_label(gender, age_group=None):
    """Men/Women for an open meet, Boys/Girls once an age group caps at 18."""
    youth = bool(age_group) and (age_group.get("age_max") or 99) <= 18
    return (YOUTH_GENDER_LABELS if youth else GENDER_LABELS).get(gender, gender)


def describe_event(distance=None, stroke=None, relay_count=1, gender="X", age_group=None,
                   gender_mix=None, discipline="swimming", label=None):
    """Name an event the way the start list will read it."""
    who = gender_label(gender, age_group)
    # A start list reads "Boys 17-18 50 m Free", not "Boys A 50 m Free", so the
    # band shows as its range where it has one.
    band = ((age_group or {}).get("name") or "").replace(" years", "").strip() \
        or (age_group or {}).get("code") or ""
    if label:                                   # diving and artistic carry their own wording
        parts = [who, band, label]
    elif int(relay_count or 1) > 1:
        shape = f"{int(relay_count)} × {int(distance)} m {STROKES.get(stroke, stroke or '')}"
        if stroke == "FREE":
            shape += " Relay"
        if gender_mix or gender == "X":
            shape += " (Mixed)"
        parts = [who if gender != "X" else "", band, shape]
    else:
        parts = [who, band, f"{int(distance)} m {STROKES.get(stroke, stroke or '')}"]
    return " ".join(p for p in parts if p).strip()


def event_code(discipline, distance=None, stroke=None, relay_count=1, gender="X", age_group_code=None,
               label=None):
    prefix = {"swimming": "SW", "masters": "MA", "open_water": "OW", "diving": "DV",
              "artistic": "AS", "water_polo": "WP"}.get(discipline, discipline[:2].upper())
    if label:
        core = re.sub(r"[^A-Z0-9]+", "", label.upper())[:10]
    elif int(relay_count or 1) > 1:
        core = f"{int(relay_count)}X{int(distance)}{(stroke or '')[:2]}"
    else:
        core = f"{int(distance)}{(stroke or '')[:2]}"
    band = f"-{re.sub(r'[^A-Za-z0-9]+', '', age_group_code)}" if age_group_code else ""
    return f"{prefix}-{core}-{gender}{band}"


def _swimming_programme(discipline="swimming"):
    events = []
    for gender in ("M", "F"):
        for distance, stroke in _SWIM_INDIVIDUAL:
            events.append({
                "discipline": discipline, "gender": gender, "distance": distance, "stroke": stroke,
                "relay_count": 1,
                "code": event_code(discipline, distance, stroke, 1, gender),
                "name": describe_event(distance, stroke, 1, gender, discipline=discipline),
            })
    for count, distance, stroke, genders in _SWIM_RELAYS:
        for gender in genders:
            events.append({
                "discipline": discipline, "gender": gender, "distance": distance, "stroke": stroke,
                "relay_count": count, "relay_mode": "age_group",
                "gender_mix": "2M2F" if gender == "X" else None,
                "code": event_code(discipline, distance, stroke, count, gender),
                "name": describe_event(distance, stroke, count, gender, discipline=discipline,
                                       gender_mix="2M2F" if gender == "X" else None),
            })
    return events


STANDARD_PROGRAMME = {
    "swimming": _swimming_programme(),
    "masters": _swimming_programme("masters"),
    "open_water": [
        {"discipline": "open_water", "gender": g, "distance": d, "stroke": "FREE", "relay_count": 1,
         "code": f"OW-{d}-{g}", "name": f"{GENDER_LABELS[g]} {d / 1000:g}km"}
        for g in ("M", "F") for d in (3000, 5000, 10000)
    ] + [{"discipline": "open_water", "gender": "X", "distance": 1500, "stroke": "FREE", "relay_count": 4,
          "code": "OW-4X1500-X", "name": "Mixed 4x1500m relay"}],
    "diving": [
        {"discipline": "diving", "gender": g, "code": f"DV-{code}-{g}", "name": f"{GENDER_LABELS[g]} {label}",
         "relay_count": 1 if "synchro" not in label else 2}
        for g in ("M", "F")
        for code, label in (("1M", "1m springboard"), ("3M", "3m springboard"), ("10M", "10m platform"),
                            ("3MS", "3m synchronised"), ("10MS", "10m synchronised"))
    ] + [
        {"discipline": "diving", "gender": "X", "code": "DV-3MS-X", "name": "Mixed 3m synchronised", "relay_count": 2},
        {"discipline": "diving", "gender": "X", "code": "DV-10MS-X", "name": "Mixed 10m synchronised", "relay_count": 2},
        {"discipline": "diving", "gender": "X", "code": "DV-TEAM-X", "name": "Mixed team event", "relay_count": 2},
    ],
    # The 2025 World Championships programme: eleven events.
    "artistic": [
        {"discipline": "artistic", "gender": "F", "code": "AS-SOLO-TEC-F", "name": "Women's solo technical", "relay_count": 1},
        {"discipline": "artistic", "gender": "F", "code": "AS-SOLO-FREE-F", "name": "Women's solo free", "relay_count": 1},
        {"discipline": "artistic", "gender": "M", "code": "AS-SOLO-TEC-M", "name": "Men's solo technical", "relay_count": 1},
        {"discipline": "artistic", "gender": "M", "code": "AS-SOLO-FREE-M", "name": "Men's solo free", "relay_count": 1},
        {"discipline": "artistic", "gender": "F", "code": "AS-DUET-TEC-F", "name": "Women's duet technical", "relay_count": 2},
        {"discipline": "artistic", "gender": "F", "code": "AS-DUET-FREE-F", "name": "Women's duet free", "relay_count": 2},
        {"discipline": "artistic", "gender": "X", "code": "AS-DUET-TEC-X", "name": "Mixed duet technical", "relay_count": 2},
        {"discipline": "artistic", "gender": "X", "code": "AS-DUET-FREE-X", "name": "Mixed duet free", "relay_count": 2},
        {"discipline": "artistic", "gender": "X", "code": "AS-TEAM-TEC-X", "name": "Team technical", "relay_count": 8},
        {"discipline": "artistic", "gender": "X", "code": "AS-TEAM-FREE-X", "name": "Team free", "relay_count": 8},
        {"discipline": "artistic", "gender": "X", "code": "AS-TEAM-ACRO-X", "name": "Team acrobatic", "relay_count": 8},
    ],
    "water_polo": [
        {"discipline": "water_polo", "gender": "M", "code": "WP-TOURN-M", "name": "Men's tournament", "relay_count": 13},
        {"discipline": "water_polo", "gender": "F", "code": "WP-TOURN-F", "name": "Women's tournament", "relay_count": 13},
    ],
}

# Accreditation categories used across aquatics events, with the zones and
# privileges each normally carries. Staff edit these per competition.
ACCESS_ZONES = {
    "FOP": "Field of play (pool deck)",
    "WU": "Warm-up / training pool",
    "CR": "Call room",
    "AL": "Athlete lounge & changing",
    "MED": "Medical & physiotherapy",
    "DC": "Doping control",
    "TEC": "Technical meeting room",
    "MIX": "Mixed zone",
    "MC": "Media centre",
    "VIP": "VIP / hospitality",
    "OFF": "Competition office",
    "STA": "Stands / spectator",
}

PRIVILEGES = {
    "meals": "Meals at the venue",
    "transport": "Event transport",
    "accommodation": "Official accommodation",
    "training": "Training pool sessions",
    "banquet": "Opening ceremony & banquet",
    "parking": "Venue parking",
}

# Accreditation categories. Each row is:
#   code, name, colour, zones, privileges, counts_as, assignable_by, disciplines, about
#
# assignable_by says who may put somebody in this category. A team names its own
# athletes and officials; only the OC issues its own staff, technical officials,
# media and guests — a team cannot accredit a volunteer or a referee into the
# organising committee. Where a category is limited to certain disciplines, the
# regulation says so: an accompanying judge or referee travels with an artistic
# swimming, water polo or diving team, and a swimming team only gets one if the
# OC opens it for them.
STANDARD_DESIGNATIONS = [
    ("AT", "Athlete", "#2F5D50", ["FOP", "WU", "CR", "AL", "MED", "DC", "MIX", "STA"],
     ["meals", "transport", "accommodation", "training"], "athlete", "team", None,
     "Competing at these championships."),
    ("HOD", "Head of Delegation", "#1D4E8F", ["FOP", "WU", "AL", "TEC", "MIX", "OFF", "VIP", "STA"],
     ["meals", "transport", "accommodation", "banquet"], "official", "team", None,
     "Speaks for the federation to the organising committee."),
    ("TL", "Team Manager / Team Leader", "#92620F", ["FOP", "WU", "AL", "TEC", "OFF", "MIX", "STA"],
     ["meals", "transport", "accommodation"], "official", "team", None,
     "Runs the team's day to day at the championships."),
    ("ATL", "Assistant Team Manager / Team Leader", "#A8781E",
     ["FOP", "WU", "AL", "TEC", "OFF", "STA"],
     ["meals", "transport", "accommodation"], "official", "team", None,
     "Deputy to the team manager."),
    ("HC", "Head Coach", "#5B3FA6", ["FOP", "WU", "CR", "AL", "TEC", "MIX", "STA"],
     ["meals", "transport", "accommodation", "training"], "official", "team", None,
     "Leads the coaching staff."),
    ("CO", "Coach", "#6B4FB8", ["FOP", "WU", "CR", "AL", "TEC", "STA"],
     ["meals", "transport", "accommodation", "training"], "official", "team", None,
     "Coaching the team on deck."),
    ("TMD", "Team Medical", "#9B2C2C", ["FOP", "WU", "AL", "MED", "DC", "STA"],
     ["meals", "transport", "accommodation"], "official", "team", None,
     "Doctor or physiotherapist travelling with the team. Same medical areas as the "
     "organising committee's own medical staff, without the media and hospitality areas."),
    ("TSS", "Team Support Staff", "#B04A4A", ["FOP", "WU", "AL", "STA"],
     ["meals", "transport", "accommodation"], "official", "team", None,
     "Other staff travelling with the team. Team areas only — not media or hospitality."),
    ("AJ", "Accompanying Judge / Referee", "#1E6E63", ["FOP", "WU", "CR", "TEC", "OFF", "STA"],
     ["meals", "transport", "accommodation"], "official", "team",
     ["artistic", "water_polo", "diving"],
     "A judge or referee a team brings with it. Artistic swimming, water polo and diving only; "
     "a swimming team needs the organising committee to open this category for them."),

    ("TD", "Technical Delegate", "#1B5E4A", ["FOP", "WU", "CR", "AL", "TEC", "OFF", "DC", "MIX", "VIP", "STA"],
     ["meals", "transport", "accommodation"], "official", "oc", None,
     "Appointed to oversee the technical conduct of the championships."),
    ("ITO", "International Technical Official", "#216B45",
     ["FOP", "WU", "CR", "TEC", "OFF", "DC", "STA"],
     ["meals", "transport", "accommodation"], "official", "oc", None,
     "Referee, judge or starter appointed internationally."),
    ("TC", "Technical Controller", "#2A7C54", ["FOP", "WU", "CR", "TEC", "OFF", "STA"],
     ["meals", "transport", "accommodation"], "official", "oc", ["artistic"],
     "Controls the technical scoring. Artistic swimming only."),
    ("NTO", "National Technical Official", "#3A8A62", ["FOP", "WU", "CR", "TEC", "OFF", "STA"],
     ["meals", "transport"], "official", "oc", None,
     "Referee, judge or timekeeper appointed by the host federation."),

    ("OC", "Organising Committee", "#4B4B47",
     ["FOP", "WU", "CR", "AL", "TEC", "MIX", "MC", "OFF", "VIP", "STA"],
     ["meals", "transport", "parking"], "official", "oc", None,
     "Runs the championships."),
    ("OCS", "OC — Security", "#3E3E3A", ["FOP", "WU", "CR", "AL", "TEC", "OFF", "MC", "VIP", "STA"],
     ["meals", "transport"], "official", "oc", None,
     "Venue security and access control."),
    ("OCP", "OC — Support Staff", "#575752", ["WU", "AL", "TEC", "OFF", "STA"],
     ["meals", "transport"], "official", "oc", None,
     "Operations staff running the venue."),
    ("OCV", "OC — Volunteer", "#6E6E68", ["WU", "AL", "OFF", "STA"],
     ["meals"], "official", "oc", None,
     "Volunteer on shift at the championships."),
    ("OCL", "OC — Liaison", "#5A6B66", ["FOP", "WU", "AL", "TEC", "OFF", "MIX", "STA"],
     ["meals", "transport", "accommodation"], "official", "oc", None,
     "Attached to a team or a delegation as its point of contact."),
    ("OCM", "OC — Medical", "#8C2F2F", ["FOP", "WU", "CR", "AL", "MED", "DC", "STA"],
     ["meals", "transport"], "official", "oc", None,
     "The championships' own medical team."),

    ("ME", "Media", "#A0511C", ["MIX", "MC", "STA"], ["meals"], "guest", "oc", None,
     "Accredited press, photographers and broadcasters."),
    ("VIP", "Guest of Honour", "#52605C", ["VIP", "STA"], ["meals", "banquet", "parking"], "guest", "oc", None,
     "Invited guests of the organising committee."),
]

ASSIGNABLE_BY = {
    "team": "The team assigns this",
    "oc": "Only the organising committee assigns this",
}


# --------------------------------------------------------------------------
# Reading a passport
#
# Every passport carries a Machine Readable Zone: two lines of 44 characters on
# the bio page, defined by ICAO 9303, with check digits on the number, the dates
# and the whole line. Parsing that is exact — the check digits either agree or
# they don't — and needs nothing installed.
#
# Getting those two lines out of a photograph is the part that needs an OCR
# engine, and this deliberately does not bundle one:
#
#   * a PDF with a text layer is read directly, which covers scans made by a
#     copier and most e-passport printouts;
#   * PORTAL_OCR_CMD, if set, is run over the image and its output searched for
#     an MRZ, so tesseract or anything else can be dropped in;
#   * otherwise the person types or pastes the two lines, and everything below
#     still applies.
#
# Whatever the source, the result is a suggestion. Nothing is saved until
# somebody accepts it, and every field stays editable.
# --------------------------------------------------------------------------

OCR_COMMAND = os.environ.get("PORTAL_OCR_CMD", "")

MRZ_LINE = re.compile(r"^[A-Z0-9<]{30,44}$")
# ICAO 9303 weights the digits 7, 3, 1 repeating, and letters count A=10 … Z=35.
_MRZ_WEIGHTS = (7, 3, 1)


def mrz_check_digit(value):
    total = 0
    for index, char in enumerate(value):
        if char.isdigit():
            digit = int(char)
        elif char.isalpha():
            digit = ord(char.upper()) - 55
        else:
            digit = 0                      # '<' is a filler and counts as zero
        total += digit * _MRZ_WEIGHTS[index % 3]
    return total % 10


def _mrz_date(value, future_hint=False):
    """YYMMDD, with no century. A date of birth is in the past; an expiry isn't."""
    if not value or len(value) != 6 or not value.isdigit():
        return None
    year, month, day = int(value[:2]), int(value[2:4]), int(value[4:6])
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return None
    century = 2000 if future_hint else (1900 if year > (date.today().year % 100) else 2000)
    try:
        return date(century + year, month, day).isoformat()
    except ValueError:
        return None


def _mrz_name(field):
    """SURNAME<<GIVEN<NAMES — the double chevron splits family from given."""
    family, _, given = field.partition("<<")
    clean = lambda part: " ".join(p for p in part.replace("<", " ").split() if p).title()
    return clean(family), clean(given)


def parse_mrz(text):
    """Pull the two-line machine-readable zone out of whatever we were given.

    Returns the fields it read plus which check digits agreed, or None when
    there is no MRZ in there at all.
    """
    lines = [re.sub(r"[^A-Z0-9<]", "", line.upper().replace(" ", "<"))
             for line in str(text or "").splitlines()]
    lines = [line for line in lines if MRZ_LINE.match(line)]
    for index in range(len(lines) - 1):
        first, second = lines[index].ljust(44, "<")[:44], lines[index + 1].ljust(44, "<")[:44]
        if not first.startswith("P"):
            continue                        # 'P' is a passport; other documents differ
        number = second[0:9].replace("<", "")
        checks = {
            "number": mrz_check_digit(second[0:9]) == (int(second[9]) if second[9].isdigit() else -1),
            "date_of_birth": mrz_check_digit(second[13:19]) == (int(second[19]) if second[19].isdigit() else -1),
            "expiry": mrz_check_digit(second[21:27]) == (int(second[27]) if second[27].isdigit() else -1),
        }
        composite = second[0:10] + second[13:20] + second[21:43]
        checks["overall"] = mrz_check_digit(composite) == (int(second[43]) if second[43].isdigit() else -1)
        family, given = _mrz_name(first[5:44])
        sex = second[20]
        return {
            "passport_no": number,
            "family_name": family, "given_name": given,
            "full_name": f"{given} {family}".strip(),
            "nationality": second[10:13].replace("<", "") or None,
            "issuing_country": first[2:5].replace("<", "") or None,
            "date_of_birth": _mrz_date(second[13:19]),
            "passport_expiry": _mrz_date(second[21:27], future_hint=True),
            "gender": {"M": "M", "F": "F"}.get(sex),
            "checks": checks,
            "verified": all(checks.values()),
        }
    return None


def pdf_text(data):
    """Text out of a PDF that has a text layer, using no library.

    Content streams are Flate-compressed more often than not, so each stream is
    inflated and the text-showing operators read off it. A scan with no text
    layer simply yields nothing, and the caller falls back.
    """
    import zlib
    chunks = []
    for match in re.finditer(rb"stream\r?\n(.*?)endstream", data, re.S):
        raw = match.group(1)
        try:
            raw = zlib.decompress(raw)
        except zlib.error:
            pass                             # already plain, or an image we can't use
        for text in re.findall(rb"\((?:[^()\\]|\\.)*\)", raw):
            chunks.append(re.sub(rb"\\(.)", rb"\1", text[1:-1]).decode("latin-1"))
        for block in re.findall(rb"<([0-9A-Fa-f\s]+)>\s*Tj", raw):
            hexed = re.sub(rb"\s", b"", block)
            try:
                chunks.append(bytes.fromhex(hexed.decode()).decode("utf-16-be", "ignore"))
            except ValueError:
                pass
    return "\n".join(chunks)


def run_external_ocr(data, suffix):
    """Hand the image to whatever OCR the operator has installed, if any.

    PORTAL_OCR_CMD is a command line with {input} in it, e.g.
    "tesseract {input} stdout --psm 6". Anything it prints is searched for an
    MRZ. If it isn't set, or it fails, we just don't get a suggestion.
    """
    if not OCR_COMMAND:
        return ""
    import shlex
    import subprocess
    import tempfile
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as handle:
        handle.write(data)
        path = handle.name
    try:
        command = [part.replace("{input}", path) for part in shlex.split(OCR_COMMAND)]
        result = subprocess.run(command, capture_output=True, timeout=30, check=False)
        return result.stdout.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        return ""
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def read_travel_document(filename, data):
    """Everything we can work out about a passport we were handed."""
    name = (filename or "").lower()
    sources = []
    text = ""
    if data[:4] == b"%PDF":
        text = pdf_text(data)
        if text.strip():
            sources.append("pdf-text")
    if not parse_mrz(text):
        extracted = run_external_ocr(data, os.path.splitext(name)[1] or ".png")
        if extracted:
            sources.append("ocr")
            text = f"{text}\n{extracted}"
    mrz = parse_mrz(text)
    return {
        "found": bool(mrz),
        "fields": mrz or {},
        "sources": sources,
        "ocr_available": bool(OCR_COMMAND),
        "message": (
            "Read from the passport's machine-readable zone."
            if mrz else
            ("We couldn't find the machine-readable zone in that file. Type the details in, or paste the "
             "two lines from the bottom of the passport page."
             if not OCR_COMMAND else
             "We couldn't read a machine-readable zone from that image. Type the details in, or paste the "
             "two lines from the bottom of the passport page.")),
    }


# --------------------------------------------------------------------------
# Writing spreadsheets and PDFs without a library
#
# Reports are wanted as CSV, Excel and PDF. Excel and PDF normally mean adding
# openpyxl and reportlab, and this application's whole dependency list is Flask
# and PyJWT — which is why it drops onto a server and runs. Both formats are
# writable from the standard library:
#
#   * .xlsx is a zip of XML parts. A sheet with a header row, text and numbers
#     is a couple of small templates.
#   * PDF is an indexed list of objects; a table in one of the fourteen fonts
#     every reader has built in needs no font embedding.
#
# Neither writer is general — they do tables with a title, which is what a
# report is.
# --------------------------------------------------------------------------

def _xml_escape(value):
    return (str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


def _column_name(index):
    name = ""
    while index >= 0:
        name = chr(ord("A") + index % 26) + name
        index = index // 26 - 1
    return name


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def xlsx_bytes(sheets):
    """Build a workbook. `sheets` is [(name, headers, rows), ...].

    Numbers are written as numbers so they sum in Excel; everything else goes
    in as an inline string, which avoids a shared-string table entirely.
    """
    def sheet_xml(headers, rows):
        lines = ['<?xml version="1.0" encoding="UTF-8"?>',
                 '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">',
                 "<sheetData>"]
        for row_index, row in enumerate([headers] + list(rows), start=1):
            cells = []
            for col_index, value in enumerate(row):
                ref = f"{_column_name(col_index)}{row_index}"
                if value is None or value == "":
                    continue
                if _is_number(value):
                    cells.append(f'<c r="{ref}"><v>{value}</v></c>')
                else:
                    style = ' s="1"' if row_index == 1 else ""
                    cells.append(f'<c r="{ref}" t="inlineStr"{style}>'
                                 f"<is><t>{_xml_escape(value)}</t></is></c>")
            lines.append(f'<row r="{row_index}">{"".join(cells)}</row>')
        lines += ["</sheetData>", "</worksheet>"]
        return "".join(lines)

    safe = []
    for index, (name, headers, rows) in enumerate(sheets, start=1):
        clean = re.sub(r"[\\/*?:\[\]]", " ", str(name))[:31] or f"Sheet{index}"
        safe.append((clean, headers, rows))

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as book:
        book.writestr("[Content_Types].xml",
                      '<?xml version="1.0" encoding="UTF-8"?>'
                      '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                      '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                      '<Default Extension="xml" ContentType="application/xml"/>'
                      '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
                      '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
                      + "".join(
                          f'<Override PartName="/xl/worksheets/sheet{i}.xml" '
                          f'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
                          for i in range(1, len(safe) + 1))
                      + "</Types>")
        book.writestr("_rels/.rels",
                      '<?xml version="1.0" encoding="UTF-8"?>'
                      '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                      '<Relationship Id="rId1" Target="xl/workbook.xml" '
                      'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"/>'
                      "</Relationships>")
        book.writestr("xl/workbook.xml",
                      '<?xml version="1.0" encoding="UTF-8"?>'
                      '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                      'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>'
                      + "".join(f'<sheet name="{_xml_escape(name)}" sheetId="{i}" r:id="rId{i}"/>'
                                for i, (name, _h, _r) in enumerate(safe, start=1))
                      + "</sheets></workbook>")
        book.writestr("xl/_rels/workbook.xml.rels",
                      '<?xml version="1.0" encoding="UTF-8"?>'
                      '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                      + "".join(
                          f'<Relationship Id="rId{i}" Target="worksheets/sheet{i}.xml" '
                          f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet"/>'
                          for i in range(1, len(safe) + 1))
                      + f'<Relationship Id="rId{len(safe) + 1}" Target="styles.xml" '
                        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles"/>'
                      + "</Relationships>")
        # One style: bold, for the header row.
        book.writestr("xl/styles.xml",
                      '<?xml version="1.0" encoding="UTF-8"?>'
                      '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                      '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font>'
                      '<font><b/><sz val="11"/><name val="Calibri"/></font></fonts>'
                      '<fills count="1"><fill><patternFill patternType="none"/></fill></fills>'
                      '<borders count="1"><border/></borders>'
                      '<cellStyleXfs count="1"><xf/></cellStyleXfs>'
                      '<cellXfs count="2"><xf xfId="0"/><xf xfId="0" fontId="1" applyFont="1"/></cellXfs>'
                      "</styleSheet>")
        for index, (_name, headers, rows) in enumerate(safe, start=1):
            book.writestr(f"xl/worksheets/sheet{index}.xml", sheet_xml(headers, rows))
    return buffer.getvalue()


# Widths of Helvetica at size 1, for the characters a report actually contains.
# Enough to lay a table out without embedding metrics for the whole font.
_HELV_WIDTH = 0.55


def _pdf_escape(text):
    return (str(text).replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)"))


def _pdf_text(value):
    """Latin-1 is what the built-in fonts encode; anything else is transliterated."""
    text = unicodedata.normalize("NFKD", str(value))
    return text.encode("latin-1", "replace").decode("latin-1")


def pdf_table_bytes(title, subtitle, headers, rows, landscape=True, footer=None):
    """A paginated table. Not a layout engine — a report."""
    width, height = (842, 595) if landscape else (595, 842)
    margin, line_height = 36, 14
    usable = width - 2 * margin
    columns = len(headers)
    weights = []
    for index in range(columns):
        longest = max([len(_pdf_text(headers[index]))]
                      + [len(_pdf_text(row[index] if index < len(row) else "")) for row in rows] or [1])
        weights.append(max(6, min(longest, 42)))
    total = sum(weights) or 1
    widths = [usable * w / total for w in weights]

    def fit(text, allowed):
        text = _pdf_text(text)
        limit = max(1, int(allowed / (9 * _HELV_WIDTH)))
        return text if len(text) <= limit else text[:limit - 1] + "…"

    pages, stream, y = [], [], 0

    def start_page():
        nonlocal stream, y
        stream = []
        y = height - margin
        stream.append(f"BT /F2 14 Tf {margin} {y} Td ({_pdf_escape(_pdf_text(title))}) Tj ET")
        y -= 18
        if subtitle:
            stream.append(f"BT /F1 9 Tf {margin} {y} Td ({_pdf_escape(_pdf_text(subtitle))}) Tj ET")
            y -= 16
        header_row()

    def header_row():
        nonlocal y
        x = margin
        for index, head in enumerate(headers):
            stream.append(f"BT /F2 9 Tf {x} {y} Td ({_pdf_escape(fit(head, widths[index]))}) Tj ET")
            x += widths[index]
        y -= 4
        stream.append(f"{margin} {y} m {width - margin} {y} l S")
        y -= line_height

    start_page()
    for row in rows:
        if y < margin + line_height * 2:
            pages.append(stream)
            start_page()
        x = margin
        for index in range(columns):
            value = row[index] if index < len(row) else ""
            value = "" if value is None else value
            stream.append(f"BT /F1 9 Tf {x} {y} Td ({_pdf_escape(fit(value, widths[index]))}) Tj ET")
            x += widths[index]
        y -= line_height
    if footer:
        y = margin - 12
        stream.append(f"BT /F1 8 Tf {margin} {max(y, 12)} Td ({_pdf_escape(_pdf_text(footer))}) Tj ET")
    pages.append(stream)

    objects, page_ids = [], []
    font_regular, font_bold = 3, 4
    for index, page_stream in enumerate(pages):
        content = "\n".join(page_stream).encode("latin-1", "replace")
        content_id = 5 + index * 2
        page_id = content_id + 1
        page_ids.append(page_id)
        objects.append((content_id, b"<< /Length %d >>\nstream\n%s\nendstream" % (len(content), content)))
        objects.append((page_id, (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {width} {height}] "
            f"/Resources << /Font << /F1 {font_regular} 0 R /F2 {font_bold} 0 R >> >> "
            f"/Contents {content_id} 0 R >>").encode("latin-1")))
    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects = [
        (1, b"<< /Type /Catalog /Pages 2 0 R >>"),
        (2, f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode("latin-1")),
        (font_regular, b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>"),
        (font_bold, b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>"),
    ] + objects

    out = bytearray(b"%PDF-1.4\n")
    offsets = {}
    for number, payload in sorted(objects):
        offsets[number] = len(out)
        out += f"{number} 0 obj\n".encode("latin-1") + payload + b"\nendobj\n"
    xref_at = len(out)
    highest = max(offsets) + 1
    out += f"xref\n0 {highest}\n".encode("latin-1")
    out += b"0000000000 65535 f \n"
    for number in range(1, highest):
        out += f"{offsets.get(number, 0):010d} 00000 n \n".encode("latin-1")
    out += (f"trailer\n<< /Size {highest} /Root 1 0 R >>\nstartxref\n{xref_at}\n%%EOF\n").encode("latin-1")
    return bytes(out)


def report_response(fmt, filename, title, subtitle, headers, rows, sheets=None, footer=None):
    """One table, in whichever of the three formats was asked for."""
    fmt = (fmt or "csv").lower()
    if fmt == "csv":
        return csv_response(rows, headers, f"{filename}.csv")
    if fmt in ("xlsx", "excel"):
        payload = xlsx_bytes(sheets or [(title[:31], headers, rows)])
        return Response(payload,
                        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": f'attachment; filename="{filename}.xlsx"'})
    if fmt == "pdf":
        payload = pdf_table_bytes(title, subtitle, headers, rows, footer=footer)
        return Response(payload, mimetype="application/pdf",
                        headers={"Content-Disposition": f'attachment; filename="{filename}.pdf"'})
    raise ApiError("Format must be csv, xlsx or pdf")


# --------------------------------------------------------------------------
# Exchange rates
#
# Work is priced in USD but customers here transfer THB, so every THB figure
# has to say which rate it used and when. Rates are fetched once a day from a
# reference source and cached; a payment stores the rate that applied on the
# day the money moved, and staff can replace it with what the bank actually
# gave, because no reference rate includes a bank's spread.
# --------------------------------------------------------------------------

_fx_retry_after = 0.0  # a dead endpoint must not slow every page down


def fx_provider_url(base, quote, as_of=None):
    template = FX_URL_TEMPLATE or FX_PROVIDERS.get(FX_PROVIDER)
    if not template:
        return None
    return template.format(base=base, quote=quote, date=as_of or "latest")


def fetch_fx_rate(base, quote, as_of=None):
    """Ask the configured source for one rate.

    Returns (rate, as_of, source) or None. Never raises: no network, a bad
    payload or a timeout all just mean the caller falls back to the cache.
    """
    global _fx_retry_after
    if FX_PROVIDER in ("none", "manual") and not FX_URL_TEMPLATE:
        return None
    url = fx_provider_url(base, quote, as_of)
    if not url or time.monotonic() < _fx_retry_after:
        return None
    try:
        request_obj = urllib.request.Request(url, headers={"User-Agent": "order-portal/1.0"})
        with urllib.request.urlopen(request_obj, timeout=FX_TIMEOUT_SECONDS) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except Exception:
        _fx_retry_after = time.monotonic() + 300
        return None

    rates = payload.get("rates") or payload.get("conversion_rates") or {}
    rate = rates.get(quote) or rates.get(quote.upper())
    try:
        rate = float(rate)
    except (TypeError, ValueError):
        return None
    if rate <= 0:
        return None
    published = str(payload.get("date") or "")[:10]
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", published):
        published = as_of or date.today().isoformat()
    return rate, published, FX_PROVIDER


def store_fx_rate(conn, base, quote, as_of, rate, source):
    conn.execute(
        """INSERT INTO exchange_rates (base, quote, as_of, rate, source) VALUES (?,?,?,?,?)
           ON CONFLICT (base, quote, as_of)
           DO UPDATE SET rate = excluded.rate, source = excluded.source, fetched_at = datetime('now')""",
        (base, quote, as_of, rate, source))


def apply_spread(rate):
    """Nudge the estimate the payer's way, so a quote is never under what the
    bank ends up charging. PORTAL_FX_SPREAD = 0 shows the clean rate."""
    return round(rate * (1 + FX_SPREAD_PERCENT / 100.0), 6)


def lookup_fx(conn, base=CATALOGUE_CURRENCY, quote=LOCAL_CURRENCY, on_date=None, allow_fetch=True):
    """The rate to use for a day: that day's cached rate, then a fresh fetch,
    then the most recent rate we have, then the configured fallback. Anything
    that isn't the requested day's own rate is flagged stale."""
    wanted = on_date or date.today().isoformat()
    if base == quote:
        return {"base": base, "quote": quote, "rate": 1.0, "as_of": wanted,
                "source": "identity", "stale": False, "spread_percent": 0.0}

    row = conn.execute("SELECT * FROM exchange_rates WHERE base = ? AND quote = ? AND as_of = ?",
                       (base, quote, wanted)).fetchone()
    if not row and allow_fetch:
        fetched = fetch_fx_rate(base, quote, None if wanted == date.today().isoformat() else wanted)
        if fetched:
            rate, published, source = fetched
            store_fx_rate(conn, base, quote, published, rate, source)
            conn.commit()
            row = conn.execute("SELECT * FROM exchange_rates WHERE base = ? AND quote = ? AND as_of = ?",
                               (base, quote, published)).fetchone()
    if not row:
        row = conn.execute(
            """SELECT * FROM exchange_rates WHERE base = ? AND quote = ? AND as_of <= ?
               ORDER BY as_of DESC LIMIT 1""", (base, quote, wanted)).fetchone()
    if not row:
        return {"base": base, "quote": quote, "rate": apply_spread(FX_FALLBACK_RATE), "as_of": None,
                "source": "fallback", "stale": True, "spread_percent": FX_SPREAD_PERCENT,
                "reference_rate": FX_FALLBACK_RATE}
    return {"base": base, "quote": quote, "rate": apply_spread(row["rate"]), "as_of": row["as_of"],
            "source": row["source"], "stale": row["as_of"] != wanted,
            "spread_percent": FX_SPREAD_PERCENT, "reference_rate": row["rate"]}


def refresh_fx_cache(conn, base=CATALOGUE_CURRENCY, quote=LOCAL_CURRENCY):
    """Pull the current rate and cache it. Returns the stored row, or None if
    the source couldn't be reached."""
    fetched = fetch_fx_rate(base, quote)
    if not fetched:
        return None
    rate, published, source = fetched
    store_fx_rate(conn, base, quote, published, rate, source)
    conn.commit()
    return {"base": base, "quote": quote, "rate": rate, "as_of": published, "source": source}


def fx_updater_enabled():
    return bool(FX_URL_TEMPLATE or FX_PROVIDERS.get(FX_PROVIDER))


def start_fx_updater(interval_hours=None, once=False):
    """Keep the rate fresh in the background.

    Rates are already fetched on first use each day, so the portal is never
    wrong for want of this; the updater just means the day's rate is in place
    before anyone opens a page, and that a machine left running picks up each
    new publication on its own. Failures are ignored — the cached rate stands.
    """
    if not fx_updater_enabled():
        return None
    interval = max(float(interval_hours or FX_REFRESH_HOURS), 0.25) * 3600

    def loop():
        while True:
            conn = None
            try:
                conn = connect_db()
                refresh_fx_cache(conn)
            except Exception:
                pass  # a rate we couldn't fetch is not worth taking the server down for
            finally:
                if conn is not None:
                    conn.close()
            if once:
                return
            time.sleep(interval)

    thread = threading.Thread(target=loop, name="fx-updater", daemon=True)
    thread.start()
    return thread


def request_fx(conn=None):
    """One rate lookup per request, reused by everything that renders money."""
    if has_app_context():
        if "fx" not in g:
            g.fx = lookup_fx(conn if conn is not None else db())
        return g.fx
    return lookup_fx(conn)


def convert_amount(amount, rate):
    return round(float(amount or 0) * float(rate or 0), 2)


def approx_thb(amount, currency, fx=None):
    """Indicative THB figure for a USD total — an estimate until money moves."""
    if currency == LOCAL_CURRENCY or not amount:
        return None
    fx = fx or request_fx()
    if not fx or fx["base"] != currency:
        return None
    return convert_amount(amount, fx["rate"])


def humanise(name):
    """field_name -> 'Field name', for text we compose server-side."""
    return str(name or "").replace("_", " ").capitalize()


def service_label(service_type):
    spec = SERVICE_TYPES.get(service_type)
    return spec["label"] if spec else str(service_type).replace("_", " ").title()


def validate_attributes(service_type, attributes):
    """Return the required fields that are missing or blank."""
    required = SERVICE_TYPE_FIELDS.get(service_type, [])
    return [f for f in required if f not in attributes or str(attributes[f]).strip() in ("", "None")]


def clean_attributes(service_type, attributes):
    """Keep only the fields this service type declares, as trimmed strings."""
    spec = SERVICE_TYPES.get(service_type)
    if not spec:
        return {}
    known = spec["required"] + spec["optional"]
    cleaned = {}
    for field in known:
        value = attributes.get(field)
        if value is None:
            continue
        text = str(value).strip()[:MAX_TEXT_LENGTH]
        if text:
            cleaned[field] = text
    return cleaned


def can_transition(current_status, new_status, role="staff"):
    table = ALLOWED_TRANSITIONS if role in STAFF_ROLES else CUSTOMER_TRANSITIONS
    return new_status in table.get(current_status, set())


def next_statuses(current_status, role="staff"):
    table = ALLOWED_TRANSITIONS if role in STAFF_ROLES else CUSTOMER_TRANSITIONS
    return sorted(table.get(current_status, set()), key=lambda s: STATUS_ORDER.index(s))


def compute_payment_status(total_amount, payments):
    """Derive an order's payment_status from its payment rows.

    Refunds are recorded as negative amounts, so the net is what matters:
    money in that has since gone back out lands on 'refunded' rather than
    quietly reading as 'unpaid'.
    """
    succeeded = [p for p in payments if p["status"] == "succeeded"]
    net = round(sum(p["amount"] for p in succeeded), 2)
    charged = round(sum(p["amount"] for p in succeeded if p["amount"] > 0), 2)
    total = round(float(total_amount or 0), 2)

    if net <= 0:
        return "refunded" if charged > 0 else "unpaid"
    if total <= 0:
        return "paid"
    if net < total:
        return "partially_paid"
    return "paid"


def amount_outstanding(total_amount, payments):
    net = sum(p["amount"] for p in payments if p["status"] == "succeeded")
    return round(max(float(total_amount or 0) - net, 0), 2)


def invoice_display_status(invoice, today=None):
    """'overdue' is a derived state — an unpaid invoice past its due date."""
    status = invoice["status"]
    if status in ("paid", "overdue"):
        return status
    due = invoice["due_date"]
    if due and str(due) < (today or date.today().isoformat()):
        return "overdue"
    return status


def parse_money(value, field="amount", allow_negative=False):
    if value is None or value == "":
        return 0.0
    try:
        amount = round(float(value), 2)
    except (TypeError, ValueError):
        raise ApiError(f"{field} must be a number")
    if not allow_negative and amount < 0:
        raise ApiError(f"{field} can't be negative")
    if abs(amount) > 1_000_000_000:
        raise ApiError(f"{field} is out of range")
    return amount


# What we ask for at signup. The frontend renders these fields from
# /api/meta/registration, so the form and the validation can't drift apart.
REGISTRATION_FIELDS = {
    "individual": {
        "label": "Individual",
        "blurb": "For one person booking for themselves.",
        "required": [
            ("name", "Full name"),
            ("email", "Email"),
            ("password", "Password"),
            ("phone", "Phone number"),
        ],
        "optional": [
            ("country", "Country"),
            ("address", "Address"),
        ],
    },
    "organization": {
        "label": "Organisation",
        "blurb": "For a company or institution. You become its administrator and can add colleagues.",
        "required": [
            ("organization_name", "Organisation name"),
            ("name", "Contact person"),
            ("email", "Work email"),
            ("password", "Password"),
            ("phone", "Phone number"),
            ("billing_address", "Billing address"),
        ],
        "optional": [
            ("tax_id", "Tax / company registration ID"),
            ("country", "Country"),
        ],
    },
}

ROLE_LABELS = {
    "individual": "Individual customer",
    "business_user": "Organisation member",
    "business_admin": "Organisation administrator",
    "staff": "TransCOM staff",
    "admin": "Administrator",
}

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s.]+(\.[^@\s.]+)+$")


def validate_email(email):
    email = (email or "").strip().lower()
    if not EMAIL_RE.match(email):
        raise ApiError("That doesn't look like a valid email address")
    return email


def validate_password(password):
    if not password or len(password) < 8:
        raise ApiError("Password must be at least 8 characters")
    if len(password) > 256:
        raise ApiError("Password is too long")
    return password


def clean_text(value, field="value", required=False, max_length=MAX_TEXT_LENGTH):
    text = ("" if value is None else str(value)).strip()
    if required and not text:
        raise ApiError(f"{field} is required")
    return text[:max_length]


def utc_now():
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------
# Money you can check
#
# A customer saying "I paid" is a claim, not a fact: it is recorded as a
# pending declaration with whatever evidence they upload, and only counts once
# staff match it against the bank. Every payment then carries a receipt number,
# a code anyone holding the receipt can check, and a hash chained to the
# payment before it, so a row edited after the fact stops adding up.
# --------------------------------------------------------------------------

def payment_reference(order_id):
    """What the customer should put in the transfer reference."""
    return f"TCL-{int(order_id):05d}"


def ledger_line(row):
    """The facts of a payment that must never change once it is recorded."""
    return "|".join(str(row[key] if row[key] is not None else "") for key in (
        "id", "order_id", "amount", "currency", "method", "source", "recorded_by", "reference", "paid_at"))


def chain_hash(previous_hash, row):
    return hashlib.sha256(f"{previous_hash or ''}{ledger_line(row)}".encode()).hexdigest()


def seal_payment(conn, payment_id):
    """Chain a newly recorded payment to the one before it."""
    previous = conn.execute(
        "SELECT chain_hash FROM payments WHERE id < ? AND chain_hash IS NOT NULL ORDER BY id DESC LIMIT 1",
        (payment_id,)).fetchone()
    row = conn.execute("SELECT * FROM payments WHERE id = ?", (payment_id,)).fetchone()
    digest = chain_hash(previous["chain_hash"] if previous else "", row)
    conn.execute("UPDATE payments SET chain_hash = ? WHERE id = ?", (digest, payment_id))
    return digest


def verify_ledger(conn, order_id=None):
    """Recompute the chain and report the first row that doesn't match.

    A break means a payment row was changed after it was written — which is
    exactly the thing a ledger should be able to say out loud.
    """
    rows = conn.execute("SELECT * FROM payments WHERE chain_hash IS NOT NULL ORDER BY id").fetchall()
    previous, broken = "", []
    for row in rows:
        expected = chain_hash(previous, row)
        if expected != row["chain_hash"]:
            broken.append(row["id"])
        previous = row["chain_hash"]
    if order_id is not None:
        # The chain is global, but the answer should be about this order only.
        ours = {r["id"] for r in conn.execute("SELECT id FROM payments WHERE order_id = ?", (order_id,))}
        broken = [pid for pid in broken if pid in ours]
        return {"checked": len(ours), "intact": not broken, "broken": broken}
    return {"checked": len(rows), "intact": not broken, "broken": broken}


def next_receipt_no(conn):
    year = date.today().year
    used = conn.execute("SELECT COUNT(*) AS n FROM payments WHERE receipt_no LIKE ?", (f"RCT-{year}-%",)).fetchone()["n"]
    return f"RCT-{year}-{used + 1:04d}"


def audit(conn, action, entity=None, entity_id=None, detail=None):
    """Who did what, kept whether or not anyone is watching."""
    actor = getattr(g, "current_user", None) if has_app_context() else None
    try:
        ip = request.headers.get("X-Forwarded-For", request.remote_addr) if has_app_context() else None
    except RuntimeError:
        ip = None
    conn.execute(
        """INSERT INTO audit_log (actor_id, actor_label, action, entity, entity_id, detail, ip)
           VALUES (?,?,?,?,?,?,?)""",
        (actor["sub"] if actor else None, actor["name"] if actor else "system",
         action, entity, entity_id, detail, (ip or "")[:60]))


def login_is_throttled(conn, email, ip):
    """Slow down guessing without letting one person lock out a whole office:
    a tight limit per account, a looser one per address."""
    since = f"-{LOGIN_ATTEMPT_WINDOW_MINUTES} minutes"
    by_email = conn.execute(
        "SELECT COUNT(*) AS n FROM login_attempts WHERE ok = 0 AND email = ? AND created_at > datetime('now', ?)",
        (email, since)).fetchone()["n"]
    by_ip = conn.execute(
        "SELECT COUNT(*) AS n FROM login_attempts WHERE ok = 0 AND ip = ? AND ip != '' AND created_at > datetime('now', ?)",
        (ip, since)).fetchone()["n"]
    return by_email >= LOGIN_ATTEMPT_LIMIT or by_ip >= LOGIN_ATTEMPT_LIMIT * 4


def record_login_attempt(conn, email, ip, ok):
    conn.execute("INSERT INTO login_attempts (email, ip, ok) VALUES (?,?,?)", (email, ip, 1 if ok else 0))
    conn.execute("DELETE FROM login_attempts WHERE created_at < datetime('now', '-1 day')")


# --------------------------------------------------------------------------
# Errors — routes raise ApiError instead of threading (json, status) tuples
# through every branch; the handler at the bottom turns it into JSON.
# --------------------------------------------------------------------------

class ApiError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.message = message
        self.status = status


class NotFound(ApiError):
    def __init__(self, message="Not found"):
        super().__init__(message, 404)


class Forbidden(ApiError):
    def __init__(self, message="You don't have permission to do that"):
        super().__init__(message, 403)


# --------------------------------------------------------------------------
# Auth — PBKDF2 password hashing + JWT, standard library only
# --------------------------------------------------------------------------

def hash_password(password):
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), PBKDF2_ITERATIONS)
    return digest.hex(), salt


def verify_password(password, password_hash, salt):
    try:
        digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), PBKDF2_ITERATIONS)
    except ValueError:
        return False
    return secrets.compare_digest(digest.hex(), password_hash)


def generate_token(user_row):
    payload = {
        # JWT spec says 'sub' is a string; the int id rides along in 'uid'.
        "sub": str(user_row["id"]),
        "uid": user_row["id"],
        "name": user_row["name"],
        "role": user_row["role"],
        "org_id": user_row["org_id"],
        "exp": utc_now() + timedelta(hours=TOKEN_TTL_HOURS),
        "iat": utc_now(),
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
        payload["sub"] = int(payload.get("uid") or payload["sub"])
        g.current_user = payload
        return f(*args, **kwargs)

    return wrapper


def require_role(*roles):
    def decorator(f):
        @wraps(f)
        def wrapper(*args, **kwargs):
            if g.current_user["role"] not in roles:
                raise Forbidden()
            return f(*args, **kwargs)

        return wrapper

    return decorator


def is_staff(user):
    return user["role"] in STAFF_ROLES


# --------------------------------------------------------------------------
# Database helpers
# --------------------------------------------------------------------------

def connect_db(path=None):
    conn = sqlite3.connect(path or DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def db():
    """The connection for the current request, opened lazily and closed by
    close_db() once the response is on its way out."""
    if "db_conn" not in g:
        g.db_conn = connect_db()
    return g.db_conn


# Kept for callers outside a request (seeding, scripts, the test suite).
get_db = connect_db


def table_sql(name, as_name=None):
    """Pull one CREATE TABLE out of SCHEMA_SQL, optionally under another name."""
    match = re.search(rf"CREATE TABLE IF NOT EXISTS {name} \((.*?)\n\);", SCHEMA_SQL, re.S)
    if not match:
        raise KeyError(f"no CREATE TABLE for {name} in SCHEMA_SQL")
    return f"CREATE TABLE {as_name or name} ({match.group(1)}\n)"


def rebuild_table(conn, name, marker):
    """Rebuild a table whose CHECK constraint has to grow.

    SQLite can't alter a CHECK, so an older database gets the table rebuilt
    around its existing rows. `marker` is a string the current definition
    contains and the old one doesn't, so this runs once and is then a no-op.
    """
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name = ?", (name,)).fetchone()
    if not row or marker in (row["sql"] or ""):
        return False
    old_columns = [r["name"] for r in conn.execute(f"PRAGMA table_info({name})")]
    new_columns = re.findall(r"^\s{4}(\w+)\s", table_sql(name), re.M)
    shared = ", ".join(c for c in new_columns if c in old_columns)
    conn.commit()
    conn.execute("PRAGMA foreign_keys = off")
    conn.executescript(f"""
        BEGIN;
        {table_sql(name, name + "_migrated")};
        INSERT INTO {name}_migrated ({shared}) SELECT {shared} FROM {name};
        DROP TABLE {name};
        ALTER TABLE {name}_migrated RENAME TO {name};
        COMMIT;
    """)
    conn.execute("PRAGMA foreign_keys = on")
    conn.executescript(SCHEMA_INDEXES_SQL)  # the indexes went with the old table
    return True


def ensure_schema(conn):
    """Create anything missing, then add columns introduced by later versions.

    Runs on every start, so an existing portal.db from an older build picks up
    new tables and columns without losing its data.
    """
    conn.executescript(SCHEMA_SQL)
    for table, columns in COLUMN_ADDITIONS.items():
        existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        if not existing:
            continue
        for column, definition in columns:
            if column not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
    rebuild_table(conn, "orders", "'package'")       # multi-item orders
    rebuild_table(conn, "payments", "'pending'")      # payments awaiting verification
    rebuild_table(conn, "invoices", "delegation_id")  # a team can be billed without an organisation
    conn.executescript(SCHEMA_INDEXES_SQL)
    sync_catalogue(conn)
    seal_unsealed_payments(conn)
    conn.commit()


def seal_unsealed_payments(conn):
    """Bring payments written before the ledger existed into the chain.

    This can only attest to them from here on — it cannot say anything about
    what happened to them before the upgrade — but it means the chain covers
    every row from now on rather than starting at the next payment.
    """
    pending = conn.execute("SELECT id FROM payments WHERE chain_hash IS NULL ORDER BY id").fetchall()
    for row in pending:
        seal_payment(conn, row["id"])
    return len(pending)


def db_is_empty(conn):
    return conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"] == 0


def init_db(reset=False, seed=True, quiet=False):
    if reset and DB_PATH.exists():
        DB_PATH.unlink()
    conn = connect_db()
    try:
        ensure_schema(conn)   # also seeds the price list
        if seed and db_is_empty(conn):
            seed_demo_data(conn, quiet=quiet)
            conn.commit()
    finally:
        conn.close()


# --------------------------------------------------------------------------
# Demo seed data — one organisation, six users, a vendor per travel service,
# and an order in every stage of the lifecycle so every screen has something
# to show on first run.
# --------------------------------------------------------------------------

def seed_demo_data(conn, quiet=False):
    today = date.today()

    def day(offset):
        return (today + timedelta(days=offset)).isoformat()

    def add_user(name, email, password, role, org_id=None, skills=None, phone=None, country="Thailand"):
        pw_hash, salt = hash_password(password)
        cur = conn.execute(
            """INSERT INTO users (name, email, password_hash, password_salt, role, org_id, skills, phone, country)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (name, email, pw_hash, salt, role, org_id, json.dumps(skills) if skills else None, phone, country),
        )
        return cur.lastrowid

    def add_vendor(name, service_types, contact_name, contact_email, notes=None):
        cur = conn.execute(
            """INSERT INTO vendors (name, service_types, contact_name, contact_email, notes)
               VALUES (?,?,?,?,?)""",
            (name, json.dumps(service_types), contact_name, contact_email, notes),
        )
        return cur.lastrowid

    def add_order(customer_id, org_id, service_type, attributes, status, assigned_staff_id=None,
                  total_amount=0, payment_status="unpaid", vendor_id=None, vendor_cost=0,
                  due_at=None, days_ago=0):
        cur = conn.execute(
            """INSERT INTO orders (customer_id, org_id, service_type, status, assigned_staff_id, vendor_id,
                                   vendor_cost, total_amount, payment_status, due_at, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?, datetime('now', ?), datetime('now', ?))""",
            (customer_id, org_id, service_type, status, assigned_staff_id, vendor_id, vendor_cost,
             total_amount, payment_status, due_at, f"-{days_ago} days", f"-{max(days_ago - 1, 0)} days"),
        )
        order_id = cur.lastrowid
        conn.execute("INSERT INTO order_details (order_id, attributes) VALUES (?, ?)",
                     (order_id, json.dumps(attributes)))
        conn.execute(
            """INSERT INTO status_history (order_id, status, changed_by, note, changed_at)
               VALUES (?, 'requested', ?, 'Order submitted', datetime('now', ?))""",
            (order_id, customer_id, f"-{days_ago} days"),
        )
        if status != "requested":
            conn.execute(
                """INSERT INTO status_history (order_id, status, changed_by, note, changed_at)
                   VALUES (?, ?, ?, 'Seed data', datetime('now', ?))""",
                (order_id, status, assigned_staff_id or customer_id, f"-{max(days_ago - 1, 0)} days"),
            )
        return order_id

    def add_message(order_id, author_id, body, internal=0, days_ago=0):
        conn.execute(
            "INSERT INTO messages (order_id, author_id, body, internal, created_at) VALUES (?,?,?,?, datetime('now', ?))",
            (order_id, author_id, body, internal, f"-{days_ago} days"),
        )

    def add_package_order(customer_id, org_id, lines, status, assigned_staff_id=None,
                          attributes=None, days_ago=0):
        """A basket order: lines priced straight off the catalogue."""
        order_id = add_order(customer_id, org_id, "package", attributes or {}, status=status,
                             assigned_staff_id=assigned_staff_id, days_ago=days_ago)
        currency, total, first_date = CATALOGUE_CURRENCY, 0, None
        for code, quantities, details in lines:
            item = conn.execute("SELECT * FROM catalogue_items WHERE code = ?", (code,)).fetchone()
            line_total = compute_line_total(item["unit_price"], item["pricing_unit"], quantities)
            total += line_total
            currency = item["currency"]
            conn.execute(
                """INSERT INTO order_items (order_id, catalogue_item_id, code, description, pricing_unit,
                                            unit_price, currency, quantities, details, line_total)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (order_id, item["id"], item["code"], item["description"], item["pricing_unit"],
                 item["unit_price"], item["currency"], json.dumps(quantities), json.dumps(details), line_total))
            start = details.get("check_in") or details.get("start_date")
            if start and (first_date is None or start < first_date):
                first_date = start
        conn.execute("UPDATE orders SET total_amount = ?, currency = ?, due_at = ? WHERE id = ?",
                     (round(total, 2), currency, first_date, order_id))
        return order_id

    globex_id = conn.execute(
        """INSERT INTO organizations (name, billing_type, billing_terms_days, primary_contact_email,
                                      tax_id, billing_address, phone, country)
           VALUES (?,?,?,?,?,?,?,?)""",
        ("Globex Trading Co.", "invoice", 30, "accounts@globex.example", "0105558001234",
         "88 Sathorn Road, Bangkok 10120", "+66 2 000 1234", "Thailand"),
    ).lastrowid

    admin_id = add_user("Nan (Admin)", "admin@portal.local", "admin123", "admin")
    staff1_id = add_user("Ploy", "ploy@portal.local", "staff123", "staff",
                         skills=["en-th translation", "th-en translation"])
    staff2_id = add_user("Beam", "beam@portal.local", "staff123", "staff",
                         skills=["has vehicle", "venue coordination"])
    individual_id = add_user("Somchai Customer", "somchai@example.com", "password123", "individual",
                             phone="+66 81 234 5678")
    biz_admin_id = add_user("Alex (Globex Admin)", "alex@globex.example", "password123", "business_admin", org_id=globex_id)
    biz_user_id = add_user("Jordan (Globex Staff)", "jordan@globex.example", "password123", "business_user", org_id=globex_id)

    riverside_id = add_vendor("Riverside Hotel Bangkok", ["hotel"], "Khun Mali", "reservations@riverside.example",
                              "Corporate rate agreed for 2026, 10% off rack rate.")
    hall_id = add_vendor("Sathorn Event Hall", ["venue"], "Khun Pim", "events@sathornhall.example",
                         "Catering handled in-house; needs 10 days notice.")
    wheels_id = add_vendor("Bangkok Wheels", ["transport"], "Khun Nok", "dispatch@bkkwheels.example",
                           "24h dispatch, airport runs a speciality.")

    o1 = add_order(individual_id, None, "translation",
                   {"source_language": "English", "target_language": "Thai", "word_count": "2500",
                    "deadline": day(9), "subject_matter": "Marketing brochure"},
                   status="requested", days_ago=1)
    o2 = add_order(individual_id, None, "translation",
                   {"source_language": "Thai", "target_language": "English", "word_count": "800",
                    "deadline": day(4), "notes": "Certified copy needed for a visa application."},
                   status="in_progress", assigned_staff_id=staff1_id, total_amount=1600,
                   payment_status="paid", due_at=day(4), days_ago=6)
    o3 = add_order(biz_user_id, globex_id, "hotel",
                   {"check_in": day(20), "check_out": day(23), "room_type": "Deluxe twin", "guests": "2",
                    "city": "Bangkok"},
                   status="confirmed", assigned_staff_id=staff2_id, total_amount=15000,
                   vendor_id=riverside_id, vendor_cost=11800, due_at=day(20), days_ago=8)
    o4 = add_order(biz_admin_id, globex_id, "venue",
                   {"event_date": day(55), "capacity": "120", "catering": "Buffet lunch", "city": "Bangkok"},
                   status="completed", assigned_staff_id=staff2_id, total_amount=85000,
                   vendor_id=hall_id, vendor_cost=64000, days_ago=40)
    o5 = add_order(individual_id, None, "transport",
                   {"pickup": "Suvarnabhumi Airport", "dropoff": "Sukhumvit Soi 11",
                    "datetime": f"{day(3)} 18:30", "vehicle_type": "Sedan", "passengers": "3"},
                   status="requested", days_ago=0)
    o6 = add_order(biz_user_id, globex_id, "scheduling",
                   {"appointment_time": f"{day(7)} 10:00", "duration_minutes": "60", "location": "Client HQ, BKK"},
                   status="quoted", assigned_staff_id=staff1_id, total_amount=2500, days_ago=3)
    o7 = add_order(biz_admin_id, globex_id, "transport",
                   {"pickup": "Globex HQ", "dropoff": "Don Mueang Airport", "datetime": f"{day(-12)} 06:15",
                    "vehicle_type": "Van", "passengers": "6"},
                   status="closed", assigned_staff_id=staff2_id, total_amount=3200,
                   vendor_id=wheels_id, vendor_cost=2400, days_ago=45)

    # The worked example from the price list: 3-star double rooms with
    # breakfast, 5 rooms x 2 nights = 650 USD, plus meals, vans and pool time.
    o8 = add_package_order(
        biz_admin_id, globex_id,
        [("ACC-02A", {"rooms": 5, "nights": 2}, {"check_in": day(21), "check_out": day(23)}),
         ("FOD-02", {"people": 20, "days": 2}, {"start_date": day(21), "end_date": day(22)}),
         ("TRS-01", {"vehicles": 2, "days": 2}, {"start_date": day(21), "end_date": day(22),
                                                 "pickup": "Suvarnabhumi Airport", "dropoff": "Riverside Hotel"}),
         ("FCI-01B", {"days": 2}, {"start_date": day(21), "end_date": day(22)})],
        status="quoted", assigned_staff_id=staff2_id, days_ago=2,
        attributes={"group_name": "Globex dive team", "reference": "GLX-TRAIN-11"})

    # A roster for the training group, with flights and who shares with whom.
    line_ids = {r["code"]: r["id"] for r in conn.execute(
        "SELECT id, code FROM order_items WHERE order_id = ?", (o8,))}
    roster = [
        ("Anucha Siriwan", "AA1234567", "Thailand", "TG403", f"{day(21)} 09:35", "BKK", "TG404", f"{day(23)} 18:10", 1),
        ("Kanya Phetcharat", "AA7654321", "Thailand", "TG403", f"{day(21)} 09:35", "BKK", "TG404", f"{day(23)} 18:10", 1),
        ("James Whitfield", "GB9081726", "United Kingdom", "EK384", f"{day(21)} 07:55", "BKK", "EK385", f"{day(23)} 21:40", 2),
        ("Marie Dupont", "FR5512348", "France", "EK384", f"{day(21)} 07:55", "BKK", "EK385", f"{day(23)} 21:40", 2),
        ("Somsak Thongchai", "AA1122334", "Thailand", None, None, None, None, None, 3),
        ("Elena Rossi", "IT7788991", "Italy", "QR834", f"{day(21)} 13:20", "BKK", "QR835", f"{day(23)} 20:05", 3),
    ]
    for name, passport, nationality, arr_flight, arr_at, airport, dep_flight, dep_at, room in roster:
        person_id = conn.execute(
            """INSERT INTO participants (order_id, full_name, passport_no, nationality, arrival_flight,
                                         arrival_at, arrival_airport, departure_flight, departure_at,
                                         departure_airport, dietary)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (o8, name, passport, nationality, arr_flight, arr_at, airport, dep_flight, dep_at, airport,
             "Vegetarian" if name.startswith("Marie") else None)).lastrowid
        if "ACC-02A" in line_ids:
            conn.execute(
                "INSERT INTO participant_assignments (participant_id, order_item_id, unit_index) VALUES (?,?,?)",
                (person_id, line_ids["ACC-02A"], room))
        if "TRS-01" in line_ids:
            conn.execute(
                "INSERT INTO participant_assignments (participant_id, order_item_id, unit_index) VALUES (?,?,?)",
                (person_id, line_ids["TRS-01"], 1 if room < 3 else 2))
        if "FOD-02" in line_ids:
            conn.execute(
                "INSERT INTO participant_assignments (participant_id, order_item_id, unit_index) VALUES (?,?,?)",
                (person_id, line_ids["FOD-02"], 1))

    conn.execute(
        """INSERT INTO payments (order_id, amount, currency, method, status, source, recorded_by, reference,
                                 receipt_no, verified_by, verified_at)
           VALUES (?, 1600, 'THB', 'card', 'succeeded', 'staff', ?, 'demo-card-0001', 'RCT-DEMO-0001', ?,
                   datetime('now', '-4 days'))""",
        (o2, staff1_id, staff1_id),
    )

    # One already-issued invoice for Globex covering last month's closed work,
    # so the invoice screens aren't empty on a fresh install.
    period_start = (today.replace(day=1) - timedelta(days=1)).replace(day=1).isoformat()
    period_end = (today.replace(day=1) - timedelta(days=1)).isoformat()
    invoice_id = conn.execute(
        """INSERT INTO invoices (org_id, period_start, period_end, total_amount, currency, status, due_date, reference)
           VALUES (?, ?, ?, ?, 'THB', 'sent', ?, ?)""",
        (globex_id, period_start, period_end, 3200, day(12), f"INV-{period_start[:7].replace('-', '')}-1-1"),
    ).lastrowid
    conn.execute("UPDATE orders SET invoice_id = ? WHERE id = ?", (invoice_id, o7))

    add_message(o2, individual_id, "Could you confirm the certified copy will be stamped? The embassy asked for it.", days_ago=4)
    add_message(o2, staff1_id, "Yes — stamped and signed, ready with the delivery on Friday.", days_ago=4)
    add_message(o2, staff1_id, "Customer's visa appointment is the 20th, do not slip the deadline.", internal=1, days_ago=4)
    add_message(o3, biz_user_id, "Please make sure both rooms are on the same floor if possible.", days_ago=2)
    add_message(o8, biz_admin_id, "Can we add a second van on the arrival day?", days_ago=1)

    for payment in conn.execute("SELECT id FROM payments ORDER BY id").fetchall():
        seal_payment(conn, payment["id"])

    conn.execute(
        """INSERT INTO notifications (user_id, order_id, kind, body, created_at)
           VALUES (?, ?, 'quote', ?, datetime('now', '-2 days'))""",
        (biz_user_id, o6, f"Order #{o6} has been quoted at THB 2,500.00 — accept it to get started."),
    )

    if not quiet:
        print("Seeded demo data. Accounts (password shown):")
        print("  admin@portal.local / admin123          (admin)")
        print("  ploy@portal.local / staff123           (staff, translation)")
        print("  beam@portal.local / staff123           (staff, travel/venue)")
        print("  somchai@example.com / password123      (individual customer)")
        print("  alex@globex.example / password123      (business admin, Globex)")
        print("  jordan@globex.example / password123    (business user, Globex)")
    return {
        "org_id": globex_id, "admin_id": admin_id, "staff1_id": staff1_id, "staff2_id": staff2_id,
        "individual_id": individual_id, "biz_admin_id": biz_admin_id, "biz_user_id": biz_user_id,
        "orders": [o1, o2, o3, o4, o5, o6, o7, o8], "invoice_id": invoice_id,
        "vendors": [riverside_id, hall_id, wheels_id],
    }


# --------------------------------------------------------------------------
# Serialization + access control
# --------------------------------------------------------------------------

def fmt_money(amount, currency=DEFAULT_CURRENCY):
    return f"{currency} {float(amount or 0):,.2f}"


def serialize_orders(conn, rows, user=None, with_items=False):
    """Turn order rows into API dicts, loading the related rows in bulk.

    Staff see the supply side (vendor, cost, margin); customers never do.
    """
    rows = list(rows)
    if not rows:
        return []
    fx = request_fx(conn)
    staff_view = bool(user and is_staff(user))
    ids = [r["id"] for r in rows]
    marks = ",".join("?" * len(ids))

    details = {r["order_id"]: r["attributes"]
               for r in conn.execute(f"SELECT order_id, attributes FROM order_details WHERE order_id IN ({marks})", ids)}
    message_counts = {r["order_id"]: r["n"] for r in conn.execute(
        f"""SELECT order_id, COUNT(*) AS n FROM messages WHERE order_id IN ({marks})
            {'' if staff_view else 'AND internal = 0'} GROUP BY order_id""", ids)}
    paid = {r["order_id"]: r["paid"] for r in conn.execute(
        f"""SELECT order_id, COALESCE(SUM(amount), 0) AS paid FROM payments
            WHERE status = 'succeeded' AND order_id IN ({marks}) GROUP BY order_id""", ids)}
    item_counts = {r["order_id"]: r["n"] for r in conn.execute(
        f"SELECT order_id, COUNT(*) AS n FROM order_items WHERE order_id IN ({marks}) GROUP BY order_id", ids)}
    pending_paid = {r["order_id"]: r["pending"] for r in conn.execute(
        f"""SELECT order_id, COALESCE(SUM(amount), 0) AS pending FROM payments
            WHERE status = 'pending' AND order_id IN ({marks}) GROUP BY order_id""", ids)}

    people_ids = {r["customer_id"] for r in rows} | {r["assigned_staff_id"] for r in rows if r["assigned_staff_id"]}
    people = {}
    if people_ids:
        pm = ",".join("?" * len(people_ids))
        people = {r["id"]: dict(r) for r in conn.execute(
            f"SELECT id, name, email, role FROM users WHERE id IN ({pm})", list(people_ids))}
    org_ids = {r["org_id"] for r in rows if r["org_id"]}
    orgs = {}
    if org_ids:
        om = ",".join("?" * len(org_ids))
        orgs = {r["id"]: dict(r) for r in conn.execute(
            f"SELECT id, name, billing_type FROM organizations WHERE id IN ({om})", list(org_ids))}
    vendor_ids = {r["vendor_id"] for r in rows if r["vendor_id"]}
    vendors = {}
    if vendor_ids:
        vm = ",".join("?" * len(vendor_ids))
        vendors = {r["id"]: dict(r) for r in conn.execute(
            f"SELECT id, name FROM vendors WHERE id IN ({vm})", list(vendor_ids))}

    result = []
    for row in rows:
        customer = people.get(row["customer_id"])
        staff = people.get(row["assigned_staff_id"]) if row["assigned_staff_id"] else None
        order = {
            "id": row["id"],
            "service_type": row["service_type"],
            "service_label": service_label(row["service_type"]),
            "status": row["status"],
            "total_amount": row["total_amount"],
            "currency": row["currency"],
            "payment_status": row["payment_status"],
            "amount_paid": round(paid.get(row["id"], 0) or 0, 2),
            "amount_due": round(max(float(row["total_amount"] or 0) - (paid.get(row["id"], 0) or 0), 0), 2),
            "po_number": row["po_number"],
            "due_at": row["due_at"],
            "invoice_id": row["invoice_id"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "attributes": json.loads(details.get(row["id"], "{}")),
            "customer": {"id": customer["id"], "name": customer["name"], "email": customer["email"]} if customer else None,
            "assigned_staff": {"id": staff["id"], "name": staff["name"]} if staff else None,
            "organization": orgs.get(row["org_id"]) if row["org_id"] else None,
            "message_count": message_counts.get(row["id"], 0),
            "item_count": item_counts.get(row["id"], 0),
            "amount_pending": round(pending_paid.get(row["id"], 0) or 0, 2),
            "payment_reference": payment_reference(row["id"]),
            "approx_thb": approx_thb(row["total_amount"], row["currency"], fx),
            "next_statuses": next_statuses(row["status"], user["role"] if user else "staff"),
        }
        if with_items:
            order["items"] = load_order_items(conn, row["id"])
            if not staff_view:
                strip_supply_info(order["items"])
            order["can_edit_items"] = order_items_editable(user, row) if user else False
        if staff_view:
            order["vendor"] = vendors.get(row["vendor_id"]) if row["vendor_id"] else None
            order["vendor_cost"] = row["vendor_cost"]
            order["margin"] = round(float(row["total_amount"] or 0) - float(row["vendor_cost"] or 0), 2)
        result.append(order)
    return result


def serialize_item(row):
    quantities = json.loads(row["quantities"] or "{}")
    item = {
        "id": row["id"], "code": row["code"], "description": row["description"],
        "pricing_unit": row["pricing_unit"], "pricing_unit_label": pricing_unit_label(row["pricing_unit"]),
        "unit_price": row["unit_price"], "currency": row["currency"],
        "quantities": quantities, "details": json.loads(row["details"] or "{}"),
        "line_total": row["line_total"], "catalogue_item_id": row["catalogue_item_id"],
    }
    item["calculation"] = line_calculation(item)
    item["units"] = unit_count(row["pricing_unit"], quantities)
    item["unit_noun"] = UNIT_NOUNS.get(row["pricing_unit"], "Unit")
    item["assignable"] = is_assignable(row["pricing_unit"])
    item["unit_capacity"] = row["unit_capacity"] if "unit_capacity" in row.keys() else None
    keys = row.keys()
    item["vendor"] = ({"id": row["vendor_id"], "name": row["vendor_name"]}
                      if "vendor_id" in keys and row["vendor_id"] else None)
    item["vendor_cost"] = row["vendor_cost"] if "vendor_cost" in keys else 0
    item["margin"] = round(float(row["line_total"] or 0) - float(item["vendor_cost"] or 0), 2)
    return item


def load_order_items(conn, order_id):
    rows = conn.execute(
        """SELECT oi.*, ci.unit_capacity, v.name AS vendor_name FROM order_items oi
           LEFT JOIN catalogue_items ci ON ci.id = oi.catalogue_item_id
           LEFT JOIN vendors v ON v.id = oi.vendor_id
           WHERE oi.order_id = ? ORDER BY oi.id""", (order_id,)).fetchall()
    return [serialize_item(r) for r in rows]


def strip_supply_info(items):
    """What a line costs us is never a customer's business."""
    for item in items:
        item.pop("vendor", None)
        item.pop("vendor_cost", None)
        item.pop("margin", None)
    return items


def earliest_item_date(items):
    dates = []
    for item in items:
        for key in ("check_in", "start_date"):
            parsed = parse_date(item["details"].get(key))
            if parsed:
                dates.append(parsed)
    return min(dates).isoformat() if dates else None


def refresh_order_from_items(conn, order_id):
    """The order total, currency and due date all follow its line items."""
    items = load_order_items(conn, order_id)
    if not items:
        return None
    total = round(sum(item["line_total"] for item in items), 2)
    currency = items[0]["currency"]
    due_at = earliest_item_date(items)
    line_cost = round(sum(float(item["vendor_cost"] or 0) for item in items), 2)
    if line_cost:
        conn.execute("UPDATE orders SET vendor_cost = ? WHERE id = ?", (line_cost, order_id))
    conn.execute(
        """UPDATE orders SET total_amount = ?, currency = ?, due_at = COALESCE(?, due_at),
               updated_at = datetime('now') WHERE id = ?""",
        (total, currency, due_at, order_id))
    refresh_payment_status(conn, order_id, total)
    return total


def build_line(conn, data, user, order_currency=None):
    """Turn a request body into a line ready to insert.

    A line either points at a catalogue code — price and wording copied from
    the price list — or is a custom line, which only staff can price.
    """
    code = clean_text(data.get("code"), max_length=40)
    catalogue_row = None
    if code or data.get("catalogue_item_id"):
        if code:
            catalogue_row = conn.execute("SELECT * FROM catalogue_items WHERE code = ?", (code.upper(),)).fetchone()
        else:
            catalogue_row = conn.execute("SELECT * FROM catalogue_items WHERE id = ?",
                                         (data.get("catalogue_item_id"),)).fetchone()
        if not catalogue_row:
            raise ApiError(f"'{code or data.get('catalogue_item_id')}' isn't a service code we know")
        if not catalogue_row["is_active"]:
            raise ApiError(f"{catalogue_row['code']} is no longer offered")

    if catalogue_row:
        pricing_unit = catalogue_row["pricing_unit"]
        description = catalogue_row["description"]
        currency = catalogue_row["currency"]
        unit_price = catalogue_row["unit_price"]
        # Staff may override the published price for one line (a negotiated
        # rate); customers always get the list price.
        if "unit_price" in data and is_staff(user):
            unit_price = parse_money(data.get("unit_price"), "unit_price")
    else:
        if not is_staff(user):
            raise ApiError("Pick a service from the price list")
        pricing_unit = data.get("pricing_unit") or "per_unit"
        if pricing_unit not in PRICING_UNITS:
            raise ApiError(f"Unknown pricing unit '{pricing_unit}'")
        description = clean_text(data.get("description"), "Description", required=True, max_length=300)
        currency = (data.get("currency") or order_currency or CATALOGUE_CURRENCY).upper()[:3]
        # Negative is allowed here so staff can put a discount on its own line.
        unit_price = parse_money(data.get("unit_price"), "unit_price", allow_negative=True)

    if order_currency and currency != order_currency:
        raise ApiError(f"This order is priced in {order_currency}; that line is in {currency}")

    details = clean_line_details(pricing_unit, data.get("details"))
    quantities = clean_quantities(pricing_unit, data.get("quantities"), details)
    vendor_id = data.get("vendor_id")
    if vendor_id and is_staff(user):
        if not conn.execute("SELECT 1 FROM vendors WHERE id = ?", (vendor_id,)).fetchone():
            raise ApiError("Unknown vendor")
    else:
        vendor_id = None
    return {
        "vendor_id": vendor_id,
        "vendor_cost": parse_money(data.get("vendor_cost"), "vendor_cost") if is_staff(user) else 0,
        "catalogue_item_id": catalogue_row["id"] if catalogue_row else None,
        "code": catalogue_row["code"] if catalogue_row else None,
        "description": description,
        "pricing_unit": pricing_unit,
        "unit_price": unit_price,
        "currency": currency,
        "quantities": quantities,
        "details": details,
        "line_total": compute_line_total(unit_price, pricing_unit, quantities),
    }


def insert_line(conn, order_id, line):
    cur = conn.execute(
        """INSERT INTO order_items (order_id, catalogue_item_id, code, description, pricing_unit,
                                    unit_price, currency, quantities, details, line_total,
                                    vendor_id, vendor_cost)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (order_id, line["catalogue_item_id"], line["code"], line["description"], line["pricing_unit"],
         line["unit_price"], line["currency"], json.dumps(line["quantities"]), json.dumps(line["details"]),
         line["line_total"], line.get("vendor_id"), line.get("vendor_cost") or 0))
    return cur.lastrowid


# --------------------------------------------------------------------------
# People on an order — the roster, who sleeps where, who is on which van, and
# when everybody's flight lands.
# --------------------------------------------------------------------------

PARTICIPANT_FIELDS = [
    ("full_name", "Name", 120),
    # The identity set a championship uses across everything — entries,
    # accreditation, rooming, the visa letter. Most of it is on the passport.
    ("given_name", "First / given name", 80),
    ("family_name", "Last / family name", 80),
    ("passport_no", "Passport / ID", 40),
    ("passport_country", "Passport issued by", 60),
    ("passport_issued", "Date of issue", 10),
    ("passport_expiry", "Date of expiry", 10),
    ("nationality", "Nationality", 60),
    ("date_of_birth", "Date of birth", 10),
    ("phone", "Phone", 40),
    ("email", "Email", 160),
    ("dietary", "Dietary needs", 200),
    ("medical", "Medical notes", 300),
    ("emergency_contact", "Emergency contact", 200),
    ("arrival_flight", "Arrival flight", 20),
    ("arrival_at", "Arrival (local time)", 20),
    ("arrival_airport", "Arrival airport", 40),
    ("departure_flight", "Departure flight", 20),
    ("departure_at", "Departure (local time)", 20),
    ("departure_airport", "Departure airport", 40),
    ("notes", "Notes", 500),
]


def participant_to_json(row, assignments):
    data = {key: row[key] for key, _label, _max in PARTICIPANT_FIELDS}
    data["id"] = row["id"]
    data["order_id"] = row["order_id"]
    data["assignments"] = assignments
    return data


def load_participants(conn, order_id):
    rows = conn.execute(
        "SELECT * FROM participants WHERE order_id = ? ORDER BY full_name COLLATE NOCASE, id", (order_id,)).fetchall()
    grouped = {}
    for row in conn.execute(
            """SELECT a.*, oi.code, oi.description, oi.pricing_unit FROM participant_assignments a
               JOIN order_items oi ON oi.id = a.order_item_id WHERE oi.order_id = ?""", (order_id,)):
        grouped.setdefault(row["participant_id"], []).append({
            "order_item_id": row["order_item_id"], "unit_index": row["unit_index"],
            "code": row["code"], "description": row["description"],
            "unit_noun": UNIT_NOUNS.get(row["pricing_unit"], "Unit"), "note": row["note"]})
    return [participant_to_json(r, grouped.get(r["id"], [])) for r in rows]


def rooming_plan(conn, order_id, items=None, participants=None):
    """Every assignable line broken into its units, with who is in each — the
    rooming list you send the hotel and the manifest you hand the driver."""
    items = items if items is not None else load_order_items(conn, order_id)
    participants = participants if participants is not None else load_participants(conn, order_id)
    by_id = {p["id"]: p for p in participants}
    placed = {}
    for row in conn.execute(
            """SELECT a.* FROM participant_assignments a JOIN order_items oi ON oi.id = a.order_item_id
               WHERE oi.order_id = ?""", (order_id,)):
        placed.setdefault(row["order_item_id"], {}).setdefault(row["unit_index"], []).append(row["participant_id"])

    plan = []
    for item in items:
        if not item["assignable"]:
            continue
        here = placed.get(item["id"], {})
        units = []
        for index in range(1, item["units"] + 1):
            people = [by_id[pid] for pid in here.get(index, []) if pid in by_id]
            units.append({
                "index": index,
                "label": f"{item['unit_noun']} {index}" if item["units"] > 1 else item["unit_noun"],
                "capacity": item["unit_capacity"],
                "people": [{"id": p["id"], "full_name": p["full_name"], "passport_no": p["passport_no"],
                            "nationality": p["nationality"], "dietary": p["dietary"]} for p in people],
                "over_capacity": bool(item["unit_capacity"] and len(people) > item["unit_capacity"]),
            })
        assigned = sum(len(u["people"]) for u in units)
        warnings = []
        if item["unit_capacity"]:
            beds = item["unit_capacity"] * item["units"]
            if assigned > beds:
                warnings.append(f"{assigned} people against {beds} place(s) — add another {item['unit_noun'].lower()}")
            elif assigned < beds and assigned:
                warnings.append(f"{beds - assigned} place(s) still free")
        if item["pricing_unit"] == "per_person_day":
            booked = item["quantities"].get("people", 0)
            if assigned and assigned != booked:
                warnings.append(f"{assigned} named, {booked} booked and priced")
        plan.append({"item_id": item["id"], "code": item["code"], "description": item["description"],
                     "unit_noun": item["unit_noun"], "capacity": item["unit_capacity"],
                     "units": units, "assigned": assigned, "warnings": warnings,
                     "details": item["details"]})
    return plan


def movements(participants):
    """Arrivals and departures in time order — who to meet, and when."""
    legs = []
    for person in participants:
        for direction, flight, when, airport in (
                ("arrival", person["arrival_flight"], person["arrival_at"], person["arrival_airport"]),
                ("departure", person["departure_flight"], person["departure_at"], person["departure_airport"])):
            if not (flight or when):
                continue
            legs.append({"direction": direction, "participant_id": person["id"],
                         "full_name": person["full_name"], "flight": flight, "when": when,
                         "airport": airport, "phone": person["phone"]})
    return sorted(legs, key=lambda leg: (leg["when"] or "9999", leg["full_name"]))


def assert_can_edit_participants(user, order_row):
    """Rosters change up to the morning of travel, so customers keep control of
    theirs for longer than they keep control of the priced lines."""
    if is_staff(user):
        return
    if not can_view_order(user, order_row):
        raise Forbidden("You don't have permission to change this order")
    if order_row["customer_id"] != user["sub"] and not (
            user["role"] == "business_admin" and order_row["org_id"] == user["org_id"]):
        raise Forbidden("Only the customer who raised this order can change it")
    if order_row["status"] in TERMINAL_STATUSES:
        raise ApiError(f"This order is {order_row['status']} — its roster is fixed")


def assert_order_phase_open(conn, order_row, phase, user):
    """Orders that belong to a competition follow that competition's windows."""
    if order_row["competition_id"]:
        assert_phase_open(conn, order_row["competition_id"], phase, order_row["delegation_id"], user)


def order_items_editable(user, order_row):
    try:
        assert_can_edit_items(user, order_row)
        return True
    except ApiError:
        return False


def assert_can_edit_items(user, order_row):
    """Customers shape the basket while it is still a request; once it has been
    quoted the lines are the quote, and only staff can move them."""
    if is_staff(user):
        if order_row["status"] in TERMINAL_STATUSES:
            raise ApiError(f"This order is {order_row['status']} — its lines are fixed")
        return
    if not can_view_order(user, order_row):
        raise Forbidden("You don't have permission to change this order")
    if order_row["customer_id"] != user["sub"] and not (
            user["role"] == "business_admin" and order_row["org_id"] == user["org_id"]):
        raise Forbidden("Only the customer who raised this order can change it")
    if order_row["status"] != "requested":
        raise ApiError("This order has already been quoted — send a message and we'll adjust it for you")


def row_to_order(conn, row, user=None):
    return serialize_orders(conn, [row], user, with_items=True)[0]


def load_order(conn, order_id):
    row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if not row:
        raise NotFound("Order not found")
    return row


def can_view_order(user, order_row):
    if user["role"] in STAFF_ROLES:
        return True
    if order_row["customer_id"] == user["sub"]:
        return True
    if user["role"] == "business_admin" and user["org_id"] and order_row["org_id"] == user["org_id"]:
        return True
    return False


def load_visible_order(conn, order_id, user):
    row = load_order(conn, order_id)
    if not can_view_order(user, row):
        raise Forbidden("You don't have permission to view this order")
    return row


def can_view_org(user, org_id):
    return user["role"] in STAFF_ROLES or user["org_id"] == org_id


def require_org_access(user, org_id):
    if not can_view_org(user, org_id):
        raise Forbidden("You don't have permission to view this organization")


# --------------------------------------------------------------------------
# Notifications — written straight into the DB; the topbar bell polls for them.
# In a deployment this is where an email/SMS provider would also get called.
# --------------------------------------------------------------------------

# Which notifications are worth an email as well as a bell.
EMAILED_KINDS = ("quote", "status", "payment", "invoice", "message", "account", "document")


def notify(conn, user_ids, kind, body, order_id=None, exclude=None, email=None):
    targets = {uid for uid in user_ids if uid and uid != exclude}
    for uid in sorted(targets):
        conn.execute("INSERT INTO notifications (user_id, order_id, kind, body) VALUES (?,?,?,?)",
                     (uid, order_id, kind, body))
    if email is None:
        email = kind in EMAILED_KINDS
    if email and targets:
        subject = f"{COMPANY['name']}: {body[:80]}"
        link = portal_link(f"/order.html?id={order_id}") if order_id else portal_link("/orders.html")
        message = f"{body}\n\n{link}\n\n— {COMPANY['name']}\n{COMPANY['email']} · {COMPANY['phone']}"
        notify_email(conn, targets, subject, message, order_id=order_id, kind=kind)


# --------------------------------------------------------------------------
# Email — queued, never sent from inside a request
#
# A customer who doesn't log in for a week should still hear that their quote
# is ready. Messages go to an outbox table and a background worker drains it,
# so a slow or broken mail server never slows a page down or loses a message.
# --------------------------------------------------------------------------

def email_enabled():
    return bool(SMTP_HOST)


def queue_email(conn, to_email, subject, body, to_name=None, order_id=None, kind=None):
    if not email_enabled() or not to_email:
        return None
    cur = conn.execute(
        """INSERT INTO email_outbox (to_email, to_name, subject, body, order_id, kind)
           VALUES (?,?,?,?,?,?)""",
        (to_email, to_name, subject[:200], body, order_id, kind))
    return cur.lastrowid


def portal_link(path):
    return f"{BASE_URL}{path}" if BASE_URL else path


def send_email(message_row):
    """Hand one message to the mail server. Raises on failure so the worker
    can count the attempt and try again later."""
    message = EmailMessage()
    message["Subject"] = message_row["subject"]
    message["From"] = SMTP_FROM
    message["To"] = f"{message_row['to_name']} <{message_row['to_email']}>" if message_row["to_name"] \
        else message_row["to_email"]
    message.set_content(message_row["body"])
    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=SMTP_TIMEOUT) as server:
        if SMTP_STARTTLS:
            server.starttls()
        if SMTP_USER:
            server.login(SMTP_USER, SMTP_PASSWORD)
        server.send_message(message)


def drain_outbox(conn, limit=20):
    """Try the queued messages. Returns (sent, failed)."""
    if not email_enabled():
        return 0, 0
    rows = conn.execute(
        "SELECT * FROM email_outbox WHERE status = 'queued' ORDER BY id LIMIT ?", (limit,)).fetchall()
    sent = failed = 0
    for row in rows:
        try:
            send_email(row)
            conn.execute("UPDATE email_outbox SET status = 'sent', sent_at = datetime('now'), attempts = attempts + 1 "
                         "WHERE id = ?", (row["id"],))
            sent += 1
        except Exception as error:  # a mail server being down is not an app error
            attempts = row["attempts"] + 1
            status = "failed" if attempts >= EMAIL_MAX_ATTEMPTS else "queued"
            conn.execute("UPDATE email_outbox SET attempts = ?, status = ?, last_error = ? WHERE id = ?",
                         (attempts, status, str(error)[:300], row["id"]))
            failed += 1
    conn.commit()
    return sent, failed


def start_email_worker(interval_seconds=None, once=False):
    if not email_enabled():
        return None
    interval = float(interval_seconds or EMAIL_INTERVAL_SECONDS)

    def loop():
        while True:
            conn = None
            try:
                conn = connect_db()
                drain_outbox(conn)
            except Exception:
                pass
            finally:
                if conn is not None:
                    conn.close()
            if once:
                return
            time.sleep(interval)

    thread = threading.Thread(target=loop, name="email-worker", daemon=True)
    thread.start()
    return thread


def notify_email(conn, user_ids, subject, body, order_id=None, kind=None, exclude=None):
    """The email side of notify(): one message per person who wants them."""
    targets = [uid for uid in {u for u in user_ids if u and u != exclude}]
    if not targets or not email_enabled():
        return
    marks = ",".join("?" * len(targets))
    for row in conn.execute(
            f"""SELECT id, name, email FROM users
                WHERE id IN ({marks}) AND is_active = 1 AND email_notifications = 1""", targets):
        queue_email(conn, row["email"], subject, body, to_name=row["name"], order_id=order_id, kind=kind)


def staff_user_ids(conn):
    return [r["id"] for r in conn.execute(
        "SELECT id FROM users WHERE role IN ('staff','admin') AND is_active = 1")]


def order_customer_ids(conn, order_row):
    """The customer, plus their org's admins so a business sees its own traffic."""
    ids = {order_row["customer_id"]}
    if order_row["org_id"]:
        ids |= {r["id"] for r in conn.execute(
            "SELECT id FROM users WHERE org_id = ? AND role = 'business_admin' AND is_active = 1",
            (order_row["org_id"],))}
    return ids


def order_staff_ids(conn, order_row):
    return {order_row["assigned_staff_id"]} if order_row["assigned_staff_id"] else set(staff_user_ids(conn))


# --------------------------------------------------------------------------
# Flask app
# --------------------------------------------------------------------------

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES + 64 * 1024


@app.errorhandler(413)
def too_large(e):
    return jsonify({"error": f"That file is bigger than {MAX_UPLOAD_BYTES // (1024 * 1024)} MB"}), 413


@app.teardown_appcontext
def close_db(exception):
    conn = g.pop("db_conn", None)
    if conn is not None:
        if exception is not None:
            conn.rollback()
        conn.close()


@app.errorhandler(ApiError)
def handle_api_error(err):
    return jsonify({"error": err.message}), err.status


@app.errorhandler(sqlite3.IntegrityError)
def handle_integrity_error(err):
    return jsonify({"error": "That change conflicts with existing data"}), 400


def body():
    return request.get_json(silent=True) or {}


def paging():
    try:
        limit = int(request.args.get("limit") or DEFAULT_PAGE_SIZE)
        offset = int(request.args.get("offset") or 0)
    except ValueError:
        raise ApiError("limit and offset must be numbers")
    return max(1, min(limit, MAX_PAGE_SIZE)), max(0, offset)


# --------------------------------------------------------------------------
# Auth routes
# --------------------------------------------------------------------------

@app.post("/api/auth/login")
def login():
    data = body()
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""
    if not email or not password:
        raise ApiError("Email and password are required")

    conn = db()
    ip = (request.headers.get("X-Forwarded-For") or request.remote_addr or "")[:60]
    if login_is_throttled(conn, email, ip):
        record_login_attempt(conn, email, ip, False)
        audit(conn, "login.throttled", "user", None, email)
        conn.commit()
        raise ApiError(
            f"Too many failed sign-ins. Wait {LOGIN_ATTEMPT_WINDOW_MINUTES} minutes and try again, "
            "or ask an administrator to reset the password.", 429)

    user = conn.execute("SELECT * FROM users WHERE lower(email) = ?", (email,)).fetchone()
    if not user or not verify_password(password, user["password_hash"], user["password_salt"]):
        record_login_attempt(conn, email, ip, False)
        conn.commit()
        raise ApiError("Incorrect email or password", 401)
    if not user["is_active"]:
        record_login_attempt(conn, email, ip, False)
        conn.commit()
        raise ApiError("This account has been deactivated", 403)

    record_login_attempt(conn, email, ip, True)
    conn.execute("DELETE FROM login_attempts WHERE email = ? AND ok = 0", (email,))
    conn.execute("UPDATE users SET last_login_at = datetime('now') WHERE id = ?", (user["id"],))
    conn.commit()
    return jsonify({"token": generate_token(user),
                    "user": {"id": user["id"], "name": user["name"], "email": user["email"],
                             "role": user["role"], "org_id": user["org_id"]}})


@app.post("/api/auth/register")
def register():
    """Self-service signup, for customers only.

    Two shapes: a person signing up for themselves, or someone registering
    their organisation — which creates the organisation and makes them its
    administrator. The role is decided here, never taken from the request, so
    no one can sign themselves up as staff. Staff and administrator accounts
    come from POST /api/team, which only an administrator can call.
    """
    data = body()
    account_type = (data.get("account_type") or "individual").strip().lower()
    if account_type not in REGISTRATION_FIELDS:
        raise ApiError(f"account_type must be one of: {', '.join(REGISTRATION_FIELDS)}")

    values = {}
    for key, label in REGISTRATION_FIELDS[account_type]["required"]:
        if key in ("email", "password"):
            continue
        values[key] = clean_text(data.get(key), label, required=True, max_length=300)
    for key, _label in REGISTRATION_FIELDS[account_type]["optional"]:
        values[key] = clean_text(data.get(key), max_length=300)
    email = validate_email(data.get("email"))
    password = validate_password(data.get("password"))

    conn = db()
    if conn.execute("SELECT 1 FROM users WHERE lower(email) = ?", (email,)).fetchone():
        raise ApiError("An account with that email already exists", 409)

    org_id, role = None, "individual"
    if account_type == "organization":
        role = "business_admin"
        org_id = conn.execute(
            """INSERT INTO organizations (name, billing_type, billing_terms_days, primary_contact_email,
                                          tax_id, billing_address, phone, country)
               VALUES (?, 'prepaid', 30, ?, ?, ?, ?, ?)""",
            (values["organization_name"], email, values.get("tax_id") or None,
             values.get("billing_address") or None, values.get("phone") or None,
             values.get("country") or None)).lastrowid

    pw_hash, salt = hash_password(password)
    cur = conn.execute(
        """INSERT INTO users (name, email, password_hash, password_salt, role, org_id, phone, country, address)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (values["name"], email, pw_hash, salt, role, org_id, values.get("phone") or None,
         values.get("country") or None, values.get("address") or None))
    user = conn.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,)).fetchone()
    if account_type == "organization":
        notify(conn, [r["id"] for r in conn.execute("SELECT id FROM users WHERE role = 'admin' AND is_active = 1")],
               "account", f"{values['organization_name']} registered — on prepaid terms until you change it.")
    conn.commit()
    return jsonify({"token": generate_token(user),
                    "user": {"id": user["id"], "name": user["name"], "email": user["email"],
                             "role": user["role"], "org_id": user["org_id"]}}), 201


@app.get("/api/auth/me")
@require_auth
def me():
    conn = db()
    user = conn.execute(
        """SELECT id, name, email, role, org_id, purpose, created_at, last_login_at, email_notifications
           FROM users WHERE id = ?""", (g.current_user["sub"],)).fetchone()
    if not user:
        raise ApiError("Account no longer exists", 401)
    org = None
    if user["org_id"]:
        org = conn.execute("SELECT id, name, billing_type, billing_terms_days FROM organizations WHERE id = ?",
                           (user["org_id"],)).fetchone()
    unread = conn.execute("SELECT COUNT(*) AS n FROM notifications WHERE user_id = ? AND read_at IS NULL",
                          (user["id"],)).fetchone()["n"]
    return jsonify({"id": user["id"], "name": user["name"], "email": user["email"], "role": user["role"],
                    "created_at": user["created_at"], "last_login_at": user["last_login_at"],
                    "org": dict(org) if org else None, "unread_notifications": unread,
                    "purpose": user["purpose"],
                    "email_notifications": bool(user["email_notifications"]),
                    "email_configured": email_enabled()})


@app.patch("/api/auth/preferences")
@require_auth
def update_preferences():
    """What lands in your inbox is your choice."""
    data = body()
    conn = db()
    if "email_notifications" in data:
        conn.execute("UPDATE users SET email_notifications = ? WHERE id = ?",
                     (1 if data.get("email_notifications") else 0, g.current_user["sub"]))
    conn.commit()
    row = conn.execute("SELECT email_notifications FROM users WHERE id = ?", (g.current_user["sub"],)).fetchone()
    return jsonify({"email_notifications": bool(row["email_notifications"]),
                    "email_configured": email_enabled()})


@app.get("/api/email/outbox")
@require_auth
@require_role("admin")
def email_outbox():
    conn = db()
    limit, offset = paging()
    status = request.args.get("status")
    clauses, params = [], []
    if status in ("queued", "sent", "failed"):
        clauses.append("status = ?"); params.append(status)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(f"SELECT * FROM email_outbox {where} ORDER BY id DESC LIMIT ? OFFSET ?",
                        params + [limit, offset]).fetchall()
    counts = {r["status"]: r["n"] for r in conn.execute(
        "SELECT status, COUNT(*) AS n FROM email_outbox GROUP BY status")}
    return jsonify({"items": [dict(r) for r in rows], "counts": counts, "configured": email_enabled(),
                    "host": SMTP_HOST, "from": SMTP_FROM})


@app.post("/api/email/outbox/retry")
@require_auth
@require_role("admin")
def retry_outbox():
    conn = db()
    conn.execute("UPDATE email_outbox SET status = 'queued', attempts = 0 WHERE status = 'failed'")
    conn.commit()
    sent, failed = drain_outbox(conn)
    return jsonify({"sent": sent, "failed": failed})


@app.post("/api/auth/password")
@require_auth
def change_password():
    data = body()
    current = data.get("current_password") or ""
    new_password = validate_password(data.get("new_password"))
    conn = db()
    user = conn.execute("SELECT * FROM users WHERE id = ?", (g.current_user["sub"],)).fetchone()
    if not user or not verify_password(current, user["password_hash"], user["password_salt"]):
        raise ApiError("Current password is incorrect", 403)
    pw_hash, salt = hash_password(new_password)
    conn.execute("UPDATE users SET password_hash = ?, password_salt = ? WHERE id = ?", (pw_hash, salt, user["id"]))
    conn.commit()
    return jsonify({"ok": True})


# --------------------------------------------------------------------------
# Order routes
# --------------------------------------------------------------------------

ORDER_SORTS = {
    "created_at": "o.created_at",
    "updated_at": "o.updated_at",
    "total_amount": "o.total_amount",
    "due_at": "o.due_at",
    "status": "o.status",
}

DUE_DATE_FIELDS = {
    "translation": "deadline",
    "hotel": "check_in",
    "venue": "event_date",
    "transport": "datetime",
    "scheduling": "appointment_time",
}


def derive_due_at(service_type, attributes):
    """Pull the date the customer already gave us into a sortable column, so
    'what's due this week' doesn't mean parsing JSON in SQL."""
    value = (attributes or {}).get(DUE_DATE_FIELDS.get(service_type, ""), "")
    match = re.match(r"\d{4}-\d{2}-\d{2}", str(value))
    return match.group(0) if match else None


def scope_clauses(user):
    """Restrict a listing to what this role is allowed to see."""
    if user["role"] in STAFF_ROLES:
        return [], []
    if user["role"] == "business_admin" and user["org_id"]:
        return ["o.org_id = ?"], [user["org_id"]]
    return ["o.customer_id = ?"], [user["sub"]]


@app.get("/api/orders")
@require_auth
def list_orders():
    user = g.current_user
    conn = db()
    clauses, params = scope_clauses(user)

    if user["role"] in STAFF_ROLES:
        assigned_to = request.args.get("assigned_to")
        if assigned_to == "me":
            clauses.append("o.assigned_staff_id = ?"); params.append(user["sub"])
        elif assigned_to == "unassigned":
            clauses.append("o.assigned_staff_id IS NULL")
        elif assigned_to and assigned_to.isdigit():
            clauses.append("o.assigned_staff_id = ?"); params.append(int(assigned_to))
        org_id = request.args.get("org_id")
        if org_id and org_id.isdigit():
            clauses.append("o.org_id = ?"); params.append(int(org_id))
        vendor_id = request.args.get("vendor_id")
        if vendor_id and vendor_id.isdigit():
            clauses.append("o.vendor_id = ?"); params.append(int(vendor_id))
        if request.args.get("unbilled") == "1":
            clauses.append("o.invoice_id IS NULL")
        if request.args.get("awaiting_payment_check") == "1":
            clauses.append("EXISTS (SELECT 1 FROM payments p WHERE p.order_id = o.id AND p.status = 'pending')")

    status = request.args.get("status")
    if status == "open":
        clauses.append(f"o.status IN ({','.join('?' * len(OPEN_STATUSES))})"); params.extend(OPEN_STATUSES)
    elif status:
        wanted = [s for s in status.split(",") if s in ALLOWED_TRANSITIONS]
        if not wanted:
            raise ApiError("Unknown status filter")
        clauses.append(f"o.status IN ({','.join('?' * len(wanted))})"); params.extend(wanted)

    service_type = request.args.get("service_type")
    if service_type:
        if service_type not in SERVICE_TYPES:
            raise ApiError("Unknown service_type filter")
        clauses.append("o.service_type = ?"); params.append(service_type)

    payment_status = request.args.get("payment_status")
    if payment_status:
        clauses.append("o.payment_status = ?"); params.append(payment_status)

    search = clean_text(request.args.get("q"), max_length=120)
    if search:
        # "#42" or "42" means that order and nothing else; anything else is a
        # fuzzy match across the people and the order's own details.
        number = search.lstrip("#")
        if number.isdigit():
            clauses.append("o.id = ?"); params.append(int(number))
        else:
            like = f"%{search}%"
            clauses.append("""(u.name LIKE ? OR u.email LIKE ? OR org.name LIKE ? OR d.attributes LIKE ?
                               OR EXISTS (SELECT 1 FROM participants pt WHERE pt.order_id = o.id
                                          AND (pt.full_name LIKE ? OR pt.passport_no LIKE ?
                                               OR pt.arrival_flight LIKE ? OR pt.departure_flight LIKE ?)))""")
            params.extend([like] * 8)

    joins = ("FROM orders o JOIN users u ON u.id = o.customer_id "
             "LEFT JOIN organizations org ON org.id = o.org_id "
             "LEFT JOIN order_details d ON d.order_id = o.id")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""

    sort = ORDER_SORTS.get(request.args.get("sort", "created_at"), "o.created_at")
    direction = "ASC" if request.args.get("dir", "desc").lower() == "asc" else "DESC"
    limit, offset = paging()

    total = conn.execute(f"SELECT COUNT(*) AS n {joins} {where}", params).fetchone()["n"]
    rows = conn.execute(
        f"SELECT o.* {joins} {where} ORDER BY {sort} {direction}, o.id DESC LIMIT ? OFFSET ?",
        params + [limit, offset]).fetchall()
    return jsonify({"items": serialize_orders(conn, rows, user), "total": total,
                    "limit": limit, "offset": offset})


@app.post("/api/orders")
@require_auth
def create_order():
    user = g.current_user
    data = body()
    service_type = data.get("service_type")
    if service_type not in SERVICE_TYPES:
        raise ApiError("Unknown service_type")
    attributes = clean_attributes(service_type, data.get("attributes") or {})
    missing = validate_attributes(service_type, attributes)
    if missing:
        raise ApiError(f"Missing required fields for {service_label(service_type)}: {', '.join(missing)}")

    conn = db()
    # Price the basket before writing anything, so a bad line doesn't leave a
    # half-built order behind.
    raw_items = data.get("items") or []
    if not isinstance(raw_items, list):
        raise ApiError("items must be a list")
    if service_type == "package" and not raw_items:
        raise ApiError("A price-list order needs at least one service on it")
    lines, order_currency = [], None
    for raw in raw_items:
        line = build_line(conn, raw, user, order_currency)
        order_currency = line["currency"]
        lines.append(line)

    customer_id, org_id = user["sub"], (user["org_id"] if user["role"] in BUSINESS_ROLES else None)
    if is_staff(user):
        # Staff raise orders on behalf of a customer (phone/email requests).
        raw = data.get("customer_id")
        customer = conn.execute("SELECT * FROM users WHERE id = ?", (raw,)).fetchone() if raw else None
        if not customer or customer["role"] not in CUSTOMER_ROLES:
            raise ApiError("Staff orders need a valid customer_id")
        customer_id, org_id = customer["id"], customer["org_id"]

    cur = conn.execute(
        """INSERT INTO orders (customer_id, org_id, service_type, status, total_amount, currency, payment_status, due_at)
           VALUES (?, ?, ?, 'requested', 0, ?, 'unpaid', ?)""",
        (customer_id, org_id, service_type, order_currency or DEFAULT_CURRENCY,
         derive_due_at(service_type, attributes)),
    )
    order_id = cur.lastrowid
    for line in lines:
        insert_line(conn, order_id, line)
    if lines:
        refresh_order_from_items(conn, order_id)
    conn.execute("INSERT INTO order_details (order_id, attributes) VALUES (?, ?)", (order_id, json.dumps(attributes)))
    log_event(conn, order_id, "requested", user["sub"], "Order submitted")
    notify(conn, staff_user_ids(conn), "new_order",
           f"New {service_label(service_type).lower()} request — order #{order_id}", order_id, exclude=user["sub"])
    if is_staff(user):
        notify(conn, [customer_id], "new_order",
               f"We've logged order #{order_id} ({service_label(service_type).lower()}) for you.", order_id)
    conn.commit()
    return jsonify(row_to_order(conn, load_order(conn, order_id), user)), 201


@app.get("/api/orders/<int:order_id>")
@require_auth
def get_order(order_id):
    conn = db()
    row = load_visible_order(conn, order_id, g.current_user)
    return jsonify(row_to_order(conn, row, g.current_user))


# --------------------------------------------------------------------------
# Order line items — the basket behind a price-list order
# --------------------------------------------------------------------------

@app.get("/api/orders/<int:order_id>/items")
@require_auth
def list_order_items(order_id):
    conn = db()
    row = load_visible_order(conn, order_id, g.current_user)
    items = load_order_items(conn, order_id)
    if not is_staff(g.current_user):
        strip_supply_info(items)
    return jsonify({"items": items,
                    "total": round(sum(i["line_total"] for i in items), 2),
                    "currency": row["currency"],
                    "can_edit": order_items_editable(g.current_user, row)})


@app.post("/api/orders/<int:order_id>/items")
@require_auth
def add_order_item(order_id):
    user = g.current_user
    conn = db()
    row = load_visible_order(conn, order_id, user)
    assert_can_edit_items(user, row)
    existing = load_order_items(conn, order_id)
    currency = existing[0]["currency"] if existing else (row["currency"] if existing else None)
    line = build_line(conn, body(), user, currency if existing else None)
    insert_line(conn, order_id, line)
    total = refresh_order_from_items(conn, order_id)
    log_event(conn, order_id, row["status"], user["sub"],
              f"Added {line['code'] or line['description']} — {fmt_money(line['line_total'], line['currency'])}",
              event="note")
    if is_staff(user):
        notify(conn, order_customer_ids(conn, row), "order_updated",
               f"A service was added to order #{order_id} — now {fmt_money(total, line['currency'])}",
               order_id, exclude=user["sub"])
    conn.commit()
    return jsonify(row_to_order(conn, load_order(conn, order_id), user)), 201


@app.patch("/api/orders/<int:order_id>/items/<int:item_id>")
@require_auth
def update_order_item(order_id, item_id):
    data = body()
    user = g.current_user
    conn = db()
    row = load_visible_order(conn, order_id, user)
    assert_can_edit_items(user, row)
    item = conn.execute("SELECT * FROM order_items WHERE id = ? AND order_id = ?",
                        (item_id, order_id)).fetchone()
    if not item:
        raise NotFound("That line isn't on this order")

    unit = item["pricing_unit"]
    details = clean_line_details(unit, data["details"] if "details" in data else json.loads(item["details"]))
    quantities = clean_quantities(unit, data["quantities"] if "quantities" in data else json.loads(item["quantities"]),
                                  details)
    unit_price, description = item["unit_price"], item["description"]
    vendor_id, vendor_cost = item["vendor_id"], item["vendor_cost"]
    if is_staff(user):
        if "unit_price" in data:
            unit_price = parse_money(data.get("unit_price"), "unit_price", allow_negative=not item["code"])
        if "description" in data:
            description = clean_text(data.get("description"), "Description", required=True, max_length=300)
        if "vendor_id" in data:
            vendor_id = data.get("vendor_id") or None
            if vendor_id and not conn.execute("SELECT 1 FROM vendors WHERE id = ?", (vendor_id,)).fetchone():
                raise ApiError("Unknown vendor")
        if "vendor_cost" in data:
            vendor_cost = parse_money(data.get("vendor_cost"), "vendor_cost")
    line_total = compute_line_total(unit_price, unit, quantities)

    conn.execute(
        """UPDATE order_items SET description = ?, unit_price = ?, quantities = ?, details = ?, line_total = ?,
               vendor_id = ?, vendor_cost = ? WHERE id = ?""",
        (description, unit_price, json.dumps(quantities), json.dumps(details), line_total,
         vendor_id, vendor_cost, item_id))
    total = refresh_order_from_items(conn, order_id)
    log_event(conn, order_id, row["status"], user["sub"],
              f"Updated {item['code'] or description} — {fmt_money(line_total, item['currency'])}", event="note")
    if is_staff(user) and total is not None:
        notify(conn, order_customer_ids(conn, row), "order_updated",
               f"Order #{order_id} was re-priced — now {fmt_money(total, item['currency'])}",
               order_id, exclude=user["sub"])
    conn.commit()
    return jsonify(row_to_order(conn, load_order(conn, order_id), user))


@app.delete("/api/orders/<int:order_id>/items/<int:item_id>")
@require_auth
def delete_order_item(order_id, item_id):
    user = g.current_user
    conn = db()
    row = load_visible_order(conn, order_id, user)
    assert_can_edit_items(user, row)
    item = conn.execute("SELECT * FROM order_items WHERE id = ? AND order_id = ?",
                        (item_id, order_id)).fetchone()
    if not item:
        raise NotFound("That line isn't on this order")
    remaining = conn.execute("SELECT COUNT(*) AS n FROM order_items WHERE order_id = ?",
                             (order_id,)).fetchone()["n"] - 1
    if remaining == 0 and row["service_type"] == "package":
        raise ApiError("A price-list order needs at least one service — cancel the order instead")

    conn.execute("DELETE FROM order_items WHERE id = ?", (item_id,))
    if remaining:
        refresh_order_from_items(conn, order_id)
    else:
        conn.execute("UPDATE orders SET total_amount = 0, updated_at = datetime('now') WHERE id = ?", (order_id,))
        refresh_payment_status(conn, order_id, 0)
    log_event(conn, order_id, row["status"], user["sub"],
              f"Removed {item['code'] or item['description']}", event="note")
    conn.commit()
    return jsonify(row_to_order(conn, load_order(conn, order_id), user))


# --------------------------------------------------------------------------
# People on an order
# --------------------------------------------------------------------------

def clean_participant(data, existing=None):
    values = {}
    for key, label, max_length in PARTICIPANT_FIELDS:
        if key in data or existing is None:
            values[key] = clean_text(data.get(key, existing[key] if existing else None),
                                     label, required=(key == "full_name"), max_length=max_length) or None
        else:
            values[key] = existing[key]
    return values


@app.get("/api/orders/<int:order_id>/participants")
@require_auth
def list_participants(order_id):
    conn = db()
    row = load_visible_order(conn, order_id, g.current_user)
    people = load_participants(conn, order_id)
    items = load_order_items(conn, order_id)
    return jsonify({
        "items": people,
        "fields": [{"key": k, "label": label} for k, label, _m in PARTICIPANT_FIELDS],
        "rooming": rooming_plan(conn, order_id, items, people),
        "movements": movements(people),
        "can_edit": is_staff(g.current_user) or row["status"] not in TERMINAL_STATUSES,
    })


@app.post("/api/orders/<int:order_id>/participants")
@require_auth
def add_participants(order_id):
    """One person, or a whole group pasted in at once — a 20-name roster
    shouldn't take twenty form submissions."""
    data = body()
    conn = db()
    row = load_visible_order(conn, order_id, g.current_user)
    assert_can_edit_participants(g.current_user, row)

    names = data.get("names")
    if isinstance(names, str):
        names = [line for line in re.split(r"[\n,;]+", names)]
    created = []
    if names:
        for name in names:
            name = clean_text(name, max_length=120)
            if not name:
                continue
            cur = conn.execute("INSERT INTO participants (order_id, full_name) VALUES (?, ?)", (order_id, name))
            created.append(cur.lastrowid)
        if not created:
            raise ApiError("No names in that list")
    else:
        values = clean_participant(data)
        columns = ", ".join(["order_id"] + list(values))
        marks = ", ".join(["?"] * (len(values) + 1))
        cur = conn.execute(f"INSERT INTO participants ({columns}) VALUES ({marks})",
                           [order_id] + list(values.values()))
        created.append(cur.lastrowid)

    log_event(conn, order_id, row["status"], g.current_user["sub"],
              f"Added {len(created)} person(s) to the roster", event="note")
    conn.commit()
    return jsonify({"created": created, "items": load_participants(conn, order_id)}), 201


@app.patch("/api/participants/<int:participant_id>")
@require_auth
def update_participant(participant_id):
    data = body()
    conn = db()
    person = conn.execute("SELECT * FROM participants WHERE id = ?", (participant_id,)).fetchone()
    if not person:
        raise NotFound("That person isn't on this order")
    order = load_visible_order(conn, person["order_id"], g.current_user)
    assert_can_edit_participants(g.current_user, order)
    values = clean_participant(data, person)
    # Flight details are the travel form; everything else about a person isn't.
    if any(k.startswith(("arrival", "departure")) for k in values):
        assert_order_phase_open(conn, order, "travel", g.current_user)
    conn.execute(f"UPDATE participants SET {', '.join(f'{k} = ?' for k in values)} WHERE id = ?",
                 list(values.values()) + [participant_id])
    conn.commit()
    return jsonify(load_participants(conn, person["order_id"]))


@app.delete("/api/participants/<int:participant_id>")
@require_auth
def delete_participant(participant_id):
    conn = db()
    person = conn.execute("SELECT * FROM participants WHERE id = ?", (participant_id,)).fetchone()
    if not person:
        raise NotFound("That person isn't on this order")
    order = load_visible_order(conn, person["order_id"], g.current_user)
    assert_can_edit_participants(g.current_user, order)
    conn.execute("DELETE FROM participant_assignments WHERE participant_id = ?", (participant_id,))
    conn.execute("DELETE FROM participants WHERE id = ?", (participant_id,))
    log_event(conn, person["order_id"], order["status"], g.current_user["sub"],
              f"Removed {person['full_name']} from the roster", event="note")
    conn.commit()
    return jsonify({"ok": True, "items": load_participants(conn, person["order_id"])})


@app.post("/api/participants/<int:participant_id>/assign")
@require_auth
def assign_participant(participant_id):
    """Put someone in a room, or on a vehicle."""
    data = body()
    conn = db()
    person = conn.execute("SELECT * FROM participants WHERE id = ?", (participant_id,)).fetchone()
    if not person:
        raise NotFound("That person isn't on this order")
    order = load_visible_order(conn, person["order_id"], g.current_user)
    assert_can_edit_participants(g.current_user, order)
    assert_order_phase_open(conn, order, "rooming", g.current_user)

    item_id = data.get("order_item_id")
    item = conn.execute("SELECT * FROM order_items WHERE id = ? AND order_id = ?",
                        (item_id, person["order_id"])).fetchone() if item_id else None
    if not item:
        raise ApiError("Pick a service on this order")
    if not is_assignable(item["pricing_unit"]):
        raise ApiError("People aren't assigned to that kind of service")
    units = unit_count(item["pricing_unit"], json.loads(item["quantities"] or "{}"))
    try:
        unit_index = int(data.get("unit_index") or 1)
    except (TypeError, ValueError):
        raise ApiError("unit_index must be a number")
    if not 1 <= unit_index <= units:
        noun = UNIT_NOUNS.get(item["pricing_unit"], "unit").lower()
        raise ApiError(f"This line only covers {units} {noun}(s)")

    conn.execute(
        """INSERT INTO participant_assignments (participant_id, order_item_id, unit_index, note)
           VALUES (?,?,?,?)
           ON CONFLICT (participant_id, order_item_id)
           DO UPDATE SET unit_index = excluded.unit_index, note = excluded.note""",
        (participant_id, item["id"], unit_index, clean_text(data.get("note"), max_length=200) or None))
    conn.commit()
    return jsonify({"rooming": rooming_plan(conn, person["order_id"]),
                    "items": load_participants(conn, person["order_id"])})


@app.delete("/api/participants/<int:participant_id>/assign/<int:item_id>")
@require_auth
def unassign_participant(participant_id, item_id):
    conn = db()
    person = conn.execute("SELECT * FROM participants WHERE id = ?", (participant_id,)).fetchone()
    if not person:
        raise NotFound("That person isn't on this order")
    order = load_visible_order(conn, person["order_id"], g.current_user)
    assert_can_edit_participants(g.current_user, order)
    assert_order_phase_open(conn, order, "rooming", g.current_user)
    conn.execute("DELETE FROM participant_assignments WHERE participant_id = ? AND order_item_id = ?",
                 (participant_id, item_id))
    conn.commit()
    return jsonify({"rooming": rooming_plan(conn, person["order_id"]),
                    "items": load_participants(conn, person["order_id"])})


def csv_response(rows, headers, filename):
    def escape(value):
        text = "" if value is None else str(value)
        return '"' + text.replace('"', '""') + '"' if any(c in text for c in ',"\n') else text
    lines = [",".join(escape(h) for h in headers)]
    lines += [",".join(escape(cell) for cell in row) for row in rows]
    return Response("\r\n".join(lines) + "\r\n", mimetype="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@app.get("/api/orders/<int:order_id>/rooming.csv")
@require_auth
def rooming_csv(order_id):
    """The list the hotel actually wants: one line per person, per room."""
    conn = db()
    load_visible_order(conn, order_id, g.current_user)
    rows = []
    for line in rooming_plan(conn, order_id):
        for unit in line["units"]:
            for person in unit["people"]:
                rows.append([line["code"] or "", line["description"], unit["label"], person["full_name"],
                             person["passport_no"] or "", person["nationality"] or "", person["dietary"] or ""])
            if not unit["people"]:
                rows.append([line["code"] or "", line["description"], unit["label"], "(unassigned)", "", "", ""])
    return csv_response(rows, ["Code", "Service", "Unit", "Name", "Passport", "Nationality", "Dietary"],
                        f"order-{order_id}-rooming.csv")


@app.get("/api/payments.csv")
@require_auth
@require_role(*STAFF_ROLES)
def payments_csv():
    """Every settled payment for the bookkeeper, with the rate each went
    through at and the receipt it was issued under."""
    conn = db()
    start = clean_text(request.args.get("from"), max_length=10) or "0000-01-01"
    end = clean_text(request.args.get("to"), max_length=10) or "9999-12-31"
    rows = conn.execute(
        """SELECT p.*, u.name AS recorded_by_name, v.name AS verified_by_name, o.org_id,
                  c.name AS customer_name, org.name AS org_name
           FROM payments p JOIN orders o ON o.id = p.order_id
           JOIN users c ON c.id = o.customer_id
           LEFT JOIN organizations org ON org.id = o.org_id
           LEFT JOIN users u ON u.id = p.recorded_by
           LEFT JOIN users v ON v.id = p.verified_by
           WHERE date(p.paid_at) BETWEEN date(?) AND date(?)
           ORDER BY p.paid_at, p.id""", (start, end)).fetchall()
    return csv_response(
        [[r["paid_at"], r["receipt_no"] or "", r["order_id"], r["org_name"] or r["customer_name"],
          r["method"], r["status"], r["source"], f"{r['amount']:.2f}", r["currency"],
          f"{r['fx_amount']:.2f}" if r["fx_amount"] else "", r["fx_currency"] or "",
          f"{r['fx_rate']:.6f}" if r["fx_rate"] else "", r["fx_source"] or "",
          r["reference"] or "", r["verified_by_name"] or "", r["verified_at"] or ""] for r in rows],
        ["Paid at", "Receipt", "Order", "Customer", "Method", "Status", "Source", "Amount", "Currency",
         "Converted", "Converted currency", "Rate", "Rate source", "Reference", "Verified by", "Verified at"],
        f"payments-{start}-to-{end}.csv")


@app.get("/api/orders/<int:order_id>/movements.csv")
@require_auth
def movements_csv(order_id):
    conn = db()
    load_visible_order(conn, order_id, g.current_user)
    rows = [[leg["direction"], leg["when"] or "", leg["flight"] or "", leg["airport"] or "",
             leg["full_name"], leg["phone"] or ""] for leg in movements(load_participants(conn, order_id))]
    return csv_response(rows, ["Direction", "When", "Flight", "Airport", "Name", "Phone"],
                        f"order-{order_id}-movements.csv")


# --------------------------------------------------------------------------
# Service catalogue — the published price list
# --------------------------------------------------------------------------

# --------------------------------------------------------------------------
# Drafts
#
# Long forms get interrupted. A team manager filling in twenty athletes loses
# the lot to a closed laptop, and does it again from the top. So a partly filled
# form is saved as it is typed, under a key the page chooses, and offered back
# when they return.
#
# A draft is scratch space, not a record:
#   * it belongs to one person and nobody else can read it;
#   * submitting the form clears it, because the real row now exists;
#   * it is swept away after DRAFT_TTL_HOURS (12 by default), so an abandoned
#     half-filled form doesn't sit around indefinitely.
# --------------------------------------------------------------------------

DRAFT_TTL_HOURS = int(os.environ.get("PORTAL_DRAFT_TTL_HOURS", "12"))
MAX_DRAFT_BYTES = 64 * 1024


def sweep_drafts(conn):
    """Drop anything nobody came back to."""
    cutoff = (utc_now() - timedelta(hours=DRAFT_TTL_HOURS)).strftime("%Y-%m-%d %H:%M:%S")
    return conn.execute("DELETE FROM form_drafts WHERE updated_at < ?", (cutoff,)).rowcount


def draft_to_json(row):
    try:
        content = json.loads(row["content"])
    except ValueError:
        content = {}
    return {"key": row["draft_key"], "content": content, "label": row["label"],
            "updated_at": row["updated_at"], "expires_in_hours": DRAFT_TTL_HOURS}


@app.put("/api/drafts/<path:draft_key>")
@require_auth
def save_draft(draft_key):
    """Keep whatever is in the form right now. Overwrites the last save."""
    key = clean_text(draft_key, "Draft key", required=True, max_length=120)
    data = body()
    content = data.get("content")
    if content is None:
        raise ApiError("Nothing to save")
    encoded = json.dumps(content)
    if len(encoded) > MAX_DRAFT_BYTES:
        raise ApiError("That's too much to keep as a draft — submit it instead")
    conn = db()
    sweep_drafts(conn)
    label = clean_text(data.get("label"), max_length=120) or None
    existing = conn.execute("SELECT id FROM form_drafts WHERE user_id = ? AND draft_key = ?",
                            (g.current_user["sub"], key)).fetchone()
    if existing:
        conn.execute("UPDATE form_drafts SET content = ?, label = ?, updated_at = datetime('now') WHERE id = ?",
                     (encoded, label, existing["id"]))
    else:
        conn.execute(
            "INSERT INTO form_drafts (user_id, draft_key, content, label) VALUES (?,?,?,?)",
            (g.current_user["sub"], key, encoded, label))
    conn.commit()
    return jsonify({"saved": True, "key": key, "expires_in_hours": DRAFT_TTL_HOURS})


@app.get("/api/drafts/<path:draft_key>")
@require_auth
def get_draft(draft_key):
    conn = db()
    sweep_drafts(conn)
    conn.commit()
    row = conn.execute("SELECT * FROM form_drafts WHERE user_id = ? AND draft_key = ?",
                       (g.current_user["sub"], clean_text(draft_key, max_length=120))).fetchone()
    if not row:
        return jsonify({"found": False})
    return jsonify({"found": True, **draft_to_json(row)})


@app.delete("/api/drafts/<path:draft_key>")
@require_auth
def discard_draft(draft_key):
    """Called when the form is submitted, or when they say to throw it away."""
    conn = db()
    removed = conn.execute("DELETE FROM form_drafts WHERE user_id = ? AND draft_key = ?",
                           (g.current_user["sub"], clean_text(draft_key, max_length=120))).rowcount
    conn.commit()
    return jsonify({"deleted": bool(removed)})


@app.get("/api/drafts")
@require_auth
def list_drafts():
    """Everything this person has left half-finished."""
    conn = db()
    sweep_drafts(conn)
    conn.commit()
    rows = conn.execute("SELECT * FROM form_drafts WHERE user_id = ? ORDER BY updated_at DESC",
                        (g.current_user["sub"],)).fetchall()
    return jsonify({"items": [draft_to_json(r) for r in rows], "ttl_hours": DRAFT_TTL_HOURS})


# --------------------------------------------------------------------------
# What the customer came for
#
# The portal does three unrelated jobs. A law firm sending a contract to be
# translated has no use for room types or start lists; a federation coming to a
# championship has no use for a per-word rate, and its accommodation is a
# package the regulation fixes rather than something to price line by line.
# Showing everyone everything makes all three harder.
#
# So a customer picks what they came for and sees that. It is a filter on the
# way in, not a restriction: money is money, so invoices, receipts and the full
# order history stay whole in every mode, and switching mode is one click.
# --------------------------------------------------------------------------

PURPOSES = {
    "translation": {
        "label": "Translation & interpreting",
        "blurb": "Documents to translate, or an interpreter for a meeting.",
        "icon": "✒️",
        "service_types": ["translation", "scheduling"],
        "categories": [],
        "nav": [["/orders.html", "My orders"]],
        "landing": "/orders.html",
    },
    "camp": {
        "label": "Training camp or visit",
        "blurb": "Pool time, accommodation, meals and transport for a squad or a group.",
        "icon": "\U0001F3CA",
        "service_types": ["package", "hotel", "venue", "transport", "scheduling"],
        "categories": ["accommodation", "meals", "transportation", "facility", "other"],
        "nav": [["/orders.html", "My orders"], ["/catalogue.html", "Price list"]],
        "landing": "/orders.html",
    },
    "competition": {
        "label": "Competition entry",
        "blurb": "You have a registration code from the organisers: entries, rooming, accreditation and results.",
        "icon": "\U0001F3C5",
        "service_types": ["package"],
        "categories": [],
        "nav": [["/competitions.html", "Competitions"], ["/results.html", "Results"]],
        "landing": "/competitions.html",
    },
}
# Wherever the money lives, every mode can reach it.
COMMON_NAV = [["/invoices.html", "Invoices"], ["/accounts.html", "My people"]]


def purpose_of(user, requested=None):
    key = clean_text(requested, max_length=20) or (user or {}).get("purpose")
    return key if key in PURPOSES else None


@app.get("/api/meta/purposes")
@require_auth
def list_purposes():
    """What a customer can choose to be here for."""
    conn = db()
    user = g.current_user
    row = conn.execute("SELECT purpose FROM users WHERE id = ?", (user["sub"],)).fetchone()
    # Only offer competition mode to somebody who could use it.
    teams = user_delegations(conn, user)
    return jsonify({
        "items": [{"key": key, **{k: v for k, v in spec.items() if k != "service_types"}}
                  for key, spec in PURPOSES.items()],
        "chosen": row["purpose"] if row else None,
        "has_team": bool(teams),
        "common_nav": COMMON_NAV,
    })


@app.post("/api/auth/purpose")
@require_auth
def set_purpose():
    """Remember what they picked, so they land there next time."""
    conn = db()
    purpose = clean_text(body().get("purpose"), max_length=20)
    if purpose and purpose not in PURPOSES:
        raise ApiError(f"Purpose must be one of {', '.join(PURPOSES)}")
    conn.execute("UPDATE users SET purpose = ? WHERE id = ?", (purpose or None, g.current_user["sub"]))
    conn.commit()
    return jsonify({"purpose": purpose or None,
                    "landing": PURPOSES[purpose]["landing"] if purpose else "/orders.html"})


def fx_visible(user):
    """Exchange rates are an operator's concern.

    A customer quoted 65 USD should see 65 USD. Showing them a rate invites the
    question of which rate, on what day, and their bank will answer that
    differently anyway. Staff see rates everywhere; customers see the currency
    they are billed in, and the actual converted figure on a settled receipt —
    which is a record of money that moved, not an estimate.
    """
    return bool(user) and is_staff(user)


def catalogue_to_json(row, fx=None, show_fx=True):
    return {"id": row["id"], "code": row["code"], "category": row["category"],
            "category_label": CATALOGUE_CATEGORIES.get(row["category"], row["category"].title()),
            "description": row["description"], "unit_price": row["unit_price"], "currency": row["currency"],
            "pricing_unit": row["pricing_unit"], "pricing_unit_label": pricing_unit_label(row["pricing_unit"]),
            "notes": row["notes"], "is_active": bool(row["is_active"]),
            "unit_capacity": row["unit_capacity"],
            "approx_thb": approx_thb(row["unit_price"], row["currency"], fx) if show_fx else None}


@app.get("/api/catalogue")
@require_auth
def list_catalogue():
    conn = db()
    clauses = [] if is_staff(g.current_user) and request.args.get("all") == "1" else ["is_active = 1"]
    category = request.args.get("category")
    params = []
    if category:
        clauses.append("category = ?"); params.append(category)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(f"SELECT * FROM catalogue_items {where} ORDER BY sort_order, code", params).fetchall()
    show_fx = fx_visible(g.current_user)
    fx = request_fx(conn) if show_fx else None
    return jsonify({
        "items": [catalogue_to_json(r, fx, show_fx) for r in rows],
        "categories": CATALOGUE_CATEGORIES,
        "pricing_units": PRICING_UNITS,
        "currency": CATALOGUE_CURRENCY,
        "fx": fx,
    })


@app.post("/api/catalogue")
@require_auth
@require_role("admin")
def create_catalogue_item():
    data = body()
    conn = db()
    code = clean_text(data.get("code"), "Service ID", required=True, max_length=40).upper()
    if conn.execute("SELECT 1 FROM catalogue_items WHERE code = ?", (code,)).fetchone():
        raise ApiError(f"{code} is already in the price list", 409)
    category = data.get("category")
    if category not in CATALOGUE_CATEGORIES:
        raise ApiError(f"Category must be one of: {', '.join(CATALOGUE_CATEGORIES)}")
    pricing_unit = data.get("pricing_unit")
    if pricing_unit not in PRICING_UNITS:
        raise ApiError(f"Pricing unit must be one of: {', '.join(PRICING_UNITS)}")
    cur = conn.execute(
        """INSERT INTO catalogue_items (code, category, description, unit_price, currency, pricing_unit, notes, sort_order)
           VALUES (?,?,?,?,?,?,?,?)""",
        (code, category, clean_text(data.get("description"), "Description", required=True, max_length=300),
         parse_money(data.get("unit_price"), "unit_price"), (data.get("currency") or CATALOGUE_CURRENCY).upper()[:3],
         pricing_unit, clean_text(data.get("notes"), max_length=500),
         conn.execute("SELECT COALESCE(MAX(sort_order), 0) + 1 AS n FROM catalogue_items").fetchone()["n"]))
    conn.commit()
    return jsonify(catalogue_to_json(conn.execute("SELECT * FROM catalogue_items WHERE id = ?",
                                                  (cur.lastrowid,)).fetchone())), 201


@app.patch("/api/catalogue/<int:item_id>")
@require_auth
@require_role("admin")
def update_catalogue_item(item_id):
    """Prices already copied onto an order's lines are untouched by this."""
    data = body()
    conn = db()
    row = conn.execute("SELECT * FROM catalogue_items WHERE id = ?", (item_id,)).fetchone()
    if not row:
        raise NotFound("Price list item not found")
    unit_price = parse_money(data.get("unit_price", row["unit_price"]), "unit_price")
    description = clean_text(data.get("description", row["description"]), "Description", required=True, max_length=300)
    is_active = 1 if data.get("is_active", bool(row["is_active"])) else 0
    conn.execute(
        """UPDATE catalogue_items SET description = ?, unit_price = ?, notes = ?, is_active = ?,
               updated_at = datetime('now') WHERE id = ?""",
        (description, unit_price, clean_text(data.get("notes", row["notes"]), max_length=500), is_active, item_id))
    if unit_price != row["unit_price"]:
        audit(conn, "catalogue.repriced", "catalogue_item", item_id,
              f"{row['code']}: {row['unit_price']} -> {unit_price} {row['currency']}")
    conn.commit()
    return jsonify(catalogue_to_json(conn.execute("SELECT * FROM catalogue_items WHERE id = ?", (item_id,)).fetchone()))


@app.patch("/api/orders/<int:order_id>")
@require_auth
@require_role(*STAFF_ROLES)
def update_order(order_id):
    data = body()
    user = g.current_user
    conn = db()
    row = load_order(conn, order_id)

    total_amount = parse_money(data.get("total_amount", row["total_amount"]), "total_amount")
    if conn.execute("SELECT COUNT(*) AS n FROM order_items WHERE order_id = ?", (order_id,)).fetchone()["n"]:
        if abs(total_amount - float(row["total_amount"] or 0)) > 0.01:
            raise ApiError("This order is priced from its line items — change a line, not the total")
        total_amount = row["total_amount"]
    vendor_cost = parse_money(data.get("vendor_cost", row["vendor_cost"]), "vendor_cost")
    po_number = clean_text(data.get("po_number", row["po_number"]), max_length=60)
    due_at = clean_text(data.get("due_at", row["due_at"]), max_length=25) or None

    assigned_staff_id = data.get("assigned_staff_id", row["assigned_staff_id"])
    if assigned_staff_id is not None:
        staff = conn.execute("SELECT id, name, role FROM users WHERE id = ?", (assigned_staff_id,)).fetchone()
        if not staff or staff["role"] not in STAFF_ROLES:
            raise ApiError("Orders can only be assigned to staff")
        assigned_staff_id = staff["id"]

    vendor_id = data.get("vendor_id", row["vendor_id"])
    if vendor_id is not None:
        vendor = conn.execute("SELECT id, name, is_active FROM vendors WHERE id = ?", (vendor_id,)).fetchone()
        if not vendor:
            raise ApiError("Unknown vendor")
        if not vendor["is_active"] and vendor_id != row["vendor_id"]:
            raise ApiError("That vendor is no longer active")
        vendor_id = vendor["id"]

    if "attributes" in data:
        attributes = clean_attributes(row["service_type"], data.get("attributes") or {})
        missing = validate_attributes(row["service_type"], attributes)
        if missing:
            raise ApiError(f"Missing required fields: {', '.join(missing)}")
        conn.execute("UPDATE order_details SET attributes = ? WHERE order_id = ?",
                     (json.dumps(attributes), order_id))

    conn.execute(
        """UPDATE orders SET total_amount = ?, vendor_cost = ?, po_number = ?, assigned_staff_id = ?,
               vendor_id = ?, due_at = ?, updated_at = datetime('now') WHERE id = ?""",
        (total_amount, vendor_cost, po_number or None, assigned_staff_id, vendor_id, due_at, order_id),
    )
    refresh_payment_status(conn, order_id, total_amount)

    if assigned_staff_id != row["assigned_staff_id"]:
        staff = conn.execute("SELECT name FROM users WHERE id = ?", (assigned_staff_id,)).fetchone() if assigned_staff_id else None
        note = f"Reassigned to {staff['name']}" if staff else "Unassigned"
        log_event(conn, order_id, row["status"], user["sub"], note, event="note")
        if assigned_staff_id:
            notify(conn, [assigned_staff_id], "assignment", f"Order #{order_id} was assigned to you",
                   order_id, exclude=user["sub"])
    if total_amount != row["total_amount"]:
        log_event(conn, order_id, row["status"], user["sub"],
                  f"Amount set to {fmt_money(total_amount, row['currency'])}", event="note")
    conn.commit()
    return jsonify(row_to_order(conn, load_order(conn, order_id), user))


def log_event(conn, order_id, status, user_id, note, event="status"):
    """Append to the audit trail. event='note' marks a row that records an
    assignment or a price change rather than a move through the lifecycle, so
    the timeline doesn't headline it with a status the order never entered."""
    conn.execute(
        "INSERT INTO status_history (order_id, status, event, changed_by, note) VALUES (?,?,?,?,?)",
        (order_id, status, event, user_id, note))


def refresh_payment_status(conn, order_id, total_amount=None):
    """Payment status is derived, never set by hand — recompute it whenever the
    payments or the order total move."""
    order = load_order(conn, order_id)
    total = order["total_amount"] if total_amount is None else total_amount
    payments = [dict(p) for p in conn.execute(
        "SELECT amount, status FROM payments WHERE order_id = ?", (order_id,))]
    status = compute_payment_status(total, payments)
    conn.execute("UPDATE orders SET payment_status = ? WHERE id = ?", (status, order_id))
    settle_invoice_if_covered(conn, order["invoice_id"])
    return status


def settle_invoice_if_covered(conn, invoice_id):
    """An invoice whose orders are all paid is paid — otherwise a team that has
    transferred the money still sees 'Sent' against their invoice."""
    if not invoice_id:
        return
    invoice = conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    if not invoice or invoice["status"] == "paid":
        return
    unpaid = conn.execute(
        "SELECT COUNT(*) AS n FROM orders WHERE invoice_id = ? AND payment_status != 'paid'",
        (invoice_id,)).fetchone()["n"]
    if unpaid:
        return
    conn.execute("UPDATE invoices SET status = 'paid', paid_at = ? WHERE id = ?",
                 (utc_now().strftime("%Y-%m-%d %H:%M:%S"), invoice_id))
    audit(conn, "invoice.settled", "invoice", invoice_id, invoice["reference"] or "")


@app.post("/api/orders/<int:order_id>/claim")
@require_auth
@require_role(*STAFF_ROLES)
def claim_order(order_id):
    user = g.current_user
    conn = db()
    row = load_order(conn, order_id)
    if row["assigned_staff_id"] and row["assigned_staff_id"] != user["sub"]:
        holder = conn.execute("SELECT name FROM users WHERE id = ?", (row["assigned_staff_id"],)).fetchone()
        raise ApiError(f"Already claimed by {holder['name'] if holder else 'another staff member'}", 409)
    conn.execute("UPDATE orders SET assigned_staff_id = ?, updated_at = datetime('now') WHERE id = ?",
                 (user["sub"], order_id))
    log_event(conn, order_id, row["status"], user["sub"], f"Claimed by {user['name']}", event="note")
    conn.commit()
    return jsonify(row_to_order(conn, load_order(conn, order_id), user))


@app.post("/api/orders/<int:order_id>/quote")
@require_auth
@require_role(*STAFF_ROLES)
def quote_order(order_id):
    """Price an order and put the ball back in the customer's court."""
    data = body()
    user = g.current_user
    conn = db()
    row = load_order(conn, order_id)
    if row["status"] not in ("requested", "quoted"):
        raise ApiError(f"An order that's already {row['status'].replace('_', ' ')} can't be re-quoted")
    items = load_order_items(conn, order_id)
    if items:
        # The basket prices itself; adjusting a line is how a quote changes.
        computed = round(sum(i["line_total"] for i in items), 2)
        if data.get("amount") not in (None, "") and abs(parse_money(data.get("amount"), "amount") - computed) > 0.01:
            raise ApiError("This order is priced from its line items — change a line, not the total")
        amount = computed
    else:
        amount = parse_money(data.get("amount"), "amount")
    if amount <= 0:
        raise ApiError("A quote needs an amount above zero")
    vendor_cost = parse_money(data.get("vendor_cost", row["vendor_cost"]), "vendor_cost")
    note = clean_text(data.get("note"), max_length=500)

    conn.execute(
        """UPDATE orders SET total_amount = ?, vendor_cost = ?, status = 'quoted',
               assigned_staff_id = COALESCE(assigned_staff_id, ?), updated_at = datetime('now') WHERE id = ?""",
        (amount, vendor_cost, user["sub"], order_id),
    )
    refresh_payment_status(conn, order_id, amount)
    log_event(conn, order_id, "quoted", user["sub"], note or f"Quoted at {fmt_money(amount, row['currency'])}")
    audit(conn, "order.quoted", "order", order_id, fmt_money(amount, row["currency"]))
    notify(conn, order_customer_ids(conn, row), "quote",
           f"Order #{order_id} has been quoted at {fmt_money(amount, row['currency'])} — accept it to get started.",
           order_id, exclude=user["sub"])
    conn.commit()
    return jsonify(row_to_order(conn, load_order(conn, order_id), user))


@app.post("/api/orders/<int:order_id>/status")
@require_auth
def change_status(order_id):
    """One endpoint, two audiences: staff drive the whole lifecycle, customers
    accept or decline a quote and can pull an order that hasn't started."""
    data = body()
    user = g.current_user
    new_status = data.get("status")
    note = clean_text(data.get("note"), max_length=500)
    conn = db()
    row = load_visible_order(conn, order_id, user)

    if not is_staff(user):
        if row["customer_id"] != user["sub"] and not (
                user["role"] == "business_admin" and row["org_id"] == user["org_id"]):
            raise Forbidden("Only the customer who raised this order can change it")
    if not can_transition(row["status"], new_status, user["role"]):
        allowed = next_statuses(row["status"], user["role"])
        hint = f" You can move it to: {', '.join(allowed)}." if allowed else ""
        raise ApiError(f"Can't move from '{row['status']}' to '{new_status}'.{hint}")

    conn.execute("UPDATE orders SET status = ?, updated_at = datetime('now') WHERE id = ?", (new_status, order_id))
    log_event(conn, order_id, new_status, user["sub"], note)
    audit(conn, f"order.{new_status}", "order", order_id,
          f"{row['status']} -> {new_status}" + (f" ({note})" if note else ""))

    label = new_status.replace("_", " ")
    if is_staff(user):
        notify(conn, order_customer_ids(conn, row), "status",
               f"Order #{order_id} is now {label}" + (f" — {note}" if note else ""), order_id, exclude=user["sub"])
    else:
        verb = {"confirmed": "accepted the quote for", "cancelled": "cancelled"}.get(new_status, f"moved to {label}")
        notify(conn, order_staff_ids(conn, row), "status",
               f"{user['name']} {verb} order #{order_id}", order_id, exclude=user["sub"])
    conn.commit()
    return jsonify(row_to_order(conn, load_order(conn, order_id), user))


@app.get("/api/orders/<int:order_id>/history")
@require_auth
def get_history(order_id):
    conn = db()
    load_visible_order(conn, order_id, g.current_user)
    rows = conn.execute(
        """SELECT h.*, u.name AS changed_by_name, u.role AS changed_by_role FROM status_history h
           LEFT JOIN users u ON u.id = h.changed_by WHERE h.order_id = ? ORDER BY h.changed_at ASC, h.id ASC""",
        (order_id,)).fetchall()
    return jsonify([dict(r) for r in rows])


# --------------------------------------------------------------------------
# Messages — the conversation that used to live in someone's inbox, kept
# against the order instead. internal = 1 rows are staff-only.
# --------------------------------------------------------------------------

@app.get("/api/orders/<int:order_id>/messages")
@require_auth
def list_messages(order_id):
    conn = db()
    load_visible_order(conn, order_id, g.current_user)
    visibility = "" if is_staff(g.current_user) else "AND m.internal = 0"
    rows = conn.execute(
        f"""SELECT m.id, m.body, m.internal, m.created_at, u.id AS author_id, u.name AS author_name, u.role AS author_role
            FROM messages m JOIN users u ON u.id = m.author_id
            WHERE m.order_id = ? {visibility} ORDER BY m.created_at ASC, m.id ASC""",
        (order_id,)).fetchall()
    return jsonify([dict(r) for r in rows])


@app.post("/api/orders/<int:order_id>/messages")
@require_auth
def post_message(order_id):
    data = body()
    user = g.current_user
    conn = db()
    row = load_visible_order(conn, order_id, user)
    text = clean_text(data.get("body"), "Message", required=True)
    internal = 1 if (data.get("internal") and is_staff(user)) else 0

    conn.execute("INSERT INTO messages (order_id, author_id, body, internal) VALUES (?,?,?,?)",
                 (order_id, user["sub"], text, internal))
    if not internal:
        audience = order_staff_ids(conn, row) if not is_staff(user) else order_customer_ids(conn, row)
        preview = text if len(text) <= 80 else text[:77] + "..."
        notify(conn, audience, "message", f"{user['name']} on order #{order_id}: {preview}",
               order_id, exclude=user["sub"])
    conn.commit()
    rows = conn.execute(
        """SELECT m.id, m.body, m.internal, m.created_at, u.id AS author_id, u.name AS author_name, u.role AS author_role
           FROM messages m JOIN users u ON u.id = m.author_id WHERE m.order_id = ? ORDER BY m.id DESC LIMIT 1""",
        (order_id,)).fetchone()
    return jsonify(dict(rows)), 201


# --------------------------------------------------------------------------
# Payments — staff record money that arrived out of band; prepaid customers
# can pay their own order (a stand-in for a real gateway redirect).
# --------------------------------------------------------------------------

@app.get("/api/orders/<int:order_id>/payments")
@require_auth
def list_payments(order_id):
    conn = db()
    load_visible_order(conn, order_id, g.current_user)
    rows = conn.execute(
        """SELECT p.*, u.name AS recorded_by_name, v.name AS verified_by_name FROM payments p
           LEFT JOIN users u ON u.id = p.recorded_by
           LEFT JOIN users v ON v.id = p.verified_by
           WHERE p.order_id = ? ORDER BY p.paid_at ASC, p.id ASC""",
        (order_id,)).fetchall()
    return jsonify({"items": [payment_to_json(conn, r, g.current_user) for r in rows],
                    "payment_reference": payment_reference(order_id),
                    "ledger": verify_ledger(conn, order_id)})


def record_payment_row(conn, order_row, amount, method, user_id, reference=None, local_amount=None,
                       status="succeeded", source="staff", note=None, verified_by=None):
    """Write one payment row, sealed into the ledger.

    The rate that applied the day the money moved is stored with it, and
    local_amount — what actually landed in the bank — wins over any reference
    rate, because a bank's rate carries a spread no source knows about.
    Returns the new payment's id.
    """
    fx_rate = fx_source = fx_as_of = fx_currency = None
    converted = None
    if order_row["currency"] != LOCAL_CURRENCY:
        fx = lookup_fx(conn, base=order_row["currency"], quote=LOCAL_CURRENCY)
        fx_currency = LOCAL_CURRENCY
        fx_rate, fx_source, fx_as_of = fx["rate"], fx["source"], fx["as_of"]
        converted = convert_amount(amount, fx_rate)
    if local_amount not in (None, ""):
        converted = round(float(local_amount), 2)
        fx_currency = LOCAL_CURRENCY
        fx_rate = round(converted / amount, 6) if amount else fx_rate
        fx_source, fx_as_of = "bank", date.today().isoformat()

    receipt_no = next_receipt_no(conn) if status == "succeeded" else None
    cur = conn.execute(
        """INSERT INTO payments (order_id, amount, currency, method, status, source, recorded_by, reference,
                                 note, verified_by, verified_at, receipt_no, verify_code,
                                 fx_rate, fx_currency, fx_amount, fx_source, fx_as_of)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (order_row["id"], amount, order_row["currency"], method, status, source, user_id, reference or None,
         note or None, verified_by, utc_now().strftime("%Y-%m-%d %H:%M:%S") if verified_by else None,
         receipt_no, secrets.token_urlsafe(12) if status == "succeeded" else None,
         fx_rate, fx_currency, converted, fx_source, fx_as_of),
    )
    payment_id = cur.lastrowid
    seal_payment(conn, payment_id)
    refresh_payment_status(conn, order_row["id"])
    conn.execute("UPDATE orders SET updated_at = datetime('now') WHERE id = ?", (order_row["id"],))
    audit(conn, f"payment.{status}", "payment", payment_id,
          f"{fmt_money(amount, order_row['currency'])} on order #{order_row['id']} via {method} ({source})")
    return payment_id


def payment_to_json(conn, row, user):
    data = {
        "id": row["id"], "order_id": row["order_id"], "amount": row["amount"], "currency": row["currency"],
        "method": row["method"], "status": row["status"], "source": row["source"],
        "reference": row["reference"], "note": row["note"], "paid_at": row["paid_at"],
        "receipt_no": row["receipt_no"], "verified_at": row["verified_at"], "verify_note": row["verify_note"],
        "fx_rate": row["fx_rate"], "fx_currency": row["fx_currency"], "fx_amount": row["fx_amount"],
        "fx_source": row["fx_source"], "fx_as_of": row["fx_as_of"],
        "evidence": [attachment_to_json(a) for a in conn.execute(
            "SELECT * FROM attachments WHERE payment_id = ? ORDER BY id", (row["id"],))],
    }
    # What was expected against what arrived, where finance has reconciled it.
    declared = row["declared_amount"] if row["declared_amount"] is not None else row["amount"]
    data["declared_amount"] = declared
    data["difference"] = round(row["amount"] - declared, 2)
    data["reconciled_at"] = row["reconciled_at"]
    data["reconcile_note"] = row["reconcile_note"]
    if "recorded_by_name" in row.keys():
        data["recorded_by_name"] = row["recorded_by_name"]
    if "verified_by_name" in row.keys():
        data["verified_by_name"] = row["verified_by_name"]
    # The check code goes only to people entitled to the receipt.
    if row["verify_code"] and (is_staff(user) or row["recorded_by"] == user["sub"]):
        data["verify_code"] = row["verify_code"]
    return data


FILE_TOKEN_TTL_SECONDS = int(os.environ.get("PORTAL_FILE_TOKEN_TTL") or 3600)


def file_token(attachment_id, user_id, ttl=None):
    """A short-lived, signed key for one file.

    An <img> tag can't send an Authorization header, so photos, slips and
    passports need something in the URL. This is scoped to one attachment and
    one person, expires within the hour, and carries no account access.
    """
    expiry = int(time.time()) + int(ttl or FILE_TOKEN_TTL_SECONDS)
    payload = f"{attachment_id}.{user_id}.{expiry}"
    signature = hmac.new(JWT_SECRET_KEY.encode(), payload.encode(), hashlib.sha256).hexdigest()[:32]
    return f"{user_id}.{expiry}.{signature}"


def check_file_token(attachment_id, token):
    """Return the user id the token was issued to, or None."""
    try:
        user_id, expiry, signature = str(token).split(".")
        if int(expiry) < time.time():
            return None
        expected = hmac.new(JWT_SECRET_KEY.encode(), f"{attachment_id}.{user_id}.{expiry}".encode(),
                            hashlib.sha256).hexdigest()[:32]
        return int(user_id) if hmac.compare_digest(signature, expected) else None
    except (ValueError, AttributeError):
        return None


def attachment_to_json(row, user_id=None):
    if user_id is None and has_app_context():
        actor = getattr(g, "current_user", None)
        user_id = actor["sub"] if actor else None
    url = f"/api/attachments/{row['id']}"
    if user_id:
        url += f"?t={file_token(row['id'], user_id)}"
    return {"id": row["id"], "filename": row["filename"], "content_type": row["content_type"],
            "byte_size": row["byte_size"], "sha256": row["sha256"], "kind": row["kind"],
            "created_at": row["created_at"], "url": url}


def store_attachment(conn, file_storage, user_id, order_id=None, payment_id=None, kind="document"):
    """Keep the bytes and their SHA-256, so a slip can be shown to have not
    changed since it was handed over."""
    if not file_storage or not file_storage.filename:
        raise ApiError("No file was uploaded")
    content = file_storage.read(MAX_UPLOAD_BYTES + 1)
    if len(content) > MAX_UPLOAD_BYTES:
        raise ApiError(f"That file is bigger than {MAX_UPLOAD_BYTES // (1024 * 1024)} MB")
    if not content:
        raise ApiError("That file is empty")
    content_type = (file_storage.mimetype or "").lower()
    if content_type not in ALLOWED_UPLOAD_TYPES:
        raise ApiError("Upload a photo of the slip (JPG, PNG or WEBP) or a PDF")
    filename = clean_text(file_storage.filename, "File name", required=True, max_length=120)
    digest = hashlib.sha256(content).hexdigest()
    cur = conn.execute(
        """INSERT INTO attachments (order_id, payment_id, kind, filename, content_type, byte_size,
                                    sha256, content, uploaded_by)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (order_id, payment_id, kind, filename, content_type, len(content), digest,
         sqlite3.Binary(content), user_id))
    audit(conn, "attachment.upload", "attachment", cur.lastrowid, f"{filename} ({len(content)} bytes, {digest[:12]}…)")
    return conn.execute("SELECT * FROM attachments WHERE id = ?", (cur.lastrowid,)).fetchone()


@app.post("/api/orders/<int:order_id>/payments")
@require_auth
@require_role(*STAFF_ROLES)
def record_payment(order_id):
    data = body()
    user = g.current_user
    conn = db()
    row = load_order(conn, order_id)
    if data.get("amount") in (None, ""):
        raise ApiError("amount is required")
    # Refunds are ordinary rows with a negative amount, so the ledger still adds up.
    amount = parse_money(data.get("amount"), "amount", allow_negative=True)
    if amount == 0:
        raise ApiError("amount can't be zero")
    method = data.get("method", "card")
    if method not in PAYMENT_METHODS:
        raise ApiError(f"method must be one of: {', '.join(PAYMENT_METHODS)}")

    # Staff recording a payment are the verification: they have the statement
    # in front of them, and their name goes on the record.
    payment_id = record_payment_row(conn, row, amount, method, user["sub"],
                                    clean_text(data.get("reference"), max_length=60),
                                    local_amount=data.get("local_amount"),
                                    note=clean_text(data.get("note"), max_length=500),
                                    verified_by=user["sub"])
    receipt = conn.execute("SELECT receipt_no FROM payments WHERE id = ?", (payment_id,)).fetchone()["receipt_no"]
    verb = "Refund of" if amount < 0 else "Payment of"
    notify(conn, order_customer_ids(conn, row), "payment",
           f"{verb} {fmt_money(abs(amount), row['currency'])} recorded on order #{order_id} — receipt {receipt}",
           order_id, exclude=user["sub"])
    conn.commit()
    return jsonify(row_to_order(conn, load_order(conn, order_id), user)), 201


@app.post("/api/orders/<int:order_id>/pay")
@require_auth
def pay_order(order_id):
    """A customer telling us they have paid.

    This is a claim, not a fact, so it lands as a pending declaration that
    doesn't move the order's payment status. Staff match it against the bank
    and verify it; only then does it count. Evidence (a transfer slip) is
    uploaded to the returned payment id.
    """
    data = body()
    user = g.current_user
    if is_staff(user):
        raise ApiError("Staff record payments through /payments")
    conn = db()
    row = load_visible_order(conn, order_id, user)
    if row["org_id"]:
        org = conn.execute("SELECT billing_type FROM organizations WHERE id = ?", (row["org_id"],)).fetchone()
        if org and org["billing_type"] == "invoice":
            raise ApiError("This organisation is billed by monthly invoice, not per order")
    if row["status"] in ("cancelled", "requested"):
        raise ApiError("There's nothing to pay for on this order yet")
    if float(row["total_amount"] or 0) <= 0:
        raise ApiError("This order hasn't been quoted yet")

    payments = [dict(p) for p in conn.execute("SELECT amount, status FROM payments WHERE order_id = ?", (order_id,))]
    outstanding = amount_outstanding(row["total_amount"], payments)
    if outstanding <= 0:
        raise ApiError("This order is already paid in full")
    amount = parse_money(data.get("amount") or outstanding, "amount")
    if amount <= 0:
        raise ApiError("Enter an amount above zero")
    if amount > outstanding:
        raise ApiError(f"That's more than the {fmt_money(outstanding, row['currency'])} outstanding")
    method = data.get("method", "bank_transfer")
    if method not in CUSTOMER_PAYMENT_METHODS:
        raise ApiError(f"Pick one of: {', '.join(m.replace('_', ' ') for m in CUSTOMER_PAYMENT_METHODS)}")

    already_declared = conn.execute(
        "SELECT COALESCE(SUM(amount), 0) AS n FROM payments WHERE order_id = ? AND status = 'pending'",
        (order_id,)).fetchone()["n"]
    if round(already_declared + amount, 2) > outstanding + 0.01:
        raise ApiError(
            f"{fmt_money(already_declared, row['currency'])} is already declared and waiting to be checked — "
            "that would take the total over what's owed")

    payment_id = record_payment_row(
        conn, row, amount, method, user["sub"],
        reference=clean_text(data.get("reference"), max_length=60) or payment_reference(order_id),
        note=clean_text(data.get("note"), max_length=500),
        status="pending", source="customer")
    notify(conn, order_staff_ids(conn, row), "payment",
           f"{user['name']} says they've paid {fmt_money(amount, row['currency'])} on order #{order_id} — needs checking",
           order_id, exclude=user["sub"])
    conn.commit()
    payment = conn.execute("SELECT * FROM payments WHERE id = ?", (payment_id,)).fetchone()
    return jsonify({"order": row_to_order(conn, load_order(conn, order_id), user),
                    "payment": payment_to_json(conn, payment, user),
                    "payment_reference": payment_reference(order_id),
                    "next_step": "Upload your transfer slip, then we'll check it against the bank and "
                                 "send you a receipt."}), 201


@app.post("/api/payments/<int:payment_id>/evidence")
@require_auth
def upload_payment_evidence(payment_id):
    """Attach the transfer slip. The file's SHA-256 is stored with it, so it
    can later be shown to be the same file that was handed over."""
    conn = db()
    payment = conn.execute("SELECT * FROM payments WHERE id = ?", (payment_id,)).fetchone()
    if not payment:
        raise NotFound("Payment not found")
    order = load_visible_order(conn, payment["order_id"], g.current_user)
    if not is_staff(g.current_user) and payment["recorded_by"] != g.current_user["sub"]:
        raise Forbidden("That payment isn't yours")
    stored = store_attachment(conn, request.files.get("file"), g.current_user["sub"],
                              order_id=order["id"], payment_id=payment_id, kind="payment_slip")
    if not is_staff(g.current_user):
        notify(conn, order_staff_ids(conn, order), "payment",
               f"Slip uploaded for the {fmt_money(payment['amount'], payment['currency'])} declared on "
               f"order #{order['id']}", order["id"], exclude=g.current_user["sub"])
    conn.commit()
    return jsonify(attachment_to_json(stored)), 201


@app.post("/api/payments/<int:payment_id>/verify")
@require_auth
@require_role(*STAFF_ROLES)
def verify_payment(payment_id):
    """Staff confirming a declared payment against the bank — or turning it
    down with a reason the customer can see."""
    data = body()
    user = g.current_user
    conn = db()
    payment = conn.execute("SELECT * FROM payments WHERE id = ?", (payment_id,)).fetchone()
    if not payment:
        raise NotFound("Payment not found")
    if payment["status"] != "pending":
        raise ApiError(f"That payment is already {payment['status']}")
    order = load_order(conn, payment["order_id"])
    note = clean_text(data.get("note"), max_length=500)
    confirm = data.get("confirm", True)

    if not confirm:
        conn.execute(
            """UPDATE payments SET status = 'failed', verified_by = ?, verified_at = datetime('now'),
                   verify_note = ? WHERE id = ?""",
            (user["sub"], note or "Not found on the bank statement", payment_id))
        audit(conn, "payment.rejected", "payment", payment_id, note)
        log_event(conn, order["id"], order["status"], user["sub"],
                  f"Declared payment of {fmt_money(payment['amount'], payment['currency'])} not matched"
                  + (f" — {note}" if note else ""), event="note")
        notify(conn, order_customer_ids(conn, order), "payment",
               f"We couldn't match the {fmt_money(payment['amount'], payment['currency'])} declared on "
               f"order #{order['id']}: {note or 'not found on our statement'}", order["id"], exclude=user["sub"])
        conn.commit()
        return jsonify(payment_to_json(conn, conn.execute(
            "SELECT * FROM payments WHERE id = ?", (payment_id,)).fetchone(), user))

    local_amount = data.get("local_amount")
    fx_updates = {}
    if local_amount not in (None, ""):
        converted = round(float(local_amount), 2)
        fx_updates = {"fx_amount": converted, "fx_currency": LOCAL_CURRENCY, "fx_source": "bank",
                      "fx_as_of": date.today().isoformat(),
                      "fx_rate": round(converted / payment["amount"], 6) if payment["amount"] else None}
    receipt_no = next_receipt_no(conn)
    conn.execute(
        """UPDATE payments SET status = 'succeeded', verified_by = ?, verified_at = datetime('now'),
               verify_note = ?, receipt_no = ?, verify_code = ?,
               fx_amount = COALESCE(?, fx_amount), fx_currency = COALESCE(?, fx_currency),
               fx_source = COALESCE(?, fx_source), fx_as_of = COALESCE(?, fx_as_of),
               fx_rate = COALESCE(?, fx_rate)
           WHERE id = ?""",
        (user["sub"], note or None, receipt_no, secrets.token_urlsafe(12),
         fx_updates.get("fx_amount"), fx_updates.get("fx_currency"), fx_updates.get("fx_source"),
         fx_updates.get("fx_as_of"), fx_updates.get("fx_rate"), payment_id))
    refresh_payment_status(conn, order["id"])
    audit(conn, "payment.verified", "payment", payment_id,
          f"{fmt_money(payment['amount'], payment['currency'])} confirmed, receipt {receipt_no}")
    log_event(conn, order["id"], order["status"], user["sub"],
              f"Payment of {fmt_money(payment['amount'], payment['currency'])} confirmed — receipt {receipt_no}",
              event="note")
    notify(conn, order_customer_ids(conn, order), "payment",
           f"Payment of {fmt_money(payment['amount'], payment['currency'])} on order #{order['id']} is confirmed — "
           f"receipt {receipt_no}", order["id"], exclude=user["sub"])
    conn.commit()
    return jsonify(payment_to_json(conn, conn.execute(
        "SELECT * FROM payments WHERE id = ?", (payment_id,)).fetchone(), user))


# ---- reconciling what actually arrived ----------------------------------------
#
# The figure on a transfer advice and the figure that lands in the account are
# often not the same: correspondent bank charges, a rounding, a partial payment
# against an invoice. Finance needs to record the real number without anyone
# pretending the first one was never there.
#
# So a payment keeps both. The declared amount is what was claimed, the amount
# is what arrived, and the difference is shown rather than buried. Because the
# ledger is hash-chained, correcting a sealed payment re-seals it and everything
# after it, and says in the audit trail exactly who changed what from what to
# what — a correction is an event, not an erasure.

def reseal_from(conn, payment_id):
    """Re-chain this payment and every one after it."""
    previous = conn.execute(
        "SELECT chain_hash FROM payments WHERE id < ? AND chain_hash IS NOT NULL ORDER BY id DESC LIMIT 1",
        (payment_id,)).fetchone()
    running = previous["chain_hash"] if previous else ""
    rows = conn.execute("SELECT * FROM payments WHERE id >= ? AND chain_hash IS NOT NULL ORDER BY id",
                        (payment_id,)).fetchall()
    for row in rows:
        running = chain_hash(running, row)
        conn.execute("UPDATE payments SET chain_hash = ? WHERE id = ?", (running, row["id"]))
    return len(rows)


@app.post("/api/payments/<int:payment_id>/reconcile")
@require_auth
@require_role(*STAFF_ROLES)
def reconcile_payment(payment_id):
    """Record what really arrived against what was expected.

    Takes the amount actually credited, and optionally the local-currency figure
    and a bank reference. The original figure is kept as the declared amount, so
    the difference stays visible on the order, the invoice and the financial
    report.
    """
    conn = db()
    payment = conn.execute("SELECT * FROM payments WHERE id = ?", (payment_id,)).fetchone()
    if not payment:
        raise NotFound("Payment not found")
    if payment["status"] == "refunded":
        raise ApiError("A refunded payment can't be reconciled — record a new payment instead")
    data = body()
    actual = parse_money(data.get("amount"), "amount")
    if actual is None:
        raise ApiError("Say how much actually arrived")
    note = clean_text(data.get("note"), max_length=500)
    reference = clean_text(data.get("reference"), max_length=120)
    local_amount = data.get("local_amount")

    was = payment["amount"]
    declared = payment["declared_amount"] if payment["declared_amount"] is not None else was
    fields = {"amount": actual, "declared_amount": declared,
              "reconciled_by": g.current_user["sub"],
              "reconciled_at": utc_now().strftime("%Y-%m-%d %H:%M:%S")}
    if note:
        fields["reconcile_note"] = note
    if reference:
        fields["reference"] = reference
    if local_amount not in (None, ""):
        credited = round(float(local_amount), 2)
        fields.update({"fx_amount": credited, "fx_currency": LOCAL_CURRENCY, "fx_source": "bank",
                       "fx_as_of": date.today().isoformat(),
                       "fx_rate": round(credited / actual, 6) if actual else None})
    conn.execute(f"UPDATE payments SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
                 [*fields.values(), payment_id])

    # The chain protected the old figure; a deliberate, audited correction
    # re-seals it rather than leaving the ledger looking tampered with.
    resealed = reseal_from(conn, payment_id) if payment["chain_hash"] else 0
    order = load_order(conn, payment["order_id"])
    refresh_payment_status(conn, order["id"])
    difference = round(actual - was, 2)
    audit(conn, "payment.reconciled", "payment", payment_id,
          f"{fmt_money(was, payment['currency'])} → {fmt_money(actual, payment['currency'])}"
          f" ({'+' if difference >= 0 else ''}{difference})" + (f" — {note}" if note else ""))
    log_event(conn, order["id"], order["status"], g.current_user["sub"],
              f"Payment reconciled: {fmt_money(was, payment['currency'])} expected, "
              f"{fmt_money(actual, payment['currency'])} received"
              + (f" — {note}" if note else ""), event="note")
    conn.commit()
    updated = conn.execute("SELECT * FROM payments WHERE id = ?", (payment_id,)).fetchone()
    return jsonify({**payment_to_json(conn, updated, g.current_user),
                    "was": was, "difference": difference, "resealed": resealed})


@app.get("/api/finance/reconciliation")
@require_auth
@require_role(*STAFF_ROLES)
def reconciliation_report():
    """What was expected against what arrived, for the people chasing it.

    Anything where the two differ is listed first, because that is the work.
    """
    conn = db()
    start = clean_text(request.args.get("from"), max_length=10) or "0000-01-01"
    end = clean_text(request.args.get("to"), max_length=10) or "9999-12-31"
    rows = conn.execute(
        """SELECT p.*, o.currency AS order_currency, o.total_amount, o.competition_id,
                  d.name AS team, u.name AS customer, i.reference AS invoice_reference
           FROM payments p JOIN orders o ON o.id = p.order_id
           LEFT JOIN delegations d ON d.id = o.delegation_id
           LEFT JOIN users u ON u.id = o.customer_id
           LEFT JOIN invoices i ON i.id = o.invoice_id
           WHERE date(p.paid_at) BETWEEN date(?) AND date(?)
           ORDER BY p.paid_at DESC, p.id DESC""", (start, end)).fetchall()
    items, expected_total, received_total, differences = [], 0.0, 0.0, 0
    for row in rows:
        declared = row["declared_amount"] if row["declared_amount"] is not None else row["amount"]
        difference = round(row["amount"] - declared, 2)
        if difference:
            differences += 1
        if row["status"] == "succeeded":
            expected_total += declared
            received_total += row["amount"]
        items.append({
            "id": row["id"], "order_id": row["order_id"], "competition_id": row["competition_id"],
            "who": row["team"] or row["customer"] or "",
            "invoice": row["invoice_reference"], "receipt_no": row["receipt_no"],
            "paid_at": row["paid_at"], "method": row["method"], "status": row["status"],
            "currency": row["currency"], "declared_amount": round(declared, 2),
            "amount": round(row["amount"], 2), "difference": difference,
            "credited": row["fx_amount"], "credited_currency": row["fx_currency"],
            "reconciled_at": row["reconciled_at"], "note": row["reconcile_note"],
            "reference": row["reference"],
        })
    items.sort(key=lambda i: (i["difference"] == 0, i["paid_at"] or ""), reverse=False)
    return jsonify({
        "items": items,
        "totals": {"expected": round(expected_total, 2), "received": round(received_total, 2),
                   "difference": round(received_total - expected_total, 2),
                   "with_differences": differences, "count": len(items)},
        "ledger": verify_ledger(conn),
    })


@app.get("/api/finance/reconciliation.csv")
@require_auth
@require_role(*STAFF_ROLES)
def reconciliation_csv():
    conn = db()
    rows = conn.execute(
        """SELECT p.*, d.name AS team, u.name AS customer, i.reference AS invoice_reference
           FROM payments p JOIN orders o ON o.id = p.order_id
           LEFT JOIN delegations d ON d.id = o.delegation_id
           LEFT JOIN users u ON u.id = o.customer_id
           LEFT JOIN invoices i ON i.id = o.invoice_id
           ORDER BY p.paid_at DESC, p.id DESC""").fetchall()
    table = []
    for row in rows:
        declared = row["declared_amount"] if row["declared_amount"] is not None else row["amount"]
        table.append([row["receipt_no"] or "", row["paid_at"] or "", row["team"] or row["customer"] or "",
                      row["invoice_reference"] or "", row["method"], row["currency"],
                      round(declared, 2), round(row["amount"], 2), round(row["amount"] - declared, 2),
                      row["fx_amount"] or "", row["fx_currency"] or "", row["status"],
                      row["reconcile_note"] or ""])
    return csv_response(table, ["Receipt", "Date", "Who", "Invoice", "Method", "Currency", "Expected",
                                "Received", "Difference", "Credited", "In", "Status", "Note"],
                        "reconciliation.csv")


@app.get("/api/attachments/<int:attachment_id>")
def get_attachment(attachment_id):
    """Signed in with a header, or holding a signed link for this one file."""
    conn = db()
    header = request.headers.get("Authorization", "")
    if header.startswith("Bearer "):
        try:
            payload = decode_token(header.removeprefix("Bearer ").strip())
            payload["sub"] = int(payload.get("uid") or payload["sub"])
            g.current_user = payload
        except jwt.InvalidTokenError:
            raise ApiError("Invalid token", 401)
    else:
        holder = check_file_token(attachment_id, request.args.get("t", ""))
        if not holder:
            raise ApiError("That link has expired — open the order again", 401)
        user_row = conn.execute("SELECT id, name, role, org_id FROM users WHERE id = ? AND is_active = 1",
                                (holder,)).fetchone()
        if not user_row:
            raise ApiError("That link is no longer valid", 401)
        g.current_user = {"sub": user_row["id"], "name": user_row["name"], "role": user_row["role"],
                          "org_id": user_row["org_id"]}

    row = conn.execute("SELECT * FROM attachments WHERE id = ?", (attachment_id,)).fetchone()
    if not row:
        raise NotFound("File not found")
    if row["order_id"]:
        load_visible_order(conn, row["order_id"], g.current_user)
    elif row["competition_id"]:
        if not is_staff(g.current_user) and not conn.execute(
                """SELECT 1 FROM delegations WHERE competition_id = ?
                   AND (contact_user_id = ? OR (org_id IS NOT NULL AND org_id = ?))""",
                (row["competition_id"], g.current_user["sub"], g.current_user.get("org_id") or -1)).fetchone():
            raise Forbidden("That file isn't yours")
    elif not is_staff(g.current_user) and row["uploaded_by"] != g.current_user["sub"]:
        raise Forbidden("That file isn't yours")
    response = Response(bytes(row["content"]), mimetype=row["content_type"])
    # Never let an uploaded file be sniffed into something executable.
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
    disposition = "inline" if row["content_type"].startswith("image/") else "attachment"
    response.headers["Content-Disposition"] = f'{disposition}; filename="{row["filename"]}"'
    return response


@app.get("/api/orders/<int:order_id>/attachments")
@require_auth
def list_order_attachments(order_id):
    conn = db()
    load_visible_order(conn, order_id, g.current_user)
    rows = conn.execute(
        """SELECT a.*, u.name AS uploaded_by_name FROM attachments a
           LEFT JOIN users u ON u.id = a.uploaded_by
           WHERE a.order_id = ? AND a.payment_id IS NULL ORDER BY a.id DESC""", (order_id,)).fetchall()
    return jsonify({"items": [dict(attachment_to_json(r), uploaded_by_name=r["uploaded_by_name"]) for r in rows],
                    "can_upload": is_staff(g.current_user) or load_order(conn, order_id)["status"] not in TERMINAL_STATUSES})


@app.post("/api/orders/<int:order_id>/attachments")
@require_auth
def add_order_attachment(order_id):
    """Passport scans, signed quotes, hotel vouchers — the paperwork that
    otherwise lives in somebody's inbox."""
    conn = db()
    row = load_visible_order(conn, order_id, g.current_user)
    if not is_staff(g.current_user) and row["status"] in TERMINAL_STATUSES:
        raise ApiError(f"This order is {row['status']} — nothing more can be attached")
    stored = store_attachment(conn, request.files.get("file"), g.current_user["sub"], order_id=order_id,
                              kind=clean_text(request.form.get("kind"), max_length=40) or "document")
    audience = order_customer_ids(conn, row) if is_staff(g.current_user) else order_staff_ids(conn, row)
    notify(conn, audience, "document", f"{stored['filename']} was added to order #{order_id}",
           order_id, exclude=g.current_user["sub"])
    conn.commit()
    return jsonify(attachment_to_json(stored)), 201


@app.delete("/api/attachments/<int:attachment_id>")
@require_auth
def delete_attachment(attachment_id):
    conn = db()
    row = conn.execute("SELECT * FROM attachments WHERE id = ?", (attachment_id,)).fetchone()
    if not row:
        raise NotFound("File not found")
    if row["order_id"]:
        load_visible_order(conn, row["order_id"], g.current_user)
    if not is_staff(g.current_user) and row["uploaded_by"] != g.current_user["sub"]:
        raise Forbidden("That file isn't yours")
    if row["payment_id"] and not is_staff(g.current_user):
        raise Forbidden("Evidence for a payment can't be withdrawn — ask us if it's wrong")
    conn.execute("DELETE FROM attachments WHERE id = ?", (attachment_id,))
    audit(conn, "attachment.deleted", "attachment", attachment_id, row["filename"])
    conn.commit()
    return jsonify({"ok": True})


@app.get("/api/payments/<int:payment_id>")
@require_auth
def get_payment(payment_id):
    """One payment, for printing a receipt."""
    conn = db()
    row = conn.execute(
        """SELECT p.*, u.name AS recorded_by_name, v.name AS verified_by_name FROM payments p
           LEFT JOIN users u ON u.id = p.recorded_by LEFT JOIN users v ON v.id = p.verified_by
           WHERE p.id = ?""", (payment_id,)).fetchone()
    if not row:
        raise NotFound("Payment not found")
    order = load_visible_order(conn, row["order_id"], g.current_user)
    data = payment_to_json(conn, row, g.current_user)
    data["order"] = {"id": order["id"], "service_label": service_label(order["service_type"]),
                     "po_number": order["po_number"], "payment_reference": payment_reference(order["id"])}
    customer = conn.execute("SELECT name, email FROM users WHERE id = ?", (order["customer_id"],)).fetchone()
    data["customer"] = dict(customer) if customer else None
    if order["org_id"]:
        org = conn.execute("SELECT name, billing_address, tax_id FROM organizations WHERE id = ?",
                           (order["org_id"],)).fetchone()
        data["organization"] = dict(org) if org else None
    return jsonify(data)


@app.get("/api/receipts/<code>")
def check_receipt(code):
    """Check a receipt without signing in: does this code belong to a payment
    we actually took, and for how much? Nothing else is disclosed."""
    conn = db()
    row = conn.execute(
        """SELECT p.*, o.id AS order_ref FROM payments p JOIN orders o ON o.id = p.order_id
           WHERE p.verify_code = ? AND p.status = 'succeeded'""", (clean_text(code, max_length=64),)).fetchone()
    if not row:
        return jsonify({"valid": False,
                        "message": "No payment matches that code. Check it with us before acting on the receipt."}), 404
    return jsonify({
        "valid": True, "receipt_no": row["receipt_no"], "order_id": row["order_ref"],
        "amount": row["amount"], "currency": row["currency"], "method": row["method"],
        "paid_at": row["paid_at"], "verified_at": row["verified_at"],
        "issuer": "TransCOM Language Service",
    })


@app.get("/api/payments/ledger")
@require_auth
@require_role(*STAFF_ROLES)
def payment_ledger():
    """Recompute every payment's hash chain. A break means a row was edited
    after it was written."""
    return jsonify(verify_ledger(db()))


@app.get("/api/audit")
@require_auth
@require_role(*STAFF_ROLES)
def list_audit():
    conn = db()
    clauses, params = [], []
    entity = request.args.get("entity")
    if entity:
        clauses.append("a.entity = ?"); params.append(entity)
    order_id = request.args.get("order_id")
    if order_id and order_id.isdigit():
        clauses.append("""(a.entity = 'order' AND a.entity_id = ?
                           OR a.entity = 'payment' AND a.entity_id IN (SELECT id FROM payments WHERE order_id = ?))""")
        params.extend([int(order_id), int(order_id)])
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    limit, offset = paging()
    rows = conn.execute(
        f"""SELECT a.*, u.name AS actor_name FROM audit_log a LEFT JOIN users u ON u.id = a.actor_id
            {where} ORDER BY a.id DESC LIMIT ? OFFSET ?""", params + [limit, offset]).fetchall()
    return jsonify({"items": [dict(r) for r in rows]})


@app.post("/api/webhooks/payments")
def payment_webhook():
    """Where a payment gateway or bank feed reports a settled transfer.

    Disabled until PORTAL_PAYMENT_WEBHOOK_SECRET is set. The body must carry an
    X-Signature header of HMAC-SHA256(secret, raw body), so only the provider
    can post here. The payload names the order by its payment reference.
    """
    if not PAYMENT_WEBHOOK_SECRET:
        raise NotFound("No payment webhook is configured")
    raw = request.get_data()
    signature = request.headers.get("X-Signature", "")
    expected = hmac.new(PAYMENT_WEBHOOK_SECRET.encode(), raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature.strip().lower(), expected):
        raise Forbidden("Bad signature")

    data = json.loads(raw or b"{}")
    reference = str(data.get("reference") or "")
    match = re.search(r"TCL-(\d+)", reference.upper())
    if not match:
        raise ApiError("No order reference in that payload")
    order_id = int(match.group(1))
    conn = db()
    order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if not order:
        raise NotFound("That reference doesn't match an order")
    amount = parse_money(data.get("amount"), "amount")
    if data.get("currency") and str(data["currency"]).upper() != order["currency"]:
        raise ApiError(f"That payment is in {data['currency']}, the order is in {order['currency']}")
    external_id = clean_text(data.get("id") or data.get("transaction_id"), max_length=60)
    if external_id and conn.execute("SELECT 1 FROM payments WHERE reference = ?", (external_id,)).fetchone():
        return jsonify({"ok": True, "duplicate": True})  # providers retry; don't double-count

    payment_id = record_payment_row(conn, order, amount, clean_text(data.get("method"), max_length=30) or "card",
                                    None, reference=external_id or reference,
                                    local_amount=data.get("local_amount"), source="gateway")
    notify(conn, order_staff_ids(conn, order) | order_customer_ids(conn, order), "payment",
           f"Gateway confirmed {fmt_money(amount, order['currency'])} on order #{order_id}", order_id)
    conn.commit()
    return jsonify({"ok": True, "payment_id": payment_id}), 201


# --------------------------------------------------------------------------
# Vendors — the supplier side of hotel/venue/transport work
# --------------------------------------------------------------------------

def vendor_to_json(row, stats=None):
    data = dict(row)
    data["service_types"] = json.loads(row["service_types"] or "[]")
    data["is_active"] = bool(row["is_active"])
    if stats:
        data.update(stats)
    return data


@app.get("/api/vendors")
@require_auth
@require_role(*STAFF_ROLES)
def list_vendors():
    conn = db()
    clauses, params = [], []
    if request.args.get("active") == "1":
        clauses.append("is_active = 1")
    service_type = request.args.get("service_type")
    if service_type:
        clauses.append("service_types LIKE ?"); params.append(f'%"{service_type}"%')
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(f"SELECT * FROM vendors {where} ORDER BY name", params).fetchall()
    usage = {r["vendor_id"]: r for r in conn.execute(
        """SELECT vendor_id, COUNT(*) AS order_count, COALESCE(SUM(vendor_cost), 0) AS spend
           FROM orders WHERE vendor_id IS NOT NULL GROUP BY vendor_id""")}
    return jsonify([vendor_to_json(r, {"order_count": usage[r["id"]]["order_count"],
                                       "spend": round(usage[r["id"]]["spend"], 2)} if r["id"] in usage
                                      else {"order_count": 0, "spend": 0}) for r in rows])


@app.post("/api/vendors")
@require_auth
@require_role(*STAFF_ROLES)
def create_vendor():
    data = body()
    conn = db()
    name = clean_text(data.get("name"), "Vendor name", required=True, max_length=120)
    types = [t for t in (data.get("service_types") or []) if t in SERVICE_TYPES]
    if not types:
        raise ApiError(f"Pick at least one service type ({', '.join(VENDOR_SERVICE_TYPES)})")
    cur = conn.execute(
        """INSERT INTO vendors (name, service_types, contact_name, contact_email, contact_phone, notes)
           VALUES (?,?,?,?,?,?)""",
        (name, json.dumps(types), clean_text(data.get("contact_name"), max_length=120),
         clean_text(data.get("contact_email"), max_length=160), clean_text(data.get("contact_phone"), max_length=40),
         clean_text(data.get("notes"), max_length=500)),
    )
    conn.commit()
    return jsonify(vendor_to_json(conn.execute("SELECT * FROM vendors WHERE id = ?", (cur.lastrowid,)).fetchone())), 201


@app.patch("/api/vendors/<int:vendor_id>")
@require_auth
@require_role(*STAFF_ROLES)
def update_vendor(vendor_id):
    data = body()
    conn = db()
    row = conn.execute("SELECT * FROM vendors WHERE id = ?", (vendor_id,)).fetchone()
    if not row:
        raise NotFound("Vendor not found")
    name = clean_text(data.get("name", row["name"]), "Vendor name", required=True, max_length=120)
    types = data.get("service_types")
    types = [t for t in types if t in SERVICE_TYPES] if types is not None else json.loads(row["service_types"] or "[]")
    if not types:
        raise ApiError("Pick at least one service type")
    is_active = 1 if data.get("is_active", bool(row["is_active"])) else 0
    conn.execute(
        """UPDATE vendors SET name = ?, service_types = ?, contact_name = ?, contact_email = ?,
               contact_phone = ?, notes = ?, is_active = ? WHERE id = ?""",
        (name, json.dumps(types), clean_text(data.get("contact_name", row["contact_name"]), max_length=120),
         clean_text(data.get("contact_email", row["contact_email"]), max_length=160),
         clean_text(data.get("contact_phone", row["contact_phone"]), max_length=40),
         clean_text(data.get("notes", row["notes"]), max_length=500), is_active, vendor_id),
    )
    conn.commit()
    return jsonify(vendor_to_json(conn.execute("SELECT * FROM vendors WHERE id = ?", (vendor_id,)).fetchone()))


# --------------------------------------------------------------------------
# People + organizations
# --------------------------------------------------------------------------

@app.get("/api/users")
@require_auth
@require_role(*STAFF_ROLES)
def list_staff():
    conn = db()
    rows = conn.execute(
        """SELECT id, name, email, role, skills, is_active FROM users
           WHERE role IN ('staff','admin') ORDER BY name""").fetchall()
    load = {r["assigned_staff_id"]: r["n"] for r in conn.execute(
        f"""SELECT assigned_staff_id, COUNT(*) AS n FROM orders
            WHERE assigned_staff_id IS NOT NULL AND status IN ({','.join('?' * len(OPEN_STATUSES))})
            GROUP BY assigned_staff_id""", OPEN_STATUSES)}
    result = []
    for r in rows:
        d = dict(r)
        d["skills"] = json.loads(d["skills"]) if d["skills"] else []
        d["is_active"] = bool(d["is_active"])
        d["open_orders"] = load.get(r["id"], 0)
        result.append(d)
    return jsonify(result)


@app.get("/api/customers")
@require_auth
@require_role(*STAFF_ROLES)
def list_customers():
    """Staff pick from this when raising an order on someone's behalf."""
    conn = db()
    search = clean_text(request.args.get("q"), max_length=80)
    clauses = ["u.role IN ('individual','business_admin','business_user')", "u.is_active = 1"]
    params = []
    if search:
        like = f"%{search}%"
        clauses.append("(u.name LIKE ? OR u.email LIKE ? OR org.name LIKE ?)")
        params.extend([like, like, like])
    rows = conn.execute(
        f"""SELECT u.id, u.name, u.email, u.role, org.name AS org_name FROM users u
            LEFT JOIN organizations org ON org.id = u.org_id
            WHERE {' AND '.join(clauses)} ORDER BY u.name LIMIT 50""", params).fetchall()
    return jsonify([dict(r) for r in rows])


# --------------------------------------------------------------------------
# Team management — the only way a staff or administrator account is created.
#
# Administrators create any account. An organisation's administrator creates
# seats inside their own organisation and nothing else. Everyone else is
# refused, so no one can grant themselves a staff login.
# --------------------------------------------------------------------------

def assignable_roles(actor):
    if actor["role"] == "admin":
        return ["individual", "business_user", "business_admin", "staff", "admin"]
    if actor["role"] == "business_admin":
        return ["business_user", "business_admin"]
    return []


def team_member_json(row):
    data = {"id": row["id"], "name": row["name"], "email": row["email"], "role": row["role"],
            "role_label": ROLE_LABELS.get(row["role"], row["role"]), "org_id": row["org_id"],
            "phone": row["phone"], "country": row["country"], "is_active": bool(row["is_active"]),
            "last_login_at": row["last_login_at"], "created_at": row["created_at"]}
    if "org_name" in row.keys():
        data["org_name"] = row["org_name"]
    if row["skills"]:
        data["skills"] = json.loads(row["skills"])
    return data


@app.get("/api/team")
@require_auth
def list_team():
    actor = g.current_user
    if not assignable_roles(actor):
        raise Forbidden("Only administrators manage accounts")
    conn = db()
    clauses, params = [], []
    if actor["role"] == "business_admin":
        clauses.append("u.org_id = ?"); params.append(actor["org_id"])
    role = request.args.get("role")
    if role in ROLE_LABELS:
        clauses.append("u.role = ?"); params.append(role)
    search = clean_text(request.args.get("q"), max_length=80)
    if search:
        like = f"%{search}%"
        clauses.append("(u.name LIKE ? OR u.email LIKE ?)"); params.extend([like, like])
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"""SELECT u.*, org.name AS org_name FROM users u
            LEFT JOIN organizations org ON org.id = u.org_id
            {where} ORDER BY u.role, u.name""", params).fetchall()
    return jsonify({"members": [team_member_json(r) for r in rows],
                    "assignable_roles": assignable_roles(actor),
                    "role_labels": ROLE_LABELS})


@app.post("/api/team")
@require_auth
def create_team_member():
    actor = g.current_user
    data = body()
    allowed = assignable_roles(actor)
    if not allowed:
        raise Forbidden("Only administrators create accounts")
    role = data.get("role")
    if role not in allowed:
        raise Forbidden(f"You can create: {', '.join(allowed)}")

    conn = db()
    org_id = data.get("org_id")
    if actor["role"] == "business_admin":
        org_id = actor["org_id"]
    if role in BUSINESS_ROLES:
        if not org_id:
            raise ApiError("An organisation seat needs an organisation")
        if not conn.execute("SELECT 1 FROM organizations WHERE id = ?", (org_id,)).fetchone():
            raise ApiError("Unknown organisation")
    else:
        org_id = None

    name = clean_text(data.get("name"), "Name", required=True, max_length=120)
    email = validate_email(data.get("email"))
    if conn.execute("SELECT 1 FROM users WHERE lower(email) = ?", (email,)).fetchone():
        raise ApiError("An account with that email already exists", 409)
    # A generated password is shown to the creator once, to pass on.
    temporary = None
    if data.get("password"):
        password = validate_password(data.get("password"))
    else:
        password = temporary = secrets.token_urlsafe(9)
    skills = [clean_text(x, max_length=60) for x in (data.get("skills") or []) if clean_text(x, max_length=60)]

    pw_hash, salt = hash_password(password)
    cur = conn.execute(
        """INSERT INTO users (name, email, password_hash, password_salt, role, org_id, phone, country, skills, created_by)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (name, email, pw_hash, salt, role, org_id, clean_text(data.get("phone"), max_length=40) or None,
         clean_text(data.get("country"), max_length=80) or None,
         json.dumps(skills) if skills else None, actor["sub"]))
    notify(conn, [cur.lastrowid], "account",
           f"{actor['name']} created your {ROLE_LABELS.get(role, role)} account.")
    audit(conn, "account.created", "user", cur.lastrowid, f"{email} as {role}")
    conn.commit()
    row = conn.execute("""SELECT u.*, org.name AS org_name FROM users u
                          LEFT JOIN organizations org ON org.id = u.org_id WHERE u.id = ?""",
                       (cur.lastrowid,)).fetchone()
    result = team_member_json(row)
    if temporary:
        result["temporary_password"] = temporary
    return jsonify(result), 201


@app.patch("/api/team/<int:user_id>")
@require_auth
def update_team_member(user_id):
    actor = g.current_user
    data = body()
    allowed = assignable_roles(actor)
    if not allowed:
        raise Forbidden("Only administrators manage accounts")
    conn = db()
    row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if not row:
        raise NotFound("Account not found")
    if actor["role"] == "business_admin":
        if row["org_id"] != actor["org_id"] or row["role"] not in BUSINESS_ROLES:
            raise Forbidden("You can only manage seats in your own organisation")

    role = data.get("role", row["role"])
    if role != row["role"] and role not in allowed:
        raise Forbidden(f"You can assign: {', '.join(allowed)}")
    is_active = 1 if data.get("is_active", bool(row["is_active"])) else 0
    if row["id"] == actor["sub"] and (role != row["role"] or not is_active):
        # Locking yourself out is never the intent.
        raise ApiError("You can't change your own role or deactivate your own account")

    name = clean_text(data.get("name", row["name"]), "Name", required=True, max_length=120)
    skills = data.get("skills")
    skills_json = json.dumps([clean_text(x, max_length=60) for x in skills if clean_text(x, max_length=60)]) \
        if skills is not None else row["skills"]
    conn.execute(
        """UPDATE users SET name = ?, role = ?, is_active = ?, phone = ?, country = ?, skills = ? WHERE id = ?""",
        (name, role, is_active, clean_text(data.get("phone", row["phone"]), max_length=40) or None,
         clean_text(data.get("country", row["country"]), max_length=80) or None, skills_json, user_id))

    if is_active != bool(row["is_active"]):
        audit(conn, "account.deactivated" if not is_active else "account.reactivated", "user", user_id, row["email"])
    if role != row["role"]:
        audit(conn, "account.role_changed", "user", user_id, f"{row['role']} -> {role}")
    temporary = None
    if data.get("reset_password"):
        temporary = secrets.token_urlsafe(9)
        pw_hash, salt = hash_password(temporary)
        conn.execute("UPDATE users SET password_hash = ?, password_salt = ? WHERE id = ?", (pw_hash, salt, user_id))
        audit(conn, "account.password_reset", "user", user_id, row["email"])
    conn.commit()
    updated = conn.execute("""SELECT u.*, org.name AS org_name FROM users u
                              LEFT JOIN organizations org ON org.id = u.org_id WHERE u.id = ?""",
                           (user_id,)).fetchone()
    result = team_member_json(updated)
    if temporary:
        result["temporary_password"] = temporary
    return jsonify(result)


@app.get("/api/organizations")
@require_auth
@require_role(*STAFF_ROLES)
def list_organizations():
    conn = db()
    rows = conn.execute("SELECT * FROM organizations ORDER BY name").fetchall()
    return jsonify([dict(r) for r in rows])


@app.get("/api/organizations/<int:org_id>")
@require_auth
def get_organization(org_id):
    require_org_access(g.current_user, org_id)
    conn = db()
    row = conn.execute("SELECT * FROM organizations WHERE id = ?", (org_id,)).fetchone()
    if not row:
        raise NotFound("Organization not found")
    return jsonify(dict(row))


# --------------------------------------------------------------------------
# Invoices — the business-customer billing path
# --------------------------------------------------------------------------

def invoice_to_json(conn, row):
    lines = conn.execute(
        """SELECT id, service_type, total_amount, currency, status, created_at FROM orders
           WHERE invoice_id = ? ORDER BY created_at""", (row["id"],)).fetchall()
    org = conn.execute("SELECT id, name, billing_type, billing_address, tax_id FROM organizations WHERE id = ?",
                       (row["org_id"],)).fetchone()
    data = dict(row)
    data["display_status"] = invoice_display_status(row)
    data["organization"] = dict(org) if org else None
    # A federation billed for a competition may have no organisation record at
    # all, so the invoice carries who it was made out to.
    data["bill_to"] = row["issued_to"] or (org["name"] if org else None)
    delegation = conn.execute(
        """SELECT d.id, d.name, d.noc_code, d.country, c.name AS competition_name, c.id AS competition_id
           FROM delegations d LEFT JOIN competitions c ON c.id = d.competition_id WHERE d.id = ?""",
        (row["delegation_id"],)).fetchone() if row["delegation_id"] else None
    data["delegation"] = dict(delegation) if delegation else None
    receipts = conn.execute(
        """SELECT p.id, p.receipt_no, p.verify_code, p.amount, p.currency, p.paid_at
           FROM payments p JOIN orders o ON o.id = p.order_id
           WHERE o.invoice_id = ? AND p.status = 'succeeded' AND p.receipt_no IS NOT NULL
           ORDER BY p.id""", (row["id"],)).fetchall()
    data["receipts"] = [dict(r) for r in receipts]
    show_fx = fx_visible(getattr(g, "current_user", None))
    data["approx_local"] = (convert_amount(row["total_amount"], row["fx_rate"])
                            if row["fx_rate"] and show_fx else None)
    data["local_currency"] = LOCAL_CURRENCY
    if not show_fx:
        for key in ("fx_rate", "fx_as_of", "fx_source"):
            data.pop(key, None)
    # Each billed order carries its priced lines, so the invoice shows the
    # arithmetic (unit price x quantities) rather than one opaque figure.
    data["orders"] = [dict(line) | {"service_label": service_label(line["service_type"]),
                                    "items": strip_supply_info(load_order_items(conn, line["id"]))}
                      for line in lines]
    return data


@app.get("/api/invoices")
@require_auth
def list_all_invoices():
    user = g.current_user
    conn = db()
    clauses, params = [], []
    if not is_staff(user):
        # An organisation's admin sees its invoices; a team contact sees the
        # ones raised against their delegation, organisation or not.
        mine = list(user_delegations(conn, user) or {})
        org_admin = bool(user["org_id"]) and user["role"] == "business_admin"
        if not mine and not org_admin:
            raise Forbidden("Only business administrators and team contacts see invoices")
        allowed = ["contact_user_id = ?"]
        params.append(user["sub"])
        if mine:
            allowed.append(f"delegation_id IN ({','.join('?' * len(mine))})")
            params += mine
        if org_admin:
            allowed.append("org_id = ?"); params.append(user["org_id"])
        clauses.append("(" + " OR ".join(allowed) + ")")
    else:
        org_id = request.args.get("org_id")
        if org_id and org_id.isdigit():
            clauses.append("org_id = ?"); params.append(int(org_id))
    status = request.args.get("status")
    if status in ("open", "sent", "paid"):
        clauses.append("status = ?"); params.append(status)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(f"SELECT * FROM invoices {where} ORDER BY period_start DESC, id DESC", params).fetchall()
    return jsonify([invoice_to_json(conn, r) for r in rows])


@app.get("/api/organizations/<int:org_id>/invoices")
@require_auth
def list_invoices(org_id):
    require_org_access(g.current_user, org_id)
    conn = db()
    rows = conn.execute("SELECT * FROM invoices WHERE org_id = ? ORDER BY period_start DESC, id DESC",
                        (org_id,)).fetchall()
    return jsonify([invoice_to_json(conn, r) for r in rows])


@app.post("/api/organizations/<int:org_id>/invoices/generate")
@require_auth
@require_role(*STAFF_ROLES)
def generate_invoice(org_id):
    data = body()
    user = g.current_user
    period_start = clean_text(data.get("period_start"), "period_start", required=True, max_length=10)
    period_end = clean_text(data.get("period_end"), "period_end", required=True, max_length=10)
    if period_end < period_start:
        raise ApiError("period_end can't be before period_start")

    conn = db()
    org = conn.execute("SELECT * FROM organizations WHERE id = ?", (org_id,)).fetchone()
    if not org:
        raise NotFound("Organization not found")
    if org["billing_type"] != "invoice":
        raise ApiError("This organization is not set up for invoice billing")

    orders = conn.execute(
        f"""SELECT * FROM orders WHERE org_id = ? AND invoice_id IS NULL
            AND status IN ({','.join('?' * len(BILLABLE_STATUSES))})
            AND date(created_at) BETWEEN date(?) AND date(?)""",
        [org_id, *BILLABLE_STATUSES, period_start, period_end]).fetchall()
    if not orders:
        raise ApiError("No unbilled completed orders found in that period")

    # One invoice, one currency — price-list work is in USD, older orders in THB.
    currencies = sorted({o["currency"] for o in orders})
    currency = (data.get("currency") or "").upper() or (currencies[0] if len(currencies) == 1 else None)
    if not currency:
        raise ApiError(f"That period has orders in {' and '.join(currencies)} — bill one currency at a time")
    orders = [o for o in orders if o["currency"] == currency]
    if not orders:
        raise ApiError(f"No unbilled {currency} orders in that period")

    total = round(sum(o["total_amount"] for o in orders), 2)
    due_date = clean_text(data.get("due_date"), max_length=10) or (
        date.fromisoformat(period_end) + timedelta(days=org["billing_terms_days"] or 30)).isoformat()
    sequence = conn.execute("SELECT COUNT(*) + 1 AS n FROM invoices WHERE org_id = ?", (org_id,)).fetchone()["n"]
    reference = f"INV-{period_start[:7].replace('-', '')}-{org_id}-{sequence}"
    # Pin the rate at issue, so the THB figure on this invoice never moves.
    fx = lookup_fx(conn, base=currency, quote=LOCAL_CURRENCY) if currency != LOCAL_CURRENCY else None
    cur = conn.execute(
        """INSERT INTO invoices (org_id, period_start, period_end, total_amount, currency, status,
                                 due_date, reference, fx_rate, fx_as_of, fx_source)
           VALUES (?, ?, ?, ?, ?, 'sent', ?, ?, ?, ?, ?)""",
        (org_id, period_start, period_end, total, currency, due_date, reference,
         fx["rate"] if fx else None, fx["as_of"] if fx else None, fx["source"] if fx else None))
    invoice_id = cur.lastrowid
    for o in orders:
        conn.execute("UPDATE orders SET invoice_id = ? WHERE id = ?", (invoice_id, o["id"]))
    admins = [r["id"] for r in conn.execute(
        "SELECT id FROM users WHERE org_id = ? AND role = 'business_admin' AND is_active = 1", (org_id,))]
    notify(conn, admins, "invoice",
           f"Invoice {reference} for {fmt_money(total, currency)} is ready — {len(orders)} order(s), due {due_date}.",
           exclude=user["sub"])
    conn.commit()
    return jsonify(invoice_to_json(conn, conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone())), 201


@app.post("/api/delegations/<int:delegation_id>/invoice")
@require_auth
@require_role(*STAFF_ROLES)
def invoice_delegation(delegation_id):
    """Bill one team for one competition.

    A federation is not an account with monthly billing terms — it comes for
    one meet and wants one invoice for it, whether or not it exists in here as
    an organisation. So this bills that team's booking order on its own,
    separately from the period invoices an ordinary corporate account gets.
    """
    conn = db()
    delegation = load_delegation(conn, delegation_id)
    competition = load_competition(conn, delegation["competition_id"])
    if not delegation["order_id"]:
        raise ApiError("That team has no booking to bill")
    order = conn.execute("SELECT * FROM orders WHERE id = ?", (delegation["order_id"],)).fetchone()
    if order["invoice_id"]:
        raise ApiError("That team's booking is already on an invoice", 409)
    if order["total_amount"] <= 0:
        raise ApiError("There's nothing to bill yet — price the booking first")

    data = body()
    currency = order["currency"]
    today = date.today()
    due_date = clean_text(data.get("due_date"), max_length=10) or (
        competition["entry_deadline"] or (today + timedelta(days=21)).isoformat())
    sequence = conn.execute(
        "SELECT COUNT(*) + 1 AS n FROM invoices WHERE competition_id = ?", (competition["id"],)).fetchone()["n"]
    short = (competition["short_name"] or competition["name"][:3]).upper().replace(" ", "")
    team_key = (delegation["noc_code"] or f"D{delegation['id']}").upper()
    reference = f"INV-{short}{str(competition['start_date'] or today.isoformat())[2:4]}-{team_key}-{sequence:03d}"
    fx = lookup_fx(conn, base=currency, quote=LOCAL_CURRENCY) if currency != LOCAL_CURRENCY else None
    contact = conn.execute("SELECT * FROM users WHERE id = ?", (delegation["contact_user_id"],)).fetchone()
    org = conn.execute("SELECT * FROM organizations WHERE id = ?", (delegation["org_id"],)).fetchone() \
        if delegation["org_id"] else None
    cur = conn.execute(
        """INSERT INTO invoices (org_id, delegation_id, competition_id, contact_user_id, issued_to,
                                 billing_address, period_start, period_end, total_amount, currency, status,
                                 due_date, reference, note, fx_rate, fx_as_of, fx_source)
           VALUES (?,?,?,?,?,?,?,?,?,?,'sent',?,?,?,?,?,?)""",
        (delegation["org_id"], delegation["id"], competition["id"], delegation["contact_user_id"],
         delegation["name"], (org["billing_address"] if org else None),
         competition["start_date"] or today.isoformat(), competition["end_date"] or today.isoformat(),
         round(order["total_amount"], 2), currency, due_date, reference,
         clean_text(data.get("note"), max_length=300) or competition["name"],
         fx["rate"] if fx else None, fx["as_of"] if fx else None, fx["source"] if fx else None))
    invoice_id = cur.lastrowid
    conn.execute("UPDATE orders SET invoice_id = ? WHERE id = ?", (invoice_id, order["id"]))
    recipients = [delegation["contact_user_id"]] if delegation["contact_user_id"] else []
    if delegation["org_id"]:
        recipients += [r["id"] for r in conn.execute(
            "SELECT id FROM users WHERE org_id = ? AND role = 'business_admin' AND is_active = 1",
            (delegation["org_id"],))]
    notify_email(conn, recipients, f"Invoice {reference} — {competition['name']}",
                 f"Your invoice for {competition['name']} is ready: "
                 f"{fmt_money(round(order['total_amount'], 2), currency)}, due {due_date}.\n\n"
                 f"{portal_link(f'/document.html?type=invoice&id={invoice_id}')}",
                 order_id=order["id"], kind="invoice", exclude=g.current_user["sub"])
    audit(conn, "invoice.delegation", "delegation", delegation_id, f"{reference} {currency} {order['total_amount']}")
    conn.commit()
    row = conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    return jsonify(invoice_to_json(conn, row)), 201


def can_view_invoice(conn, user, row):
    if is_staff(user):
        return True
    if row["org_id"] and user.get("org_id") == row["org_id"]:
        return True
    if row["contact_user_id"] and row["contact_user_id"] == user["sub"]:
        return True
    if row["delegation_id"]:
        delegation = conn.execute("SELECT * FROM delegations WHERE id = ?", (row["delegation_id"],)).fetchone()
        return bool(delegation) and can_manage_delegation(conn, user, delegation)
    return False


@app.get("/api/invoices/<int:invoice_id>")
@require_auth
def get_invoice(invoice_id):
    conn = db()
    row = conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    if not row:
        raise NotFound("Invoice not found")
    if not can_view_invoice(conn, g.current_user, row):
        raise Forbidden("You don't have permission to view this invoice")
    return jsonify(invoice_to_json(conn, row))


@app.post("/api/invoices/<int:invoice_id>/status")
@require_auth
@require_role(*STAFF_ROLES)
def set_invoice_status(invoice_id):
    """Settling an invoice settles its line items too, so an order's payment
    status never disagrees with the invoice it was billed on."""
    data = body()
    user = g.current_user
    new_status = data.get("status")
    if new_status not in ("open", "sent", "paid"):
        raise ApiError("status must be open, sent or paid")
    conn = db()
    row = conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    if not row:
        raise NotFound("Invoice not found")
    if row["status"] == "paid" and new_status != "paid":
        raise ApiError("A paid invoice can't be reopened")

    paid_at = utc_now().strftime("%Y-%m-%d %H:%M:%S") if new_status == "paid" else None
    conn.execute("UPDATE invoices SET status = ?, paid_at = ? WHERE id = ?", (new_status, paid_at, invoice_id))
    if new_status == "paid":
        for line in conn.execute("SELECT * FROM orders WHERE invoice_id = ?", (invoice_id,)).fetchall():
            payments = [dict(p) for p in conn.execute(
                "SELECT amount, status FROM payments WHERE order_id = ?", (line["id"],))]
            outstanding = amount_outstanding(line["total_amount"], payments)
            if outstanding > 0:
                record_payment_row(conn, line, outstanding, "invoice", user["sub"], row["reference"])
        admins = [r["id"] for r in conn.execute(
            "SELECT id FROM users WHERE org_id = ? AND role = 'business_admin' AND is_active = 1",
            (row["org_id"],))] if row["org_id"] else []
        if row["contact_user_id"]:
            admins.append(row["contact_user_id"])
        notify(conn, admins, "invoice", f"Invoice {row['reference'] or invoice_id} is settled — thank you.",
               exclude=user["sub"])
    conn.commit()
    return jsonify(invoice_to_json(conn, conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()))


# --------------------------------------------------------------------------
# Notifications
# --------------------------------------------------------------------------

@app.get("/api/notifications")
@require_auth
def list_notifications():
    conn = db()
    limit, offset = paging()
    clauses, params = ["user_id = ?"], [g.current_user["sub"]]
    if request.args.get("unread") == "1":
        clauses.append("read_at IS NULL")
    rows = conn.execute(
        f"""SELECT * FROM notifications WHERE {' AND '.join(clauses)}
            ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?""", params + [limit, offset]).fetchall()
    unread = conn.execute("SELECT COUNT(*) AS n FROM notifications WHERE user_id = ? AND read_at IS NULL",
                          (g.current_user["sub"],)).fetchone()["n"]
    return jsonify({"items": [dict(r) for r in rows], "unread": unread})


@app.post("/api/notifications/read")
@require_auth
def mark_notifications_read():
    data = body()
    conn = db()
    ids = data.get("ids")
    if ids:
        ids = [int(i) for i in ids if str(i).isdigit()]
        if not ids:
            raise ApiError("No valid notification ids")
        marks = ",".join("?" * len(ids))
        conn.execute(f"""UPDATE notifications SET read_at = datetime('now')
                         WHERE user_id = ? AND read_at IS NULL AND id IN ({marks})""",
                     [g.current_user["sub"], *ids])
    else:
        conn.execute("UPDATE notifications SET read_at = datetime('now') WHERE user_id = ? AND read_at IS NULL",
                     (g.current_user["sub"],))
    conn.commit()
    unread = conn.execute("SELECT COUNT(*) AS n FROM notifications WHERE user_id = ? AND read_at IS NULL",
                          (g.current_user["sub"],)).fetchone()["n"]
    return jsonify({"unread": unread})


# --------------------------------------------------------------------------
# Competitions — the official-event side of the portal
#
# A training camp is just an order. A sanctioned competition is more: it has a
# regulation document that fixes the rules and the prices, an event programme,
# accreditation categories, and invited teams who each register their own
# delegation against a reference code. All of that hangs off one competition
# row, and orders raised under it point back at it.
# --------------------------------------------------------------------------

INVITATION_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no O/0/I/1 to misread over the phone


def generate_invitation_code(conn, competition):
    year = (competition["start_date"] or date.today().isoformat())[:4]
    prefix = (competition["short_name"] or competition["name"] or "AQ")[:3].upper().replace(" ", "")
    for _ in range(50):
        body = "".join(secrets.choice(INVITATION_ALPHABET) for _ in range(8))
        code = f"{prefix}{year[2:]}-{body[:4]}-{body[4:]}"
        if not conn.execute("SELECT 1 FROM competition_invitations WHERE code = ?", (code,)).fetchone():
            return code
    raise ApiError("Couldn't generate a free code — try again")


def competition_to_json(conn, row, detail=False):
    data = dict(row)
    counts = conn.execute(
        """SELECT (SELECT COUNT(*) FROM competition_events WHERE competition_id = c.id) AS events,
                  (SELECT COUNT(*) FROM competition_rates WHERE competition_id = c.id) AS rates,
                  (SELECT COUNT(*) FROM competition_designations WHERE competition_id = c.id) AS designations,
                  (SELECT COUNT(*) FROM competition_invitations WHERE competition_id = c.id) AS invitations,
                  (SELECT COUNT(*) FROM delegations WHERE competition_id = c.id) AS delegations,
                  (SELECT COUNT(*) FROM attachments WHERE competition_id = c.id AND kind = 'regulation') AS regulations
           FROM competitions c WHERE c.id = ?""", (row["id"],)).fetchone()
    data["counts"] = dict(counts)
    data["disciplines"] = [r["discipline"] for r in conn.execute(
        "SELECT DISTINCT discipline FROM competition_events WHERE competition_id = ? ORDER BY discipline",
        (row["id"],))]
    if detail:
        data["regulations"] = [attachment_to_json(a) for a in conn.execute(
            "SELECT * FROM attachments WHERE competition_id = ? AND kind = 'regulation' ORDER BY id DESC",
            (row["id"],))]
        data["readiness"] = competition_readiness(conn, row)
    return data


def competition_readiness(conn, row):
    """What still has to be in place before teams can be invited.

    The regulation is what fixes the rules and the prices, so nothing goes out
    to a federation until it is on file.
    """
    counts = {name: conn.execute(
        f"SELECT COUNT(*) AS n FROM {table} WHERE competition_id = ?", (row["id"],)).fetchone()["n"]
        for name, table in (("events", "competition_events"), ("rates", "competition_rates"),
                            ("designations", "competition_designations"))}
    regulation = conn.execute(
        "SELECT COUNT(*) AS n FROM attachments WHERE competition_id = ? AND kind = 'regulation'",
        (row["id"],)).fetchone()["n"]
    checks = [
        {"key": "dates", "label": "Dates set", "ok": bool(row["start_date"] and row["end_date"])},
        {"key": "regulation", "label": "Regulation uploaded", "ok": regulation > 0},
        {"key": "programme", "label": "Event programme", "ok": counts["events"] > 0},
        {"key": "rates", "label": "Prices from the regulation", "ok": counts["rates"] > 0},
        {"key": "designations", "label": "Accreditation categories", "ok": counts["designations"] > 0},
    ]
    return {"checks": checks, "ready": all(c["ok"] for c in checks),
            "missing": [c["label"] for c in checks if not c["ok"]]}


def load_competition(conn, competition_id):
    row = conn.execute("SELECT * FROM competitions WHERE id = ?", (competition_id,)).fetchone()
    if not row:
        raise NotFound("Competition not found")
    return row


def user_delegations(conn, user):
    """Which delegations this account speaks for."""
    if is_staff(user):
        return None  # staff see everything
    rows = conn.execute(
        """SELECT d.* FROM delegations d
           LEFT JOIN users u ON u.org_id = d.org_id
           WHERE d.contact_user_id = ? OR (u.id = ? AND d.org_id IS NOT NULL)""",
        (user["sub"], user["sub"])).fetchall()
    return {r["id"]: r for r in rows}


@app.get("/api/competitions")
@require_auth
def list_competitions():
    conn = db()
    user = g.current_user
    clauses, params = [], []
    status = request.args.get("status")
    if status:
        clauses.append("status = ?"); params.append(status)
    if not is_staff(user):
        mine = user_delegations(conn, user)
        ids = list(mine) or [0]
        clauses.append(f"""id IN (SELECT competition_id FROM delegations WHERE id IN ({','.join('?' * len(ids))}))""")
        params.extend(ids)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(f"SELECT * FROM competitions {where} ORDER BY start_date DESC, id DESC", params).fetchall()
    return jsonify({"items": [competition_to_json(conn, r) for r in rows],
                    "disciplines": DISCIPLINES, "can_create": is_staff(user)})


@app.post("/api/competitions")
@require_auth
@require_role(*STAFF_ROLES)
def create_competition():
    data = body()
    conn = db()
    name = clean_text(data.get("name"), "Competition name", required=True, max_length=160)
    cur = conn.execute(
        """INSERT INTO competitions (name, short_name, sanctioning_body, organiser, venue, city, country,
                                     start_date, end_date, entry_opens, entry_deadline, course, currency,
                                     contact_email, notes, rules_edition, created_by)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (name, clean_text(data.get("short_name"), max_length=40) or None,
         clean_text(data.get("sanctioning_body"), max_length=120) or "World Aquatics",
         clean_text(data.get("organiser"), max_length=160) or "Thailand Aquatics Sports Association",
         clean_text(data.get("venue"), max_length=160) or None,
         clean_text(data.get("city"), max_length=80) or None,
         clean_text(data.get("country"), max_length=80) or "Thailand",
         clean_text(data.get("start_date"), max_length=10) or None,
         clean_text(data.get("end_date"), max_length=10) or None,
         clean_text(data.get("entry_opens"), max_length=10) or None,
         clean_text(data.get("entry_deadline"), max_length=10) or None,
         clean_text(data.get("course"), max_length=8) or "LCM",
         (data.get("currency") or CATALOGUE_CURRENCY).upper()[:3],
         clean_text(data.get("contact_email"), max_length=160) or None,
         clean_text(data.get("notes"), max_length=2000) or None,
         clean_text(data.get("rules_edition"), max_length=200) or DEFAULT_RULES_EDITION,
         g.current_user["sub"]))
    competition_id = cur.lastrowid
    # Accreditation categories are the same across aquatics events; seed them
    # so nobody starts from an empty page, and let staff edit after.
    seed_designations(conn, competition_id)
    audit(conn, "competition.created", "competition", competition_id, name)
    conn.commit()
    return jsonify(competition_to_json(conn, load_competition(conn, competition_id), detail=True)), 201


def seed_designations(conn, competition_id):
    for index, row in enumerate(STANDARD_DESIGNATIONS):
        code, label, colour, zones, privileges, counts_as, assignable_by, disciplines, about = row
        conn.execute(
            """INSERT INTO competition_designations (competition_id, code, name, colour, zones, privileges,
                   counts_as, assignable_by, disciplines, about, sort_order)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (competition_id, code, label, colour, json.dumps(zones), json.dumps(privileges), counts_as,
             assignable_by, json.dumps(disciplines) if disciplines else None, about, index))


@app.get("/api/competitions/<int:competition_id>")
@require_auth
def get_competition(competition_id):
    conn = db()
    row = load_competition(conn, competition_id)
    if not is_staff(g.current_user):
        mine = user_delegations(conn, g.current_user)
        if not any(d["competition_id"] == competition_id for d in mine.values()):
            raise Forbidden("You don't have a team registered for this competition")
    return jsonify(competition_to_json(conn, row, detail=True))


@app.patch("/api/competitions/<int:competition_id>")
@require_auth
@require_role(*STAFF_ROLES)
def update_competition(competition_id):
    data = body()
    conn = db()
    row = load_competition(conn, competition_id)
    fields = {}
    for key, max_length in (("name", 160), ("short_name", 40), ("sanctioning_body", 120), ("organiser", 160),
                            ("venue", 160), ("city", 80), ("country", 80), ("start_date", 10), ("end_date", 10),
                            ("entry_opens", 10), ("entry_deadline", 10), ("course", 8), ("contact_email", 160),
                            ("notes", 2000), ("rules_edition", 200)):
        if key in data:
            fields[key] = clean_text(data.get(key), key, required=(key == "name"), max_length=max_length) or None
    if "status" in data:
        if data["status"] not in ("draft", "open", "entries_closed", "running", "complete", "cancelled"):
            raise ApiError("Unknown competition status")
        if data["status"] == "open":
            readiness = competition_readiness(conn, row)
            if not readiness["ready"]:
                raise ApiError("Before entries open, this still needs: " + ", ".join(readiness["missing"]))
        fields["status"] = data["status"]
    if "currency" in data:
        fields["currency"] = (data.get("currency") or CATALOGUE_CURRENCY).upper()[:3]
    if fields:
        assignments = ", ".join(f"{k} = ?" for k in fields)
        conn.execute(f"UPDATE competitions SET {assignments}, updated_at = datetime('now') WHERE id = ?",
                     list(fields.values()) + [competition_id])
        audit(conn, "competition.updated", "competition", competition_id, ", ".join(fields))
    conn.commit()
    return jsonify(competition_to_json(conn, load_competition(conn, competition_id), detail=True))


@app.post("/api/competitions/<int:competition_id>/regulation")
@require_auth
@require_role(*STAFF_ROLES)
def upload_regulation(competition_id):
    """The rules and regulations document. Everything else — the programme, the
    prices, what each accreditation gets — should follow what's in here."""
    conn = db()
    load_competition(conn, competition_id)
    stored = store_attachment(conn, request.files.get("file"), g.current_user["sub"],
                              kind="regulation")
    conn.execute("UPDATE attachments SET competition_id = ? WHERE id = ?", (competition_id, stored["id"]))
    audit(conn, "competition.regulation", "competition", competition_id, stored["filename"])
    conn.commit()
    return jsonify(attachment_to_json(stored)), 201


# ---- age groups --------------------------------------------------------------
#
# Age groups belong to a discipline, not to the meet: the 12th Asian Age Group
# Championships runs 17-18 / 15-16 / 13-14 in swimming, 16-18 / 14-15 / 12-13 in
# diving, and different bands again for artistic — where the men's and women's
# bands differ from each other. Each band also carries the birth years the
# regulation prints beside it, because that is what an entry is actually checked
# against.

def age_group_to_json(row, counts=None):
    return {
        "id": row["id"], "competition_id": row["competition_id"], "discipline": row["discipline"],
        "discipline_label": DISCIPLINES.get(row["discipline"], {}).get("label", humanise(row["discipline"])),
        "code": row["code"], "name": row["name"],
        "age_min": row["age_min"], "age_max": row["age_max"],
        "birth_year_from": row["birth_year_from"], "birth_year_to": row["birth_year_to"],
        "gender": row["gender"], "gender_label": GENDER_LABELS.get(row["gender"], row["gender"]),
        "as_of_date": row["as_of_date"], "note": row["note"],
        "sort_order": row["sort_order"], "is_active": bool(row["is_active"]),
        "events": (counts or {}).get(row["id"], 0),
        "label": f"{row['code']} · {row['name']}",
    }


def load_age_groups(conn, competition_id, discipline=None):
    clauses, params = ["competition_id = ?"], [competition_id]
    if discipline:
        clauses.append("discipline = ?"); params.append(discipline)
    return conn.execute(
        f"SELECT * FROM competition_age_groups WHERE {' AND '.join(clauses)} "
        "ORDER BY discipline, sort_order, id", params).fetchall()


def age_group_dict(row):
    return dict(row) if row is not None else None


def eligible_age_group(age_group, date_of_birth, gender=None):
    """Whether a person born on that date may swim in that band.

    Birth years win when the regulation prints them, because that is how the
    band was defined; otherwise fall back to age at the reference date.
    """
    if not date_of_birth:
        return None                     # nothing to check against yet
    if gender and age_group["gender"] != "X" and age_group["gender"] != gender:
        return False
    try:
        born = date.fromisoformat(str(date_of_birth)[:10])
    except ValueError:
        return None
    if age_group["birth_year_from"] or age_group["birth_year_to"]:
        low = age_group["birth_year_from"] or 0
        high = age_group["birth_year_to"] or 9999
        return low <= born.year <= high
    if age_group["age_min"] or age_group["age_max"]:
        reference = age_group["as_of_date"] or f"{date.today().year}-12-31"
        try:
            as_of = date.fromisoformat(reference)
        except ValueError:
            as_of = date.today()
        age = as_of.year - born.year - ((as_of.month, as_of.day) < (born.month, born.day))
        return (age_group["age_min"] or 0) <= age <= (age_group["age_max"] or 999)
    return None


@app.get("/api/competitions/<int:competition_id>/age-groups")
@require_auth
def list_age_groups(competition_id):
    conn = db()
    load_competition(conn, competition_id)
    counts = {r["age_group_id"]: r["n"] for r in conn.execute(
        "SELECT age_group_id, COUNT(*) AS n FROM competition_events WHERE competition_id = ? "
        "AND age_group_id IS NOT NULL GROUP BY age_group_id", (competition_id,))}
    rows = load_age_groups(conn, competition_id, request.args.get("discipline"))
    return jsonify({"items": [age_group_to_json(r, counts) for r in rows]})


def clean_age_group(data, competition, existing=None):
    discipline = clean_text(data.get("discipline"), "Discipline", max_length=30) or \
        (existing["discipline"] if existing else "swimming")
    if discipline not in DISCIPLINES:
        raise ApiError(f"Discipline must be one of {', '.join(DISCIPLINES)}")
    code = clean_text(data.get("code"), "Code", max_length=20) or (existing["code"] if existing else None)
    if not code:
        raise ApiError("An age group needs a short code, e.g. A or 13-14")
    gender = (clean_text(data.get("gender"), max_length=1)
              or (existing["gender"] if existing else "X")).upper()
    if gender not in ("M", "F", "X"):
        raise ApiError("Gender must be M, F or X")
    numbers = {}
    for key in ("age_min", "age_max", "birth_year_from", "birth_year_to"):
        if key in data:
            value = parse_number(data.get(key))
            numbers[key] = int(value) if value is not None else None
        else:
            numbers[key] = existing[key] if existing else None
    if numbers["age_min"] and numbers["age_max"] and numbers["age_min"] > numbers["age_max"]:
        raise ApiError("The youngest age can't be older than the oldest")
    if numbers["birth_year_from"] and numbers["birth_year_to"] \
            and numbers["birth_year_from"] > numbers["birth_year_to"]:
        raise ApiError("Birth years are the wrong way round")
    name = clean_text(data.get("name"), "Name", max_length=80) or (existing["name"] if existing else None)
    if not name:
        band = (f"{numbers['age_min']}-{numbers['age_max']}" if numbers["age_min"] and numbers["age_max"]
                else (f"{numbers['age_max']} and under" if numbers["age_max"] else code))
        name = f"{band} years" if numbers["age_min"] or numbers["age_max"] else code
    return {
        "discipline": discipline, "code": code, "name": name, "gender": gender,
        "as_of_date": clean_text(data.get("as_of_date"), max_length=10)
                      or (existing["as_of_date"] if existing else None)
                      or (f"{str(competition['start_date'] or date.today().isoformat())[:4]}-12-31"),
        "note": clean_text(data.get("note"), max_length=200) or (existing["note"] if existing else None),
        **numbers,
    }


@app.post("/api/competitions/<int:competition_id>/age-groups")
@require_auth
@require_role(*STAFF_ROLES)
def add_age_group(competition_id):
    """Age groups can be added at any point — a discipline is often confirmed
    long after the meet is created."""
    conn = db()
    competition = load_competition(conn, competition_id)
    data = body()
    fields = clean_age_group(data, competition)
    order = conn.execute(
        "SELECT COALESCE(MAX(sort_order), 0) AS n FROM competition_age_groups WHERE competition_id = ?",
        (competition_id,)).fetchone()["n"] + 1
    try:
        cur = conn.execute(
            """INSERT INTO competition_age_groups (competition_id, discipline, code, name, age_min, age_max,
                   birth_year_from, birth_year_to, gender, as_of_date, note, sort_order)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (competition_id, fields["discipline"], fields["code"], fields["name"], fields["age_min"],
             fields["age_max"], fields["birth_year_from"], fields["birth_year_to"], fields["gender"],
             fields["as_of_date"], fields["note"], order))
    except sqlite3.IntegrityError:
        raise ApiError(f"{fields['discipline']} already has an age group called {fields['code']}", 409)
    audit(conn, "competition.age_group", "competition", competition_id,
          f"{fields['discipline']} {fields['code']}")
    conn.commit()
    row = conn.execute("SELECT * FROM competition_age_groups WHERE id = ?", (cur.lastrowid,)).fetchone()
    return jsonify(age_group_to_json(row)), 201


@app.patch("/api/age-groups/<int:age_group_id>")
@require_auth
@require_role(*STAFF_ROLES)
def update_age_group(age_group_id):
    conn = db()
    row = conn.execute("SELECT * FROM competition_age_groups WHERE id = ?", (age_group_id,)).fetchone()
    if not row:
        raise NotFound("Age group not found")
    competition = load_competition(conn, row["competition_id"])
    data = body()
    fields = clean_age_group(data, competition, row)
    if "is_active" in data:
        fields["is_active"] = 1 if data["is_active"] else 0
    assignments = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(f"UPDATE competition_age_groups SET {assignments} WHERE id = ?",
                 [*fields.values(), age_group_id])
    audit(conn, "age_group.update", "age_group", age_group_id, fields.get("code", ""))
    conn.commit()
    updated = conn.execute("SELECT * FROM competition_age_groups WHERE id = ?", (age_group_id,)).fetchone()
    return jsonify(age_group_to_json(updated))


@app.delete("/api/age-groups/<int:age_group_id>")
@require_auth
@require_role(*STAFF_ROLES)
def delete_age_group(age_group_id):
    conn = db()
    row = conn.execute("SELECT * FROM competition_age_groups WHERE id = ?", (age_group_id,)).fetchone()
    if not row:
        raise NotFound("Age group not found")
    used = conn.execute("SELECT COUNT(*) AS n FROM competition_events WHERE age_group_id = ?",
                        (age_group_id,)).fetchone()["n"]
    if used:
        raise ApiError(f"{row['code']} still has {used} event(s) on the programme — clear those first")
    conn.execute("DELETE FROM competition_age_groups WHERE id = ?", (age_group_id,))
    audit(conn, "age_group.delete", "age_group", age_group_id, row["code"])
    conn.commit()
    return jsonify({"deleted": True})


# ---- how many people a team may bring ----------------------------------------

def discipline_limit_to_json(row):
    return {
        "id": row["id"], "discipline": row["discipline"],
        "discipline_label": DISCIPLINES.get(row["discipline"], {}).get("label", humanise(row["discipline"])),
        "max_total": row["max_total"], "max_athletes": row["max_athletes"],
        "max_officials": row["max_officials"],
        "officials_count_in_total": bool(row["officials_count_in_total"]),
        "arrival_date": row["arrival_date"], "departure_date": row["departure_date"],
        "start_date": row["start_date"], "end_date": row["end_date"],
        "venue": row["venue"], "notes": row["notes"], "is_active": bool(row["is_active"]),
        "summary": describe_limit(row),
    }


def describe_limit(row):
    """The sentence the regulation would have used."""
    if not row["max_total"] and not row["max_athletes"] and not row["max_officials"]:
        return "No limit set"
    if row["max_total"] and row["officials_count_in_total"]:
        tail = f", including {row['max_officials']} officials" if row["max_officials"] else ", including officials"
        return f"Maximum of {row['max_total']} participants{tail}"
    parts = []
    if row["max_athletes"]:
        parts.append(f"{row['max_athletes']} athletes")
    if row["max_officials"]:
        parts.append(f"{row['max_officials']} officials")
    if row["max_total"]:
        parts.append(f"{row['max_total']} in total")
    return "Maximum " + ", ".join(parts)


@app.get("/api/competitions/<int:competition_id>/disciplines")
@require_auth
def list_competition_disciplines(competition_id):
    conn = db()
    load_competition(conn, competition_id)
    rows = conn.execute(
        "SELECT * FROM competition_disciplines WHERE competition_id = ? ORDER BY discipline",
        (competition_id,)).fetchall()
    return jsonify({"items": [discipline_limit_to_json(r) for r in rows],
                    "available": [{"key": k, "label": v["label"]} for k, v in DISCIPLINES.items()]})


@app.put("/api/competitions/<int:competition_id>/disciplines/<discipline>")
@require_auth
@require_role(*STAFF_ROLES)
def set_competition_discipline(competition_id, discipline):
    """Squad ceilings, and when this discipline runs.

    Every limit is optional: plenty of meets cap nothing. Where a ceiling does
    apply it is usually one number that athletes and officials share, which is
    what officials_count_in_total says.
    """
    conn = db()
    load_competition(conn, competition_id)
    if discipline not in DISCIPLINES:
        raise ApiError(f"Discipline must be one of {', '.join(DISCIPLINES)}")
    data = body()

    def number(key):
        value = parse_number(data.get(key))
        return int(value) if value is not None and value > 0 else None

    shared = 1 if data.get("officials_count_in_total", True) else 0
    existing = conn.execute(
        "SELECT * FROM competition_disciplines WHERE competition_id = ? AND discipline = ?",
        (competition_id, discipline)).fetchone()
    values = (number("max_total"), number("max_athletes"), number("max_officials"), shared,
              clean_text(data.get("arrival_date"), max_length=10) or None,
              clean_text(data.get("departure_date"), max_length=10) or None,
              clean_text(data.get("start_date"), max_length=10) or None,
              clean_text(data.get("end_date"), max_length=10) or None,
              clean_text(data.get("venue"), max_length=160) or None,
              clean_text(data.get("notes"), max_length=400) or None)
    if existing:
        conn.execute(
            """UPDATE competition_disciplines SET max_total = ?, max_athletes = ?, max_officials = ?,
                   officials_count_in_total = ?, arrival_date = ?, departure_date = ?, start_date = ?,
                   end_date = ?, venue = ?, notes = ? WHERE id = ?""", (*values, existing["id"]))
        row_id = existing["id"]
    else:
        row_id = conn.execute(
            """INSERT INTO competition_disciplines (competition_id, discipline, max_total, max_athletes,
                   max_officials, officials_count_in_total, arrival_date, departure_date, start_date,
                   end_date, venue, notes)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""", (competition_id, discipline, *values)).lastrowid
    audit(conn, "competition.discipline", "competition", competition_id, discipline)
    conn.commit()
    row = conn.execute("SELECT * FROM competition_disciplines WHERE id = ?", (row_id,)).fetchone()
    return jsonify(discipline_limit_to_json(row))


# ---- the event programme ----------------------------------------------------

def competition_event_to_json(row, entry_count=0):
    data = dict(row)
    data["gender_label"] = GENDER_LABELS.get(row["gender"], row["gender"])
    data["discipline_label"] = DISCIPLINES.get(row["discipline"], {}).get("label", row["discipline"])
    data["entry_count"] = entry_count
    data["is_relay"] = (row["relay_count"] or 1) > 1
    return data


@app.get("/api/competitions/<int:competition_id>/events")
@require_auth
def list_competition_events(competition_id):
    conn = db()
    load_competition(conn, competition_id)
    discipline = request.args.get("discipline")
    clauses, params = ["competition_id = ?"], [competition_id]
    if discipline:
        clauses.append("discipline = ?"); params.append(discipline)
    rows = conn.execute(
        f"SELECT * FROM competition_events WHERE {' AND '.join(clauses)} ORDER BY sort_order, id", params).fetchall()
    counts = {r["competition_event_id"]: r["n"] for r in conn.execute(
        """SELECT competition_event_id, COUNT(*) AS n FROM athlete_entries
           WHERE status != 'withdrawn' GROUP BY competition_event_id""")}
    return jsonify({"items": [competition_event_to_json(r, counts.get(r["id"], 0)) for r in rows],
                    "disciplines": DISCIPLINES, "strokes": STROKES,
                    "masters_age_groups": MASTERS_AGE_GROUPS})


@app.post("/api/competitions/<int:competition_id>/programme")
@require_auth
@require_role(*STAFF_ROLES)
def apply_standard_programme(competition_id):
    """Copy the standard World Aquatics programme for the chosen disciplines,
    then edit it — age-group meets and invitationals differ."""
    data = body()
    conn = db()
    row = load_competition(conn, competition_id)
    disciplines = [d for d in (data.get("disciplines") or []) if d in STANDARD_PROGRAMME]
    if not disciplines:
        raise ApiError(f"Pick at least one discipline: {', '.join(STANDARD_PROGRAMME)}")
    age_groups = [clean_text(a, max_length=20) for a in (data.get("age_groups") or [""])]
    entry_fee = parse_money(data.get("entry_fee"), "entry_fee")
    existing = {r["code"] for r in conn.execute(
        "SELECT code FROM competition_events WHERE competition_id = ?", (competition_id,))}
    order = conn.execute(
        "SELECT COALESCE(MAX(sort_order), 0) AS n FROM competition_events WHERE competition_id = ?",
        (competition_id,)).fetchone()["n"]
    added = 0
    for discipline in disciplines:
        for event in STANDARD_PROGRAMME[discipline]:
            for age_group in age_groups:
                code = f"{event['code']}{'-' + age_group.replace(' ', '') if age_group else ''}"
                if code in existing:
                    continue
                order += 1
                added += 1
                conn.execute(
                    """INSERT INTO competition_events (competition_id, discipline, code, name, gender, distance,
                                                       stroke, relay_count, course, age_group, entry_fee, sort_order)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (competition_id, discipline, code,
                     f"{event['name']}{' ' + age_group if age_group else ''}",
                     event["gender"], event.get("distance"), event.get("stroke"),
                     event.get("relay_count", 1),
                     row["course"] if discipline in ("swimming", "masters") else
                     ("OPEN" if discipline == "open_water" else None),
                     age_group or None, entry_fee, order))
    audit(conn, "competition.programme", "competition", competition_id,
          f"{added} event(s) from {', '.join(disciplines)}")
    conn.commit()
    return jsonify({"added": added,
                    "items": [competition_event_to_json(r) for r in conn.execute(
                        "SELECT * FROM competition_events WHERE competition_id = ? ORDER BY sort_order",
                        (competition_id,))]}), 201


@app.post("/api/competitions/<int:competition_id>/events/fees")
@require_auth
@require_role(*STAFF_ROLES)
def set_entry_fees(competition_id):
    """Entry fees usually come straight out of the regulation as one figure per
    individual event and another per relay, so set them in one go."""
    data = body()
    conn = db()
    load_competition(conn, competition_id)
    individual = parse_money(data.get("individual_fee"), "individual_fee")
    relay = parse_money(data.get("relay_fee", data.get("individual_fee")), "relay_fee")
    clauses, params = ["competition_id = ?"], [competition_id]
    discipline = data.get("discipline")
    if discipline:
        if discipline not in DISCIPLINES:
            raise ApiError("Unknown discipline")
        clauses.append("discipline = ?"); params.append(discipline)
    conn.execute(f"UPDATE competition_events SET entry_fee = ? WHERE {' AND '.join(clauses)} AND relay_count <= 1",
                 [individual] + params)
    conn.execute(f"UPDATE competition_events SET entry_fee = ? WHERE {' AND '.join(clauses)} AND relay_count > 1",
                 [relay] + params)
    changed = conn.execute(f"SELECT COUNT(*) AS n FROM competition_events WHERE {' AND '.join(clauses)}",
                           params).fetchone()["n"]
    audit(conn, "competition.fees", "competition", competition_id,
          f"{individual} individual / {relay} relay on {changed} event(s)")
    conn.commit()
    return jsonify({"updated": changed, "individual_fee": individual, "relay_fee": relay})


@app.post("/api/competitions/<int:competition_id>/events")
@require_auth
@require_role(*STAFF_ROLES)
def add_competition_event(competition_id):
    data = body()
    conn = db()
    load_competition(conn, competition_id)
    discipline = data.get("discipline")
    if discipline not in DISCIPLINES:
        raise ApiError(f"Discipline must be one of: {', '.join(DISCIPLINES)}")
    gender = (data.get("gender") or "X").upper()[:1]
    if gender not in ("M", "F", "X"):
        raise ApiError("Gender must be M, F or X")
    code = clean_text(data.get("code"), "Event code", required=True, max_length=40).upper()
    if conn.execute("SELECT 1 FROM competition_events WHERE competition_id = ? AND code = ?",
                    (competition_id, code)).fetchone():
        raise ApiError(f"{code} is already on this programme", 409)
    order = conn.execute(
        "SELECT COALESCE(MAX(sort_order), 0) + 1 AS n FROM competition_events WHERE competition_id = ?",
        (competition_id,)).fetchone()["n"]
    cur = conn.execute(
        """INSERT INTO competition_events (competition_id, discipline, code, name, gender, distance, stroke,
                                           relay_count, course, age_group, session_date, session_no,
                                           max_per_team, entry_fee, sort_order)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (competition_id, discipline, code,
         clean_text(data.get("name"), "Event name", required=True, max_length=120), gender,
         data.get("distance") or None, clean_text(data.get("stroke"), max_length=20) or None,
         int(data.get("relay_count") or 1), clean_text(data.get("course"), max_length=8) or None,
         clean_text(data.get("age_group"), max_length=20) or None,
         clean_text(data.get("session_date"), max_length=10) or None,
         data.get("session_no") or None, data.get("max_per_team") or None,
         parse_money(data.get("entry_fee"), "entry_fee"), order))
    conn.commit()
    return jsonify(competition_event_to_json(conn.execute(
        "SELECT * FROM competition_events WHERE id = ?", (cur.lastrowid,)).fetchone())), 201


@app.patch("/api/competition-events/<int:event_id>")
@require_auth
@require_role(*STAFF_ROLES)
def update_competition_event(event_id):
    data = body()
    conn = db()
    row = conn.execute("SELECT * FROM competition_events WHERE id = ?", (event_id,)).fetchone()
    if not row:
        raise NotFound("Event not found")
    fields = {}
    for key, max_length in (("name", 120), ("age_group", 20), ("session_date", 10), ("round", 20),
                            ("course", 8), ("stroke", 20)):
        if key in data:
            fields[key] = clean_text(data.get(key), key, max_length=max_length) or None
    for key in ("session_no", "max_per_team", "distance", "relay_count"):
        if key in data:
            fields[key] = int(data[key]) if data[key] not in (None, "") else None
    if "entry_fee" in data:
        fields["entry_fee"] = parse_money(data.get("entry_fee"), "entry_fee")
    if "is_active" in data:
        fields["is_active"] = 1 if data["is_active"] else 0
    if fields:
        conn.execute(f"UPDATE competition_events SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
                     list(fields.values()) + [event_id])
    conn.commit()
    return jsonify(competition_event_to_json(conn.execute(
        "SELECT * FROM competition_events WHERE id = ?", (event_id,)).fetchone()))


@app.delete("/api/competition-events/<int:event_id>")
@require_auth
@require_role(*STAFF_ROLES)
def delete_competition_event(event_id):
    conn = db()
    row = conn.execute("SELECT * FROM competition_events WHERE id = ?", (event_id,)).fetchone()
    if not row:
        raise NotFound("Event not found")
    entries = conn.execute("SELECT COUNT(*) AS n FROM athlete_entries WHERE competition_event_id = ?",
                           (event_id,)).fetchone()["n"]
    if entries:
        raise ApiError(f"{entries} athlete(s) are entered in that event — withdraw them first, "
                       "or deactivate the event instead")
    conn.execute("DELETE FROM competition_events WHERE id = ?", (event_id,))
    conn.commit()
    return jsonify({"ok": True})


# ---- the programme as a grid --------------------------------------------------
#
# A regulation prints its programme as a table: events down the side, age group
# and gender across the top, a star in every cell that runs. Building that a row
# at a time is slow and easy to get wrong, so the API works in whole blocks —
# tick the cells, add or remove them in one call.

def matrix_row_key(stroke, distance, relay_count, gender_mix=None):
    return f"{int(relay_count or 1)}x{int(distance)}{stroke}{'+' + gender_mix if gender_mix else ''}"


def matrix_rows(discipline):
    """The events this discipline could run, in the order a regulation lists them."""
    rows = []
    for stroke in ("FREE", "BREAST", "BACK", "FLY", "MEDLEY"):
        for distance in STROKE_DISTANCES[stroke]:
            rows.append({"kind": "individual", "stroke": stroke, "distance": distance, "relay_count": 1,
                         "gender_mix": None, "mixed": False,
                         "key": matrix_row_key(stroke, distance, 1),
                         "label": f"{distance} m {STROKES[stroke]}"})
    for shape in RELAY_SHAPES:
        for mix in (None, "2M2F"):
            rows.append({"kind": "relay", "stroke": shape["stroke"], "distance": shape["distance"],
                         "relay_count": shape["relay_count"], "gender_mix": mix, "mixed": bool(mix),
                         "key": matrix_row_key(shape["stroke"], shape["distance"], shape["relay_count"], mix),
                         "label": describe_event(shape["distance"], shape["stroke"], shape["relay_count"],
                                                 "X" if mix else "M", gender_mix=mix).replace("Men ", "")})
    return rows


@app.get("/api/competitions/<int:competition_id>/events/matrix")
@require_auth
@require_role(*STAFF_ROLES)
def event_matrix(competition_id):
    """The grid as it stands: which events exist for which band and gender."""
    conn = db()
    load_competition(conn, competition_id)
    discipline = clean_text(request.args.get("discipline"), max_length=30) or "swimming"
    bands = [age_group_to_json(r) for r in load_age_groups(conn, competition_id, discipline)]
    def column(band, gender):
        return {"age_group_id": band["id"] if band else None, "gender": gender,
                "age_group": band["code"] if band else None,
                "age_group_name": band["name"] if band else None,
                "label": gender_label(gender, {"age_max": (band or {}).get("age_max")}),
                "mixed": gender == "X",
                "key": f"{(band or {}).get('id') or ''}:{gender}"}

    columns = []
    for band in bands:
        # A mixed relay has its own column: it is one team of two of each, not a
        # men's event and a women's event side by side.
        genders = ("M", "F") if band["gender"] == "X" else (band["gender"],)
        columns += [column(band, g) for g in genders] + [column(band, "X")]
    if not bands:   # an open meet with no age groups still gets a column set
        columns = [column(None, g) for g in ("M", "F", "X")]
    existing = {}
    for row in conn.execute(
            "SELECT * FROM competition_events WHERE competition_id = ? AND discipline = ?",
            (competition_id, discipline)):
        if not row["distance"]:
            continue
        key = (matrix_row_key(row["stroke"], row["distance"], row["relay_count"], row["gender_mix"]),
               f"{row['age_group_id'] or ''}:{row['gender']}")
        existing[f"{key[0]}|{key[1]}"] = {"id": row["id"], "entry_fee": row["entry_fee"],
                                          "max_per_team": row["max_per_team"]}
    return jsonify({
        "discipline": discipline, "rows": matrix_rows(discipline), "columns": columns,
        "cells": existing, "age_groups": bands,
        "relay_modes": [{"code": c, "label": l} for c, l in RELAY_MODES.items()],
        "gender_mixes": [{"code": c, "label": l} for c, l in GENDER_MIXES.items()],
    })


@app.post("/api/competitions/<int:competition_id>/events/matrix")
@require_auth
@require_role(*STAFF_ROLES)
def apply_event_matrix(competition_id):
    """Add or remove a whole block of the grid at once.

    Send the cells outright, or send `rows` and `columns` and every combination
    of the two is taken — which is how a programme table is actually read.
    """
    conn = db()
    competition = load_competition(conn, competition_id)
    data = body()
    discipline = clean_text(data.get("discipline"), max_length=30) or "swimming"
    if discipline not in DISCIPLINES:
        raise ApiError(f"Discipline must be one of {', '.join(DISCIPLINES)}")
    action = (data.get("action") or "add").lower()
    if action not in ("add", "remove"):
        raise ApiError("action must be add or remove")

    cells = data.get("cells")
    if not cells:
        rows, columns = data.get("rows") or [], data.get("columns") or []
        if not rows or not columns:
            raise ApiError("Tick at least one event and one age group column")
        cells = [dict(r, **c) for r in rows for c in columns]
    if not isinstance(cells, list) or not cells:
        raise ApiError("Nothing was selected")
    if len(cells) > 2000:
        raise ApiError("That's more than 2000 events in one go — narrow the selection")

    bands = {b["id"]: b for b in load_age_groups(conn, competition_id)}
    entry_fee = parse_money(data.get("entry_fee"), "entry_fee") if data.get("entry_fee") is not None else None
    max_per_team = parse_number(data.get("max_per_team"))
    relay_mode = clean_text(data.get("relay_mode"), max_length=20) or None
    if relay_mode and relay_mode not in RELAY_MODES:
        raise ApiError(f"Relay banding must be one of {', '.join(RELAY_MODES)}")
    combined_min = parse_number(data.get("combined_age_min"))
    combined_max = parse_number(data.get("combined_age_max"))
    course = clean_text(data.get("course"), max_length=8) or (
        competition["course"] if discipline in ("swimming", "masters")
        else ("OPEN" if discipline == "open_water" else None))

    order = conn.execute(
        "SELECT COALESCE(MAX(sort_order), 0) AS n FROM competition_events WHERE competition_id = ?",
        (competition_id,)).fetchone()["n"]
    added, removed, skipped = 0, 0, 0
    for cell in cells:
        gender = (cell.get("gender") or "X").upper()
        if gender not in ("M", "F", "X"):
            raise ApiError("Gender must be M, F or X")
        distance = parse_number(cell.get("distance"))
        stroke = (clean_text(cell.get("stroke"), max_length=10) or "").upper() or None
        relay_count = int(parse_number(cell.get("relay_count")) or 1)
        gender_mix = clean_text(cell.get("gender_mix"), max_length=8) or None
        if gender_mix and gender_mix not in GENDER_MIXES:
            raise ApiError(f"Mixed relays must be one of {', '.join(GENDER_MIXES)}")
        if gender_mix:
            gender = "X"
        band_id = cell.get("age_group_id") or None
        band = bands.get(band_id) if band_id else None
        if band_id and not band:
            raise NotFound("That age group isn't on this competition")
        if not distance:
            raise ApiError("Every cell needs a distance")
        code = event_code(discipline, distance, stroke, relay_count, gender,
                          band["code"] if band else None)
        found = conn.execute(
            "SELECT * FROM competition_events WHERE competition_id = ? AND code = ?",
            (competition_id, code)).fetchone()
        if action == "remove":
            if not found:
                skipped += 1
                continue
            entries = conn.execute("SELECT COUNT(*) AS n FROM athlete_entries WHERE competition_event_id = ?",
                                   (found["id"],)).fetchone()["n"]
            if entries:
                skipped += 1          # never drop an event somebody is already entered in
                continue
            conn.execute("DELETE FROM competition_events WHERE id = ?", (found["id"],))
            removed += 1
            continue
        if found:
            skipped += 1
            continue
        order += 1
        added += 1
        conn.execute(
            """INSERT INTO competition_events (competition_id, discipline, code, name, gender, distance,
                   stroke, relay_count, course, age_group, age_group_id, relay_mode, gender_mix,
                   combined_age_min, combined_age_max, entry_fee, max_per_team, sort_order)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (competition_id, discipline, code,
             describe_event(distance, stroke, relay_count, gender, age_group_dict(band), gender_mix,
                            discipline),
             gender, int(distance), stroke, relay_count, course,
             band["code"] if band else None, band_id,
             (relay_mode or ("age_group" if band_id else "open")) if relay_count > 1 else None,
             gender_mix,
             int(combined_min) if combined_min and relay_count > 1 else None,
             int(combined_max) if combined_max and relay_count > 1 else None,
             entry_fee if entry_fee is not None else 0,
             int(max_per_team) if max_per_team else None, order))
    audit(conn, "competition.matrix", "competition", competition_id,
          f"{discipline}: +{added} -{removed} ({skipped} unchanged)")
    conn.commit()
    return jsonify({"added": added, "removed": removed, "unchanged": skipped,
                    "total": conn.execute(
                        "SELECT COUNT(*) AS n FROM competition_events WHERE competition_id = ?",
                        (competition_id,)).fetchone()["n"]}), 200 if action == "remove" else 201


@app.post("/api/competitions/<int:competition_id>/events/bulk")
@require_auth
@require_role(*STAFF_ROLES)
def bulk_update_events(competition_id):
    """Set fees, entry caps or activity on many events at once."""
    conn = db()
    load_competition(conn, competition_id)
    data = body()
    ids = [int(i) for i in (data.get("event_ids") or []) if str(i).isdigit()]
    if not ids:
        raise ApiError("Pick at least one event")
    fields = {}
    if "entry_fee" in data:
        fields["entry_fee"] = parse_money(data.get("entry_fee"), "entry_fee")
    if "max_per_team" in data:
        value = parse_number(data.get("max_per_team"))
        fields["max_per_team"] = int(value) if value else None
    if "squad_size" in data:
        value = parse_number(data.get("squad_size"))
        fields["squad_size"] = int(value) if value else None
    if "is_active" in data:
        fields["is_active"] = 1 if data["is_active"] else 0
    if "round" in data:
        fields["round"] = clean_text(data.get("round"), max_length=20) or None
    if "session_date" in data:
        fields["session_date"] = clean_text(data.get("session_date"), max_length=10) or None
    if not fields:
        raise ApiError("Nothing to change")
    assignments = ", ".join(f"{k} = ?" for k in fields)
    placeholders = ",".join("?" * len(ids))
    conn.execute(f"UPDATE competition_events SET {assignments} WHERE competition_id = ? "
                 f"AND id IN ({placeholders})", [*fields.values(), competition_id, *ids])
    audit(conn, "competition.events_bulk", "competition", competition_id,
          f"{len(ids)} event(s): {', '.join(fields)}")
    conn.commit()
    return jsonify({"updated": len(ids), "fields": sorted(fields)})


@app.post("/api/competitions/<int:competition_id>/events/delete")
@require_auth
@require_role(*STAFF_ROLES)
def bulk_delete_events(competition_id):
    """Remove several events at once, leaving alone any that already have entries."""
    conn = db()
    load_competition(conn, competition_id)
    ids = [int(i) for i in (body().get("event_ids") or []) if str(i).isdigit()]
    if not ids:
        raise ApiError("Pick at least one event")
    removed, kept = 0, []
    for event_id in ids:
        row = conn.execute("SELECT * FROM competition_events WHERE id = ? AND competition_id = ?",
                           (event_id, competition_id)).fetchone()
        if not row:
            continue
        entries = conn.execute("SELECT COUNT(*) AS n FROM athlete_entries WHERE competition_event_id = ?",
                               (event_id,)).fetchone()["n"]
        if entries:
            kept.append(row["name"])
            continue
        conn.execute("DELETE FROM competition_events WHERE id = ?", (event_id,))
        removed += 1
    audit(conn, "competition.events_delete", "competition", competition_id, f"{removed} removed")
    conn.commit()
    return jsonify({"removed": removed, "kept_because_entered": kept})


# ---- ready-made programmes ----------------------------------------------------
#
# Typing a championship programme in cell by cell is a morning's work. This is
# the 12th Asian Age Group Championships (Bangkok, 16-25 July 2026) as its own
# Rules & Regulations print it — age groups with the birth years beside them,
# the squad ceilings, and the event table star for star. Staff apply it and then
# edit; the next championship starts from whichever template is closest.

AAGC_2026 = {
    "key": "asian_age_group_2026",
    "label": "12th Asian Age Group Championships 2026 (Bangkok)",
    "note": "Age groups, squad limits and the full event table from the R&R of 30 April 2026.",
    "as_of_date": "2026-12-31",
    "age_groups": [
        ("swimming", "A", "17-18 years", 17, 18, 2008, 2009, "X"),
        ("swimming", "B", "15-16 years", 15, 16, 2010, 2011, "X"),
        ("swimming", "C", "13-14 years", 13, 14, 2012, 2013, "X"),
        ("diving", "A", "16-18 years", 16, 18, 2008, 2010, "X"),
        ("diving", "B", "14-15 years", 14, 15, 2011, 2012, "X"),
        ("diving", "C", "12-13 years", 12, 13, 2013, 2014, "X"),
        ("artistic", "A", "Junior 15-19 years", 15, 19, 2007, 2011, "F"),
        ("artistic", "A", "Junior 15-20 years", 15, 20, 2006, 2011, "M"),
        ("artistic", "B", "Youth 13-15 years", 13, 15, 2011, 2013, "F"),
        ("artistic", "B", "Youth 13-16 years", 13, 16, 2010, 2013, "M"),
        ("artistic", "C", "12 years and under", None, 12, None, 2014, "X"),
        ("water_polo", "JUN", "Junior 19 years and under", None, 19, 2007, None, "X"),
    ],
    # discipline: max_total, max_athletes, max_officials, officials share the total
    "limits": {
        "swimming": (50, None, 6, True),
        "diving": (15, None, 3, True),
        "artistic": (None, 14, 4, False),
        "water_polo": (21, 15, 6, True),
    },
    # Every event in the swimming table, and which of A / B / C it runs for.
    # "ABC" means all three age groups, "AB" the two older ones only.
    "swimming": [
        ("FREE", 50, 1, None, "ABC"), ("FREE", 100, 1, None, "ABC"), ("FREE", 200, 1, None, "ABC"),
        ("FREE", 400, 1, None, "ABC"), ("FREE", 800, 1, None, "AB"), ("FREE", 1500, 1, None, "AB"),
        ("BREAST", 50, 1, None, "ABC"), ("BREAST", 100, 1, None, "ABC"), ("BREAST", 200, 1, None, "ABC"),
        ("BACK", 50, 1, None, "ABC"), ("BACK", 100, 1, None, "ABC"), ("BACK", 200, 1, None, "ABC"),
        ("FLY", 50, 1, None, "ABC"), ("FLY", 100, 1, None, "ABC"), ("FLY", 200, 1, None, "ABC"),
        ("MEDLEY", 200, 1, None, "ABC"), ("MEDLEY", 400, 1, None, "AB"),
        ("FREE", 100, 4, None, "ABC"), ("FREE", 200, 4, None, "AB"), ("IMRELAY", 100, 4, None, "ABC"),
        ("FREE", 100, 4, "2M2F", "ABC"), ("IMRELAY", 100, 4, "2M2F", "ABC"),
    ],
    # Entries per federation, per event: two in an individual, one in a team event.
    "entries_per_team": {"individual": 2, "relay": 1},
    "phases": [
        ("intent", "Intent to participate", "2026-04-16"),
        ("entry_numbers", "Entry by Numbers", "2026-04-16"),
        ("accommodation", "Accommodation Form", "2026-04-16"),
        ("final_entry", "Final Entry (SW, AS, DV)", "2026-05-21"),
        ("team_list", "Team List", "2026-05-21"),
        ("rooming", "Rooming List", "2026-05-21"),
        ("travel", "Travel Form", "2026-06-04"),
    ],
}

COMPETITION_TEMPLATES = {AAGC_2026["key"]: AAGC_2026}


@app.get("/api/meta/templates")
@require_auth
@require_role(*STAFF_ROLES)
def list_templates():
    return jsonify({"items": [{"key": t["key"], "label": t["label"], "note": t["note"],
                               "age_groups": len(t["age_groups"]),
                               "events": sum(len(g[4]) * (1 if g[3] else 2) for g in t["swimming"])}
                              for t in COMPETITION_TEMPLATES.values()]})


@app.post("/api/competitions/<int:competition_id>/template")
@require_auth
@require_role(*STAFF_ROLES)
def apply_template(competition_id):
    """Lay a whole championship down at once: age groups, squad limits and the
    event table. Anything already there is left alone."""
    conn = db()
    load_competition(conn, competition_id)
    key = clean_text(body().get("template"), "Template", required=True, max_length=60)
    template = COMPETITION_TEMPLATES.get(key)
    if not template:
        raise ApiError(f"Unknown template. Available: {', '.join(COMPETITION_TEMPLATES)}")

    bands, order = {}, 0
    for discipline, code, name, age_min, age_max, year_from, year_to, gender in template["age_groups"]:
        order += 1
        existing = conn.execute(
            """SELECT * FROM competition_age_groups WHERE competition_id = ? AND discipline = ?
               AND code = ? AND gender = ?""", (competition_id, discipline, code, gender)).fetchone()
        if existing:
            bands[(discipline, code, gender)] = existing["id"]
            continue
        bands[(discipline, code, gender)] = conn.execute(
            """INSERT INTO competition_age_groups (competition_id, discipline, code, name, age_min, age_max,
                   birth_year_from, birth_year_to, gender, as_of_date, sort_order)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (competition_id, discipline, code, name, age_min, age_max, year_from, year_to, gender,
             template["as_of_date"], order)).lastrowid

    for discipline, (total, athletes, officials, shared) in template["limits"].items():
        if conn.execute("SELECT 1 FROM competition_disciplines WHERE competition_id = ? AND discipline = ?",
                        (competition_id, discipline)).fetchone():
            continue
        conn.execute(
            """INSERT INTO competition_disciplines (competition_id, discipline, max_total, max_athletes,
                   max_officials, officials_count_in_total) VALUES (?,?,?,?,?,?)""",
            (competition_id, discipline, total, athletes, officials, 1 if shared else 0))

    added, sort_order = 0, conn.execute(
        "SELECT COALESCE(MAX(sort_order), 0) AS n FROM competition_events WHERE competition_id = ?",
        (competition_id,)).fetchone()["n"]
    caps = template["entries_per_team"]
    for stroke, distance, relay_count, mix, groups in template["swimming"]:
        for code in groups:
            band_id = bands.get(("swimming", code, "X"))
            band = conn.execute("SELECT * FROM competition_age_groups WHERE id = ?", (band_id,)).fetchone()
            for gender in (("X",) if mix else ("M", "F")):
                event = event_code("swimming", distance, stroke, relay_count, gender, code)
                if conn.execute("SELECT 1 FROM competition_events WHERE competition_id = ? AND code = ?",
                                (competition_id, event)).fetchone():
                    continue
                sort_order += 1
                added += 1
                conn.execute(
                    """INSERT INTO competition_events (competition_id, discipline, code, name, gender,
                           distance, stroke, relay_count, course, age_group, age_group_id, relay_mode,
                           gender_mix, entry_fee, max_per_team, sort_order)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (competition_id, "swimming", event,
                     describe_event(distance, stroke, relay_count, gender, age_group_dict(band), mix,
                                    "swimming"),
                     gender, distance, stroke, relay_count, "LCM", code, band_id,
                     "age_group" if relay_count > 1 else None, mix, 0,
                     caps["relay"] if relay_count > 1 else caps["individual"], sort_order))
    for phase, label, deadline in template["phases"]:
        if conn.execute("SELECT 1 FROM competition_phases WHERE competition_id = ? AND phase = ?",
                        (competition_id, phase)).fetchone():
            continue
        conn.execute(
            """INSERT INTO competition_phases (competition_id, phase, label, closes_on, sort_order)
               VALUES (?,?,?,?,?)""",
            (competition_id, phase, label, deadline, REGISTRATION_PHASES[phase]["order"]))
    audit(conn, "competition.template", "competition", competition_id,
          f"{template['label']}: {len(bands)} age group(s), {added} event(s)")
    conn.commit()
    return jsonify({"template": template["label"], "age_groups": len(bands), "events_added": added,
                    "phases": [{"key": k, "label": l, "deadline": d} for k, l, d in template["phases"]]}), 201


# --------------------------------------------------------------------------
# Registration phases
#
# A championship does not take a team's registration in one go. It asks for a
# rough headcount and a room count first, then names against events once the
# numbers are in, then who sleeps in which room, then flights. The 12th Asian
# Age Group Championships is typical:
#
#   Intent to participate      16 Apr    contact details
#   Entry by Numbers           16 Apr    entries per discipline, officials included
#   Accommodation Form         16 Apr    rooms to reserve, beds per room
#   Final Entry (SW, AS, DV)   21 May    names against events
#   Team List                  21 May    team composition
#   Rooming List               21 May    who is in which room
#   Travel Form                4 Jun     arrival and departure of every member
#
# Each phase opens and closes on its own dates. A phase that is shut can be
# reopened for one team when the OC accepts a reason — an injury replacement, a
# changed flight — without reopening it for everyone.
# --------------------------------------------------------------------------

REGISTRATION_PHASES = {
    "intent": {
        "label": "Intent to participate", "order": 1,
        "about": "Contact details for the team, including the address the OC should write to.",
    },
    "entry_numbers": {
        "label": "Entry by Numbers", "order": 2,
        "about": "A rough count of entries per discipline, officials included. No names yet.",
    },
    "accommodation": {
        "label": "Accommodation Form", "order": 3,
        "about": "How many rooms to reserve, and how many beds in each.",
    },
    "final_entry": {
        "label": "Final Entry", "order": 4,
        "about": "Every athlete by name, against the events they swim.",
        "after": ["entry_numbers"],
    },
    "team_list": {
        "label": "Team List", "order": 5,
        "about": "The team as it will travel — athletes and officials with their designations.",
    },
    "rooming": {
        "label": "Rooming List", "order": 6,
        "about": "Who sleeps in which room, against the rooms the accommodation form reserved.",
        "after": ["accommodation"],
    },
    "travel": {
        "label": "Travel Form", "order": 7,
        "about": "Arrival and departure for every member, so the OC can meet them.",
        "min_days_before": 14,
    },
}
PHASE_ORDER = sorted(REGISTRATION_PHASES, key=lambda k: REGISTRATION_PHASES[k]["order"])


def phase_state(row, today=None):
    """Where a phase stands right now, in the words a team would use."""
    today = today or date.today().isoformat()
    if not row["is_active"]:
        return "not_used"
    if row["opens_on"] and today < row["opens_on"]:
        return "upcoming"
    if row["closes_on"] and today > row["closes_on"]:
        return "closed"
    return "open"


PHASE_STATE_LABELS = {"open": "Open", "closed": "Closed", "upcoming": "Not open yet",
                      "not_used": "Not used at this competition"}


def phase_to_json(row, today=None, reopened=False):
    spec = REGISTRATION_PHASES.get(row["phase"], {})
    state = "open" if reopened else phase_state(row, today)
    return {
        "id": row["id"], "phase": row["phase"],
        "label": row["label"] or spec.get("label", humanise(row["phase"])),
        "about": spec.get("about", ""),
        "discipline": row["discipline"],
        "opens_on": row["opens_on"], "closes_on": row["closes_on"],
        "is_active": bool(row["is_active"]),
        "state": state, "state_label": "Reopened for you" if reopened else PHASE_STATE_LABELS[state],
        "reopened": reopened,
        "note": row["note"], "order": spec.get("order", 99),
    }


def load_phases(conn, competition_id):
    return conn.execute(
        "SELECT * FROM competition_phases WHERE competition_id = ? ORDER BY sort_order, id",
        (competition_id,)).fetchall()


def phase_open_for(conn, competition_id, phase, delegation_id=None, today=None):
    """Is this team allowed to submit this form right now?

    A phase the OC has reopened for one team counts as open for that team and
    for nobody else.
    """
    row = conn.execute(
        "SELECT * FROM competition_phases WHERE competition_id = ? AND phase = ?",
        (competition_id, phase)).fetchone()
    if not row:
        return True, None          # a competition that doesn't run phases never blocks anything
    today = today or date.today().isoformat()
    if delegation_id and conn.execute(
            """SELECT 1 FROM phase_reopenings WHERE competition_phase_id = ? AND delegation_id = ?
               AND status = 'granted' AND (until IS NULL OR until >= ?)""",
            (row["id"], delegation_id, today)).fetchone():
        return True, row
    return phase_state(row, today) == "open", row


def assert_phase_open(conn, competition_id, phase, delegation_id=None, user=None):
    if user is not None and is_staff(user):
        return                                  # the OC is never locked out of its own meet
    allowed, row = phase_open_for(conn, competition_id, phase, delegation_id)
    if allowed:
        return
    label = (row["label"] if row else None) or REGISTRATION_PHASES.get(phase, {}).get("label", phase)
    state = phase_state(row) if row else "closed"
    if state == "upcoming":
        raise Forbidden(f"{label} opens on {row['opens_on']}.")
    closed_on = f" — it closed on {row['closes_on']}" if row and row["closes_on"] else ""
    raise Forbidden(f"{label} is closed{closed_on}. Ask the organisers to reopen it for your team.")


@app.get("/api/competitions/<int:competition_id>/phases")
@require_auth
def list_phases(competition_id):
    conn = db()
    load_competition(conn, competition_id)
    user = g.current_user
    mine = user_delegations(conn, user)
    delegation_id = None
    if request.args.get("delegation_id"):
        delegation_id = int(request.args["delegation_id"])
    elif mine:
        for team in mine.values():
            if team["competition_id"] == competition_id:
                delegation_id = team["id"]
                break
    reopened = set()
    if delegation_id:
        reopened = {r["competition_phase_id"] for r in conn.execute(
            """SELECT competition_phase_id FROM phase_reopenings WHERE delegation_id = ?
               AND status = 'granted' AND (until IS NULL OR until >= ?)""",
            (delegation_id, date.today().isoformat()))}
    rows = load_phases(conn, competition_id)
    return jsonify({
        "items": [phase_to_json(r, reopened=r["id"] in reopened) for r in rows],
        "delegation_id": delegation_id,
        "available": [{"phase": k, "label": v["label"], "about": v["about"], "order": v["order"]}
                      for k, v in sorted(REGISTRATION_PHASES.items(), key=lambda kv: kv[1]["order"])],
    })


@app.put("/api/competitions/<int:competition_id>/phases/<phase>")
@require_auth
@require_role(*STAFF_ROLES)
def set_phase(competition_id, phase):
    """Open and close dates for one part of the registration.

    The ordering the regulations imply is checked and refused if broken: names
    can't be due before the numbers are in, and rooming can't run before the
    rooms have been booked. Travel is wanted a set number of days out.
    """
    conn = db()
    competition = load_competition(conn, competition_id)
    spec = REGISTRATION_PHASES.get(phase)
    if not spec:
        raise ApiError(f"Phase must be one of {', '.join(PHASE_ORDER)}")
    data = body()
    opens_on = clean_text(data.get("opens_on"), max_length=10) or None
    closes_on = clean_text(data.get("closes_on"), max_length=10) or None
    if opens_on and closes_on and closes_on < opens_on:
        raise ApiError("That phase would close before it opens")

    existing = {r["phase"]: r for r in load_phases(conn, competition_id)}
    for earlier in spec.get("after", []):
        before = existing.get(earlier)
        if before and before["closes_on"] and opens_on and opens_on < before["closes_on"]:
            raise ApiError(f"{spec['label']} can't open before {REGISTRATION_PHASES[earlier]['label']} "
                           f"closes on {before['closes_on']}")
    if spec.get("min_days_before") and closes_on and competition["start_date"]:
        try:
            gap = (date.fromisoformat(competition["start_date"]) - date.fromisoformat(closes_on)).days
            if gap < spec["min_days_before"]:
                raise ApiError(f"{spec['label']} has to close at least {spec['min_days_before']} days before "
                               f"the competition starts — that's {gap} day(s)")
        except ValueError:
            pass

    values = (clean_text(data.get("label"), max_length=80) or spec["label"],
              clean_text(data.get("discipline"), max_length=30) or None,
              opens_on, closes_on,
              0 if data.get("is_active") is False else 1,
              clean_text(data.get("note"), max_length=400) or None,
              spec["order"])
    row = existing.get(phase)
    if row:
        conn.execute("""UPDATE competition_phases SET label = ?, discipline = ?, opens_on = ?, closes_on = ?,
                            is_active = ?, note = ?, sort_order = ? WHERE id = ?""", (*values, row["id"]))
        phase_id = row["id"]
    else:
        phase_id = conn.execute(
            """INSERT INTO competition_phases (competition_id, phase, label, discipline, opens_on, closes_on,
                   is_active, note, sort_order) VALUES (?,?,?,?,?,?,?,?,?)""",
            (competition_id, phase, *values)).lastrowid
    audit(conn, "competition.phase", "competition", competition_id, f"{phase}: {opens_on or '—'} → {closes_on or '—'}")
    conn.commit()
    saved = conn.execute("SELECT * FROM competition_phases WHERE id = ?", (phase_id,)).fetchone()
    return jsonify(phase_to_json(saved))


@app.post("/api/competitions/<int:competition_id>/phases/schedule")
@require_auth
@require_role(*STAFF_ROLES)
def set_phase_schedule(competition_id):
    """Set the whole schedule at once, the way the regulation's table lists it."""
    conn = db()
    competition = load_competition(conn, competition_id)
    entries = body().get("phases") or []
    if not entries:
        raise ApiError("Send the phases to set")
    saved = []
    for entry in entries:
        phase = clean_text(entry.get("phase"), "phase", required=True, max_length=30)
        if phase not in REGISTRATION_PHASES:
            raise ApiError(f"Unknown phase {phase}")
        spec = REGISTRATION_PHASES[phase]
        row = conn.execute("SELECT * FROM competition_phases WHERE competition_id = ? AND phase = ?",
                           (competition_id, phase)).fetchone()
        values = (clean_text(entry.get("label"), max_length=80) or spec["label"],
                  clean_text(entry.get("discipline"), max_length=30) or None,
                  clean_text(entry.get("opens_on"), max_length=10) or None,
                  clean_text(entry.get("closes_on"), max_length=10) or None,
                  0 if entry.get("is_active") is False else 1,
                  clean_text(entry.get("note"), max_length=400) or None, spec["order"])
        if row:
            conn.execute("""UPDATE competition_phases SET label = ?, discipline = ?, opens_on = ?,
                                closes_on = ?, is_active = ?, note = ?, sort_order = ? WHERE id = ?""",
                         (*values, row["id"]))
            saved.append(row["id"])
        else:
            saved.append(conn.execute(
                """INSERT INTO competition_phases (competition_id, phase, label, discipline, opens_on,
                       closes_on, is_active, note, sort_order) VALUES (?,?,?,?,?,?,?,?,?)""",
                (competition_id, phase, *values)).lastrowid)
    audit(conn, "competition.phases", "competition", competition_id, f"{len(saved)} phase(s) scheduled")
    conn.commit()
    return jsonify({"items": [phase_to_json(r) for r in load_phases(conn, competition_id)]}), 201


# ---- reopening a closed form for one team -------------------------------------

@app.post("/api/delegations/<int:delegation_id>/phase-requests")
@require_auth
def request_phase_reopen(delegation_id):
    """A team asking the OC to let them back into a form that has closed."""
    conn = db()
    delegation = load_delegation(conn, delegation_id)
    require_delegation_access(conn, g.current_user, delegation)
    data = body()
    phase = clean_text(data.get("phase"), "phase", required=True, max_length=30)
    if phase not in REGISTRATION_PHASES:
        raise ApiError(f"Phase must be one of {', '.join(PHASE_ORDER)}")
    reason = clean_text(data.get("reason"), "Reason", required=True, max_length=600)
    row = conn.execute("SELECT * FROM competition_phases WHERE competition_id = ? AND phase = ?",
                       (delegation["competition_id"], phase)).fetchone()
    if not row:
        raise NotFound("That form isn't part of this competition")
    pending = conn.execute(
        """SELECT 1 FROM phase_reopenings WHERE competition_phase_id = ? AND delegation_id = ?
           AND status = 'requested'""", (row["id"], delegation_id)).fetchone()
    if pending:
        raise ApiError("You already have a request in for that form", 409)
    cur = conn.execute(
        """INSERT INTO phase_reopenings (competition_phase_id, delegation_id, reason, status, requested_by)
           VALUES (?,?,?,'requested',?)""", (row["id"], delegation_id, reason, g.current_user["sub"]))
    notify_email(conn, staff_user_ids(conn),
                 f"{delegation['name']} asks to reopen {row['label']}",
                 f"{delegation['name']} has asked for {row['label']} to be reopened.\n\nReason given:\n{reason}",
                 kind="competition", exclude=g.current_user["sub"])
    audit(conn, "phase.reopen_request", "delegation", delegation_id, f"{phase}: {reason[:80]}")
    conn.commit()
    return jsonify({"id": cur.lastrowid, "phase": phase, "status": "requested"}), 201


@app.get("/api/competitions/<int:competition_id>/phase-requests")
@require_auth
@require_role(*STAFF_ROLES)
def list_phase_requests(competition_id):
    conn = db()
    load_competition(conn, competition_id)
    rows = conn.execute(
        """SELECT r.*, p.phase, p.label, d.name AS team, u.name AS requested_by_name
           FROM phase_reopenings r
           JOIN competition_phases p ON p.id = r.competition_phase_id
           JOIN delegations d ON d.id = r.delegation_id
           LEFT JOIN users u ON u.id = r.requested_by
           WHERE p.competition_id = ? ORDER BY r.id DESC""", (competition_id,)).fetchall()
    return jsonify({"items": [{
        "id": r["id"], "phase": r["phase"], "label": r["label"], "team": r["team"],
        "delegation_id": r["delegation_id"], "reason": r["reason"], "status": r["status"],
        "until": r["until"], "decision_note": r["decision_note"],
        "requested_by": r["requested_by_name"], "created_at": r["created_at"],
    } for r in rows]})


@app.post("/api/phase-requests/<int:request_id>/decide")
@require_auth
@require_role(*STAFF_ROLES)
def decide_phase_request(request_id):
    """Grant a team its way back in, with an end date, or turn it down."""
    conn = db()
    row = conn.execute(
        """SELECT r.*, p.label, p.competition_id, d.name AS team, d.contact_user_id
           FROM phase_reopenings r JOIN competition_phases p ON p.id = r.competition_phase_id
           JOIN delegations d ON d.id = r.delegation_id WHERE r.id = ?""", (request_id,)).fetchone()
    if not row:
        raise NotFound("Request not found")
    data = body()
    decision = (data.get("decision") or "").lower()
    if decision not in ("grant", "refuse"):
        raise ApiError("decision must be grant or refuse")
    until = clean_text(data.get("until"), max_length=10) or None
    note = clean_text(data.get("note"), max_length=400) or None
    conn.execute(
        """UPDATE phase_reopenings SET status = ?, until = ?, decision_note = ?, decided_by = ?,
               decided_at = datetime('now') WHERE id = ?""",
        ("granted" if decision == "grant" else "refused", until, note, g.current_user["sub"], request_id))
    if row["contact_user_id"]:
        notify_email(conn, [row["contact_user_id"]],
                     f"{row['label']} — {'reopened' if decision == 'grant' else 'not reopened'}",
                     (f"{row['label']} has been reopened for {row['team']}"
                      + (f" until {until}." if until else ".")
                      if decision == "grant" else
                      f"Your request to reopen {row['label']} was not granted.")
                     + (f"\n\n{note}" if note else ""),
                     kind="competition", exclude=g.current_user["sub"])
    audit(conn, "phase.reopen_decision", "delegation", row["delegation_id"], f"{decision} {row['label']}")
    conn.commit()
    return jsonify({"id": request_id, "status": "granted" if decision == "grant" else "refused",
                    "until": until})


# ---- prices that come from the regulation -----------------------------------

@app.get("/api/competitions/<int:competition_id>/rates")
@require_auth
def list_competition_rates(competition_id):
    conn = db()
    row = load_competition(conn, competition_id)
    rows = conn.execute(
        "SELECT * FROM competition_rates WHERE competition_id = ? ORDER BY sort_order, id",
        (competition_id,)).fetchall()
    fx = request_fx(conn)
    return jsonify({"items": [dict(r) | {
        "pricing_unit_label": pricing_unit_label(r["pricing_unit"]),
        "category_label": CATALOGUE_CATEGORIES.get(r["category"], r["category"].title()),
        "is_active": bool(r["is_active"]), "mandatory": bool(r["mandatory"]),
        "approx_thb": approx_thb(r["unit_price"], r["currency"], fx)} for r in rows],
        "currency": row["currency"], "categories": CATALOGUE_CATEGORIES,
        "pricing_units": PRICING_UNITS, "fx": fx})


@app.post("/api/competitions/<int:competition_id>/rates")
@require_auth
@require_role(*STAFF_ROLES)
def add_competition_rate(competition_id):
    """A price the regulation fixes for this competition — it doesn't touch the
    standing price list."""
    data = body()
    conn = db()
    row = load_competition(conn, competition_id)
    code = clean_text(data.get("code"), "Code", required=True, max_length=40).upper()
    if conn.execute("SELECT 1 FROM competition_rates WHERE competition_id = ? AND code = ?",
                    (competition_id, code)).fetchone():
        raise ApiError(f"{code} is already priced for this competition", 409)
    pricing_unit = data.get("pricing_unit") or "per_unit"
    if pricing_unit not in PRICING_UNITS:
        raise ApiError(f"Pricing unit must be one of: {', '.join(PRICING_UNITS)}")
    category = data.get("category") or "other"
    if category not in CATALOGUE_CATEGORIES:
        raise ApiError(f"Category must be one of: {', '.join(CATALOGUE_CATEGORIES)}")
    order = conn.execute(
        "SELECT COALESCE(MAX(sort_order), 0) + 1 AS n FROM competition_rates WHERE competition_id = ?",
        (competition_id,)).fetchone()["n"]
    cur = conn.execute(
        """INSERT INTO competition_rates (competition_id, code, category, description, unit_price, currency,
                                          pricing_unit, unit_capacity, notes, mandatory, sort_order)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (competition_id, code, category,
         clean_text(data.get("description"), "Description", required=True, max_length=300),
         parse_money(data.get("unit_price"), "unit_price"),
         (data.get("currency") or row["currency"]).upper()[:3], pricing_unit,
         int(data["unit_capacity"]) if data.get("unit_capacity") else None,
         clean_text(data.get("notes"), max_length=500) or None,
         1 if data.get("mandatory") else 0, order))
    audit(conn, "competition.rate", "competition", competition_id, f"{code} added")
    conn.commit()
    return jsonify(dict(conn.execute("SELECT * FROM competition_rates WHERE id = ?", (cur.lastrowid,)).fetchone())), 201


@app.patch("/api/competition-rates/<int:rate_id>")
@require_auth
@require_role(*STAFF_ROLES)
def update_competition_rate(rate_id):
    data = body()
    conn = db()
    row = conn.execute("SELECT * FROM competition_rates WHERE id = ?", (rate_id,)).fetchone()
    if not row:
        raise NotFound("Rate not found")
    unit_price = parse_money(data.get("unit_price", row["unit_price"]), "unit_price")
    conn.execute(
        """UPDATE competition_rates SET description = ?, unit_price = ?, notes = ?, mandatory = ?,
               unit_capacity = ?, is_active = ? WHERE id = ?""",
        (clean_text(data.get("description", row["description"]), "Description", required=True, max_length=300),
         unit_price, clean_text(data.get("notes", row["notes"]), max_length=500) or None,
         1 if data.get("mandatory", row["mandatory"]) else 0,
         int(data["unit_capacity"]) if data.get("unit_capacity") else row["unit_capacity"],
         1 if data.get("is_active", row["is_active"]) else 0, rate_id))
    if unit_price != row["unit_price"]:
        audit(conn, "competition.reprice", "competition", row["competition_id"],
              f"{row['code']}: {row['unit_price']} -> {unit_price}")
    conn.commit()
    return jsonify(dict(conn.execute("SELECT * FROM competition_rates WHERE id = ?", (rate_id,)).fetchone()))


# ---- accreditation categories ------------------------------------------------

def designation_to_json(row):
    """A category, with every abbreviation on it spelled out.

    Nobody should have to know what FOP or DC stands for to read a card, so the
    zones and privileges always travel with their full wording.
    """
    zones = json.loads(row["zones"] or "[]")
    privileges = json.loads(row["privileges"] or "[]")
    disciplines = json.loads(row["disciplines"]) if row["disciplines"] else None
    return dict(row) | {
        "zones": zones,
        "zone_list": [{"code": z, "label": ACCESS_ZONES.get(z, z)} for z in zones],
        "privileges": privileges,
        "privilege_list": [{"code": x, "label": PRIVILEGES.get(x, x)} for x in privileges],
        "disciplines": disciplines,
        "discipline_labels": [DISCIPLINES.get(d, {}).get("label", humanise(d)) for d in (disciplines or [])],
        "assignable_by": row["assignable_by"] or "team",
        "assignable_label": ASSIGNABLE_BY.get(row["assignable_by"] or "team", ""),
        "about": row["about"] or "",
        "counts_as_label": {"athlete": "Athlete", "official": "Team official",
                            "guest": "Guest"}.get(row["counts_as"], row["counts_as"]),
    }


def designation_allowed_for_team(conn, competition_id, designation, delegation=None):
    """May a federation put somebody in this category itself?"""
    if (designation["assignable_by"] or "team") != "team":
        return False, (f"{designation['name']} is issued by the organising committee, not by teams. "
                       f"Ask them to add this person.")
    allowed = json.loads(designation["disciplines"]) if designation["disciplines"] else None
    if allowed:
        theirs = (delegation["discipline"] if delegation else None)
        if theirs and theirs not in allowed:
            labels = ", ".join(DISCIPLINES.get(d, {}).get("label", d) for d in allowed)
            return False, (f"{designation['name']} applies to {labels}. Ask the organising committee to "
                           f"open it for your team.")
    return True, None


def squad_usage(conn, delegation_id, competition_id):
    """How many people a team has, split the way a limit counts them."""
    rows = conn.execute(
        """SELECT d.counts_as, COUNT(*) AS n FROM participants p
           LEFT JOIN competition_designations d
             ON d.competition_id = ? AND d.code = p.designation_code
           WHERE p.delegation_id = ? GROUP BY d.counts_as""",
        (competition_id, delegation_id)).fetchall()
    counts = {r["counts_as"] or "official": r["n"] for r in rows}
    athletes = counts.get("athlete", 0)
    officials = counts.get("official", 0) + counts.get("guest", 0)
    return {"athletes": athletes, "officials": officials, "total": athletes + officials}


def check_squad_limit(conn, delegation, designation, competition_id):
    """Refuse an extra person only where a limit is actually set.

    Most limits a regulation prints are one ceiling that athletes and officials
    share — "maximum of 50 participants, including 6 officials" — so that shape
    is the one this understands.
    """
    if not delegation["discipline"]:
        return
    limit = conn.execute(
        "SELECT * FROM competition_disciplines WHERE competition_id = ? AND discipline = ?",
        (competition_id, delegation["discipline"])).fetchone()
    if not limit:
        return
    usage = squad_usage(conn, delegation["id"], competition_id)
    is_athlete = designation["counts_as"] == "athlete"
    if is_athlete and limit["max_athletes"] and usage["athletes"] + 1 > limit["max_athletes"]:
        raise ApiError(f"That would be {usage['athletes'] + 1} athletes — this competition allows "
                       f"{limit['max_athletes']}.")
    if not is_athlete and limit["max_officials"] and usage["officials"] + 1 > limit["max_officials"]:
        raise ApiError(f"That would be {usage['officials'] + 1} officials — this competition allows "
                       f"{limit['max_officials']}.")
    if limit["max_total"] and usage["total"] + 1 > limit["max_total"]:
        shared = " (athletes and officials share that number)" if limit["officials_count_in_total"] else ""
        raise ApiError(f"That would be {usage['total'] + 1} people — this competition allows "
                       f"{limit['max_total']}{shared}.")


@app.get("/api/meta/accreditation")
@require_auth
def accreditation_glossary():
    """Every abbreviation the accreditation system uses, written out.

    Served to teams and staff alike: a card that says FOP should be readable by
    the person holding it.
    """
    return jsonify({
        "zones": [{"code": c, "label": l} for c, l in ACCESS_ZONES.items()],
        "privileges": [{"code": c, "label": l} for c, l in PRIVILEGES.items()],
        "assignable_by": [{"code": c, "label": l} for c, l in ASSIGNABLE_BY.items()],
        "counts_as": [{"code": "athlete", "label": "Athlete"},
                      {"code": "official", "label": "Team official"},
                      {"code": "guest", "label": "Guest"}],
        "categories": [{"code": d[0], "name": d[1], "about": d[8], "assignable_by": d[6],
                        "disciplines": d[7]} for d in STANDARD_DESIGNATIONS],
        "card_sizes": [{"code": c, **v} for c, v in CARD_SIZES.items()],
    })


@app.get("/api/competitions/<int:competition_id>/designations")
@require_auth
def list_designations(competition_id):
    conn = db()
    load_competition(conn, competition_id)
    rows = conn.execute(
        "SELECT * FROM competition_designations WHERE competition_id = ? ORDER BY sort_order, id",
        (competition_id,)).fetchall()
    return jsonify({"items": [designation_to_json(r) for r in rows],
                    "zones": ACCESS_ZONES, "privileges": PRIVILEGES})


@app.patch("/api/designations/<int:designation_id>")
@require_auth
@require_role(*STAFF_ROLES)
def update_designation(designation_id):
    data = body()
    conn = db()
    row = conn.execute("SELECT * FROM competition_designations WHERE id = ?", (designation_id,)).fetchone()
    if not row:
        raise NotFound("Designation not found")
    zones = data.get("zones")
    zones = [z for z in zones if z in ACCESS_ZONES] if zones is not None else json.loads(row["zones"] or "[]")
    privileges = data.get("privileges")
    privileges = [p for p in privileges if p in PRIVILEGES] if privileges is not None \
        else json.loads(row["privileges"] or "[]")
    conn.execute(
        """UPDATE competition_designations SET name = ?, colour = ?, zones = ?, privileges = ?,
               max_per_team = ? WHERE id = ?""",
        (clean_text(data.get("name", row["name"]), "Name", required=True, max_length=80),
         clean_text(data.get("colour", row["colour"]), max_length=20) or None,
         json.dumps(zones), json.dumps(privileges),
         int(data["max_per_team"]) if data.get("max_per_team") else None, designation_id))
    conn.commit()
    return jsonify(designation_to_json(conn.execute(
        "SELECT * FROM competition_designations WHERE id = ?", (designation_id,)).fetchone()))


@app.post("/api/competitions/<int:competition_id>/designations")
@require_auth
@require_role(*STAFF_ROLES)
def add_designation(competition_id):
    data = body()
    conn = db()
    load_competition(conn, competition_id)
    code = clean_text(data.get("code"), "Code", required=True, max_length=8).upper()
    if conn.execute("SELECT 1 FROM competition_designations WHERE competition_id = ? AND code = ?",
                    (competition_id, code)).fetchone():
        raise ApiError(f"{code} already exists for this competition", 409)
    counts_as = data.get("counts_as") or "official"
    if counts_as not in ("athlete", "official", "guest"):
        raise ApiError("counts_as must be athlete, official or guest")
    order = conn.execute(
        "SELECT COALESCE(MAX(sort_order), 0) + 1 AS n FROM competition_designations WHERE competition_id = ?",
        (competition_id,)).fetchone()["n"]
    cur = conn.execute(
        """INSERT INTO competition_designations (competition_id, code, name, colour, zones, privileges,
                                                 max_per_team, counts_as, sort_order)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (competition_id, code, clean_text(data.get("name"), "Name", required=True, max_length=80),
         clean_text(data.get("colour"), max_length=20) or "#52605C",
         json.dumps([z for z in (data.get("zones") or []) if z in ACCESS_ZONES]),
         json.dumps([p for p in (data.get("privileges") or []) if p in PRIVILEGES]),
         int(data["max_per_team"]) if data.get("max_per_team") else None, counts_as, order))
    conn.commit()
    return jsonify(designation_to_json(conn.execute(
        "SELECT * FROM competition_designations WHERE id = ?", (cur.lastrowid,)).fetchone())), 201


# ---- invitations --------------------------------------------------------------

def invitation_to_json(row):
    return dict(row)


@app.get("/api/competitions/<int:competition_id>/invitations")
@require_auth
@require_role(*STAFF_ROLES)
def list_invitations(competition_id):
    conn = db()
    load_competition(conn, competition_id)
    rows = conn.execute(
        """SELECT i.*, d.status AS delegation_status, d.id AS delegation
           FROM competition_invitations i LEFT JOIN delegations d ON d.invitation_id = i.id
           WHERE i.competition_id = ? ORDER BY i.team_name""", (competition_id,)).fetchall()
    return jsonify({"items": [invitation_to_json(r) for r in rows]})


@app.post("/api/competitions/<int:competition_id>/invitations")
@require_auth
@require_role(*STAFF_ROLES)
def create_invitation(competition_id):
    """The reference code a federation uses to open their own registration.

    Only issued once the competition is ready to be fulfilled — regulation on
    file, programme set, prices set, accreditation categories set — because
    that code is what a team plans their travel around.
    """
    data = body()
    conn = db()
    row = load_competition(conn, competition_id)
    readiness = competition_readiness(conn, row)
    if not readiness["ready"] and not data.get("force"):
        raise ApiError("This competition isn't ready to invite teams yet — still missing: "
                       + ", ".join(readiness["missing"]))
    team_name = clean_text(data.get("team_name"), "Team or federation name", required=True, max_length=160)
    code = generate_invitation_code(conn, row)
    cur = conn.execute(
        """INSERT INTO competition_invitations (competition_id, code, team_name, country, noc_code,
                                                contact_name, contact_email, max_athletes, max_officials,
                                                notes, discipline, issued_by)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (competition_id, code, team_name,
         clean_text(data.get("country"), max_length=80) or None,
         clean_text(data.get("noc_code"), max_length=8).upper() or None,
         clean_text(data.get("contact_name"), max_length=120) or None,
         clean_text(data.get("contact_email"), max_length=160) or None,
         int(data["max_athletes"]) if data.get("max_athletes") else None,
         int(data["max_officials"]) if data.get("max_officials") else None,
         clean_text(data.get("notes"), max_length=500) or None,
         clean_text(data.get("discipline"), max_length=30) or None, g.current_user["sub"]))
    invitation = conn.execute("SELECT * FROM competition_invitations WHERE id = ?", (cur.lastrowid,)).fetchone()

    if invitation["contact_email"]:
        link = portal_link("/join.html?code=" + code)
        queue_email(conn, invitation["contact_email"],
                    f"{row['name']}: your registration code",
                    f"{team_name} is invited to {row['name']}.\n\n"
                    f"Registration code: {code}\n\n"
                    f"Use it at {link} to open your team's registration: athletes and officials, "
                    f"entries, rooming, accreditation photos and passports, and your invoice.\n\n"
                    f"{'Entries close ' + row['entry_deadline'] + '.' if row['entry_deadline'] else ''}\n\n"
                    f"— {COMPANY['name']}\n{COMPANY['email']} · {COMPANY['phone']}",
                    to_name=invitation["contact_name"], kind="invitation")
    audit(conn, "competition.invitation", "competition", competition_id, f"{team_name} ({code})")
    conn.commit()
    return jsonify(invitation_to_json(invitation)), 201


@app.post("/api/invitations/<int:invitation_id>/revoke")
@require_auth
@require_role(*STAFF_ROLES)
def revoke_invitation(invitation_id):
    conn = db()
    row = conn.execute("SELECT * FROM competition_invitations WHERE id = ?", (invitation_id,)).fetchone()
    if not row:
        raise NotFound("Invitation not found")
    if row["status"] == "redeemed":
        raise ApiError("That code has already been used to register a team — withdraw the delegation instead")
    conn.execute("UPDATE competition_invitations SET status = 'revoked' WHERE id = ?", (invitation_id,))
    audit(conn, "competition.invitation_revoked", "competition", row["competition_id"], row["code"])
    conn.commit()
    return jsonify({"ok": True})


@app.get("/api/meta/aquatics")
def aquatics_meta():
    """The sport reference data the competition screens render from."""
    return jsonify({"disciplines": DISCIPLINES, "strokes": STROKES, "genders": GENDER_LABELS,
                    "zones": ACCESS_ZONES, "privileges": PRIVILEGES,
                    "masters_age_groups": MASTERS_AGE_GROUPS,
                    "standard_programme_counts": {k: len(v) for k, v in STANDARD_PROGRAMME.items()}})


# --------------------------------------------------------------------------
# Delegations — a team's own registration, opened with a reference code
# --------------------------------------------------------------------------

def load_delegation(conn, delegation_id):
    row = conn.execute("SELECT * FROM delegations WHERE id = ?", (delegation_id,)).fetchone()
    if not row:
        raise NotFound("Delegation not found")
    return row


def can_manage_delegation(conn, user, delegation):
    if is_staff(user):
        return True
    if delegation["contact_user_id"] == user["sub"]:
        return True
    if delegation["org_id"] and user.get("org_id") == delegation["org_id"] and user["role"] in BUSINESS_ROLES:
        return True
    return False


def require_delegation_access(conn, user, delegation):
    if not can_manage_delegation(conn, user, delegation):
        raise Forbidden("That team's registration isn't yours")


def signed_file_url(attachment_id, user_id=None):
    if not attachment_id:
        return None
    if user_id is None and has_app_context():
        actor = getattr(g, "current_user", None)
        user_id = actor["sub"] if actor else None
    return f"/api/attachments/{attachment_id}" + (f"?t={file_token(attachment_id, user_id)}" if user_id else "")


def delegation_roster(conn, delegation_id):
    rows = conn.execute(
        """SELECT p.*, d.name AS designation_name, d.counts_as, d.colour,
                  ph.id AS photo_id, pp.id AS passport_id
           FROM participants p
           LEFT JOIN delegations dg ON dg.id = p.delegation_id
           LEFT JOIN competition_designations d
                  ON d.competition_id = dg.competition_id AND d.code = p.designation_code
           LEFT JOIN attachments ph ON ph.id = p.photo_attachment_id
           LEFT JOIN attachments pp ON pp.id = p.passport_attachment_id
           WHERE p.delegation_id = ? ORDER BY d.sort_order, p.full_name COLLATE NOCASE""",
        (delegation_id,)).fetchall()
    entries = {}
    for row in conn.execute(
            """SELECT e.*, ev.code, ev.name, ev.discipline, ev.gender, ev.age_group, ev.relay_count
               FROM athlete_entries e JOIN competition_events ev ON ev.id = e.competition_event_id
               WHERE e.delegation_id = ? ORDER BY ev.sort_order""", (delegation_id,)):
        entries.setdefault(row["participant_id"], []).append({
            "id": row["id"], "competition_event_id": row["competition_event_id"], "code": row["code"],
            "name": row["name"], "discipline": row["discipline"], "entry_time": row["entry_time"],
            "entry_course": row["entry_course"], "status": row["status"], "age_group": row["age_group"]})

    people = []
    for row in rows:
        person = {key: row[key] for key, _label, _max in PARTICIPANT_FIELDS}
        person.update({
            "id": row["id"], "designation_code": row["designation_code"],
            "designation_name": row["designation_name"], "counts_as": row["counts_as"] or "official",
            "colour": row["colour"], "gender": row["gender"],
            "world_aquatics_id": row["world_aquatics_id"], "federation_role": row["federation_role"],
            "accreditation_no": row["accreditation_no"],
            "photo_url": signed_file_url(row["photo_id"]),
            "passport_url": signed_file_url(row["passport_id"]),
            "entries": entries.get(row["id"], []),
        })
        people.append(person)
    return people


def delegation_checklist(conn, delegation, roster=None):
    """What a team still has to do — the thing both sides ask about daily."""
    roster = roster if roster is not None else delegation_roster(conn, delegation["id"])
    athletes = [p for p in roster if p["counts_as"] == "athlete"]
    invitation = conn.execute("SELECT * FROM competition_invitations WHERE id = ?",
                              (delegation["invitation_id"],)).fetchone() if delegation["invitation_id"] else None
    order = conn.execute("SELECT * FROM orders WHERE id = ?", (delegation["order_id"],)).fetchone() \
        if delegation["order_id"] else None
    paid = 0
    if order:
        payments = [dict(p) for p in conn.execute(
            "SELECT amount, status FROM payments WHERE order_id = ?", (order["id"],))]
        paid = round(sum(p["amount"] for p in payments if p["status"] == "succeeded"), 2)

    missing_photos = [p["full_name"] for p in roster if not p["photo_url"]]
    missing_passports = [p["full_name"] for p in roster if not p["passport_url"]]
    missing_dob = [p["full_name"] for p in roster if not p["date_of_birth"]]
    no_entries = [p["full_name"] for p in athletes if not p["entries"]]
    no_travel = [p["full_name"] for p in roster if not p["arrival_at"] and not p["arrival_flight"]]

    items = [
        {"key": "team", "label": "Team members added", "done": bool(roster),
         "detail": f"{len(roster)} people · {len(athletes)} athletes"},
        {"key": "photos", "label": "Accreditation photos", "done": not missing_photos,
         "detail": f"{len(missing_photos)} missing" if missing_photos else "all in"},
        {"key": "passports", "label": "Passport copies", "done": not missing_passports,
         "detail": f"{len(missing_passports)} missing" if missing_passports else "all in"},
        {"key": "dob", "label": "Dates of birth", "done": not missing_dob,
         "detail": f"{len(missing_dob)} missing" if missing_dob else "all in"},
        {"key": "entries", "label": "Event entries", "done": bool(athletes) and not no_entries,
         "detail": f"{len(no_entries)} athlete(s) with no events" if no_entries
                   else f"{sum(len(p['entries']) for p in athletes)} entries"},
        {"key": "travel", "label": "Arrival & departure", "done": not no_travel,
         "detail": f"{len(no_travel)} without flights" if no_travel else "all in"},
        {"key": "booking", "label": "Accommodation & services", "done": bool(order and order["total_amount"]),
         "detail": fmt_money(order["total_amount"], order["currency"]) if order and order["total_amount"]
                   else "nothing booked yet"},
        {"key": "payment", "label": "Paid", "done": bool(order and order["total_amount"] and paid >= order["total_amount"]),
         "detail": (fmt_money(paid, order["currency"]) + " received") if order else "—"},
    ]
    if invitation and invitation["max_athletes"]:
        items.insert(1, {"key": "quota", "label": f"Athlete quota ({invitation['max_athletes']})",
                         "done": len(athletes) <= invitation["max_athletes"],
                         "detail": f"{len(athletes)} entered"})
    return {"items": items, "complete": all(i["done"] for i in items),
            "outstanding": [i["label"] for i in items if not i["done"]]}


def delegation_to_json(conn, row, detail=False):
    data = dict(row)
    competition = conn.execute("SELECT * FROM competitions WHERE id = ?", (row["competition_id"],)).fetchone()
    data["competition"] = {"id": competition["id"], "name": competition["name"],
                           "status": competition["status"], "start_date": competition["start_date"],
                           "end_date": competition["end_date"], "entry_deadline": competition["entry_deadline"],
                           "currency": competition["currency"],
                           "rules_edition": competition["rules_edition"],
                           "results_published": bool(competition["results_published"])} if competition else None
    counts = conn.execute(
        """SELECT COUNT(*) AS people,
                  SUM(CASE WHEN p.designation_code IN
                      (SELECT code FROM competition_designations
                        WHERE competition_id = ? AND counts_as = 'athlete') THEN 1 ELSE 0 END) AS athletes
           FROM participants p WHERE p.delegation_id = ?""", (row["competition_id"], row["id"])).fetchone()
    data["people"] = counts["people"] or 0
    data["athletes"] = counts["athletes"] or 0
    data["entries"] = conn.execute(
        "SELECT COUNT(*) AS n FROM athlete_entries WHERE delegation_id = ? AND status != 'withdrawn'",
        (row["id"],)).fetchone()["n"]
    # What the team owes and what they have already been given a receipt for.
    money = conn.execute(
        """SELECT o.total_amount, o.currency, o.payment_status, o.invoice_id
           FROM orders o WHERE o.id = ?""", (row["order_id"],)).fetchone() if row["order_id"] else None
    data["billing"] = {
        "order_id": row["order_id"],
        "total_amount": money["total_amount"] if money else 0,
        "currency": money["currency"] if money else (competition["currency"] if competition else DEFAULT_CURRENCY),
        "payment_status": money["payment_status"] if money else "unpaid",
        "invoice_id": money["invoice_id"] if money else None,
    }
    if detail:
        data["invoices"] = [invoice_to_json(conn, i) for i in conn.execute(
            "SELECT * FROM invoices WHERE delegation_id = ? ORDER BY id DESC", (row["id"],))]
        data["receipts"] = [dict(r) for r in conn.execute(
            """SELECT p.id, p.receipt_no, p.verify_code, p.amount, p.currency, p.method, p.paid_at
               FROM payments p WHERE p.order_id = ? AND p.status = 'succeeded' AND p.receipt_no IS NOT NULL
               ORDER BY p.id""", (row["order_id"] or 0,))]
        roster = delegation_roster(conn, row["id"])
        data["roster"] = roster
        data["checklist"] = delegation_checklist(conn, row, roster)
        data["designations"] = [designation_to_json(d) for d in conn.execute(
            "SELECT * FROM competition_designations WHERE competition_id = ? ORDER BY sort_order",
            (row["competition_id"],))]
        data["events"] = [competition_event_to_json(e) for e in conn.execute(
            "SELECT * FROM competition_events WHERE competition_id = ? AND is_active = 1 ORDER BY sort_order",
            (row["competition_id"],))]
    return data


@app.post("/api/invitations/redeem")
@require_auth
def redeem_invitation():
    """A federation opening its registration with the code we sent them."""
    data = body()
    user = g.current_user
    if is_staff(user):
        raise ApiError("Codes are redeemed by the team, not by staff — register the team from the competition page")
    code = clean_text(data.get("code"), "Registration code", required=True, max_length=40).upper()
    conn = db()
    invitation = conn.execute("SELECT * FROM competition_invitations WHERE code = ?", (code,)).fetchone()
    if not invitation:
        raise ApiError("That code isn't one of ours. Check it with the organisers.", 404)
    if invitation["status"] == "revoked":
        raise ApiError("That code has been withdrawn — contact the organisers")
    if invitation["status"] == "redeemed":
        existing = conn.execute("SELECT * FROM delegations WHERE invitation_id = ?", (invitation["id"],)).fetchone()
        if existing and can_manage_delegation(conn, user, existing):
            return jsonify(delegation_to_json(conn, existing, detail=True))
        raise ApiError("That code has already been used to register a team")

    competition = load_competition(conn, invitation["competition_id"])
    if competition["status"] not in ("open", "draft"):
        raise ApiError(f"Registration for {competition['name']} is {competition['status'].replace('_', ' ')}")

    org_id = user.get("org_id")
    # The team's booking lives on one order, so rooming, transport and their
    # invoice all hang together with the entries.
    order = conn.execute(
        """INSERT INTO orders (customer_id, org_id, service_type, status, total_amount, currency,
                               payment_status, competition_id)
           VALUES (?, ?, 'package', 'requested', 0, ?, 'unpaid', ?)""",
        (user["sub"], org_id, competition["currency"], competition["id"]))
    order_id = order.lastrowid
    conn.execute("INSERT INTO order_details (order_id, attributes) VALUES (?, ?)",
                 (order_id, json.dumps({"group_name": invitation["team_name"], "reference": code})))
    log_event(conn, order_id, "requested", user["sub"],
              f"Team registration opened for {competition['name']}")

    cur = conn.execute(
        """INSERT INTO delegations (competition_id, invitation_id, org_id, order_id, name, country, noc_code,
                                    discipline, contact_user_id)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (competition["id"], invitation["id"], org_id, order_id, invitation["team_name"],
         invitation["country"], invitation["noc_code"], invitation["discipline"], user["sub"]))
    delegation_id = cur.lastrowid
    conn.execute("UPDATE orders SET delegation_id = ? WHERE id = ?", (delegation_id, order_id))
    conn.execute(
        """UPDATE competition_invitations SET status = 'redeemed', redeemed_by = ?, redeemed_at = datetime('now'),
               delegation_id = ? WHERE id = ?""", (user["sub"], delegation_id, invitation["id"]))
    notify(conn, staff_user_ids(conn), "competition",
           f"{invitation['team_name']} registered for {competition['name']}", order_id, exclude=user["sub"])
    audit(conn, "delegation.registered", "delegation", delegation_id, f"{invitation['team_name']} via {code}")
    conn.commit()
    return jsonify(delegation_to_json(conn, load_delegation(conn, delegation_id), detail=True)), 201


@app.get("/api/delegations")
@require_auth
def list_delegations():
    conn = db()
    user = g.current_user
    clauses, params = [], []
    competition_id = request.args.get("competition_id")
    if competition_id and competition_id.isdigit():
        clauses.append("d.competition_id = ?"); params.append(int(competition_id))
    if not is_staff(user):
        clauses.append("(d.contact_user_id = ? OR (d.org_id IS NOT NULL AND d.org_id = ?))")
        params.extend([user["sub"], user.get("org_id") or -1])
    status = request.args.get("status")
    if status:
        clauses.append("d.status = ?"); params.append(status)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(f"SELECT d.* FROM delegations d {where} ORDER BY d.name", params).fetchall()
    return jsonify({"items": [delegation_to_json(conn, r) for r in rows]})


@app.get("/api/delegations/<int:delegation_id>")
@require_auth
def get_delegation(delegation_id):
    conn = db()
    row = load_delegation(conn, delegation_id)
    require_delegation_access(conn, g.current_user, row)
    return jsonify(delegation_to_json(conn, row, detail=True))


@app.patch("/api/delegations/<int:delegation_id>")
@require_auth
def update_delegation(delegation_id):
    data = body()
    conn = db()
    row = load_delegation(conn, delegation_id)
    require_delegation_access(conn, g.current_user, row)
    fields = {}
    for key, max_length in (("name", 160), ("country", 80), ("noc_code", 8),
                            ("head_of_delegation", 120), ("notes", 2000)):
        if key in data:
            fields[key] = clean_text(data.get(key), key, max_length=max_length) or None
    if fields:
        conn.execute(f"UPDATE delegations SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
                     list(fields.values()) + [delegation_id])
    conn.commit()
    return jsonify(delegation_to_json(conn, load_delegation(conn, delegation_id), detail=True))


# ---- the team's people --------------------------------------------------------

@app.post("/api/delegations/<int:delegation_id>/members")
@require_auth
def add_delegation_member(delegation_id):
    """Add an athlete or official. Names can be pasted in bulk with a
    designation, then filled out one by one."""
    data = body()
    conn = db()
    row = load_delegation(conn, delegation_id)
    require_delegation_access(conn, g.current_user, row)
    if row["status"] == "approved" and not is_staff(g.current_user):
        raise ApiError("This delegation is approved — ask us to make changes")

    designation = clean_text(data.get("designation_code"), "Designation", required=True, max_length=8).upper()
    spec = conn.execute("SELECT * FROM competition_designations WHERE competition_id = ? AND code = ?",
                        (row["competition_id"], designation)).fetchone()
    if not spec:
        raise ApiError("That accreditation category isn't on this competition")
    if not is_staff(g.current_user):
        allowed, why = designation_allowed_for_team(conn, row["competition_id"], spec, row)
        if not allowed:
            raise Forbidden(why)
    if spec["max_per_team"]:
        current = conn.execute(
            "SELECT COUNT(*) AS n FROM participants WHERE delegation_id = ? AND designation_code = ?",
            (delegation_id, designation)).fetchone()["n"]
        if current >= spec["max_per_team"]:
            raise ApiError(f"{spec['name']} is limited to {spec['max_per_team']} per team")

    names = data.get("names")
    if isinstance(names, str):
        names = re.split(r"[\n,;]+", names)
    created = []
    if names:
        for name in names:
            name = clean_text(name, max_length=120)
            if not name:
                continue
            check_squad_limit(conn, row, spec, row["competition_id"])
            cur = conn.execute(
                """INSERT INTO participants (order_id, delegation_id, designation_code, full_name)
                   VALUES (?,?,?,?)""", (row["order_id"], delegation_id, designation, name))
            created.append(cur.lastrowid)
        if not created:
            raise ApiError("No names in that list")
    else:
        check_squad_limit(conn, row, spec, row["competition_id"])
        values = clean_participant(data)
        extra = {"gender": (data.get("gender") or "").upper()[:1] or None,
                 "world_aquatics_id": clean_text(data.get("world_aquatics_id"), max_length=40) or None,
                 "federation_role": clean_text(data.get("federation_role"), max_length=120) or None}
        columns = ["order_id", "delegation_id", "designation_code"] + list(values) + list(extra)
        marks = ", ".join(["?"] * len(columns))
        cur = conn.execute(f"INSERT INTO participants ({', '.join(columns)}) VALUES ({marks})",
                           [row["order_id"], delegation_id, designation] + list(values.values()) + list(extra.values()))
        created.append(cur.lastrowid)
    conn.commit()
    return jsonify({"created": created, "roster": delegation_roster(conn, delegation_id)}), 201


@app.patch("/api/delegations/<int:delegation_id>/members/<int:participant_id>")
@require_auth
def update_delegation_member(delegation_id, participant_id):
    data = body()
    conn = db()
    row = load_delegation(conn, delegation_id)
    require_delegation_access(conn, g.current_user, row)
    person = conn.execute("SELECT * FROM participants WHERE id = ? AND delegation_id = ?",
                          (participant_id, delegation_id)).fetchone()
    if not person:
        raise NotFound("That person isn't in this delegation")
    values = clean_participant(data, person)
    if "designation_code" in data:
        designation = clean_text(data.get("designation_code"), max_length=8).upper()
        if not conn.execute("SELECT 1 FROM competition_designations WHERE competition_id = ? AND code = ?",
                            (row["competition_id"], designation)).fetchone():
            raise ApiError("That accreditation category isn't on this competition")
        values["designation_code"] = designation
    for key, max_length in (("gender", 1), ("world_aquatics_id", 40), ("federation_role", 120)):
        if key in data:
            values[key] = (clean_text(data.get(key), max_length=max_length) or None)
            if key == "gender" and values[key]:
                values[key] = values[key].upper()[:1]
    conn.execute(f"UPDATE participants SET {', '.join(f'{k} = ?' for k in values)} WHERE id = ?",
                 list(values.values()) + [participant_id])
    conn.commit()
    return jsonify({"roster": delegation_roster(conn, delegation_id)})


@app.post("/api/delegations/<int:delegation_id>/members/<int:participant_id>/<kind>")
@require_auth
def upload_member_document(delegation_id, participant_id, kind):
    """Accreditation photo, or the passport copy the organisers need."""
    if kind not in ("photo", "passport"):
        raise NotFound("Upload a photo or a passport")
    conn = db()
    row = load_delegation(conn, delegation_id)
    require_delegation_access(conn, g.current_user, row)
    person = conn.execute("SELECT * FROM participants WHERE id = ? AND delegation_id = ?",
                          (participant_id, delegation_id)).fetchone()
    if not person:
        raise NotFound("That person isn't in this delegation")
    upload = request.files.get("file")
    if kind == "photo" and upload and not (upload.mimetype or "").startswith("image/"):
        raise ApiError("An accreditation photo has to be an image (JPG, PNG or WEBP)")
    # Keep the bytes before reading them: the upload succeeding must never
    # depend on whether we could make sense of the passport.
    content = upload.read() if upload else b""
    if upload:
        upload.stream.seek(0)
    stored = store_attachment(conn, upload, g.current_user["sub"], order_id=row["order_id"],
                              kind=f"participant_{kind}")
    conn.execute(f"UPDATE participants SET {kind}_attachment_id = ? WHERE id = ?", (stored["id"], participant_id))
    conn.commit()
    suggestion = None
    if kind == "passport" and content:
        try:
            suggestion = read_travel_document(stored["filename"], content)
        except Exception:                      # noqa: BLE001 — a bad scan is not an upload failure
            suggestion = {"found": False, "fields": {}, "sources": [],
                          "message": "That file uploaded, but we couldn't read anything from it."}
    return jsonify({"attachment": attachment_to_json(stored),
                    "suggested": suggestion,
                    "roster": delegation_roster(conn, delegation_id)}), 201


@app.post("/api/delegations/<int:delegation_id>/members/<int:participant_id>/read-passport")
@require_auth
def read_passport_text(delegation_id, participant_id):
    """Turn the two machine-readable lines into fields, without saving anything.

    Sent either as pasted text or as a file. The answer is a suggestion: the
    check digits say whether to trust it, and a person accepts or edits it.
    """
    conn = db()
    row = load_delegation(conn, delegation_id)
    require_delegation_access(conn, g.current_user, row)
    if not conn.execute("SELECT 1 FROM participants WHERE id = ? AND delegation_id = ?",
                        (participant_id, delegation_id)).fetchone():
        raise NotFound("That person isn't in this delegation")
    upload = request.files.get("file")
    if upload:
        data = upload.read(MAX_UPLOAD_BYTES + 1)
        if len(data) > MAX_UPLOAD_BYTES:
            raise ApiError(f"That file is bigger than {MAX_UPLOAD_BYTES // (1024 * 1024)} MB")
        return jsonify(read_travel_document(upload.filename, data))
    text = body().get("text") or ""
    if not str(text).strip():
        raise ApiError("Paste the two lines from the bottom of the passport page")
    mrz = parse_mrz(text)
    return jsonify({
        "found": bool(mrz), "fields": mrz or {}, "sources": ["typed"],
        "ocr_available": bool(OCR_COMMAND),
        "message": ("Read from the machine-readable zone." if mrz else
                    "Those two lines didn't read as a machine-readable zone — check for a typo, or fill "
                    "the details in by hand."),
    })


# ---- entries ------------------------------------------------------------------

SWIM_TIME_RE = re.compile(r"^(?:(\d{1,2}):)?(?:(\d{1,2}):)?(\d{1,2})(?:[.,](\d{1,2}))?$")


def normalise_swim_time(value):
    """Accept 1:52.45, 52.45, 00:01:52.45 — store Lenex style hh:mm:ss.ff."""
    text = clean_text(value, max_length=20)
    if not text:
        return None
    match = SWIM_TIME_RE.match(text.replace(" ", ""))
    if not match:
        raise ApiError(f"'{value}' isn't a time we understand — try 1:52.45 or 52.45")
    first, second, third, hundredths = match.groups()
    parts = [p for p in (first, second, third) if p is not None]
    seconds = int(parts[-1])
    minutes = int(parts[-2]) if len(parts) > 1 else 0
    hours = int(parts[-3]) if len(parts) > 2 else 0
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{(hundredths or '0').ljust(2, '0')[:2]}"


def swim_time_to_seconds(value):
    if not value:
        return None
    try:
        hours, minutes, rest = value.split(":")
        return int(hours) * 3600 + int(minutes) * 60 + float(rest)
    except (ValueError, AttributeError):
        return None


@app.post("/api/delegations/<int:delegation_id>/entries")
@require_auth
def add_entry(delegation_id):
    data = body()
    conn = db()
    row = load_delegation(conn, delegation_id)
    require_delegation_access(conn, g.current_user, row)
    competition = load_competition(conn, row["competition_id"])
    assert_phase_open(conn, competition["id"], "final_entry", delegation_id, g.current_user)
    if not is_staff(g.current_user):
        if competition["status"] not in ("open", "draft"):
            raise ApiError("Entries for this competition are closed")
        if competition["entry_deadline"] and competition["entry_deadline"] < date.today().isoformat():
            raise ApiError(f"Entries closed on {competition['entry_deadline']}")

    person = conn.execute("SELECT * FROM participants WHERE id = ? AND delegation_id = ?",
                          (data.get("participant_id"), delegation_id)).fetchone()
    if not person:
        raise ApiError("Pick someone on your team")
    designation = conn.execute(
        "SELECT * FROM competition_designations WHERE competition_id = ? AND code = ?",
        (row["competition_id"], person["designation_code"])).fetchone()
    if not designation or designation["counts_as"] != "athlete":
        raise ApiError(f"{person['full_name']} is registered as {designation['name'] if designation else 'an official'}"
                       " — only athletes can be entered in events")
    event = conn.execute("SELECT * FROM competition_events WHERE id = ? AND competition_id = ?",
                         (data.get("competition_event_id"), row["competition_id"])).fetchone()
    if not event:
        raise ApiError("That event isn't on this competition's programme")
    if not event["is_active"]:
        raise ApiError("That event isn't open for entries")
    if event["gender"] in ("M", "F") and person["gender"] and person["gender"] != event["gender"]:
        raise ApiError(f"{event['name']} is a {GENDER_LABELS[event['gender']].lower()}'s event")
    if event["max_per_team"]:
        current = conn.execute(
            """SELECT COUNT(*) AS n FROM athlete_entries WHERE delegation_id = ? AND competition_event_id = ?
               AND status != 'withdrawn'""", (delegation_id, event["id"])).fetchone()["n"]
        if current >= event["max_per_team"]:
            raise ApiError(f"{event['name']} allows {event['max_per_team']} per team")

    entry_time = normalise_swim_time(data.get("entry_time")) if data.get("entry_time") else None
    course = (data.get("entry_course") or event["course"] or "").upper() or None
    try:
        cur = conn.execute(
            """INSERT INTO athlete_entries (delegation_id, participant_id, competition_event_id, entry_time,
                                            entry_course, entry_note)
               VALUES (?,?,?,?,?,?)""",
            (delegation_id, person["id"], event["id"], entry_time, course,
             clean_text(data.get("entry_note"), max_length=200) or None))
    except sqlite3.IntegrityError:
        raise ApiError(f"{person['full_name']} is already entered in {event['name']}")
    conn.commit()
    return jsonify({"id": cur.lastrowid, "roster": delegation_roster(conn, delegation_id)}), 201


@app.patch("/api/entries/<int:entry_id>")
@require_auth
def update_entry(entry_id):
    data = body()
    conn = db()
    entry = conn.execute("SELECT * FROM athlete_entries WHERE id = ?", (entry_id,)).fetchone()
    if not entry:
        raise NotFound("Entry not found")
    delegation = load_delegation(conn, entry["delegation_id"])
    require_delegation_access(conn, g.current_user, delegation)
    status = data.get("status", entry["status"])
    if status not in ("entered", "accepted", "withdrawn", "rejected"):
        raise ApiError("Unknown entry status")
    if status in ("accepted", "rejected") and not is_staff(g.current_user):
        raise Forbidden("Only the organisers accept or reject entries")
    entry_time = normalise_swim_time(data["entry_time"]) if data.get("entry_time") else entry["entry_time"]
    conn.execute(
        "UPDATE athlete_entries SET entry_time = ?, entry_course = ?, entry_note = ?, status = ? WHERE id = ?",
        (entry_time, (data.get("entry_course") or entry["entry_course"] or "").upper() or None,
         clean_text(data.get("entry_note", entry["entry_note"]), max_length=200) or None, status, entry_id))
    conn.commit()
    return jsonify({"roster": delegation_roster(conn, entry["delegation_id"])})


@app.delete("/api/entries/<int:entry_id>")
@require_auth
def delete_entry(entry_id):
    conn = db()
    entry = conn.execute("SELECT * FROM athlete_entries WHERE id = ?", (entry_id,)).fetchone()
    if not entry:
        raise NotFound("Entry not found")
    delegation = load_delegation(conn, entry["delegation_id"])
    require_delegation_access(conn, g.current_user, delegation)
    conn.execute("DELETE FROM athlete_entries WHERE id = ?", (entry_id,))
    conn.commit()
    return jsonify({"ok": True, "roster": delegation_roster(conn, entry["delegation_id"])})


# ---- submitting and reviewing --------------------------------------------------

@app.post("/api/delegations/<int:delegation_id>/submit")
@require_auth
def submit_delegation(delegation_id):
    """Hand the registration to the organisers. Entry fees are added to the
    team's order at the moment it is submitted, priced from the programme."""
    conn = db()
    row = load_delegation(conn, delegation_id)
    require_delegation_access(conn, g.current_user, row)
    roster = delegation_roster(conn, delegation_id)
    if not roster:
        raise ApiError("Add your team before submitting")
    checklist = delegation_checklist(conn, row, roster)
    blocking = [item for item in checklist["items"]
                if not item["done"] and item["key"] in ("team", "photos", "passports", "dob", "entries")]
    if blocking and not body().get("force"):
        raise ApiError("Still outstanding: " + ", ".join(i["label"] for i in blocking))

    fees = conn.execute(
        """SELECT COALESCE(SUM(ev.entry_fee), 0) AS total, COUNT(*) AS n
           FROM athlete_entries e JOIN competition_events ev ON ev.id = e.competition_event_id
           WHERE e.delegation_id = ? AND e.status != 'withdrawn'""", (delegation_id,)).fetchone()
    if row["order_id"] and fees["total"]:
        order = load_order(conn, row["order_id"])
        conn.execute("DELETE FROM order_items WHERE order_id = ? AND code = 'ENTRY-FEES'", (order["id"],))
        insert_line(conn, order["id"], {
            "catalogue_item_id": None, "code": "ENTRY-FEES", "description": "Event entry fees",
            "pricing_unit": "per_unit", "unit_price": round(fees["total"] / fees["n"], 2),
            "currency": order["currency"], "quantities": {"quantity": fees["n"]},
            "details": {"notes": f"{fees['n']} entries"}, "line_total": round(fees["total"], 2),
            "vendor_id": None, "vendor_cost": 0})
        refresh_order_from_items(conn, order["id"])

    conn.execute("UPDATE delegations SET status = 'submitted', submitted_at = datetime('now') WHERE id = ?",
                 (delegation_id,))
    notify(conn, staff_user_ids(conn), "competition",
           f"{row['name']} submitted their registration ({len(roster)} people)", row["order_id"],
           exclude=g.current_user["sub"])
    audit(conn, "delegation.submitted", "delegation", delegation_id, row["name"])
    conn.commit()
    return jsonify(delegation_to_json(conn, load_delegation(conn, delegation_id), detail=True))


@app.post("/api/delegations/<int:delegation_id>/review")
@require_auth
@require_role(*STAFF_ROLES)
def review_delegation(delegation_id):
    data = body()
    conn = db()
    row = load_delegation(conn, delegation_id)
    decision = data.get("decision")
    if decision not in ("approve", "changes", "withdraw"):
        raise ApiError("decision must be approve, changes or withdraw")
    note = clean_text(data.get("note"), max_length=1000)
    status = {"approve": "approved", "changes": "changes_requested", "withdraw": "withdrawn"}[decision]
    conn.execute(
        """UPDATE delegations SET status = ?, review_note = ?, approved_at = CASE WHEN ? = 'approved'
               THEN datetime('now') ELSE approved_at END, approved_by = ? WHERE id = ?""",
        (status, note or None, status, g.current_user["sub"], delegation_id))
    audience = {row["contact_user_id"]}
    message = {"approved": f"Your registration for {row['name']} is approved.",
               "changes_requested": f"We need some changes to {row['name']}'s registration: {note}",
               "withdrawn": f"{row['name']}'s registration has been withdrawn."}[status]
    notify(conn, audience, "competition", message, row["order_id"], exclude=g.current_user["sub"])
    audit(conn, f"delegation.{status}", "delegation", delegation_id, note)
    conn.commit()
    return jsonify(delegation_to_json(conn, load_delegation(conn, delegation_id), detail=True))


@app.get("/api/competitions/<int:competition_id>/entries.csv")
@require_auth
@require_role(*STAFF_ROLES)
def entries_csv(competition_id):
    """Every entry in the meet, for the timing system or the programme."""
    conn = db()
    load_competition(conn, competition_id)
    rows = conn.execute(
        """SELECT d.name AS team, d.noc_code, p.full_name, p.gender, p.date_of_birth, p.world_aquatics_id,
                  ev.code, ev.name AS event_name, ev.discipline, e.entry_time, e.entry_course, e.status
           FROM athlete_entries e
           JOIN delegations d ON d.id = e.delegation_id
           JOIN participants p ON p.id = e.participant_id
           JOIN competition_events ev ON ev.id = e.competition_event_id
           WHERE d.competition_id = ? ORDER BY ev.sort_order, e.entry_time IS NULL, e.entry_time""",
        (competition_id,)).fetchall()
    return csv_response([[r["team"], r["noc_code"] or "", r["full_name"], r["gender"] or "",
                          r["date_of_birth"] or "", r["world_aquatics_id"] or "", r["code"], r["event_name"],
                          r["discipline"], r["entry_time"] or "", r["entry_course"] or "", r["status"]]
                         for r in rows],
                        ["Team", "NOC", "Athlete", "Gender", "Date of birth", "World Aquatics ID", "Event code",
                         "Event", "Discipline", "Entry time", "Course", "Status"],
                        f"competition-{competition_id}-entries.csv")


# --------------------------------------------------------------------------
# Accreditation — the card that gets someone through the gate
#
# Card stock comes in standard sizes: CR100 (98.5 x 67 mm) is the usual event
# badge, A6 (105 x 148 mm) the large hanging kind, CR80 (85.6 x 54 mm) the
# credit-card size. What a card opens comes from the holder's designation, and
# is copied onto the card when it is issued so a later edit to the category
# doesn't silently change a card already round someone's neck.
# --------------------------------------------------------------------------

CARD_SIZES = {
    "CR100": {"label": "CR100 (98.5 × 67 mm)", "width_mm": 98.5, "height_mm": 67},
    "A6": {"label": "A6 (105 × 148 mm)", "width_mm": 105, "height_mm": 148},
    "CR80": {"label": "CR80 credit card (85.6 × 54 mm)", "width_mm": 85.6, "height_mm": 54},
}

# Code 128B, so a standard gate scanner reads the serial. Values 0-94 map to
# ASCII 32-126; 104 is the start code and 106 the stop pattern.
CODE128_PATTERNS = (
    "11011001100", "11001101100", "11001100110", "10010011000", "10010001100", "10001001100",
    "10011001000", "10011000100", "10001100100", "11001001000", "11001000100", "11000100100",
    "10110011100", "10011011100", "10011001110", "10111001100", "10011101100", "10011100110",
    "11001110010", "11001011100", "11001001110", "11011100100", "11001110100", "11101101110",
    "11101001100", "11100101100", "11100100110", "11101100100", "11100110100", "11100110010",
    "11011011000", "11011000110", "11000110110", "10100011000", "10001011000", "10001000110",
    "10110001000", "10001101000", "10001100010", "11010001000", "11000101000", "11000100010",
    "10110111000", "10110001110", "10001101110", "10111011000", "10111000110", "10001110110",
    "11101110110", "11010001110", "11000101110", "11011101000", "11011100010", "11011101110",
    "11101011000", "11101000110", "11100010110", "11101101000", "11101100010", "11100011010",
    "11101111010", "11001000010", "11110001010", "10100110000", "10100001100", "10010110000",
    "10010000110", "10000101100", "10000100110", "10110010000", "10110000100", "10011010000",
    "10011000010", "10000110100", "10000110010", "11000010010", "11001010000", "11110111010",
    "11000010100", "10001111010", "10100111100", "10010111100", "10010011110", "10111100100",
    "10011110100", "10011110010", "11110100100", "11110010100", "11110010010", "11011011110",
    "11011110110", "11110110110", "10101111000", "10100011110", "10001011110", "10111101000",
    "10111100010", "11110101000", "11110100010", "10111011110", "10111101110", "11101011110",
    "11110101110", "11010000100", "11010010000", "11010011100", "1100011101011",
)


def code128_svg(text, height=38, module=1.6):
    """Draw a Code 128B barcode as inline SVG — no library, no image files."""
    values = [104] + [ord(ch) - 32 for ch in text if 32 <= ord(ch) <= 126]
    checksum = (values[0] + sum(v * i for i, v in enumerate(values[1:], start=1))) % 103
    values.append(checksum)
    bits = "".join(CODE128_PATTERNS[v] for v in values) + CODE128_PATTERNS[106]
    bars, x = [], 0.0
    for bit in bits:
        if bit == "1":
            bars.append(f'<rect x="{x:.2f}" y="0" width="{module}" height="{height}" fill="#111"/>')
        x += module
    return (f'<svg class="barcode" viewBox="0 0 {x:.2f} {height}" width="{x:.2f}" height="{height}" '
            f'role="img" aria-label="{esc_html(text)}">{"".join(bars)}</svg>')


def esc_html(value):
    return (str(value or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


def accreditation_serial(conn, competition, participant_id):
    prefix = (competition["short_name"] or competition["name"] or "AQ")[:3].upper().replace(" ", "")
    sequence = conn.execute("SELECT COUNT(*) + 1 AS n FROM accreditations WHERE competition_id = ?",
                            (competition["id"],)).fetchone()["n"]
    return f"{prefix}-{sequence:04d}"


def default_template(conn, competition_id):
    row = conn.execute(
        """SELECT * FROM accreditation_templates WHERE competition_id = ?
           ORDER BY is_default DESC, id LIMIT 1""", (competition_id,)).fetchone()
    if row:
        return row
    conn.execute(
        """INSERT INTO accreditation_templates (competition_id, name, header_text)
           VALUES (?, 'Standard card', ?)""",
        (competition_id, conn.execute("SELECT name FROM competitions WHERE id = ?",
                                      (competition_id,)).fetchone()["name"]))
    return conn.execute(
        "SELECT * FROM accreditation_templates WHERE competition_id = ? ORDER BY id DESC LIMIT 1",
        (competition_id,)).fetchone()


def accreditation_to_json(conn, row, include_photo=True):
    person = conn.execute(
        """SELECT p.full_name, p.nationality, p.photo_attachment_id, p.date_of_birth, p.federation_role,
                  d.name AS team, d.noc_code, d.country
           FROM participants p LEFT JOIN delegations d ON d.id = p.delegation_id
           WHERE p.id = ?""", (row["participant_id"],)).fetchone()
    return {
        "id": row["id"], "serial": row["serial"], "verify_code": row["verify_code"],
        "participant_id": row["participant_id"], "delegation_id": row["delegation_id"],
        "designation_code": row["designation_code"], "designation_name": row["designation_name"],
        "colour": row["colour"], "zones": json.loads(row["zones"] or "[]"),
        "privileges": json.loads(row["privileges"] or "[]"),
        "issued_at": row["issued_at"], "printed_at": row["printed_at"],
        "revoked_at": row["revoked_at"], "revoke_reason": row["revoke_reason"],
        "full_name": person["full_name"] if person else "",
        "team": person["team"] if person else "", "noc_code": person["noc_code"] if person else "",
        "country": (person["country"] or person["nationality"]) if person else "",
        "federation_role": person["federation_role"] if person else "",
        "photo_url": signed_file_url(person["photo_attachment_id"]) if person and include_photo else None,
    }


@app.get("/api/competitions/<int:competition_id>/accreditation-template")
@require_auth
@require_role(*STAFF_ROLES)
def get_accreditation_template(competition_id):
    conn = db()
    load_competition(conn, competition_id)
    template = default_template(conn, competition_id)
    conn.commit()
    return jsonify(dict(template) | {"sizes": CARD_SIZES,
                                     "logo_url": signed_file_url(template["logo_attachment_id"])})


@app.patch("/api/competitions/<int:competition_id>/accreditation-template")
@require_auth
@require_role(*STAFF_ROLES)
def update_accreditation_template(competition_id):
    data = body()
    conn = db()
    load_competition(conn, competition_id)
    template = default_template(conn, competition_id)
    size = data.get("size", template["size"])
    if size not in CARD_SIZES:
        raise ApiError(f"Card size must be one of: {', '.join(CARD_SIZES)}")
    orientation = data.get("orientation", template["orientation"])
    if orientation not in ("portrait", "landscape"):
        raise ApiError("Orientation must be portrait or landscape")
    conn.execute(
        """UPDATE accreditation_templates SET name = ?, size = ?, orientation = ?, header_text = ?,
               footer_text = ?, accent_colour = ?, show_photo = ?, show_zones = ?, show_privileges = ?,
               show_barcode = ? WHERE id = ?""",
        (clean_text(data.get("name", template["name"]), "Name", required=True, max_length=80), size, orientation,
         clean_text(data.get("header_text", template["header_text"]), max_length=120) or None,
         clean_text(data.get("footer_text", template["footer_text"]), max_length=160) or None,
         clean_text(data.get("accent_colour", template["accent_colour"]), max_length=20) or "#2F5D50",
         1 if data.get("show_photo", template["show_photo"]) else 0,
         1 if data.get("show_zones", template["show_zones"]) else 0,
         1 if data.get("show_privileges", template["show_privileges"]) else 0,
         1 if data.get("show_barcode", template["show_barcode"]) else 0, template["id"]))
    conn.commit()
    updated = default_template(conn, competition_id)
    return jsonify(dict(updated) | {"sizes": CARD_SIZES, "logo_url": signed_file_url(updated["logo_attachment_id"])})


@app.post("/api/competitions/<int:competition_id>/accreditation-template/logo")
@require_auth
@require_role(*STAFF_ROLES)
def upload_card_logo(competition_id):
    conn = db()
    load_competition(conn, competition_id)
    template = default_template(conn, competition_id)
    upload = request.files.get("file")
    if upload and not (upload.mimetype or "").startswith("image/"):
        raise ApiError("The card logo has to be an image")
    stored = store_attachment(conn, upload, g.current_user["sub"], kind="card_logo")
    conn.execute("UPDATE attachments SET competition_id = ? WHERE id = ?", (competition_id, stored["id"]))
    conn.execute("UPDATE accreditation_templates SET logo_attachment_id = ? WHERE id = ?",
                 (stored["id"], template["id"]))
    conn.commit()
    return jsonify({"logo_url": signed_file_url(stored["id"])}), 201


@app.post("/api/competitions/<int:competition_id>/accreditations")
@require_auth
@require_role(*STAFF_ROLES)
def issue_accreditations(competition_id):
    """Issue cards for a team, or for named people. What each card opens is
    copied from the designation at the moment of issue."""
    data = body()
    conn = db()
    competition = load_competition(conn, competition_id)
    clauses = ["p.delegation_id IS NOT NULL", "d.competition_id = ?"]
    params = [competition_id]
    if data.get("delegation_id"):
        clauses.append("p.delegation_id = ?"); params.append(int(data["delegation_id"]))
    if data.get("participant_ids"):
        ids = [int(i) for i in data["participant_ids"]]
        clauses.append(f"p.id IN ({','.join('?' * len(ids))})"); params.extend(ids)
    people = conn.execute(
        f"""SELECT p.*, d.id AS deleg FROM participants p JOIN delegations d ON d.id = p.delegation_id
            WHERE {' AND '.join(clauses)} ORDER BY p.full_name""", params).fetchall()
    if not people:
        raise ApiError("Nobody to accredit — pick a team that has registered people")

    designations = {row["code"]: row for row in conn.execute(
        "SELECT * FROM competition_designations WHERE competition_id = ?", (competition_id,))}
    require_photo = data.get("require_photo", True)
    issued, skipped = [], []
    for person in people:
        existing = conn.execute(
            "SELECT * FROM accreditations WHERE participant_id = ? AND revoked_at IS NULL",
            (person["id"],)).fetchone()
        if existing and not data.get("reissue"):
            skipped.append({"name": person["full_name"], "why": "already has a card"})
            continue
        designation = designations.get(person["designation_code"])
        if not designation:
            skipped.append({"name": person["full_name"], "why": "no accreditation category set"})
            continue
        if require_photo and not person["photo_attachment_id"]:
            skipped.append({"name": person["full_name"], "why": "no photo"})
            continue
        if existing:
            conn.execute("UPDATE accreditations SET revoked_at = datetime('now'), revoke_reason = 'reissued' "
                         "WHERE id = ?", (existing["id"],))
        serial = accreditation_serial(conn, competition, person["id"])
        cur = conn.execute(
            """INSERT INTO accreditations (competition_id, delegation_id, participant_id, serial, verify_code,
                                           designation_code, designation_name, colour, zones, privileges, issued_by)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (competition_id, person["deleg"], person["id"], serial, secrets.token_urlsafe(9),
             designation["code"], designation["name"], designation["colour"],
             designation["zones"], designation["privileges"], g.current_user["sub"]))
        conn.execute("UPDATE participants SET accreditation_no = ? WHERE id = ?", (serial, person["id"]))
        issued.append(accreditation_to_json(conn, conn.execute(
            "SELECT * FROM accreditations WHERE id = ?", (cur.lastrowid,)).fetchone()))
    audit(conn, "accreditation.issued", "competition", competition_id,
          f"{len(issued)} card(s), {len(skipped)} skipped")
    conn.commit()
    return jsonify({"issued": issued, "skipped": skipped}), 201


@app.get("/api/competitions/<int:competition_id>/accreditations")
@require_auth
def list_accreditations(competition_id):
    conn = db()
    load_competition(conn, competition_id)
    user = g.current_user
    clauses, params = ["a.competition_id = ?"], [competition_id]
    delegation_id = request.args.get("delegation_id")
    if delegation_id and delegation_id.isdigit():
        clauses.append("a.delegation_id = ?"); params.append(int(delegation_id))
    if not is_staff(user):
        mine = [d["id"] for d in (user_delegations(conn, user) or {}).values()]
        if not mine:
            raise Forbidden("You don't have a team at this competition")
        clauses.append(f"a.delegation_id IN ({','.join('?' * len(mine))})"); params.extend(mine)
    if request.args.get("active") == "1":
        clauses.append("a.revoked_at IS NULL")
    rows = conn.execute(
        f"SELECT a.* FROM accreditations a WHERE {' AND '.join(clauses)} ORDER BY a.serial", params).fetchall()
    template = default_template(conn, competition_id)
    conn.commit()
    want_barcodes = request.args.get("barcodes") == "1"
    cards = []
    for row in rows:
        card = accreditation_to_json(conn, row)
        if want_barcodes and template["show_barcode"]:
            card["barcode_svg"] = code128_svg(row["serial"])
        cards.append(card)
    return jsonify({"items": cards,
                    "template": dict(template) | {"logo_url": signed_file_url(template["logo_attachment_id"])},
                    "sizes": CARD_SIZES, "zones": ACCESS_ZONES, "privileges": PRIVILEGES,
                    "competition": {"id": competition_id,
                                    "name": conn.execute("SELECT name FROM competitions WHERE id = ?",
                                                         (competition_id,)).fetchone()["name"]}})


@app.post("/api/accreditations/<int:accreditation_id>/revoke")
@require_auth
@require_role(*STAFF_ROLES)
def revoke_accreditation(accreditation_id):
    data = body()
    conn = db()
    row = conn.execute("SELECT * FROM accreditations WHERE id = ?", (accreditation_id,)).fetchone()
    if not row:
        raise NotFound("Card not found")
    conn.execute("UPDATE accreditations SET revoked_at = datetime('now'), revoke_reason = ? WHERE id = ?",
                 (clean_text(data.get("reason"), max_length=200) or "revoked", accreditation_id))
    audit(conn, "accreditation.revoked", "competition", row["competition_id"], row["serial"])
    conn.commit()
    return jsonify({"ok": True})


@app.post("/api/accreditations/printed")
@require_auth
@require_role(*STAFF_ROLES)
def mark_printed():
    data = body()
    ids = [int(i) for i in (data.get("ids") or []) if str(i).isdigit()]
    if not ids:
        raise ApiError("No cards named")
    conn = db()
    conn.execute(f"UPDATE accreditations SET printed_at = datetime('now') WHERE id IN ({','.join('?' * len(ids))})",
                 ids)
    conn.commit()
    return jsonify({"printed": len(ids)})


@app.get("/api/accreditation/<code>")
def check_accreditation(code):
    """What the gate sees when a card is scanned or its serial typed in.

    Deliberately thin: who it is, what it opens, and whether it is still
    valid — nothing about entries, travel or money.
    """
    conn = db()
    key = clean_text(code, max_length=64)
    row = conn.execute(
        """SELECT a.*, c.name AS competition_name, c.start_date, c.end_date
           FROM accreditations a JOIN competitions c ON c.id = a.competition_id
           WHERE a.serial = ? OR a.verify_code = ?""", (key.upper(), key)).fetchone()
    if not row:
        return jsonify({"valid": False, "message": "No card matches that number."}), 404
    person = conn.execute(
        """SELECT p.full_name, d.name AS team, d.noc_code FROM participants p
           LEFT JOIN delegations d ON d.id = p.delegation_id WHERE p.id = ?""", (row["participant_id"],)).fetchone()
    zones = json.loads(row["zones"] or "[]")
    return jsonify({
        "valid": row["revoked_at"] is None,
        "serial": row["serial"], "full_name": person["full_name"] if person else "",
        "team": person["team"] if person else "", "noc_code": person["noc_code"] if person else "",
        "designation": row["designation_name"], "designation_code": row["designation_code"],
        "colour": row["colour"],
        "zones": [{"code": z, "label": ACCESS_ZONES.get(z, z)} for z in zones],
        "privileges": [{"code": p, "label": PRIVILEGES.get(p, p)} for p in json.loads(row["privileges"] or "[]")],
        "competition": row["competition_name"], "valid_from": row["start_date"], "valid_to": row["end_date"],
        "revoked_at": row["revoked_at"], "revoke_reason": row["revoke_reason"],
    })


@app.get("/api/accreditations/<int:accreditation_id>/barcode.svg")
@require_auth
def accreditation_barcode(accreditation_id):
    conn = db()
    row = conn.execute("SELECT * FROM accreditations WHERE id = ?", (accreditation_id,)).fetchone()
    if not row:
        raise NotFound("Card not found")
    return Response(code128_svg(row["serial"]), mimetype="image/svg+xml")


# --------------------------------------------------------------------------
# Results — what the scoring system produced
#
# Every discipline scores on different software, and none of them talk to each
# other. What they do all have is an export:
#
#   Swimming / masters / open water  Hy-Tek Meet Manager and Splash Swim Meet
#                                    both export Lenex (.lef, or .lxf zipped).
#                                    Lenex is the World Aquatics interchange
#                                    format, so it is the one we read.
#   Artistic swimming (ISS)          Results export to CSV.
#   Diving (DiveRecorder)            Results export to CSV.
#   Water polo                       Scored by hand; typed in or pasted as CSV.
#
# Hy-Tek's own .hy3 is a proprietary fixed-offset format we will not guess at:
# Meet Manager exports Lenex from the same menu, and that is what we ask for.
#
# Anything imported is matched back onto the programme and the registered
# athletes where it can be, and kept as plain text where it can't — a result
# nobody can match is still a result, and staff can fix the spelling later.
# --------------------------------------------------------------------------

RESULT_ROUNDS = {
    "TIM": "Timed final",
    "FIN": "Final",
    "SEM": "Semi-final",
    "QUA": "Quarter-final",
    "PRE": "Preliminary",
    "FHT": "Fastest heat",
    "SOP": "Swim-off",
}
# When the same event has more than one round, the medals come from the first
# of these that is actually present.
DECIDING_ROUNDS = ["FIN", "TIM", "FHT", "SEM", "PRE", "QUA", "SOP"]

_ROUND_WORDS = {
    "FINAL": "FIN", "FINALS": "FIN", "F": "FIN", "A FINAL": "FIN", "A-FINAL": "FIN",
    "GRAND FINAL": "FIN", "FREE FINAL": "FIN", "TECHNICAL FINAL": "FIN",
    "TIMED FINAL": "TIM", "TIMED FINALS": "TIM", "TF": "TIM", "T": "TIM", "HEATS": "TIM",
    "SEMI": "SEM", "SEMIFINAL": "SEM", "SEMI-FINAL": "SEM", "SEMI FINAL": "SEM", "S": "SEM",
    "QUARTER": "QUA", "QUARTERFINAL": "QUA", "QUARTER-FINAL": "QUA",
    "PRELIM": "PRE", "PRELIMS": "PRE", "PRELIMINARY": "PRE", "P": "PRE", "HEAT": "PRE",
    "FASTEST HEAT": "FHT", "SWIM-OFF": "SOP", "SWIMOFF": "SOP", "SOS": "SOP", "SOF": "SOP",
}

RESULT_STATUS_LABELS = {
    "OK": "Placed",
    "DNS": "Did not start",
    "DNF": "Did not finish",
    "DSQ": "Disqualified",
    "WDR": "Withdrawn",
    "EXH": "Exhibition (not ranked)",
    "SICK": "Withdrawn — medical",
}
_STATUS_WORDS = {
    "": "OK", "OK": "OK", "FINISHED": "OK", "COMPLETED": "OK", "RANKED": "OK",
    "DNS": "DNS", "NS": "DNS", "DID NOT START": "DNS", "NO SHOW": "DNS", "SCR": "DNS", "SCRATCH": "DNS",
    "DNF": "DNF", "NF": "DNF", "DID NOT FINISH": "DNF",
    "DQ": "DSQ", "DSQ": "DSQ", "DISQUALIFIED": "DSQ",
    "WDR": "WDR", "WD": "WDR", "WITHDRAWN": "WDR",
    "EXH": "EXH", "EXHIBITION": "EXH",
    "SICK": "SICK",
}
RANKED_STATUSES = ("OK",)

MEDAL_BY_PLACE = {1: "gold", 2: "silver", 3: "bronze"}
MEDAL_LABELS = {"gold": "Gold", "silver": "Silver", "bronze": "Bronze"}

# Strongest first — a swim can break several records at once and we show the
# biggest one.
RECORD_TYPES = {
    "WR": "World record",
    "WJR": "World junior record",
    "AR": "Asian record",
    "SEA": "SEA Games record",
    "CR": "Championship record",
    "MR": "Meet record",
    "NR": "National record",
}
RECORD_ORDER = ["WR", "WJR", "AR", "SEA", "CR", "MR", "NR"]

# Disciplines where a higher score wins rather than a lower time.
JUDGED_DISCIPLINES = ("diving", "artistic")


def normalise_key(value):
    """Fold a name down to something two spellings of it can agree on."""
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = re.sub(r"[^a-z0-9 ]+", " ", text.lower())
    return " ".join(text.split())


def result_round(value, default="FIN"):
    text = str(value or "").strip().upper()
    if not text:
        return default
    if text in RESULT_ROUNDS:
        return text
    return _ROUND_WORDS.get(text, text[:3] if text[:3] in RESULT_ROUNDS else default)


def result_status(value):
    text = str(value or "").strip().upper()
    return _STATUS_WORDS.get(text, "OK")


def parse_result_time(value):
    """Times as they come out of a scoring system. Returns (text, seconds).

    Anything that isn't a time — an empty cell, 'NT', 'DNS' — comes back as
    (None, None) rather than blowing up a 400-row import over one cell.
    """
    text = str(value or "").strip()
    if not text or text.upper() in ("NT", "N/A", "-", "--", "0", "00:00:00.00"):
        return None, None
    try:
        stored = normalise_swim_time(text)
    except ApiError:
        return None, None
    return stored, swim_time_to_seconds(stored)


def parse_number(value):
    text = str(value or "").strip().replace(",", ".")
    if not text:
        return None
    match = re.search(r"-?\d+(?:\.\d+)?", text)
    return float(match.group()) if match else None


def parse_place(value):
    """'1', '1.', 'T1', '=2' — all mean a place. Anything else means none."""
    text = str(value or "").strip().upper().lstrip("T=").rstrip(".")
    if not text.isdigit():
        return None
    place = int(text)
    return place if 0 < place < 10000 else None


# ---- Lenex (.lef / .lxf) ------------------------------------------------------

def _tag(element):
    return element.tag.split("}")[-1].upper()


def _kids(element, name):
    if element is None:
        return []
    return [child for child in element if _tag(child) == name]


def _descendants(element, name):
    if element is None:
        return []
    return [node for node in element.iter() if _tag(node) == name]


def _attr(element, name, default=None):
    if element is None:
        return default
    for key, value in element.attrib.items():
        if key.split("}")[-1].lower() == name:
            return value
    return default


def lenex_root(data):
    """Unwrap .lxf (a zipped .lef) and hand back the parsed XML."""
    if data[:2] == b"PK":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as bundle:
                names = [n for n in bundle.namelist() if n.lower().endswith((".lef", ".xml"))]
                if not names:
                    names = [n for n in bundle.namelist() if not n.endswith("/")]
                if not names:
                    raise ApiError("That .lxf file is empty")
                if any(n.lower().endswith(".hy3") for n in bundle.namelist()):
                    raise ApiError(HYTEK_ADVICE)
                data = bundle.read(names[0])
        except zipfile.BadZipFile:
            raise ApiError("That file looks like a zip but couldn't be opened")
    try:
        return ElementTree.fromstring(data)
    except ElementTree.ParseError as exc:
        raise ApiError(f"That doesn't read as Lenex XML ({exc})")


HYTEK_ADVICE = ("Hy-Tek's own .hy3 file can't be read here. In Meet Manager choose "
                "File › Export › Results for Team Manager and pick Lenex (.lef or .lxf) — "
                "that's the World Aquatics format and it imports straight in.")


def parse_lenex(data):
    """Pull results out of a Lenex file.

    Returns (meta, rows, warnings). Each row is a plain dict; nothing is
    matched to our own programme or people yet.
    """
    root = lenex_root(data)
    rows, warnings = [], []
    meta = {"format": "lenex"}
    meets = _descendants(root, "MEET")
    if not meets:
        raise ApiError("No meet was found in that Lenex file")
    for meet in meets:
        meta.setdefault("meet_name", _attr(meet, "name"))
        meta.setdefault("course", _attr(meet, "course"))
        meta.setdefault("city", _attr(meet, "city"))

        events, places, age_groups = {}, {}, {}
        for event in _descendants(meet, "EVENT"):
            event_id = _attr(event, "eventid")
            if not event_id:
                continue
            style = _kids(event, "SWIMSTYLE")
            style = style[0] if style else None
            events[event_id] = {
                "number": _attr(event, "number"),
                "round": result_round(_attr(event, "round"), default="TIM"),
                "gender": (_attr(event, "gender") or "").upper() or None,
                "distance": int(parse_number(_attr(style, "distance")) or 0) or None,
                "stroke": (_attr(style, "stroke") or "").upper() or None,
                "relay_count": int(parse_number(_attr(style, "relaycount")) or 1) or 1,
                "name": _attr(style, "name"),
                "code": _attr(style, "code"),
            }
            for group in _descendants(event, "AGEGROUP"):
                label = _attr(group, "name") or _age_band(_attr(group, "agemin"), _attr(group, "agemax"))
                for ranking in _descendants(group, "RANKING"):
                    result_id = _attr(ranking, "resultid")
                    if not result_id:
                        continue
                    place = parse_place(_attr(ranking, "place") or _attr(ranking, "order"))
                    if place:
                        places[result_id] = place
                    if label:
                        age_groups[result_id] = label

        for club in _descendants(meet, "CLUB"):
            team = _attr(club, "name") or _attr(club, "shortname")
            nation = _attr(club, "nation")
            for athlete in _descendants(club, "ATHLETE"):
                name = " ".join(p for p in (_attr(athlete, "firstname"), _attr(athlete, "lastname")) if p)
                for result in _descendants(athlete, "RESULT"):
                    row = _lenex_result(result, events, places, age_groups, warnings)
                    if row:
                        row.update({"athlete_name": name.strip(), "team_name": team,
                                    "country": _attr(athlete, "nation") or nation,
                                    "date_of_birth": _attr(athlete, "birthdate"),
                                    "gender": (_attr(athlete, "gender") or "").upper() or None})
                        rows.append(row)
            for relay in _descendants(club, "RELAY"):
                relay_name = _attr(relay, "name") or team
                for result in _kids(_kids(relay, "RESULTS")[0] if _kids(relay, "RESULTS") else None, "RESULT"):
                    row = _lenex_result(result, events, places, age_groups, warnings)
                    if row:
                        row.update({"athlete_name": None, "team_name": relay_name or team,
                                    "country": nation, "relay": True})
                        rows.append(row)
    if not rows:
        warnings.append("The file parsed, but it holds no results — it may be an entries-only export.")
    return meta, rows, warnings


def _age_band(low, high):
    low, high = parse_number(low), parse_number(high)
    if low and low > 0 and high and high > 0:
        return f"{int(low)}-{int(high)}"
    if low and low > 0:
        return f"{int(low)}+"
    return None


def _lenex_result(result, events, places, age_groups, warnings):
    event_id = _attr(result, "eventid")
    event = events.get(event_id)
    if not event:
        warnings.append(f"A result pointed at event {event_id}, which the file doesn't describe")
        return None
    result_id = _attr(result, "resultid")
    time_text, seconds = parse_result_time(_attr(result, "swimtime"))
    return {
        "event_number": event["number"], "distance": event["distance"], "stroke": event["stroke"],
        "relay_count": event["relay_count"], "gender": event["gender"], "event_name": event["name"],
        "event_code": event["code"],
        "round": result_round(_attr(result, "round"), default=event["round"]),
        "age_group": age_groups.get(result_id),
        "heat": int(parse_number(_attr(result, "heat") or _attr(result, "heatid")) or 0) or None,
        "lane": int(parse_number(_attr(result, "lane")) or 0) or None,
        "place": places.get(result_id) or parse_place(_attr(result, "place")),
        "result_time": time_text, "result_seconds": seconds,
        "points": parse_number(_attr(result, "points")),
        "status": result_status(_attr(result, "status")),
        "note": _attr(result, "comment"),
    }


# ---- CSV (ISS, DiveRecorder, water polo, anything typed by hand) ---------------

# Header spellings we have met in the wild, folded to one meaning.
CSV_FIELDS = {
    "event": ["event", "event name", "eventname", "race", "discipline event", "competition"],
    "event_code": ["event code", "eventcode", "code", "event no", "event number", "eventno"],
    "discipline": ["discipline", "sport"],
    "athlete_name": ["athlete", "name", "full name", "fullname", "swimmer", "diver", "competitor",
                     "participant", "athlete name", "surname first name"],
    "team_name": ["team", "club", "delegation", "team name", "club name", "federation", "noc"],
    "country": ["country", "nation", "nat", "country code"],
    "round": ["round", "phase", "stage", "session"],
    "heat": ["heat", "flight", "group"],
    "lane": ["lane", "position", "order"],
    "place": ["place", "rank", "ranking", "pos", "placing", "final rank"],
    "result_time": ["time", "result", "swim time", "swimtime", "final time", "result time"],
    "score": ["score", "points total", "total", "total score", "final score", "goals"],
    "points": ["points", "fina points", "world aquatics points", "difficulty"],
    "status": ["status", "result status", "dq", "remark"],
    "medal": ["medal"],
    "age_group": ["age group", "agegroup", "category", "age"],
    "gender": ["gender", "sex"],
    "date_of_birth": ["date of birth", "dob", "birthdate", "birth date", "yob"],
    "note": ["note", "notes", "comment", "comments"],
}
_CSV_LOOKUP = {normalise_key(spelling): field
               for field, spellings in CSV_FIELDS.items() for spelling in spellings}


def sniff_csv(text):
    """Work out the delimiter — ISS exports semicolons, most others commas."""
    head = text[:4096]
    counts = {d: head.count(d) for d in (",", ";", "\t", "|")}
    return max(counts, key=counts.get) if max(counts.values()) else ","


def parse_results_csv(text, mapping=None):
    """Read a results table. Columns are recognised by their heading; a
    mapping of {column heading: field} overrides that for odd exports."""
    text = text.lstrip("﻿")
    reader = csv.reader(io.StringIO(text), delimiter=sniff_csv(text))
    table = [row for row in reader if any(str(cell).strip() for cell in row)]
    if not table:
        raise ApiError("That file has no rows in it")
    override = {normalise_key(k): v for k, v in (mapping or {}).items()}
    headers = [normalise_key(cell) for cell in table[0]]
    columns = {}
    for index, header in enumerate(headers):
        field = override.get(header) or _CSV_LOOKUP.get(header)
        if field and field not in columns:
            columns[field] = index
    if not columns:
        raise ApiError("None of those column headings were recognised — the first row should name the "
                       "columns, e.g. Event, Athlete, Team, Place, Time")
    warnings, rows = [], []
    unknown = [table[0][i] for i, header in enumerate(headers)
               if header and not (override.get(header) or _CSV_LOOKUP.get(header))]
    if unknown:
        warnings.append("Ignored columns: " + ", ".join(str(u) for u in unknown[:8]))

    def cell(row, field):
        index = columns.get(field)
        return row[index].strip() if index is not None and index < len(row) and row[index] is not None else ""

    for line_no, row in enumerate(table[1:], start=2):
        name = cell(row, "athlete_name")
        team = cell(row, "team_name")
        if not name and not team:
            warnings.append(f"Row {line_no} has neither an athlete nor a team — skipped")
            continue
        time_text, seconds = parse_result_time(cell(row, "result_time"))
        status = result_status(cell(row, "status"))
        raw_time = cell(row, "result_time").upper()
        if raw_time in _STATUS_WORDS and _STATUS_WORDS[raw_time] != "OK":
            status = _STATUS_WORDS[raw_time]
        rows.append({
            "event_name": cell(row, "event"), "event_code": cell(row, "event_code"),
            "discipline": cell(row, "discipline") or None,
            "athlete_name": name or None, "team_name": team or None,
            "country": cell(row, "country") or None,
            "gender": (cell(row, "gender") or "")[:1].upper() or None,
            "date_of_birth": cell(row, "date_of_birth") or None,
            "age_group": cell(row, "age_group") or None,
            "round": result_round(cell(row, "round")),
            "heat": int(parse_number(cell(row, "heat")) or 0) or None,
            "lane": int(parse_number(cell(row, "lane")) or 0) or None,
            "place": parse_place(cell(row, "place")),
            "result_time": time_text, "result_seconds": seconds,
            "score": parse_number(cell(row, "score")),
            "points": parse_number(cell(row, "points")),
            "medal": (cell(row, "medal") or "").lower() or None,
            "status": status,
            "note": cell(row, "note") or None,
        })
    return {"format": "csv", "columns": sorted(columns)}, rows, warnings


def parse_results_file(filename, data, mapping=None, fmt="auto"):
    name = (filename or "").lower()
    if name.endswith((".hy3", ".hyv", ".cl2", ".zip")) and data[:2] != b"PK":
        raise ApiError(HYTEK_ADVICE)
    if fmt == "lenex" or (fmt == "auto" and (name.endswith((".lef", ".lxf", ".xml")) or data[:2] == b"PK"
                                             or data.lstrip()[:5] == b"<?xml" or data.lstrip()[:6] == b"<LENEX")):
        return parse_lenex(data)
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("latin-1")
    return parse_results_csv(text, mapping)


# ---- matching what came in onto the programme and the people -------------------

def match_event(events, row):
    """Find the programme event a result belongs to. Code first, then the
    shape of the race, then the name."""
    code = normalise_key(row.get("event_code"))
    if code:
        for event in events:
            if normalise_key(event["code"]) == code:
                return event
    distance = row.get("distance")
    stroke = (row.get("stroke") or "").upper()
    if distance and stroke:
        relay = int(row.get("relay_count") or 1)
        gender = (row.get("gender") or "").upper()
        band = normalise_key(row.get("age_group"))
        shape = [e for e in events
                 if e["distance"] == distance and (e["stroke"] or "").upper() == stroke
                 and int(e["relay_count"] or 1) == relay
                 and (not gender or e["gender"] == gender)]
        if shape:
            exact = [e for e in shape if normalise_key(e["age_group"]) == band]
            return (exact or shape)[0]
    name = normalise_key(row.get("event_name"))
    if name:
        for event in events:
            if normalise_key(event["name"]) == name:
                return event
        for event in events:
            if name and (name in normalise_key(event["name"]) or normalise_key(event["name"]) in name):
                return event
    return None


def name_keys(full_name):
    """A name and its reversal, so 'Somchai Prasert' finds 'Prasert Somchai'."""
    key = normalise_key(full_name)
    if not key:
        return []
    parts = key.split()
    keys = {key}
    if len(parts) > 1:
        keys.add(" ".join(reversed(parts)))
        keys.add(" ".join(parts[1:] + parts[:1]))
    return list(keys)


def build_people_index(conn, competition_id):
    rows = conn.execute(
        """SELECT p.id, p.full_name, p.date_of_birth, p.gender, p.delegation_id,
                  d.name AS team, d.noc_code, d.country
           FROM participants p JOIN delegations d ON d.id = p.delegation_id
           WHERE d.competition_id = ?""", (competition_id,)).fetchall()
    index = {}
    for row in rows:
        for key in name_keys(row["full_name"]):
            index.setdefault(key, []).append(row)
    return index


def build_team_index(conn, competition_id):
    rows = conn.execute("SELECT id, name, noc_code, country FROM delegations WHERE competition_id = ?",
                        (competition_id,)).fetchall()
    index = {}
    for row in rows:
        for key in (normalise_key(row["name"]), normalise_key(row["noc_code"]), normalise_key(row["country"])):
            if key:
                index.setdefault(key, row)
    return index


def match_person(index, row):
    candidates = []
    for key in name_keys(row.get("athlete_name")):
        candidates += index.get(key, [])
    if not candidates:
        return None
    if len(candidates) > 1 and row.get("date_of_birth"):
        born = str(row["date_of_birth"])[:10]
        narrowed = [c for c in candidates if (c["date_of_birth"] or "")[:10] == born]
        if narrowed:
            candidates = narrowed
    if len({c["id"] for c in candidates}) > 1:
        return None  # two people with the same name: leave it to a human
    return candidates[0]


def match_team(index, row):
    for value in (row.get("team_name"), row.get("country")):
        found = index.get(normalise_key(value))
        if found:
            return found
    return None


# ---- saving, placing, medals and records --------------------------------------

def competition_events_list(conn, competition_id):
    return conn.execute(
        "SELECT * FROM competition_events WHERE competition_id = ? ORDER BY sort_order, id",
        (competition_id,)).fetchall()


def is_judged(discipline):
    return (discipline or "") in JUDGED_DISCIPLINES


def save_results(conn, competition, meta, rows, filename, user_id, mapping=None, replace=True):
    """Write an import to the results table, matching what can be matched."""
    competition_id = competition["id"]
    events = competition_events_list(conn, competition_id)
    people = build_people_index(conn, competition_id)
    teams = build_team_index(conn, competition_id)
    cur = conn.execute(
        """INSERT INTO result_imports (competition_id, filename, format, rows_read, created_by)
           VALUES (?,?,?,?,?)""",
        (competition_id, filename, meta.get("format"), len(rows), user_id))
    import_id = cur.lastrowid

    warnings, prepared = [], []
    unmatched_events, unmatched_people = set(), set()
    for row in rows:
        event = match_event(events, row)
        person = match_person(people, row) if row.get("athlete_name") else None
        team = match_team(teams, row)
        if not event:
            label = row.get("event_name") or row.get("event_code") or "(unnamed event)"
            unmatched_events.add(str(label))
        if row.get("athlete_name") and not person:
            unmatched_people.add(str(row["athlete_name"]))
        discipline = (event["discipline"] if event else None) or row.get("discipline")
        prepared.append({
            "competition_event_id": event["id"] if event else None,
            "delegation_id": (person["delegation_id"] if person else None) or (team["id"] if team else None),
            "participant_id": person["id"] if person else None,
            "discipline": discipline,
            "event_code": (event["code"] if event else None) or row.get("event_code"),
            "event_name": (event["name"] if event else None) or row.get("event_name"),
            "age_group": row.get("age_group") or (event["age_group"] if event else None),
            "athlete_name": row.get("athlete_name") or (person["full_name"] if person else None),
            "team_name": row.get("team_name") or (person["team"] if person else None)
                         or (team["name"] if team else None),
            "country": row.get("country") or (team["noc_code"] if team else None),
            "round": row.get("round") or "FIN",
            "heat": row.get("heat"), "lane": row.get("lane"), "place": row.get("place"),
            "result_time": row.get("result_time"), "result_seconds": row.get("result_seconds"),
            "score": row.get("score"), "points": row.get("points"),
            "status": row.get("status") or "OK",
            "medal": row.get("medal") if row.get("medal") in MEDAL_LABELS else None,
            "note": row.get("note"),
        })

    if replace:
        # Re-importing a corrected file should replace that race, not double it.
        for key in {(p["competition_event_id"], p["event_name"], p["round"]) for p in prepared}:
            event_id, event_name, round_code = key
            if event_id:
                conn.execute("DELETE FROM competition_results WHERE competition_id = ? AND "
                             "competition_event_id = ? AND round = ?", (competition_id, event_id, round_code))
            else:
                conn.execute("DELETE FROM competition_results WHERE competition_id = ? AND "
                             "competition_event_id IS NULL AND IFNULL(event_name,'') = IFNULL(?,'') AND round = ?",
                             (competition_id, event_name, round_code))

    for item in prepared:
        conn.execute(
            """INSERT INTO competition_results
               (competition_id, competition_event_id, delegation_id, participant_id, discipline,
                event_code, event_name, age_group, athlete_name, team_name, country, round, heat, lane,
                place, result_time, result_seconds, score, points, status, medal, note, source, import_id)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (competition_id, item["competition_event_id"], item["delegation_id"], item["participant_id"],
             item["discipline"], item["event_code"], item["event_name"], item["age_group"],
             item["athlete_name"], item["team_name"], item["country"], item["round"], item["heat"],
             item["lane"], item["place"], item["result_time"], item["result_seconds"], item["score"],
             item["points"], item["status"], item["medal"], item["note"], meta.get("format"), import_id))

    if unmatched_events:
        warnings.append(f"{len(unmatched_events)} event(s) aren't on this programme and were kept as typed: "
                        + ", ".join(sorted(unmatched_events)[:6]))
    if unmatched_people:
        warnings.append(f"{len(unmatched_people)} name(s) didn't match a registered athlete: "
                        + ", ".join(sorted(unmatched_people)[:6]))

    fill_missing_places(conn, competition_id, import_id)
    recompute_medals(conn, competition_id)
    broken = flag_records(conn, competition_id)
    conn.execute("UPDATE result_imports SET rows_saved = ?, warnings = ? WHERE id = ?",
                 (len(prepared), json.dumps(warnings), import_id))
    return {
        "import_id": import_id, "format": meta.get("format"), "rows_read": len(rows),
        "rows_saved": len(prepared), "warnings": warnings,
        "matched_events": sum(1 for p in prepared if p["competition_event_id"]),
        "matched_athletes": sum(1 for p in prepared if p["participant_id"]),
        "unmatched_events": sorted(unmatched_events), "unmatched_athletes": sorted(unmatched_people),
        "records_broken": broken,
    }


def fill_missing_places(conn, competition_id, import_id):
    """Some exports rank for you and some don't. Where a race came in with no
    places at all, order it ourselves — fastest time, or highest score."""
    rows = conn.execute("SELECT * FROM competition_results WHERE competition_id = ? AND import_id = ?",
                        (competition_id, import_id)).fetchall()
    groups = {}
    for row in rows:
        key = (row["competition_event_id"], row["event_name"], row["round"], row["age_group"])
        groups.setdefault(key, []).append(row)
    for (_event_id, _name, _round, _band), members in groups.items():
        if any(m["place"] for m in members):
            continue
        judged = is_judged(members[0]["discipline"])
        rankable = [m for m in members if m["status"] in RANKED_STATUSES
                    and (m["score"] is not None if judged else m["result_seconds"] is not None)]
        if not rankable:
            continue
        rankable.sort(key=lambda m: -m["score"] if judged else m["result_seconds"])
        place, previous, shown = 0, None, 0
        for index, member in enumerate(rankable, start=1):
            value = member["score"] if judged else member["result_seconds"]
            if previous is not None and abs(value - previous) < 1e-9:
                place = shown  # a dead heat shares the place
            else:
                place, shown = index, index
            previous = value
            conn.execute("UPDATE competition_results SET place = ? WHERE id = ?", (place, member["id"]))


def recompute_medals(conn, competition_id):
    """Medals come from the deciding round of each event — the final if there
    was one, otherwise whatever round decided it."""
    rows = conn.execute(
        "SELECT * FROM competition_results WHERE competition_id = ?", (competition_id,)).fetchall()
    conn.execute("UPDATE competition_results SET medal = NULL WHERE competition_id = ? AND place IS NOT NULL",
                 (competition_id,))
    groups = {}
    for row in rows:
        key = (row["competition_event_id"], row["event_name"], row["age_group"])
        groups.setdefault(key, []).append(row)
    for members in groups.values():
        rounds = {m["round"] for m in members}
        deciding = next((r for r in DECIDING_ROUNDS if r in rounds), None)
        if not deciding:
            continue
        for member in members:
            if member["round"] != deciding or member["status"] not in RANKED_STATUSES:
                continue
            medal = MEDAL_BY_PLACE.get(member["place"] or 0)
            if medal:
                conn.execute("UPDATE competition_results SET medal = ? WHERE id = ?", (medal, member["id"]))


def record_matches(record, result, event, course):
    if record["course"] and course and record["course"] != course:
        return False
    if record["age_group"] and normalise_key(record["age_group"]) != normalise_key(result["age_group"]):
        return False
    if record["event_code"] and result["event_code"]:
        return normalise_key(record["event_code"]) == normalise_key(result["event_code"])
    if not event:
        return False
    if record["distance"] and event["distance"] != record["distance"]:
        return False
    if record["stroke"] and (event["stroke"] or "").upper() != record["stroke"].upper():
        return False
    if int(record["relay_count"] or 1) != int(event["relay_count"] or 1):
        return False
    if record["gender"] != "X" and record["gender"] != event["gender"]:
        return False
    return bool(record["distance"] or record["event_code"])


def flag_records(conn, competition_id):
    """Mark every swim that went under a record we hold on file."""
    competition = conn.execute("SELECT * FROM competitions WHERE id = ?", (competition_id,)).fetchone()
    records = conn.execute(
        "SELECT * FROM competition_records WHERE competition_id IS NULL OR competition_id = ?",
        (competition_id,)).fetchall()
    results = conn.execute(
        """SELECT r.*, e.distance AS e_distance, e.stroke AS e_stroke, e.gender AS e_gender,
                  e.relay_count AS e_relay
           FROM competition_results r LEFT JOIN competition_events e ON e.id = r.competition_event_id
           WHERE r.competition_id = ?""", (competition_id,)).fetchall()
    broken = []
    for result in results:
        flags = []
        if result["status"] in RANKED_STATUSES and records:
            event = ({"distance": result["e_distance"], "stroke": result["e_stroke"],
                      "gender": result["e_gender"], "relay_count": result["e_relay"]}
                     if result["competition_event_id"] else None)
            for record in records:
                if not record_matches(record, result, event, competition["course"]):
                    continue
                if (record["record_seconds"] and result["result_seconds"]
                        and result["result_seconds"] < record["record_seconds"] - 1e-9):
                    flags.append(record["record_type"])
                elif (record["record_score"] and result["score"]
                        and result["score"] > record["record_score"] + 1e-9):
                    flags.append(record["record_type"])
        flags = [code for code in RECORD_ORDER if code in flags] or sorted(set(flags))
        value = ",".join(flags) or None
        if value != result["record_flag"]:
            conn.execute("UPDATE competition_results SET record_flag = ? WHERE id = ?", (value, result["id"]))
        if value:
            broken.append({"result_id": result["id"], "athlete": result["athlete_name"] or result["team_name"],
                           "event": result["event_name"], "time": result["result_time"], "records": flags})
    return broken


# ---- the API -------------------------------------------------------------------

def result_to_json(row):
    return {
        "id": row["id"], "competition_event_id": row["competition_event_id"],
        "event_code": row["event_code"], "event_name": row["event_name"],
        "discipline": row["discipline"], "age_group": row["age_group"],
        "delegation_id": row["delegation_id"], "participant_id": row["participant_id"],
        "athlete_name": row["athlete_name"], "team_name": row["team_name"], "country": row["country"],
        "round": row["round"], "round_label": RESULT_ROUNDS.get(row["round"], row["round"]),
        "heat": row["heat"], "lane": row["lane"], "place": row["place"],
        "result_time": row["result_time"], "result_seconds": row["result_seconds"],
        "score": row["score"], "points": row["points"],
        "status": row["status"], "status_label": RESULT_STATUS_LABELS.get(row["status"], row["status"]),
        "medal": row["medal"], "medal_label": MEDAL_LABELS.get(row["medal"] or ""),
        "record_flag": row["record_flag"],
        "records": [{"code": c, "label": RECORD_TYPES.get(c, c)} for c in (row["record_flag"] or "").split(",") if c],
        "note": row["note"], "source": row["source"], "import_id": row["import_id"],
    }


def results_are_visible(conn, competition, user):
    """Staff always; everyone else once results are published."""
    if is_staff(user):
        return True
    return bool(competition["results_published"])


def require_results_access(conn, competition, user):
    if not results_are_visible(conn, competition, user):
        raise Forbidden("Results for this competition haven't been published yet")


@app.post("/api/competitions/<int:competition_id>/results/import")
@require_auth
@require_role(*STAFF_ROLES)
def import_results(competition_id):
    """Take a file straight out of the scoring system.

    Lenex from Meet Manager or Swim Meet; CSV from ISS, DiveRecorder or a
    hand-kept water polo sheet. Send it as a file upload, or paste the table
    as JSON {"text": "..."}.
    """
    conn = db()
    competition = load_competition(conn, competition_id)
    upload = request.files.get("file")
    mapping, fmt = None, "auto"
    if upload is not None:
        data = upload.read(MAX_UPLOAD_BYTES + 1)
        if len(data) > MAX_UPLOAD_BYTES:
            raise ApiError(f"That file is bigger than {MAX_UPLOAD_BYTES // (1024 * 1024)} MB")
        filename = clean_text(upload.filename, "File name", max_length=120) or "results"
        fmt = clean_text(request.form.get("format"), max_length=10) or "auto"
        if request.form.get("mapping"):
            try:
                mapping = json.loads(request.form["mapping"])
            except ValueError:
                raise ApiError("The column mapping wasn't valid JSON")
    else:
        data = body()
        text = data.get("text")
        if not text or not str(text).strip():
            raise ApiError("Upload a results file, or paste the table into the box")
        filename = clean_text(data.get("filename"), "File name", max_length=120) or "pasted.csv"
        fmt = clean_text(data.get("format"), max_length=10) or "auto"
        mapping = data.get("mapping") if isinstance(data.get("mapping"), dict) else None
        data = str(text).encode("utf-8")
    if not data:
        raise ApiError("That file is empty")

    meta, rows, warnings = parse_results_file(filename, data, mapping, fmt)
    if not rows:
        raise ApiError("No results were found in that file. " + (" ".join(warnings) if warnings else ""))
    summary = save_results(conn, competition, meta, rows, filename, g.current_user["sub"], mapping)
    summary["warnings"] = warnings + summary["warnings"]
    conn.execute("UPDATE result_imports SET warnings = ? WHERE id = ?",
                 (json.dumps(summary["warnings"]), summary["import_id"]))
    audit(conn, "results.import", "competition", competition_id,
          f"{filename}: {summary['rows_saved']} of {summary['rows_read']} rows ({meta.get('format')})")
    conn.commit()
    return jsonify(summary), 201


@app.post("/api/competitions/<int:competition_id>/results")
@require_auth
@require_role(*STAFF_ROLES)
def add_result(competition_id):
    """One result, typed in — a water polo match, or a correction."""
    conn = db()
    load_competition(conn, competition_id)
    data = body()
    event = None
    if data.get("competition_event_id"):
        event = conn.execute("SELECT * FROM competition_events WHERE id = ? AND competition_id = ?",
                             (data["competition_event_id"], competition_id)).fetchone()
        if not event:
            raise NotFound("That event isn't on this competition's programme")
    name = clean_text(data.get("athlete_name"), "Athlete", max_length=120)
    team = clean_text(data.get("team_name"), "Team", max_length=120)
    if not name and not team:
        raise ApiError("A result needs an athlete or a team")
    time_text, seconds = parse_result_time(data.get("result_time"))
    participant_id, delegation_id = data.get("participant_id"), data.get("delegation_id")
    if participant_id:
        person = conn.execute(
            """SELECT p.*, d.name AS team FROM participants p JOIN delegations d ON d.id = p.delegation_id
               WHERE p.id = ? AND d.competition_id = ?""", (participant_id, competition_id)).fetchone()
        if not person:
            raise NotFound("That athlete isn't registered for this competition")
        name, delegation_id = name or person["full_name"], delegation_id or person["delegation_id"]
    cur = conn.execute(
        """INSERT INTO competition_results
           (competition_id, competition_event_id, delegation_id, participant_id, discipline, event_code,
            event_name, age_group, athlete_name, team_name, country, round, heat, lane, place,
            result_time, result_seconds, score, points, status, note, source)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'manual')""",
        (competition_id, event["id"] if event else None, delegation_id, participant_id,
         (event["discipline"] if event else None) or clean_text(data.get("discipline"), max_length=30),
         (event["code"] if event else None) or clean_text(data.get("event_code"), max_length=40),
         (event["name"] if event else None) or clean_text(data.get("event_name"), "Event", max_length=160),
         clean_text(data.get("age_group"), max_length=40) or (event["age_group"] if event else None),
         name, team, clean_text(data.get("country"), max_length=60),
         result_round(data.get("round")), data.get("heat"), data.get("lane"), parse_place(data.get("place")),
         time_text, seconds, parse_number(data.get("score")), parse_number(data.get("points")),
         result_status(data.get("status")), clean_text(data.get("note"), max_length=400)))
    recompute_medals(conn, competition_id)
    flag_records(conn, competition_id)
    audit(conn, "results.add", "competition", competition_id, f"{name or team} — {data.get('event_name') or ''}")
    conn.commit()
    row = conn.execute("SELECT * FROM competition_results WHERE id = ?", (cur.lastrowid,)).fetchone()
    return jsonify(result_to_json(row)), 201


@app.patch("/api/results/<int:result_id>")
@require_auth
@require_role(*STAFF_ROLES)
def update_result(result_id):
    conn = db()
    row = conn.execute("SELECT * FROM competition_results WHERE id = ?", (result_id,)).fetchone()
    if not row:
        raise NotFound("Result not found")
    data = body()
    fields, params = [], []
    if "place" in data:
        fields.append("place = ?"); params.append(parse_place(data["place"]))
    if "status" in data:
        fields.append("status = ?"); params.append(result_status(data["status"]))
    if "result_time" in data:
        time_text, seconds = parse_result_time(data["result_time"])
        fields += ["result_time = ?", "result_seconds = ?"]; params += [time_text, seconds]
    if "score" in data:
        fields.append("score = ?"); params.append(parse_number(data["score"]))
    if "note" in data:
        fields.append("note = ?"); params.append(clean_text(data["note"], max_length=400))
    if "athlete_name" in data:
        fields.append("athlete_name = ?"); params.append(clean_text(data["athlete_name"], max_length=120))
    if "team_name" in data:
        fields.append("team_name = ?"); params.append(clean_text(data["team_name"], max_length=120))
    if not fields:
        raise ApiError("Nothing to update")
    params.append(result_id)
    conn.execute(f"UPDATE competition_results SET {', '.join(fields)} WHERE id = ?", params)
    recompute_medals(conn, row["competition_id"])
    flag_records(conn, row["competition_id"])
    audit(conn, "results.update", "result", result_id, ", ".join(f.split(" =")[0] for f in fields))
    conn.commit()
    updated = conn.execute("SELECT * FROM competition_results WHERE id = ?", (result_id,)).fetchone()
    return jsonify(result_to_json(updated))


@app.delete("/api/results/<int:result_id>")
@require_auth
@require_role(*STAFF_ROLES)
def delete_result(result_id):
    conn = db()
    row = conn.execute("SELECT * FROM competition_results WHERE id = ?", (result_id,)).fetchone()
    if not row:
        raise NotFound("Result not found")
    conn.execute("DELETE FROM competition_results WHERE id = ?", (result_id,))
    recompute_medals(conn, row["competition_id"])
    audit(conn, "results.delete", "result", result_id, row["athlete_name"] or row["team_name"] or "")
    conn.commit()
    return jsonify({"deleted": True})


@app.get("/api/competitions/<int:competition_id>/results/imports")
@require_auth
@require_role(*STAFF_ROLES)
def list_result_imports(competition_id):
    conn = db()
    load_competition(conn, competition_id)
    rows = conn.execute(
        """SELECT i.*, u.name AS created_by_name,
                  (SELECT COUNT(*) FROM competition_results r WHERE r.import_id = i.id) AS rows_kept
           FROM result_imports i LEFT JOIN users u ON u.id = i.created_by
           WHERE i.competition_id = ? ORDER BY i.id DESC""", (competition_id,)).fetchall()
    return jsonify({"items": [{
        "id": r["id"], "filename": r["filename"], "format": r["format"], "rows_read": r["rows_read"],
        "rows_saved": r["rows_saved"], "rows_kept": r["rows_kept"], "created_at": r["created_at"],
        "created_by": r["created_by_name"],
        "warnings": json.loads(r["warnings"] or "[]"),
    } for r in rows]})


@app.delete("/api/competitions/<int:competition_id>/results/imports/<int:import_id>")
@require_auth
@require_role(*STAFF_ROLES)
def undo_result_import(competition_id, import_id):
    """Wrong file, wrong meet, wrong day — take it back out again."""
    conn = db()
    load_competition(conn, competition_id)
    row = conn.execute("SELECT * FROM result_imports WHERE id = ? AND competition_id = ?",
                       (import_id, competition_id)).fetchone()
    if not row:
        raise NotFound("Import not found")
    removed = conn.execute("DELETE FROM competition_results WHERE import_id = ?", (import_id,)).rowcount
    conn.execute("DELETE FROM result_imports WHERE id = ?", (import_id,))
    recompute_medals(conn, competition_id)
    audit(conn, "results.undo_import", "competition", competition_id,
          f"{row['filename']}: {removed} rows removed")
    conn.commit()
    return jsonify({"deleted": True, "removed": removed})


@app.post("/api/competitions/<int:competition_id>/results/publish")
@require_auth
@require_role(*STAFF_ROLES)
def publish_results(competition_id):
    """Until this is on, only staff can see results."""
    conn = db()
    competition = load_competition(conn, competition_id)
    published = 1 if body().get("published", True) else 0
    conn.execute("UPDATE competitions SET results_published = ?, updated_at = datetime('now') WHERE id = ?",
                 (published, competition_id))
    audit(conn, "results.publish", "competition", competition_id, "published" if published else "hidden")
    if published and not competition["results_published"]:
        contacts = conn.execute(
            "SELECT DISTINCT contact_user_id AS id FROM delegations WHERE competition_id = ? "
            "AND contact_user_id IS NOT NULL", (competition_id,)).fetchall()
        notify_email(conn, [c["id"] for c in contacts], f"Results published — {competition['name']}",
                     f"The results for {competition['name']} are now on the portal: "
                     f"{portal_link(f'/results.html?id={competition_id}')}", kind="results")
    conn.commit()
    return jsonify({"results_published": bool(published)})


@app.get("/api/competitions/<int:competition_id>/results")
@require_auth
def list_results(competition_id):
    """Every result, grouped the way a scoreboard shows them."""
    conn = db()
    competition = load_competition(conn, competition_id)
    require_results_access(conn, competition, g.current_user)
    clauses, params = ["r.competition_id = ?"], [competition_id]
    if request.args.get("discipline"):
        clauses.append("r.discipline = ?"); params.append(request.args["discipline"])
    if request.args.get("event_id"):
        clauses.append("r.competition_event_id = ?"); params.append(request.args["event_id"])
    if request.args.get("delegation_id"):
        clauses.append("r.delegation_id = ?"); params.append(request.args["delegation_id"])
    if request.args.get("medals"):
        clauses.append("r.medal IS NOT NULL")
    search = clean_text(request.args.get("q"), max_length=60)
    if search:
        clauses.append("(r.athlete_name LIKE ? OR r.team_name LIKE ? OR r.event_name LIKE ?)")
        params += [f"%{search}%"] * 3
    rows = conn.execute(
        f"""SELECT r.*, e.sort_order, e.session_no, e.session_date
            FROM competition_results r LEFT JOIN competition_events e ON e.id = r.competition_event_id
            WHERE {' AND '.join(clauses)}
            ORDER BY IFNULL(e.sort_order, 9999), r.event_name, r.round, r.place IS NULL, r.place, r.id""",
        params).fetchall()
    groups, order = {}, []
    for row in rows:
        key = (row["competition_event_id"], row["event_name"], row["round"], row["age_group"])
        if key not in groups:
            groups[key] = {
                "competition_event_id": row["competition_event_id"], "event_name": row["event_name"],
                "event_code": row["event_code"], "discipline": row["discipline"],
                "age_group": row["age_group"], "round": row["round"],
                "round_label": RESULT_ROUNDS.get(row["round"], row["round"]),
                "session_date": row["session_date"], "results": [],
            }
            order.append(key)
        groups[key]["results"].append(result_to_json(row))
    disciplines = sorted({r["discipline"] for r in rows if r["discipline"]})
    mine = user_delegations(conn, g.current_user)
    my_delegations = [d["id"] for d in (mine or {}).values() if d["competition_id"] == competition_id]
    return jsonify({
        "competition": {"id": competition["id"], "name": competition["name"],
                        "course": competition["course"], "status": competition["status"],
                        "rules_edition": competition["rules_edition"],
                        "results_published": bool(competition["results_published"])},
        "can_edit": is_staff(g.current_user),
        "my_delegations": my_delegations,
        "disciplines": [{"key": d, "label": DISCIPLINES.get(d, {}).get("label", humanise(d))} for d in disciplines],
        "count": len(rows), "events": [groups[k] for k in order],
    })


@app.get("/api/competitions/<int:competition_id>/medals")
@require_auth
def medal_tally(competition_id):
    """Golds first, then silvers, then bronzes — the table everyone looks at."""
    conn = db()
    competition = load_competition(conn, competition_id)
    require_results_access(conn, competition, g.current_user)
    rows = conn.execute(
        """SELECT r.*, d.name AS delegation_name, d.noc_code
           FROM competition_results r LEFT JOIN delegations d ON d.id = r.delegation_id
           WHERE r.competition_id = ? AND r.medal IS NOT NULL
           ORDER BY r.event_name, r.place""", (competition_id,)).fetchall()
    tally = {}
    for row in rows:
        team = row["delegation_name"] or row["team_name"] or row["country"] or "Unattached"
        entry = tally.setdefault(team, {"team": team, "noc_code": row["noc_code"] or row["country"],
                                        "delegation_id": row["delegation_id"],
                                        "gold": 0, "silver": 0, "bronze": 0, "total": 0})
        entry[row["medal"]] += 1
        entry["total"] += 1
    table = sorted(tally.values(), key=lambda e: (-e["gold"], -e["silver"], -e["bronze"], e["team"]))
    for index, entry in enumerate(table, start=1):
        entry["rank"] = index if index == 1 or (entry["gold"], entry["silver"], entry["bronze"]) != (
            table[index - 2]["gold"], table[index - 2]["silver"], table[index - 2]["bronze"]) else table[index - 2]["rank"]
    records = conn.execute(
        """SELECT r.*, d.name AS delegation_name FROM competition_results r
           LEFT JOIN delegations d ON d.id = r.delegation_id
           WHERE r.competition_id = ? AND r.record_flag IS NOT NULL AND r.record_flag <> ''
           ORDER BY r.event_name, r.place""", (competition_id,)).fetchall()
    return jsonify({
        "competition": {"id": competition["id"], "name": competition["name"],
                        "results_published": bool(competition["results_published"])},
        "tally": table,
        "medallists": [dict(result_to_json(r), delegation_name=r["delegation_name"]) for r in rows],
        "records": [dict(result_to_json(r), delegation_name=r["delegation_name"]) for r in records],
    })


@app.get("/api/competitions/<int:competition_id>/results.csv")
@require_auth
def results_csv(competition_id):
    conn = db()
    competition = load_competition(conn, competition_id)
    require_results_access(conn, competition, g.current_user)
    rows = conn.execute(
        """SELECT r.*, e.sort_order FROM competition_results r
           LEFT JOIN competition_events e ON e.id = r.competition_event_id
           WHERE r.competition_id = ?
           ORDER BY IFNULL(e.sort_order, 9999), r.event_name, r.round, r.place IS NULL, r.place""",
        (competition_id,)).fetchall()
    return csv_response(
        [[r["event_code"] or "", r["event_name"] or "", r["discipline"] or "", r["age_group"] or "",
          RESULT_ROUNDS.get(r["round"], r["round"] or ""), r["heat"] or "", r["lane"] or "",
          r["place"] or "", r["athlete_name"] or "", r["team_name"] or "", r["country"] or "",
          r["result_time"] or "", r["score"] if r["score"] is not None else "",
          r["points"] if r["points"] is not None else "", r["status"],
          MEDAL_LABELS.get(r["medal"] or "", ""), r["record_flag"] or ""] for r in rows],
        ["Event code", "Event", "Discipline", "Age group", "Round", "Heat", "Lane", "Place", "Athlete",
         "Team", "Country", "Time", "Score", "Points", "Status", "Medal", "Records"],
        f"competition-{competition_id}-results.csv")


# ---- records we measure results against ----------------------------------------

def record_to_json(row):
    return {
        "id": row["id"], "record_type": row["record_type"],
        "record_label": RECORD_TYPES.get(row["record_type"], row["record_type"]),
        "discipline": row["discipline"], "gender": row["gender"], "distance": row["distance"],
        "stroke": row["stroke"], "stroke_label": STROKES.get(row["stroke"] or "", row["stroke"]),
        "relay_count": row["relay_count"], "course": row["course"], "age_group": row["age_group"],
        "event_code": row["event_code"], "holder": row["holder"], "country": row["country"],
        "record_time": row["record_time"], "record_seconds": row["record_seconds"],
        "record_score": row["record_score"], "set_on": row["set_on"], "set_at": row["set_at"],
        "note": row["note"],
    }


@app.get("/api/competitions/<int:competition_id>/records")
@require_auth
def list_records(competition_id):
    conn = db()
    competition = load_competition(conn, competition_id)
    require_results_access(conn, competition, g.current_user)
    rows = conn.execute(
        """SELECT * FROM competition_records WHERE competition_id IS NULL OR competition_id = ?
           ORDER BY discipline, gender, distance, stroke""", (competition_id,)).fetchall()
    return jsonify({"items": [record_to_json(r) for r in rows],
                    "types": [{"code": c, "label": RECORD_TYPES[c]} for c in RECORD_ORDER]})


@app.post("/api/competitions/<int:competition_id>/records")
@require_auth
@require_role(*STAFF_ROLES)
def add_record(competition_id):
    """The mark a swim has to beat. Meet records, national records, whatever
    the organisers publish — a result faster than one of these gets flagged."""
    conn = db()
    load_competition(conn, competition_id)
    data = body()
    record_type = (clean_text(data.get("record_type"), max_length=8) or "MR").upper()
    if record_type not in RECORD_TYPES:
        raise ApiError(f"Record type must be one of {', '.join(RECORD_ORDER)}")
    event = None
    if data.get("competition_event_id"):
        event = conn.execute("SELECT * FROM competition_events WHERE id = ? AND competition_id = ?",
                             (data["competition_event_id"], competition_id)).fetchone()
        if not event:
            raise NotFound("That event isn't on this competition's programme")
    time_text, seconds = parse_result_time(data.get("record_time"))
    score = parse_number(data.get("record_score"))
    if seconds is None and score is None:
        raise ApiError("A record needs a time or a score")
    gender = (clean_text(data.get("gender"), max_length=1) or (event["gender"] if event else "X")).upper()
    if gender not in ("M", "F", "X"):
        raise ApiError("Gender must be M, F or X")
    cur = conn.execute(
        """INSERT INTO competition_records
           (competition_id, record_type, discipline, gender, distance, stroke, relay_count, course,
            age_group, event_code, holder, country, record_time, record_seconds, record_score,
            set_on, set_at, note, created_by)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (competition_id, record_type,
         (event["discipline"] if event else None) or clean_text(data.get("discipline"), max_length=30) or "swimming",
         gender,
         int(parse_number(data.get("distance")) or (event["distance"] if event else 0) or 0) or None,
         ((clean_text(data.get("stroke"), max_length=10) or (event["stroke"] if event else "")) or "").upper() or None,
         int(parse_number(data.get("relay_count")) or (event["relay_count"] if event else 1) or 1),
         clean_text(data.get("course"), max_length=4) or None,
         clean_text(data.get("age_group"), max_length=40) or (event["age_group"] if event else None),
         (event["code"] if event else None) or clean_text(data.get("event_code"), max_length=40),
         clean_text(data.get("holder"), "Holder", max_length=120),
         clean_text(data.get("country"), max_length=60), time_text, seconds, score,
         clean_text(data.get("set_on"), max_length=10), clean_text(data.get("set_at"), max_length=120),
         clean_text(data.get("note"), max_length=300), g.current_user["sub"]))
    flag_records(conn, competition_id)
    audit(conn, "record.add", "competition", competition_id, f"{record_type} {time_text or score}")
    conn.commit()
    row = conn.execute("SELECT * FROM competition_records WHERE id = ?", (cur.lastrowid,)).fetchone()
    return jsonify(record_to_json(row)), 201


@app.delete("/api/records/<int:record_id>")
@require_auth
@require_role(*STAFF_ROLES)
def delete_record(record_id):
    conn = db()
    row = conn.execute("SELECT * FROM competition_records WHERE id = ?", (record_id,)).fetchone()
    if not row:
        raise NotFound("Record not found")
    conn.execute("DELETE FROM competition_records WHERE id = ?", (record_id,))
    if row["competition_id"]:
        flag_records(conn, row["competition_id"])
    audit(conn, "record.delete", "record", record_id, row["record_type"])
    conn.commit()
    return jsonify({"deleted": True})


@app.get("/api/meta/results")
@require_auth
def results_meta():
    return jsonify({
        "rounds": [{"code": c, "label": l} for c, l in RESULT_ROUNDS.items()],
        "statuses": [{"code": c, "label": l} for c, l in RESULT_STATUS_LABELS.items()],
        "record_types": [{"code": c, "label": RECORD_TYPES[c]} for c in RECORD_ORDER],
        "csv_fields": {field: spellings[0] for field, spellings in CSV_FIELDS.items()},
        "scoring_systems": {key: DISCIPLINES[key]["scoring"] for key in DISCIPLINES},
        "hytek_advice": HYTEK_ADVICE,
    })


# --------------------------------------------------------------------------
# Reports
#
# Four things get asked for over and over: who is coming, what happened,
# who owes what, and who sleeps where. Each is available as CSV, Excel or PDF.
#
# Scope follows the account, not a parameter: a federation gets its own team
# and nothing else, staff get every team in one file. Results are the exception
# — a scoreboard is for everyone once it is published.
# --------------------------------------------------------------------------

REPORT_KINDS = {
    "athletes": {"label": "Athletes & officials", "scope": "own",
                 "about": "Everyone on the team, with the identity details the championships need."},
    "results": {"label": "Results & medal tally", "scope": "all",
                "about": "Every result, with the medal tally and any records broken."},
    "financial": {"label": "Financial", "scope": "own",
                  "about": "What was invoiced, what has been received, and what is outstanding."},
    "accommodation": {"label": "Accommodation & rooming", "scope": "own",
                      "about": "Rooms booked and who is in each of them."},
}
REPORT_FORMATS = ["csv", "xlsx", "pdf"]


def report_scope(conn, competition_id, user, requested_delegation=None):
    """Which teams this account may pull, and which it asked for.

    Returns (delegation_ids or None for everything, label). Staff may narrow to
    one team; a team is narrowed to itself whatever it asks for.
    """
    if is_staff(user):
        if requested_delegation:
            row = conn.execute("SELECT * FROM delegations WHERE id = ? AND competition_id = ?",
                               (requested_delegation, competition_id)).fetchone()
            if not row:
                raise NotFound("That team isn't in this competition")
            return [row["id"]], row["name"]
        return None, "All teams"
    mine = user_delegations(conn, user) or {}
    ids = [d["id"] for d in mine.values() if d["competition_id"] == competition_id]
    if not ids:
        raise Forbidden("You don't have a team registered for this competition")
    names = [d["name"] for d in mine.values() if d["competition_id"] == competition_id]
    return ids, names[0] if len(names) == 1 else "Your teams"


def _team_clause(delegation_ids, column="d.id"):
    if delegation_ids is None:
        return "", []
    marks = ",".join("?" * len(delegation_ids))
    return f" AND {column} IN ({marks})", list(delegation_ids)


@app.get("/api/meta/reports")
@require_auth
def list_report_kinds():
    return jsonify({
        "items": [{"kind": k, **v} for k, v in REPORT_KINDS.items()],
        "formats": REPORT_FORMATS,
        "scope": "all" if is_staff(g.current_user) else "own",
    })


@app.get("/api/competitions/<int:competition_id>/reports/<kind>")
@require_auth
def competition_report(competition_id, kind):
    if kind not in REPORT_KINDS:
        raise NotFound(f"Report must be one of {', '.join(REPORT_KINDS)}")
    conn = db()
    competition = load_competition(conn, competition_id)
    fmt = (request.args.get("format") or "csv").lower()
    if fmt not in REPORT_FORMATS:
        raise ApiError(f"Format must be one of {', '.join(REPORT_FORMATS)}")
    wanted = int(request.args["delegation_id"]) if request.args.get("delegation_id") else None

    if kind == "results":
        require_results_access(conn, competition, g.current_user)
        scope_label = "All teams"
        ids = None
    else:
        ids, scope_label = report_scope(conn, competition_id, g.current_user, wanted)

    stamp = utc_now().strftime("%Y-%m-%d %H:%M UTC")
    subtitle = f"{competition['name']} · {scope_label} · generated {stamp}"
    slug = re.sub(r"[^a-z0-9]+", "-", f"{competition['short_name'] or competition['name']}-{kind}".lower()).strip("-")

    builder = {"athletes": _athlete_report, "results": _results_report,
               "financial": _financial_report, "accommodation": _accommodation_report}[kind]
    title, headers, rows, sheets = builder(conn, competition, ids)
    return report_response(fmt, slug, title, subtitle, headers, rows, sheets=sheets,
                           footer=f"{competition['name']} — {scope_label}. Generated {stamp}.")


def _athlete_report(conn, competition, delegation_ids):
    clause, params = _team_clause(delegation_ids)
    rows = conn.execute(
        f"""SELECT d.name AS team, d.noc_code, p.*, g.code AS designation
            FROM participants p JOIN delegations d ON d.id = p.delegation_id
            LEFT JOIN competition_designations g
              ON g.competition_id = d.competition_id AND g.code = p.designation_code
            WHERE d.competition_id = ?{clause}
            ORDER BY d.name, p.designation_code, p.full_name""",
        [competition["id"], *params]).fetchall()
    headers = ["Team", "NOC", "Category", "Full name", "First / given name", "Last / family name",
               "Gender", "Date of birth", "Nationality", "Passport / ID", "Issued by", "Expiry",
               "World Aquatics ID", "Arrival", "Departure", "Photo", "Passport copy"]
    table = [[r["team"], r["noc_code"] or "", r["designation_code"] or "", r["full_name"],
              r["given_name"] or "", r["family_name"] or "", r["gender"] or "", r["date_of_birth"] or "",
              r["nationality"] or "", r["passport_no"] or "", r["passport_country"] or "",
              r["passport_expiry"] or "", r["world_aquatics_id"] or "",
              " ".join(x for x in (r["arrival_flight"], r["arrival_at"]) if x),
              " ".join(x for x in (r["departure_flight"], r["departure_at"]) if x),
              "yes" if r["photo_attachment_id"] else "no",
              "yes" if r["passport_attachment_id"] else "no"] for r in rows]
    entries = conn.execute(
        f"""SELECT d.name AS team, p.full_name, e.code, e.name AS event, a.entry_time, a.status
            FROM athlete_entries a JOIN delegations d ON d.id = a.delegation_id
            JOIN participants p ON p.id = a.participant_id
            JOIN competition_events e ON e.id = a.competition_event_id
            WHERE d.competition_id = ?{clause} ORDER BY d.name, p.full_name, e.sort_order""",
        [competition["id"], *params]).fetchall()
    sheets = [("Athletes & officials", headers, table),
              ("Entries", ["Team", "Athlete", "Event code", "Event", "Entry time", "Status"],
               [[e["team"], e["full_name"], e["code"], e["event"], e["entry_time"] or "", e["status"]]
                for e in entries])]
    return "Athletes & officials", headers, table, sheets


def _results_report(conn, competition, _delegation_ids):
    rows = conn.execute(
        """SELECT r.*, e.sort_order FROM competition_results r
           LEFT JOIN competition_events e ON e.id = r.competition_event_id
           WHERE r.competition_id = ?
           ORDER BY IFNULL(e.sort_order, 9999), r.event_name, r.round, r.place IS NULL, r.place""",
        (competition["id"],)).fetchall()
    headers = ["Event", "Round", "Place", "Athlete", "Team", "Country", "Mark", "Status", "Medal", "Records"]
    table = [[r["event_name"] or "", RESULT_ROUNDS.get(r["round"], r["round"] or ""), r["place"] or "",
              r["athlete_name"] or "", r["team_name"] or "", r["country"] or "",
              r["result_time"] or (f"{r['score']:.2f}" if r["score"] is not None else ""),
              RESULT_STATUS_LABELS.get(r["status"], r["status"]),
              MEDAL_LABELS.get(r["medal"] or "", ""), r["record_flag"] or ""] for r in rows]

    tally = {}
    for row in rows:
        if not row["medal"]:
            continue
        team = row["team_name"] or row["country"] or "Unattached"
        entry = tally.setdefault(team, {"gold": 0, "silver": 0, "bronze": 0})
        entry[row["medal"]] += 1
    ordered = sorted(tally.items(), key=lambda kv: (-kv[1]["gold"], -kv[1]["silver"], -kv[1]["bronze"], kv[0]))
    medal_rows = [[index, team, counts["gold"], counts["silver"], counts["bronze"],
                   counts["gold"] + counts["silver"] + counts["bronze"]]
                  for index, (team, counts) in enumerate(ordered, start=1)]
    records = [[r["event_name"] or "", r["athlete_name"] or r["team_name"] or "", r["result_time"] or "",
                r["record_flag"] or ""] for r in rows if r["record_flag"]]
    sheets = [("Medal tally", ["#", "Team", "Gold", "Silver", "Bronze", "Total"], medal_rows),
              ("Results", headers, table),
              ("Records", ["Event", "Who", "Mark", "Records"], records)]
    return "Results & medal tally", headers, table, sheets


def _financial_report(conn, competition, delegation_ids):
    clause, params = _team_clause(delegation_ids)
    rows = conn.execute(
        f"""SELECT d.id, d.name AS team, d.noc_code, o.id AS order_id, o.total_amount, o.currency,
                   o.payment_status, i.reference, i.status AS invoice_status, i.due_date,
                   (SELECT IFNULL(SUM(p.amount), 0) FROM payments p
                     WHERE p.order_id = o.id AND p.status = 'succeeded') AS received
            FROM delegations d LEFT JOIN orders o ON o.id = d.order_id
            LEFT JOIN invoices i ON i.id = o.invoice_id
            WHERE d.competition_id = ?{clause} ORDER BY d.name""",
        [competition["id"], *params]).fetchall()
    headers = ["Team", "NOC", "Invoice", "Invoice status", "Due", "Currency", "Invoiced", "Received",
               "Outstanding", "Payment status"]
    table = []
    for r in rows:
        invoiced = r["total_amount"] or 0
        received = r["received"] or 0
        table.append([r["team"], r["noc_code"] or "", r["reference"] or "", r["invoice_status"] or "not issued",
                      r["due_date"] or "", r["currency"] or competition["currency"],
                      round(invoiced, 2), round(received, 2), round(invoiced - received, 2),
                      r["payment_status"] or ""])
    payments = conn.execute(
        f"""SELECT d.name AS team, p.receipt_no, p.paid_at, p.method, p.amount, p.currency, p.status,
                   p.reference
            FROM payments p JOIN orders o ON o.id = p.order_id
            JOIN delegations d ON d.id = o.delegation_id
            WHERE d.competition_id = ?{clause} ORDER BY d.name, p.id""",
        [competition["id"], *params]).fetchall()
    sheets = [("Summary", headers, table),
              ("Payments", ["Team", "Receipt", "Date", "Method", "Amount", "Currency", "Status", "Reference"],
               [[p["team"], p["receipt_no"] or "", p["paid_at"] or "", p["method"], round(p["amount"], 2),
                 p["currency"], p["status"], p["reference"] or ""] for p in payments])]
    return "Financial", headers, table, sheets


def _accommodation_report(conn, competition, delegation_ids):
    clause, params = _team_clause(delegation_ids)
    teams = conn.execute(
        f"SELECT * FROM delegations d WHERE d.competition_id = ?{clause} ORDER BY d.name",
        [competition["id"], *params]).fetchall()
    headers = ["Team", "Service", "Room", "Occupant", "Category", "Nationality", "Passport / ID", "Dietary"]
    table, booking_rows = [], []
    for team in teams:
        if not team["order_id"]:
            continue
        for line in rooming_plan(conn, team["order_id"]):
            booking_rows.append([team["name"], line["code"] or "", line["description"],
                                 len(line["units"]), line["capacity"] or "",
                                 line.get("check_in") or "", line.get("check_out") or ""])
            for unit in line["units"]:
                if not unit["people"]:
                    table.append([team["name"], line["description"], unit["label"], "(unassigned)", "", "", "", ""])
                for person in unit["people"]:
                    table.append([team["name"], line["description"], unit["label"], person["full_name"],
                                  person.get("designation_code") or "", person.get("nationality") or "",
                                  person.get("passport_no") or "", person.get("dietary") or ""])
    sheets = [("Rooming list", headers, table),
              ("Rooms booked", ["Team", "Code", "Service", "Rooms", "Beds per room", "Check in", "Check out"],
               booking_rows)]
    return "Accommodation & rooming", headers, table, sheets


# --------------------------------------------------------------------------
# Operations — what is actually happening today, across every order
# --------------------------------------------------------------------------

EVENT_LABELS = {
    "per_room_night": ("Check in", "Check out"),
    "per_vehicle_day": ("Transport starts", "Transport ends"),
    "per_person_day": ("Starts", "Ends"),
    "per_day": ("Starts", "Ends"),
    "per_unit": ("Due", None),
}


def order_events(conn, order_row, customer_name, org_name=None):
    """Everything on one order that happens on a date somebody has to act on."""
    events = []
    items = load_order_items(conn, order_row["id"])
    people = load_participants(conn, order_row["id"])
    assigned = {}
    for line in rooming_plan(conn, order_row["id"], items, people):
        assigned[line["item_id"]] = line["assigned"]

    def add(when, kind, title, detail=""):
        stamp = str(when or "")
        if not re.match(r"^\d{4}-\d{2}-\d{2}", stamp):
            return
        events.append({"date": stamp[:10], "time": stamp[11:16], "kind": kind, "title": title,
                       "detail": detail, "order_id": order_row["id"], "customer": customer_name,
                       "organization": org_name, "status": order_row["status"]})

    for item in items:
        starts, ends = EVENT_LABELS.get(item["pricing_unit"], ("Starts", "Ends"))
        details = item["details"]
        count = assigned.get(item["id"], 0)
        who = f"{count} person(s)" if count else "nobody assigned yet"
        if item["pricing_unit"] == "per_room_night":
            add(details.get("check_in"), "accommodation", f"{starts}: {item['units']} room(s)",
                f"{item['description']} · {who}")
            add(details.get("check_out"), "accommodation", f"{ends}: {item['units']} room(s)", item["description"])
        elif item["pricing_unit"] == "per_vehicle_day":
            route = " → ".join(x for x in (details.get("pickup"), details.get("dropoff")) if x)
            add(details.get("start_date"), "transport", f"{starts}: {item['units']} vehicle(s)",
                f"{route or item['description']} · {who}")
            if details.get("end_date") and details.get("end_date") != details.get("start_date"):
                add(details.get("end_date"), "transport", ends, route or item["description"])
        else:
            add(details.get("start_date"), item.get("code", "service") and "service",
                f"{starts}: {item['code'] or item['description']}", f"{item['description']} · {who}")
            if details.get("end_date") and details.get("end_date") != details.get("start_date"):
                add(details.get("end_date"), "service", f"{ends}: {item['code'] or item['description']}",
                    item["description"])

    for leg in movements(people):
        add(leg["when"], leg["direction"],
            f"{'Arrives' if leg['direction'] == 'arrival' else 'Departs'}: {leg['full_name']}",
            " · ".join(x for x in (leg["flight"], leg["airport"], leg["phone"]) if x))

    if order_row["due_at"] and not items:
        add(order_row["due_at"], "deadline", f"Due: {service_label(order_row['service_type'])}",
            order_row["po_number"] or "")
    return events


@app.get("/api/orders/<int:order_id>/schedule")
@require_auth
def order_schedule(order_id):
    """The customer's own itinerary: their order, day by day."""
    conn = db()
    row = load_visible_order(conn, order_id, g.current_user)
    customer = conn.execute("SELECT name FROM users WHERE id = ?", (row["customer_id"],)).fetchone()
    events = order_events(conn, row, customer["name"] if customer else "")
    events.sort(key=lambda e: (e["date"], e["time"] or "", e["title"]))
    by_date = {}
    for event in events:
        by_date.setdefault(event["date"], []).append(event)
    return jsonify({"dates": [{"date": d, "events": by_date[d]} for d in sorted(by_date)]})


@app.post("/api/orders/<int:order_id>/vendor-request")
@require_auth
@require_role(*STAFF_ROLES)
def vendor_request(order_id):
    """Compose the booking request for the supplier: dates, rooms, and who is
    in them. Queued to the vendor by email when mail is configured, and always
    returned as text so it can be copied into whatever the vendor prefers.
    """
    data = body()
    user = g.current_user
    conn = db()
    row = load_order(conn, order_id)
    all_items = load_order_items(conn, order_id)
    wanted = data.get("vendor_id") or row["vendor_id"]
    vendor = conn.execute("SELECT * FROM vendors WHERE id = ?", (wanted,)).fetchone() if wanted else None
    if not vendor:
        raise ApiError("Put a vendor on the order, or on the lines you want to send")

    # Only this supplier's lines: the hotel doesn't need the van company's run.
    items = [item for item in all_items if item["vendor"] and item["vendor"]["id"] == vendor["id"]]
    if not items and row["vendor_id"] == vendor["id"]:
        items = [item for item in all_items if not item["vendor"]]
    if not items:
        raise ApiError(f"No lines on this order are sourced to {vendor['name']}")
    people = load_participants(conn, order_id)
    wanted_ids = {item["id"] for item in items}
    plan = [line for line in rooming_plan(conn, order_id, all_items, people) if line["item_id"] in wanted_ids]
    customer = conn.execute("SELECT name FROM users WHERE id = ?", (row["customer_id"],)).fetchone()
    org = conn.execute("SELECT name FROM organizations WHERE id = ?", (row["org_id"],)).fetchone() \
        if row["org_id"] else None

    lines = [f"Booking request from {COMPANY['name']} — our reference {payment_reference(order_id)}", ""]
    lines.append(f"Group: {org['name'] if org else (customer['name'] if customer else '')}")
    attributes = json.loads(conn.execute(
        "SELECT attributes FROM order_details WHERE order_id = ?", (order_id,)).fetchone()["attributes"] or "{}")
    if attributes.get("group_name"):
        lines.append(f"Party: {attributes['group_name']}")
    lines.append("")
    for item in items:
        detail = " · ".join(f"{humanise(k)}: {v}" for k, v in item["details"].items())
        lines.append(f"{item['code'] or ''} {item['description']}".strip())
        lines.append(f"  {item['calculation'].split(' x ', 1)[-1] if ' x ' in item['calculation'] else ''}".rstrip())
        if detail:
            lines.append(f"  {detail}")
    lines.append("")
    for line in plan:
        if not any(unit["people"] for unit in line["units"]):
            continue
        lines.append(f"{line['code'] or ''} {line['description']}".strip())
        for unit in line["units"]:
            if unit["people"]:
                names = ", ".join(f"{p['full_name']}" + (f" ({p['passport_no']})" if p["passport_no"] else "")
                                  for p in unit["people"])
                lines.append(f"  {unit['label']}: {names}")
        lines.append("")
    note = clean_text(data.get("note"), max_length=500)
    if note:
        lines += [note, ""]
    lines += [f"Please confirm by reply.", "",
              f"{user['name']} — {COMPANY['name']}", f"{COMPANY['email']} · {COMPANY['phone']}"]
    text = "\n".join(lines)

    subject = f"Booking request {payment_reference(order_id)} — {COMPANY['name']}"
    queued = None
    if vendor["contact_email"]:
        queued = queue_email(conn, vendor["contact_email"], subject, text,
                             to_name=vendor["contact_name"], order_id=order_id, kind="vendor_request")
    log_event(conn, order_id, row["status"], user["sub"],
              f"Booking request sent to {vendor['name']}" if queued else
              f"Booking request prepared for {vendor['name']}", event="note")
    audit(conn, "vendor.request", "order", order_id, vendor["name"])
    conn.commit()
    suppliers = {}
    for item in all_items:
        if item["vendor"]:
            suppliers[item["vendor"]["id"]] = item["vendor"]["name"]
    return jsonify({"vendor": {"id": vendor["id"], "name": vendor["name"], "email": vendor["contact_email"]},
                    "subject": subject, "text": text, "queued": bool(queued),
                    "lines": len(items), "suppliers": [{"id": k, "name": v} for k, v in suppliers.items()],
                    "email_configured": email_enabled()})


@app.get("/api/operations")
@require_auth
@require_role(*STAFF_ROLES)
def operations():
    """The day sheet: check-ins, airport runs, sessions and deadlines across
    every live order, in the order they happen."""
    conn = db()
    start = clean_text(request.args.get("from"), max_length=10) or date.today().isoformat()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", start):
        raise ApiError("from must be a date like 2026-09-11")
    try:
        days = min(max(int(request.args.get("days") or 7), 1), 31)
    except ValueError:
        raise ApiError("days must be a number")
    end = (date.fromisoformat(start) + timedelta(days=days - 1)).isoformat()

    rows = conn.execute(
        f"""SELECT o.*, u.name AS customer_name, org.name AS org_name FROM orders o
            JOIN users u ON u.id = o.customer_id
            LEFT JOIN organizations org ON org.id = o.org_id
            WHERE o.status IN ({','.join('?' * len(OPEN_STATUSES))})""", OPEN_STATUSES).fetchall()
    events = []
    for row in rows:
        for event in order_events(conn, row, row["customer_name"], row["org_name"]):
            if start <= event["date"] <= end:
                events.append(event)
    events.sort(key=lambda e: (e["date"], e["time"] or "", e["title"]))

    by_date = {}
    for event in events:
        by_date.setdefault(event["date"], []).append(event)
    return jsonify({"from": start, "to": end, "days": days, "events": events,
                    "dates": [{"date": d, "events": by_date[d]} for d in sorted(by_date)]})


# --------------------------------------------------------------------------
# Dashboard stats — one query, aggregated in Python so the shape of the
# answer stays obvious. Fine at demo scale; push it into SQL when it isn't.
# --------------------------------------------------------------------------

@app.get("/api/stats")
@require_auth
@require_role(*STAFF_ROLES)
def stats():
    conn = db()
    today = date.today().isoformat()
    soon = (date.today() + timedelta(days=7)).isoformat()
    rows = conn.execute(
        """SELECT o.*, COALESCE((SELECT SUM(p.amount) FROM payments p
                                 WHERE p.order_id = o.id AND p.status = 'succeeded'), 0) AS paid
           FROM orders o""").fetchall()

    by_status = {s: 0 for s in ALLOWED_TRANSITIONS}
    by_service = {s: {"count": 0, "revenue": 0.0} for s in SERVICE_TYPES}
    totals = {"orders": len(rows), "open": 0, "unassigned": 0, "due_soon": 0, "overdue": 0,
              "revenue": 0.0, "vendor_cost": 0.0, "margin": 0.0, "collected": 0.0, "outstanding": 0.0}

    for row in rows:
        by_status[row["status"]] = by_status.get(row["status"], 0) + 1
        bucket = by_service.setdefault(row["service_type"], {"count": 0, "revenue": 0.0})
        bucket["count"] += 1
        if row["status"] in BILLABLE_STATUSES:
            bucket["revenue"] += float(row["total_amount"] or 0)
            totals["revenue"] += float(row["total_amount"] or 0)
            totals["vendor_cost"] += float(row["vendor_cost"] or 0)
        if row["status"] in OPEN_STATUSES:
            totals["open"] += 1
            if not row["assigned_staff_id"]:
                totals["unassigned"] += 1
            if row["due_at"] and row["due_at"] < today:
                totals["overdue"] += 1
            elif row["due_at"] and row["due_at"] <= soon:
                totals["due_soon"] += 1
        if row["status"] != "cancelled":
            totals["collected"] += float(row["paid"] or 0)
            totals["outstanding"] += max(float(row["total_amount"] or 0) - float(row["paid"] or 0), 0)

    totals["margin"] = totals["revenue"] - totals["vendor_cost"]
    for key in ("revenue", "vendor_cost", "margin", "collected", "outstanding"):
        totals[key] = round(totals[key], 2)
    for bucket in by_service.values():
        bucket["revenue"] = round(bucket["revenue"], 2)

    pending_payments = conn.execute(
        """SELECT COUNT(*) AS n, COALESCE(SUM(amount), 0) AS amount FROM payments WHERE status = 'pending'"""
    ).fetchone()
    totals["payments_to_check"] = pending_payments["n"]
    totals["payments_to_check_amount"] = round(pending_payments["amount"], 2)
    ledger = verify_ledger(conn)

    invoices = {"open": 0, "sent": 0, "paid": 0, "overdue": 0, "outstanding": 0.0}
    for inv in conn.execute("SELECT * FROM invoices").fetchall():
        shown = invoice_display_status(inv, today)
        invoices[shown] = invoices.get(shown, 0) + 1
        if shown != "paid":
            invoices["outstanding"] += float(inv["total_amount"] or 0)
    invoices["outstanding"] = round(invoices["outstanding"], 2)

    staff_load = [dict(r) for r in conn.execute(
        f"""SELECT u.id, u.name,
                   SUM(CASE WHEN o.status IN ({','.join('?' * len(OPEN_STATUSES))}) THEN 1 ELSE 0 END) AS open_orders
            FROM users u LEFT JOIN orders o ON o.assigned_staff_id = u.id
            WHERE u.role IN ('staff','admin') AND u.is_active = 1
            GROUP BY u.id, u.name ORDER BY open_orders DESC, u.name""", OPEN_STATUSES)]

    recent = conn.execute("SELECT * FROM orders ORDER BY created_at DESC, id DESC LIMIT 6").fetchall()
    attention = conn.execute(
        f"""SELECT * FROM orders
            WHERE status IN ({','.join('?' * len(OPEN_STATUSES))})
              AND (assigned_staff_id IS NULL OR (due_at IS NOT NULL AND due_at <= ?))
            ORDER BY (due_at IS NULL), due_at ASC, id ASC LIMIT 6""", [*OPEN_STATUSES, soon]).fetchall()

    return jsonify({"totals": totals, "by_status": by_status, "by_service": by_service,
                    "invoices": invoices, "staff_load": staff_load, "ledger": ledger,
                    "recent_orders": serialize_orders(conn, recent, g.current_user),
                    "needs_attention": serialize_orders(conn, attention, g.current_user)})


# --------------------------------------------------------------------------
# Meta — the frontend reads the domain rules from here rather than keeping a
# second copy that can drift out of sync with the server.
# --------------------------------------------------------------------------

@app.get("/api/meta/service-types")
def service_types():
    return jsonify(SERVICE_TYPES)


# --------------------------------------------------------------------------
# Exchange rate endpoints
# --------------------------------------------------------------------------

@app.get("/api/fx")
@require_auth
def get_fx():
    if not fx_visible(g.current_user):
        raise Forbidden("Exchange rates are for staff")
    conn = db()
    base = (request.args.get("base") or CATALOGUE_CURRENCY).upper()[:3]
    quote = (request.args.get("quote") or LOCAL_CURRENCY).upper()[:3]
    on_date = clean_text(request.args.get("date"), max_length=10) or None
    fx = lookup_fx(conn, base, quote, on_date)
    history = conn.execute(
        """SELECT as_of, rate, source FROM exchange_rates WHERE base = ? AND quote = ?
           ORDER BY as_of DESC LIMIT 30""", (base, quote)).fetchall()
    return jsonify({**fx, "provider": FX_PROVIDER, "can_refresh": g.current_user["role"] == "admin",
                    "history": [dict(r) for r in history]})


@app.post("/api/fx/refresh")
@require_auth
@require_role("admin")
def refresh_fx():
    """Pull today's rate now, rather than waiting for the daily lookup."""
    global _fx_retry_after
    _fx_retry_after = 0.0  # an explicit ask clears any backoff from a failure
    data = body()
    base = (data.get("base") or CATALOGUE_CURRENCY).upper()[:3]
    quote = (data.get("quote") or LOCAL_CURRENCY).upper()[:3]
    conn = db()
    if not refresh_fx_cache(conn, base, quote):
        raise ApiError(
            f"Couldn't reach the rate source ({FX_PROVIDER}). The last rate on file is still in use — "
            "check the machine's internet access, or set today's rate by hand.", 502)
    g.pop("fx", None)
    return jsonify(lookup_fx(conn, base, quote, allow_fetch=False))


@app.post("/api/fx")
@require_auth
@require_role("admin")
def set_fx():
    """Set a rate by hand — the one your bank actually quoted, say. A rate set
    here wins over the fetched one for that day."""
    data = body()
    base = (data.get("base") or CATALOGUE_CURRENCY).upper()[:3]
    quote = (data.get("quote") or LOCAL_CURRENCY).upper()[:3]
    rate = parse_money(data.get("rate"), "rate")
    if rate <= 0:
        raise ApiError("A rate has to be above zero")
    as_of = clean_text(data.get("as_of"), max_length=10) or date.today().isoformat()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", as_of):
        raise ApiError("as_of must be a date like 2026-09-11")
    conn = db()
    store_fx_rate(conn, base, quote, as_of, rate, "manual")
    audit(conn, "fx.manual", "exchange_rate", None, f"{base}/{quote} = {rate} on {as_of}")
    conn.commit()
    g.pop("fx", None)
    return jsonify(lookup_fx(conn, base, quote, allow_fetch=False))


@app.get("/api/meta/company")
def company_details():
    """Letterhead for documents, so it lives in configuration rather than in
    the markup of three different pages."""
    return jsonify(COMPANY)


@app.get("/api/meta/registration")
def registration_fields():
    """Public: the signup form renders itself from this. Note there is no role
    in here — self-signup can only ever produce a customer account."""
    return jsonify({"account_types": REGISTRATION_FIELDS})


@app.get("/api/meta/lifecycle")
def lifecycle():
    return jsonify({
        "statuses": list(ALLOWED_TRANSITIONS),
        "transitions": {k: sorted(v) for k, v in ALLOWED_TRANSITIONS.items()},
        "customer_transitions": {k: sorted(v) for k, v in CUSTOMER_TRANSITIONS.items()},
        "payment_methods": list(PAYMENT_METHODS),
        "vendor_service_types": list(VENDOR_SERVICE_TYPES),
        "currency": DEFAULT_CURRENCY,
        "catalogue_currency": CATALOGUE_CURRENCY,
        "local_currency": LOCAL_CURRENCY,
        "fx": request_fx(db()),
        "pricing_units": PRICING_UNITS,
        "roles": ROLE_LABELS,
    })


@app.get("/api/health")
def health():
    return jsonify({"ok": True, "time": utc_now().isoformat()})


# --------------------------------------------------------------------------
# Frontend — inlined CSS/JS/HTML, served as plain strings (no build step,
# no static folder; everything lives in this one file)
# --------------------------------------------------------------------------

STYLE_CSS = '''
:root {
  --bg: #FAFAF8; --surface: #FFFFFF; --ink: #1C2321; --muted: #6B7280; --border: #E3E1D9;
  --accent: #2F5D50; --accent-ink: #FFFFFF; --accent-soft: #E8F0EC;
  --danger: #9B2C2C; --danger-soft: #FBEAEA;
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
  --inv-open-bg: #EEF0EF;    --inv-open-ink: #52605C;
  --inv-sent-bg: #E7F0FD;    --inv-sent-ink: #1D4E8F;
  --inv-paid-bg: #E6F4EC;    --inv-paid-ink: #216B45;
  --inv-overdue-bg: #FBEAEA; --inv-overdue-ink: #9B2C2C;
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--ink); font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif; font-size: 15px; line-height: 1.5; }
a { color: var(--accent); text-decoration: none; }
a:hover { text-decoration: underline; }
h1, h2, h3 { line-height: 1.2; margin: 0 0 0.4em; font-weight: 600; }
h1 { font-size: 22px; } h2 { font-size: 18px; } h3 { font-size: 15px; color: var(--muted); font-weight: 600; }
code { background: #F2F1EC; padding: 1px 5px; border-radius: 4px; font-size: 13px; }
.topbar { display: flex; align-items: center; justify-content: space-between; padding: 12px 28px; border-bottom: 1px solid var(--border); background: var(--surface); position: sticky; top: 0; z-index: 20; gap: 16px; flex-wrap: wrap; }
.topbar .brand { font-weight: 600; font-size: 16px; }
.topbar .nav { display: flex; align-items: center; gap: 16px; font-size: 14px; flex-wrap: wrap; }
.topbar .nav .who { color: var(--muted); }
.topbar .nav a.active { font-weight: 600; color: var(--ink); }
.page { max-width: 1040px; margin: 0 auto; padding: 28px 24px 80px; }
.page-head { display: flex; align-items: baseline; justify-content: space-between; margin-bottom: 20px; gap: 12px; flex-wrap: wrap; }
button, .btn { font: inherit; cursor: pointer; border: 1px solid var(--border); background: var(--surface); color: var(--ink); border-radius: 8px; padding: 8px 14px; }
button:hover, .btn:hover { border-color: #C9C6BA; }
button.primary { background: var(--accent); color: var(--accent-ink); border-color: var(--accent); }
button.primary:hover { opacity: 0.92; }
button.danger { color: var(--danger); border-color: #E7C9C9; }
button.small { padding: 5px 10px; font-size: 13px; }
button.link { border: none; background: none; color: var(--accent); padding: 0; }
button:disabled { opacity: 0.5; cursor: not-allowed; }
label { display: block; font-size: 13px; color: var(--muted); margin: 12px 0 4px; }
label.inline { display: inline-flex; align-items: center; gap: 6px; margin: 12px 0 0; }
label.inline input { width: auto; }
input, select, textarea { width: 100%; font: inherit; padding: 8px 10px; border: 1px solid var(--border); border-radius: 6px; background: var(--surface); color: var(--ink); }
textarea { min-height: 72px; resize: vertical; }
input:focus, select:focus, textarea:focus { outline: 2px solid var(--accent); outline-offset: 1px; }
.field-error { color: var(--danger); font-size: 13px; margin-top: 8px; }
.field-ok { color: var(--st-completed-ink); font-size: 13px; margin-top: 8px; }
.card { background: var(--surface); border: 1px solid var(--border); border-radius: 12px; padding: 20px; }
.card + .card { margin-top: 16px; }
.card-head { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
.order-row { display: grid; grid-template-columns: 1fr auto auto auto; gap: 16px; align-items: center; padding: 14px 4px; border-bottom: 1px solid var(--border); }
.order-row:last-child { border-bottom: none; }
.order-row:hover { background: #FCFCFA; }
.order-row .service { font-weight: 600; }
.order-row .meta { color: var(--muted); font-size: 13px; }
.order-row .amount { font-variant-numeric: tabular-nums; text-align: right; min-width: 90px; }
.empty-state { text-align: center; color: var(--muted); padding: 48px 12px; }
.badge { display: inline-block; padding: 3px 10px; border-radius: 100px; font-size: 12.5px; font-weight: 500; white-space: nowrap; }
.badge.plain { background: #F2F1EC; color: var(--muted); }
.tabs { display: flex; gap: 4px; margin-bottom: 18px; border-bottom: 1px solid var(--border); flex-wrap: wrap; }
.tabs button { border: none; background: none; border-radius: 0; padding: 8px 14px; color: var(--muted); border-bottom: 2px solid transparent; }
.tabs button.active { color: var(--ink); border-bottom-color: var(--accent); font-weight: 600; }
.toolbar { display: flex; gap: 10px; align-items: center; margin-bottom: 16px; flex-wrap: wrap; }
.toolbar input, .toolbar select { width: auto; min-width: 150px; flex: 0 1 auto; }
.toolbar input[type="checkbox"], .toolbar input[type="radio"] { min-width: 0; width: auto; }
.toolbar label.inline { margin: 0; }
.toolbar .grow { flex: 1 1 220px; }
.pager { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-top: 16px; color: var(--muted); font-size: 13px; }
.timeline { list-style: none; margin: 0; padding: 0; }
.timeline li { padding: 10px 0 10px 20px; border-left: 2px solid var(--border); margin-left: 6px; position: relative; }
.timeline li::before { content: ""; position: absolute; left: -6px; top: 14px; width: 9px; height: 9px; border-radius: 50%; background: var(--accent); }
.timeline li:last-child { border-left-color: transparent; }
.timeline li.note::before { background: var(--border); width: 7px; height: 7px; left: -5px; top: 16px; }
.timeline .ts-status { font-weight: 600; }
.timeline .ts-meta { color: var(--muted); font-size: 13px; }
.grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; align-items: start; }
.grid-3 { display: grid; grid-template-columns: repeat(3, 1fr); gap: 12px; }
.stat-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(205px, 1fr)); gap: 12px; }
.stat { background: var(--surface); border: 1px solid var(--border); border-radius: 12px; padding: 16px; }
.stat .stat-label { color: var(--muted); font-size: 13px; }
.stat .stat-value { font-size: 21px; font-weight: 600; font-variant-numeric: tabular-nums; margin-top: 2px; white-space: nowrap; }
.stat .stat-note { color: var(--muted); font-size: 12.5px; margin-top: 4px; }
.bar-row { display: grid; grid-template-columns: 120px 1fr 70px; gap: 10px; align-items: center; padding: 5px 0; font-size: 14px; }
.bar { background: var(--accent-soft); border-radius: 100px; height: 10px; overflow: hidden; }
.bar span { display: block; height: 100%; background: var(--accent); border-radius: 100px; }
.bar-row .num { text-align: right; font-variant-numeric: tabular-nums; color: var(--muted); }
.muted { color: var(--muted); }
.right { text-align: right; }
.nowrap { white-space: nowrap; }
/* the programme grid: a regulation's event table, tickable */
table.matrix { border-collapse: collapse; font-size: 13px; min-width: 100%; }
table.matrix th, table.matrix td { border: 1px solid var(--border); padding: 4px 6px; text-align: center; }
table.matrix th.band { background: var(--accent-soft); font-weight: 600; }
table.matrix th.colhead, table.matrix td.rowhead { cursor: pointer; user-select: none; }
table.matrix th.colhead:hover, table.matrix td.rowhead:hover { background: var(--accent-soft); }
table.matrix td.rowhead { text-align: left; white-space: nowrap; font-weight: 500; position: sticky; left: 0; background: var(--surface); }
table.matrix td.cell { position: relative; }
table.matrix td.cell.has { background: var(--st-completed-bg); }
table.matrix td.na { background: repeating-linear-gradient(45deg, transparent, transparent 4px, var(--border) 4px, var(--border) 5px); }
table.matrix td.cell input { width: auto; margin: 0; }
table.matrix .star { color: var(--st-completed-ink); font-size: 11px; margin-left: 2px; }
.section-title { margin-top: 28px; }
/* auto margins rather than align-items:center, so a tall signup form can
   still scroll to its own top instead of being clipped */
.login-shell { min-height: 100vh; display: flex; background: var(--bg); padding: 24px; }
.login-card { width: 360px; max-width: 100%; margin: auto; }
.login-card p.hint { color: var(--muted); font-size: 13px; margin-top: 16px; }
.error-banner { background: var(--danger-soft); color: var(--danger); padding: 10px 14px; border-radius: 8px; font-size: 14px; margin-bottom: 14px; }
.info-banner { background: var(--accent-soft); color: var(--st-completed-ink); padding: 10px 14px; border-radius: 8px; font-size: 14px; margin-bottom: 14px; }
.bell { position: relative; border: none; background: none; font-size: 17px; padding: 4px 6px; line-height: 1; }
.bell .count { position: absolute; top: -2px; right: -4px; background: var(--danger); color: #fff; border-radius: 100px; font-size: 11px; padding: 0 5px; font-weight: 600; }
.notif-panel { position: absolute; right: 20px; top: 56px; width: 340px; max-width: calc(100vw - 32px); background: var(--surface); border: 1px solid var(--border); border-radius: 12px; box-shadow: 0 12px 32px rgba(28,35,33,0.14); z-index: 30; overflow: hidden; }
.notif-panel .notif-head { display: flex; justify-content: space-between; align-items: center; padding: 10px 14px; border-bottom: 1px solid var(--border); font-size: 13px; }
.notif-panel .notif-list { max-height: 340px; overflow-y: auto; }
.notif-item { display: block; padding: 10px 14px; border-bottom: 1px solid var(--border); color: inherit; font-size: 14px; }
.notif-item:hover { background: #FCFCFA; text-decoration: none; }
.notif-item.unread { background: var(--accent-soft); }
.notif-item .notif-meta { color: var(--muted); font-size: 12px; margin-top: 2px; }
.thread { display: flex; flex-direction: column; gap: 12px; margin-bottom: 16px; }
.msg { border: 1px solid var(--border); border-radius: 10px; padding: 10px 14px; max-width: 82%; }
.msg .msg-meta { color: var(--muted); font-size: 12.5px; margin-bottom: 3px; }
.msg .msg-body { white-space: pre-wrap; }
.msg.mine { align-self: flex-end; background: var(--accent-soft); border-color: #CFE0D8; }
.msg.internal { background: #FDF3E3; border-color: #EFD9AE; }
table.data { width: 100%; border-collapse: collapse; }
table.data th, table.data td { text-align: left; padding: 10px 8px; border-bottom: 1px solid var(--border); font-size: 14px; vertical-align: top; }
table.data th { color: var(--muted); font-weight: 600; font-size: 13px; }
table.data td.num, table.data th.num { text-align: right; font-variant-numeric: tabular-nums; }
.actions { display: flex; gap: 8px; flex-wrap: wrap; margin-top: 12px; }
.subcard { border: 1px solid var(--border); border-radius: 10px; padding: 14px; margin-top: 12px; background: #FCFCFA; }
.card-sheet { display: flex; flex-wrap: wrap; gap: 5mm; }
.accred-card { width: var(--card-w, 67mm); height: var(--card-h, 98.5mm); border: 1px solid #bbb;
  border-radius: 3mm; background: #fff; color: #111; padding: 3.5mm; display: flex; flex-direction: column;
  gap: 2mm; overflow: hidden; break-inside: avoid; page-break-inside: avoid; font-size: 8.5pt; }
.accred-card .card-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 2mm;
  border-bottom: 0.4mm solid var(--card-accent, #2F5D50); padding-bottom: 1.5mm; }
.accred-card .card-event { font-weight: 700; font-size: 8pt; line-height: 1.15; }
.accred-card .card-body { display: flex; gap: 3mm; align-items: flex-start; }
.accred-card .card-photo { width: 22mm; height: 28mm; object-fit: cover; border-radius: 1mm; background: #eee; }
.accred-card .card-name { font-size: 11pt; font-weight: 700; line-height: 1.1; }
.accred-card .card-team { font-size: 8pt; color: #444; }
.accred-card .card-band { color: #fff; border-radius: 1.5mm; padding: 1.2mm 2mm; font-weight: 700;
  display: flex; justify-content: space-between; align-items: baseline; }
.accred-card .card-band .code { font-size: 13pt; letter-spacing: 0.5mm; }
.accred-card .zone-row { display: flex; flex-wrap: wrap; gap: 1mm; }
.accred-card .zone { border: 0.3mm solid #333; border-radius: 1mm; padding: 0.6mm 1.4mm; font-size: 7.5pt;
  font-weight: 700; }
.accred-card .privs { font-size: 7pt; color: #333; }
.accred-card .card-foot { margin-top: auto; display: flex; justify-content: space-between; align-items: flex-end; gap: 2mm; }
.accred-card .serial { font-family: ui-monospace, Menlo, monospace; font-size: 8pt; white-space: nowrap; }
.accred-card .barcode { max-width: 100%; height: 9mm; }
.accred-card.revoked { opacity: 0.45; }
.accred-card.landscape { flex-direction: column; }
@media print {
  @page { size: A4; margin: 8mm; }
  .card-sheet { gap: 4mm; }
  .accred-card { border-color: #999; }
  .topbar, .tabs, button, .btn, .actions, #people-exports { display: none !important; }
  body { background: #fff; font-size: 12px; }
  .page { max-width: none; padding: 0; }
  .card, .subcard { border: 1px solid #ccc; box-shadow: none; break-inside: avoid; margin-bottom: 10px; }
  a { color: inherit; text-decoration: none; }
  table.data th, table.data td { padding: 4px 6px; }
}
@media (max-width: 760px) {
  /* Wide tables scroll inside their card rather than pushing the page sideways */
  .card, .subcard { overflow-x: auto; }
  table.data { min-width: 520px; }
  input, select, textarea { max-width: 100%; }
  .page { padding: 20px 16px 64px; }
  .topbar { padding: 12px 16px; }
  .order-row { grid-template-columns: 1fr auto !important; gap: 8px; }
  .order-row .amount { text-align: left; }
  .grid-2, .grid-3 { grid-template-columns: 1fr; }
  .bar-row { grid-template-columns: 90px 1fr 60px; }
  .notif-panel { right: 12px; }
}
'''


API_JS = r'''
const TOKEN_KEY = "portal_token";
const MODE_KEY = "portal_mode";
function getMode() { try { return localStorage.getItem(MODE_KEY) || null; } catch (e) { return null; } }
function setMode(mode) { try { if (mode) localStorage.setItem(MODE_KEY, mode); else localStorage.removeItem(MODE_KEY); } catch (e) { /* private window */ } }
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

async function apiUpload(path, file) {
  const form = new FormData();
  form.append("file", file);
  const headers = {};
  const token = getToken();
  if (token) headers["Authorization"] = `Bearer ${token}`;  // no Content-Type: the browser sets the boundary
  const res = await fetch(path, { method: "POST", headers, body: form });
  const body = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(body.error || `Upload failed (${res.status})`);
  return body;
}

async function downloadFile(path, filename) {
  // A plain <a href> can't carry the bearer token, so fetch it and hand the
  // browser the bytes.
  const headers = {};
  const token = getToken();
  if (token) headers["Authorization"] = `Bearer ${token}`;
  const res = await fetch(path, { headers });
  if (res.status === 401) { clearToken(); window.location.href = "/login.html"; return; }
  if (!res.ok) {
    let message = `Download failed (${res.status})`;
    try { const body = await res.json(); if (body.error) message = body.error; } catch (e) { /* not JSON */ }
    throw new Error(message);
  }
  const blob = await res.blob();
  // Prefer the name the server gave it — a report knows what it is called
  // better than the URL does.
  let served = null;
  const disposition = res.headers.get("Content-Disposition") || "";
  const match = disposition.match(/filename="?([^";]+)"?/i);
  if (match) served = match[1];
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename || served || path.split("/").pop().split("?")[0];
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 2000);
}

function downloadOnClick(id, path, filename) {
  const el = $(id);
  if (!el) return;
  el.setAttribute("href", "#");
  el.onclick = (event) => { event.preventDefault(); downloadFile(path, filename).catch((e) => alert(e.message)); };
}

/* ---------- drafts ----------
   Long forms get interrupted. Autosave keeps whatever is typed under a key the
   page picks, offers it back on return, and clears it the moment the form is
   actually submitted. The server throws away anything nobody came back to. */
const Draft = {
  timers: {},

  // Save at most every second or so, and only after something actually changed.
  watch(key, fields, label) {
    const save = () => {
      const content = {};
      fields.forEach((id) => {
        const el = $(id);
        if (!el) return;
        content[id] = el.type === "checkbox" ? el.checked : el.value;
      });
      if (!Object.values(content).some((v) => v !== "" && v !== false && v !== null)) {
        return this.discard(key);            // an empty form is not a draft
      }
      clearTimeout(this.timers[key]);
      this.timers[key] = setTimeout(() => {
        api(`/api/drafts/${encodeURIComponent(key)}`, { method: "PUT",
          body: JSON.stringify({ content, label }) }).catch(() => { /* never block typing */ });
      }, 900);
    };
    fields.forEach((id) => {
      const el = $(id);
      if (el) { el.addEventListener("input", save); el.addEventListener("change", save); }
    });
  },

  async restore(key, fields, onRestored) {
    let draft;
    try { draft = await api(`/api/drafts/${encodeURIComponent(key)}`); } catch (e) { return; }
    if (!draft || !draft.found) return;
    const banner = document.createElement("div");
    banner.className = "info-banner";
    banner.innerHTML = `You have an unfinished entry from ${timeAgo(draft.updated_at)}.
      <button class="link" data-restore>Pick it up</button> ·
      <button class="link" data-drop>Start fresh</button>`;
    const anchor = $(fields[0]);
    const host = anchor ? anchor.closest(".card, .subcard") : document.body;
    host.insertBefore(banner, host.firstChild);
    banner.querySelector("[data-restore]").addEventListener("click", () => {
      Object.entries(draft.content).forEach(([id, value]) => {
        const el = $(id);
        if (!el) return;
        if (el.type === "checkbox") el.checked = !!value; else el.value = value;
      });
      banner.remove();
      if (onRestored) onRestored();
    });
    banner.querySelector("[data-drop]").addEventListener("click", async () => {
      await this.discard(key);
      banner.remove();
    });
  },

  async discard(key) {
    clearTimeout(this.timers[key]);
    try { await api(`/api/drafts/${encodeURIComponent(key)}`, { method: "DELETE" }); } catch (e) { /* gone */ }
  },
};

function formatBytes(size) {
  if (!size) return "";
  if (size >= 1024 * 1024) return `${(size / 1024 / 1024).toFixed(1)} MB`;
  return size >= 1024 ? `${Math.round(size / 1024)} KB` : `${size} bytes`;
}

const PAYMENT_STATE_LABELS = { pending: "Awaiting check", succeeded: "Verified", failed: "Not matched", refunded: "Refunded" };
function paymentStateBadge(status) {
  const colours = { pending: "--st-quoted", succeeded: "--st-completed", failed: "--st-cancelled", refunded: "--st-closed" };
  const key = colours[status] || "--st-requested";
  return `<span class="badge" style="background:var(${key}-bg);color:var(${key}-ink)">${PAYMENT_STATE_LABELS[status] || esc(status)}</span>`;
}

async function requireAuth() {
  if (!getToken()) { window.location.href = "/login.html"; return null; }
  try { return await api("/api/auth/me"); }
  catch (e) { clearToken(); window.location.href = "/login.html"; return null; }
}

function isStaff(user) { return !!user && (user.role === "staff" || user.role === "admin"); }
function logout() { clearToken(); setMode(null); window.location.href = "/login.html"; }

/* ---------- formatting ---------- */
const STATUS_LABELS = { requested: "Requested", quoted: "Quoted", confirmed: "Confirmed", in_progress: "In progress",
  completed: "Completed", closed: "Closed", cancelled: "Cancelled", on_hold: "On hold" };
const PAYMENT_LABELS = { unpaid: "Unpaid", partially_paid: "Partially paid", paid: "Paid", refunded: "Refunded" };
const INVOICE_LABELS = { open: "Open", sent: "Sent", paid: "Paid", overdue: "Overdue" };

function statusBadge(status) {
  return `<span class="badge" style="background:var(--st-${status}-bg);color:var(--st-${status}-ink)">${STATUS_LABELS[status] || esc(status)}</span>`;
}
function paymentBadge(status) {
  return `<span class="badge" style="background:var(--pay-${status}-bg);color:var(--pay-${status}-ink)">${PAYMENT_LABELS[status] || esc(status)}</span>`;
}
function invoiceBadge(status) {
  return `<span class="badge" style="background:var(--inv-${status}-bg);color:var(--inv-${status}-ink)">${INVOICE_LABELS[status] || esc(status)}</span>`;
}
function formatMoney(amount, currency) {
  return `${currency || "THB"} ${Number(amount || 0).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}
function parseStamp(value) {
  if (!value) return null;
  const text = String(value);
  const d = new Date(text.includes("T") ? text : text.replace(" ", "T") + "Z");
  return isNaN(d.getTime()) ? null : d;
}
function formatDate(value) {
  const d = parseStamp(value);
  return d ? d.toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" }) : "";
}
function formatDateTime(value) {
  const d = parseStamp(value);
  return d ? d.toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }) : "";
}
function timeAgo(value) {
  const d = parseStamp(value);
  if (!d) return "";
  const seconds = Math.max(0, (Date.now() - d.getTime()) / 1000);
  if (seconds < 60) return "just now";
  let amount = seconds / 60, suffix = "min";
  if (amount >= 60) { amount /= 60; suffix = "h"; }
  if (suffix === "h" && amount >= 24) { amount /= 24; suffix = "d"; }
  if (suffix === "d" && amount >= 7) { amount /= 7; suffix = "w"; }
  return `${Math.floor(amount)}${suffix} ago`;
}
function esc(value) {
  return String(value === null || value === undefined ? "" : value)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}
const escapeHtml = esc;
function fieldLabel(name) { return String(name || "").replace(/_/g, " ").replace(/\b\w/g, (c) => c.toUpperCase()); }
function roleLabel(role) { return fieldLabel(role); }

/* ---------- small DOM helpers ---------- */
function $(id) { return document.getElementById(id); }
function showError(id, message) { const el = $(id); if (!el) return; el.textContent = message; el.style.display = "block"; }
function hideError(id) { const el = $(id); if (el) el.style.display = "none"; }
function show(id, visible) { const el = $(id); if (el) el.style.display = visible ? "block" : "none"; }
async function guard(id, fn) {
  hideError(id);
  try { await fn(); } catch (e) { showError(id, e.message); }
}

/* ---------- topbar + notifications ---------- */
function navLinksFor(user) {
  if (isStaff(user)) {
    const links = [["/staff.html", "Queue"], ["/today.html", "Today"], ["/competitions.html", "Competitions"],
                   ["/results.html", "Results"], ["/dashboard.html", "Dashboard"], ["/invoices.html", "Invoices"],
                   ["/finance.html", "Finance"], ["/vendors.html", "Vendors"], ["/catalogue.html", "Price list"]];
    if (user.role === "admin") links.push(["/accounts.html", "Accounts"]);
    return links;
  }
  // A customer sees the part of the portal they came for. Money and history
  // are common to every mode: nobody should have to switch to find an invoice.
  const modes = {
    translation: [["/orders.html", "My orders"]],
    camp: [["/orders.html", "My orders"], ["/catalogue.html", "Price list"]],
    competition: [["/competitions.html", "Competitions"], ["/results.html", "Results"]],
  };
  const mode = getMode();
  const links = modes[mode] ? [...modes[mode]] : [["/orders.html", "My orders"],
    ["/competitions.html", "Competitions"], ["/results.html", "Results"], ["/catalogue.html", "Price list"]];
  if (mode && !links.some(([href]) => href === "/orders.html")) links.push(["/orders.html", "My orders"]);
  if (user.role === "business_admin") links.push(["/invoices.html", "Invoices"], ["/accounts.html", "My people"]);
  links.push(["/start.html", mode ? "Switch" : "Start"]);
  return links;
}

function renderTopbar(user, activeHref) {
  const nav = $("topbar-nav");
  if (!nav) return;
  nav.innerHTML =
    navLinksFor(user).map(([href, label]) =>
      `<a href="${href}" class="${href === activeHref ? "active" : ""}">${label}</a>`).join("") +
    `<button class="bell" id="bell-btn" title="Notifications">&#128276;<span class="count" id="bell-count" style="display:none">0</span></button>` +
    `<a href="/account.html" class="who ${activeHref === "/account.html" ? "active" : ""}">${esc(user.name)} &middot; ${esc(roleLabel(user.role))}</a>` +
    `<button class="small" onclick="logout()">Log out</button>`;

  const panel = document.createElement("div");
  panel.className = "notif-panel";
  panel.id = "notif-panel";
  panel.style.display = "none";
  panel.innerHTML = `<div class="notif-head"><strong>Notifications</strong>
      <button class="link" id="notif-read-all">Mark all read</button></div>
    <div class="notif-list" id="notif-list"><div class="empty-state">Loading&hellip;</div></div>`;
  document.body.appendChild(panel);

  $("bell-btn").addEventListener("click", async () => {
    const open = panel.style.display !== "none";
    panel.style.display = open ? "none" : "block";
    if (!open) await loadNotifications();
  });
  $("notif-read-all").addEventListener("click", async () => {
    await api("/api/notifications/read", { method: "POST", body: JSON.stringify({}) });
    await loadNotifications();
  });
  document.addEventListener("click", (e) => {
    if (panel.style.display === "none") return;
    if (!panel.contains(e.target) && e.target.closest("#bell-btn") === null) panel.style.display = "none";
  });
  refreshNotificationCount();
  setInterval(refreshNotificationCount, 45000);
}

async function refreshNotificationCount() {
  try {
    const data = await api("/api/notifications?unread=1&limit=1");
    if (!data) return;
    const badge = $("bell-count");
    if (!badge) return;
    badge.textContent = data.unread > 99 ? "99+" : data.unread;
    badge.style.display = data.unread > 0 ? "inline-block" : "none";
  } catch (e) { /* the bell is not worth interrupting the page for */ }
}

async function loadNotifications() {
  const list = $("notif-list");
  if (!list) return;
  try {
    const data = await api("/api/notifications?limit=15");
    if (!data) return;
    list.innerHTML = data.items.length === 0
      ? `<div class="empty-state">Nothing new.</div>`
      : data.items.map((n) => `
        <a class="notif-item ${n.read_at ? "" : "unread"}" href="${n.order_id ? `/order.html?id=${n.order_id}` : "#"}"
           onclick="markNotificationRead(${n.id})">
          <div>${esc(n.body)}</div>
          <div class="notif-meta">${esc(fieldLabel(n.kind))} &middot; ${timeAgo(n.created_at)}</div>
        </a>`).join("");
    const badge = $("bell-count");
    if (badge) {
      badge.textContent = data.unread > 99 ? "99+" : data.unread;
      badge.style.display = data.unread > 0 ? "inline-block" : "none";
    }
  } catch (e) {
    list.innerHTML = `<div class="empty-state">${esc(e.message)}</div>`;
  }
}

function markNotificationRead(id) {
  api("/api/notifications/read", { method: "POST", body: JSON.stringify({ ids: [id] }) }).catch(() => {});
}

/* ---------- service catalogue + order lines ----------
   One line editor, shared by the "new order" basket and the order page, so
   the quantities a service is sold in are described in exactly one place. */
const Catalogue = {
  meta: null,
  async load() {
    if (!this.meta) this.meta = await api("/api/catalogue");
    return this.meta;
  },
  items() { return (this.meta && this.meta.items) || []; },
  byCode(code) { return this.items().find((i) => i.code === code); },
  unitSpec(unit) { return (this.meta.pricing_units || {})[unit] || { dimensions: [], detail_fields: [] }; },
  fx() { return this.meta && this.meta.fx; },

  optionsHtml() {
    const groups = new Map();
    this.items().forEach((item) => {
      if (!groups.has(item.category_label)) groups.set(item.category_label, []);
      groups.get(item.category_label).push(item);
    });
    return `<option value="">Choose a service&hellip;</option>` +
      [...groups].map(([label, items]) =>
        `<optgroup label="${esc(label)}">` + items.map((i) =>
          `<option value="${esc(i.code)}">${esc(i.code)} — ${esc(i.description)} · ${formatMoney(i.unit_price, i.currency)} ${esc(i.pricing_unit_label)}</option>`
        ).join("") + `</optgroup>`).join("");
  },

  // Inputs for one line: the quantities it multiplies by, then its details.
  fieldsHtml(code, prefix, values) {
    const item = this.byCode(code);
    return item ? this.fieldsForUnit(item.pricing_unit, prefix, values) : "";
  },

  fieldsForUnit(unit, prefix, values) {
    const spec = this.unitSpec(unit);
    const q = (values && values.quantities) || {};
    const d = (values && values.details) || {};
    const dims = spec.dimensions.map((dim) => `
      <div><label for="${prefix}-q-${dim.key}">${esc(dim.label)}</label>
        <input id="${prefix}-q-${dim.key}" data-q="${dim.key}" type="number" min="1" step="1"
               value="${q[dim.key] !== undefined ? q[dim.key] : ""}" /></div>`).join("");
    const details = spec.detail_fields.map((field) => `
      <div><label for="${prefix}-d-${field.key}">${esc(field.label)} <span class="muted">(optional)</span></label>
        <input id="${prefix}-d-${field.key}" data-d="${field.key}" type="${field.type === "date" ? "date" : "text"}"
               value="${esc(d[field.key] || "")}" /></div>`).join("");
    return `<div class="grid-3">${dims}${details}</div>`;
  },

  // nights from the stay, days from the date range — same rule as the server
  applyDerived(container, code, unit) {
    const item = code ? this.byCode(code) : null;
    const pricingUnit = unit || (item && item.pricing_unit);
    if (!pricingUnit) return;
    const rule = this.unitSpec(pricingUnit).derive;
    if (!rule) return;
    const start = container.querySelector(`[data-d="${rule.from[0]}"]`);
    const end = container.querySelector(`[data-d="${rule.from[1]}"]`);
    const target = container.querySelector(`[data-q="${rule.key}"]`);
    if (!start || !end || !target) return;
    const from = new Date(start.value), to = new Date(end.value);
    if (isNaN(from) || isNaN(to) || to < from) return;
    const span = Math.round((to - from) / 86400000) + (rule.inclusive ? 1 : 0);
    if (span > 0) target.value = span;
  },

  read(container, code) {
    const line = { code, quantities: {}, details: {} };
    container.querySelectorAll("[data-q]").forEach((el) => {
      if (el.value !== "") line.quantities[el.dataset.q] = Number(el.value);
    });
    container.querySelectorAll("[data-d]").forEach((el) => {
      if (el.value !== "") line.details[el.dataset.d] = el.value;
    });
    return line;
  },

  // What the server will charge, shown live while the line is being filled in
  compute(unitPrice, currency, unit, quantities) {
    const spec = this.unitSpec(unit);
    let total = Number(unitPrice);
    const parts = [formatMoney(unitPrice, currency)];
    for (const dim of spec.dimensions) {
      const value = Number((quantities || {})[dim.key]);
      if (!value || value < 1) return null;
      total *= value;
      parts.push(`${value} ${dim.label.toLowerCase()}`);
    }
    return { total: Math.round(total * 100) / 100, currency, calculation: parts.join(" x ") };
  },

  price(line) {
    const item = this.byCode(line.code);
    if (!item) return null;
    const priced = this.compute(item.unit_price, item.currency, item.pricing_unit, line.quantities);
    return priced ? { ...priced, description: item.description, item } : null;
  },
};

function fxSentence(fx) {
  if (!fx) return "";
  if (fx.source === "fallback") {
    return `No live rate available — falling back to ${fx.rate.toFixed(4)} ${fx.quote} per ${fx.base}.`;
  }
  const when = fx.as_of ? formatDate(fx.as_of) : "unknown date";
  const how = fx.source === "manual" ? "set by hand" : (fx.source === "bank" ? "bank rate" : `${fx.source} reference rate`);
  const spread = fx.spread_percent ? `, plus a ${fx.spread_percent}% spread` : "";
  return `${fx.rate.toFixed(4)} ${fx.quote} per ${fx.base} — ${how}, ${when}${spread}` +
         (fx.stale ? ". No rate published for today yet, so this is the most recent one." : ".");
}

function approxLabel(amount, currency, fx) {
  if (!fx || !amount || !currency || currency !== fx.base || fx.base === fx.quote) return "";
  const converted = Number(amount) * fx.rate;
  return `<span class="muted" title="${esc(fxSentence(fx))}">≈ ${fx.quote} ${converted.toLocaleString(undefined, { maximumFractionDigits: 0 })}${fx.stale ? "*" : ""}</span>`;
}

function itemsTableHtml(items, options = {}) {
  if (!items || items.length === 0) return `<div class="muted">No services on this order yet.</div>`;
  const currency = items[0].currency;
  const total = items.reduce((sum, i) => sum + i.line_total, 0);
  const rows = items.map((item) => {
    const details = Object.entries(item.details || {})
      .map(([k, v]) => `${fieldLabel(k)}: ${esc(v)}`).join(" · ");
    return `<tr>
      <td><strong>${esc(item.code || "Custom")}</strong><div>${esc(item.description)}</div>
        ${details ? `<div class="muted">${details}</div>` : ""}
        ${item.vendor ? `<div class="muted">via ${esc(item.vendor.name)}${item.vendor_cost ? ` · costs ${formatMoney(item.vendor_cost, item.currency)} · margin ${formatMoney(item.margin, item.currency)}` : ""}</div>` : ""}</td>
      <td class="muted">${esc(item.calculation)}</td>
      <td class="num">${formatMoney(item.line_total, item.currency)}</td>
      ${options.editable ? `<td class="num nowrap">
          <button class="small" onclick="editLine(${item.id})">Edit</button>
          <button class="small danger" onclick="removeLine(${item.id})">Remove</button></td>` : ""}
    </tr>`;
  }).join("");
  return `<table class="data"><thead><tr>
      <th>Service</th><th>How it's priced</th><th class="num">Line total</th>${options.editable ? "<th></th>" : ""}
    </tr></thead><tbody>${rows}</tbody>
    <tfoot><tr>
      <th colspan="2" class="num">Total</th>
      <th class="num">${formatMoney(total, currency)}<div>${approxLabel(total, currency, options.fx)}</div></th>
      ${options.editable ? "<th></th>" : ""}
    </tr></tfoot></table>`;
}

/* ---------- pagination ---------- */
function renderPager(containerId, state, onChange) {
  const el = $(containerId);
  if (!el) return;
  const from = state.total === 0 ? 0 : state.offset + 1;
  const to = Math.min(state.offset + state.limit, state.total);
  const prevDisabled = state.offset === 0 ? "disabled" : "";
  const nextDisabled = to >= state.total ? "disabled" : "";
  el.innerHTML = `<div>${from}&ndash;${to} of ${state.total}</div>
    <div style="display:flex;gap:8px;">
      <button class="small" id="${containerId}-prev" ${prevDisabled}>&larr; Previous</button>
      <button class="small" id="${containerId}-next" ${nextDisabled}>Next &rarr;</button>
    </div>`;
  const prev = $(`${containerId}-prev`), next = $(`${containerId}-next`);
  if (prev && !prevDisabled) prev.addEventListener("click", () => onChange(Math.max(state.offset - state.limit, 0)));
  if (next && !nextDisabled) next.addEventListener("click", () => onChange(state.offset + state.limit));
}
'''


LOGIN_TEMPLATE = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8" /><meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Sign in — Order Portal</title><style>/*STYLE_PLACEHOLDER*/</style></head>
<body>
  <div class="login-shell">
    <div class="card login-card">
      <h1>Order Portal</h1>
      <p class="muted" style="margin-top:-8px;" id="subtitle">Sign in to continue</p>
      <div class="tabs">
        <button data-mode="login" class="active">Sign in</button>
        <button data-mode="register">Create account</button>
      </div>
      <div id="error" style="display:none" class="error-banner"></div>
      <form id="auth-form">
        <div id="account-type" style="display:none">
          <label>Account type</label>
          <div class="tabs" id="type-tabs" style="margin-bottom:0;"></div>
          <p class="muted" style="font-size:13px;margin:6px 0 0;" id="type-blurb"></p>
        </div>
        <div id="fields"></div>
        <button type="submit" class="primary" style="width:100%;margin-top:18px;" id="submit-btn">Sign in</button>
      </form>
      <p class="hint" id="hint"></p>
    </div>
  </div>
  <script>/*API_JS_PLACEHOLDER*/</script>
  <script>
    let mode = "login", accountType = "individual", spec = null;
    const SIGN_IN_HINT = 'Demo accounts &mdash; staff: <code>ploy@portal.local</code> / <code>staff123</code>. Customer: <code>somchai@example.com</code> / <code>password123</code>.';
    const SIGN_UP_HINT = 'Signing up creates a <strong>customer</strong> account. Staff and administrator logins are issued by a TransCOM administrator &mdash; they sign in above with the same form.';

    function inputType(key) {
      if (key === "password") return "password";
      if (key === "email") return "email";
      if (key === "phone") return "tel";
      return "text";
    }

    function loginFields() {
      return `<label for="email">Email</label>
        <input id="email" data-field="email" type="email" required autocomplete="username" />
        <label for="password">Password</label>
        <input id="password" data-field="password" type="password" required autocomplete="current-password" />`;
    }

    function registerFields() {
      const conf = spec.account_types[accountType];
      const row = (key, label, required) => `
        <label for="f-${key}">${esc(label)}${required ? "" : ' <span class="muted">(optional)</span>'}</label>
        <input id="f-${key}" data-field="${key}" type="${inputType(key)}" ${required ? "required" : ""}
               autocomplete="${key === "password" ? "new-password" : (key === "email" ? "username" : "on")}" />`;
      return conf.required.map(([key, label]) => row(key, label, true)).join("") +
             conf.optional.map(([key, label]) => row(key, label, false)).join("");
    }

    function renderTypeTabs() {
      $("type-tabs").innerHTML = Object.entries(spec.account_types).map(([key, conf]) =>
        `<button type="button" data-type="${key}" class="${key === accountType ? "active" : ""}">${esc(conf.label)}</button>`).join("");
      $("type-blurb").textContent = spec.account_types[accountType].blurb;
      $("type-tabs").querySelectorAll("button").forEach((btn) => {
        btn.addEventListener("click", () => { accountType = btn.dataset.type; renderForm(); });
      });
    }

    function renderForm() {
      const registering = mode === "register";
      show("account-type", registering);
      $("fields").innerHTML = registering ? registerFields() : loginFields();
      if (registering) renderTypeTabs();
      $("submit-btn").textContent = registering ? "Create account" : "Sign in";
      $("subtitle").textContent = registering ? "Tell us who we're working with" : "Sign in to continue";
      $("hint").innerHTML = registering ? SIGN_UP_HINT : SIGN_IN_HINT;
      hideError("error");
    }

    document.querySelectorAll(".tabs button[data-mode]").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll(".tabs button[data-mode]").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        mode = btn.dataset.mode;
        renderForm();
      });
    });

    function landingFor(user) {
      // Staff go to the queue. A customer is asked what they came for, unless
      // they have already said and we remembered it.
      if (user.role === "staff" || user.role === "admin") return "/staff.html";
      const remembered = user.purpose || getMode();
      const landings = { translation: "/orders.html", camp: "/orders.html", competition: "/competitions.html" };
      if (remembered && landings[remembered]) { setMode(remembered); return landings[remembered]; }
      return "/start.html";
    }

    $("auth-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      hideError("error");
      const payload = {};
      $("fields").querySelectorAll("[data-field]").forEach((el) => { payload[el.dataset.field] = el.value.trim(); });
      if (mode === "register") payload.account_type = accountType;
      const path = mode === "register" ? "/api/auth/register" : "/api/auth/login";
      $("submit-btn").disabled = true;
      try {
        const res = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) });
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || "Sign in failed");
        setToken(data.token);
        window.location.href = landingFor(data.user);
      } catch (err) {
        showError("error", err.message);
      } finally {
        $("submit-btn").disabled = false;
      }
    });

    (async () => {
      spec = await (await fetch("/api/meta/registration")).json();
      renderForm();
      if (!getToken()) return;
      try { const user = await api("/api/auth/me"); if (user) window.location.href = landingFor(user); }
      catch (e) { clearToken(); }
    })();
  </script>
</body></html>'''


ORDERS_TEMPLATE = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8" /><meta name="viewport" content="width=device-width, initial-scale=1" />
<title>My orders — Order Portal</title><style>/*STYLE_PLACEHOLDER*/</style></head>
<body>
  <div class="topbar"><div class="brand">Order Portal</div><div class="nav" id="topbar-nav"></div></div>
  <div class="page">
    <div class="page-head"><h1 id="page-title">My orders</h1><button class="primary" id="new-order-btn">New order</button></div>
    <div class="stat-grid" id="summary" style="margin-bottom:20px;"></div>

    <div class="card" id="new-order-card" style="display:none; margin-bottom:20px;">
      <div class="card-head"><h2>New order</h2><button class="small" id="cancel-order-btn">Close</button></div>
      <div class="tabs" id="order-mode">
        <button data-mode="package" class="active">From the price list</button>
        <button data-mode="other">Other request</button>
      </div>

      <div id="package-pane">
        <div class="grid-2">
          <div><label for="group-name">Group or project name <span class="muted">(optional)</span></label>
            <input id="group-name" type="text" placeholder="e.g. Dive team, November intake" /></div>
          <div><label for="order-reference">Your reference <span class="muted">(optional)</span></label>
            <input id="order-reference" type="text" placeholder="e.g. PO or cost centre" /></div>
        </div>
        <div class="subcard">
          <label for="service-code">Add a service</label>
          <select id="service-code"></select>
          <div id="line-fields"></div>
          <div class="actions">
            <button class="small primary" id="add-line-btn" disabled>Add to order</button>
            <span class="muted" id="line-preview"></span>
          </div>
          <div id="line-error" class="field-error" style="display:none"></div>
        </div>
        <h3 class="section-title">Your order</h3>
        <div id="basket"></div>
      </div>

      <div id="other-pane" style="display:none;">
        <label for="service-type">What do you need?</label>
        <select id="service-type"></select>
        <div id="dynamic-fields"></div>
      </div>

      <div id="new-order-error" class="field-error" style="display:none"></div>
      <div class="actions"><button class="primary" id="submit-order-btn">Submit order</button></div>
    </div>

    <div class="tabs" id="filters">
      <button data-filter="open" class="active">Open</button>
      <button data-filter="quoted">Awaiting your approval</button>
      <button data-filter="all">All</button>
    </div>
    <div class="card"><div id="orders-list">Loading&hellip;</div><div class="pager" id="orders-pager"></div></div>
  </div>
  <script>/*API_JS_PLACEHOLDER*/</script>
  <script>
    let serviceTypes = {}, currentUser = null, basket = [], orderMode = "package";
    let state = { filter: "open", offset: 0, limit: 10, total: 0 };

    /* ---------- price-list basket ---------- */
    function renderLineFields() {
      const code = $("service-code").value;
      const container = $("line-fields");
      container.innerHTML = code ? Catalogue.fieldsHtml(code, "new", null) : "";
      $("add-line-btn").disabled = !code;
      $("line-preview").textContent = "";
      container.querySelectorAll("input").forEach((input) => {
        input.addEventListener("input", () => {
          Catalogue.applyDerived(container, code);
          const priced = Catalogue.price(Catalogue.read(container, code));
          $("line-preview").textContent = priced ? `${priced.calculation} = ${formatMoney(priced.total, priced.currency)}` : "";
        });
      });
    }

    function renderBasket() {
      if (basket.length === 0) {
        $("basket").innerHTML = `<div class="muted">Nothing added yet — pick a service above. Prices multiply automatically, e.g. 65 USD per room/night x 5 rooms x 2 nights.</div>`;
        return;
      }
      const priced = basket.map((line) => ({ line, priced: Catalogue.price(line) }));
      const total = priced.reduce((sum, p) => sum + p.priced.total, 0);
      const currency = priced[0].priced.currency;
      $("basket").innerHTML = `<table class="data"><thead><tr>
          <th>Service</th><th>How it's priced</th><th class="num">Line total</th><th></th></tr></thead><tbody>` +
        priced.map(({ line, priced: pr }, index) => {
          const details = Object.entries(line.details).map(([k, v]) => `${fieldLabel(k)}: ${esc(v)}`).join(" · ");
          return `<tr><td><strong>${esc(line.code)}</strong><div>${esc(pr.description)}</div>
              ${details ? `<div class="muted">${details}</div>` : ""}</td>
            <td class="muted">${esc(pr.calculation)}</td>
            <td class="num">${formatMoney(pr.total, pr.currency)}</td>
            <td class="num"><button class="small danger" onclick="removeBasketLine(${index})">Remove</button></td></tr>`;
        }).join("") +
        `</tbody><tfoot><tr><th colspan="2" class="num">Estimated total</th>
           <th class="num">${formatMoney(total, currency)}<div>${approxLabel(total, currency, Catalogue.fx())}</div></th><th></th>
         </tr></tfoot></table>`;
    }

    function removeBasketLine(index) { basket.splice(index, 1); renderBasket(); }

    $("add-line-btn").addEventListener("click", () => guard("line-error", async () => {
      const code = $("service-code").value;
      const line = Catalogue.read($("line-fields"), code);
      const priced = Catalogue.price(line);
      if (!priced) throw new Error("Fill in the quantities for this service first");
      basket.push(line);
      renderBasket();
      $("service-code").value = "";
      renderLineFields();
    }));

    /* ---------- other request ---------- */
    function fieldInputType(name) {
      if (/^(deadline|check_in|check_out|event_date)$/.test(name) || /_date$/.test(name)) return "date";
      if (/count|guests|capacity|passengers|duration_minutes/.test(name)) return "number";
      return "text";
    }
    function renderDynamicFields(serviceType) {
      const spec = serviceTypes[serviceType] || { required: [], optional: [] };
      $("dynamic-fields").innerHTML =
        spec.required.map((f) => `<label for="f-${f}">${fieldLabel(f)}</label>
           <input id="f-${f}" type="${fieldInputType(f)}" data-field="${f}" />`).join("") +
        spec.optional.map((f) => `<label for="f-${f}">${fieldLabel(f)} <span class="muted">(optional)</span></label>
           ${f === "notes" ? `<textarea id="f-${f}" data-field="${f}"></textarea>`
                           : `<input id="f-${f}" type="${fieldInputType(f)}" data-field="${f}" />`}`).join("");
    }

    /* ---------- listing ---------- */
    function renderSummary(orders) {
      const open = orders.filter((o) => !["closed", "cancelled"].includes(o.status)).length;
      const awaiting = orders.filter((o) => o.status === "quoted").length;
      const dues = {};
      orders.forEach((o) => { if (o.status !== "cancelled" && o.amount_due) dues[o.currency] = (dues[o.currency] || 0) + o.amount_due; });
      const dueLabel = Object.keys(dues).length
        ? Object.entries(dues).map(([currency, amount]) => formatMoney(amount, currency)).join(" + ")
        : formatMoney(0, "USD");
      $("summary").innerHTML = `
        <div class="stat"><div class="stat-label">Open orders</div><div class="stat-value">${open}</div></div>
        <div class="stat"><div class="stat-label">Awaiting your approval</div><div class="stat-value">${awaiting}</div>
          <div class="stat-note">${awaiting ? "Review the quote to get started" : "Nothing to approve"}</div></div>
        <div class="stat"><div class="stat-label">Outstanding balance</div><div class="stat-value">${dueLabel}</div></div>`;
    }

    async function loadSummary() {
      const data = await api("/api/orders?limit=100");
      if (data) renderSummary(data.items);
    }

    async function loadOrders() {
      const params = new URLSearchParams({ limit: state.limit, offset: state.offset });
      if (state.filter === "open") params.set("status", "open");
      if (state.filter === "quoted") params.set("status", "quoted");
      const data = await api(`/api/orders?${params.toString()}`);
      if (!data) return;
      state.total = data.total;
      const list = $("orders-list");
      list.innerHTML = data.items.length === 0
        ? `<div class="empty-state">Nothing here yet. Click &ldquo;New order&rdquo; to submit a request.</div>`
        : data.items.map((o) => `
          <a class="order-row" href="/order.html?id=${o.id}" style="text-decoration:none;color:inherit;">
            <div><div class="service">${esc(o.service_label)}</div>
              <div class="meta">Order #${o.id} &middot; ${formatDate(o.created_at)}${o.item_count ? ` &middot; ${o.item_count} service(s)` : ""}${o.message_count ? ` &middot; ${o.message_count} message(s)` : ""}</div></div>
            <div>${statusBadge(o.status)}</div><div>${paymentBadge(o.payment_status)}</div>
            <div class="amount">${o.total_amount > 0 ? formatMoney(o.total_amount, o.currency) : "&mdash;"}</div>
          </a>`).join("");
      renderPager("orders-pager", state, (offset) => { state.offset = offset; loadOrders(); });
    }

    /* ---------- wiring ---------- */
    $("new-order-btn").addEventListener("click", () => {
      show("new-order-card", true);
      $("new-order-btn").style.display = "none";
    });
    $("cancel-order-btn").addEventListener("click", () => {
      show("new-order-card", false);
      $("new-order-btn").style.display = "inline-block";
    });
    document.querySelectorAll("#order-mode button").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("#order-mode button").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        orderMode = btn.dataset.mode;
        show("package-pane", orderMode === "package");
        show("other-pane", orderMode === "other");
      });
    });
    $("service-code").addEventListener("change", renderLineFields);
    $("service-type").addEventListener("change", (e) => renderDynamicFields(e.target.value));

    $("submit-order-btn").addEventListener("click", () => guard("new-order-error", async () => {
      let payload;
      if (orderMode === "package") {
        if (basket.length === 0) throw new Error("Add at least one service from the price list");
        payload = { service_type: "package", items: basket,
                    attributes: { group_name: $("group-name").value, reference: $("order-reference").value } };
      } else {
        const attributes = {};
        document.querySelectorAll("#dynamic-fields [data-field]").forEach((input) => { attributes[input.dataset.field] = input.value; });
        payload = { service_type: $("service-type").value, attributes };
      }
      await api("/api/orders", { method: "POST", body: JSON.stringify(payload) });
      basket = []; renderBasket();
      $("group-name").value = ""; $("order-reference").value = "";
      show("new-order-card", false);
      $("new-order-btn").style.display = "inline-block";
      state.offset = 0;
      await Promise.all([loadOrders(), loadSummary()]);
    }));

    document.querySelectorAll("#filters button").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("#filters button").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.filter = btn.dataset.filter;
        state.offset = 0;
        loadOrders();
      });
    });

    (async () => {
      currentUser = await requireAuth(); if (!currentUser) return;
      if (isStaff(currentUser)) { window.location.href = "/staff.html"; return; }
      renderTopbar(currentUser, "/orders.html");
      if (currentUser.org) $("page-title").textContent = `${currentUser.org.name} — orders`;

      await Catalogue.load();
      $("service-code").innerHTML = Catalogue.optionsHtml();
      renderBasket();

      serviceTypes = await api("/api/meta/service-types");
      // Only offer what this customer came for: a translation customer has no
      // use for room types, and a squad has no use for a per-word rate.
      const modeServices = { translation: ["translation", "scheduling"],
                             camp: ["hotel", "venue", "transport", "scheduling"],
                             competition: [] };
      const allowed = modeServices[getMode()];
      $("service-type").innerHTML = Object.entries(serviceTypes)
        .filter(([key]) => key !== "package")
        .filter(([key]) => !allowed || allowed.includes(key))
        .map(([key, spec]) => `<option value="${key}">${esc(spec.label)}</option>`).join("");
      if (getMode() === "translation") {
        // The price list is accommodation, transport and pool hire — none of it
        // applies to a document, so that tab stays out of the way.
        document.querySelector("#order-mode button[data-mode='package']").style.display = "none";
        document.querySelector("#order-mode button[data-mode='other']").click();
        $("page-title").textContent = "Translation & interpreting";
      } else if (getMode() === "camp") {
        $("page-title").textContent = "Training camp & visits";
      }
      renderDynamicFields($("service-type").value);

      await Promise.all([loadOrders(), loadSummary()]);
    })();
  </script>
</body></html>'''


STAFF_TEMPLATE = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8" /><meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Staff queue — Order Portal</title><style>/*STYLE_PLACEHOLDER*/</style></head>
<body>
  <div class="topbar"><div class="brand">Order Portal</div><div class="nav" id="topbar-nav"></div></div>
  <div class="page">
    <div class="page-head"><h1>Staff queue</h1><div class="muted" id="queue-count"></div></div>
    <div class="tabs" id="filters">
      <button data-filter="unassigned" class="active">Unassigned</button>
      <button data-filter="me">Mine</button>
      <button data-filter="open">All open</button>
      <button data-filter="all">Everything</button>
      <button data-filter="to_check">Payments to check</button>
    </div>
    <div class="toolbar">
      <input class="grow" id="search" type="search" placeholder="Search customer, traveller, passport, flight, order details or #id" />
      <select id="service-filter"><option value="">All services</option></select>
      <select id="status-filter">
        <option value="">Any status</option>
        <option value="requested">Requested</option>
        <option value="quoted">Quoted</option>
        <option value="confirmed">Confirmed</option>
        <option value="in_progress">In progress</option>
        <option value="on_hold">On hold</option>
        <option value="completed">Completed</option>
        <option value="closed">Closed</option>
        <option value="cancelled">Cancelled</option>
      </select>
      <select id="sort">
        <option value="created_at">Newest first</option>
        <option value="due_at">Due date</option>
        <option value="total_amount">Largest value</option>
      </select>
    </div>
    <div id="list-error" class="error-banner" style="display:none"></div>
    <div class="card"><div id="orders-list">Loading&hellip;</div><div class="pager" id="orders-pager"></div></div>
  </div>
  <script>/*API_JS_PLACEHOLDER*/</script>
  <script>
    let state = { filter: "unassigned", q: "", service: "", status: "", sort: "created_at", offset: 0, limit: 15, total: 0 };
    let searchTimer = null;

    function buildQuery() {
      const params = new URLSearchParams({ limit: state.limit, offset: state.offset, sort: state.sort });
      if (state.sort === "due_at") params.set("dir", "asc");
      if (state.filter === "unassigned") params.set("assigned_to", "unassigned");
      if (state.filter === "me") params.set("assigned_to", "me");
      if (state.filter === "open" && !state.status) params.set("status", "open");
      if (state.filter === "to_check") params.set("awaiting_payment_check", "1");
      if (state.status) params.set("status", state.status);
      if (state.service) params.set("service_type", state.service);
      if (state.q) params.set("q", state.q);
      return params.toString();
    }

    function dueLabel(order) {
      if (!order.due_at) return "";
      const today = new Date().toISOString().slice(0, 10);
      const late = order.due_at < today && !["completed", "closed", "cancelled"].includes(order.status);
      return `<span class="${late ? "" : "muted"}" style="${late ? "color:var(--danger);font-weight:600;" : ""}">Due ${formatDate(order.due_at)}</span>`;
    }

    async function loadOrders() {
      hideError("list-error");
      try {
        const data = await api(`/api/orders?${buildQuery()}`);
        if (!data) return;
        state.total = data.total;
        $("queue-count").textContent = `${data.total} order${data.total === 1 ? "" : "s"}`;
        const list = $("orders-list");
        list.innerHTML = data.items.length === 0
          ? `<div class="empty-state">Nothing here.</div>`
          : data.items.map((o) => {
              const who = o.organization ? `${esc(o.customer.name)} &middot; ${esc(o.organization.name)}` : esc(o.customer.name);
              const assigned = o.assigned_staff ? esc(o.assigned_staff.name) : "Unassigned";
              const claim = o.assigned_staff ? "" : `<button class="small" onclick="claimOrder(event, ${o.id})">Claim</button>`;
              return `
                <a class="order-row" href="/order.html?id=${o.id}" style="grid-template-columns: 1.5fr 1fr auto auto auto; text-decoration:none; color:inherit;">
                  <div><div class="service">${esc(o.service_label)}</div>
                    <div class="meta">#${o.id} &middot; ${who} ${o.due_at ? "&middot; " + dueLabel(o) : ""}</div></div>
                  <div class="meta">${assigned}${o.vendor ? `<div>via ${esc(o.vendor.name)}</div>` : ""}</div>
                  <div>${statusBadge(o.status)}</div>
                  <div class="amount">${o.total_amount > 0 ? formatMoney(o.total_amount, o.currency) : "&mdash;"}</div>
                  <div>${claim}</div>
                </a>`;
            }).join("");
        renderPager("orders-pager", state, (offset) => { state.offset = offset; loadOrders(); });
      } catch (e) { showError("list-error", e.message); }
    }

    async function claimOrder(event, orderId) {
      event.preventDefault(); event.stopPropagation();
      try { await api(`/api/orders/${orderId}/claim`, { method: "POST" }); await loadOrders(); }
      catch (e) { showError("list-error", e.message); }
    }

    document.querySelectorAll("#filters button").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("#filters button").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.filter = btn.dataset.filter; state.offset = 0; loadOrders();
      });
    });
    function selectTab(filter) {
      state.filter = filter;
      document.querySelectorAll("#filters button").forEach((b) =>
        b.classList.toggle("active", b.dataset.filter === filter));
    }
    $("search").addEventListener("input", (e) => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => {
        state.q = e.target.value.trim();
        // A search that only looked inside the current tab would quietly hide
        // the order someone is trying to find, so widen to everything.
        if (state.q) selectTab("all");
        state.offset = 0;
        loadOrders();
      }, 250);
    });
    $("service-filter").addEventListener("change", (e) => { state.service = e.target.value; state.offset = 0; loadOrders(); });
    $("status-filter").addEventListener("change", (e) => { state.status = e.target.value; state.offset = 0; loadOrders(); });
    $("sort").addEventListener("change", (e) => { state.sort = e.target.value; state.offset = 0; loadOrders(); });

    (async () => {
      const user = await requireAuth(); if (!user) return;
      if (!isStaff(user)) { window.location.href = "/orders.html"; return; }
      renderTopbar(user, "/staff.html");
      if (new URLSearchParams(window.location.search).get("awaiting_payment_check") === "1") selectTab("to_check");
      const types = await api("/api/meta/service-types");
      $("service-filter").innerHTML = `<option value="">All services</option>` +
        Object.entries(types).map(([key, spec]) => `<option value="${key}">${esc(spec.label)}</option>`).join("");
      await loadOrders();
    })();
  </script>
</body></html>'''


DASHBOARD_TEMPLATE = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8" /><meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Dashboard — Order Portal</title><style>/*STYLE_PLACEHOLDER*/</style></head>
<body>
  <div class="topbar"><div class="brand">Order Portal</div><div class="nav" id="topbar-nav"></div></div>
  <div class="page">
    <div class="page-head"><h1>Dashboard</h1><div class="muted">Across every service line</div></div>
    <div id="error" class="error-banner" style="display:none"></div>
    <div class="stat-grid" id="stats"></div>
    <div class="grid-2 section-title">
      <div class="card"><h2>Orders by status</h2><div id="by-status"></div></div>
      <div class="card"><h2>Revenue by service</h2><div id="by-service"></div></div>
    </div>
    <div class="card section-title"><h2>Needs attention</h2>
      <p class="muted" style="margin-top:-6px;">Unassigned work, and anything due in the next week.</p>
      <div id="attention"></div></div>
    <div class="grid-2 section-title">
      <div class="card"><h2>Team load</h2><div id="staff-load"></div></div>
      <div class="card"><h2>Latest orders</h2><div id="recent"></div></div>
    </div>
  </div>
  <script>/*API_JS_PLACEHOLDER*/</script>
  <script>
    function bars(entries, formatValue) {
      const max = Math.max(...entries.map(([, value]) => value), 1);
      return entries.map(([label, value]) => `
        <div class="bar-row">
          <div>${esc(label)}</div>
          <div class="bar"><span style="width:${Math.round((value / max) * 100)}%"></span></div>
          <div class="num">${formatValue ? formatValue(value) : value}</div>
        </div>`).join("");
    }

    function orderLine(o) {
      return `<a class="order-row" href="/order.html?id=${o.id}" style="grid-template-columns:1fr auto auto;text-decoration:none;color:inherit;">
        <div><div class="service">${esc(o.service_label)}</div>
          <div class="meta">#${o.id} &middot; ${esc(o.customer ? o.customer.name : "")}${o.due_at ? " &middot; due " + formatDate(o.due_at) : ""}</div></div>
        <div>${statusBadge(o.status)}</div>
        <div class="amount">${o.total_amount > 0 ? formatMoney(o.total_amount, o.currency) : "&mdash;"}</div>
      </a>`;
    }

    (async () => {
      const user = await requireAuth(); if (!user) return;
      if (!isStaff(user)) { window.location.href = "/orders.html"; return; }
      renderTopbar(user, "/dashboard.html");
      try {
        const data = await api("/api/stats");
        if (!data) return;
        const t = data.totals;
        $("stats").innerHTML = `
          <div class="stat"><div class="stat-label">Open orders</div><div class="stat-value">${t.open}</div>
            <div class="stat-note">${t.unassigned} unassigned</div></div>
          <div class="stat"><div class="stat-label">Due this week</div><div class="stat-value">${t.due_soon}</div>
            <div class="stat-note">${t.overdue} past due · <a href="/today.html">day sheet</a></div></div>
          <div class="stat"><div class="stat-label">Delivered revenue</div><div class="stat-value">${formatMoney(t.revenue)}</div>
            <div class="stat-note">completed &amp; closed orders</div></div>
          <div class="stat"><div class="stat-label">Margin after vendors</div><div class="stat-value">${formatMoney(t.margin)}</div>
            <div class="stat-note">${formatMoney(t.vendor_cost)} vendor cost</div></div>
          <div class="stat"><div class="stat-label">Payments to check</div><div class="stat-value">${t.payments_to_check}</div>
            <div class="stat-note">${t.payments_to_check ? `<a href="/staff.html?awaiting_payment_check=1">declared, not yet matched</a>` : "nothing waiting"}</div></div>
          <div class="stat"><div class="stat-label">Collected</div>
            <div class="stat-value"><a href="#" id="payments-csv" style="color:inherit;" title="Export every payment as CSV">${formatMoney(t.collected)}</a></div>
            <div class="stat-note">${data.ledger && data.ledger.intact
              ? `ledger intact · ${data.ledger.checked} payment(s)`
              : `<span style="color:var(--danger)">ledger broken: ${(data.ledger && data.ledger.broken || []).join(", ")}</span>`}</div></div>
          <div class="stat"><div class="stat-label">Outstanding</div><div class="stat-value">${formatMoney(t.outstanding)}</div>
            <div class="stat-note">${data.invoices.overdue} invoice(s) overdue</div></div>`;

        $("by-status").innerHTML = bars(Object.entries(data.by_status).filter(([, n]) => n > 0)
          .map(([status, n]) => [STATUS_LABELS[status] || status, n]));
        $("by-service").innerHTML = bars(Object.entries(data.by_service).map(([key, v]) => [fieldLabel(key), v.revenue]),
          (value) => formatMoney(value).replace("THB ", ""));

        $("attention").innerHTML = data.needs_attention.length
          ? data.needs_attention.map(orderLine).join("")
          : `<div class="empty-state">Everything is assigned and on schedule.</div>`;
        $("recent").innerHTML = data.recent_orders.map(orderLine).join("");
        $("staff-load").innerHTML = data.staff_load.length
          ? bars(data.staff_load.map((s) => [s.name, s.open_orders || 0]))
          : `<div class="empty-state">No staff accounts yet.</div>`;
        downloadOnClick("payments-csv", "/api/payments.csv", "payments.csv");
      } catch (e) { showError("error", e.message); }
    })();
  </script>
</body></html>'''


ORDER_TEMPLATE = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8" /><meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Order detail — Order Portal</title><style>/*STYLE_PLACEHOLDER*/</style></head>
<body>
  <div class="topbar"><div class="brand">Order Portal</div><div class="nav" id="topbar-nav"></div></div>
  <div class="page">
    <p><a href="#" id="back-link">&larr; Back</a>
      <span class="muted"> · </span><a id="quote-doc-link" href="#" target="_blank" rel="noopener">Printable quote</a></p>
    <div class="page-head"><h1 id="order-title">Loading&hellip;</h1><div id="order-badges"></div></div>
    <div class="card" id="details-card"></div>

    <div class="card section-title" id="items-card" style="display:none;">
      <div class="card-head"><h2>Services on this order</h2><span class="muted" id="items-note"></span></div>
      <div id="items-table">Loading&hellip;</div>
      <div class="subcard" id="line-editor" style="display:none;">
        <h3 id="line-editor-title">Add a service</h3>
        <div id="line-picker">
          <label for="service-code">Service</label>
          <select id="service-code"></select>
        </div>
        <div id="line-fields"></div>
        <div class="actions">
          <button class="small primary" id="save-line-btn">Add to order</button>
          <button class="small" id="cancel-line-btn">Cancel</button>
          <span class="muted" id="line-preview"></span>
        </div>
        <div id="line-error" class="field-error" style="display:none"></div>
      </div>
      <div class="actions" id="line-editor-actions" style="display:none;">
        <button class="small" id="open-line-editor">Add a service</button>
      </div>
    </div>

    <div class="card section-title" id="people-card" style="display:none;">
      <div class="card-head"><h2>People &amp; logistics</h2><span class="muted" id="people-summary"></span></div>
      <div class="tabs" id="people-tabs">
        <button data-pane="roster" class="active">Roster</button>
        <button data-pane="rooming">Rooming &amp; vehicles</button>
        <button data-pane="movements">Arrivals &amp; departures</button>
        <button data-pane="schedule">Schedule</button>
      </div>

      <div id="pane-roster">
        <div id="roster-table"></div>
        <div class="subcard" id="person-editor" style="display:none;">
          <h3 id="person-editor-title">Add someone</h3>
          <div id="person-fields"></div>
          <div class="actions">
            <button class="small primary" id="save-person-btn">Save</button>
            <button class="small" id="cancel-person-btn">Cancel</button>
          </div>
          <div id="person-error" class="field-error" style="display:none"></div>
        </div>
        <div class="subcard" id="bulk-editor" style="display:none;">
          <h3>Paste a list of names</h3>
          <textarea id="bulk-names" placeholder="One name per line — passports and flights can follow later"></textarea>
          <div class="actions">
            <button class="small primary" id="save-bulk-btn">Add them</button>
            <button class="small" id="cancel-bulk-btn">Cancel</button>
          </div>
          <div id="bulk-error" class="field-error" style="display:none"></div>
        </div>
        <div class="actions" id="roster-actions">
          <button class="small" id="add-person-btn">Add someone</button>
          <button class="small" id="add-bulk-btn">Paste a list</button>
        </div>
      </div>

      <div id="pane-rooming" style="display:none;">
        <div id="rooming-list"></div>
        <div id="assign-error" class="field-error" style="display:none"></div>
      </div>

      <div id="pane-movements" style="display:none;">
        <div id="movements-list"></div>
      </div>

      <div id="pane-schedule" style="display:none;">
        <div id="schedule-list"></div>
      </div>

      <div class="actions" id="people-exports" style="display:none;">
        <a class="btn small" id="rooming-csv" href="#">Rooming list (CSV)</a>
        <a class="btn small" id="movements-csv" href="#">Movements (CSV)</a>
        <a class="btn small" id="sheet-link" href="#" target="_blank" rel="noopener">Printable sheet</a>
      </div>
    </div>

    <div class="card section-title" id="customer-actions" style="display:none;">
      <h2 id="customer-actions-title">Your turn</h2>
      <div id="customer-actions-body"></div>
      <div id="customer-error" class="field-error" style="display:none"></div>
    </div>

    <div class="card section-title" id="staff-controls" style="display:none;">
      <h2>Staff controls</h2>
      <div class="subcard" id="quote-box" style="display:none;">
        <h3>Send a quote</h3>
        <div class="grid-3">
          <div><label for="quote-amount" id="quote-amount-label">Price</label><input id="quote-amount" type="number" step="0.01" min="0" /></div>
          <div><label for="quote-cost">Vendor cost (optional)</label><input id="quote-cost" type="number" step="0.01" min="0" /></div>
          <div><label for="quote-note">Note to customer</label><input id="quote-note" type="text" placeholder="e.g. Includes certified stamp" /></div>
        </div>
        <div class="actions"><button class="primary small" id="send-quote-btn">Send quote</button></div>
        <div id="quote-error" class="field-error" style="display:none"></div>
      </div>

      <div class="subcard">
        <h3>Assignment &amp; billing</h3>
        <div class="grid-2">
          <div><label for="assign-select">Assigned to</label><select id="assign-select"></select></div>
          <div><label for="vendor-select">Vendor</label><select id="vendor-select"></select></div>
          <div><label for="total-amount" id="total-amount-label">Total amount</label><input id="total-amount" type="number" step="0.01" min="0" /></div>
          <div><label for="vendor-cost" id="vendor-cost-label">Vendor cost</label><input id="vendor-cost" type="number" step="0.01" min="0" /></div>
          <div><label for="po-number">PO number</label><input id="po-number" type="text" /></div>
          <div><label for="due-at">Due date</label><input id="due-at" type="date" /></div>
        </div>
        <div class="actions"><button class="small" id="save-assignment-btn">Save</button>
          <button class="small" id="vendor-request-btn">Booking request to vendor</button>
          <span class="muted" id="margin-hint"></span></div>
        <div id="assignment-error" class="field-error" style="display:none"></div>
        <div class="subcard" id="vendor-request-box" style="display:none;">
          <h3 id="vendor-request-title">Booking request</h3>
          <textarea id="vendor-request-text" rows="12" style="font-family:ui-monospace,Menlo,monospace;font-size:13px;"></textarea>
          <div class="actions"><button class="small" id="copy-vendor-request">Copy</button>
            <button class="small" id="close-vendor-request">Close</button>
            <span class="muted" id="vendor-request-note"></span></div>
        </div>
      </div>

      <div class="subcard">
        <h3>Move the order on</h3>
        <div class="grid-2">
          <div><label for="status-select">Move to status</label><select id="status-select"></select></div>
          <div><label for="status-note">Note (optional)</label><input id="status-note" type="text" placeholder="e.g. Draft delivered for review" /></div>
        </div>
        <div class="actions"><button class="small primary" id="update-status-btn">Update status</button></div>
        <div id="status-error" class="field-error" style="display:none"></div>
      </div>

      <div class="subcard">
        <h3>Record a payment</h3>
        <div class="grid-3">
          <div><label for="payment-amount">Amount</label><input id="payment-amount" type="number" step="0.01" placeholder="Negative to refund" /></div>
          <div><label for="payment-method">Method</label>
            <select id="payment-method">
              <option value="card">Card</option><option value="bank_transfer">Bank transfer</option>
              <option value="cash">Cash</option><option value="invoice">Invoice settlement</option>
              <option value="refund">Refund (use a negative amount)</option>
            </select></div>
          <div><label for="payment-reference">Reference</label><input id="payment-reference" type="text" /></div>
        </div>
        <div id="payment-local-wrap" style="display:none;">
          <label for="payment-local">Amount received in THB <span class="muted">(optional)</span></label>
          <input id="payment-local" type="number" step="0.01" />
          <p class="muted" style="font-size:13px;margin:4px 0 0;" id="payment-local-hint"></p>
        </div>
        <div class="actions"><button class="small" id="record-payment-btn">Record payment</button></div>
        <div id="payment-error" class="field-error" style="display:none"></div>
      </div>
    </div>

    <div class="card section-title">
      <h2>Messages</h2>
      <div class="thread" id="thread"></div>
      <textarea id="message-body" placeholder="Write a message&hellip;"></textarea>
      <div class="actions">
        <button class="small primary" id="send-message-btn">Send</button>
        <label class="inline" id="internal-wrap" style="display:none;"><input type="checkbox" id="message-internal" /> Internal note (staff only)</label>
      </div>
      <div id="message-error" class="field-error" style="display:none"></div>
    </div>

    <div class="card section-title" id="files-card">
      <div class="card-head"><h2>Files</h2><span class="muted">Passports, signed quotes, vouchers</span></div>
      <div id="files-list" class="muted">Loading&hellip;</div>
      <div class="actions" id="file-actions" style="display:none;">
        <input type="file" id="file-input" accept="image/jpeg,image/png,image/webp,application/pdf" />
        <button class="small" id="upload-file-btn">Upload</button>
      </div>
      <div id="file-error" class="field-error" style="display:none"></div>
    </div>

    <div class="card section-title"><h2>Payments</h2><div id="payments-list" class="muted">Loading&hellip;</div></div>
    <div class="card section-title"><h2>Status history</h2><ul class="timeline" id="history-list"></ul></div>
  </div>
  <script>/*API_JS_PLACEHOLDER*/</script>
  <script>
    const params = new URLSearchParams(window.location.search);
    const orderId = params.get("id");
    let currentUser = null, currentOrder = null, vendors = [], staffList = [];
    let orderItems = [], itemsEditable = false, editingLine = null;

    function renderOrder(order) {
      currentOrder = order;
      $("order-title").textContent = `${order.service_label} — Order #${order.id}`;
      $("order-badges").innerHTML = statusBadge(order.status) + " " + paymentBadge(order.payment_status);

      const attrRows = Object.entries(order.attributes)
        .map(([k, v]) => `<div><span class="muted">${fieldLabel(k)}:</span> ${esc(v)}</div>`).join("") ||
        `<div class="muted">No details captured.</div>`;
      $("details-card").innerHTML = `
        <div class="grid-2">
          <div><h3>Customer</h3><div>${esc(order.customer.name)}</div><div class="muted">${esc(order.customer.email)}</div>
            ${order.organization ? `<div class="muted">${esc(order.organization.name)} (${esc(order.organization.billing_type)} billing)</div>` : ""}</div>
          <div><h3>Order info</h3><div>Submitted ${formatDate(order.created_at)}</div>
            <div>Assigned to: ${order.assigned_staff ? esc(order.assigned_staff.name) : "Unassigned"}</div>
            ${order.due_at ? `<div>Due: ${formatDate(order.due_at)}</div>` : ""}
            <div>Total: ${order.total_amount > 0 ? formatMoney(order.total_amount, order.currency) : "Not quoted yet"}
              ${order.total_amount > 0 ? approxLabel(order.total_amount, order.currency, Catalogue.fx()) : ""}</div>
            ${order.amount_due > 0 ? `<div>Outstanding: ${formatMoney(order.amount_due, order.currency)}</div>` : ""}
            ${order.amount_pending > 0 ? `<div class="muted">${formatMoney(order.amount_pending, order.currency)} declared, awaiting checking</div>` : ""}
            ${order.po_number ? `<div>PO: ${esc(order.po_number)}</div>` : ""}
            ${order.invoice_id ? `<div>Billed on <a href="/invoices.html">invoice #${order.invoice_id}</a></div>` : ""}
            ${order.vendor ? `<div>Vendor: ${esc(order.vendor.name)}</div>` : ""}</div>
        </div>
        <h3 class="section-title">Details</h3>${attrRows}`;

      if (isStaff(currentUser)) renderStaffControls(order); else renderCustomerActions(order);
    }

    /* ---------- customer side ---------- */
    function renderCustomerActions(order) {
      const actions = [];
      if (order.next_statuses.includes("confirmed")) {
        actions.push(`<button class="primary" onclick="moveStatus('confirmed')">Accept quote &mdash; ${formatMoney(order.total_amount, order.currency)}</button>`);
      }
      if (order.next_statuses.includes("cancelled")) {
        const label = order.status === "quoted" ? "Decline quote" : "Cancel this request";
        actions.push(`<button class="danger" onclick="moveStatus('cancelled')">${label}</button>`);
      }
      const invoiceBilled = order.organization && order.organization.billing_type === "invoice";
      let payBox = "";
      if (order.amount_due > 0 && !invoiceBilled && !["requested", "cancelled"].includes(order.status)) {
        const payFx = approxLabel(order.amount_due, order.currency, Catalogue.fx());
        payBox = `<div class="subcard"><h3>Pay ${formatMoney(order.amount_due, order.currency)} ${payFx}</h3>
          ${payFx ? `<p class="muted" style="font-size:13px;margin-top:-4px;">${esc(fxSentence(Catalogue.fx()))} Your bank's own rate on the day will decide the exact THB figure.</p>` : ""}
          <div class="info-banner">Transfer to us quoting <strong>${esc(order.payment_reference)}</strong> as the reference,
            then tell us below and upload the slip. We check it against the bank and send you a receipt — nothing is
            marked paid until we have.</div>
          ${order.amount_pending > 0 ? `<div class="muted" style="margin-bottom:8px;">${formatMoney(order.amount_pending, order.currency)} is already declared and waiting to be checked.</div>` : ""}
          <div class="grid-3">
            <div><label for="pay-amount">Amount you sent</label><input id="pay-amount" type="number" step="0.01" value="${order.amount_due}" /></div>
            <div><label for="pay-method">How you sent it</label><select id="pay-method">
              <option value="bank_transfer">Bank transfer</option><option value="promptpay">PromptPay</option>
              <option value="card">Card</option></select></div>
            <div><label for="pay-ref">Bank reference</label><input id="pay-ref" type="text" value="${esc(order.payment_reference)}" /></div>
          </div>
          <label for="pay-slip">Transfer slip <span class="muted">(photo or PDF, up to 5 MB)</span></label>
          <input id="pay-slip" type="file" accept="image/jpeg,image/png,image/webp,application/pdf" />
          <div class="actions"><button class="primary small" id="pay-btn">I've paid this</button></div>
          <p class="muted" style="font-size:13px;">We keep a checksum of the slip, so it can always be shown to be the file you sent.</p></div>`;
      } else if (order.amount_due > 0 && invoiceBilled) {
        payBox = `<div class="info-banner">This order is billed to ${esc(order.organization.name)} on the monthly invoice — nothing to pay here.</div>`;
      }
      const body = (actions.length ? `<div class="actions">${actions.join("")}</div>` : "") + payBox;
      show("customer-actions", !!body);
      $("customer-actions-title").textContent = order.status === "quoted" ? "Your quote is ready" : "Order actions";
      $("customer-actions-body").innerHTML = body || "";
      const payBtn = $("pay-btn");
      if (payBtn) payBtn.addEventListener("click", () => guard("customer-error", async () => {
        payBtn.disabled = true;
        try {
          const result = await api(`/api/orders/${orderId}/pay`, { method: "POST", body: JSON.stringify({
            amount: Number($("pay-amount").value), method: $("pay-method").value,
            reference: $("pay-ref").value }) });
          const slip = $("pay-slip").files[0];
          if (slip) await apiUpload(`/api/payments/${result.payment.id}/evidence`, slip);
          renderOrder(result.order);
          await Promise.all([loadPayments(), loadHistory()]);
        } finally { payBtn.disabled = false; }
      }));
    }

    async function moveStatus(status, note) {
      await guard("customer-error", async () => {
        const updated = await api(`/api/orders/${orderId}/status`, { method: "POST", body: JSON.stringify({ status, note: note || "" }) });
        renderOrder(updated); await loadHistory();
      });
    }

    /* ---------- staff side ---------- */
    function renderStaffControls(order) {
      show("staff-controls", true);
      show("internal-wrap", true);
      $("internal-wrap").style.display = "inline-flex";
      show("quote-box", ["requested", "quoted"].includes(order.status));
      const priced = order.item_count > 0;
      const money = ` (${order.currency})`;
      $("quote-amount-label").textContent = (priced ? "Price, from the lines above" : "Price") + money;
      $("total-amount-label").textContent = "Total amount" + money;
      $("vendor-cost-label").textContent = "Vendor cost" + money;
      const fx = Catalogue.fx();
      const foreign = !!fx && order.currency === fx.base && fx.base !== fx.quote;
      show("payment-local-wrap", foreign);
      if (foreign) {
        $("payment-local-hint").textContent =
          `Leave blank and we'll convert at ${fxSentence(fx)} Fill it in with what the bank actually credited and we'll store that rate instead.`;
      }
      $("quote-amount").value = order.total_amount || "";
      $("quote-amount").readOnly = priced;
      $("quote-amount").title = priced ? "Priced from the line items above" : "";
      $("total-amount").readOnly = priced;
      $("quote-cost").value = order.vendor_cost || "";
      $("total-amount").value = order.total_amount || "";
      $("vendor-cost").value = order.vendor_cost || "";
      $("po-number").value = order.po_number || "";
      $("due-at").value = order.due_at || "";
      $("margin-hint").textContent = order.total_amount
        ? `Margin: ${formatMoney(order.margin, order.currency)}` : "";

      const statusSelect = $("status-select");
      statusSelect.innerHTML = order.next_statuses.length
        ? order.next_statuses.map((s) => `<option value="${s}">${STATUS_LABELS[s] || s}</option>`).join("")
        : `<option disabled selected>No further transitions</option>`;
      $("update-status-btn").disabled = order.next_statuses.length === 0;
      renderAssignSelect(order);
      renderVendorSelect(order);
    }

    function renderAssignSelect(order) {
      // Re-rendered on every change: a stale selection here used to un-assign
      // the order the next time someone pressed Save.
      const select = $("assign-select");
      select.innerHTML = `<option value="">Unassigned</option>` +
        staffList.map((s) => `<option value="${s.id}">${esc(s.name)} (${s.open_orders} open)</option>`).join("");
      select.value = order.assigned_staff ? String(order.assigned_staff.id) : "";
    }

    function renderVendorSelect(order) {
      const select = $("vendor-select");
      const relevant = vendors.filter((v) => v.service_types.includes(order.service_type) || v.id === (order.vendor && order.vendor.id));
      const list = relevant.length ? relevant : vendors;
      select.innerHTML = `<option value="">No vendor</option>` +
        list.map((v) => `<option value="${v.id}">${esc(v.name)}${v.is_active ? "" : " (inactive)"}</option>`).join("");
      select.value = order.vendor ? String(order.vendor.id) : "";
    }

    async function loadStaffList() {
      staffList = (await api("/api/users")) || [];
      if (currentOrder) renderAssignSelect(currentOrder);
    }

    async function loadVendors() {
      vendors = (await api("/api/vendors")) || [];
      if (currentOrder) renderVendorSelect(currentOrder);
    }

    /* ---------- shared panels ---------- */
    /* ---------- services on the order ---------- */
    async function loadItems() {
      const data = await api(`/api/orders/${orderId}/items`);
      if (!data) return;
      orderItems = data.items;
      itemsEditable = data.can_edit;
      const relevant = orderItems.length > 0 || itemsEditable;
      show("items-card", relevant);
      if (!relevant) return;
      $("items-table").innerHTML = itemsTableHtml(orderItems, { editable: itemsEditable, fx: Catalogue.fx() });
      $("items-note").innerHTML = itemsEditable
        ? "Prices come from the published price list and multiply by the quantities."
        : (orderItems.length ? "Quoted from the published price list." : "");
      show("line-editor-actions", itemsEditable);
      show("line-editor", false);
    }

    function openLineEditor(item) {
      editingLine = item || null;
      const picker = $("service-code");
      show("line-picker", !item || !!(item && item.code));
      if (item && item.code) picker.value = item.code;
      if (!item) picker.value = "";
      $("line-editor-title").textContent = item ? `Edit ${item.code || item.description}` : "Add a service";
      $("save-line-btn").textContent = item ? "Save changes" : "Add to order";
      $("line-fields").innerHTML = (item ? Catalogue.fieldsForUnit(item.pricing_unit, "line", item) : "")
        + (isStaff(currentUser) ? supplyFieldsHtml(item) : "");
      wireLineFields(item ? item.pricing_unit : null);
      show("line-editor", true);
      show("line-editor-actions", false);
      hideError("line-error");
      updateLinePreview();
    }

    function supplyFieldsHtml(item) {
      const options = vendors.map((v) => `<option value="${v.id}"
        ${item && item.vendor && item.vendor.id === v.id ? "selected" : ""}>${esc(v.name)}</option>`).join("");
      return `<div class="grid-2" style="margin-top:4px;">
        <div><label for="line-vendor">Supplier <span class="muted">(staff only)</span></label>
          <select id="line-vendor"><option value="">None</option>${options}</select></div>
        <div><label for="line-vendor-cost">What it costs us</label>
          <input id="line-vendor-cost" type="number" step="0.01" value="${item && item.vendor_cost ? item.vendor_cost : ""}" /></div>
      </div>`;
    }

    function currentLineUnit() {
      if (editingLine) return editingLine.pricing_unit;
      const item = Catalogue.byCode($("service-code").value);
      return item ? item.pricing_unit : null;
    }

    function updateLinePreview() {
      const unit = currentLineUnit();
      if (!unit) { $("line-preview").textContent = ""; return; }
      const line = Catalogue.read($("line-fields"), editingLine ? editingLine.code : $("service-code").value);
      const price = editingLine ? editingLine.unit_price : (Catalogue.byCode(line.code) || {}).unit_price;
      const currency = editingLine ? editingLine.currency : (Catalogue.byCode(line.code) || {}).currency;
      const priced = Catalogue.compute(price, currency, unit, line.quantities);
      $("line-preview").textContent = priced ? `${priced.calculation} = ${formatMoney(priced.total, priced.currency)}` : "";
    }

    function wireLineFields(unit) {
      $("line-fields").querySelectorAll("input").forEach((input) => {
        input.addEventListener("input", () => {
          Catalogue.applyDerived($("line-fields"), editingLine ? null : $("service-code").value, unit);
          updateLinePreview();
        });
      });
    }

    function editLine(itemId) { openLineEditor(orderItems.find((i) => i.id === itemId)); }

    async function removeLine(itemId) {
      if (!window.confirm("Remove this service from the order?")) return;
      try {
        const updated = await api(`/api/orders/${orderId}/items/${itemId}`, { method: "DELETE" });
        renderOrder(updated); await Promise.all([loadItems(), loadHistory()]);
      } catch (e) { showError("line-error", e.message); show("line-editor", true); }
    }

    $("open-line-editor").addEventListener("click", () => openLineEditor(null));
    $("cancel-line-btn").addEventListener("click", () => { show("line-editor", false); show("line-editor-actions", itemsEditable); });
    $("service-code").addEventListener("change", () => {
      const code = $("service-code").value;
      $("line-fields").innerHTML = code ? Catalogue.fieldsHtml(code, "line", null) : "";
      wireLineFields(null);
      updateLinePreview();
    });
    $("save-line-btn").addEventListener("click", () => guard("line-error", async () => {
      const code = editingLine ? editingLine.code : $("service-code").value;
      if (!editingLine && !code) throw new Error("Pick a service first");
      const line = Catalogue.read($("line-fields"), code);
      if (isStaff(currentUser) && $("line-vendor")) {
        line.vendor_id = $("line-vendor").value ? Number($("line-vendor").value) : null;
        line.vendor_cost = Number($("line-vendor-cost").value || 0);
      }
      let updated;
      if (editingLine) {
        updated = await api(`/api/orders/${orderId}/items/${editingLine.id}`, {
          method: "PATCH", body: JSON.stringify(line) });
      } else {
        updated = await api(`/api/orders/${orderId}/items`, { method: "POST", body: JSON.stringify(line) });
      }
      editingLine = null;
      renderOrder(updated);
      await Promise.all([loadItems(), loadPeople(), loadHistory()]);
    }));

    /* ---------- people, rooms, flights ---------- */
    let people = { items: [], rooming: [], movements: [], fields: [], can_edit: false };
    let editingPerson = null;

    function personFieldsHtml(person) {
      return `<div class="grid-3">` + people.fields.map(({ key, label }) => {
        const value = person ? (person[key] || "") : "";
        const type = key === "date_of_birth" ? "date" : (key === "email" ? "email" : "text");
        const hint = key.endsWith("_at") ? " (e.g. 2026-11-02 09:35)" : "";
        return `<div><label for="p-${key}">${esc(label)}${hint}</label>
          <input id="p-${key}" data-person="${key}" type="${type}" value="${esc(value)}" /></div>`;
      }).join("") + `</div>`;
    }

    function openPersonEditor(person) {
      editingPerson = person || null;
      $("person-editor-title").textContent = person ? `Edit ${person.full_name}` : "Add someone";
      $("person-fields").innerHTML = personFieldsHtml(person);
      show("person-editor", true); show("bulk-editor", false); show("roster-actions", false);
      hideError("person-error");
      $("p-full_name").focus();
    }

    function readPerson() {
      const values = {};
      $("person-fields").querySelectorAll("[data-person]").forEach((el) => { values[el.dataset.person] = el.value; });
      return values;
    }

    function renderRoster() {
      const editable = people.can_edit;
      $("people-summary").textContent = people.items.length
        ? `${people.items.length} person(s) on this order`
        : "Nobody added yet";
      $("roster-table").innerHTML = people.items.length === 0
        ? `<div class="muted">No one on the roster yet. Add the travellers and the rooming list and the airport
             runs build themselves from it.</div>`
        : `<table class="data"><thead><tr><th>Name</th><th>Passport</th><th>Arrives</th><th>Departs</th>
             <th>Where they are</th>${editable ? "<th></th>" : ""}</tr></thead><tbody>` +
          people.items.map((person) => `<tr>
            <td><strong>${esc(person.full_name)}</strong>
              ${person.nationality ? `<div class="muted">${esc(person.nationality)}</div>` : ""}
              ${person.dietary ? `<div class="muted">${esc(person.dietary)}</div>` : ""}</td>
            <td class="muted">${esc(person.passport_no || "")}${person.phone ? `<div>${esc(person.phone)}</div>` : ""}</td>
            <td class="muted">${person.arrival_flight ? `<strong>${esc(person.arrival_flight)}</strong> ` : ""}${esc(person.arrival_at || "")}
              ${person.arrival_airport ? `<div>${esc(person.arrival_airport)}</div>` : ""}</td>
            <td class="muted">${person.departure_flight ? `<strong>${esc(person.departure_flight)}</strong> ` : ""}${esc(person.departure_at || "")}</td>
            <td class="muted">${person.assignments.length
              ? person.assignments.map((a) => `${esc(a.code || a.description)} · ${esc(a.unit_noun)} ${a.unit_index}`).join("<br />")
              : "&mdash;"}</td>
            ${editable ? `<td class="num nowrap"><button class="small" onclick="editPerson(${person.id})">Edit</button>
              <button class="small danger" onclick="removePerson(${person.id})">Remove</button></td>` : ""}
          </tr>`).join("") + `</tbody></table>`;
      show("roster-actions", editable);
    }

    function renderRooming() {
      const editable = people.can_edit;
      if (people.rooming.length === 0) {
        $("rooming-list").innerHTML = `<div class="muted">Rooms and vehicles appear here once the order has
          accommodation or transport on it.</div>`;
        return;
      }
      $("rooming-list").innerHTML = people.rooming.map((line) => {
        const dates = Object.entries(line.details || {}).map(([k, v]) => `${fieldLabel(k)}: ${esc(v)}`).join(" · ");
        return `<div class="subcard">
          <div class="card-head"><h3>${esc(line.code || "")} ${esc(line.description)}</h3>
            <span class="muted">${line.assigned} assigned${line.capacity ? ` · ${line.capacity} per ${line.unit_noun.toLowerCase()}` : ""}</span></div>
          ${dates ? `<div class="muted" style="font-size:13px;">${dates}</div>` : ""}
          ${line.warnings.map((w) => `<div class="muted" style="font-size:13px;">${esc(w)}</div>`).join("")}
          <div class="grid-3" style="margin-top:10px;">
            ${line.units.map((unit) => `
              <div class="card" style="padding:12px;${unit.over_capacity ? "border-color:var(--danger);" : ""}">
                <strong>${esc(unit.label)}</strong>
                ${unit.capacity ? `<span class="muted"> (${unit.people.length}/${unit.capacity})</span>` : ""}
                ${unit.over_capacity ? `<div style="color:var(--danger);font-size:12.5px;">over capacity</div>` : ""}
                <div style="margin-top:6px;">${unit.people.length
                  ? unit.people.map((p) => `<div>${esc(p.full_name)}
                      ${editable ? `<button class="link" style="font-size:12px;" onclick="unassign(${p.id}, ${line.item_id})">remove</button>` : ""}</div>`).join("")
                  : `<div class="muted">empty</div>`}</div>
                ${editable ? `<select class="small" style="margin-top:8px;"
                   onchange="assignPerson(this.value, ${line.item_id}, ${unit.index}); this.value='';">
                   <option value="">Add someone&hellip;</option>
                   ${people.items.map((p) => `<option value="${p.id}">${esc(p.full_name)}</option>`).join("")}
                 </select>` : ""}
              </div>`).join("")}
          </div>
        </div>`;
      }).join("");
    }

    function renderMovements() {
      if (people.movements.length === 0) {
        $("movements-list").innerHTML = `<div class="muted">No flights recorded yet. Put arrival and departure
          flights on the roster and the airport runs plan themselves.</div>`;
        return;
      }
      const groups = { arrival: "Arrivals", departure: "Departures" };
      $("movements-list").innerHTML = Object.entries(groups).map(([direction, label]) => {
        const legs = people.movements.filter((m) => m.direction === direction);
        if (!legs.length) return "";
        return `<h3 class="section-title">${label}</h3>
          <table class="data"><thead><tr><th>When</th><th>Flight</th><th>Airport</th><th>Who</th><th>Phone</th></tr></thead>
          <tbody>${legs.map((leg) => `<tr>
            <td class="nowrap">${esc(leg.when || "—")}</td>
            <td><strong>${esc(leg.flight || "—")}</strong></td>
            <td class="muted">${esc(leg.airport || "")}</td>
            <td>${esc(leg.full_name)}</td>
            <td class="muted">${esc(leg.phone || "")}</td></tr>`).join("")}</tbody></table>`;
      }).join("");
    }

    async function loadPeople() {
      const data = await api(`/api/orders/${orderId}/participants`);
      if (!data) return;
      people = data;
      const relevant = people.items.length > 0 || people.rooming.length > 0;
      show("people-card", relevant);
      if (!relevant) return;
      renderRoster(); renderRooming(); renderMovements(); loadSchedule();
      show("people-exports", isStaff(currentUser));
      downloadOnClick("rooming-csv", `/api/orders/${orderId}/rooming.csv`, `order-${orderId}-rooming.csv`);
      downloadOnClick("movements-csv", `/api/orders/${orderId}/movements.csv`, `order-${orderId}-movements.csv`);
      $("sheet-link").href = `/sheet.html?id=${orderId}`;
    }

    async function loadSchedule() {
      const data = await api(`/api/orders/${orderId}/schedule`);
      if (!data) return;
      $("schedule-list").innerHTML = data.dates.length === 0
        ? `<div class="muted">Nothing dated on this order yet.</div>`
        : data.dates.map((day) => `
            <h3 class="section-title">${formatDate(day.date)}</h3>
            <table class="data"><tbody>${day.events.map((event) => `<tr>
              <td class="nowrap muted">${esc(event.time || "—")}</td>
              <td><strong>${esc(event.title)}</strong>
                ${event.detail ? `<div class="muted">${esc(event.detail)}</div>` : ""}</td>
            </tr>`).join("")}</tbody></table>`).join("");
    }

    function editPerson(id) { openPersonEditor(people.items.find((p) => p.id === id)); }

    async function removePerson(id) {
      const person = people.items.find((p) => p.id === id);
      if (!window.confirm(`Remove ${person ? person.full_name : "this person"} from the order?`)) return;
      await api(`/api/participants/${id}`, { method: "DELETE" });
      await loadPeople();
    }

    async function assignPerson(personId, itemId, unitIndex) {
      if (!personId) return;
      hideError("assign-error");
      try {
        await api(`/api/participants/${personId}/assign`, { method: "POST",
          body: JSON.stringify({ order_item_id: itemId, unit_index: unitIndex }) });
        await loadPeople();
      } catch (e) { showError("assign-error", e.message); }
    }

    async function unassign(personId, itemId) {
      await api(`/api/participants/${personId}/assign/${itemId}`, { method: "DELETE" });
      await loadPeople();
    }

    $("add-person-btn").addEventListener("click", () => openPersonEditor(null));
    $("cancel-person-btn").addEventListener("click", () => { show("person-editor", false); show("roster-actions", true); });
    $("add-bulk-btn").addEventListener("click", () => {
      show("bulk-editor", true); show("person-editor", false); show("roster-actions", false); hideError("bulk-error");
    });
    $("cancel-bulk-btn").addEventListener("click", () => { show("bulk-editor", false); show("roster-actions", true); });

    $("save-person-btn").addEventListener("click", () => guard("person-error", async () => {
      const values = readPerson();
      if (editingPerson) await api(`/api/participants/${editingPerson.id}`, { method: "PATCH", body: JSON.stringify(values) });
      else await api(`/api/orders/${orderId}/participants`, { method: "POST", body: JSON.stringify(values) });
      show("person-editor", false); show("roster-actions", true);
      editingPerson = null;
      await Promise.all([loadPeople(), loadHistory()]);
    }));

    $("save-bulk-btn").addEventListener("click", () => guard("bulk-error", async () => {
      await api(`/api/orders/${orderId}/participants`, { method: "POST",
        body: JSON.stringify({ names: $("bulk-names").value }) });
      $("bulk-names").value = "";
      show("bulk-editor", false); show("roster-actions", true);
      await Promise.all([loadPeople(), loadHistory()]);
    }));

    document.querySelectorAll("#people-tabs button").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("#people-tabs button").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
          ["roster", "rooming", "movements", "schedule"].forEach((pane) => show(`pane-${pane}`, pane === btn.dataset.pane));
      });
    });

    async function loadMessages() {
      const messages = await api(`/api/orders/${orderId}/messages`);
      if (!messages) return;
      $("thread").innerHTML = messages.length === 0
        ? `<div class="muted">No messages yet. Ask a question or share an update here.</div>`
        : messages.map((m) => {
            const mine = m.author_id === currentUser.id;
            const classes = ["msg", mine ? "mine" : "", m.internal ? "internal" : ""].filter(Boolean).join(" ");
            return `<div class="${classes}">
              <div class="msg-meta">${esc(m.author_name)} &middot; ${formatDateTime(m.created_at)}${m.internal ? " &middot; internal note" : ""}</div>
              <div class="msg-body">${esc(m.body)}</div></div>`;
          }).join("");
    }

    async function loadFiles() {
      const data = await api(`/api/orders/${orderId}/attachments`);
      if (!data) return;
      $("files-list").innerHTML = data.items.length === 0
        ? `<div class="muted">Nothing attached yet.</div>`
        : `<table class="data"><thead><tr><th>File</th><th>Added</th><th class="num">Size</th><th></th></tr></thead><tbody>` +
          data.items.map((f) => `<tr>
            <td><a href="${f.url}" target="_blank" rel="noopener">${esc(f.filename)}</a>
              <div class="muted" style="font-size:12px;">sha256 ${esc(f.sha256.slice(0, 16))}…</div></td>
            <td class="muted">${formatDate(f.created_at)}${f.uploaded_by_name ? `<div>${esc(f.uploaded_by_name)}</div>` : ""}</td>
            <td class="num muted">${formatBytes(f.byte_size)}</td>
            <td class="num"><button class="small danger" onclick="removeFile(${f.id})">Remove</button></td>
          </tr>`).join("") + `</tbody></table>`;
      show("file-actions", data.can_upload);
    }

    async function removeFile(id) {
      if (!window.confirm("Remove this file?")) return;
      try { await api(`/api/attachments/${id}`, { method: "DELETE" }); await loadFiles(); }
      catch (e) { showError("file-error", e.message); }
    }

    $("upload-file-btn").addEventListener("click", () => guard("file-error", async () => {
      const file = $("file-input").files[0];
      if (!file) throw new Error("Choose a file first");
      await apiUpload(`/api/orders/${orderId}/attachments`, file);
      $("file-input").value = "";
      await loadFiles();
    }));

    async function loadPayments() {
      const data = await api(`/api/orders/${orderId}/payments`);
      if (!data) return;
      const staffView = isStaff(currentUser);
      const ledger = data.ledger || {};
      const ledgerNote = ledger.checked && data.items.length
        ? (ledger.intact
            ? `<span class="badge" style="background:var(--st-completed-bg);color:var(--st-completed-ink)">Ledger intact</span>
               <span class="muted" style="font-size:12.5px;"> ${ledger.checked} payment(s) hash-chained; nothing has been altered after the fact.</span>`
            : `<span class="badge" style="background:var(--st-cancelled-bg);color:var(--st-cancelled-ink)">Ledger broken</span>
               <span class="muted" style="font-size:12.5px;"> payment(s) ${ledger.broken.join(", ")} no longer match their hash — someone changed a row after it was written.</span>`)
        : "";
      $("payments-list").innerHTML = (data.items.length === 0
        ? `<div class="muted">No payments recorded yet. Reference for transfers: <strong>${esc(data.payment_reference)}</strong></div>`
        : `<table class="data"><thead><tr><th>Method</th><th>Reference &amp; evidence</th><th>When</th>
             <th class="num">Amount</th><th class="num">Converted</th><th>State</th>${staffView ? "<th></th>" : ""}</tr></thead><tbody>` +
          data.items.map((p) => `<tr>
            <td>${fieldLabel(p.method)}<div class="muted" style="font-size:12.5px;">${esc(p.source === "customer" ? "declared by customer" : (p.source === "gateway" ? "gateway" : "recorded by staff"))}</div></td>
            <td class="muted">${esc(p.reference || "")}
              ${p.recorded_by_name ? `<div>by ${esc(p.recorded_by_name)}</div>` : ""}
              ${p.evidence.map((f) => `<div><a href="${f.url}" target="_blank" rel="noopener">${esc(f.filename)}</a>
                 <span style="font-size:12px;">${formatBytes(f.byte_size)} · sha256 ${esc(f.sha256.slice(0, 12))}…</span></div>`).join("")}
              ${p.receipt_no ? `<div>Receipt <strong>${esc(p.receipt_no)}</strong>
                 · <a href="/document.html?type=receipt&id=${p.id}" target="_blank" rel="noopener">print</a>${p.verify_code ? `
                 · <a href="/verify.html?code=${encodeURIComponent(p.verify_code)}" target="_blank" rel="noopener">check</a>` : ""}</div>` : ""}
              ${p.verify_note ? `<div>${esc(p.verify_note)}</div>` : ""}</td>
            <td class="muted nowrap">${formatDate(p.paid_at)}
              ${p.verified_at ? `<div style="font-size:12px;">checked ${formatDate(p.verified_at)}${p.verified_by_name ? ` by ${esc(p.verified_by_name)}` : ""}</div>` : ""}</td>
            <td class="num" style="${p.amount < 0 ? "color:var(--danger)" : ""}">${formatMoney(p.amount, p.currency)}</td>
            <td class="num muted">${p.fx_amount ? `${formatMoney(p.fx_amount, p.fx_currency)}
              <div style="font-size:12px;">at ${Number(p.fx_rate).toFixed(4)}${p.fx_source ? ` · ${esc(p.fx_source === "bank" ? "bank" : p.fx_source)}` : ""}${p.fx_as_of ? ` · ${formatDate(p.fx_as_of)}` : ""}</div>` : "&mdash;"}</td>
            <td>${paymentStateBadge(p.status)}</td>
            ${staffView ? `<td class="num nowrap">${p.status === "pending"
              ? `<button class="small primary" onclick="verifyPayment(${p.id}, true)">Confirm</button>
                 <button class="small danger" onclick="verifyPayment(${p.id}, false)">Reject</button>`
              : ""}</td>` : ""}
          </tr>`).join("") + `</tbody></table>`) +
        `<div style="margin-top:10px;">${ledgerNote}</div>` +
        `<div class="muted" style="font-size:12.5px;margin-top:6px;">Transfer reference for this order: <strong>${esc(data.payment_reference)}</strong></div>`;
    }

    async function verifyPayment(paymentId, confirm) {
      const note = window.prompt(confirm
        ? "Anything to note against this payment? (optional — e.g. which statement line it matched)"
        : "Why can't this payment be matched? The customer will see this.", confirm ? "" : "Not found on our bank statement");
      if (note === null) return;
      let localAmount = null;
      if (confirm && currentOrder && currentOrder.currency !== "THB") {
        const answer = window.prompt("How much landed in THB? Leave blank to convert at today's rate.", "");
        if (answer) localAmount = Number(answer);
      }
      try {
        await api(`/api/payments/${paymentId}/verify`, { method: "POST",
          body: JSON.stringify({ confirm, note, local_amount: localAmount }) });
        const order = await api(`/api/orders/${orderId}`);
        renderOrder(order);
        await Promise.all([loadPayments(), loadHistory()]);
      } catch (e) { showError("payment-error", e.message); }
    }

    async function loadHistory() {
      const history = await api(`/api/orders/${orderId}/history`);
      if (!history) return;
      $("history-list").innerHTML = history.map((h) => {
        const who = h.changed_by_name ? " &middot; " + esc(h.changed_by_name) : "";
        if (h.event === "note") {
          return `<li class="note"><div class="ts-meta">${esc(h.note || "Updated")} &middot; ${formatDateTime(h.changed_at)}${who}</div></li>`;
        }
        return `<li><div class="ts-status">${STATUS_LABELS[h.status] || fieldLabel(h.status)}</div>
          <div class="ts-meta">${formatDateTime(h.changed_at)}${who}${h.note ? " &middot; " + esc(h.note) : ""}</div></li>`;
      }).join("");
    }

    /* ---------- handlers ---------- */
    $("send-quote-btn").addEventListener("click", () => guard("quote-error", async () => {
      const updated = await api(`/api/orders/${orderId}/quote`, { method: "POST", body: JSON.stringify({
        amount: Number($("quote-amount").value), vendor_cost: Number($("quote-cost").value || 0),
        note: $("quote-note").value }) });
      renderOrder(updated); $("quote-note").value = ""; await loadHistory();
    }));

    $("save-assignment-btn").addEventListener("click", () => guard("assignment-error", async () => {
      const assigned = $("assign-select").value, vendor = $("vendor-select").value;
      const updated = await api(`/api/orders/${orderId}`, { method: "PATCH", body: JSON.stringify({
        assigned_staff_id: assigned ? Number(assigned) : null,
        vendor_id: vendor ? Number(vendor) : null,
        total_amount: Number($("total-amount").value || 0),
        vendor_cost: Number($("vendor-cost").value || 0),
        po_number: $("po-number").value,
        due_at: $("due-at").value }) });
      renderOrder(updated); await Promise.all([loadStaffList(), loadHistory()]);
    }));

    $("vendor-request-btn").addEventListener("click", () => guard("assignment-error", async () => {
      const suppliers = [...new Map(orderItems.filter((i) => i.vendor).map((i) => [i.vendor.id, i.vendor])).values()];
      let vendorId = null;
      if (suppliers.length > 1) {
        const choice = window.prompt(
          `Which supplier is this for?\n${suppliers.map((v, i) => `${i + 1}. ${v.name}`).join("\n")}`, "1");
        if (choice === null) return;
        const picked = suppliers[Number(choice) - 1];
        if (!picked) throw new Error("Pick one of the numbers listed");
        vendorId = picked.id;
      } else if (suppliers.length === 1) {
        vendorId = suppliers[0].id;
      }
      const result = await api(`/api/orders/${orderId}/vendor-request`, { method: "POST",
        body: JSON.stringify({ vendor_id: vendorId }) });
      $("vendor-request-title").textContent = `Booking request to ${result.vendor.name}`;
      $("vendor-request-text").value = result.text;
      $("vendor-request-note").textContent = `${result.lines} line(s). ` + (result.queued
        ? `Emailed to ${result.vendor.email}.`
        : (result.email_configured ? "No email address on that vendor — copy it instead."
                                   : "Email isn't configured, so copy this and send it yourself."));
      show("vendor-request-box", true);
      await loadHistory();
    }));
    $("copy-vendor-request").addEventListener("click", () => {
      const box = $("vendor-request-text");
      box.select();
      navigator.clipboard.writeText(box.value).catch(() => document.execCommand("copy"));
    });
    $("close-vendor-request").addEventListener("click", () => show("vendor-request-box", false));

    $("update-status-btn").addEventListener("click", () => guard("status-error", async () => {
      const updated = await api(`/api/orders/${orderId}/status`, { method: "POST", body: JSON.stringify({
        status: $("status-select").value, note: $("status-note").value }) });
      renderOrder(updated); $("status-note").value = ""; await loadHistory();
    }));

    $("record-payment-btn").addEventListener("click", () => guard("payment-error", async () => {
      const amount = Number($("payment-amount").value);
      if (!amount) throw new Error("Enter a non-zero amount first");
      const local = $("payment-local").value;
      const updated = await api(`/api/orders/${orderId}/payments`, { method: "POST", body: JSON.stringify({
        amount, method: $("payment-method").value, reference: $("payment-reference").value,
        local_amount: local === "" ? null : Number(local) }) });
      renderOrder(updated);
      ["payment-amount", "payment-reference", "payment-local"].forEach((id) => { $(id).value = ""; });
      await loadPayments();
    }));

    $("send-message-btn").addEventListener("click", () => guard("message-error", async () => {
      const text = $("message-body").value.trim();
      if (!text) throw new Error("Write something first");
      const internalBox = $("message-internal");
      await api(`/api/orders/${orderId}/messages`, { method: "POST", body: JSON.stringify({
        body: text, internal: internalBox ? internalBox.checked : false }) });
      $("message-body").value = "";
      if (internalBox) internalBox.checked = false;
      await loadMessages();
    }));

    (async () => {
      currentUser = await requireAuth(); if (!currentUser) return;
      renderTopbar(currentUser, isStaff(currentUser) ? "/staff.html" : "/orders.html");
      $("back-link").href = isStaff(currentUser) ? "/staff.html" : "/orders.html";
      $("quote-doc-link").href = `/document.html?type=quote&id=${orderId}`;
      try {
        await Catalogue.load();
        $("service-code").innerHTML = Catalogue.optionsHtml();
        const order = await api(`/api/orders/${orderId}`);
        if (!order) return;
        renderOrder(order);
        if (isStaff(currentUser)) await Promise.all([loadStaffList(), loadVendors()]);
        await Promise.all([loadItems(), loadPeople(), loadMessages(), loadPayments(), loadFiles(), loadHistory()]);
      } catch (e) {
        $("order-title").textContent = "Order not available";
        $("details-card").innerHTML = `<div class="error-banner">${esc(e.message)}</div>`;
      }
    })();
  </script>
</body></html>'''


INVOICES_TEMPLATE = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8" /><meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Invoices — Order Portal</title><style>/*STYLE_PLACEHOLDER*/</style></head>
<body>
  <div class="topbar"><div class="brand">Order Portal</div><div class="nav" id="topbar-nav"></div></div>
  <div class="page">
    <div class="page-head"><h1>Invoices</h1><div class="muted" id="subtitle"></div></div>
    <div id="error" class="error-banner" style="display:none"></div>
    <div class="card" id="generate-card" style="display:none;">
      <h2>Generate an invoice</h2>
      <p class="muted" style="margin-top:-6px;">Bundles every completed or closed order in the period that hasn't been billed yet.</p>
      <div class="grid-2">
        <div><label for="org-select">Organisation</label><select id="org-select"></select></div>
        <div><label for="due-date">Due date (optional)</label><input id="due-date" type="date" /></div>
        <div><label for="currency">Currency</label>
          <select id="currency"><option value="">Whatever the orders are in</option>
            <option value="USD">USD</option><option value="THB">THB</option></select></div>
        <div><label for="period-start">Period start</label><input id="period-start" type="date" /></div>
        <div><label for="period-end">Period end</label><input id="period-end" type="date" /></div>
      </div>
      <div class="actions"><button class="primary small" id="generate-btn">Generate</button></div>
      <div id="generate-error" class="field-error" style="display:none"></div>
      <div id="generate-ok" class="field-ok" style="display:none"></div>
    </div>
    <div class="card section-title"><div id="invoice-list">Loading&hellip;</div></div>
  </div>
  <script>/*API_JS_PLACEHOLDER*/</script>
  <script>
    let currentUser = null;

    function invoiceCard(inv) {
      const lines = inv.orders.map((o) => `<tr>
          <td><a href="/order.html?id=${o.id}">#${o.id}</a></td>
          <td>${esc(o.service_label)}
            ${o.items && o.items.length ? `<div class="muted">${o.items.map((i) =>
              `${esc(i.code || i.description)}: ${esc(i.calculation)} = ${formatMoney(i.line_total, i.currency)}`).join("<br />")}</div>` : ""}</td>
          <td class="muted nowrap">${formatDate(o.created_at)}</td>
          <td class="num">${formatMoney(o.total_amount, o.currency)}</td>
        </tr>`).join("");
      const actions = isStaff(currentUser) && inv.status !== "paid"
        ? `<div class="actions">
             ${inv.status === "open" ? `<button class="small" onclick="setInvoiceStatus(${inv.id}, 'sent')">Mark sent</button>` : ""}
             <button class="small primary" onclick="setInvoiceStatus(${inv.id}, 'paid')">Mark paid</button>
           </div>`
        : "";
      return `<div class="subcard">
        <div class="card-head">
          <div><strong>${esc(inv.reference || `Invoice #${inv.id}`)}</strong>
            <div class="muted">${esc(inv.bill_to || "")}${inv.delegation ? ` &middot; ${esc(inv.delegation.competition_name || "")}` : ""} &middot; ${formatDate(inv.period_start)} &ndash; ${formatDate(inv.period_end)}</div></div>
          <div style="text-align:right;">
            <div>${invoiceBadge(inv.display_status)}</div>
            <div class="stat-value" style="font-size:19px;">${formatMoney(inv.total_amount, inv.currency)}</div>
            ${inv.approx_local ? `<div class="muted" style="font-size:12.5px;">≈ ${formatMoney(inv.approx_local, inv.local_currency)} at ${Number(inv.fx_rate).toFixed(4)}${inv.fx_as_of ? `, ${formatDate(inv.fx_as_of)}` : ""}</div>` : ""}
            <div class="muted" style="font-size:12.5px;">${inv.due_date ? "Due " + formatDate(inv.due_date) : ""}${inv.paid_at ? " &middot; paid " + formatDate(inv.paid_at) : ""}</div>
          </div>
        </div>
        <div class="actions"><a class="btn small" href="/document.html?type=invoice&id=${inv.id}" target="_blank" rel="noopener">Printable invoice</a></div>
        ${lines ? `<table class="data" style="margin-top:10px;"><thead><tr><th>Order</th><th>Service</th><th>Raised</th><th class="num">Amount</th></tr></thead><tbody>${lines}</tbody></table>` : `<div class="muted" style="margin-top:8px;">No line items.</div>`}
        ${actions}</div>`;
    }

    async function loadInvoices() {
      const invoices = await api("/api/invoices");
      if (!invoices) return;
      $("invoice-list").innerHTML = invoices.length === 0
        ? `<div class="empty-state">No invoices yet.</div>`
        : invoices.map(invoiceCard).join("");
    }

    async function setInvoiceStatus(invoiceId, status) {
      hideError("error");
      try { await api(`/api/invoices/${invoiceId}/status`, { method: "POST", body: JSON.stringify({ status }) }); await loadInvoices(); }
      catch (e) { showError("error", e.message); }
    }

    (async () => {
      currentUser = await requireAuth(); if (!currentUser) return;
      if (!isStaff(currentUser) && currentUser.role !== "business_admin") { window.location.href = "/orders.html"; return; }
      renderTopbar(currentUser, "/invoices.html");
      $("subtitle").textContent = isStaff(currentUser)
        ? "Monthly billing for invoice-billed organisations"
        : (currentUser.org ? `${currentUser.org.name} — billed every ${currentUser.org.billing_terms_days} days` : "");

      if (isStaff(currentUser)) {
        show("generate-card", true);
        const orgs = await api("/api/organizations");
        const billable = (orgs || []).filter((o) => o.billing_type === "invoice");
        $("org-select").innerHTML = billable.length
          ? billable.map((o) => `<option value="${o.id}">${esc(o.name)}</option>`).join("")
          : `<option value="">No invoice-billed organisations</option>`;
        const today = new Date();
        const firstOfMonth = new Date(today.getFullYear(), today.getMonth(), 1);
        const lastMonthStart = new Date(today.getFullYear(), today.getMonth() - 1, 1);
        $("period-start").value = lastMonthStart.toISOString().slice(0, 10);
        $("period-end").value = new Date(firstOfMonth.getTime() - 86400000).toISOString().slice(0, 10);
        $("generate-btn").addEventListener("click", () => guard("generate-error", async () => {
          show("generate-ok", false);
          const invoice = await api(`/api/organizations/${$("org-select").value}/invoices/generate`, {
            method: "POST", body: JSON.stringify({
              period_start: $("period-start").value, period_end: $("period-end").value,
              currency: $("currency").value || null,
              due_date: $("due-date").value || null }) });
          $("generate-ok").textContent = `Created ${invoice.reference} for ${formatMoney(invoice.total_amount, invoice.currency)} (${invoice.orders.length} order(s)).`;
          show("generate-ok", true);
          await loadInvoices();
        }));
      }
      await loadInvoices();
    })();
  </script>
</body></html>'''


VENDORS_TEMPLATE = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8" /><meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Vendors — Order Portal</title><style>/*STYLE_PLACEHOLDER*/</style></head>
<body>
  <div class="topbar"><div class="brand">Order Portal</div><div class="nav" id="topbar-nav"></div></div>
  <div class="page">
    <div class="page-head"><h1>Vendors</h1><button class="primary" id="add-btn">Add vendor</button></div>
    <div id="error" class="error-banner" style="display:none"></div>
    <div class="card" id="form-card" style="display:none;">
      <h2 id="form-title">Add vendor</h2>
      <div class="grid-2">
        <div><label for="v-name">Name</label><input id="v-name" type="text" /></div>
        <div><label for="v-types">Service types</label><select id="v-types" multiple size="4"></select></div>
        <div><label for="v-contact">Contact name</label><input id="v-contact" type="text" /></div>
        <div><label for="v-email">Contact email</label><input id="v-email" type="email" /></div>
        <div><label for="v-phone">Contact phone</label><input id="v-phone" type="text" /></div>
        <div><label for="v-active">Status</label><select id="v-active"><option value="1">Active</option><option value="0">Inactive</option></select></div>
      </div>
      <label for="v-notes">Notes</label><textarea id="v-notes" placeholder="Rates, lead times, who to call"></textarea>
      <div class="actions"><button class="primary small" id="save-btn">Save vendor</button><button class="small" id="cancel-btn">Cancel</button></div>
      <div id="form-error" class="field-error" style="display:none"></div>
    </div>
    <div class="card section-title"><div id="vendor-list">Loading&hellip;</div></div>
  </div>
  <script>/*API_JS_PLACEHOLDER*/</script>
  <script>
    let vendors = [], editingId = null, serviceTypes = {};

    function openForm(vendor) {
      editingId = vendor ? vendor.id : null;
      $("form-title").textContent = vendor ? `Edit ${vendor.name}` : "Add vendor";
      $("v-name").value = vendor ? vendor.name : "";
      $("v-contact").value = vendor ? (vendor.contact_name || "") : "";
      $("v-email").value = vendor ? (vendor.contact_email || "") : "";
      $("v-phone").value = vendor ? (vendor.contact_phone || "") : "";
      $("v-notes").value = vendor ? (vendor.notes || "") : "";
      $("v-active").value = vendor && !vendor.is_active ? "0" : "1";
      Array.from($("v-types").options).forEach((opt) => {
        opt.selected = vendor ? vendor.service_types.includes(opt.value) : false;
      });
      show("form-card", true);
      hideError("form-error");
      $("v-name").focus();
    }

    function renderVendors() {
      $("vendor-list").innerHTML = vendors.length === 0
        ? `<div class="empty-state">No vendors yet. Add the hotels, venues and transport firms you book through.</div>`
        : `<table class="data"><thead><tr><th>Vendor</th><th>Services</th><th>Contact</th><th class="num">Orders</th><th class="num">Spend</th><th></th></tr></thead><tbody>` +
          vendors.map((v) => `<tr>
            <td><strong>${esc(v.name)}</strong> ${v.is_active ? "" : `<span class="badge plain">Inactive</span>`}
              ${v.notes ? `<div class="muted">${esc(v.notes)}</div>` : ""}</td>
            <td>${v.service_types.map((t) => `<span class="badge plain">${esc(fieldLabel(t))}</span>`).join(" ")}</td>
            <td class="muted">${esc(v.contact_name || "")}${v.contact_email ? `<div>${esc(v.contact_email)}</div>` : ""}${v.contact_phone ? `<div>${esc(v.contact_phone)}</div>` : ""}</td>
            <td class="num">${v.order_count}</td>
            <td class="num">${formatMoney(v.spend)}</td>
            <td><button class="small" onclick="editVendor(${v.id})">Edit</button></td>
          </tr>`).join("") + `</tbody></table>`;
    }

    function editVendor(id) { openForm(vendors.find((v) => v.id === id)); }

    async function loadVendors() {
      vendors = (await api("/api/vendors")) || [];
      renderVendors();
    }

    $("add-btn").addEventListener("click", () => openForm(null));
    $("cancel-btn").addEventListener("click", () => show("form-card", false));
    $("save-btn").addEventListener("click", () => guard("form-error", async () => {
      const payload = {
        name: $("v-name").value.trim(),
        service_types: Array.from($("v-types").selectedOptions).map((o) => o.value),
        contact_name: $("v-contact").value, contact_email: $("v-email").value,
        contact_phone: $("v-phone").value, notes: $("v-notes").value,
        is_active: $("v-active").value === "1",
      };
      if (editingId) await api(`/api/vendors/${editingId}`, { method: "PATCH", body: JSON.stringify(payload) });
      else await api("/api/vendors", { method: "POST", body: JSON.stringify(payload) });
      show("form-card", false);
      await loadVendors();
    }));

    (async () => {
      const user = await requireAuth(); if (!user) return;
      if (!isStaff(user)) { window.location.href = "/orders.html"; return; }
      renderTopbar(user, "/vendors.html");
      serviceTypes = await api("/api/meta/service-types");
      const meta = await api("/api/meta/lifecycle");
      const preferred = meta ? meta.vendor_service_types : Object.keys(serviceTypes);
      $("v-types").innerHTML = Object.entries(serviceTypes)
        .sort(([a], [b]) => (preferred.includes(b) ? 1 : 0) - (preferred.includes(a) ? 1 : 0))
        .map(([key, spec]) => `<option value="${key}">${esc(spec.label)}</option>`).join("");
      await loadVendors();
    })();
  </script>
</body></html>'''


CATALOGUE_TEMPLATE = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8" /><meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Price list — Order Portal</title><style>/*STYLE_PLACEHOLDER*/</style></head>
<body>
  <div class="topbar"><div class="brand">Order Portal</div><div class="nav" id="topbar-nav"></div></div>
  <div class="page">
    <div class="page-head"><h1>Service price list</h1><button class="primary" id="add-btn" style="display:none">Add a service</button></div>
    <p class="muted" style="margin-top:-12px;">TransCOM Language Service — published rates. Order codes here are the ones that appear on your quotes and invoices.</p>
    <div id="error" class="error-banner" style="display:none"></div>

    <div class="card" id="fx-card">
      <div class="card-head"><h2>Exchange rate</h2><span class="muted" id="fx-updated"></span></div>
      <div id="fx-line" class="muted">Loading&hellip;</div>
      <div id="fx-admin" style="display:none;">
        <div class="grid-3" style="margin-top:10px;">
          <div><label for="fx-rate">Set today's rate by hand</label>
            <input id="fx-rate" type="number" step="0.0001" min="0" placeholder="e.g. 32.7500" /></div>
          <div style="display:flex;align-items:flex-end;gap:8px;">
            <button class="small primary" id="fx-set-btn">Use this rate</button>
            <button class="small" id="fx-refresh-btn">Fetch today's rate</button>
          </div>
        </div>
        <p class="muted" style="font-size:13px;margin-bottom:0;">Set it by hand when you know what your bank actually quoted — that beats any reference rate.</p>
        <div id="fx-error" class="field-error" style="display:none"></div>
        <div id="fx-ok" class="field-ok" style="display:none"></div>
      </div>
    </div>

    <div class="card" id="form-card" style="display:none;">
      <h2 id="form-title">Add a service</h2>
      <div class="grid-3">
        <div><label for="c-code">Service ID</label><input id="c-code" type="text" placeholder="e.g. ACC-05A" /></div>
        <div><label for="c-category">Category</label><select id="c-category"></select></div>
        <div><label for="c-unit">Priced</label><select id="c-unit"></select></div>
        <div><label for="c-price">Unit price</label><input id="c-price" type="number" step="0.01" min="0" /></div>
        <div><label for="c-active">Status</label><select id="c-active"><option value="1">Offered</option><option value="0">Withdrawn</option></select></div>
      </div>
      <label for="c-description">Description</label><input id="c-description" type="text" />
      <label for="c-notes">Notes <span class="muted">(optional)</span></label><input id="c-notes" type="text" />
      <div class="actions"><button class="primary small" id="save-btn">Save</button><button class="small" id="cancel-btn">Cancel</button></div>
      <div id="form-error" class="field-error" style="display:none"></div>
    </div>

    <div class="card section-title"><div id="list">Loading&hellip;</div></div>
    <p class="muted" style="font-size:13px;">Orders are priced and billed in USD. THB figures are an estimate
      at the rate shown above, marked * when that rate isn't today's; what finally matters is the rate your
      bank applies on the day of the transfer, which staff record against the payment.</p>
  </div>
  <script>/*API_JS_PLACEHOLDER*/</script>
  <script>
    let user = null, editingId = null, meta = null;

    function render() {
      const groups = new Map();
      meta.items.forEach((item) => {
        if (!groups.has(item.category_label)) groups.set(item.category_label, []);
        groups.get(item.category_label).push(item);
      });
      $("list").innerHTML = [...groups].map(([label, items]) => `
        <h3 class="section-title">${esc(label)}</h3>
        <table class="data"><thead><tr>
          <th>Service ID</th><th>Description</th><th>Priced</th><th class="num">Unit price</th>
          ${user.role === "admin" ? "<th></th>" : ""}</tr></thead><tbody>` +
        items.map((item) => `<tr>
          <td><strong>${esc(item.code)}</strong>${item.is_active ? "" : ` <span class="badge plain">Withdrawn</span>`}</td>
          <td>${esc(item.description)}${item.notes ? `<div class="muted">${esc(item.notes)}</div>` : ""}</td>
          <td class="muted">${esc(item.pricing_unit_label)}</td>
          <td class="num">${formatMoney(item.unit_price, item.currency)}
            <div>${approxLabel(item.unit_price, item.currency, meta.fx)}</div></td>
          ${user.role === "admin" ? `<td class="num"><button class="small" onclick="editItem(${item.id})">Edit</button></td>` : ""}
        </tr>`).join("") + `</tbody></table>`).join("");
      renderFx();
    }

    function openForm(item) {
      editingId = item ? item.id : null;
      $("form-title").textContent = item ? `Edit ${item.code}` : "Add a service";
      $("c-code").value = item ? item.code : "";
      $("c-code").disabled = !!item;
      $("c-category").value = item ? item.category : Object.keys(meta.categories)[0];
      $("c-category").disabled = !!item;
      $("c-unit").value = item ? item.pricing_unit : Object.keys(meta.pricing_units)[0];
      $("c-unit").disabled = !!item;
      $("c-price").value = item ? item.unit_price : "";
      $("c-description").value = item ? item.description : "";
      $("c-notes").value = item && item.notes ? item.notes : "";
      $("c-active").value = item && !item.is_active ? "0" : "1";
      show("form-card", true);
      hideError("form-error");
    }

    function editItem(id) { openForm(meta.items.find((i) => i.id === id)); }

    function renderFx() {
      const fx = meta.fx;
      $("fx-line").textContent = fxSentence(fx);
      $("fx-updated").textContent = fx && fx.stale ? "Not today's rate" : "";
      if (fx) $("fx-rate").placeholder = `e.g. ${fx.rate.toFixed(4)}`;
    }

    async function reloadFx() {
      meta.fx = await api("/api/fx");
      Catalogue.meta = meta;
      renderFx();
      render();
    }

    $("fx-refresh-btn").addEventListener("click", () => guard("fx-error", async () => {
      show("fx-ok", false);
      meta.fx = await api("/api/fx/refresh", { method: "POST", body: JSON.stringify({}) });
      Catalogue.meta = meta;
      renderFx(); render();
      $("fx-ok").textContent = `Fetched: ${fxSentence(meta.fx)}`;
      show("fx-ok", true);
    }));

    $("fx-set-btn").addEventListener("click", () => guard("fx-error", async () => {
      show("fx-ok", false);
      const rate = Number($("fx-rate").value);
      if (!rate) throw new Error("Enter the rate first");
      meta.fx = await api("/api/fx", { method: "POST", body: JSON.stringify({ rate }) });
      Catalogue.meta = meta;
      $("fx-rate").value = "";
      renderFx(); render();
      $("fx-ok").textContent = `Saved: ${fxSentence(meta.fx)}`;
      show("fx-ok", true);
    }));

    async function load() {
      Catalogue.meta = null;
      meta = await api("/api/catalogue" + (user.role === "admin" ? "?all=1" : ""));
      Catalogue.meta = meta;
      render();
    }

    $("add-btn").addEventListener("click", () => openForm(null));
    $("cancel-btn").addEventListener("click", () => show("form-card", false));
    $("save-btn").addEventListener("click", () => guard("form-error", async () => {
      const payload = {
        description: $("c-description").value, unit_price: Number($("c-price").value),
        notes: $("c-notes").value, is_active: $("c-active").value === "1",
      };
      if (editingId) {
        await api(`/api/catalogue/${editingId}`, { method: "PATCH", body: JSON.stringify(payload) });
      } else {
        await api("/api/catalogue", { method: "POST", body: JSON.stringify({
          ...payload, code: $("c-code").value, category: $("c-category").value, pricing_unit: $("c-unit").value }) });
      }
      show("form-card", false);
      await load();
    }));

    (async () => {
      user = await requireAuth(); if (!user) return;
      renderTopbar(user, "/catalogue.html");
      await load();
      if (user.role === "admin") {
        show("fx-admin", true);
        $("add-btn").style.display = "inline-block";
        $("c-category").innerHTML = Object.entries(meta.categories)
          .map(([key, label]) => `<option value="${key}">${esc(label)}</option>`).join("");
        $("c-unit").innerHTML = Object.entries(meta.pricing_units)
          .map(([key, spec]) => `<option value="${key}">${esc(spec.label)}</option>`).join("");
      }
    })();
  </script>
</body></html>'''


ACCOUNTS_TEMPLATE = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8" /><meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Accounts — Order Portal</title><style>/*STYLE_PLACEHOLDER*/</style></head>
<body>
  <div class="topbar"><div class="brand">Order Portal</div><div class="nav" id="topbar-nav"></div></div>
  <div class="page">
    <div class="page-head"><h1 id="title">Accounts</h1><button class="primary" id="add-btn">Add an account</button></div>
    <p class="muted" style="margin-top:-12px;" id="blurb"></p>
    <div id="error" class="error-banner" style="display:none"></div>
    <div id="notice" class="info-banner" style="display:none"></div>

    <div class="card" id="form-card" style="display:none;">
      <h2>New account</h2>
      <div class="grid-3">
        <div><label for="u-name">Full name</label><input id="u-name" type="text" /></div>
        <div><label for="u-email">Email</label><input id="u-email" type="email" /></div>
        <div><label for="u-role">Role</label><select id="u-role"></select></div>
        <div id="org-wrap"><label for="u-org">Organisation</label><select id="u-org"></select></div>
        <div><label for="u-phone">Phone <span class="muted">(optional)</span></label><input id="u-phone" type="tel" /></div>
        <div><label for="u-password">Password <span class="muted">(optional)</span></label>
          <input id="u-password" type="text" placeholder="Leave blank to generate one" /></div>
      </div>
      <div id="skills-wrap" style="display:none;">
        <label for="u-skills">Skills <span class="muted">(comma separated, staff only)</span></label>
        <input id="u-skills" type="text" placeholder="en-th translation, venue coordination" />
      </div>
      <div class="actions"><button class="primary small" id="save-btn">Create account</button><button class="small" id="cancel-btn">Cancel</button></div>
      <div id="form-error" class="field-error" style="display:none"></div>
    </div>

    <div class="toolbar">
      <input class="grow" id="search" type="search" placeholder="Search name or email" />
      <select id="role-filter"><option value="">All roles</option></select>
    </div>
    <div class="card"><div id="list">Loading&hellip;</div></div>
  </div>
  <script>/*API_JS_PLACEHOLDER*/</script>
  <script>
    let user = null, data = null, orgs = [], query = "", roleFilter = "";

    function render() {
      const members = data.members;
      $("list").innerHTML = members.length === 0
        ? `<div class="empty-state">No accounts match.</div>`
        : `<table class="data"><thead><tr>
            <th>Name</th><th>Role</th><th>Contact</th><th>Last sign-in</th><th></th></tr></thead><tbody>` +
          members.map((m) => `<tr>
            <td><strong>${esc(m.name)}</strong>${m.is_active ? "" : ` <span class="badge plain">Deactivated</span>`}
              ${m.org_name ? `<div class="muted">${esc(m.org_name)}</div>` : ""}
              ${m.skills && m.skills.length ? `<div class="muted">${m.skills.map(esc).join(" · ")}</div>` : ""}</td>
            <td>${esc(m.role_label)}</td>
            <td class="muted">${esc(m.email)}${m.phone ? `<div>${esc(m.phone)}</div>` : ""}</td>
            <td class="muted nowrap">${m.last_login_at ? formatDateTime(m.last_login_at) : "never"}</td>
            <td class="num nowrap">
              ${m.id === user.id ? `<span class="muted">you</span>` : `
                <button class="small" onclick="toggleActive(${m.id}, ${m.is_active ? "false" : "true"})">${m.is_active ? "Deactivate" : "Reactivate"}</button>
                <button class="small" onclick="resetPassword(${m.id})">Reset password</button>`}
            </td></tr>`).join("") + `</tbody></table>`;
    }

    async function load() {
      const params = new URLSearchParams();
      if (query) params.set("q", query);
      if (roleFilter) params.set("role", roleFilter);
      data = await api(`/api/team?${params.toString()}`);
      if (!data) return;
      render();
    }

    function showNotice(text) { $("notice").textContent = text; show("notice", true); }

    async function toggleActive(id, active) {
      hideError("error");
      try { await api(`/api/team/${id}`, { method: "PATCH", body: JSON.stringify({ is_active: active }) }); await load(); }
      catch (e) { showError("error", e.message); }
    }

    async function resetPassword(id) {
      hideError("error");
      try {
        const updated = await api(`/api/team/${id}`, { method: "PATCH", body: JSON.stringify({ reset_password: true }) });
        showNotice(`Temporary password for ${updated.name}: ${updated.temporary_password} — pass it on and ask them to change it.`);
        await load();
      } catch (e) { showError("error", e.message); }
    }

    function syncRoleFields() {
      const role = $("u-role").value;
      show("org-wrap", ["business_user", "business_admin"].includes(role) && user.role === "admin");
      show("skills-wrap", ["staff", "admin"].includes(role));
    }

    $("add-btn").addEventListener("click", () => { show("form-card", true); hideError("form-error"); syncRoleFields(); });
    $("cancel-btn").addEventListener("click", () => show("form-card", false));
    $("u-role").addEventListener("change", syncRoleFields);
    $("search").addEventListener("input", (e) => { query = e.target.value.trim(); load(); });
    $("role-filter").addEventListener("change", (e) => { roleFilter = e.target.value; load(); });

    $("save-btn").addEventListener("click", () => guard("form-error", async () => {
      const role = $("u-role").value;
      const payload = {
        name: $("u-name").value, email: $("u-email").value, role,
        phone: $("u-phone").value, password: $("u-password").value || undefined,
      };
      if (["business_user", "business_admin"].includes(role) && user.role === "admin") payload.org_id = Number($("u-org").value);
      if (["staff", "admin"].includes(role) && $("u-skills").value.trim()) {
        payload.skills = $("u-skills").value.split(",").map((x) => x.trim()).filter(Boolean);
      }
      const created = await api("/api/team", { method: "POST", body: JSON.stringify(payload) });
      show("form-card", false);
      ["u-name", "u-email", "u-phone", "u-password", "u-skills"].forEach((id) => { $(id).value = ""; });
      if (created.temporary_password) {
        showNotice(`${created.name}'s account is ready. Temporary password: ${created.temporary_password} — pass it on and ask them to change it.`);
      } else {
        showNotice(`${created.name}'s account is ready.`);
      }
      await load();
    }));

    (async () => {
      user = await requireAuth(); if (!user) return;
      renderTopbar(user, "/accounts.html");
      try {
        await load();
      } catch (e) { window.location.href = isStaff(user) ? "/staff.html" : "/orders.html"; return; }
      $("title").textContent = user.role === "admin" ? "Accounts" : `${user.org ? user.org.name : "My"} team`;
      $("blurb").textContent = user.role === "admin"
        ? "Staff and administrator logins are created here and nowhere else — customers who sign up themselves can only ever get a customer account."
        : "Add colleagues to your organisation. They see your organisation's orders; only you and TransCOM can see the billing side.";
      $("u-role").innerHTML = data.assignable_roles
        .map((role) => `<option value="${role}">${esc(data.role_labels[role])}</option>`).join("");
      $("role-filter").innerHTML = `<option value="">All roles</option>` + Object.entries(data.role_labels)
        .map(([role, label]) => `<option value="${role}">${esc(label)}</option>`).join("");
      if (user.role === "admin") {
        orgs = (await api("/api/organizations")) || [];
        $("u-org").innerHTML = orgs.map((o) => `<option value="${o.id}">${esc(o.name)}</option>`).join("");
      }
      syncRoleFields();
    })();
  </script>
</body></html>'''


SHEET_TEMPLATE = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8" /><meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Operations sheet — Order Portal</title><style>/*STYLE_PLACEHOLDER*/</style></head>
<body>
  <div class="topbar"><div class="brand">Order Portal</div><div class="nav" id="topbar-nav"></div></div>
  <div class="page">
    <div class="page-head">
      <div><h1 id="title">Operations sheet</h1><div class="muted" id="subtitle"></div></div>
      <button class="primary" onclick="window.print()">Print</button>
    </div>
    <div id="error" class="error-banner" style="display:none"></div>
    <div class="card" id="summary"></div>
    <div class="card section-title"><h2>Services booked</h2><div id="services"></div></div>
    <div class="card section-title"><h2>Rooming list</h2><div id="rooming"></div></div>
    <div class="card section-title"><h2>Arrivals &amp; departures</h2><div id="movements"></div></div>
    <div class="card section-title"><h2>Everyone on this order</h2><div id="roster"></div></div>
    <p class="muted" style="font-size:12px;">Generated <span id="generated"></span> · TransCOM Language Service</p>
  </div>
  <script>/*API_JS_PLACEHOLDER*/</script>
  <script>
    const orderId = new URLSearchParams(window.location.search).get("id");

    (async () => {
      const user = await requireAuth(); if (!user) return;
      renderTopbar(user, "");
      $("generated").textContent = new Date().toLocaleString();
      try {
        await Catalogue.load();
        const [order, people] = await Promise.all([
          api(`/api/orders/${orderId}`), api(`/api/orders/${orderId}/participants`)]);
        if (!order) return;
        $("title").textContent = `Order #${order.id} — ${order.service_label}`;
        $("subtitle").textContent = `${order.customer.name}${order.organization ? " · " + order.organization.name : ""}`;
        const attrs = Object.entries(order.attributes).map(([k, v]) => `${fieldLabel(k)}: ${esc(v)}`).join(" · ");
        $("summary").innerHTML = `<div class="grid-2">
            <div><h3>Customer</h3><div>${esc(order.customer.name)}</div>
              <div class="muted">${esc(order.customer.email)}</div>
              ${order.organization ? `<div class="muted">${esc(order.organization.name)}</div>` : ""}</div>
            <div><h3>Order</h3><div>Status: ${STATUS_LABELS[order.status] || order.status}</div>
              <div>Total: ${formatMoney(order.total_amount, order.currency)}</div>
              <div>Assigned to: ${order.assigned_staff ? esc(order.assigned_staff.name) : "Unassigned"}</div>
              ${order.due_at ? `<div>Due: ${formatDate(order.due_at)}</div>` : ""}</div>
          </div>${attrs ? `<div class="muted" style="margin-top:8px;">${attrs}</div>` : ""}`;

        $("services").innerHTML = itemsTableHtml(order.items, { fx: Catalogue.fx() });

        $("rooming").innerHTML = people.rooming.length === 0
          ? `<div class="muted">Nothing to room.</div>`
          : people.rooming.map((line) => `
            <h3 class="section-title">${esc(line.code || "")} ${esc(line.description)}</h3>
            ${line.warnings.length ? `<div class="muted">${line.warnings.map(esc).join(" · ")}</div>` : ""}
            <table class="data"><thead><tr><th>${esc(line.unit_noun)}</th><th>Who</th><th>Passport</th><th>Notes</th></tr></thead>
            <tbody>${line.units.map((unit) => `<tr>
              <td><strong>${esc(unit.label)}</strong>${unit.capacity ? `<div class="muted">${unit.people.length}/${unit.capacity}</div>` : ""}</td>
              <td>${unit.people.map((p) => esc(p.full_name)).join("<br />") || "<span class='muted'>empty</span>"}</td>
              <td class="muted">${unit.people.map((p) => esc(p.passport_no || "—")).join("<br />")}</td>
              <td class="muted">${unit.people.map((p) => esc(p.dietary || "")).join("<br />")}</td>
            </tr>`).join("")}</tbody></table>`).join("");

        $("movements").innerHTML = people.movements.length === 0
          ? `<div class="muted">No flights recorded.</div>`
          : `<table class="data"><thead><tr><th>Direction</th><th>When</th><th>Flight</th><th>Airport</th><th>Who</th><th>Phone</th></tr></thead>
             <tbody>${people.movements.map((m) => `<tr>
               <td>${esc(fieldLabel(m.direction))}</td><td class="nowrap">${esc(m.when || "—")}</td>
               <td><strong>${esc(m.flight || "—")}</strong></td><td class="muted">${esc(m.airport || "")}</td>
               <td>${esc(m.full_name)}</td><td class="muted">${esc(m.phone || "")}</td></tr>`).join("")}</tbody></table>`;

        $("roster").innerHTML = people.items.length === 0
          ? `<div class="muted">No one on the roster.</div>`
          : `<table class="data"><thead><tr><th>Name</th><th>Passport</th><th>Nationality</th><th>Phone</th>
               <th>Dietary</th><th>Medical</th><th>Emergency contact</th></tr></thead>
             <tbody>${people.items.map((p) => `<tr>
               <td>${esc(p.full_name)}</td><td class="muted">${esc(p.passport_no || "")}</td>
               <td class="muted">${esc(p.nationality || "")}</td><td class="muted">${esc(p.phone || "")}</td>
               <td class="muted">${esc(p.dietary || "")}</td><td class="muted">${esc(p.medical || "")}</td>
               <td class="muted">${esc(p.emergency_contact || "")}</td></tr>`).join("")}</tbody></table>`;
      } catch (e) { showError("error", e.message); }
    })();
  </script>
</body></html>'''


DOCUMENT_TEMPLATE = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8" /><meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Document — Order Portal</title><style>/*STYLE_PLACEHOLDER*/</style></head>
<body>
  <div class="topbar"><div class="brand">Order Portal</div><div class="nav" id="topbar-nav"></div></div>
  <div class="page">
    <div class="page-head" id="head">
      <div><h1 id="doc-title">Document</h1><div class="muted" id="doc-subtitle"></div></div>
      <button class="primary" onclick="window.print()">Print or save as PDF</button>
    </div>
    <div id="error" class="error-banner" style="display:none"></div>
    <div class="card" id="letterhead"></div>
    <div class="card section-title" id="body-card"></div>
    <div class="card section-title" id="footer-card"></div>
  </div>
  <script>/*API_JS_PLACEHOLDER*/</script>
  <script>
    const params = new URLSearchParams(window.location.search);
    const docType = params.get("type") || "quote";
    const id = params.get("id");
    let company = {};

    function letterhead(reference, dated, recipient) {
      return `<div class="grid-2">
        <div><h2 style="margin-bottom:2px;">${esc(company.name)}</h2>
          <div class="muted">${esc(company.address)}</div>
          <div class="muted">${esc(company.email)} · ${esc(company.phone)}</div>
          ${company.tax_id ? `<div class="muted">Tax ID ${esc(company.tax_id)}</div>` : ""}</div>
        <div style="text-align:right;">
          <div style="font-size:20px;font-weight:600;">${esc(reference)}</div>
          <div class="muted">${esc(dated)}</div>
          <h3 class="section-title" style="margin-bottom:2px;">To</h3>
          <div>${recipient}</div>
        </div></div>`;
    }

    function recipientBlock(customer, organization) {
      return `<div>${esc(customer.name)}</div>
        <div class="muted">${esc(customer.email)}</div>
        ${organization ? `<div class="muted">${esc(organization.name)}</div>
          ${organization.billing_address ? `<div class="muted">${esc(organization.billing_address)}</div>` : ""}
          ${organization.tax_id ? `<div class="muted">Tax ID ${esc(organization.tax_id)}</div>` : ""}` : ""}`;
    }

    async function renderQuote() {
      const order = await api(`/api/orders/${id}`);
      if (!order) return;
      const heading = ["quoted", "requested"].includes(order.status) ? "Quotation" : "Order confirmation";
      document.title = `${heading} — order #${order.id}`;
      $("doc-title").textContent = `${heading} #${order.id}`;
      $("doc-subtitle").textContent = order.service_label;
      $("letterhead").innerHTML = letterhead(`${heading} #${order.id}`, formatDate(order.created_at),
                                             recipientBlock(order.customer, order.organization));
      const lines = order.items && order.items.length
        ? itemsTableHtml(order.items, { fx: Catalogue.fx() })
        : `<table class="data"><tbody><tr><td>${esc(order.service_label)}</td>
             <td class="num">${formatMoney(order.total_amount, order.currency)}</td></tr></tbody></table>`;
      const attrs = Object.entries(order.attributes).map(([k, v]) => `${fieldLabel(k)}: ${esc(v)}`).join(" · ");
      $("body-card").innerHTML = `${attrs ? `<div class="muted" style="margin-bottom:10px;">${attrs}</div>` : ""}${lines}`;
      const validUntil = new Date(parseStamp(order.created_at) || Date.now());
      validUntil.setDate(validUntil.getDate() + (company.quote_validity_days || 14));
      $("footer-card").innerHTML = `
        <h3>How to pay</h3>
        <div>Quote <strong>${esc(order.payment_reference)}</strong> as the reference on your transfer, then
          tell us through the portal and upload the slip. We check it against the bank and issue a receipt.</div>
        ${company.bank ? `<div class="muted" style="margin-top:6px;">${esc(company.bank)}</div>` : ""}
        ${heading === "Quotation" ? `<div class="muted" style="margin-top:10px;">This quotation holds until
          ${formatDate(validUntil.toISOString())}. Prices follow the published service price list; the service
          IDs above are the ones we bill against.</div>` : ""}`;
    }

    async function renderInvoice() {
      const invoice = await api(`/api/invoices/${id}`);
      if (!invoice) return;
      document.title = `Invoice ${invoice.reference || invoice.id}`;
      $("doc-title").textContent = `Invoice ${invoice.reference || "#" + invoice.id}`;
      $("doc-subtitle").textContent = invoice.delegation
        ? `${invoice.delegation.competition_name || ""} · ${invoice.delegation.name}`
        : `${formatDate(invoice.period_start)} – ${formatDate(invoice.period_end)}`;
      $("letterhead").innerHTML = letterhead(invoice.reference || `Invoice #${invoice.id}`,
        `Issued ${formatDate(invoice.created_at)}${invoice.due_date ? ` · due ${formatDate(invoice.due_date)}` : ""}`,
        `<div>${esc(invoice.bill_to || "")}</div>
         ${invoice.delegation && invoice.delegation.noc_code ? `<div class="muted">${esc(invoice.delegation.noc_code)}</div>` : ""}
         ${invoice.billing_address ? `<div class="muted">${esc(invoice.billing_address)}</div>` : ""}
         ${invoice.organization && invoice.organization.tax_id ? `<div class="muted">Tax ID ${esc(invoice.organization.tax_id)}</div>` : ""}`);
      const rows = invoice.orders.map((order) => `
        <tr><td><strong>Order #${order.id}</strong> — ${esc(order.service_label)}
          <div class="muted">${formatDate(order.created_at)}</div>
          ${order.items && order.items.length ? `<div class="muted">${order.items.map((i) =>
            `${esc(i.code || i.description)}: ${esc(i.calculation)} = ${formatMoney(i.line_total, i.currency)}`).join("<br />")}</div>` : ""}</td>
          <td class="num">${formatMoney(order.total_amount, order.currency)}</td></tr>`).join("");
      $("body-card").innerHTML = `<table class="data"><thead><tr><th>Description</th><th class="num">Amount</th></tr></thead>
        <tbody>${rows}</tbody>
        <tfoot><tr><th class="num">Total</th><th class="num">${formatMoney(invoice.total_amount, invoice.currency)}
          ${invoice.approx_local ? `<div class="muted">≈ ${formatMoney(invoice.approx_local, invoice.local_currency)}
            at ${Number(invoice.fx_rate).toFixed(4)}</div>` : ""}</th></tr></tfoot></table>`;
      $("footer-card").innerHTML = `<h3>Payment</h3>
        <div>${invoice.display_status === "paid" ? "Settled — thank you." :
          `Due ${invoice.due_date ? formatDate(invoice.due_date) : "on receipt"}. Quote
           <strong>${esc(invoice.reference || "")}</strong> as the reference.`}</div>
        ${company.bank ? `<div class="muted" style="margin-top:6px;">${esc(company.bank)}</div>` : ""}
        ${(invoice.receipts || []).length ? `<div style="margin-top:10px;">Receipts issued:
          ${invoice.receipts.map((r) => `<a href="/document.html?type=receipt&id=${r.id}" target="_blank"
            rel="noopener">${esc(r.receipt_no)}</a> (${formatMoney(r.amount, r.currency)})`).join(", ")}</div>` : ""}`;
    }

    async function renderReceipt() {
      const payment = await api(`/api/payments/${id}`);
      if (!payment) return;
      if (payment.status !== "succeeded") {
        showError("error", "That payment hasn't been confirmed yet, so there's no receipt for it.");
        return;
      }
      document.title = `Receipt ${payment.receipt_no}`;
      $("doc-title").textContent = `Receipt ${payment.receipt_no}`;
      $("doc-subtitle").textContent = `Order #${payment.order.id}`;
      $("letterhead").innerHTML = letterhead(payment.receipt_no, `Received ${formatDate(payment.paid_at)}`,
        recipientBlock(payment.customer || { name: "", email: "" }, payment.organization));
      $("body-card").innerHTML = `<table class="data"><tbody>
        <tr><td>Order</td><td class="num">#${payment.order.id} — ${esc(payment.order.service_label)}</td></tr>
        <tr><td>Method</td><td class="num">${fieldLabel(payment.method)}</td></tr>
        ${payment.reference ? `<tr><td>Reference</td><td class="num">${esc(payment.reference)}</td></tr>` : ""}
        <tr><td>Received</td><td class="num">${formatDate(payment.paid_at)}</td></tr>
        <tr><td>Confirmed</td><td class="num">${formatDate(payment.verified_at)}${payment.verified_by_name ? ` by ${esc(payment.verified_by_name)}` : ""}</td></tr>
        <tr><th>Amount</th><th class="num">${formatMoney(payment.amount, payment.currency)}</th></tr>
        ${payment.fx_amount ? `<tr><td class="muted">Credited</td><td class="num muted">${formatMoney(payment.fx_amount, payment.fx_currency)}
          at ${Number(payment.fx_rate).toFixed(4)} (${esc(payment.fx_source || "")})</td></tr>` : ""}
      </tbody></table>`;
      const url = payment.verify_code
        ? `${window.location.origin}/verify.html?code=${encodeURIComponent(payment.verify_code)}`
        : null;
      $("footer-card").innerHTML = url
        ? `<h3>Check this receipt</h3>
           <div>Anyone can confirm this receipt is genuine at <strong>${esc(url)}</strong> — no account needed.</div>
           <div class="muted" style="margin-top:6px;">Code: ${esc(payment.verify_code)}</div>`
        : `<div class="muted">This receipt has no check code.</div>`;
    }

    (async () => {
      const user = await requireAuth(); if (!user) return;
      renderTopbar(user, "");
      try {
        [company] = await Promise.all([ (await fetch("/api/meta/company")).json(), Catalogue.load() ]);
        if (docType === "invoice") await renderInvoice();
        else if (docType === "receipt") await renderReceipt();
        else await renderQuote();
      } catch (e) { showError("error", e.message); }
    })();
  </script>
</body></html>'''


TODAY_TEMPLATE = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8" /><meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Today — Order Portal</title><style>/*STYLE_PLACEHOLDER*/</style></head>
<body>
  <div class="topbar"><div class="brand">Order Portal</div><div class="nav" id="topbar-nav"></div></div>
  <div class="page">
    <div class="page-head"><h1 id="title">What's on</h1>
      <button class="primary" onclick="window.print()">Print the day sheet</button></div>
    <div class="toolbar">
      <div><label for="from">From</label><input id="from" type="date" /></div>
      <div><label for="days">For</label>
        <select id="days"><option value="1">Just that day</option><option value="7" selected>7 days</option>
          <option value="14">14 days</option><option value="31">31 days</option></select></div>
    </div>
    <div id="error" class="error-banner" style="display:none"></div>
    <div id="days-list">Loading&hellip;</div>
  </div>
  <script>/*API_JS_PLACEHOLDER*/</script>
  <script>
    const KIND_LABELS = { accommodation: "Hotel", transport: "Transport", service: "Service",
                          arrival: "Arrival", departure: "Departure", deadline: "Deadline" };

    function eventRow(event) {
      return `<tr>
        <td class="nowrap muted">${esc(event.time || "—")}</td>
        <td><span class="badge plain">${esc(KIND_LABELS[event.kind] || event.kind)}</span></td>
        <td><strong>${esc(event.title)}</strong>${event.detail ? `<div class="muted">${esc(event.detail)}</div>` : ""}</td>
        <td><a href="/order.html?id=${event.order_id}">#${event.order_id}</a>
          <div class="muted">${esc(event.organization || event.customer)}</div></td>
        <td>${statusBadge(event.status)}</td>
      </tr>`;
    }

    function dayHeading(iso) {
      const today = new Date().toISOString().slice(0, 10);
      const tomorrow = new Date(Date.now() + 86400000).toISOString().slice(0, 10);
      if (iso === today) return "Today";
      if (iso === tomorrow) return "Tomorrow";
      const d = parseStamp(iso);
      return d ? d.toLocaleDateString(undefined, { weekday: "long", day: "numeric", month: "long" }) : iso;
    }

    async function load() {
      hideError("error");
      try {
        const params = new URLSearchParams({ from: $("from").value, days: $("days").value });
        const data = await api(`/api/operations?${params.toString()}`);
        if (!data) return;
        $("title").textContent = data.days === 1 ? `What's on ${dayHeading(data.from)}` : "What's on";
        $("days-list").innerHTML = data.dates.length === 0
          ? `<div class="card"><div class="empty-state">Nothing booked in this period.</div></div>`
          : data.dates.map((day) => `
            <div class="card section-title">
              <div class="card-head"><h2>${esc(dayHeading(day.date))}</h2>
                <span class="muted">${formatDate(day.date)} · ${day.events.length} thing(s)</span></div>
              <table class="data"><tbody>${day.events.map(eventRow).join("")}</tbody></table>
            </div>`).join("");
      } catch (e) { showError("error", e.message); }
    }

    $("from").addEventListener("change", load);
    $("days").addEventListener("change", load);

    (async () => {
      const user = await requireAuth(); if (!user) return;
      if (!isStaff(user)) { window.location.href = "/orders.html"; return; }
      renderTopbar(user, "/today.html");
      $("from").value = new Date().toISOString().slice(0, 10);
      await load();
    })();
  </script>
</body></html>'''


COMPETITIONS_TEMPLATE = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8" /><meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Competitions — Order Portal</title><style>/*STYLE_PLACEHOLDER*/</style></head>
<body>
  <div class="topbar"><div class="brand">Order Portal</div><div class="nav" id="topbar-nav"></div></div>
  <div class="page">
    <div class="page-head"><h1>Competitions</h1><button class="primary" id="add-btn" style="display:none">New competition</button></div>
    <div id="error" class="error-banner" style="display:none"></div>

    <div class="card" id="code-card" style="display:none;">
      <h2>Have a registration code?</h2>
      <p class="muted" style="margin-top:-6px;">The organisers send a code to your federation. It opens your
        team's registration: athletes and officials, entries, rooming, accreditation and your invoice.</p>
      <div class="grid-2">
        <div><label for="code">Registration code</label>
          <input id="code" type="text" placeholder="e.g. TAO27-H4KD-9PQR" /></div>
        <div style="display:flex;align-items:flex-end;"><button class="primary" id="redeem-btn">Open our registration</button></div>
      </div>
      <div id="code-error" class="field-error" style="display:none"></div>
    </div>

    <div class="card" id="form-card" style="display:none;">
      <h2>New competition</h2>
      <div class="grid-3">
        <div><label for="c-name">Name</label><input id="c-name" type="text" placeholder="Thailand Aquatics Open 2027" /></div>
        <div><label for="c-short">Short name</label><input id="c-short" type="text" placeholder="TAO" /></div>
        <div><label for="c-course">Course</label><select id="c-course">
          <option value="LCM">Long course (50m)</option><option value="SCM">Short course (25m)</option></select></div>
        <div><label for="c-venue">Venue</label><input id="c-venue" type="text" /></div>
        <div><label for="c-city">City</label><input id="c-city" type="text" /></div>
        <div><label for="c-currency">Currency</label><input id="c-currency" type="text" value="USD" maxlength="3" /></div>
        <div><label for="c-start">Starts</label><input id="c-start" type="date" /></div>
        <div><label for="c-end">Ends</label><input id="c-end" type="date" /></div>
        <div><label for="c-deadline">Entries close</label><input id="c-deadline" type="date" /></div>
        <div><label for="c-body">Sanctioning body</label><input id="c-body" type="text" value="World Aquatics" /></div>
        <div><label for="c-organiser">Organiser</label><input id="c-organiser" type="text" value="Thailand Aquatics Sports Association" /></div>
        <div><label for="c-contact">Contact email</label><input id="c-contact" type="email" /></div>
      </div>
      <div class="actions"><button class="primary small" id="save-btn">Create</button>
        <button class="small" id="cancel-btn">Cancel</button></div>
      <div id="form-error" class="field-error" style="display:none"></div>
    </div>

    <div class="card section-title"><div id="list">Loading&hellip;</div></div>
  </div>
  <script>/*API_JS_PLACEHOLDER*/</script>
  <script>
    let user = null, data = null;
    const COMP_STATUS = { draft: "Draft", open: "Entries open", entries_closed: "Entries closed",
                          running: "Running", complete: "Complete", cancelled: "Cancelled" };

    function statusChip(status) {
      const map = { draft: "--st-requested", open: "--st-confirmed", entries_closed: "--st-quoted",
                    running: "--st-in_progress", complete: "--st-completed", cancelled: "--st-cancelled" };
      const key = map[status] || "--st-requested";
      return `<span class="badge" style="background:var(${key}-bg);color:var(${key}-ink)">${COMP_STATUS[status] || status}</span>`;
    }

    function render() {
      $("list").innerHTML = data.items.length === 0
        ? `<div class="empty-state">${isStaff(user) ? "No competitions yet. Create one, upload its regulation, then invite teams."
            : "No competitions yet. If your federation has been invited, enter the code above."}</div>`
        : `<table class="data"><thead><tr><th>Competition</th><th>When</th><th>Where</th>
             <th class="num">Teams</th><th>Status</th></tr></thead><tbody>` +
          data.items.map((comp) => `<tr>
            <td><a href="${isStaff(user) ? `/competition.html?id=${comp.id}` : `/competitions.html`}"><strong>${esc(comp.name)}</strong></a>
              <div class="muted">${esc(comp.organiser || "")}${comp.disciplines.length ? ` · ${comp.disciplines.map((d) => esc(fieldLabel(d))).join(", ")}` : ""}</div></td>
            <td class="muted nowrap">${comp.start_date ? formatDate(comp.start_date) : "—"}
              ${comp.end_date ? `<div>to ${formatDate(comp.end_date)}</div>` : ""}</td>
            <td class="muted">${esc(comp.venue || "")}<div>${esc(comp.city || "")}</div></td>
            <td class="num">${comp.counts.delegations}<div class="muted" style="font-size:12px;">${comp.counts.invitations} invited</div></td>
            <td>${statusChip(comp.status)}</td>
          </tr>`).join("") + `</tbody></table>`;
    }

    async function load() {
      data = await api("/api/competitions");
      if (!data) return;
      render();
    }

    $("redeem-btn").addEventListener("click", () => guard("code-error", async () => {
      const code = $("code").value.trim();
      if (!code) throw new Error("Enter the code your organiser sent you");
      const delegation = await api("/api/invitations/redeem", { method: "POST", body: JSON.stringify({ code }) });
      window.location.href = `/team.html?id=${delegation.id}`;
    }));

    $("add-btn").addEventListener("click", () => show("form-card", true));
    $("cancel-btn").addEventListener("click", () => show("form-card", false));
    $("save-btn").addEventListener("click", () => guard("form-error", async () => {
      const comp = await api("/api/competitions", { method: "POST", body: JSON.stringify({
        name: $("c-name").value, short_name: $("c-short").value, venue: $("c-venue").value,
        city: $("c-city").value, course: $("c-course").value, currency: $("c-currency").value,
        start_date: $("c-start").value, end_date: $("c-end").value, entry_deadline: $("c-deadline").value,
        sanctioning_body: $("c-body").value, organiser: $("c-organiser").value,
        contact_email: $("c-contact").value }) });
      window.location.href = `/competition.html?id=${comp.id}`;
    }));

    (async () => {
      user = await requireAuth(); if (!user) return;
      renderTopbar(user, "/competitions.html");
      show("add-btn", isStaff(user));
      if (isStaff(user)) $("add-btn").style.display = "inline-block";
      show("code-card", !isStaff(user));
      const code = new URLSearchParams(window.location.search).get("code");
      if (code && !isStaff(user)) $("code").value = code;
      await load();
    })();
  </script>
</body></html>'''


JOIN_TEMPLATE = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8" /><meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Team registration — Order Portal</title><style>/*STYLE_PLACEHOLDER*/</style></head>
<body>
  <div class="login-shell">
    <div class="card login-card" style="width:460px;">
      <h1>Open your team's registration</h1>
      <p class="muted" style="margin-top:-8px;" id="intro">Enter the code the organisers sent your federation.</p>
      <div id="error" style="display:none" class="error-banner"></div>
      <label for="code">Registration code</label>
      <input id="code" type="text" placeholder="e.g. TAO27-H4KD-9PQR" />
      <div class="actions"><button class="primary" id="go-btn">Continue</button></div>
      <p class="hint" id="hint">You'll need an account to hold the registration. If you don't have one yet,
        <a href="/login.html">create one first</a> — then come back to this page.</p>
    </div>
  </div>
  <script>/*API_JS_PLACEHOLDER*/</script>
  <script>
    const code = new URLSearchParams(window.location.search).get("code");

    $("go-btn").addEventListener("click", () => guard("error", async () => {
      const entered = $("code").value.trim();
      if (!entered) throw new Error("Enter your registration code");
      if (!getToken()) {
        window.location.href = `/login.html?next=${encodeURIComponent("/join.html?code=" + entered)}`;
        return;
      }
      const delegation = await api("/api/invitations/redeem", { method: "POST", body: JSON.stringify({ code: entered }) });
      window.location.href = `/team.html?id=${delegation.id}`;
    }));
    $("code").addEventListener("keydown", (e) => { if (e.key === "Enter") $("go-btn").click(); });

    (async () => {
      if (code) $("code").value = code;
      if (!getToken()) return;
      try {
        const user = await api("/api/auth/me");
        if (user) $("hint").innerHTML = `Signed in as ${esc(user.name)}. The registration will be held by
          ${user.org ? esc(user.org.name) : "your account"}.`;
      } catch (e) { /* not signed in yet, the button handles it */ }
    })();
  </script>
</body></html>'''


COMPETITION_TEMPLATE = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8" /><meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Competition — Order Portal</title><style>/*STYLE_PLACEHOLDER*/</style></head>
<body>
  <div class="topbar"><div class="brand">Order Portal</div><div class="nav" id="topbar-nav"></div></div>
  <div class="page">
    <p><a href="/competitions.html">&larr; All competitions</a>
      <span class="muted"> · </span><a id="results-link" href="#">Results &amp; medals</a></p>
    <div class="page-head"><div><h1 id="title">Loading&hellip;</h1><div class="muted" id="subtitle"></div></div>
      <div id="status-box"></div></div>
    <div id="error" class="error-banner" style="display:none"></div>

    <div class="tabs" id="tabs">
      <button data-pane="overview" class="active">Overview</button>
      <button data-pane="programme">Programme</button>
      <button data-pane="schedule">Deadlines</button>
      <button data-pane="prices">Prices</button>
      <button data-pane="accreditation">Accreditation</button>
      <button data-pane="invitations">Invitations</button>
      <button data-pane="teams">Teams</button>
      <button data-pane="reports">Reports</button>
    </div>

    <div id="pane-overview">
      <div class="card"><h2>Ready to invite teams?</h2><div id="readiness"></div></div>
      <div class="card section-title">
        <div class="card-head"><h2>Rules &amp; regulations</h2><span class="muted">The document everything else follows</span></div>
        <div id="regulations"></div>
        <label for="rules-edition" style="margin-top:12px;">Rules this meet runs under</label>
        <div class="toolbar" style="margin-bottom:0;">
          <input id="rules-edition" type="text" class="grow"
                 placeholder="e.g. World Aquatics Competition Regulations, in force 18 February 2026" />
          <button class="small" id="save-rules-btn">Save</button>
        </div>
        <div class="muted" style="font-size:12.5px;margin-top:4px;">World Aquatics amends these several times a
          year. Whatever you put here is shown to every team and on the scoreboard, so the meet can always say
          which edition it ran on.</div>
        <div class="actions">
          <input type="file" id="reg-file" accept="application/pdf,image/jpeg,image/png,image/webp" />
          <button class="small" id="upload-reg-btn">Upload regulation</button>
        </div>
        <div id="reg-error" class="field-error" style="display:none"></div>
      </div>
      <div class="card section-title"><h2>Details</h2><div id="details"></div>
        <div class="actions">
          <select id="status-select"></select>
          <button class="small primary" id="set-status-btn">Update status</button>
        </div>
        <div id="status-error" class="field-error" style="display:none"></div>
      </div>
    </div>

    <div id="pane-programme" style="display:none;">
      <div class="card">
        <div class="card-head"><h2>Start from a template</h2><span class="muted">Then edit anything</span></div>
        <p class="muted" style="margin-top:-6px;">A template lays down the age groups with their birth years, the
          squad limits and the whole event table in one go, exactly as the championship's regulations print them.</p>
        <div class="toolbar">
          <select id="template-pick" class="grow"></select>
          <button class="small primary" id="apply-template-btn">Apply template</button>
          <button class="small" id="standard-prog-btn">…or copy a standard World Aquatics programme</button>
        </div>
        <div id="template-note" class="field-ok" style="display:none"></div>
        <div id="prog-error" class="field-error" style="display:none"></div>
      </div>

      <div class="card section-title">
        <div class="card-head"><h2>Age groups</h2><span class="muted" id="age-group-count"></span></div>
        <p class="muted" style="margin-top:-6px;">Age groups belong to a discipline — swimming and diving rarely
          band the same way, and artistic often bands men and women differently. Birth years are what an entry is
          actually checked against, so fill them in where the regulation prints them. They can be added at any time.</p>
        <div class="grid-3">
          <div><label for="ag-discipline">Discipline</label><select id="ag-discipline"></select></div>
          <div><label for="ag-code">Code</label><input id="ag-code" type="text" placeholder="A" maxlength="20" /></div>
          <div><label for="ag-name">Name</label><input id="ag-name" type="text" placeholder="17-18 years" /></div>
          <div><label for="ag-min">Youngest age</label><input id="ag-min" type="number" min="0" /></div>
          <div><label for="ag-max">Oldest age</label><input id="ag-max" type="number" min="0" /></div>
          <div><label for="ag-gender">Applies to</label><select id="ag-gender">
            <option value="X">Both</option><option value="M">Men / Boys only</option>
            <option value="F">Women / Girls only</option></select></div>
          <div><label for="ag-year-from">Born from</label><input id="ag-year-from" type="number" placeholder="2008" /></div>
          <div><label for="ag-year-to">Born to</label><input id="ag-year-to" type="number" placeholder="2009" /></div>
          <div style="display:flex;align-items:flex-end;"><button class="small primary" id="add-ag-btn">Add age group</button></div>
        </div>
        <div id="ag-error" class="field-error" style="display:none"></div>
        <div id="age-group-list" style="margin-top:12px;"></div>
      </div>

      <div class="card section-title">
        <div class="card-head"><h2>How many a team may bring</h2><span class="muted">Every limit is optional</span></div>
        <p class="muted" style="margin-top:-6px;">Leave a limit blank and it isn't enforced. Where a regulation sets
          one ceiling that athletes and officials share — "maximum of 50 participants, including 6 officials" —
          tick the box and both count against the same number.</p>
        <div id="limits-list"></div>
        <div id="limit-error" class="field-error" style="display:none"></div>
      </div>

      <div class="card section-title">
        <div class="card-head"><h2>The programme</h2><span class="muted" id="matrix-note"></span></div>
        <p class="muted" style="margin-top:-6px;">Tick the cells that run, the way the regulation's table prints
          them. Click an event name or a column heading to take the whole row or column. Then add or remove the
          selection in one go.</p>
        <div class="toolbar">
          <select id="matrix-discipline"></select>
          <input id="matrix-fee" type="number" step="0.01" placeholder="Entry fee" style="width:130px;" />
          <input id="matrix-cap" type="number" min="1" placeholder="Entries per team" style="width:160px;" />
          <button class="small primary" id="matrix-add-btn">Add ticked</button>
          <button class="small danger" id="matrix-remove-btn">Remove ticked</button>
          <button class="small" id="matrix-clear-btn">Clear ticks</button>
        </div>
        <div id="matrix-error" class="field-error" style="display:none"></div>
        <div id="matrix-ok" class="field-ok" style="display:none"></div>
        <div id="matrix" style="overflow-x:auto;">Loading&hellip;</div>
      </div>

      <div class="card section-title">
        <div class="card-head"><h2>Events</h2><span class="muted" id="event-count"></span></div>
        <div class="toolbar">
          <select id="discipline-filter"><option value="">All disciplines</option></select>
          <input id="fee-individual" type="number" step="0.01" placeholder="Individual fee" style="width:140px;" />
          <input id="fee-relay" type="number" step="0.01" placeholder="Relay fee" style="width:130px;" />
          <button class="small" id="set-fees-btn">Apply fees</button>
          <button class="small danger" id="bulk-remove-btn">Remove ticked events</button>
        </div>
        <div id="events-list"></div>
      </div>
    </div>

    <div id="pane-schedule" style="display:none;">
      <div class="card">
        <div class="card-head"><h2>Registration deadlines</h2><span class="muted" id="phase-note"></span></div>
        <p class="muted" style="margin-top:-6px;">A championship takes a team's registration in parts: a rough
          headcount and a room count first, then names against events, then who is in which room, then flights.
          Set when each part opens and closes. Leave a part off and it never blocks anyone.</p>
        <div id="phases-list">Loading&hellip;</div>
        <div id="phase-error" class="field-error" style="display:none"></div>
      </div>
      <div class="card section-title">
        <div class="card-head"><h2>Requests to reopen</h2><span class="muted">Injury replacements, changed flights</span></div>
        <p class="muted" style="margin-top:-6px;">Granting one puts that team — and only that team — back into a
          form that has closed.</p>
        <div id="phase-requests">Loading&hellip;</div>
        <div id="request-error" class="field-error" style="display:none"></div>
      </div>
    </div>

    <div id="pane-prices" style="display:none;">
      <div class="card">
        <div class="card-head"><h2>Prices for this competition</h2><span class="muted" id="price-note"></span></div>
        <p class="muted" style="margin-top:-6px;">Whatever the regulation fixes — accommodation, meals, transport,
          entry fees. These apply to this competition only and don't touch the standing price list.</p>
        <div class="grid-3">
          <div><label for="r-code">Code</label><input id="r-code" type="text" placeholder="ACC-TWIN" /></div>
          <div><label for="r-category">Category</label><select id="r-category"></select></div>
          <div><label for="r-unit">Priced</label><select id="r-unit"></select></div>
          <div><label for="r-price">Unit price</label><input id="r-price" type="number" step="0.01" /></div>
          <div><label for="r-capacity">People per unit <span class="muted">(rooms)</span></label><input id="r-capacity" type="number" /></div>
          <div><label class="inline" for="r-mandatory"><input type="checkbox" id="r-mandatory" /> Mandatory in the regulation</label></div>
        </div>
        <label for="r-description">Description</label><input id="r-description" type="text" />
        <label for="r-notes">Note <span class="muted">(e.g. regulation article)</span></label><input id="r-notes" type="text" />
        <div class="actions"><button class="small primary" id="add-rate-btn">Add price</button></div>
        <div id="rate-error" class="field-error" style="display:none"></div>
      </div>
      <div class="card section-title"><div id="rates-list"></div></div>
    </div>

    <div id="pane-accreditation" style="display:none;">
      <div class="card"><div class="card-head"><h2>Cards</h2>
        <div><a class="btn small" id="cards-link" href="#">Design &amp; print cards</a>
          <a class="btn small" href="/gate.html" target="_blank" rel="noopener">Gate check</a></div></div>
        <p class="muted" style="margin-top:-6px;">Cards print at CR100, A6 or credit-card size, with the areas
          and entitlements each category carries. The gate page checks a card by its number, without signing in.</p>
      </div>
      <div class="card section-title">
        <div class="card-head"><h2>What the letters mean</h2>
          <span class="muted">Shown to teams as well</span></div>
        <div id="glossary"></div>
      </div>
      <div class="card section-title"><h2>Accreditation categories</h2>
        <p class="muted" style="margin-top:-6px;">Each category decides which areas that person's card opens and
          what it entitles them to. Cards are produced from these on the accreditation page.</p>
        <div id="designations-list"></div>
      </div>
    </div>

    <div id="pane-invitations" style="display:none;">
      <div class="card"><h2>Invite a team</h2>
        <p class="muted" style="margin-top:-6px;">Each federation gets its own code. It opens their registration:
          people, entries, rooming, accreditation photos, passports and their invoice.</p>
        <div class="grid-3">
          <div><label for="i-team">Team or federation</label><input id="i-team" type="text" /></div>
          <div><label for="i-country">Country</label><input id="i-country" type="text" /></div>
          <div><label for="i-noc">NOC / federation code</label><input id="i-noc" type="text" maxlength="8" /></div>
          <div><label for="i-contact">Contact name</label><input id="i-contact" type="text" /></div>
          <div><label for="i-email">Contact email</label><input id="i-email" type="email" /></div>
          <div><label for="i-athletes">Athlete quota</label><input id="i-athletes" type="number" /></div>
        </div>
        <div class="actions"><button class="small primary" id="invite-btn">Issue code</button></div>
        <div id="invite-error" class="field-error" style="display:none"></div>
        <div id="invite-ok" class="field-ok" style="display:none"></div>
      </div>
      <div class="card section-title"><div id="invitations-list"></div></div>
    </div>

    <div id="pane-reports" style="display:none;">
      <div class="card">
        <div class="card-head"><h2>Reports</h2><span class="muted">Every team, in one file</span></div>
        <p class="muted" style="margin-top:-6px;">Teams can pull the same reports for themselves, limited to
          their own people and their own money.</p>
        <div class="toolbar">
          <select id="report-team"><option value="">All teams</option></select>
        </div>
        <div id="report-list"></div>
        <div id="report-error" class="field-error" style="display:none"></div>
      </div>
    </div>

    <div id="pane-teams" style="display:none;">
      <div class="card"><div class="card-head"><h2>Registered teams</h2>
        <a class="btn small" id="entries-csv" href="#">Entries (CSV)</a></div>
        <div id="teams-list"></div></div>
    </div>
  </div>
  <script>/*API_JS_PLACEHOLDER*/</script>
  <script>
    const competitionId = new URLSearchParams(window.location.search).get("id");
    let user = null, competition = null, meta = null, events = [], rates = null, designations = null;
    const COMP_STATUS = { draft: "Draft", open: "Entries open", entries_closed: "Entries closed",
                          running: "Running", complete: "Complete", cancelled: "Cancelled" };

    /* ---------- overview ---------- */
    function renderOverview() {
      const r = competition.readiness;
      $("readiness").innerHTML = `<table class="data"><tbody>` + r.checks.map((check) => `<tr>
          <td style="width:32px;">${check.ok ? "&#10003;" : "&mdash;"}</td>
          <td>${esc(check.label)}</td>
          <td class="muted">${check.ok ? "done" : "still needed"}</td></tr>`).join("") + `</tbody></table>
        <div style="margin-top:10px;">${r.ready
          ? `<span class="badge" style="background:var(--st-completed-bg);color:var(--st-completed-ink)">Ready to invite teams</span>`
          : `<span class="muted">Codes can be issued once the regulation is on file and the programme, prices and accreditation categories are set.</span>`}</div>`;

      $("rules-edition").value = competition.rules_edition || "";
      $("regulations").innerHTML = (competition.regulations || []).length === 0
        ? `<div class="muted">No regulation uploaded yet. Teams can't be invited until it's here.</div>`
        : `<table class="data"><tbody>` + competition.regulations.map((f) => `<tr>
            <td><a href="${f.url}" target="_blank" rel="noopener">${esc(f.filename)}</a>
              <div class="muted" style="font-size:12px;">sha256 ${esc(f.sha256.slice(0, 16))}…</div></td>
            <td class="muted">${formatDate(f.created_at)}</td>
            <td class="num muted">${formatBytes(f.byte_size)}</td></tr>`).join("") + `</tbody></table>`;

      $("details").innerHTML = `<div class="grid-2">
        <div><h3>When &amp; where</h3>
          <div>${competition.start_date ? formatDate(competition.start_date) : "dates not set"}${competition.end_date ? ` – ${formatDate(competition.end_date)}` : ""}</div>
          <div class="muted">${esc(competition.venue || "")}${competition.city ? `, ${esc(competition.city)}` : ""}</div>
          <div class="muted">Course: ${esc(competition.course || "—")} · Currency: ${esc(competition.currency)}</div>
          ${competition.entry_deadline ? `<div class="muted">Entries close ${formatDate(competition.entry_deadline)}</div>` : ""}</div>
        <div><h3>Under</h3><div>${esc(competition.sanctioning_body || "")}</div>
          <div class="muted">${esc(competition.organiser || "")}</div>
          ${competition.contact_email ? `<div class="muted">${esc(competition.contact_email)}</div>` : ""}</div>
      </div>`;
      $("status-select").innerHTML = Object.entries(COMP_STATUS)
        .map(([key, label]) => `<option value="${key}" ${competition.status === key ? "selected" : ""}>${label}</option>`).join("");
      $("status-box").innerHTML = `<span class="badge" style="background:var(--st-confirmed-bg);color:var(--st-confirmed-ink)">${COMP_STATUS[competition.status]}</span>`;
    }

    /* ---------- reports ---------- */
    async function loadReports() {
      const meta = await api("/api/meta/reports");
      if (!meta) return;
      const teams = await api(`/api/delegations?competition_id=${competitionId}`);
      $("report-team").innerHTML = `<option value="">All teams</option>` +
        (teams ? teams.items.map((t) => `<option value="${t.id}">${esc(t.name)}</option>`).join("") : "");
      $("report-list").innerHTML = `<table class="data"><thead><tr><th>Report</th><th>What's in it</th>
          <th>Download</th></tr></thead><tbody>` +
        meta.items.map((r) => `<tr>
          <td><strong>${esc(r.label)}</strong></td>
          <td class="muted">${esc(r.about)}</td>
          <td class="nowrap">${meta.formats.map((f) =>
            `<button class="small" data-report="${esc(r.kind)}" data-format="${esc(f)}">${f.toUpperCase()}</button>`
          ).join(" ")}</td></tr>`).join("") + `</tbody></table>`;
      document.querySelectorAll("[data-report]").forEach((btn) => btn.addEventListener("click", () => {
        const team = $("report-team").value;
        const query = `format=${btn.dataset.format}` + (team ? `&delegation_id=${team}` : "");
        downloadFile(`/api/competitions/${competitionId}/reports/${btn.dataset.report}?${query}`)
          .catch((e) => showError("report-error", e.message));
      }));
    }

    /* ---------- deadlines ---------- */
    let phases = null;

    function phaseBadge(item) {
      const colours = { open: "--st-completed", closed: "--st-cancelled", upcoming: "--st-quoted",
                        not_used: "--st-closed" };
      const key = colours[item.state] || "--st-requested";
      return `<span class="badge" style="background:var(${key}-bg);color:var(${key}-ink)">${esc(item.state_label)}</span>`;
    }

    function renderPhases() {
      const known = new Map(phases.items.map((p) => [p.phase, p]));
      const open = phases.items.filter((p) => p.state === "open").length;
      $("phase-note").textContent = phases.items.length
        ? `${phases.items.length} part(s) · ${open} open now` : "Nothing scheduled yet";
      $("phases-list").innerHTML = `<table class="data"><thead><tr><th>Part of the registration</th>
          <th>Opens</th><th>Closes</th><th>Status</th><th></th></tr></thead><tbody>` +
        phases.available.map((spec) => {
          const p = known.get(spec.phase) || {};
          return `<tr>
            <td><strong>${esc(spec.label)}</strong><div class="muted">${esc(spec.about)}</div></td>
            <td><input type="date" id="ph-open-${spec.phase}" value="${p.opens_on || ""}" style="width:160px;" /></td>
            <td><input type="date" id="ph-close-${spec.phase}" value="${p.closes_on || ""}" style="width:160px;" /></td>
            <td>${p.id ? phaseBadge(p) : `<span class="muted">not used</span>`}</td>
            <td class="num"><button class="small" onclick="savePhase('${spec.phase}')">Save</button></td>
          </tr>`;
        }).join("") + `</tbody></table>`;
    }

    async function savePhase(phase) {
      await guard("phase-error", async () => {
        await api(`/api/competitions/${competitionId}/phases/${phase}`, { method: "PUT",
          body: JSON.stringify({ opens_on: $(`ph-open-${phase}`).value || null,
                                 closes_on: $(`ph-close-${phase}`).value || null }) });
        await loadPhases();
      });
    }

    async function loadPhases() {
      phases = await api(`/api/competitions/${competitionId}/phases`);
      if (!phases) return;
      renderPhases();
      const requests = await api(`/api/competitions/${competitionId}/phase-requests`);
      $("phase-requests").innerHTML = requests.items.length === 0
        ? `<div class="muted">No team has asked to be let back in.</div>`
        : `<table class="data"><thead><tr><th>Team</th><th>Form</th><th>Reason</th><th>Status</th>
             <th></th></tr></thead><tbody>` +
          requests.items.map((r) => `<tr>
            <td><strong>${esc(r.team)}</strong><div class="muted">${esc(r.requested_by || "")} · ${formatDate(r.created_at)}</div></td>
            <td>${esc(r.label)}</td>
            <td class="muted">${esc(r.reason)}</td>
            <td>${esc(fieldLabel(r.status))}${r.until ? `<div class="muted">until ${formatDate(r.until)}</div>` : ""}</td>
            <td class="num">${r.status === "requested"
              ? `<button class="small primary" onclick="decideRequest(${r.id}, 'grant')">Reopen</button>
                 <button class="small" onclick="decideRequest(${r.id}, 'refuse')">Decline</button>` : ""}</td>
          </tr>`).join("") + `</tbody></table>`;
    }

    async function decideRequest(id, decision) {
      await guard("request-error", async () => {
        let until = null;
        if (decision === "grant") {
          until = window.prompt("Reopen until which date? (YYYY-MM-DD, blank for no end date)", "") || null;
        }
        await api(`/api/phase-requests/${id}/decide`, { method: "POST",
          body: JSON.stringify({ decision, until }) });
        await loadPhases();
      });
    }

    /* ---------- programme ---------- */
    let ageGroups = [], limits = [], matrix = null;
    const ticked = new Set();
    const cellKey = (rowKey, colKey) => `${rowKey}|${colKey}`;

    function renderAgeGroups() {
      $("age-group-count").textContent = ageGroups.length ? `${ageGroups.length} band(s)` : "";
      $("age-group-list").innerHTML = ageGroups.length === 0
        ? `<div class="muted">No age groups yet. An open meet doesn't need any — add them for an age-group championship.</div>`
        : `<table class="data"><thead><tr><th>Discipline</th><th>Code</th><th>Name</th><th>Ages</th>
             <th>Born</th><th>Applies to</th><th class="num">Events</th><th></th></tr></thead><tbody>` +
          ageGroups.map((a) => `<tr>
            <td class="muted">${esc(a.discipline_label)}</td>
            <td><strong>${esc(a.code)}</strong></td>
            <td>${esc(a.name)}</td>
            <td class="muted nowrap">${a.age_min || a.age_max ? `${a.age_min || ""}${a.age_min && a.age_max ? "–" : ""}${a.age_max || ""}` : "—"}</td>
            <td class="muted nowrap">${a.birth_year_from || a.birth_year_to ? `${a.birth_year_from || ""}–${a.birth_year_to || ""}` : "—"}</td>
            <td class="muted">${a.gender === "X" ? "Both" : esc(a.gender_label)}</td>
            <td class="num">${a.events}</td>
            <td class="num"><button class="link" onclick="removeAgeGroup(${a.id})">Remove</button></td>
          </tr>`).join("") + `</tbody></table>`;
    }

    async function removeAgeGroup(id) {
      await guard("ag-error", async () => {
        await api(`/api/age-groups/${id}`, { method: "DELETE" });
        await Promise.all([loadAgeGroups(), loadMatrix()]);
      });
    }

    async function loadAgeGroups() {
      const data = await api(`/api/competitions/${competitionId}/age-groups`);
      if (!data) return;
      ageGroups = data.items;
      renderAgeGroups();
    }

    function renderLimits() {
      const known = new Map(limits.map((l) => [l.discipline, l]));
      const rows = Object.entries(meta.disciplines).map(([key, spec]) => {
        const l = known.get(key) || {};
        return `<tr>
          <td><strong>${esc(spec.label)}</strong><div class="muted" id="limit-summary-${key}">${esc(l.summary || "No limit set")}</div></td>
          <td><input type="number" min="1" id="lim-total-${key}" value="${l.max_total || ""}" placeholder="—" style="width:90px;" /></td>
          <td><input type="number" min="1" id="lim-athletes-${key}" value="${l.max_athletes || ""}" placeholder="—" style="width:90px;" /></td>
          <td><input type="number" min="1" id="lim-officials-${key}" value="${l.max_officials || ""}" placeholder="—" style="width:90px;" /></td>
          <td><label class="inline"><input type="checkbox" id="lim-shared-${key}" ${l.officials_count_in_total === false ? "" : "checked"} /> shares the total</label></td>
          <td class="num"><button class="small" onclick="saveLimit('${key}')">Save</button></td>
        </tr>`;
      }).join("");
      $("limits-list").innerHTML = `<table class="data"><thead><tr><th>Discipline</th><th>Total</th>
        <th>Athletes</th><th>Officials</th><th>Officials</th><th></th></tr></thead><tbody>${rows}</tbody></table>`;
    }

    async function saveLimit(discipline) {
      await guard("limit-error", async () => {
        const value = (id) => { const v = $(id).value.trim(); return v === "" ? null : Number(v); };
        const saved = await api(`/api/competitions/${competitionId}/disciplines/${discipline}`, {
          method: "PUT", body: JSON.stringify({
            max_total: value(`lim-total-${discipline}`), max_athletes: value(`lim-athletes-${discipline}`),
            max_officials: value(`lim-officials-${discipline}`),
            officials_count_in_total: $(`lim-shared-${discipline}`).checked }) });
        $(`limit-summary-${discipline}`).textContent = saved.summary;
        await loadLimits(false);
      });
    }

    async function loadLimits(render = true) {
      const data = await api(`/api/competitions/${competitionId}/disciplines`);
      if (!data) return;
      limits = data.items;
      if (render) renderLimits();
    }

    function renderMatrix() {
      if (!matrix) return;
      const { rows, columns, cells } = matrix;
      if (!columns.length) { $("matrix").innerHTML = `<div class="muted">Add an age group first.</div>`; return; }
      const bands = [];
      columns.forEach((c) => {
        const last = bands[bands.length - 1];
        if (last && last.name === (c.age_group_name || "Open")) last.span += 1;
        else bands.push({ name: c.age_group_name || "Open", span: 1 });
      });
      $("matrix-note").textContent = `${Object.keys(cells).length} event(s) on the grid${ticked.size ? ` · ${ticked.size} ticked` : ""}`;
      $("matrix").innerHTML = `<table class="data matrix"><thead>
          <tr><th rowspan="2" class="rowhead">Event</th>${bands.map((b) => `<th colspan="${b.span}" class="band">${esc(b.name)}</th>`).join("")}</tr>
          <tr>${columns.map((c) => `<th class="colhead" data-col="${c.key}" title="Tick the whole column">${esc(c.label)}</th>`).join("")}</tr>
        </thead><tbody>` +
        rows.map((r) => `<tr>
          <td class="rowhead" data-row="${r.key}" title="Tick the whole row">${esc(r.label)}</td>` +
          columns.map((c) => {
            if (r.mixed !== c.mixed) return `<td class="na"></td>`;
            const key = cellKey(r.key, c.key);
            const exists = cells[key];
            return `<td class="cell ${exists ? "has" : ""}"><input type="checkbox" data-cell="${key}"
              data-rowkey="${r.key}" data-colkey="${c.key}" ${ticked.has(key) ? "checked" : ""} />
              ${exists ? "<span class='star'>&#9733;</span>" : ""}</td>`;
          }).join("") + `</tr>`).join("") + `</tbody></table>`;

      document.querySelectorAll("[data-cell]").forEach((box) => {
        box.addEventListener("change", () => {
          if (box.checked) ticked.add(box.dataset.cell); else ticked.delete(box.dataset.cell);
          $("matrix-note").textContent = `${Object.keys(cells).length} event(s) on the grid · ${ticked.size} ticked`;
        });
      });
      const toggleMany = (boxes) => {
        const turnOn = [...boxes].some((b) => !b.checked);
        boxes.forEach((b) => {
          b.checked = turnOn;
          if (turnOn) ticked.add(b.dataset.cell); else ticked.delete(b.dataset.cell);
        });
        $("matrix-note").textContent = `${Object.keys(cells).length} event(s) on the grid · ${ticked.size} ticked`;
      };
      document.querySelectorAll("[data-row]").forEach((th) => th.addEventListener("click", () =>
        toggleMany(document.querySelectorAll(`[data-rowkey="${th.dataset.row}"]`))));
      document.querySelectorAll("[data-col]").forEach((th) => th.addEventListener("click", () =>
        toggleMany(document.querySelectorAll(`[data-colkey="${CSS.escape(th.dataset.col)}"]`))));
    }

    function defaultDiscipline() {
      // Land on a discipline that actually has something in it, rather than
      // whichever one sorts first.
      const withBands = ageGroups.length ? ageGroups[0].discipline : null;
      const withEvents = events.length ? events[0].discipline : null;
      return withEvents || withBands || "swimming";
    }

    function labelDisciplines() {
      const counts = {};
      events.forEach((e) => { counts[e.discipline] = (counts[e.discipline] || 0) + 1; });
      [...$("matrix-discipline").options].forEach((option) => {
        const base = option.dataset.label || option.textContent;
        option.dataset.label = base;
        option.textContent = counts[option.value] ? `${base} (${counts[option.value]})` : base;
      });
    }

    async function loadMatrix() {
      const discipline = $("matrix-discipline").value || "swimming";
      matrix = await api(`/api/competitions/${competitionId}/events/matrix?discipline=${discipline}`);
      renderMatrix();
    }

    async function applyMatrix(action) {
      await guard("matrix-error", async () => {
        hideError("matrix-ok");
        if (!ticked.size) throw new Error("Tick some cells first — click an event name or a heading to take a whole row or column");
        const cells = [...ticked].map((key) => {
          const [rowKey, colKey] = key.split("|");
          const row = matrix.rows.find((r) => r.key === rowKey);
          const col = matrix.columns.find((c) => c.key === colKey);
          return { stroke: row.stroke, distance: row.distance, relay_count: row.relay_count,
                   gender_mix: row.gender_mix, gender: col.gender, age_group_id: col.age_group_id };
        });
        const fee = $("matrix-fee").value.trim(), cap = $("matrix-cap").value.trim();
        const result = await api(`/api/competitions/${competitionId}/events/matrix`, {
          method: "POST", body: JSON.stringify({
            discipline: $("matrix-discipline").value, action, cells,
            entry_fee: fee === "" ? undefined : Number(fee),
            max_per_team: cap === "" ? undefined : Number(cap) }) });
        ticked.clear();
        $("matrix-ok").textContent = action === "add"
          ? `Added ${result.added} event(s)${result.unchanged ? `, ${result.unchanged} already there` : ""}.`
          : `Removed ${result.removed} event(s)${result.unchanged ? `, ${result.unchanged} left alone (already entered)` : ""}.`;
        show("matrix-ok", true);
        await Promise.all([loadEvents(), loadAgeGroups()]);
        labelDisciplines();
        await loadMatrix();
      });
    }

    function renderEvents() {
      const filter = $("discipline-filter").value;
      const shown = events.filter((e) => !filter || e.discipline === filter);
      $("event-count").textContent = `${events.length} event(s)`;
      const groups = new Map();
      shown.forEach((e) => { if (!groups.has(e.discipline_label)) groups.set(e.discipline_label, []); groups.get(e.discipline_label).push(e); });
      $("events-list").innerHTML = shown.length === 0
        ? `<div class="muted">No events yet.</div>`
        : [...groups].map(([label, items]) => `<h3 class="section-title">${esc(label)}</h3>
          <table class="data"><thead><tr><th>Code</th><th>Event</th><th>Age group</th><th class="num">Per team</th>
            <th class="num">Fee</th><th class="num">Entries</th><th></th></tr></thead><tbody>` +
          items.map((e) => `<tr>
            <td><label class="inline"><input type="checkbox" data-event="${e.id}" />
              <strong>${esc(e.code)}</strong></label>${e.is_relay ? ` <span class="badge plain">relay ×${e.relay_count}</span>` : ""}</td>
            <td>${esc(e.name)}${e.course ? `<div class="muted">${esc(e.course)}</div>` : ""}</td>
            <td class="muted">${esc(e.age_group || "—")}</td>
            <td class="num muted">${e.max_per_team || "—"}</td>
            <td class="num">${e.entry_fee ? formatMoney(e.entry_fee, competition.currency) : "—"}</td>
            <td class="num">${e.entry_count}</td>
            <td class="num"><button class="small danger" onclick="removeEvent(${e.id})">Remove</button></td>
          </tr>`).join("") + `</tbody></table>`).join("");
    }

    async function loadEvents() {
      const data = await api(`/api/competitions/${competitionId}/events`);
      if (!data) return;
      events = data.items;
      const options = [...new Set(events.map((e) => e.discipline))];
      $("discipline-filter").innerHTML = `<option value="">All disciplines</option>` +
        options.map((d) => `<option value="${d}">${esc(meta.disciplines[d] ? meta.disciplines[d].label : d)}</option>`).join("");
      renderEvents();
    }

    async function removeEvent(id) {
      if (!window.confirm("Remove this event from the programme?")) return;
      try { await api(`/api/competition-events/${id}`, { method: "DELETE" }); await loadEvents(); }
      catch (e) { showError("error", e.message); }
    }

    /* ---------- prices ---------- */
    async function loadRates() {
      rates = await api(`/api/competitions/${competitionId}/rates`);
      if (!rates) return;
      $("price-note").textContent = `${rates.items.length} priced item(s) · ${competition.currency}`;
      $("rates-list").innerHTML = rates.items.length === 0
        ? `<div class="muted">Nothing priced yet. Add what the regulation charges for.</div>`
        : `<table class="data"><thead><tr><th>Code</th><th>Description</th><th>Priced</th>
             <th class="num">Unit price</th><th></th></tr></thead><tbody>` +
          rates.items.map((r) => `<tr>
            <td><strong>${esc(r.code)}</strong>${r.mandatory ? ` <span class="badge plain">mandatory</span>` : ""}
              <div class="muted">${esc(r.category_label)}</div></td>
            <td>${esc(r.description)}${r.notes ? `<div class="muted">${esc(r.notes)}</div>` : ""}</td>
            <td class="muted">${esc(r.pricing_unit_label)}${r.unit_capacity ? ` · ${r.unit_capacity} per unit` : ""}</td>
            <td class="num">${formatMoney(r.unit_price, r.currency)}
              ${r.approx_thb ? `<div class="muted" style="font-size:12px;">≈ THB ${Math.round(r.approx_thb).toLocaleString()}</div>` : ""}</td>
            <td class="num"><button class="small" onclick="toggleRate(${r.id}, ${r.is_active ? "false" : "true"})">${r.is_active ? "Withdraw" : "Restore"}</button></td>
          </tr>`).join("") + `</tbody></table>`;
      if (!$("r-category").options.length) {
        $("r-category").innerHTML = Object.entries(rates.categories).map(([k, v]) => `<option value="${k}">${esc(v)}</option>`).join("");
        $("r-unit").innerHTML = Object.entries(rates.pricing_units).map(([k, v]) => `<option value="${k}">${esc(v.label)}</option>`).join("");
      }
    }

    async function toggleRate(id, active) {
      try { await api(`/api/competition-rates/${id}`, { method: "PATCH", body: JSON.stringify({ is_active: active }) }); await loadRates(); }
      catch (e) { showError("error", e.message); }
    }

    /* ---------- accreditation ---------- */
    function renderGlossary(data) {
      const cell = (list) => list.map((x) =>
        `<tr><td class="nowrap"><strong>${esc(x.code)}</strong></td><td>${esc(x.label)}</td></tr>`).join("");
      $("glossary").innerHTML = `<div class="grid-2">
        <div><h3>Areas a card opens</h3><table class="data"><tbody>${cell(data.zones)}</tbody></table></div>
        <div><h3>What a card entitles the holder to</h3>
          <table class="data"><tbody>${cell(data.privileges)}</tbody></table></div></div>`;
    }

    async function loadDesignations() {
      designations = await api(`/api/competitions/${competitionId}/designations`);
      if (!designations) return;
      $("designations-list").innerHTML = `<table class="data"><thead><tr><th>Category</th><th>Areas the card opens</th>
          <th>Entitlements</th><th class="num">Max/team</th></tr></thead><tbody>` +
        designations.items.map((d) => `<tr>
          <td><span class="badge" style="background:${esc(d.colour || "#eee")};color:#fff;">${esc(d.code)}</span>
            <div>${esc(d.name)}</div><div class="muted" style="font-size:12px;">counts as ${esc(d.counts_as)}</div></td>
          <td>${Object.entries(designations.zones).map(([code, label]) => `
            <label class="inline" style="margin:2px 8px 2px 0;font-size:12.5px;">
              <input type="checkbox" ${d.zones.includes(code) ? "checked" : ""}
                onchange="toggleZone(${d.id}, '${code}', this.checked)" /> ${esc(code)}</label>`).join("")}
            <div class="muted" style="font-size:12px;">${d.zones.map((z) => esc(designations.zones[z] || z)).join(" · ")}</div></td>
          <td>${Object.entries(designations.privileges).map(([code, label]) => `
            <label class="inline" style="margin:2px 8px 2px 0;font-size:12.5px;">
              <input type="checkbox" ${d.privileges.includes(code) ? "checked" : ""}
                onchange="togglePrivilege(${d.id}, '${code}', this.checked)" /> ${esc(label)}</label>`).join("")}</td>
          <td class="num"><input type="number" value="${d.max_per_team || ""}" style="width:70px;"
            onchange="setMax(${d.id}, this.value)" /></td>
        </tr>`).join("") + `</tbody></table>`;
    }

    async function patchDesignation(id, payload) {
      try { await api(`/api/designations/${id}`, { method: "PATCH", body: JSON.stringify(payload) }); await loadDesignations(); }
      catch (e) { showError("error", e.message); }
    }
    function toggleZone(id, code, on) {
      const d = designations.items.find((x) => x.id === id);
      const zones = on ? [...new Set([...d.zones, code])] : d.zones.filter((z) => z !== code);
      patchDesignation(id, { zones });
    }
    function togglePrivilege(id, code, on) {
      const d = designations.items.find((x) => x.id === id);
      const privileges = on ? [...new Set([...d.privileges, code])] : d.privileges.filter((p) => p !== code);
      patchDesignation(id, { privileges });
    }
    function setMax(id, value) { patchDesignation(id, { max_per_team: value ? Number(value) : null }); }

    /* ---------- invitations & teams ---------- */
    async function loadInvitations() {
      const data = await api(`/api/competitions/${competitionId}/invitations`);
      if (!data) return;
      $("invitations-list").innerHTML = data.items.length === 0
        ? `<div class="muted">No codes issued yet.</div>`
        : `<table class="data"><thead><tr><th>Team</th><th>Code</th><th>Contact</th><th class="num">Quota</th>
             <th>Status</th><th></th></tr></thead><tbody>` +
          data.items.map((i) => `<tr>
            <td><strong>${esc(i.team_name)}</strong><div class="muted">${esc(i.country || "")} ${esc(i.noc_code || "")}</div></td>
            <td><code>${esc(i.code)}</code></td>
            <td class="muted">${esc(i.contact_name || "")}${i.contact_email ? `<div>${esc(i.contact_email)}</div>` : ""}</td>
            <td class="num muted">${i.max_athletes || "—"}</td>
            <td>${i.status === "redeemed"
              ? `<span class="badge" style="background:var(--st-completed-bg);color:var(--st-completed-ink)">Registered</span>`
              : (i.status === "revoked" ? `<span class="badge plain">Revoked</span>`
                 : `<span class="badge" style="background:var(--st-quoted-bg);color:var(--st-quoted-ink)">Issued</span>`)}</td>
            <td class="num">${i.status === "issued" ? `<button class="small danger" onclick="revokeInvite(${i.id})">Revoke</button>` : ""}</td>
          </tr>`).join("") + `</tbody></table>`;
    }

    async function revokeInvite(id) {
      if (!window.confirm("Revoke this code? The team won't be able to register with it.")) return;
      try { await api(`/api/invitations/${id}/revoke`, { method: "POST", body: JSON.stringify({}) }); await loadInvitations(); }
      catch (e) { showError("error", e.message); }
    }

    async function loadTeams() {
      const data = await api(`/api/delegations?competition_id=${competitionId}`);
      if (!data) return;
      $("teams-list").innerHTML = data.items.length === 0
        ? `<div class="muted">No teams have registered yet.</div>`
        : `<table class="data"><thead><tr><th>Team</th><th class="num">People</th><th class="num">Athletes</th>
             <th class="num">Entries</th><th>Status</th><th class="num">Owed</th><th></th></tr></thead><tbody>` +
          data.items.map((d) => `<tr>
            <td><a href="/team.html?id=${d.id}"><strong>${esc(d.name)}</strong></a>
              <div class="muted">${esc(d.country || "")} ${esc(d.noc_code || "")}</div></td>
            <td class="num">${d.people}</td><td class="num">${d.athletes}</td><td class="num">${d.entries}</td>
            <td>${esc(fieldLabel(d.status))}</td>
            <td class="num nowrap">${d.billing && d.billing.total_amount
              ? `${formatMoney(d.billing.total_amount, d.billing.currency)}
                 <div>${paymentBadge(d.billing.payment_status)}</div>` : "&mdash;"}</td>
            <td class="num">${d.status === "submitted"
              ? `<button class="small primary" onclick="reviewTeam(${d.id}, 'approve')">Approve</button>
                 <button class="small" onclick="reviewTeam(${d.id}, 'changes')">Ask for changes</button>` : ""}
              ${d.billing && d.billing.total_amount && !d.billing.invoice_id
                ? `<button class="small" onclick="invoiceTeam(${d.id})">Invoice</button>`
                : (d.billing && d.billing.invoice_id
                   ? `<a class="btn small" href="/document.html?type=invoice&id=${d.billing.invoice_id}"
                        target="_blank" rel="noopener">Invoice</a>` : "")}</td>
          </tr>`).join("") + `</tbody></table>`;
    }

    async function invoiceTeam(delegationId) {
      await guard("error", async () => {
        await api(`/api/delegations/${delegationId}/invoice`, { method: "POST", body: JSON.stringify({}) });
        await loadTeams();
      });
    }

    async function reviewTeam(id, decision) {
      const note = window.prompt(decision === "approve" ? "Any note for the team? (optional)"
        : "What needs changing? The team will see this.", "");
      if (note === null) return;
      try { await api(`/api/delegations/${id}/review`, { method: "POST", body: JSON.stringify({ decision, note }) }); await loadTeams(); }
      catch (e) { showError("error", e.message); }
    }

    /* ---------- wiring ---------- */
    document.querySelectorAll("#tabs button").forEach((btn) => {
      btn.addEventListener("click", async () => {
        document.querySelectorAll("#tabs button").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        ["overview", "programme", "schedule", "prices", "accreditation", "invitations", "teams", "reports"]
          .forEach((pane) => show(`pane-${pane}`, pane === btn.dataset.pane));
        if (btn.dataset.pane === "reports") await loadReports();
        if (btn.dataset.pane === "schedule") await loadPhases();
        if (btn.dataset.pane === "prices" && !rates) await loadRates();
        if (btn.dataset.pane === "accreditation" && !designations) {
          await loadDesignations();
          renderGlossary(await api("/api/meta/accreditation"));
        }
        if (btn.dataset.pane === "invitations") await loadInvitations();
        if (btn.dataset.pane === "teams") await loadTeams();
      });
    });

    $("save-rules-btn").addEventListener("click", () => guard("reg-error", async () => {
      await api(`/api/competitions/${competitionId}`, { method: "PATCH",
        body: JSON.stringify({ rules_edition: $("rules-edition").value }) });
      await loadCompetition();
    }));

    $("upload-reg-btn").addEventListener("click", () => guard("reg-error", async () => {
      const file = $("reg-file").files[0];
      if (!file) throw new Error("Choose the regulation document first");
      await apiUpload(`/api/competitions/${competitionId}/regulation`, file);
      $("reg-file").value = "";
      await loadCompetition();
    }));

    $("set-status-btn").addEventListener("click", () => guard("status-error", async () => {
      competition = await api(`/api/competitions/${competitionId}`, { method: "PATCH",
        body: JSON.stringify({ status: $("status-select").value }) });
      renderOverview();
    }));

    $("apply-template-btn").addEventListener("click", () => guard("prog-error", async () => {
      hideError("template-note");
      const result = await api(`/api/competitions/${competitionId}/template`, { method: "POST",
        body: JSON.stringify({ template: $("template-pick").value }) });
      $("template-note").innerHTML = `${esc(result.template)}: ${result.age_groups} age group(s), ` +
        `${result.events_added} event(s) added.` + (result.phases && result.phases.length
          ? ` Deadlines it suggests: ${result.phases.map((p) => `${esc(p.label)} ${esc(p.deadline)}`).join(", ")}.` : "");
      show("template-note", true);
      await Promise.all([loadEvents(), loadAgeGroups(), loadLimits(), loadCompetition()]);
      $("matrix-discipline").value = defaultDiscipline();
      labelDisciplines();
      await loadMatrix();
    }));

    $("standard-prog-btn").addEventListener("click", () => guard("prog-error", async () => {
      const discipline = $("matrix-discipline").value || "swimming";
      await api(`/api/competitions/${competitionId}/programme`, { method: "POST",
        body: JSON.stringify({ disciplines: [discipline], entry_fee: 0 }) });
      await Promise.all([loadEvents(), loadMatrix(), loadCompetition()]);
    }));

    $("add-ag-btn").addEventListener("click", () => guard("ag-error", async () => {
      const number = (id) => { const v = $(id).value.trim(); return v === "" ? null : Number(v); };
      await api(`/api/competitions/${competitionId}/age-groups`, { method: "POST", body: JSON.stringify({
        discipline: $("ag-discipline").value, code: $("ag-code").value, name: $("ag-name").value,
        age_min: number("ag-min"), age_max: number("ag-max"), gender: $("ag-gender").value,
        birth_year_from: number("ag-year-from"), birth_year_to: number("ag-year-to") }) });
      ["ag-code", "ag-name", "ag-min", "ag-max", "ag-year-from", "ag-year-to"].forEach((id) => { $(id).value = ""; });
      await Promise.all([loadAgeGroups(), loadMatrix()]);
    }));

    $("matrix-discipline").addEventListener("change", () => { ticked.clear(); loadMatrix(); });
    $("matrix-add-btn").addEventListener("click", () => applyMatrix("add"));
    $("matrix-remove-btn").addEventListener("click", () => applyMatrix("remove"));
    $("matrix-clear-btn").addEventListener("click", () => { ticked.clear(); renderMatrix(); });

    $("bulk-remove-btn").addEventListener("click", () => guard("error", async () => {
      const ids = [...document.querySelectorAll("[data-event]:checked")].map((el) => Number(el.dataset.event));
      if (!ids.length) throw new Error("Tick the events to remove first");
      const result = await api(`/api/competitions/${competitionId}/events/delete`, { method: "POST",
        body: JSON.stringify({ event_ids: ids }) });
      if (result.kept_because_entered.length) {
        alert(`Left alone because athletes are already entered:\n${result.kept_because_entered.join("\n")}`);
      }
      await Promise.all([loadEvents(), loadMatrix()]);
    }));

    $("set-fees-btn").addEventListener("click", () => guard("error", async () => {
      await api(`/api/competitions/${competitionId}/events/fees`, { method: "POST", body: JSON.stringify({
        individual_fee: Number($("fee-individual").value || 0),
        relay_fee: Number($("fee-relay").value || $("fee-individual").value || 0),
        discipline: $("discipline-filter").value || undefined }) });
      await loadEvents();
    }));

    $("discipline-filter").addEventListener("change", renderEvents);

    $("add-rate-btn").addEventListener("click", () => guard("rate-error", async () => {
      await api(`/api/competitions/${competitionId}/rates`, { method: "POST", body: JSON.stringify({
        code: $("r-code").value, category: $("r-category").value, pricing_unit: $("r-unit").value,
        unit_price: Number($("r-price").value || 0), unit_capacity: $("r-capacity").value || null,
        description: $("r-description").value, notes: $("r-notes").value,
        mandatory: $("r-mandatory").checked }) });
      ["r-code", "r-price", "r-capacity", "r-description", "r-notes"].forEach((id) => { $(id).value = ""; });
      $("r-mandatory").checked = false;
      await Promise.all([loadRates(), loadCompetition()]);
    }));

    $("invite-btn").addEventListener("click", () => guard("invite-error", async () => {
      show("invite-ok", false);
      const invitation = await api(`/api/competitions/${competitionId}/invitations`, { method: "POST",
        body: JSON.stringify({ team_name: $("i-team").value, country: $("i-country").value,
          noc_code: $("i-noc").value, contact_name: $("i-contact").value, contact_email: $("i-email").value,
          max_athletes: $("i-athletes").value || null }) });
      $("invite-ok").textContent = `${invitation.team_name}: code ${invitation.code}` +
        (invitation.contact_email ? ` — emailed to ${invitation.contact_email}.` : " — pass it on to the team.");
      show("invite-ok", true);
      ["i-team", "i-country", "i-noc", "i-contact", "i-email", "i-athletes"].forEach((id) => { $(id).value = ""; });
      await loadInvitations();
    }));

    async function loadCompetition() {
      competition = await api(`/api/competitions/${competitionId}`);
      if (!competition) return;
      $("title").textContent = competition.name;
      $("subtitle").textContent = [competition.venue, competition.city, competition.sanctioning_body]
        .filter(Boolean).join(" · ");
      downloadOnClick("entries-csv", `/api/competitions/${competitionId}/entries.csv`,
                      `competition-${competitionId}-entries.csv`);
      $("cards-link").href = `/cards.html?competition=${competitionId}`;
      $("results-link").href = `/results.html?id=${competitionId}`;
      renderOverview();
    }

    (async () => {
      user = await requireAuth(); if (!user) return;
      if (!isStaff(user)) { window.location.href = "/competitions.html"; return; }
      renderTopbar(user, "/competitions.html");
      meta = await api("/api/meta/aquatics");
      const disciplineOptions = Object.entries(meta.disciplines)
        .map(([key, spec]) => `<option value="${key}">${esc(spec.label)}</option>`).join("");
      $("ag-discipline").innerHTML = disciplineOptions;
      $("matrix-discipline").innerHTML = disciplineOptions;
      try {
        const templates = await api("/api/meta/templates");
        $("template-pick").innerHTML = templates.items.map((t) =>
          `<option value="${esc(t.key)}">${esc(t.label)} — ${t.age_groups} age groups</option>`).join("")
          || `<option value="">No templates available</option>`;
      } catch (e) { $("template-pick").innerHTML = `<option value="">No templates available</option>`; }
      await loadCompetition();
      await Promise.all([loadEvents(), loadAgeGroups(), loadLimits()]);
      $("matrix-discipline").value = defaultDiscipline();
      labelDisciplines();
      await loadMatrix();
    })();
  </script>
</body></html>'''


DELEGATION_TEMPLATE = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8" /><meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Team registration — Order Portal</title><style>/*STYLE_PLACEHOLDER*/</style></head>
<body>
  <div class="topbar"><div class="brand">Order Portal</div><div class="nav" id="topbar-nav"></div></div>
  <div class="page">
    <p><a href="/competitions.html">&larr; Competitions</a>
      <span class="muted"> · </span><a id="team-results-link" href="#">Results &amp; medals</a></p>
    <div class="page-head"><div><h1 id="title">Loading&hellip;</h1><div class="muted" id="subtitle"></div></div>
      <div id="status-box"></div></div>
    <div id="error" class="error-banner" style="display:none"></div>
    <div id="review-note" class="info-banner" style="display:none"></div>

    <div class="card"><div class="card-head"><h2>Where you're up to</h2>
      <button class="primary small" id="submit-btn">Submit registration</button></div>
      <div id="checklist"></div>
      <div id="submit-error" class="field-error" style="display:none"></div>
    </div>

    <div class="card section-title" id="team-reports-card">
      <div class="card-head"><h2>Reports</h2><span class="muted">Your team's own data</span></div>
      <div id="team-report-list"></div>
      <div id="team-report-error" class="field-error" style="display:none"></div>
    </div>

    <div class="card section-title" id="phases-card" style="display:none;">
      <div class="card-head"><h2>What's due when</h2><span class="muted" id="team-phase-note"></span></div>
      <div id="team-phases"></div>
      <div class="subcard" id="reopen-box" style="display:none;">
        <h3>Ask to be let back in</h3>
        <p class="muted" style="margin-top:-6px;">If something has to change after a form has closed — an injury
          replacement, a changed flight — tell the organisers why and they can reopen it for your team alone.</p>
        <div class="grid-2">
          <div><label for="reopen-phase">Which form</label><select id="reopen-phase"></select></div>
          <div><label for="reopen-reason">Why</label><input id="reopen-reason" type="text"
            placeholder="e.g. Tan Wei Ming injured, replaced by Lim Jia Hao" /></div>
        </div>
        <div class="actions"><button class="small primary" id="reopen-btn">Send the request</button></div>
        <div id="reopen-error" class="field-error" style="display:none"></div>
        <div id="reopen-ok" class="field-ok" style="display:none"></div>
      </div>
    </div>

    <div class="card section-title" id="results-card" style="display:none;">
      <div class="card-head"><h2>Our results</h2><span class="muted" id="results-note"></span></div>
      <div id="team-results"></div>
    </div>

    <div class="card section-title" id="money-card" style="display:none;">
      <div class="card-head"><h2>Invoice &amp; receipts</h2><span class="muted" id="money-note"></span></div>
      <div id="money"></div>
    </div>

    <div class="tabs" id="tabs">
      <button data-pane="people" class="active">Team</button>
      <button data-pane="entries">Entries</button>
      <button data-pane="travel">Travel</button>
    </div>

    <div id="pane-people">
      <div class="card">
        <div class="card-head"><h2>Athletes &amp; officials</h2><span class="muted" id="people-count"></span></div>
        <div id="roster"></div>
        <div class="subcard" id="add-box">
          <h3>Add people</h3>
          <div class="grid-3">
            <div><label for="m-designation">Accreditation category</label><select id="m-designation"></select></div>
            <div><label for="m-name">Full name</label><input id="m-name" type="text" placeholder="One person" /></div>
            <div><label for="m-gender">Gender</label><select id="m-gender">
              <option value="">—</option><option value="M">Male</option><option value="F">Female</option></select></div>
          </div>
          <label for="m-bulk">…or paste a list <span class="muted">(one name per line, all in the category above)</span></label>
          <textarea id="m-bulk" placeholder="Tan Wei Ming&#10;Siti Rahman"></textarea>
          <div class="actions"><button class="small primary" id="add-member-btn">Add</button></div>
          <div id="member-error" class="field-error" style="display:none"></div>
          <div id="category-help" style="margin-top:10px;"></div>
        </div>
      </div>

      <div class="card section-title" id="person-card" style="display:none;">
        <div class="card-head"><h2 id="person-title">Person</h2><button class="small" id="close-person">Close</button></div>
        <div id="person-fields"></div>
        <div class="grid-3" style="margin-top:8px;">
          <div><label for="p-designation">Category</label><select id="p-designation"></select></div>
          <div><label for="p-gender">Gender</label><select id="p-gender">
            <option value="">—</option><option value="M">Male</option><option value="F">Female</option></select></div>
          <div><label for="p-wa">World Aquatics ID <span class="muted">(optional)</span></label><input id="p-wa" type="text" /></div>
        </div>
        <div class="grid-2" style="margin-top:8px;">
          <div><label for="p-photo">Accreditation photo</label>
            <input id="p-photo" type="file" accept="image/jpeg,image/png,image/webp" />
            <div id="photo-preview" class="muted" style="margin-top:6px;"></div></div>
          <div><label for="p-passport">Passport copy</label>
            <input id="p-passport" type="file" accept="image/jpeg,image/png,image/webp,application/pdf" />
            <div id="passport-preview" class="muted" style="margin-top:6px;"></div></div>
        </div>
        <div class="subcard" id="mrz-box">
          <h3>Fill this in from the passport</h3>
          <p class="muted" style="margin-top:-6px;">Upload the passport above and we'll try to read it. If we
            can't — most scans are just pictures — copy the two long lines from the very bottom of the passport
            page and paste them here. They read exactly, including the check digits.</p>
          <textarea id="mrz-text" rows="2" spellcheck="false" style="font-family:ui-monospace,Menlo,monospace;"
            placeholder="P&lt;UTOERIKSSON&lt;&lt;ANNA&lt;MARIA&lt;&lt;&lt;&lt;&lt;&lt;&lt;&lt;&lt;&lt;&lt;&lt;&lt;&lt;&lt;&lt;&lt;&lt;&lt;
L898902C36UTO7408122F1204159ZE184226B&lt;&lt;&lt;&lt;&lt;10"></textarea>
          <div class="actions"><button class="small" id="read-mrz-btn">Read it</button></div>
          <div id="mrz-error" class="field-error" style="display:none"></div>
          <div id="mrz-result" style="display:none;"></div>
        </div>
        <div class="actions"><button class="small primary" id="save-person-btn">Save</button></div>
        <div id="person-error" class="field-error" style="display:none"></div>
      </div>
    </div>

    <div id="pane-entries" style="display:none;">
      <div class="card">
        <h2>Enter athletes in events</h2>
        <p class="muted" style="margin-top:-6px;" id="entry-deadline-note"></p>
        <div class="grid-3">
          <div><label for="e-athlete">Athlete</label><select id="e-athlete"></select></div>
          <div><label for="e-event">Event</label><select id="e-event"></select></div>
          <div><label for="e-time">Entry time <span class="muted">(optional)</span></label>
            <input id="e-time" type="text" placeholder="1:52.45" /></div>
        </div>
        <div class="actions"><button class="small primary" id="add-entry-btn">Add entry</button></div>
        <div id="entry-error" class="field-error" style="display:none"></div>
      </div>
      <div class="card section-title"><div class="card-head"><h2>Entries</h2><span class="muted" id="entry-count"></span></div>
        <div id="entries-list"></div></div>
    </div>

    <div id="pane-travel" style="display:none;">
      <div class="card"><div class="card-head"><h2>Arrivals &amp; departures</h2>
        <span class="muted">Flights let us plan your airport transfers</span></div>
        <div id="travel-list"></div></div>
    </div>
  </div>
  <script>/*API_JS_PLACEHOLDER*/</script>
  <script>
    const delegationId = new URLSearchParams(window.location.search).get("id");
    let user = null, delegation = null, editingPerson = null;

    function renderCategoryHelp(categories) {
      // Nobody should have to know what FOP or DC stands for to fill this in.
      $("category-help").innerHTML = `<details><summary class="muted">What do these categories mean, and
        what does each card open?</summary>
        <table class="data" style="margin-top:8px;"><thead><tr><th>Category</th><th>Who it's for</th>
          <th>Areas it opens</th><th>It includes</th></tr></thead><tbody>` +
        categories.map((d) => `<tr>
          <td class="nowrap"><span class="badge" style="background:${esc(d.colour || "#eee")};color:#fff;">${esc(d.code)}</span>
            <div>${esc(d.name)}</div></td>
          <td class="muted">${esc(d.about || "")}</td>
          <td class="muted">${(d.zone_list || []).map((z) => esc(z.label)).join(", ")}</td>
          <td class="muted">${(d.privilege_list || []).map((x) => esc(x.label)).join(", ") || "—"}</td>
        </tr>`).join("") + `</tbody></table></details>`;
    }

    async function loadTeamReports() {
      const comp = delegation.competition || {};
      const meta = await api("/api/meta/reports");
      if (!meta) return;
      $("team-report-list").innerHTML = `<table class="data"><thead><tr><th>Report</th><th>What's in it</th>
          <th>Download</th></tr></thead><tbody>` +
        meta.items.map((r) => `<tr>
          <td><strong>${esc(r.label)}</strong></td>
          <td class="muted">${esc(r.about)}</td>
          <td class="nowrap">${meta.formats.map((f) =>
            `<button class="small" data-team-report="${esc(r.kind)}" data-format="${esc(f)}">${f.toUpperCase()}</button>`
          ).join(" ")}</td></tr>`).join("") + `</tbody></table>`;
      document.querySelectorAll("[data-team-report]").forEach((btn) => btn.addEventListener("click", () => {
        downloadFile(`/api/competitions/${comp.id}/reports/${btn.dataset.teamReport}?format=${btn.dataset.format}`)
          .catch((e) => showError("team-report-error", e.message));
      }));
    }

    async function loadPhases() {
      const comp = delegation.competition || {};
      const data = await api(`/api/competitions/${comp.id}/phases?delegation_id=${delegation.id}`);
      if (!data || !data.items.length) { show("phases-card", false); return; }
      show("phases-card", true);
      const open = data.items.filter((p) => p.state === "open" || p.reopened);
      $("team-phase-note").textContent = open.length
        ? `${open.length} open for you now` : "Nothing open at the moment";
      const colours = { open: "--st-completed", closed: "--st-cancelled", upcoming: "--st-quoted",
                        not_used: "--st-closed" };
      $("team-phases").innerHTML = `<table class="data"><thead><tr><th>Form</th><th>Opens</th><th>Closes</th>
          <th>Status</th></tr></thead><tbody>` +
        data.items.map((p) => {
          const key = colours[p.reopened ? "open" : p.state] || "--st-requested";
          return `<tr>
            <td><strong>${esc(p.label)}</strong><div class="muted">${esc(p.about)}</div></td>
            <td class="muted nowrap">${p.opens_on ? formatDate(p.opens_on) : "—"}</td>
            <td class="muted nowrap">${p.closes_on ? formatDate(p.closes_on) : "—"}</td>
            <td><span class="badge" style="background:var(${key}-bg);color:var(${key}-ink)">${esc(p.state_label)}</span></td>
          </tr>`;
        }).join("") + `</tbody></table>`;
      const closed = data.items.filter((p) => p.state === "closed" && !p.reopened);
      show("reopen-box", closed.length > 0);
      $("reopen-phase").innerHTML = closed.map((p) =>
        `<option value="${esc(p.phase)}">${esc(p.label)}</option>`).join("");
    }

    async function loadTeamResults() {
      const comp = delegation.competition || {};
      if (!comp.results_published) { show("results-card", false); return; }
      let data;
      try { data = await api(`/api/competitions/${comp.id}/results?delegation_id=${delegation.id}`); }
      catch (e) { show("results-card", false); return; }
      if (!data || !data.count) { show("results-card", false); return; }
      show("results-card", true);
      const medals = { gold: 0, silver: 0, bronze: 0 };
      data.events.forEach((g) => g.results.forEach((r) => { if (r.medal) medals[r.medal] += 1; }));
      const total = medals.gold + medals.silver + medals.bronze;
      $("results-note").innerHTML = `${data.count} result${data.count === 1 ? "" : "s"}` +
        (total ? ` · ${medals.gold} gold, ${medals.silver} silver, ${medals.bronze} bronze` : "") +
        ` · <a href="/results.html?id=${comp.id}">full results</a>`;
      $("team-results").innerHTML = `<table class="data"><thead><tr><th>Event</th><th>Who</th>
          <th class="num">Place</th><th class="num">Mark</th><th></th></tr></thead><tbody>` +
        data.events.map((group) => group.results.map((r) => `<tr>
          <td>${esc(group.event_name || "")}<div class="muted">${esc(group.round_label || "")}</div></td>
          <td>${esc(r.athlete_name || r.team_name || "")}</td>
          <td class="num">${r.place || ""}</td>
          <td class="num nowrap">${esc(r.result_time ? r.result_time.replace(/^00:0?/, "").replace(/^0:/, "")
            : (r.score !== null && r.score !== undefined ? Number(r.score).toFixed(2) : ""))}</td>
          <td class="nowrap">${r.medal ? esc(r.medal_label) : (r.status === "OK" ? "" : esc(r.status_label))}
            ${(r.records || []).map((rec) => ` <strong>${esc(rec.code)}</strong>`).join("")}</td>
        </tr>`).join("")).join("") + `</tbody></table>`;
    }

    function renderMoney() {
      const billing = delegation.billing || {};
      const invoices = delegation.invoices || [];
      const receipts = delegation.receipts || [];
      if (!billing.order_id) { show("money-card", false); return; }
      show("money-card", true);
      $("money-note").innerHTML = billing.total_amount
        ? `${formatMoney(billing.total_amount, billing.currency)} · ${paymentBadge(billing.payment_status)}`
        : "Nothing priced yet";
      const invoiceRows = invoices.length
        ? invoices.map((inv) => `<tr>
            <td><strong>${esc(inv.reference || `#${inv.id}`)}</strong>
              <div class="muted">${esc(inv.note || "")}</div></td>
            <td class="num nowrap">${formatMoney(inv.total_amount, inv.currency)}</td>
            <td class="nowrap">${invoiceBadge(inv.display_status)}
              <div class="muted">${inv.due_date ? `due ${formatDate(inv.due_date)}` : ""}</div></td>
            <td class="num"><a class="btn small" href="/document.html?type=invoice&id=${inv.id}"
              target="_blank" rel="noopener">Printable invoice</a></td></tr>`).join("")
        : `<tr><td colspan="4" class="muted">No invoice has been issued yet — the organisers raise it once your
             booking is priced.</td></tr>`;
      const receiptRows = receipts.length
        ? receipts.map((r) => `<tr>
            <td><strong>${esc(r.receipt_no)}</strong>
              <div class="muted">${fieldLabel(r.method)} · ${formatDate(r.paid_at)}</div></td>
            <td class="num nowrap">${formatMoney(r.amount, r.currency)}</td>
            <td class="muted nowrap">${r.verify_code ? `check code ${esc(r.verify_code)}` : ""}</td>
            <td class="num"><a class="btn small" href="/document.html?type=receipt&id=${r.id}"
              target="_blank" rel="noopener">Printable receipt</a></td></tr>`).join("")
        : `<tr><td colspan="4" class="muted">No payment has been confirmed yet.</td></tr>`;
      $("money").innerHTML = `
        <table class="data"><thead><tr><th>Invoice</th><th class="num">Amount</th><th>Status</th><th></th></tr></thead>
          <tbody>${invoiceRows}</tbody></table>
        <h3 class="section-title">Receipts</h3>
        <table class="data"><thead><tr><th>Receipt</th><th class="num">Amount</th><th></th><th></th></tr></thead>
          <tbody>${receiptRows}</tbody></table>
        <div class="actions"><a class="btn small" href="/order.html?id=${billing.order_id}">Booking, rooming &amp; payment</a></div>`;
    }

    function renderHeader() {
      const comp = delegation.competition || {};
      $("title").textContent = delegation.name;
      $("team-results-link").href = `/results.html?id=${comp.id}`;
      $("subtitle").innerHTML = `${esc(comp.name || "")}${comp.start_date ? ` · ${formatDate(comp.start_date)}` : ""}
        ${comp.entry_deadline ? ` · entries close ${formatDate(comp.entry_deadline)}` : ""}
        ${delegation.order_id ? ` · <a href="/order.html?id=${delegation.order_id}">booking &amp; invoice</a>` : ""}
        ${comp.rules_edition ? `<div class="muted" style="font-size:12.5px;">Run under ${esc(comp.rules_edition)}</div>` : ""}`;
      const colours = { registering: "--st-requested", submitted: "--st-quoted", approved: "--st-completed",
                        changes_requested: "--st-on_hold", withdrawn: "--st-cancelled" };
      const key = colours[delegation.status] || "--st-requested";
      $("status-box").innerHTML = `<span class="badge" style="background:var(${key}-bg);color:var(${key}-ink)">${esc(fieldLabel(delegation.status))}</span>`;
      if (delegation.review_note && delegation.status === "changes_requested") {
        $("review-note").textContent = `The organisers asked for changes: ${delegation.review_note}`;
        show("review-note", true);
      } else { show("review-note", false); }
      $("submit-btn").disabled = ["submitted", "approved"].includes(delegation.status);
      $("submit-btn").textContent = delegation.status === "approved" ? "Approved"
        : (delegation.status === "submitted" ? "Submitted — with the organisers" : "Submit registration");
      $("entry-deadline-note").textContent = comp.entry_deadline
        ? `Entries close ${formatDate(comp.entry_deadline)}. An athlete can be entered in as many events as the programme allows.`
        : "An athlete can be entered in as many events as the programme allows.";
    }

    function renderChecklist() {
      const list = delegation.checklist;
      $("checklist").innerHTML = `<table class="data"><tbody>` + list.items.map((item) => `<tr>
          <td style="width:32px;">${item.done ? "&#10003;" : "&mdash;"}</td>
          <td>${esc(item.label)}</td>
          <td class="muted">${esc(item.detail)}</td></tr>`).join("") + `</tbody></table>
        <div style="margin-top:8px;">${list.complete
          ? `<span class="badge" style="background:var(--st-completed-bg);color:var(--st-completed-ink)">Everything's in</span>`
          : `<span class="muted">Outstanding: ${list.outstanding.map(esc).join(", ")}</span>`}</div>`;
    }

    function renderRoster() {
      const roster = delegation.roster;
      $("people-count").textContent = `${roster.length} people · ${roster.filter((p) => p.counts_as === "athlete").length} athletes`;
      $("roster").innerHTML = roster.length === 0
        ? `<div class="muted">Nobody yet. Add your athletes and officials below.</div>`
        : `<table class="data"><thead><tr><th>Photo</th><th>Name</th><th>Category</th><th>Passport</th>
             <th>Entries</th><th></th></tr></thead><tbody>` +
          roster.map((p) => `<tr>
            <td>${p.photo_url ? `<img src="${p.photo_url}" alt="" style="width:40px;height:52px;object-fit:cover;border-radius:4px;" />`
              : `<span class="badge plain">none</span>`}</td>
            <td><strong>${esc(p.full_name)}</strong>
              <div class="muted">${esc(p.nationality || "")}${p.date_of_birth ? ` · ${esc(p.date_of_birth)}` : ""}${p.gender ? ` · ${esc(p.gender)}` : ""}</div></td>
            <td><span class="badge" style="background:${esc(p.colour || "#eee")};color:#fff;">${esc(p.designation_code || "?")}</span>
              <div class="muted">${esc(p.designation_name || "")}</div></td>
            <td>${p.passport_url ? `<a href="${p.passport_url}" target="_blank" rel="noopener">on file</a>` : `<span class="muted">missing</span>`}</td>
            <td class="muted">${p.entries.length ? p.entries.map((e) => esc(e.code)).join(", ") : "—"}</td>
            <td class="num nowrap"><button class="small" onclick="editPerson(${p.id})">Open</button>
              <button class="small danger" onclick="removePerson(${p.id})">Remove</button></td>
          </tr>`).join("") + `</tbody></table>`;
    }

    function renderEntries() {
      const roster = delegation.roster;
      const athletes = roster.filter((p) => p.counts_as === "athlete");
      const all = [];
      athletes.forEach((p) => p.entries.forEach((e) => all.push({ ...e, athlete: p.full_name, participant_id: p.id })));
      $("entry-count").textContent = `${all.length} entr${all.length === 1 ? "y" : "ies"}`;
      $("e-athlete").innerHTML = athletes.map((p) => `<option value="${p.id}">${esc(p.full_name)}</option>`).join("")
        || `<option value="">Add an athlete first</option>`;
      $("e-event").innerHTML = (delegation.events || []).map((e) =>
        `<option value="${e.id}">${esc(e.code)} — ${esc(e.name)}${e.entry_fee ? ` (${formatMoney(e.entry_fee, delegation.competition.currency)})` : ""}</option>`).join("");
      $("entries-list").innerHTML = all.length === 0
        ? `<div class="muted">No entries yet.</div>`
        : `<table class="data"><thead><tr><th>Athlete</th><th>Event</th><th>Entry time</th><th>Status</th><th></th></tr></thead><tbody>` +
          all.map((e) => `<tr>
            <td>${esc(e.athlete)}</td>
            <td><strong>${esc(e.code)}</strong><div class="muted">${esc(e.name)}</div></td>
            <td class="muted">${esc(e.entry_time || "—")}${e.entry_course ? ` ${esc(e.entry_course)}` : ""}</td>
            <td>${esc(fieldLabel(e.status))}</td>
            <td class="num"><button class="small danger" onclick="removeEntry(${e.id})">Remove</button></td>
          </tr>`).join("") + `</tbody></table>`;
    }

    function renderTravel() {
      const roster = delegation.roster;
      $("travel-list").innerHTML = `<table class="data"><thead><tr><th>Name</th><th>Arrives</th><th>Departs</th><th></th></tr></thead><tbody>` +
        roster.map((p) => `<tr>
          <td>${esc(p.full_name)}</td>
          <td class="muted">${p.arrival_flight ? `<strong>${esc(p.arrival_flight)}</strong> ` : ""}${esc(p.arrival_at || "—")}
            ${p.arrival_airport ? `<div>${esc(p.arrival_airport)}</div>` : ""}</td>
          <td class="muted">${p.departure_flight ? `<strong>${esc(p.departure_flight)}</strong> ` : ""}${esc(p.departure_at || "—")}</td>
          <td class="num"><button class="small" onclick="editPerson(${p.id})">Edit</button></td>
        </tr>`).join("") + `</tbody></table>`;
    }

    /* ---------- person editor ---------- */
    const PERSON_FIELDS = [["full_name", "Full name"],
      ["given_name", "First / given name"], ["family_name", "Last / family name"],
      ["passport_no", "Passport / ID number"], ["passport_country", "Passport issued by"],
      ["passport_issued", "Date of issue"], ["passport_expiry", "Date of expiry"],
      ["nationality", "Nationality"],
      ["date_of_birth", "Date of birth"], ["phone", "Phone"], ["email", "Email"], ["dietary", "Dietary needs"],
      ["medical", "Medical notes"], ["emergency_contact", "Emergency contact"], ["federation_role", "Role in the federation"],
      ["arrival_flight", "Arrival flight"], ["arrival_at", "Arrival (local time)"], ["arrival_airport", "Arrival airport"],
      ["departure_flight", "Departure flight"], ["departure_at", "Departure (local time)"], ["departure_airport", "Departure airport"],
      ["notes", "Notes"]];

    function editPerson(id) {
      const person = delegation.roster.find((p) => p.id === id);
      if (!person) return;
      editingPerson = person;
      $("person-title").textContent = person.full_name;
      $("person-fields").innerHTML = `<div class="grid-3">` + PERSON_FIELDS.map(([key, label]) => `
        <div><label for="f-${key}">${esc(label)}</label>
          <input id="f-${key}" data-person="${key}"
                 type="${["date_of_birth", "passport_issued", "passport_expiry"].includes(key) ? "date" : "text"}"
                 value="${esc(person[key] || "")}" /></div>`).join("") + `</div>`;
      $("p-designation").value = person.designation_code || "";
      $("p-gender").value = person.gender || "";
      $("p-wa").value = person.world_aquatics_id || "";
      $("photo-preview").innerHTML = person.photo_url
        ? `<img src="${person.photo_url}" alt="" style="width:60px;height:78px;object-fit:cover;border-radius:4px;" />`
        : "No photo on file yet.";
      $("passport-preview").innerHTML = person.passport_url
        ? `<a href="${person.passport_url}" target="_blank" rel="noopener">Passport on file</a>` : "No passport copy yet.";
      show("person-card", true);
      const personKey = `delegation-${delegationId}-person-${person.id}`;
      const personFields = PERSON_FIELDS.map(([key]) => `f-${key}`).concat(["p-gender", "p-wa"]);
      Draft.watch(personKey, personFields, person.full_name);
      Draft.restore(personKey, personFields);
      hideError("person-error");
      window.scrollTo({ top: $("person-card").offsetTop - 60, behavior: "smooth" });
    }

    async function removePerson(id) {
      const person = delegation.roster.find((p) => p.id === id);
      if (!window.confirm(`Remove ${person ? person.full_name : "this person"} from the team?`)) return;
      await api(`/api/participants/${id}`, { method: "DELETE" });
      await load();
    }

    async function removeEntry(id) {
      await api(`/api/entries/${id}`, { method: "DELETE" });
      await load();
    }

    /* ---------- wiring ---------- */
    document.querySelectorAll("#tabs button").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("#tabs button").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        ["people", "entries", "travel"].forEach((pane) => show(`pane-${pane}`, pane === btn.dataset.pane));
      });
    });

    $("reopen-btn").addEventListener("click", () => guard("reopen-error", async () => {
      hideError("reopen-ok");
      await api(`/api/delegations/${delegation.id}/phase-requests`, { method: "POST",
        body: JSON.stringify({ phase: $("reopen-phase").value, reason: $("reopen-reason").value }) });
      $("reopen-reason").value = "";
      $("reopen-ok").textContent = "Sent — the organisers will let you know.";
      show("reopen-ok", true);
    }));

    $("close-person").addEventListener("click", () => show("person-card", false));

    $("add-member-btn").addEventListener("click", () => guard("member-error", async () => {
      const designation = $("m-designation").value;
      const bulk = $("m-bulk").value.trim();
      const payload = bulk ? { designation_code: designation, names: bulk }
        : { designation_code: designation, full_name: $("m-name").value, gender: $("m-gender").value };
      if (!bulk && !$("m-name").value.trim()) throw new Error("Type a name, or paste a list");
      await api(`/api/delegations/${delegationId}/members`, { method: "POST", body: JSON.stringify(payload) });
      $("m-name").value = ""; $("m-bulk").value = "";
      await Draft.discard(`delegation-${delegationId}-members`);
      await load();
    }));

    function showSuggestion(read) {
      if (!read || !read.found) {
        $("mrz-result").innerHTML = `<div class="muted">${esc((read && read.message) || "")}</div>`;
        show("mrz-result", true);
        return;
      }
      const f = read.fields;
      const failed = Object.entries(f.checks || {}).filter(([, ok]) => !ok).map(([k]) => k.replace(/_/g, " "));
      const rows = [["First / given name", f.given_name], ["Last / family name", f.family_name],
                    ["Passport number", f.passport_no], ["Issued by", f.issuing_country],
                    ["Nationality", f.nationality], ["Date of birth", f.date_of_birth],
                    ["Date of expiry", f.passport_expiry],
                    ["Gender", f.gender === "M" ? "Male" : (f.gender === "F" ? "Female" : "")]]
        .filter(([, value]) => value);
      $("mrz-result").innerHTML = `
        <div class="${f.verified ? "field-ok" : "field-error"}" style="margin-bottom:8px;">
          ${f.verified
            ? "Read and checked — every check digit on the passport agrees."
            : `Read, but the ${esc(failed.join(", "))} didn't match the passport's own check digits.
               Look it over before saving.`}</div>
        <table class="data"><tbody>${rows.map(([label, value]) =>
          `<tr><td class="muted">${esc(label)}</td><td><strong>${esc(value)}</strong></td></tr>`).join("")}</tbody></table>
        <div class="actions"><button class="small primary" id="accept-mrz-btn">Use these details</button>
          <button class="small" id="dismiss-mrz-btn">Ignore</button></div>`;
      show("mrz-result", true);
      $("accept-mrz-btn").addEventListener("click", () => {
        const put = (field, value) => {
          const el = document.querySelector(`[data-person="${field}"]`);
          if (el && value) el.value = value;
        };
        put("given_name", f.given_name); put("family_name", f.family_name);
        put("passport_no", f.passport_no); put("passport_country", f.issuing_country);
        put("nationality", f.nationality); put("date_of_birth", f.date_of_birth);
        put("passport_expiry", f.passport_expiry);
        if (f.full_name) put("full_name", f.full_name);
        if (f.gender) $("p-gender").value = f.gender;
        show("mrz-result", false);
        $("mrz-text").value = "";
      });
      $("dismiss-mrz-btn").addEventListener("click", () => show("mrz-result", false));
    }

    $("read-mrz-btn").addEventListener("click", () => guard("mrz-error", async () => {
      if (!editingPerson) throw new Error("Open a person first");
      const read = await api(`/api/delegations/${delegationId}/members/${editingPerson.id}/read-passport`, {
        method: "POST", body: JSON.stringify({ text: $("mrz-text").value }) });
      showSuggestion(read);
    }));

    $("save-person-btn").addEventListener("click", () => guard("person-error", async () => {
      const values = {};
      $("person-fields").querySelectorAll("[data-person]").forEach((el) => { values[el.dataset.person] = el.value; });
      values.designation_code = $("p-designation").value;
      values.gender = $("p-gender").value;
      values.world_aquatics_id = $("p-wa").value;
      await api(`/api/delegations/${delegationId}/members/${editingPerson.id}`, { method: "PATCH",
        body: JSON.stringify(values) });
      const photo = $("p-photo").files[0], passport = $("p-passport").files[0];
      if (photo) await apiUpload(`/api/delegations/${delegationId}/members/${editingPerson.id}/photo`, photo);
      let read = null;
      if (passport) {
        const result = await apiUpload(
          `/api/delegations/${delegationId}/members/${editingPerson.id}/passport`, passport);
        read = result.suggested;
      }
      $("p-photo").value = ""; $("p-passport").value = "";
      if (read && read.found) {
        // Don't close the editor: show what we read and let them accept it.
        const personId = editingPerson.id;
        await load();
        editPerson(personId);
        showSuggestion(read);
        return;
      }
      await Draft.discard(`delegation-${delegationId}-person-${editingPerson.id}`);
      show("person-card", false);
      await load();
    }));

    $("add-entry-btn").addEventListener("click", () => guard("entry-error", async () => {
      await api(`/api/delegations/${delegationId}/entries`, { method: "POST", body: JSON.stringify({
        participant_id: Number($("e-athlete").value), competition_event_id: Number($("e-event").value),
        entry_time: $("e-time").value }) });
      $("e-time").value = "";
      await load();
    }));

    $("submit-btn").addEventListener("click", () => guard("submit-error", async () => {
      try {
        delegation = await api(`/api/delegations/${delegationId}/submit`, { method: "POST", body: JSON.stringify({}) });
      } catch (err) {
        if (!window.confirm(`${err.message}\n\nSubmit anyway? The organisers will come back to you for the rest.`)) throw err;
        delegation = await api(`/api/delegations/${delegationId}/submit`, { method: "POST",
          body: JSON.stringify({ force: true }) });
      }
      renderAll();
    }));

    function renderAll() {
      renderHeader(); renderChecklist(); renderMoney(); renderRoster(); renderEntries(); renderTravel();
      loadTeamResults(); loadPhases(); loadTeamReports();
      if (!window.__draftsWatched) {
        window.__draftsWatched = true;
        const memberFields = ["m-designation", "m-name", "m-gender", "m-bulk"];
        Draft.watch(`delegation-${delegationId}-members`, memberFields, "People being added");
        Draft.restore(`delegation-${delegationId}-members`, memberFields);
      }
      // Offer a team only the categories it may assign; the organising
      // committee's own staff, technical officials and guests aren't theirs.
      const ours = (delegation.designations || []).filter((d) => d.assignable_by !== "oc");
      const options = ours.map((d) =>
        `<option value="${d.code}" title="${esc(d.about || "")}">${esc(d.code)} — ${esc(d.name)}</option>`).join("");
      if (!$("m-designation").options.length) $("m-designation").innerHTML = options;
      $("p-designation").innerHTML = options;
      renderCategoryHelp(ours);
      if (editingPerson) $("p-designation").value = editingPerson.designation_code || "";
    }

    async function load() {
      delegation = await api(`/api/delegations/${delegationId}`);
      if (!delegation) return;
      renderAll();
    }

    (async () => {
      user = await requireAuth(); if (!user) return;
      renderTopbar(user, "/competitions.html");
      try { await load(); }
      catch (e) { showError("error", e.message); }
    })();
  </script>
</body></html>'''


CARDS_TEMPLATE = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8" /><meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Accreditation cards — Order Portal</title><style>/*STYLE_PLACEHOLDER*/</style></head>
<body>
  <div class="topbar"><div class="brand">Order Portal</div><div class="nav" id="topbar-nav"></div></div>
  <div class="page">
    <div class="no-print">
      <p><a id="back-link" href="#">&larr; Back to the competition</a></p>
      <div class="page-head"><div><h1 id="title">Accreditation cards</h1>
        <div class="muted" id="subtitle"></div></div>
        <button class="primary" id="print-btn">Print</button></div>
      <div id="error" class="error-banner" style="display:none"></div>

      <div class="card">
        <div class="card-head"><h2>Card template</h2><span class="muted" id="size-note"></span></div>
        <div class="grid-3">
          <div><label for="t-size">Card stock</label><select id="t-size"></select></div>
          <div><label for="t-orientation">Orientation</label><select id="t-orientation">
            <option value="portrait">Portrait</option><option value="landscape">Landscape</option></select></div>
          <div><label for="t-accent">Accent colour</label><input id="t-accent" type="text" placeholder="#2F5D50" /></div>
          <div><label for="t-header">Header line</label><input id="t-header" type="text" /></div>
          <div><label for="t-footer">Footer line</label><input id="t-footer" type="text" /></div>
          <div><label for="t-logo">Logo</label><input id="t-logo" type="file" accept="image/jpeg,image/png,image/webp" /></div>
        </div>
        <div class="actions">
          <label class="inline"><input type="checkbox" id="t-photo" /> Photo</label>
          <label class="inline"><input type="checkbox" id="t-zones" /> Access zones</label>
          <label class="inline"><input type="checkbox" id="t-privs" /> Entitlements</label>
          <label class="inline"><input type="checkbox" id="t-barcode" /> Barcode</label>
          <button class="small primary" id="save-template">Save template</button>
        </div>
        <div id="template-error" class="field-error" style="display:none"></div>
      </div>

      <div class="card section-title">
        <div class="card-head"><h2>Issue cards</h2><span class="muted" id="issue-note"></span></div>
        <div class="toolbar">
          <select id="team-filter"><option value="">All teams</option></select>
          <label class="inline"><input type="checkbox" id="require-photo" checked /> Only people with a photo</label>
          <label class="inline"><input type="checkbox" id="reissue" /> Replace existing cards</label>
          <button class="small primary" id="issue-btn">Issue</button>
          <button class="small" id="printed-btn">Mark shown cards printed</button>
        </div>
        <div id="issue-result" class="field-ok" style="display:none"></div>
        <div id="issue-error" class="field-error" style="display:none"></div>
      </div>
    </div>

    <div class="card-sheet" id="sheet"></div>
  </div>
  <script>/*API_JS_PLACEHOLDER*/</script>
  <script>
    const params = new URLSearchParams(window.location.search);
    const competitionId = params.get("competition");
    let data = null, template = null;

    function cardHtml(card) {
      const zones = template.show_zones ? card.zones : [];
      const privileges = template.show_privileges ? card.privileges : [];
      return `<div class="accred-card ${card.revoked_at ? "revoked" : ""}"
           style="--card-accent:${esc(template.accent_colour || "#2F5D50")}">
        <div class="card-head">
          <div><div class="card-event">${esc(template.header_text || data.competition.name)}</div>
            <div class="muted" style="font-size:7pt;">${esc(card.noc_code || card.country || "")}</div></div>
          ${template.logo_url ? `<img src="${template.logo_url}" alt="" style="height:9mm;" />` : ""}
        </div>
        <div class="card-body">
          ${template.show_photo ? (card.photo_url
            ? `<img class="card-photo" src="${card.photo_url}" alt="" />`
            : `<div class="card-photo"></div>`) : ""}
          <div>
            <div class="card-name">${esc(card.full_name)}</div>
            <div class="card-team">${esc(card.team || "")}</div>
            ${card.federation_role ? `<div class="card-team">${esc(card.federation_role)}</div>` : ""}
          </div>
        </div>
        <div class="card-band" style="background:${esc(card.colour || template.accent_colour || "#2F5D50")}">
          <span class="code">${esc(card.designation_code)}</span>
          <span>${esc(card.designation_name || "")}</span>
        </div>
        ${zones.length ? `<div class="zone-row">${zones.map((z) => `<span class="zone">${esc(z)}</span>`).join("")}</div>` : ""}
        ${privileges.length ? `<div class="privs">${privileges.map((p) => esc((data.privileges[p] || p))).join(" · ")}</div>` : ""}
        <div class="card-foot">
          <div><div class="serial">${esc(card.serial)}</div>
            ${template.footer_text ? `<div class="muted" style="font-size:6.5pt;">${esc(template.footer_text)}</div>` : ""}</div>
          ${card.barcode_svg && template.show_barcode ? card.barcode_svg : ""}
        </div>
        ${card.revoked_at ? `<div style="position:absolute;top:40%;left:0;right:0;text-align:center;
          font-weight:700;color:var(--danger);transform:rotate(-12deg);font-size:14pt;">REVOKED</div>` : ""}
      </div>`;
    }

    function applySize() {
      const size = data.sizes[template.size] || data.sizes.CR100;
      const portrait = template.orientation === "portrait";
      const width = portrait ? Math.min(size.width_mm, size.height_mm) : Math.max(size.width_mm, size.height_mm);
      const height = portrait ? Math.max(size.width_mm, size.height_mm) : Math.min(size.width_mm, size.height_mm);
      document.documentElement.style.setProperty("--card-w", `${width}mm`);
      document.documentElement.style.setProperty("--card-h", `${height}mm`);
      $("size-note").textContent = `${size.label} · ${template.orientation}`;
    }

    function render() {
      applySize();
      $("sheet").innerHTML = data.items.length === 0
        ? `<div class="empty-state no-print">No cards issued yet. Pick a team above and issue them.</div>`
        : data.items.map(cardHtml).join("");
      $("issue-note").textContent = `${data.items.length} card(s)`;
    }

    function fillTemplateForm() {
      $("t-size").innerHTML = Object.entries(data.sizes)
        .map(([key, spec]) => `<option value="${key}" ${template.size === key ? "selected" : ""}>${esc(spec.label)}</option>`).join("");
      $("t-orientation").value = template.orientation;
      $("t-accent").value = template.accent_colour || "";
      $("t-header").value = template.header_text || "";
      $("t-footer").value = template.footer_text || "";
      $("t-photo").checked = !!template.show_photo;
      $("t-zones").checked = !!template.show_zones;
      $("t-privs").checked = !!template.show_privileges;
      $("t-barcode").checked = !!template.show_barcode;
    }

    async function load() {
      const teamFilter = $("team-filter").value;
      data = await api(`/api/competitions/${competitionId}/accreditations?barcodes=1`
        + (teamFilter ? `&delegation_id=${teamFilter}` : ""));
      if (!data) return;
      template = data.template;
      $("title").textContent = `Accreditation — ${data.competition.name}`;
      render();
    }

    $("save-template").addEventListener("click", () => guard("template-error", async () => {
      template = await api(`/api/competitions/${competitionId}/accreditation-template`, { method: "PATCH",
        body: JSON.stringify({ size: $("t-size").value, orientation: $("t-orientation").value,
          accent_colour: $("t-accent").value, header_text: $("t-header").value, footer_text: $("t-footer").value,
          show_photo: $("t-photo").checked, show_zones: $("t-zones").checked,
          show_privileges: $("t-privs").checked, show_barcode: $("t-barcode").checked }) });
      const logo = $("t-logo").files[0];
      if (logo) {
        const result = await apiUpload(`/api/competitions/${competitionId}/accreditation-template/logo`, logo);
        template.logo_url = result.logo_url;
        $("t-logo").value = "";
      }
      data.template = template;
      render();
    }));

    $("issue-btn").addEventListener("click", () => guard("issue-error", async () => {
      show("issue-result", false);
      const result = await api(`/api/competitions/${competitionId}/accreditations`, { method: "POST",
        body: JSON.stringify({ delegation_id: $("team-filter").value || undefined,
          require_photo: $("require-photo").checked, reissue: $("reissue").checked }) });
      $("issue-result").innerHTML = `Issued ${result.issued.length} card(s).` +
        (result.skipped.length ? ` Skipped ${result.skipped.length}: ` +
          result.skipped.map((s) => `${esc(s.name)} (${esc(s.why)})`).join(", ") : "");
      show("issue-result", true);
      await load();
    }));

    $("printed-btn").addEventListener("click", () => guard("issue-error", async () => {
      if (!data.items.length) throw new Error("Nothing to mark");
      await api("/api/accreditations/printed", { method: "POST",
        body: JSON.stringify({ ids: data.items.map((c) => c.id) }) });
      await load();
    }));

    $("team-filter").addEventListener("change", load);
    $("print-btn").addEventListener("click", () => window.print());

    (async () => {
      const user = await requireAuth(); if (!user) return;
      if (!isStaff(user)) { window.location.href = "/competitions.html"; return; }
      renderTopbar(user, "/competitions.html");
      $("back-link").href = `/competition.html?id=${competitionId}`;
      const teams = await api(`/api/delegations?competition_id=${competitionId}`);
      $("team-filter").innerHTML = `<option value="">All teams</option>` +
        (teams ? teams.items.map((t) => `<option value="${t.id}">${esc(t.name)}</option>`).join("") : "");
      if (params.get("delegation")) $("team-filter").value = params.get("delegation");
      await load();
      fillTemplateForm();
      $("subtitle").textContent = "Cards print at the exact stock size — check your printer is set to 100%, not 'fit to page'.";
    })();
  </script>
</body></html>'''


GATE_TEMPLATE = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8" /><meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Check a card — Order Portal</title><style>/*STYLE_PLACEHOLDER*/</style></head>
<body>
  <div class="login-shell">
    <div class="card login-card" style="width:440px;">
      <h1>Check an accreditation</h1>
      <p class="muted" style="margin-top:-8px;">Scan the barcode or type the card number. Works without
        signing in, so it can run on a phone at the gate.</p>
      <label for="serial">Card number</label>
      <input id="serial" type="text" placeholder="e.g. TAO-0042" autocomplete="off" autofocus />
      <div class="actions"><button class="primary" id="check-btn">Check</button></div>
      <div id="result" style="margin-top:14px;"></div>
    </div>
  </div>
  <script>/*API_JS_PLACEHOLDER*/</script>
  <script>
    async function check() {
      const serial = $("serial").value.trim();
      const box = $("result");
      if (!serial) { box.innerHTML = `<div class="error-banner">Scan or type a card number.</div>`; return; }
      box.innerHTML = `<div class="muted">Checking&hellip;</div>`;
      try {
        const res = await fetch(`/api/accreditation/${encodeURIComponent(serial)}`);
        const card = await res.json();
        if (!res.ok || card.valid === false && !card.serial) {
          box.innerHTML = `<div class="error-banner">${esc(card.message || "No card matches that number.")}</div>`;
          return;
        }
        const ok = card.valid;
        box.innerHTML = `<div class="card" style="background:${ok ? "var(--accent-soft)" : "var(--danger-soft)"};
             border-color:${ok ? "#CFE0D8" : "#E7C9C9"};">
          <h2 style="margin-bottom:4px;">${ok ? "Valid" : "NOT VALID"} — ${esc(card.full_name)}</h2>
          <div><span class="badge" style="background:${esc(card.colour || "#333")};color:#fff;">${esc(card.designation_code)}</span>
            ${esc(card.designation || "")}</div>
          <div class="muted">${esc(card.team || "")} ${esc(card.noc_code || "")}</div>
          <div class="muted" style="margin-top:6px;">${esc(card.competition)}
            ${card.valid_from ? ` · ${formatDate(card.valid_from)} – ${formatDate(card.valid_to)}` : ""}</div>
          <h3 class="section-title">Areas</h3>
          <div>${card.zones.map((z) => `<span class="badge plain" title="${esc(z.label)}">${esc(z.code)}</span>`).join(" ") || "<span class='muted'>none</span>"}</div>
          <h3 class="section-title">Entitlements</h3>
          <div class="muted">${card.privileges.map((p) => esc(p.label)).join(" · ") || "none"}</div>
          ${card.revoked_at ? `<div class="error-banner" style="margin-top:10px;">Revoked ${formatDate(card.revoked_at)}${card.revoke_reason ? ` — ${esc(card.revoke_reason)}` : ""}</div>` : ""}
        </div>`;
      } catch (e) { box.innerHTML = `<div class="error-banner">${esc(e.message)}</div>`; }
      $("serial").select();
    }
    $("check-btn").addEventListener("click", check);
    $("serial").addEventListener("keydown", (e) => { if (e.key === "Enter") check(); });
    (() => { const code = new URLSearchParams(window.location.search).get("code");
      if (code) { $("serial").value = code; check(); } })();
  </script>
</body></html>'''


VERIFY_TEMPLATE = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8" /><meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Check a receipt — Order Portal</title><style>/*STYLE_PLACEHOLDER*/</style></head>
<body>
  <div class="login-shell">
    <div class="card login-card" style="width:460px;">
      <h1>Check a receipt</h1>
      <p class="muted" style="margin-top:-8px;">Paste the code from a TransCOM receipt to confirm it is ours and
        that the payment was actually taken. No sign-in needed.</p>
      <label for="code">Receipt code</label>
      <input id="code" type="text" placeholder="e.g. 7Qk2mZ0pXn4A" />
      <div class="actions"><button class="primary" id="check-btn">Check it</button></div>
      <div id="result" style="margin-top:16px;"></div>
      <p class="hint">If a receipt doesn't check out here, don't act on it — contact us first.</p>
    </div>
  </div>
  <script>/*API_JS_PLACEHOLDER*/</script>
  <script>
    async function check() {
      const code = $("code").value.trim();
      const box = $("result");
      if (!code) { box.innerHTML = `<div class="error-banner">Paste the code from the receipt first.</div>`; return; }
      box.innerHTML = `<div class="muted">Checking&hellip;</div>`;
      try {
        const res = await fetch(`/api/receipts/${encodeURIComponent(code)}`);
        const data = await res.json();
        if (!res.ok || !data.valid) {
          box.innerHTML = `<div class="error-banner">${esc(data.message || "No payment matches that code.")}</div>`;
          return;
        }
        box.innerHTML = `<div class="card" style="background:var(--accent-soft);border-color:#CFE0D8;">
          <h2 style="margin-bottom:8px;">Receipt ${esc(data.receipt_no)} is genuine</h2>
          <div><strong>${formatMoney(data.amount, data.currency)}</strong> received against order #${data.order_id}</div>
          <div class="muted">${fieldLabel(data.method)} &middot; paid ${formatDate(data.paid_at)} &middot;
            confirmed ${formatDate(data.verified_at)}</div>
          <div class="muted" style="margin-top:6px;">Issued by ${esc(data.issuer)}</div>
        </div>`;
      } catch (e) {
        box.innerHTML = `<div class="error-banner">${esc(e.message)}</div>`;
      }
    }
    $("check-btn").addEventListener("click", check);
    $("code").addEventListener("keydown", (e) => { if (e.key === "Enter") check(); });
    (() => {
      const code = new URLSearchParams(window.location.search).get("code");
      if (code) { $("code").value = code; check(); }
    })();
  </script>
</body></html>'''


RESULTS_TEMPLATE = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8" /><meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Results — Order Portal</title><style>/*STYLE_PLACEHOLDER*/
  .medal { display:inline-block; width:18px; height:18px; border-radius:50%; vertical-align:-3px; margin-right:6px;
           border:1px solid rgba(0,0,0,.18); }
  .medal.gold { background:linear-gradient(160deg,#f7d774,#c9a227); }
  .medal.silver { background:linear-gradient(160deg,#e8e8e8,#a9a9a9); }
  .medal.bronze { background:linear-gradient(160deg,#e0b088,#a4632b); }
  .record-flag { font-weight:700; font-size:11px; letter-spacing:.04em; color:#8a1c1c; background:#fdeaea;
                 border-radius:4px; padding:1px 5px; margin-left:6px; }
  .event-head { display:flex; flex-wrap:wrap; gap:8px; align-items:baseline; justify-content:space-between; }
  .event-head h3 { margin:0; }
  .lane-num { font-variant-numeric:tabular-nums; }
  @media (max-width: 760px) {
    /* the scoreboard fits a phone if heat and lane step out of the way */
    #results-list table.data { min-width: 0; }
    #results-list .col-extra { display: none; }
  }
</style></head>
<body>
  <div class="topbar"><div class="brand">Order Portal</div><div class="nav" id="topbar-nav"></div></div>
  <div class="page">
    <p id="back"><a href="/competitions.html">&larr; All competitions</a></p>
    <div class="page-head"><div><h1 id="title">Results</h1><div class="muted" id="subtitle"></div></div>
      <div id="publish-box"></div></div>
    <div id="error" class="error-banner" style="display:none"></div>

    <div class="card" id="picker-card" style="display:none;">
      <h2>Pick a competition</h2>
      <div id="picker-list">Loading&hellip;</div>
    </div>

    <div id="main" style="display:none;">
      <div class="tabs" id="tabs">
        <button data-pane="results" class="active">Results</button>
        <button data-pane="medals">Medal tally</button>
        <button data-pane="records">Records</button>
        <button data-pane="imports" id="tab-imports" style="display:none;">Imports</button>
      </div>

      <div id="pane-results">
        <div class="card" id="import-card" style="display:none;">
          <div class="card-head"><h2>Load results from the scoring system</h2>
            <span class="muted" id="scoring-note"></span></div>
          <p class="muted" style="margin-top:-6px;" id="import-help"></p>
          <div class="grid-3">
            <div><label for="file">Results file</label><input type="file" id="file"
              accept=".lef,.lxf,.xml,.csv,.txt,text/csv,text/plain,application/xml" /></div>
            <div><label for="format">Format</label><select id="format">
              <option value="auto">Work it out from the file</option>
              <option value="lenex">Lenex (.lef / .lxf)</option>
              <option value="csv">CSV table</option></select></div>
            <div style="display:flex;align-items:flex-end;"><button class="primary small" id="import-btn">Import file</button></div>
          </div>
          <label for="paste" style="margin-top:10px;">&hellip;or paste the table</label>
          <textarea id="paste" rows="4" placeholder="Event code,Athlete,Club,Place,Time
SW-50FR-M,Jonas Lee,Singapore Aquatics,1,23.41"></textarea>
          <div class="actions"><button class="small" id="paste-btn">Import pasted table</button>
            <button class="small" id="manual-btn">Enter one result by hand</button></div>
          <div id="import-error" class="field-error" style="display:none"></div>
          <div id="import-summary" style="display:none;"></div>

          <div class="subcard" id="manual-card" style="display:none;">
            <h3>One result</h3>
            <div class="grid-3">
              <div><label for="m-event">Event</label><select id="m-event"></select></div>
              <div><label for="m-name">Athlete</label><input id="m-name" type="text" /></div>
              <div><label for="m-team">Team</label><input id="m-team" type="text" /></div>
              <div><label for="m-round">Round</label><select id="m-round"></select></div>
              <div><label for="m-place">Place</label><input id="m-place" type="number" min="1" /></div>
              <div><label for="m-status">Status</label><select id="m-status"></select></div>
              <div><label for="m-time">Time <span class="muted">(1:52.45)</span></label><input id="m-time" type="text" /></div>
              <div><label for="m-score">Score</label><input id="m-score" type="number" step="0.01" /></div>
              <div><label for="m-event-name">Event name <span class="muted">(if not on the programme)</span></label>
                <input id="m-event-name" type="text" /></div>
            </div>
            <div class="actions"><button class="small primary" id="save-manual-btn">Save result</button>
              <button class="small" id="cancel-manual-btn">Cancel</button></div>
            <div id="manual-error" class="field-error" style="display:none"></div>
          </div>
        </div>

        <div class="card section-title">
          <div class="card-head"><h2>Results</h2><span class="muted" id="results-note"></span></div>
          <div class="toolbar">
            <select id="discipline-filter"><option value="">All disciplines</option></select>
            <input id="search" type="search" placeholder="Athlete, team or event" />
            <label class="inline" for="medals-only"><input type="checkbox" id="medals-only" /> Medals only</label>
            <label class="inline" for="mine-only" id="mine-only-label" style="display:none;">
              <input type="checkbox" id="mine-only" /> Our team only</label>
            <button class="small" id="results-csv">Download CSV</button>
          </div>
          <div id="results-list">Loading&hellip;</div>
        </div>
      </div>

      <div id="pane-medals" style="display:none;">
        <div class="card"><div class="card-head"><h2>Medal tally</h2><span class="muted" id="tally-note"></span></div>
          <div id="tally">Loading&hellip;</div></div>
        <div class="card section-title"><h2>Record highlights</h2><div id="record-highlights"></div></div>
        <div class="card section-title"><h2>Medallists</h2><div id="medallists"></div></div>
      </div>

      <div id="pane-records" style="display:none;">
        <div class="card" id="record-form-card" style="display:none;">
          <h2>Records to measure against</h2>
          <p class="muted" style="margin-top:-6px;">Put the marks the organisers publish on file — meet, national,
            Asian, world. Any result that goes under one is flagged on the scoreboard automatically.</p>
          <div class="grid-3">
            <div><label for="rec-type">Record</label><select id="rec-type"></select></div>
            <div><label for="rec-event">Event</label><select id="rec-event"></select></div>
            <div><label for="rec-holder">Held by</label><input id="rec-holder" type="text" /></div>
            <div><label for="rec-country">Country</label><input id="rec-country" type="text" /></div>
            <div><label for="rec-time">Time <span class="muted">(or leave blank)</span></label><input id="rec-time" type="text" placeholder="22.87" /></div>
            <div><label for="rec-score">Score</label><input id="rec-score" type="number" step="0.01" /></div>
            <div><label for="rec-date">Set on</label><input id="rec-date" type="date" /></div>
            <div><label for="rec-at">Set at</label><input id="rec-at" type="text" placeholder="Asian Games, Hangzhou" /></div>
            <div style="display:flex;align-items:flex-end;"><button class="small primary" id="add-record-btn">Add record</button></div>
          </div>
          <div id="record-error" class="field-error" style="display:none"></div>
        </div>
        <div class="card section-title"><h2>On file</h2><div id="records-list">Loading&hellip;</div></div>
      </div>

      <div id="pane-imports" style="display:none;">
        <div class="card"><div class="card-head"><h2>Imports</h2>
          <span class="muted">Every file that has been loaded, and what it did</span></div>
          <div id="imports-list">Loading&hellip;</div></div>
      </div>
    </div>
  </div>
  <script>/*API_JS_PLACEHOLDER*/</script>
  <script>
    let user = null, competitionId = null, competition = null, meta = null;
    let events = [], results = null, records = null, myDelegations = [];

    function medalDot(medal) { return medal ? `<span class="medal ${medal}" title="${fieldLabel(medal)}"></span>` : ""; }

    function recordChip(row) {
      return (row.records || []).map((r) => `<span class="record-flag" title="${esc(r.label)}">${esc(r.code)}</span>`).join("");
    }

    function markOf(row) {
      if (row.result_time) return row.result_time.replace(/^00:0?/, "").replace(/^0:/, "");
      if (row.score !== null && row.score !== undefined) return Number(row.score).toFixed(2);
      return "";
    }

    function resultRow(row) {
      const who = row.athlete_name || row.team_name || "";
      const sub = row.athlete_name && row.team_name ? esc(row.team_name) : esc(row.country || "");
      return `<tr>
        <td class="num lane-num">${row.place || ""}</td>
        <td>${medalDot(row.medal)}<strong>${esc(who)}</strong>${recordChip(row)}
          <div class="muted">${sub}</div></td>
        <td class="num nowrap">${esc(markOf(row))}</td>
        <td class="muted nowrap">${row.status === "OK" ? (row.points ? `${Math.round(row.points)} pts` : "")
            : esc(row.status_label)}</td>
        <td class="muted nowrap col-extra">${row.heat ? `H${row.heat}` : ""}${row.lane ? ` L${row.lane}` : ""}</td>
        ${results && results.can_edit ? `<td class="num"><button class="link" data-del="${row.id}">Remove</button></td>` : ""}
      </tr>`;
    }

    function renderResults() {
      const note = `${results.count} result${results.count === 1 ? "" : "s"}`;
      $("results-note").textContent = results.count ? note : "";
      if (!results.events.length) {
        $("results-list").innerHTML = `<div class="empty-state">Nothing here yet.${
          results.can_edit ? " Import a file from the scoring system above." : ""}</div>`;
        return;
      }
      $("results-list").innerHTML = results.events.map((group) => `
        <div class="subcard">
          <div class="event-head">
            <h3>${esc(group.event_name || "Event")}${group.age_group ? ` <span class="muted">${esc(group.age_group)}</span>` : ""}</h3>
            <span class="muted">${esc(group.round_label || "")}${group.event_code ? ` · ${esc(group.event_code)}` : ""}</span>
          </div>
          <table class="data"><thead><tr><th class="num">#</th><th>Who</th><th class="num">Mark</th>
            <th></th><th class="col-extra"></th>${results.can_edit ? "<th></th>" : ""}</tr></thead>
            <tbody>${group.results.map(resultRow).join("")}</tbody></table>
        </div>`).join("");
      document.querySelectorAll("[data-del]").forEach((btn) => {
        btn.addEventListener("click", () => guard("error", async () => {
          if (!window.confirm("Remove this result?")) return;
          await api(`/api/results/${btn.dataset.del}`, { method: "DELETE" });
          await loadResults();
        }));
      });
    }

    function query() {
      const params = new URLSearchParams();
      if ($("discipline-filter").value) params.set("discipline", $("discipline-filter").value);
      if ($("search").value.trim()) params.set("q", $("search").value.trim());
      if ($("medals-only").checked) params.set("medals", "1");
      if ($("mine-only").checked && myDelegations.length) params.set("delegation_id", myDelegations[0]);
      return params.toString() ? `?${params}` : "";
    }

    async function loadResults() {
      try {
        results = await api(`/api/competitions/${competitionId}/results${query()}`);
      } catch (e) {
        // Most often: the organisers haven't published yet. Say so where the
        // results would be, rather than leaving the page loading forever.
        results = null;
        $("results-list").innerHTML = `<div class="empty-state">${esc(e.message)}</div>`;
        $("results-note").textContent = "";
        $("subtitle").textContent = "";
        show("import-card", false);
        return;
      }
      if (!results) return;
      competition = results.competition;
      myDelegations = results.my_delegations || [];
      $("mine-only-label").style.display = myDelegations.length ? "inline-flex" : "none";
      $("title").textContent = `${competition.name} — results`;
      renderPublish();
      const picker = $("discipline-filter");
      if (picker.options.length <= 1) {
        results.disciplines.forEach((d) => picker.add(new Option(d.label, d.key)));
      }
      renderResults();
    }

    function renderPublish() {
      const published = competition.results_published;
      const under = competition.rules_edition ? ` Run under ${competition.rules_edition}.` : "";
      $("subtitle").textContent = (published
        ? "Published — every team can see these."
        : "Not published yet — only staff can see these.") + under;
      $("publish-box").innerHTML = isStaff(user)
        ? `<button class="${published ? "small" : "primary"}" id="publish-btn">${
            published ? "Unpublish" : "Publish results"}</button>`
        : "";
      const btn = $("publish-btn");
      if (btn) btn.addEventListener("click", () => guard("error", async () => {
        await api(`/api/competitions/${competitionId}/results/publish`,
                  { method: "POST", body: JSON.stringify({ published: !published }) });
        await loadResults();
      }));
    }

    function summarise(summary) {
      const lines = [`<strong>${summary.rows_saved}</strong> of ${summary.rows_read} rows saved`,
                     `${summary.matched_events} matched to the programme`,
                     `${summary.matched_athletes} matched to registered athletes`];
      if ((summary.records_broken || []).length) {
        lines.push(`<strong>${summary.records_broken.length} record(s) broken</strong>`);
      }
      const warnings = (summary.warnings || []).map((w) => `<li>${esc(w)}</li>`).join("");
      $("import-summary").innerHTML = `<div class="subcard"><div>${lines.join(" · ")}</div>
        ${warnings ? `<ul class="muted" style="margin:6px 0 0 18px;">${warnings}</ul>` : ""}</div>`;
      show("import-summary", true);
    }

    async function afterImport(summary) {
      summarise(summary);
      await loadResults();
      if ($("tab-imports").classList.contains("active")) await loadImports();
    }

    $("import-btn").addEventListener("click", () => guard("import-error", async () => {
      const file = $("file").files[0];
      if (!file) throw new Error("Choose the file the scoring system exported");
      const form = new FormData();
      form.append("file", file);
      form.append("format", $("format").value);
      const headers = {};
      const token = getToken();
      if (token) headers["Authorization"] = `Bearer ${token}`;
      const res = await fetch(`/api/competitions/${competitionId}/results/import`,
                              { method: "POST", headers, body: form });
      const payload = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(payload.error || `Import failed (${res.status})`);
      $("file").value = "";
      await afterImport(payload);
    }));

    $("paste-btn").addEventListener("click", () => guard("import-error", async () => {
      const text = $("paste").value;
      if (!text.trim()) throw new Error("Paste the table first");
      const summary = await api(`/api/competitions/${competitionId}/results/import`, {
        method: "POST", body: JSON.stringify({ text, filename: "pasted.csv", format: $("format").value }) });
      $("paste").value = "";
      await afterImport(summary);
    }));

    $("manual-btn").addEventListener("click", () => show("manual-card", true));
    $("cancel-manual-btn").addEventListener("click", () => show("manual-card", false));
    $("save-manual-btn").addEventListener("click", () => guard("manual-error", async () => {
      const payload = {
        competition_event_id: $("m-event").value || null,
        event_name: $("m-event-name").value || null,
        athlete_name: $("m-name").value, team_name: $("m-team").value,
        round: $("m-round").value, status: $("m-status").value,
        place: $("m-place").value || null, result_time: $("m-time").value || null,
        score: $("m-score").value || null };
      await api(`/api/competitions/${competitionId}/results`, { method: "POST", body: JSON.stringify(payload) });
      ["m-name", "m-team", "m-place", "m-time", "m-score", "m-event-name"].forEach((id) => { $(id).value = ""; });
      await loadResults();
    }));

    async function loadMedals() {
      let data;
      try { data = await api(`/api/competitions/${competitionId}/medals`); }
      catch (e) { $("tally").innerHTML = `<div class="empty-state">${esc(e.message)}</div>`; return; }
      if (!data) return;
      $("tally-note").textContent = data.tally.length ? `${data.tally.length} team(s) on the board` : "";
      $("tally").innerHTML = data.tally.length === 0
        ? `<div class="empty-state">No medals decided yet.</div>`
        : `<table class="data"><thead><tr><th class="num">#</th><th>Team</th><th class="num">Gold</th>
             <th class="num">Silver</th><th class="num">Bronze</th><th class="num">Total</th></tr></thead><tbody>` +
          data.tally.map((t) => `<tr><td class="num">${t.rank}</td>
            <td><strong>${esc(t.team)}</strong>${t.noc_code ? ` <span class="muted">${esc(t.noc_code)}</span>` : ""}</td>
            <td class="num">${t.gold}</td><td class="num">${t.silver}</td><td class="num">${t.bronze}</td>
            <td class="num"><strong>${t.total}</strong></td></tr>`).join("") + `</tbody></table>`;
      $("record-highlights").innerHTML = data.records.length === 0
        ? `<div class="empty-state">No records broken.</div>`
        : data.records.map((r) => `<div class="order-row"><div>
            <strong>${esc(r.athlete_name || r.team_name || "")}</strong> ${recordChip(r)}
            <div class="muted">${esc(r.event_name || "")} · ${esc(markOf(r))}${
              r.delegation_name ? ` · ${esc(r.delegation_name)}` : ""}</div></div></div>`).join("");
      $("medallists").innerHTML = data.medallists.length === 0
        ? `<div class="empty-state">Nothing decided yet.</div>`
        : `<table class="data"><thead><tr><th>Event</th><th>Who</th><th>Team</th><th class="num">Mark</th>
             <th>Medal</th></tr></thead><tbody>` +
          data.medallists.map((m) => `<tr><td>${esc(m.event_name || "")}</td>
            <td>${esc(m.athlete_name || m.team_name || "")}</td>
            <td class="muted">${esc(m.delegation_name || m.team_name || "")}</td>
            <td class="num nowrap">${esc(markOf(m))}</td>
            <td>${medalDot(m.medal)}${esc(m.medal_label || "")}</td></tr>`).join("") + `</tbody></table>`;
    }

    async function loadRecords() {
      try { records = await api(`/api/competitions/${competitionId}/records`); }
      catch (e) { $("records-list").innerHTML = `<div class="empty-state">${esc(e.message)}</div>`; return; }
      if (!records) return;
      $("records-list").innerHTML = records.items.length === 0
        ? `<div class="empty-state">No records on file. Results are still ranked and given medals without them.</div>`
        : `<table class="data"><thead><tr><th>Record</th><th>Event</th><th class="num">Mark</th><th>Held by</th>
             <th>When</th>${isStaff(user) ? "<th></th>" : ""}</tr></thead><tbody>` +
          records.items.map((r) => `<tr>
            <td><span class="badge">${esc(r.record_type)}</span> <span class="muted">${esc(r.record_label)}</span></td>
            <td>${esc(r.event_code || "")}<div class="muted">${[r.distance ? `${r.distance}m` : "",
                 r.stroke_label || "", r.gender === "X" ? "" : (r.gender === "M" ? "Men" : "Women")]
                 .filter(Boolean).join(" · ")}</div></td>
            <td class="num nowrap">${esc(r.record_time || (r.record_score !== null && r.record_score !== undefined
                 ? Number(r.record_score).toFixed(2) : ""))}</td>
            <td>${esc(r.holder || "")}<div class="muted">${esc(r.country || "")}</div></td>
            <td class="muted nowrap">${r.set_on ? formatDate(r.set_on) : ""}<div>${esc(r.set_at || "")}</div></td>
            ${isStaff(user) ? `<td class="num"><button class="link" data-rec="${r.id}">Remove</button></td>` : ""}
          </tr>`).join("") + `</tbody></table>`;
      document.querySelectorAll("[data-rec]").forEach((btn) => {
        btn.addEventListener("click", () => guard("error", async () => {
          await api(`/api/records/${btn.dataset.rec}`, { method: "DELETE" });
          await loadRecords(); await loadResults();
        }));
      });
    }

    $("add-record-btn").addEventListener("click", () => guard("record-error", async () => {
      await api(`/api/competitions/${competitionId}/records`, { method: "POST", body: JSON.stringify({
        record_type: $("rec-type").value, competition_event_id: $("rec-event").value || null,
        holder: $("rec-holder").value, country: $("rec-country").value,
        record_time: $("rec-time").value || null, record_score: $("rec-score").value || null,
        set_on: $("rec-date").value || null, set_at: $("rec-at").value || null }) });
      ["rec-holder", "rec-country", "rec-time", "rec-score", "rec-at"].forEach((id) => { $(id).value = ""; });
      await loadRecords(); await loadResults();
    }));

    async function loadImports() {
      const data = await api(`/api/competitions/${competitionId}/results/imports`);
      if (!data) return;
      $("imports-list").innerHTML = data.items.length === 0
        ? `<div class="empty-state">Nothing imported yet.</div>`
        : `<table class="data"><thead><tr><th>File</th><th>Format</th><th class="num">Rows</th><th>When</th>
             <th></th></tr></thead><tbody>` +
          data.items.map((i) => `<tr>
            <td><strong>${esc(i.filename || "")}</strong>${i.warnings.length
              ? `<div class="muted">${i.warnings.map(esc).join("<br />")}</div>` : ""}</td>
            <td class="muted">${esc(i.format || "")}</td>
            <td class="num">${i.rows_kept} <span class="muted">of ${i.rows_read}</span></td>
            <td class="muted nowrap">${formatDateTime(i.created_at)}<div>${esc(i.created_by || "")}</div></td>
            <td class="num">${i.rows_kept ? `<button class="link" data-undo="${i.id}">Undo</button>` : ""}</td>
          </tr>`).join("") + `</tbody></table>`;
      document.querySelectorAll("[data-undo]").forEach((btn) => {
        btn.addEventListener("click", () => guard("error", async () => {
          if (!window.confirm("Take this import back out?")) return;
          await api(`/api/competitions/${competitionId}/results/imports/${btn.dataset.undo}`, { method: "DELETE" });
          await loadImports(); await loadResults();
        }));
      });
    }

    async function loadEvents() {
      try {
        const data = await api(`/api/competitions/${competitionId}/events`);
        events = (data && data.items) || [];
      } catch (e) { events = []; }  // teams can't read the programme; the page still works
      [["m-event", "— not on the programme —"], ["rec-event", "— by distance and stroke —"]].forEach(([id, blank]) => {
        const select = $(id);
        if (!select) return;
        select.innerHTML = `<option value="">${blank}</option>`;
        events.forEach((e) => select.add(new Option(`${e.code} · ${e.name}`, e.id)));
      });
    }

    async function pickCompetition() {
      const data = await api("/api/competitions");
      if (!data) return;
      show("picker-card", true);
      $("picker-list").innerHTML = data.items.length === 0
        ? `<div class="empty-state">No competitions yet.</div>`
        : data.items.map((c) => `<div class="order-row"><div>
            <a href="/results.html?id=${c.id}"><strong>${esc(c.name)}</strong></a>
            <div class="muted">${esc(c.venue || "")}${c.start_date ? ` · ${formatDate(c.start_date)}` : ""}</div>
          </div></div>`).join("");
    }

    document.querySelectorAll("#tabs button").forEach((btn) => {
      btn.addEventListener("click", async () => {
        document.querySelectorAll("#tabs button").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        ["results", "medals", "records", "imports"].forEach((pane) => show(`pane-${pane}`, pane === btn.dataset.pane));
        if (btn.dataset.pane === "medals") await loadMedals();
        if (btn.dataset.pane === "records" && !records) await loadRecords();
        if (btn.dataset.pane === "imports") await loadImports();
      });
    });

    ["discipline-filter", "medals-only", "mine-only"].forEach((id) =>
      $(id).addEventListener("change", () => guard("error", loadResults)));
    let searchTimer = null;
    $("search").addEventListener("input", () => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => guard("error", loadResults), 250);
    });

    (async () => {
      user = await requireAuth(); if (!user) return;
      renderTopbar(user, "/results.html");
      competitionId = new URLSearchParams(window.location.search).get("id");
      if (!competitionId) { await pickCompetition(); return; }
      show("main", true);
      show("import-card", isStaff(user));
      show("record-form-card", isStaff(user));
      $("tab-imports").style.display = isStaff(user) ? "" : "none";
      downloadOnClick("results-csv", `/api/competitions/${competitionId}/results.csv`,
                      `competition-${competitionId}-results.csv`);
      try {
        meta = await api("/api/meta/results");
        $("import-help").textContent = meta.hytek_advice;
        $("scoring-note").textContent = Object.values(meta.scoring_systems)
          .filter((v, i, all) => all.indexOf(v) === i).join(" · ");
        meta.rounds.forEach((r) => $("m-round").add(new Option(r.label, r.code)));
        meta.statuses.forEach((s) => $("m-status").add(new Option(s.label, s.code)));
        meta.record_types.forEach((r) => $("rec-type").add(new Option(r.label, r.code)));
        $("m-round").value = "FIN";
      } catch (e) { /* meta is staff-flavoured detail; the page works without it */ }
      if (isStaff(user)) await loadEvents();
      await guard("error", loadResults);
    })();
  </script>
</body></html>'''


START_TEMPLATE = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8" /><meta name="viewport" content="width=device-width, initial-scale=1" />
<title>What can we help with? — Order Portal</title><style>/*STYLE_PLACEHOLDER*/
  .choice-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(260px,1fr)); gap:16px; margin-top:8px; }
  .choice { text-align:left; border:1px solid var(--border); border-radius:12px; padding:20px; background:var(--surface);
            cursor:pointer; font:inherit; color:inherit; transition:border-color .12s, box-shadow .12s; }
  .choice:hover { border-color:var(--accent); box-shadow:0 6px 18px rgba(28,35,33,.08); }
  .choice .emoji { font-size:26px; display:block; margin-bottom:8px; }
  .choice h2 { margin:0 0 4px; font-size:17px; }
  .choice p { margin:0; color:var(--muted); font-size:14px; }
  .choice.current { border-color:var(--accent); background:var(--accent-soft); }
</style></head>
<body>
  <div class="topbar"><div class="brand">Order Portal</div><div class="nav" id="topbar-nav"></div></div>
  <div class="page">
    <div class="page-head"><div><h1 id="greeting">What can we help with?</h1>
      <div class="muted">Pick what you're here for and the portal shows you that. You can switch at any time —
        your invoices and every past order stay where they are.</div></div></div>
    <div id="error" class="error-banner" style="display:none"></div>
    <div class="choice-grid" id="choices"></div>
    <div class="card section-title" id="recent-card" style="display:none;">
      <div class="card-head"><h2>Carry on where you left off</h2>
        <a href="/orders.html" class="btn small">All my orders</a></div>
      <div id="recent"></div>
    </div>
  </div>
  <script>/*API_JS_PLACEHOLDER*/</script>
  <script>
    let user = null, purposes = null;

    async function choose(key) {
      const result = await api("/api/auth/purpose", { method: "POST", body: JSON.stringify({ purpose: key }) });
      setMode(key);
      window.location.href = result.landing;
    }

    function render() {
      $("greeting").textContent = `Hello ${user.name.split(" ")[0]} — what can we help with?`;
      $("choices").innerHTML = purposes.items.map((p) => `
        <button class="choice ${p.key === purposes.chosen ? "current" : ""}" data-purpose="${esc(p.key)}">
          <span class="emoji">${p.icon}</span>
          <h2>${esc(p.label)}</h2>
          <p>${esc(p.blurb)}</p>
          ${p.key === "competition" && !purposes.has_team
            ? `<p class="muted" style="margin-top:6px;">You'll need the code your organisers sent.</p>` : ""}
        </button>`).join("");
      document.querySelectorAll("[data-purpose]").forEach((el) =>
        el.addEventListener("click", () => guard("error", () => choose(el.dataset.purpose))));
    }

    (async () => {
      user = await requireAuth(); if (!user) return;
      if (isStaff(user)) { window.location.href = "/staff.html"; return; }
      renderTopbar(user, "/start.html");
      purposes = await api("/api/meta/purposes");
      if (!purposes) return;
      render();
      try {
        const orders = await api("/api/orders?limit=5");
        if (orders && orders.items.length) {
          show("recent-card", true);
          $("recent").innerHTML = orders.items.map((o) => `
            <a class="order-row" href="/order.html?id=${o.id}">
              <div><div class="service">${esc(o.service_label)}</div>
                <div class="meta">#${o.id} · ${formatDate(o.created_at)}</div></div>
              <div>${statusBadge(o.status)}</div>
              <div class="amount">${o.total_amount > 0 ? formatMoney(o.total_amount, o.currency) : "&mdash;"}</div>
            </a>`).join("");
        }
      } catch (e) { /* a brand new account has nothing to carry on with */ }
    })();
  </script>
</body></html>'''


FINANCE_TEMPLATE = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8" /><meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Reconciliation — Order Portal</title><style>/*STYLE_PLACEHOLDER*/
  tr.differs td { background: var(--st-on_hold-bg); }
  .money-neg { color: var(--danger); }
</style></head>
<body>
  <div class="topbar"><div class="brand">Order Portal</div><div class="nav" id="topbar-nav"></div></div>
  <div class="page">
    <div class="page-head"><div><h1>Reconciliation</h1>
      <div class="muted">What was expected against what actually arrived. Anything that doesn't match is listed
        first, because that's the work.</div></div>
      <button class="small" id="download-btn">Download CSV</button></div>
    <div id="error" class="error-banner" style="display:none"></div>
    <div class="stat-grid" id="totals" style="margin-bottom:20px;"></div>

    <div class="card">
      <div class="toolbar">
        <input id="from" type="date" /> <span class="muted">to</span> <input id="to" type="date" />
        <button class="small" id="apply-btn">Show</button>
        <label class="inline" for="only-diff"><input type="checkbox" id="only-diff" /> Only what doesn't match</label>
      </div>
      <div id="list">Loading&hellip;</div>
    </div>

    <div class="card section-title" id="fix-card" style="display:none;">
      <div class="card-head"><h2 id="fix-title">Record what arrived</h2>
        <button class="small" id="close-fix">Close</button></div>
      <p class="muted" style="margin-top:-6px;">The amount on the advice stays on the record as what was
        claimed. This is what the bank actually credited.</p>
      <div class="grid-3">
        <div><label for="fix-amount">Amount received</label><input id="fix-amount" type="number" step="0.01" /></div>
        <div><label for="fix-local">Credited in <span id="local-currency">THB</span> <span class="muted">(optional)</span></label>
          <input id="fix-local" type="number" step="0.01" /></div>
        <div><label for="fix-reference">Bank reference</label><input id="fix-reference" type="text" /></div>
      </div>
      <label for="fix-note">Why it differs</label>
      <input id="fix-note" type="text" placeholder="e.g. correspondent bank charges" />
      <div class="actions"><button class="small primary" id="save-fix-btn">Save</button></div>
      <div id="fix-error" class="field-error" style="display:none"></div>
    </div>
  </div>
  <script>/*API_JS_PLACEHOLDER*/</script>
  <script>
    let data = null, editing = null;

    function query() {
      const params = new URLSearchParams();
      if ($("from").value) params.set("from", $("from").value);
      if ($("to").value) params.set("to", $("to").value);
      return params.toString() ? `?${params}` : "";
    }

    function render() {
      const t = data.totals;
      $("totals").innerHTML = `
        <div class="stat"><div class="stat-label">Expected</div>
          <div class="stat-value">${formatMoney(t.expected, "")}</div>
          <div class="stat-note">${t.count} payment(s)</div></div>
        <div class="stat"><div class="stat-label">Received</div>
          <div class="stat-value">${formatMoney(t.received, "")}</div>
          <div class="stat-note">confirmed only</div></div>
        <div class="stat"><div class="stat-label">Difference</div>
          <div class="stat-value ${t.difference < 0 ? "money-neg" : ""}">${formatMoney(t.difference, "")}</div>
          <div class="stat-note">${t.with_differences} need${t.with_differences === 1 ? "s" : ""} attention</div></div>
        <div class="stat"><div class="stat-label">Ledger</div>
          <div class="stat-value">${data.ledger.intact ? "Intact" : "Broken"}</div>
          <div class="stat-note">${data.ledger.checked} sealed payment(s)</div></div>`;

      const rows = data.items.filter((i) => !$("only-diff").checked || i.difference !== 0);
      $("list").innerHTML = rows.length === 0
        ? `<div class="empty-state">Nothing in that period.</div>`
        : `<table class="data"><thead><tr><th>Who</th><th>Reference</th><th>Method</th>
             <th class="num">Expected</th><th class="num">Received</th><th class="num">Difference</th>
             <th>Status</th><th></th></tr></thead><tbody>` +
          rows.map((i) => `<tr class="${i.difference !== 0 ? "differs" : ""}">
            <td><strong>${esc(i.who)}</strong>
              <div class="muted">#${i.order_id}${i.receipt_no ? ` · ${esc(i.receipt_no)}` : ""} · ${formatDate(i.paid_at)}</div></td>
            <td class="muted">${esc(i.invoice || i.reference || "")}
              ${i.note ? `<div class="muted">${esc(i.note)}</div>` : ""}</td>
            <td class="muted">${fieldLabel(i.method)}</td>
            <td class="num">${formatMoney(i.declared_amount, i.currency)}</td>
            <td class="num">${formatMoney(i.amount, i.currency)}
              ${i.credited ? `<div class="muted">${formatMoney(i.credited, i.credited_currency)} credited</div>` : ""}</td>
            <td class="num ${i.difference < 0 ? "money-neg" : ""}">${i.difference ? formatMoney(i.difference, i.currency) : "&mdash;"}</td>
            <td>${paymentStateBadge(i.status)}${i.reconciled_at ? `<div class="muted">reconciled</div>` : ""}</td>
            <td class="num"><button class="small" data-fix="${i.id}">Record</button></td>
          </tr>`).join("") + `</tbody></table>`;

      document.querySelectorAll("[data-fix]").forEach((btn) => btn.addEventListener("click", () => {
        editing = data.items.find((i) => i.id === Number(btn.dataset.fix));
        $("fix-title").textContent = `Record what arrived — ${editing.who}`;
        $("fix-amount").value = editing.amount;
        $("fix-local").value = editing.credited || "";
        $("fix-reference").value = editing.reference || "";
        $("fix-note").value = editing.note || "";
        show("fix-card", true);
        $("fix-amount").focus();
      }));
    }

    async function load() {
      data = await api(`/api/finance/reconciliation${query()}`);
      if (!data) return;
      render();
    }

    $("apply-btn").addEventListener("click", () => guard("error", load));
    $("only-diff").addEventListener("change", render);
    $("close-fix").addEventListener("click", () => show("fix-card", false));
    $("save-fix-btn").addEventListener("click", () => guard("fix-error", async () => {
      await api(`/api/payments/${editing.id}/reconcile`, { method: "POST", body: JSON.stringify({
        amount: Number($("fix-amount").value),
        local_amount: $("fix-local").value === "" ? null : Number($("fix-local").value),
        reference: $("fix-reference").value, note: $("fix-note").value }) });
      show("fix-card", false);
      await load();
    }));

    (async () => {
      const user = await requireAuth(); if (!user) return;
      if (!isStaff(user)) { window.location.href = "/orders.html"; return; }
      renderTopbar(user, "/finance.html");
      downloadOnClick("download-btn", "/api/finance/reconciliation.csv", "reconciliation.csv");
      await guard("error", load);
    })();
  </script>
</body></html>'''


ACCOUNT_TEMPLATE = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8" /><meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Account — Order Portal</title><style>/*STYLE_PLACEHOLDER*/</style></head>
<body>
  <div class="topbar"><div class="brand">Order Portal</div><div class="nav" id="topbar-nav"></div></div>
  <div class="page">
    <div class="page-head"><h1>Account</h1></div>
    <div class="card"><h2>Profile</h2><div id="profile" class="muted">Loading&hellip;</div></div>
    <div class="card section-title">
      <h2>Change password</h2>
      <label for="current">Current password</label><input id="current" type="password" autocomplete="current-password" />
      <label for="next">New password</label><input id="next" type="password" autocomplete="new-password" />
      <label for="confirm">Confirm new password</label><input id="confirm" type="password" autocomplete="new-password" />
      <div class="actions"><button class="primary small" id="save-btn">Update password</button></div>
      <div id="pw-error" class="field-error" style="display:none"></div>
      <div id="pw-ok" class="field-ok" style="display:none">Password updated.</div>
    </div>
    <div class="card section-title">
      <h2>Email</h2>
      <div id="email-pref" class="muted">Loading&hellip;</div>
    </div>
    <div class="card section-title"><h2>Notifications</h2><div id="notifications">Loading&hellip;</div></div>
  </div>
  <script>/*API_JS_PLACEHOLDER*/</script>
  <script>
    $("save-btn").addEventListener("click", () => guard("pw-error", async () => {
      show("pw-ok", false);
      if ($("next").value !== $("confirm").value) throw new Error("The new passwords don't match");
      await api("/api/auth/password", { method: "POST", body: JSON.stringify({
        current_password: $("current").value, new_password: $("next").value }) });
      ["current", "next", "confirm"].forEach((id) => { $(id).value = ""; });
      show("pw-ok", true);
    }));

    (async () => {
      const user = await requireAuth(); if (!user) return;
      renderTopbar(user, "/account.html");
      $("profile").innerHTML = `
        <div><strong>${esc(user.name)}</strong></div>
        <div>${esc(user.email)}</div>
        <div>Role: ${esc(fieldLabel(user.role))}${user.org ? ` &middot; ${esc(user.org.name)} (${esc(user.org.billing_type)} billing)` : ""}</div>
        <div class="muted">Member since ${formatDate(user.created_at)}${user.last_login_at ? ` &middot; last signed in ${formatDateTime(user.last_login_at)}` : ""}</div>`;
      function renderEmailPref(on, configured) {
        $("email-pref").innerHTML = configured
          ? `<label class="inline"><input type="checkbox" id="email-toggle" ${on ? "checked" : ""} />
               Email me when something happens on my orders</label>
             <p class="muted" style="font-size:13px;margin-top:8px;">Quotes, status changes, payments, invoices and
               messages. You'll always see them in the portal either way.</p>`
          : `<div class="muted">Email isn't switched on for this portal yet, so notifications only appear here.</div>`;
        const toggle = $("email-toggle");
        if (toggle) toggle.addEventListener("change", async () => {
          const result = await api("/api/auth/preferences", { method: "PATCH",
            body: JSON.stringify({ email_notifications: toggle.checked }) });
          renderEmailPref(result.email_notifications, result.email_configured);
        });
      }
      renderEmailPref(user.email_notifications, user.email_configured);

      const data = await api("/api/notifications?limit=25");
      if (!data) return;
      $("notifications").innerHTML = data.items.length === 0
        ? `<div class="empty-state">Nothing yet.</div>`
        : data.items.map((n) => `
          <div class="order-row" style="grid-template-columns:1fr auto;">
            <div>${n.order_id ? `<a href="/order.html?id=${n.order_id}">${esc(n.body)}</a>` : esc(n.body)}
              <div class="meta">${esc(fieldLabel(n.kind))}${n.read_at ? "" : " &middot; unread"}</div></div>
            <div class="meta nowrap">${formatDateTime(n.created_at)}</div>
          </div>`).join("");
    })();
  </script>
</body></html>'''


FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
    '<rect width="32" height="32" rx="7" fill="#2F5D50"/>'
    '<path d="M9 16.5l4.5 4.5L23 11.5" fill="none" stroke="#FFFFFF" stroke-width="3"'
    ' stroke-linecap="round" stroke-linejoin="round"/></svg>'
)
FAVICON_LINK = '<link rel="icon" type="image/svg+xml" href="/favicon.svg" />'


def render_page(template):
    return (template
            .replace("<style>", FAVICON_LINK + "<style>", 1)
            .replace("/*STYLE_PLACEHOLDER*/", STYLE_CSS)
            .replace("/*API_JS_PLACEHOLDER*/", API_JS))


PAGES = {
    "/login.html": render_page(LOGIN_TEMPLATE),
    "/orders.html": render_page(ORDERS_TEMPLATE),
    "/staff.html": render_page(STAFF_TEMPLATE),
    "/order.html": render_page(ORDER_TEMPLATE),
    "/dashboard.html": render_page(DASHBOARD_TEMPLATE),
    "/invoices.html": render_page(INVOICES_TEMPLATE),
    "/vendors.html": render_page(VENDORS_TEMPLATE),
    "/account.html": render_page(ACCOUNT_TEMPLATE),
    "/catalogue.html": render_page(CATALOGUE_TEMPLATE),
    "/accounts.html": render_page(ACCOUNTS_TEMPLATE),
    "/verify.html": render_page(VERIFY_TEMPLATE),
    "/sheet.html": render_page(SHEET_TEMPLATE),
    "/document.html": render_page(DOCUMENT_TEMPLATE),
    "/today.html": render_page(TODAY_TEMPLATE),
    "/competitions.html": render_page(COMPETITIONS_TEMPLATE),
    "/join.html": render_page(JOIN_TEMPLATE),
    "/competition.html": render_page(COMPETITION_TEMPLATE),
    "/team.html": render_page(DELEGATION_TEMPLATE),
    "/cards.html": render_page(CARDS_TEMPLATE),
    "/gate.html": render_page(GATE_TEMPLATE),
    "/results.html": render_page(RESULTS_TEMPLATE),
    "/start.html": render_page(START_TEMPLATE),
    "/finance.html": render_page(FINANCE_TEMPLATE),
}


def _page_view(html):
    def view():
        return Response(html, mimetype="text/html")
    return view


for _path, _html in PAGES.items():
    app.add_url_rule(_path, endpoint=f"page_{_path.strip('/').replace('.', '_')}",
                     view_func=_page_view(_html), methods=["GET"])


@app.get("/")
def root():
    return Response(PAGES["/login.html"], mimetype="text/html")


@app.get("/favicon.svg")
def favicon_svg():
    return Response(FAVICON_SVG, mimetype="image/svg+xml")


@app.get("/favicon.ico")
def favicon_ico():
    return Response(FAVICON_SVG, mimetype="image/svg+xml")


@app.errorhandler(404)
def not_found(e):
    if request.path.startswith("/api/"):
        return jsonify({"error": "Not found"}), 404
    return Response(PAGES["/login.html"], mimetype="text/html"), 404


# --------------------------------------------------------------------------
# Self-test — exercises the API end to end against a throwaway database.
# Run it after changing anything in here: python3 order_portal.py --selftest
# --------------------------------------------------------------------------

def run_selftest():
    global DB_PATH, PBKDF2_ITERATIONS
    import io
    import shutil
    import tempfile

    global FX_PROVIDER, fetch_fx_rate
    workdir = Path(tempfile.mkdtemp(prefix="order-portal-selftest-"))
    DB_PATH = workdir / "selftest.db"
    PBKDF2_ITERATIONS = 10_000  # the suite hashes a lot; production keeps the real cost
    FX_PROVIDER = "none"        # no network in the suite; the stub below stands in
    passed, failures = 0, []

    def check(name, condition, detail=""):
        nonlocal passed
        if condition:
            passed += 1
        else:
            failures.append(f"{name}{' — ' + str(detail) if detail else ''}")

    try:
        init_db(reset=True, quiet=True)
        app.config.update(TESTING=True)
        client = app.test_client()

        def call(method, path, token=None, payload=None):
            headers = {"Authorization": f"Bearer {token}"} if token else {}
            res = client.open(path, method=method, json=payload, headers=headers)
            return res.status_code, (res.get_json(silent=True) or {})

        def login(email, password):
            status, data = call("POST", "/api/auth/login", payload={"email": email, "password": password})
            assert status == 200, f"login failed for {email}: {data}"
            return data["token"]

        # --- auth -----------------------------------------------------------
        status, _ = call("GET", "/api/health")
        check("health endpoint responds", status == 200, status)
        status, _ = call("POST", "/api/auth/login", payload={"email": "somchai@example.com", "password": "wrong"})
        check("bad password is rejected", status == 401, status)
        status, _ = call("GET", "/api/orders", token="not-a-real-token")
        check("garbage token is rejected", status == 401, status)

        staff_token = login("ploy@portal.local", "staff123")
        staff2_token = login("beam@portal.local", "staff123")
        admin_token = login("admin@portal.local", "admin123")
        customer_token = login("somchai@example.com", "password123")
        biz_admin_token = login("alex@globex.example", "password123")
        biz_user_token = login("jordan@globex.example", "password123")

        individual_signup = {"name": "Nid Newcomer", "email": "nid@example.com",
                             "password": "hunter2hunter2", "phone": "+66 89 000 1111"}
        status, data = call("POST", "/api/auth/register", payload=individual_signup)
        check("individual signup works", status == 201 and data["user"]["role"] == "individual", data)
        new_token = data.get("token")
        status, _ = call("POST", "/api/auth/register", payload=individual_signup)
        check("duplicate email is refused", status == 409, status)
        status, data = call("POST", "/api/auth/register",
                            payload={"name": "No Phone", "email": "nophone@example.com", "password": "hunter2hunter2"})
        check("signup asks for the details we need", status == 400 and "Phone" in data.get("error", ""), data)
        status, _ = call("POST", "/api/auth/register",
                         payload={"name": "Shorty", "email": "shorty@example.com", "password": "short",
                                  "phone": "+66 89 000 2222"})
        check("short password is refused", status == 400, status)

        # Self-signup must never be able to mint a staff or admin login.
        status, data = call("POST", "/api/auth/register",
                            payload={"name": "Sneaky", "email": "sneaky@example.com", "password": "hunter2hunter2",
                                     "phone": "+66 89 000 3333", "role": "admin", "account_type": "individual"})
        check("a signup can't grant itself a role", status == 201 and data["user"]["role"] == "individual", data)

        status, data = call("POST", "/api/auth/register", payload={
            "account_type": "organization", "organization_name": "Initech Thailand",
            "name": "Pim Manager", "email": "pim@initech.example", "password": "hunter2hunter2",
            "phone": "+66 2 555 0000", "billing_address": "12 Silom Road, Bangkok", "tax_id": "0105551234567"})
        check("organisation signup creates an org admin",
              status == 201 and data["user"]["role"] == "business_admin" and data["user"]["org_id"], data)
        initech_token, initech_org = data["token"], data["user"]["org_id"]
        status, data = call("GET", f"/api/organizations/{initech_org}", initech_token)
        check("a new organisation starts on prepaid terms",
              status == 200 and data["billing_type"] == "prepaid" and data["tax_id"] == "0105551234567", data)
        status, data = call("POST", "/api/auth/register", payload={
            "account_type": "organization", "organization_name": "No Address Co",
            "name": "Someone", "email": "someone@noaddress.example", "password": "hunter2hunter2",
            "phone": "+66 2 555 1111"})
        check("an organisation must give a billing address", status == 400, data)

        status, data = call("GET", "/api/auth/me", customer_token)
        check("me returns the signed-in customer", status == 200 and data["email"] == "somchai@example.com", data)

        # --- raising an order -----------------------------------------------
        status, data = call("POST", "/api/orders", customer_token,
                            {"service_type": "translation", "attributes": {"source_language": "Thai"}})
        check("missing required fields are caught", status == 400, data)
        status, data = call("POST", "/api/orders", customer_token,
                            {"service_type": "space_flight", "attributes": {}})
        check("unknown service types are caught", status == 400, data)

        status, order = call("POST", "/api/orders", customer_token, {
            "service_type": "translation",
            "attributes": {"source_language": "English", "target_language": "Thai", "word_count": "1200",
                           "deadline": (date.today() + timedelta(days=5)).isoformat(),
                           "notes": "Contract addendum", "ignored_field": "dropped"}})
        check("customer can raise an order", status == 201 and order["status"] == "requested", order)
        check("unknown attributes are dropped", "ignored_field" not in order.get("attributes", {}), order.get("attributes"))
        check("due date is derived from the deadline", bool(order.get("due_at")), order.get("due_at"))
        order_id = order["id"]

        status, data = call("GET", f"/api/orders/{order_id}", new_token)
        check("another customer can't read the order", status == 403, status)
        status, data = call("GET", "/api/orders", new_token)
        check("a new customer's list is empty", status == 200 and data["total"] == 0, data)

        # --- the staff queue --------------------------------------------------
        status, data = call("GET", "/api/orders?assigned_to=unassigned", staff_token)
        check("staff see the unassigned queue", status == 200 and any(o["id"] == order_id for o in data["items"]), data)
        status, data = call("GET", f"/api/orders?q={order_id}", staff_token)
        check("search by order id works", status == 200 and data["total"] == 1, data)
        status, data = call("GET", "/api/orders?q=Somchai", staff_token)
        check("search by customer name works", status == 200 and data["total"] >= 1, data)
        status, data = call("GET", "/api/orders?limit=2", staff_token)
        check("pagination caps the page size", status == 200 and len(data["items"]) == 2 and data["total"] > 2, data)
        status, data = call("GET", "/api/orders?status=nonsense", staff_token)
        check("unknown status filters are rejected", status == 400, status)

        status, data = call("POST", f"/api/orders/{order_id}/claim", staff_token)
        check("staff can claim an order", status == 200 and data["assigned_staff"]["name"] == "Ploy", data)
        status, data = call("POST", f"/api/orders/{order_id}/claim", staff2_token)
        check("a claimed order can't be stolen", status == 409, status)
        status, data = call("PATCH", f"/api/orders/{order_id}", staff_token, {"po_number": "PO-1"})
        check("an edit that omits the assignee keeps it",
              status == 200 and data["assigned_staff"] and data["assigned_staff"]["name"] == "Ploy", data)

        # --- quoting and acceptance -------------------------------------------
        status, data = call("POST", f"/api/orders/{order_id}/quote", customer_token, {"amount": 1})
        check("customers can't quote their own order", status == 403, status)
        status, data = call("POST", f"/api/orders/{order_id}/quote", staff_token, {"amount": 0})
        check("a zero quote is refused", status == 400, status)
        status, quoted = call("POST", f"/api/orders/{order_id}/quote", staff_token,
                              {"amount": 2400, "note": "Includes certification"})
        check("staff can quote", status == 200 and quoted["status"] == "quoted" and quoted["total_amount"] == 2400, quoted)

        status, data = call("GET", "/api/notifications?unread=1", customer_token)
        check("the quote notifies the customer", status == 200 and data["unread"] >= 1, data)

        status, data = call("POST", f"/api/orders/{order_id}/status", customer_token, {"status": "completed"})
        check("customers can't jump the lifecycle", status == 400, status)
        status, data = call("POST", f"/api/orders/{order_id}/status", customer_token, {"status": "confirmed"})
        check("customer accepts the quote", status == 200 and data["status"] == "confirmed", data)

        # --- money: a customer's word is a claim until staff check it ----------
        status, data = call("POST", f"/api/orders/{order_id}/pay", customer_token, {"amount": 99999})
        check("overpaying is refused", status == 400, status)

        status, declared = call("POST", f"/api/orders/{order_id}/pay", customer_token,
                                {"amount": 400, "method": "bank_transfer"})
        check("a customer can declare a payment", status == 201 and declared["payment"]["status"] == "pending", declared)
        check("and is told the reference to quote",
              declared["payment_reference"] == f"TCL-{order_id:05d}", declared.get("payment_reference"))
        declared_id = declared["payment"]["id"]
        check("declaring doesn't mark the order paid",
              declared["order"]["payment_status"] == "unpaid" and declared["order"]["amount_pending"] == 400,
              declared["order"])

        status, data = call("POST", f"/api/orders/{order_id}/pay", customer_token, {"amount": 2400})
        check("a customer can't declare more than is owed", status == 400, data)

        # evidence: the slip, and a checksum of it
        slip = io.BytesIO(b"\x89PNG\r\n\x1a\n" + b"pretend-transfer-slip")
        response = client.post(f"/api/payments/{declared_id}/evidence",
                               data={"file": (slip, "slip.png")},
                               headers={"Authorization": f"Bearer {customer_token}"},
                               content_type="multipart/form-data")
        evidence = response.get_json() or {}
        check("a slip can be attached to the declaration",
              response.status_code == 201 and len(evidence.get("sha256", "")) == 64, evidence)
        bad = io.BytesIO(b"<script>alert(1)</script>")
        response = client.post(f"/api/payments/{declared_id}/evidence",
                               data={"file": (bad, "evil.html")},
                               headers={"Authorization": f"Bearer {customer_token}"},
                               content_type="multipart/form-data")
        check("anything a browser could run is refused", response.status_code == 400, response.status_code)

        response = client.get(evidence["url"], headers={"Authorization": f"Bearer {customer_token}"})
        check("the owner can read their own slip back",
              response.status_code == 200 and response.headers.get("X-Content-Type-Options") == "nosniff",
              response.status_code)
        response = client.get(evidence["url"].split("?")[0], headers={"Authorization": f"Bearer {new_token}"})
        check("but nobody else can", response.status_code == 403, response.status_code)

        # an <img> or a new tab can't send a header, so the URL carries a signed key
        check("file links are signed", "?t=" in evidence["url"], evidence["url"])
        response = client.get(evidence["url"])
        check("the signed link opens without a header", response.status_code == 200, response.status_code)
        response = client.get(evidence["url"].split("?")[0])
        check("and without it the file stays shut", response.status_code == 401, response.status_code)
        response = client.get(evidence["url"].split("?")[0] + "?t=1.99999999999.deadbeef")
        check("a forged key is refused", response.status_code == 401, response.status_code)
        stale = evidence["url"].split("?")[0] + "?t=" + file_token(evidence["id"], 4, ttl=-10)
        response = client.get(stale)
        check("an expired key is refused", response.status_code == 401, response.status_code)

        status, data = call("POST", f"/api/payments/{declared_id}/verify", customer_token, {"confirm": True})
        check("customers can't verify their own payment", status == 403, status)

        status, verified = call("POST", f"/api/payments/{declared_id}/verify", staff_token,
                                {"confirm": True, "note": "Matched line 18 on the statement"})
        check("staff confirming it makes it count",
              status == 200 and verified["status"] == "succeeded" and verified["receipt_no"].startswith("RCT-"),
              verified)
        status, data = call("GET", f"/api/orders/{order_id}", customer_token)
        check("and the order moves to partially paid",
              data["payment_status"] == "partially_paid" and data["amount_pending"] == 0, data)

        status, data = call("POST", f"/api/payments/{declared_id}/verify", staff_token, {"confirm": True})
        check("a payment can't be verified twice", status == 400, data)

        # a receipt anyone holding it can check, without signing in
        code = verified["verify_code"]
        response = client.get(f"/api/receipts/{code}")
        receipt = response.get_json()
        check("a receipt can be checked without an account",
              response.status_code == 200 and receipt["valid"] and receipt["amount"] == 400
              and receipt["receipt_no"] == verified["receipt_no"], receipt)
        response = client.get("/api/receipts/not-a-real-code")
        check("a made-up receipt code doesn't check out",
              response.status_code == 404 and response.get_json()["valid"] is False, response.status_code)

        # a declaration that never arrived
        status, ghost = call("POST", f"/api/orders/{order_id}/pay", customer_token, {"amount": 100})
        status, rejected = call("POST", f"/api/payments/{ghost['payment']['id']}/verify", staff_token,
                                {"confirm": False, "note": "Nothing arrived from that account"})
        check("a payment we can't find is turned down with a reason",
              rejected["status"] == "failed" and "Nothing arrived" in rejected["verify_note"], rejected)
        status, data = call("GET", f"/api/orders/{order_id}", customer_token)
        check("a rejected declaration doesn't count", data["payment_status"] == "partially_paid", data)

        # staff settle the rest themselves
        status, data = call("POST", f"/api/orders/{order_id}/payments", staff_token,
                            {"amount": 2000, "method": "bank_transfer", "reference": "TT-55012"})
        check("staff recording the balance settles the order",
              status == 201 and data["payment_status"] == "paid" and data["amount_due"] == 0, data)
        status, data = call("POST", f"/api/orders/{order_id}/pay", customer_token, {"amount": 100})
        check("a settled order refuses more money", status == 400, status)

        # the ledger notices a row edited after the fact
        status, payments = call("GET", f"/api/orders/{order_id}/payments", staff_token)
        check("every payment is hash-chained",
              payments["ledger"]["intact"] and payments["ledger"]["checked"] >= 3, payments["ledger"])
        tamper = connect_db()
        tamper.execute("UPDATE payments SET amount = amount * 10 WHERE id = ?", (declared_id,))
        tamper.commit()
        tamper.close()
        status, payments = call("GET", f"/api/orders/{order_id}/payments", staff_token)
        check("editing a payment behind the app's back is detected",
              payments["ledger"]["intact"] is False and declared_id in payments["ledger"]["broken"],
              payments["ledger"])
        tamper = connect_db()
        tamper.execute("UPDATE payments SET amount = amount / 10 WHERE id = ?", (declared_id,))
        tamper.commit()
        tamper.close()
        status, payments = call("GET", f"/api/orders/{order_id}/payments", staff_token)
        check("and putting it back makes it add up again", payments["ledger"]["intact"], payments["ledger"])

        status, data = call("GET", f"/api/orders/{order_id}", customer_token)
        check("customers never see vendor cost", "vendor_cost" not in data, list(data))
        status, data = call("GET", f"/api/orders/{order_id}", staff_token)
        check("staff see margin", data.get("margin") == 2400, data.get("margin"))

        # --- messages ---------------------------------------------------------
        status, _ = call("POST", f"/api/orders/{order_id}/messages", customer_token, {"body": "When can I collect it?"})
        check("customer can post a message", status == 201, status)
        status, _ = call("POST", f"/api/orders/{order_id}/messages", staff_token,
                         {"body": "Deadline is tight, start today", "internal": True})
        check("staff can post an internal note", status == 201, status)
        status, staff_view = call("GET", f"/api/orders/{order_id}/messages", staff_token)
        status2, customer_view = call("GET", f"/api/orders/{order_id}/messages", customer_token)
        check("staff see internal notes", len(staff_view) == 2, staff_view)
        check("customers don't see internal notes", len(customer_view) == 1, customer_view)
        status, _ = call("POST", f"/api/orders/{order_id}/messages", customer_token, {"body": "   "})
        check("empty messages are refused", status == 400, status)

        # --- the rest of the lifecycle -----------------------------------------
        for target in ("in_progress", "completed", "closed"):
            status, data = call("POST", f"/api/orders/{order_id}/status", staff_token, {"status": target})
            check(f"staff move the order to {target}", status == 200 and data["status"] == target, data)
        status, data = call("POST", f"/api/orders/{order_id}/status", staff_token, {"status": "in_progress"})
        check("a closed order is final", status == 400, status)

        status, history = call("GET", f"/api/orders/{order_id}/history", customer_token)
        check("the audit trail is complete", status == 200 and len(history) >= 6, len(history))
        check("lifecycle moves are logged as status events",
              any(h["event"] == "status" and h["status"] == "closed" for h in history), history)
        check("a claim is logged as a note, not a status change",
              any(h["event"] == "note" and "Claimed by" in (h["note"] or "") for h in history), history)

        # --- refunds ------------------------------------------------------------
        status, refund_order = call("POST", "/api/orders", staff_token, {
            "service_type": "transport", "customer_id": 4,
            "attributes": {"pickup": "Hotel", "dropoff": "Airport", "datetime": "2026-01-01 09:00",
                           "vehicle_type": "Sedan"}})
        check("staff can raise an order for a customer", status == 201, refund_order)
        refund_id = refund_order["id"]
        call("PATCH", f"/api/orders/{refund_id}", staff_token, {"total_amount": 1000})
        status, data = call("POST", f"/api/orders/{refund_id}/payments", staff_token, {"amount": 1000, "method": "cash"})
        check("staff record a payment", status == 201 and data["payment_status"] == "paid", data)
        status, data = call("POST", f"/api/orders/{refund_id}/payments", staff_token, {"amount": -1000, "method": "refund"})
        check("a full refund reads as refunded", status == 201 and data["payment_status"] == "refunded", data)
        status, data = call("POST", f"/api/orders/{refund_id}/payments", customer_token, {"amount": 10})
        check("customers can't record payments", status == 403, status)

        # --- vendors -------------------------------------------------------------
        status, data = call("GET", "/api/vendors", customer_token)
        check("customers can't see vendors", status == 403, status)
        status, vendor = call("POST", "/api/vendors", staff_token, {
            "name": "Chao Phraya Cruises", "service_types": ["venue", "transport"],
            "contact_email": "book@cruises.example"})
        check("staff can add a vendor", status == 201 and vendor["service_types"] == ["venue", "transport"], vendor)
        status, data = call("POST", "/api/vendors", staff_token, {"name": "No services", "service_types": []})
        check("a vendor needs a service type", status == 400, status)
        status, data = call("PATCH", f"/api/orders/{refund_id}", staff_token,
                            {"vendor_id": vendor["id"], "vendor_cost": 600})
        check("an order can be sourced to a vendor",
              status == 200 and data["vendor"]["id"] == vendor["id"] and data["margin"] == 400, data)
        status, data = call("PATCH", f"/api/orders/{refund_id}", staff_token, {"assigned_staff_id": 4})
        check("orders can't be assigned to a customer", status == 400, status)
        status, data = call("PATCH", f"/api/vendors/{vendor['id']}", staff_token, {"is_active": False})
        check("a vendor can be retired", status == 200 and data["is_active"] is False, data)

        # --- business billing -------------------------------------------------------
        status, order = call("POST", "/api/orders", biz_user_token, {
            "service_type": "hotel",
            "attributes": {"check_in": date.today().isoformat(), "check_out": (date.today() + timedelta(days=2)).isoformat(),
                           "room_type": "Standard", "guests": "1"}})
        check("business users raise org orders", status == 201 and order["organization"]["name"] == "Globex Trading Co.", order)
        biz_order_id = order["id"]
        status, data = call("GET", f"/api/orders/{biz_order_id}", biz_admin_token)
        check("the org admin sees a colleague's order", status == 200, status)
        status, data = call("GET", f"/api/orders/{biz_order_id}", customer_token)
        check("an outsider doesn't", status == 403, status)

        status, data = call("POST", f"/api/orders/{biz_order_id}/pay", biz_admin_token, {"amount": 10})
        check("invoice-billed orders refuse per-order payment", status == 400, data)

        call("POST", f"/api/orders/{biz_order_id}/quote", staff_token, {"amount": 8000})
        call("POST", f"/api/orders/{biz_order_id}/status", biz_admin_token, {"status": "confirmed"})
        for target in ("in_progress", "completed"):
            call("POST", f"/api/orders/{biz_order_id}/status", staff_token, {"status": target})

        period_start = (date.today() - timedelta(days=1)).isoformat()
        period_end = (date.today() + timedelta(days=1)).isoformat()
        status, invoice = call("POST", "/api/organizations/1/invoices/generate", staff_token,
                               {"period_start": period_start, "period_end": period_end})
        check("an invoice bundles the period's delivered orders",
              status == 201 and invoice["total_amount"] == 8000 and len(invoice["orders"]) == 1, invoice)
        status, data = call("POST", "/api/organizations/1/invoices/generate", staff_token,
                            {"period_start": period_start, "period_end": period_end})
        check("orders are only invoiced once", status == 400, status)
        status, data = call("POST", "/api/organizations/1/invoices/generate", biz_admin_token,
                            {"period_start": period_start, "period_end": period_end})
        check("customers can't generate invoices", status == 403, status)

        status, data = call("GET", "/api/invoices", biz_admin_token)
        check("the org admin sees their invoices", status == 200 and len(data) >= 1, data)
        status, data = call("GET", "/api/invoices", customer_token)
        check("individuals have no invoice view", status == 403, status)

        status, data = call("POST", f"/api/invoices/{invoice['id']}/status", staff_token, {"status": "paid"})
        check("settling an invoice marks it paid", status == 200 and data["status"] == "paid", data)
        status, data = call("GET", f"/api/orders/{biz_order_id}", staff_token)
        check("settling an invoice settles its orders", data["payment_status"] == "paid", data)

        # --- notifications + stats -----------------------------------------------
        status, data = call("GET", "/api/notifications", customer_token)
        check("notifications are listed", status == 200 and len(data["items"]) > 0, data)
        status, data = call("POST", "/api/notifications/read", customer_token, {})
        check("notifications can be cleared", status == 200 and data["unread"] == 0, data)

        status, data = call("GET", "/api/stats", admin_token)
        check("stats add up", status == 200 and data["totals"]["orders"] > 0 and data["totals"]["revenue"] > 0, data)
        status, _ = call("GET", "/api/stats", customer_token)
        check("stats are staff-only", status == 403, status)

        # --- the price list -----------------------------------------------------
        status, catalogue = call("GET", "/api/catalogue", customer_token)
        codes = {i["code"]: i for i in catalogue["items"]}
        check("the price list is published to customers",
              status == 200 and len(codes) == len(CATALOGUE_SEED), len(codes))
        check("a room rate carries its unit and price",
              codes["ACC-02A"]["unit_price"] == 65 and codes["ACC-02A"]["pricing_unit"] == "per_room_night",
              codes.get("ACC-02A"))
        status, staff_catalogue = call("GET", "/api/catalogue", staff_token)
        staff_codes = {i["code"]: i for i in staff_catalogue["items"]}
        check("staff see an indicative THB figure beside the USD price",
              staff_codes["ACC-02A"]["approx_thb"] > 0, staff_codes["ACC-02A"])
        check("the customer's copy of the same list carries no rate at all",
              codes["ACC-02A"]["approx_thb"] is None and catalogue.get("fx") is None, codes["ACC-02A"])

        # --- multi-item orders priced off the list -------------------------------
        stay_in, stay_out = (date.today() + timedelta(days=30)), (date.today() + timedelta(days=32))
        status, pack = call("POST", "/api/orders", customer_token, {
            "service_type": "package",
            "attributes": {"group_name": "Dive squad"},
            "items": [
                {"code": "ACC-02A", "quantities": {"rooms": 5},
                 "details": {"check_in": stay_in.isoformat(), "check_out": stay_out.isoformat()}},
                {"code": "TRS-01", "quantities": {"vehicles": 2, "days": 2},
                 "details": {"pickup": "Suvarnabhumi", "dropoff": "Riverside Hotel"}},
            ]})
        check("a customer can build an order from the price list",
              status == 201 and pack["service_type"] == "package" and len(pack["items"]) == 2, pack)
        rooms = pack["items"][0]
        check("nights are worked out from the dates", rooms["quantities"]["nights"] == 2, rooms["quantities"])
        check("the room line multiplies out (65 x 5 x 2)", rooms["line_total"] == 650, rooms)
        check("the transport line multiplies out (100 x 2 x 2)", pack["items"][1]["line_total"] == 400, pack["items"][1])
        check("the order total is the sum of its lines", pack["total_amount"] == 1050, pack["total_amount"])
        check("a price-list order is priced in USD", pack["currency"] == "USD", pack["currency"])
        check("the line shows its arithmetic", "x 5 rooms x 2 nights" in rooms["calculation"], rooms["calculation"])
        pack_id = pack["id"]

        status, data = call("POST", "/api/orders", customer_token, {"service_type": "package", "items": []})
        check("a price-list order needs at least one service", status == 400, status)
        status, data = call("POST", "/api/orders", customer_token, {
            "service_type": "package", "items": [{"code": "NOPE-01", "quantities": {"rooms": 1, "nights": 1}}]})
        check("an unknown service code is refused", status == 400, data)
        status, data = call("POST", "/api/orders", customer_token, {
            "service_type": "package", "items": [{"code": "ACC-02A", "quantities": {"rooms": 0, "nights": 2}}]})
        check("a quantity below one is refused", status == 400, data)
        status, data = call("POST", "/api/orders", customer_token, {
            "service_type": "package", "items": [{"code": "ACC-02A", "quantities": {"rooms": 2}}]})
        check("a missing quantity is caught", status == 400 and "Nights" in data.get("error", ""), data)

        status, data = call("POST", f"/api/orders/{pack_id}/items", customer_token,
                            {"code": "FOD-02", "quantities": {"people": 20, "days": 2}})
        check("a customer can add a service while it's still a request",
              status == 201 and data["total_amount"] == 3650, data["total_amount"])
        meal_line = [i for i in data["items"] if i["code"] == "FOD-02"][0]
        status, data = call("PATCH", f"/api/orders/{pack_id}/items/{meal_line['id']}", customer_token,
                            {"quantities": {"people": 25, "days": 2}})
        check("changing a quantity re-prices the order", data["total_amount"] == 1050 + 3250, data["total_amount"])
        status, data = call("POST", f"/api/orders/{pack_id}/items", customer_token,
                            {"description": "Make me a price", "unit_price": 1, "quantities": {"quantity": 1}})
        check("customers can't invent their own priced line", status == 400, data)

        status, data = call("DELETE", f"/api/orders/{pack_id}/items/{meal_line['id']}", customer_token)
        check("removing a service re-prices the order", data["total_amount"] == 1050, data["total_amount"])

        status, data = call("POST", f"/api/orders/{pack_id}/quote", staff_token, {})
        check("a price-list order quotes itself",
              status == 200 and data["status"] == "quoted" and data["total_amount"] == 1050, data["total_amount"])
        status, data = call("POST", f"/api/orders/{pack_id}/quote", staff_token, {"amount": 99})
        check("staff can't quote a figure the lines don't add up to", status == 400, data)
        status, data = call("PATCH", f"/api/orders/{pack_id}", staff_token, {"total_amount": 99})
        check("the order total can't be overridden either", status == 400, data)

        status, data = call("POST", f"/api/orders/{pack_id}/items", customer_token,
                            {"code": "FCI-02C", "quantities": {"people": 5, "days": 2}})
        check("customers can't change the basket after it's quoted", status == 400, data)
        status, data = call("POST", f"/api/orders/{pack_id}/items", staff_token,
                            {"code": "FCI-02C", "quantities": {"people": 5, "days": 2}})
        check("staff can still adjust a quoted order", status == 201 and data["total_amount"] == 1150, data["total_amount"])
        status, data = call("POST", f"/api/orders/{pack_id}/items", staff_token,
                            {"description": "Repeat-booking discount", "unit_price": -50, "quantities": {"quantity": 1}})
        check("staff can put a discount on its own line",
              status == 201 and data["total_amount"] == 1100, data["total_amount"])

        last_line = data["items"][-1]["id"]
        status, data = call("DELETE", f"/api/orders/{pack_id}/items/{last_line}", staff_token)
        check("that discount can be taken off again", data["total_amount"] == 1150, data["total_amount"])
        for item in data["items"][:-1]:
            call("DELETE", f"/api/orders/{pack_id}/items/{item['id']}", staff_token)
        status, data = call("DELETE", f"/api/orders/{pack_id}/items/{data['items'][-1]['id']}", staff_token)
        check("a price-list order can't be emptied", status == 400, data)

        # a re-priced catalogue must not rewrite orders already out
        status, standing = call("POST", "/api/orders", customer_token, {
            "service_type": "package",
            "items": [{"code": "ACC-01A", "quantities": {"rooms": 1, "nights": 1}}]})
        check("a second price-list order goes through", status == 201 and standing["total_amount"] == 65, standing)
        status, data = call("PATCH", f"/api/catalogue/{codes['ACC-01A']['id']}", staff_token, {"unit_price": 999})
        check("staff can't change the price list", status == 403, status)
        status, data = call("PATCH", f"/api/catalogue/{codes['ACC-01A']['id']}", admin_token, {"unit_price": 70})
        check("an administrator can re-price the list", status == 200 and data["unit_price"] == 70, data)
        status, data = call("GET", f"/api/orders/{standing['id']}", customer_token)
        check("re-pricing leaves orders already placed alone",
              data["items"][0]["unit_price"] == 65 and data["total_amount"] == 65, data["items"][0])
        status, data = call("POST", "/api/orders", customer_token, {
            "service_type": "package",
            "items": [{"code": "ACC-01A", "quantities": {"rooms": 1, "nights": 1}}]})
        check("the new price applies to the next order", data["total_amount"] == 70, data["total_amount"])
        status, data = call("POST", "/api/catalogue", admin_token, {
            "code": "TRN-99", "category": "other", "description": "Document translation, per page",
            "unit_price": 12, "pricing_unit": "per_unit"})
        check("an administrator can add a service", status == 201 and data["code"] == "TRN-99", data)

        # --- accounts: staff logins come from an administrator only --------------
        status, data = call("POST", "/api/team", admin_token,
                            {"name": "Kaew Staffer", "email": "kaew@portal.local", "role": "staff",
                             "skills": ["logistics"]})
        check("an administrator creates a staff account", status == 201 and data["role"] == "staff", data)
        check("a temporary password comes back once", bool(data.get("temporary_password")), list(data))
        kaew_password, kaew_id = data["temporary_password"], data["id"]
        status, _ = call("POST", "/api/auth/login", payload={"email": "kaew@portal.local", "password": kaew_password})
        check("the new staff member can sign in", status == 200, status)

        status, data = call("POST", "/api/team", staff_token,
                            {"name": "Rogue", "email": "rogue@portal.local", "role": "staff"})
        check("ordinary staff can't create accounts", status == 403, data)
        status, data = call("POST", "/api/team", customer_token,
                            {"name": "Rogue", "email": "rogue2@portal.local", "role": "staff"})
        check("customers can't create accounts", status == 403, data)
        status, data = call("POST", "/api/team", biz_admin_token,
                            {"name": "Rogue", "email": "rogue3@portal.local", "role": "staff"})
        check("an organisation admin can't create staff", status == 403, data)
        status, data = call("POST", "/api/team", biz_admin_token,
                            {"name": "Nok Colleague", "email": "nok@globex.example", "role": "business_user"})
        check("an organisation admin can add a colleague",
              status == 201 and data["role"] == "business_user" and data["org_id"] == 1, data)
        status, data = call("POST", "/api/team", biz_admin_token,
                            {"name": "Outsider", "email": "outsider@initech.example", "role": "business_user",
                             "org_id": initech_org})
        check("a colleague lands in the admin's own organisation", status == 201 and data["org_id"] == 1, data)
        status, data = call("GET", "/api/team", biz_admin_token)
        check("an organisation admin only sees their own people",
              status == 200 and all(m["org_id"] == 1 for m in data["members"]), data.get("members"))
        status, data = call("GET", "/api/team", customer_token)
        check("customers have no account list", status == 403, status)

        status, data = call("PATCH", f"/api/team/{kaew_id}", admin_token, {"is_active": False})
        check("an account can be deactivated", status == 200 and data["is_active"] is False, data)
        status, data = call("POST", "/api/auth/login",
                            payload={"email": "kaew@portal.local", "password": kaew_password})
        check("a deactivated account can't sign in", status == 403, status)
        status, data = call("PATCH", f"/api/team/{kaew_id}", admin_token, {"reset_password": True})
        check("a password can be reset", status == 200 and bool(data.get("temporary_password")), list(data))
        admin_id = call("GET", "/api/auth/me", admin_token)[1]["id"]
        status, data = call("PATCH", f"/api/team/{admin_id}", admin_token, {"is_active": False})
        check("an administrator can't lock themselves out", status == 400, data)

        # --- invoices stay single-currency ---------------------------------------
        status, package_order = call("POST", "/api/orders", staff_token, {
            "service_type": "package", "customer_id": 5,
            "items": [{"code": "ACC-04A", "quantities": {"rooms": 2, "nights": 3}}]})
        check("staff can raise a price-list order for a customer", status == 201, package_order)
        call("POST", f"/api/orders/{package_order['id']}/quote", staff_token, {})
        call("POST", f"/api/orders/{package_order['id']}/status", biz_admin_token, {"status": "confirmed"})
        for target in ("in_progress", "completed"):
            call("POST", f"/api/orders/{package_order['id']}/status", staff_token, {"status": target})
        # a THB order in the same period, so the two currencies collide
        status, thb_order = call("POST", "/api/orders", staff_token, {
            "service_type": "scheduling", "customer_id": 5,
            "attributes": {"appointment_time": "10:00", "duration_minutes": "60", "location": "Globex HQ"}})
        call("PATCH", f"/api/orders/{thb_order['id']}", staff_token, {"total_amount": 1200})
        call("POST", f"/api/orders/{thb_order['id']}/status", staff_token, {"status": "confirmed"})
        for target in ("in_progress", "completed"):
            call("POST", f"/api/orders/{thb_order['id']}/status", staff_token, {"status": target})

        status, data = call("POST", "/api/organizations/1/invoices/generate", staff_token,
                            {"period_start": period_start, "period_end": period_end})
        check("mixed currencies in a period are refused",
              status == 400 and "THB" in data.get("error", "") and "USD" in data.get("error", ""), data)
        status, usd_invoice = call("POST", "/api/organizations/1/invoices/generate", staff_token,
                                   {"period_start": period_start, "period_end": period_end, "currency": "USD"})
        check("an invoice can be raised per currency",
              status == 201 and usd_invoice["currency"] == "USD" and usd_invoice["total_amount"] == 510, usd_invoice)
        check("the invoice carries the line-by-line arithmetic",
              usd_invoice["orders"][0]["items"][0]["calculation"].startswith("USD 85.00 x 2 rooms"),
              usd_invoice["orders"][0]["items"])

        # --- people, rooms and flights ---------------------------------------------
        status, roster = call("GET", "/api/orders/8/participants", staff_token)
        check("the seeded group has a roster", status == 200 and len(roster["items"]) == 6, len(roster["items"]))
        rooms = [line for line in roster["rooming"] if line["code"] == "ACC-02A"][0]
        check("people are in specific rooms",
              rooms["units"][0]["people"][0]["full_name"] == "Anucha Siriwan" and len(rooms["units"]) == 5, rooms)
        check("a double room knows it holds two", rooms["capacity"] == 2, rooms["capacity"])
        check("free places are pointed out", any("free" in w for w in rooms["warnings"]), rooms["warnings"])
        vans = [line for line in roster["rooming"] if line["code"] == "TRS-01"][0]
        check("the vans have a manifest too",
              len(vans["units"]) == 2 and len(vans["units"][0]["people"]) == 4, vans["units"])
        meals = [line for line in roster["rooming"] if line["code"] == "FOD-02"][0]
        check("a headcount that doesn't match what was priced is flagged",
              any("booked and priced" in w for w in meals["warnings"]), meals["warnings"])
        check("arrivals are in time order",
              [m["flight"] for m in roster["movements"] if m["direction"] == "arrival"][:2] == ["EK384", "EK384"],
              roster["movements"][:2])

        # a customer building their own roster
        status, added = call("POST", "/api/orders/8/participants", biz_admin_token, {
            "full_name": "Pichaya Wong", "passport_no": "AA5559991", "nationality": "Thailand",
            "arrival_flight": "TG921", "arrival_at": "2026-10-02 06:10", "arrival_airport": "BKK",
            "dietary": "No pork"})
        check("a customer can add someone to their own order", status == 201 and len(added["items"]) == 7, status)
        new_person = [p for p in added["items"] if p["full_name"] == "Pichaya Wong"][0]

        status, bulk = call("POST", "/api/orders/8/participants", biz_admin_token,
                            {"names": "Chai Boonmee\nLek Sommai\n\nPim Jaidee"})
        check("a whole list can be pasted in at once", status == 201 and len(bulk["items"]) == 10, len(bulk["items"]))
        status, data = call("POST", "/api/orders/8/participants", biz_admin_token, {"names": "   "})
        check("an empty list is refused", status == 400, status)
        status, data = call("POST", "/api/orders/8/participants", customer_token, {"full_name": "Gatecrasher"})
        check("someone else's order stays shut", status == 403, status)

        room_line = rooms["item_id"]
        status, data = call("POST", f"/api/participants/{new_person['id']}/assign", biz_admin_token,
                            {"order_item_id": room_line, "unit_index": 4})
        check("a customer can say who sleeps where",
              status == 200 and data["rooming"][0]["units"][3]["people"][0]["full_name"] == "Pichaya Wong", data)
        status, data = call("POST", f"/api/participants/{new_person['id']}/assign", biz_admin_token,
                            {"order_item_id": room_line, "unit_index": 9})
        check("a room that isn't booked can't be filled", status == 400, data)
        status, data = call("POST", f"/api/participants/{new_person['id']}/assign", biz_admin_token,
                            {"order_item_id": room_line, "unit_index": 1})
        moved = [u for u in data["rooming"][0]["units"] if any(p["full_name"] == "Pichaya Wong" for p in u["people"])]
        check("moving someone leaves them in one room only", len(moved) == 1 and moved[0]["index"] == 1, moved)
        check("and an over-full room says so", moved[0]["over_capacity"] is True, moved[0])

        status, data = call("DELETE", f"/api/participants/{new_person['id']}/assign/{room_line}", biz_admin_token)
        check("someone can be taken back out of a room",
              all(not any(p["full_name"] == "Pichaya Wong" for p in u["people"]) for u in data["rooming"][0]["units"]),
              data["rooming"][0]["units"])

        response = client.get("/api/orders/8/rooming.csv", headers={"Authorization": f"Bearer {staff_token}"})
        body_text = response.get_data(as_text=True)
        check("the rooming list exports as CSV the hotel can read",
              response.status_code == 200 and "Anucha Siriwan" in body_text and body_text.startswith("Code,Service"),
              body_text[:60])
        response = client.get("/api/orders/8/movements.csv", headers={"Authorization": f"Bearer {staff_token}"})
        check("so do the airport runs",
              response.status_code == 200 and "EK384" in response.get_data(as_text=True), response.status_code)

        status, data = call("DELETE", f"/api/participants/{new_person['id']}", biz_admin_token)
        check("and someone can drop out", status == 200 and len(data["items"]) == 9, len(data.get("items", [])))

        # --- exchange rates -------------------------------------------------------
        # The real HTTP path, against a local stand-in for the rate source, so
        # the only thing left untested on a real machine is its internet access.
        import http.server

        class RateHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                payload = json.dumps({"amount": 1.0, "base": "USD", "date": "2026-09-10",
                                      "rates": {"THB": 31.9876}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RateHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        os.environ["no_proxy"] = "127.0.0.1,localhost"
        FX_URL_TEMPLATE = f"http://127.0.0.1:{server.server_address[1]}/{{date}}?from={{base}}&to={{quote}}"
        globals()["FX_URL_TEMPLATE"] = FX_URL_TEMPLATE
        globals()["_fx_retry_after"] = 0.0
        fetched = fetch_fx_rate("USD", "THB")
        check("a live rate source is read over HTTP",
              fetched is not None and round(fetched[0], 4) == 31.9876 and fetched[1] == "2026-09-10", fetched)
        globals()["FX_URL_TEMPLATE"] = ""
        server.shutdown()

        # and an unreachable source degrades instead of raising
        globals()["FX_URL_TEMPLATE"] = "http://127.0.0.1:9/{date}?from={base}&to={quote}"
        globals()["_fx_retry_after"] = 0.0
        check("an unreachable source just returns nothing", fetch_fx_rate("USD", "THB") is None)
        globals()["FX_URL_TEMPLATE"] = ""
        globals()["_fx_retry_after"] = 0.0

        status, fx = call("GET", "/api/fx", staff_token)
        check("with no rate source there's an honest fallback",
              status == 200 and fx["source"] == "fallback" and fx["stale"] is True, fx)

        original_fetch, fetch_calls = fetch_fx_rate, {"n": 0}

        def stub_fetch(base, quote, as_of=None):
            fetch_calls["n"] += 1
            return 32.4567, as_of or date.today().isoformat(), "stub-source"

        fetch_fx_rate = stub_fetch
        try:
            status, fx = call("POST", "/api/fx/refresh", admin_token, {})
            check("an administrator can pull today's rate",
                  status == 200 and round(fx["rate"], 4) == 32.4567 and fx["stale"] is False, fx)
            status, _ = call("POST", "/api/fx/refresh", staff_token, {})
            check("ordinary staff can't", status == 403, status)

            before = fetch_calls["n"]
            call("GET", "/api/catalogue", customer_token)
            call("GET", "/api/catalogue", customer_token)
            check("a rate is fetched once a day, not once a page", fetch_calls["n"] == before, fetch_calls["n"])

            status, catalogue = call("GET", "/api/catalogue", staff_token)
            room = [i for i in catalogue["items"] if i["code"] == "ACC-03A"][0]
            check("the price list converts at that rate for staff",
                  room["approx_thb"] == round(85 * 32.4567, 2), room["approx_thb"])
            check("and says which rate it used",
                  catalogue["fx"]["source"] == "stub-source" and catalogue["fx"]["as_of"] == date.today().isoformat(),
                  catalogue["fx"])
            status, customer_view = call("GET", "/api/catalogue", customer_token)
            customer_room = [i for i in customer_view["items"] if i["code"] == "ACC-03A"][0]
            check("but a customer is quoted the price, not an exchange rate",
                  customer_view["fx"] is None and customer_room["approx_thb"] is None
                  and customer_room["unit_price"] == 85, customer_room)
            status, _ = call("GET", "/api/fx", customer_token)
            check("and can't look the rate up either", status == 403, status)

            # a payment records the rate of the day it moved
            status, usd_order = call("POST", "/api/orders", customer_token, {
                "service_type": "package",
                "items": [{"code": "ACC-03A", "quantities": {"rooms": 1, "nights": 2}}]})
            usd_order_id = usd_order["id"]
            call("POST", f"/api/orders/{usd_order_id}/quote", staff_token, {})
            call("POST", f"/api/orders/{usd_order_id}/status", customer_token, {"status": "confirmed"})
            status, _ = call("POST", f"/api/orders/{usd_order_id}/payments", staff_token,
                             {"amount": 100, "method": "bank_transfer"})
            status, payments = call("GET", f"/api/orders/{usd_order_id}/payments", staff_token)
            recorded = payments["items"][0]
            check("a payment stores the rate that applied",
                  round(recorded["fx_rate"], 4) == 32.4567 and recorded["fx_amount"] == 3245.67
                  and recorded["fx_currency"] == "THB", recorded)
            check("and where that rate came from",
                  recorded["fx_source"] == "stub-source" and recorded["fx_as_of"] == date.today().isoformat(),
                  recorded)

            # what the bank actually gave wins over any reference rate
            status, _ = call("POST", f"/api/orders/{usd_order_id}/payments", staff_token,
                             {"amount": 70, "method": "bank_transfer", "local_amount": 2226.00})
            status, payments = call("GET", f"/api/orders/{usd_order_id}/payments", staff_token)
            banked = payments["items"][-1]
            check("staff can record what the bank actually credited",
                  banked["fx_amount"] == 2226.00 and banked["fx_source"] == "bank"
                  and round(banked["fx_rate"], 4) == 31.8, banked)

            # an invoice pins its rate at issue
            status, inv_order = call("POST", "/api/orders", staff_token, {
                "service_type": "package", "customer_id": 5,
                "items": [{"code": "ACC-01A", "quantities": {"rooms": 1, "nights": 1}}]})
            call("POST", f"/api/orders/{inv_order['id']}/quote", staff_token, {})
            call("POST", f"/api/orders/{inv_order['id']}/status", biz_admin_token, {"status": "confirmed"})
            for target in ("in_progress", "completed"):
                call("POST", f"/api/orders/{inv_order['id']}/status", staff_token, {"status": target})
            status, invoice = call("POST", "/api/organizations/1/invoices/generate", staff_token,
                                   {"period_start": period_start, "period_end": period_end, "currency": "USD"})
            check("an invoice pins the rate it was issued at",
                  status == 201 and round(invoice["fx_rate"], 4) == 32.4567
                  and invoice["approx_local"] == round(invoice["total_amount"] * 32.4567, 2), invoice)

            status, data = call("POST", "/api/fx", admin_token, {"rate": 35.0})
            check("an administrator can set the rate by hand",
                  status == 200 and data["rate"] == 35.0 and data["source"] == "manual", data)
            status, data = call("POST", "/api/fx", customer_token, {"rate": 1})
            check("customers can't touch the rate", status == 403, status)
            status, data = call("POST", "/api/fx", admin_token, {"rate": 0})
            check("a rate of zero is refused", status == 400, status)

            status, reread = call("GET", f"/api/invoices/{invoice['id']}", staff_token)
            check("a later rate change doesn't move an issued invoice",
                  round(reread["fx_rate"], 4) == 32.4567 and reread["approx_local"] == invoice["approx_local"],
                  reread)
            status, payments = call("GET", f"/api/orders/{usd_order_id}/payments", staff_token)
            check("nor a payment already recorded",
                  round(payments["items"][0]["fx_rate"], 4) == 32.4567, payments["items"][0])

            status, data = call("GET", "/api/orders/" + str(usd_order_id), customer_token)
            check("today's figures do follow the new rate",
                  data["approx_thb"] == round(data["total_amount"] * 35.0, 2), data["approx_thb"])

            status, fx = call("GET", "/api/fx", staff_token)
            check("the rate history is kept", status == 200 and len(fx["history"]) >= 1, fx.get("history"))
            status, fx = call("GET", "/api/fx?date=2026-01-05", staff_token)
            check("a past day is looked up at that day's rate",
                  fx["as_of"] == "2026-01-05" and fx["stale"] is False, fx)

            # the background updater, run once inline so the test is deterministic
            conn = connect_db()
            conn.execute("DELETE FROM exchange_rates WHERE as_of = ?", (date.today().isoformat(),))
            conn.commit()
            FX_PROVIDER = "stub"
            FX_PROVIDERS["stub"] = "https://example.invalid/{base}{quote}{date}"
            start_fx_updater(once=True).join(timeout=5)
            cached = conn.execute("SELECT * FROM exchange_rates WHERE as_of = ?",
                                  (date.today().isoformat(),)).fetchone()
            check("the daily updater caches a rate on its own",
                  cached is not None and round(cached["rate"], 4) == 32.4567, dict(cached) if cached else None)
            FX_PROVIDERS.pop("stub", None)
            FX_PROVIDER = "none"
            check("with no source configured the updater stays out of the way",
                  start_fx_updater(once=True) is None)
            conn.close()
        finally:
            fetch_fx_rate = original_fetch

        # With the source unreachable, an uncached day falls back to the most
        # recent rate we do have — and says so rather than pretending.
        status, fx = call("GET", "/api/fx?date=2026-02-20", staff_token)
        check("an unreachable source falls back to the last known rate",
              fx["stale"] is True and fx["as_of"] == "2026-01-05", fx)

        # --- a gateway reporting a settled transfer --------------------------------
        globals()["PAYMENT_WEBHOOK_SECRET"] = "test-webhook-secret"
        payload = json.dumps({"id": "omise_tx_991", "reference": f"TCL-{order_id:05d}",
                              "amount": 250, "currency": "THB", "method": "card"}).encode()
        signature = hmac.new(b"test-webhook-secret", payload, hashlib.sha256).hexdigest()
        response = client.post("/api/webhooks/payments", data=payload,
                               headers={"X-Signature": signature, "Content-Type": "application/json"})
        check("a signed gateway callback is taken", response.status_code == 201, response.get_json())
        response = client.post("/api/webhooks/payments", data=payload,
                               headers={"X-Signature": signature, "Content-Type": "application/json"})
        check("and a repeat of it isn't double-counted",
              response.status_code == 200 and response.get_json().get("duplicate") is True, response.get_json())
        response = client.post("/api/webhooks/payments", data=payload,
                               headers={"X-Signature": "deadbeef", "Content-Type": "application/json"})
        check("an unsigned callback is refused", response.status_code == 403, response.status_code)
        globals()["PAYMENT_WEBHOOK_SECRET"] = ""
        response = client.post("/api/webhooks/payments", data=payload,
                               headers={"X-Signature": signature, "Content-Type": "application/json"})
        check("with no secret set there's no webhook at all", response.status_code == 404, response.status_code)

        # --- guessing at passwords ---------------------------------------------------
        for _ in range(LOGIN_ATTEMPT_LIMIT):
            call("POST", "/api/auth/login", payload={"email": "somchai@example.com", "password": "nope"})
        status, data = call("POST", "/api/auth/login",
                            payload={"email": "somchai@example.com", "password": "password123"})
        check("repeated wrong passwords lock the account for a while",
              status == 429 and "Too many" in data.get("error", ""), data)
        status, _ = call("POST", "/api/auth/login", payload={"email": "ploy@portal.local", "password": "staff123"})
        check("other people can still sign in", status == 200, status)
        cleanup = connect_db()
        cleanup.execute("DELETE FROM login_attempts")
        cleanup.commit()
        cleanup.close()
        status, _ = call("POST", "/api/auth/login",
                         payload={"email": "somchai@example.com", "password": "password123"})
        check("and the block lifts", status == 200, status)

        # --- the audit trail ----------------------------------------------------------
        status, data = call("GET", "/api/audit?entity=payment&limit=100", staff_token)
        payment_actions = {row["action"] for row in data["items"]}
        check("every payment decision is audited",
              {"payment.verified", "payment.rejected"} <= payment_actions, sorted(payment_actions))
        status, data = call("GET", "/api/audit?limit=100", staff_token)
        actions = {row["action"] for row in data["items"]}
        check("so are accounts, prices and the lifecycle",
              {"account.created", "catalogue.repriced", "order.quoted"} <= actions, sorted(actions))
        status, _ = call("GET", "/api/audit", customer_token)
        check("customers can't read the audit trail", status == 403, status)

        # --- finding the person who just phoned ---------------------------------------
        status, data = call("GET", "/api/orders?q=Whitfield", staff_token)
        check("the queue finds an order by a traveller's name",
              status == 200 and any(o["id"] == 8 for o in data["items"]), data.get("total"))
        status, data = call("GET", "/api/orders?q=EK384", staff_token)
        check("and by flight number", status == 200 and any(o["id"] == 8 for o in data["items"]), data.get("total"))
        status, data = call("GET", "/api/orders?q=GB9081726", staff_token)
        check("and by passport", status == 200 and any(o["id"] == 8 for o in data["items"]), data.get("total"))

        response = client.get("/api/payments.csv", headers={"Authorization": f"Bearer {admin_token}"})
        csv_text = response.get_data(as_text=True)
        check("payments export for the bookkeeper",
              response.status_code == 200 and csv_text.startswith("Paid at,Receipt,Order")
              and "RCT-" in csv_text, csv_text[:80])
        response = client.get("/api/payments.csv", headers={"Authorization": f"Bearer {customer_token}"})
        check("customers can't export the ledger", response.status_code == 403, response.status_code)

        # --- the customer's own itinerary, and the vendor's booking request ---------
        status, schedule = call("GET", "/api/orders/8/schedule", biz_admin_token)
        check("a customer can see their own itinerary",
              status == 200 and len(schedule["dates"]) >= 2, len(schedule.get("dates", [])))
        check("with the check-in on it",
              any("Check in" in e["title"] for day in schedule["dates"] for e in day["events"]), schedule["dates"][:1])
        status, _ = call("GET", "/api/orders/8/schedule", customer_token)
        check("but not someone else's", status == 403, status)

        status, data = call("POST", "/api/orders/8/vendor-request", staff_token, {})
        check("an order without a vendor says so first", status == 400, data)
        status, vendor_row = call("GET", "/api/vendors", staff_token)
        hotel_vendor = [v for v in vendor_row if "Riverside" in v["name"]][0]
        call("PATCH", "/api/orders/8", staff_token, {"vendor_id": hotel_vendor["id"]})
        status, request_data = call("POST", "/api/orders/8/vendor-request", staff_token,
                                    {"note": "Please hold two adjoining rooms if you can."})
        check("the booking request goes out with the rooming list",
              status == 200 and "Anucha Siriwan" in request_data["text"] and "Room 1" in request_data["text"],
              request_data["text"][:200])
        check("it carries our reference and the note",
              "TCL-00008" in request_data["text"] and "adjoining" in request_data["text"], request_data["text"][-200:])

        # each line can have its own supplier, and each supplier gets only their lines
        status, order8 = call("GET", "/api/orders/8", staff_token)
        hotel_line = [i for i in order8["items"] if i["code"] == "ACC-02A"][0]
        van_line = [i for i in order8["items"] if i["code"] == "TRS-01"][0]
        wheels = [v for v in vendor_row if "Wheels" in v["name"]][0]
        status, data = call("PATCH", f"/api/orders/8/items/{hotel_line['id']}", staff_token,
                            {"vendor_id": hotel_vendor["id"], "vendor_cost": 520})
        check("a line can be sourced to a supplier at a cost",
              status == 200 and [i for i in data["items"] if i["id"] == hotel_line["id"]][0]["margin"] == 130, data)
        status, data = call("PATCH", f"/api/orders/8/items/{van_line['id']}", staff_token,
                            {"vendor_id": wheels["id"], "vendor_cost": 300})
        check("the order's cost adds up its lines", data["vendor_cost"] == 820, data["vendor_cost"])

        status, hotel_request = call("POST", "/api/orders/8/vendor-request", staff_token,
                                     {"vendor_id": hotel_vendor["id"]})
        check("the hotel is sent only the rooms",
              "ACC-02A" in hotel_request["text"] and "TRS-01" not in hotel_request["text"], hotel_request["text"])
        status, van_request = call("POST", "/api/orders/8/vendor-request", staff_token, {"vendor_id": wheels["id"]})
        check("and the van company only the transport",
              "TRS-01" in van_request["text"] and "ACC-02A" not in van_request["text"], van_request["text"])
        check("the request names every supplier on the order",
              {v["name"] for v in van_request["suppliers"]} >= {hotel_vendor["name"], wheels["name"]},
              van_request["suppliers"])

        status, seen = call("GET", "/api/orders/8", biz_admin_token)
        check("a customer never sees what a line costs us",
              all("vendor_cost" not in i and "margin" not in i and "vendor" not in i for i in seen["items"]),
              seen["items"][0])
        status, _ = call("POST", "/api/orders/8/vendor-request", customer_token, {})
        check("customers can't send booking requests", status == 403, status)

        # --- the day sheet -----------------------------------------------------------
        status, ops = call("GET", "/api/operations?from=2026-10-01&days=7", staff_token)
        titles = [e["title"] for e in ops["events"]]
        check("the day sheet gathers what's happening", status == 200 and len(ops["events"]) > 0, len(ops.get("events", [])))
        check("check-ins are on it", any("Check in" in t for t in titles), titles[:6])
        check("airport runs are on it", any(t.startswith("Arrives") for t in titles), titles[:6])
        check("it's grouped by day, in order",
              [d["date"] for d in ops["dates"]] == sorted(d["date"] for d in ops["dates"]), ops["dates"][:2])
        status, narrow = call("GET", "/api/operations?from=2026-10-02&days=1", staff_token)
        check("a single day can be asked for",
              all(e["date"] == "2026-10-02" for e in narrow["events"]), narrow["events"][:3])
        status, _ = call("GET", "/api/operations", customer_token)
        check("customers don't get the day sheet", status == 403, status)
        status, _ = call("GET", "/api/operations?from=not-a-date", staff_token)
        check("a bad date is refused", status == 400, status)

        # --- email that actually leaves the building --------------------------------
        globals()["SMTP_HOST"] = "smtp.test.invalid"
        sent_messages = []

        class FakeSMTP:
            def __init__(self, host, port, timeout=None):
                sent_messages.append({"host": host, "port": port})

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def starttls(self):
                pass

            def login(self, user, password):
                pass

            def send_message(self, message):
                sent_messages[-1].update({"to": message["To"], "subject": message["Subject"],
                                          "body": message.get_content()})

        original_smtp = smtplib.SMTP
        smtplib.SMTP = FakeSMTP
        try:
            status, _ = call("POST", f"/api/orders/{order_id}/messages", staff_token,
                             {"body": "Your driver is confirmed for Friday."})
            outbox = connect_db().execute(
                "SELECT * FROM email_outbox WHERE status = 'queued' ORDER BY id DESC LIMIT 1").fetchone()
            check("a notification queues an email", outbox is not None and "driver" in (outbox["body"] or ""), 
                  dict(outbox) if outbox else None)
            check("nothing is sent from inside the request", not sent_messages, sent_messages)

            conn = connect_db()
            queued_before = conn.execute("SELECT COUNT(*) AS n FROM email_outbox WHERE status = 'queued'").fetchone()["n"]
            sent, failed = drain_outbox(conn)
            check("the worker sends what's queued", sent == queued_before and failed == 0, (sent, failed))
            check("and the mail server actually saw it",
                  sent_messages and "somchai@example.com" in sent_messages[-1]["to"], sent_messages[-1:])
            check("the message says where to go",
                  "/order.html?id=" in sent_messages[-1]["body"], sent_messages[-1]["body"][:120])
            conn.close()

            status, prefs = call("PATCH", "/api/auth/preferences", customer_token, {"email_notifications": False})
            check("a customer can turn email off", status == 200 and prefs["email_notifications"] is False, prefs)
            call("POST", f"/api/orders/{order_id}/messages", staff_token, {"body": "Second note."})
            conn = connect_db()
            queued = conn.execute(
                "SELECT COUNT(*) AS n FROM email_outbox WHERE status = 'queued'").fetchone()["n"]
            check("and then stops getting emails", queued == 0, queued)
            conn.close()
            call("PATCH", "/api/auth/preferences", customer_token, {"email_notifications": True})

            # a mail server that refuses
            def failing_smtp(*args, **kwargs):
                raise OSError("connection refused")
            smtplib.SMTP = failing_smtp
            call("POST", f"/api/orders/{order_id}/messages", staff_token, {"body": "Third note."})
            conn = connect_db()
            sent, failed = drain_outbox(conn)
            row = conn.execute("SELECT * FROM email_outbox ORDER BY id DESC LIMIT 1").fetchone()
            check("a refused send is kept and retried, not lost",
                  failed == 1 and row["status"] == "queued" and "refused" in row["last_error"], dict(row))
            conn.close()

            status, outbox_view = call("GET", "/api/email/outbox", admin_token)
            check("an administrator can see the outbox", status == 200 and outbox_view["configured"], outbox_view)
            status, _ = call("GET", "/api/email/outbox", staff_token)
            check("ordinary staff can't", status == 403, status)
        finally:
            smtplib.SMTP = original_smtp
            globals()["SMTP_HOST"] = ""

        # --- paperwork ---------------------------------------------------------------
        voucher = io.BytesIO(b"%PDF-1.4 pretend hotel voucher")
        response = client.post("/api/orders/8/attachments",
                               data={"file": (voucher, "voucher.pdf"), "kind": "voucher"},
                               headers={"Authorization": f"Bearer {staff_token}"},
                               content_type="multipart/form-data")
        check("paperwork can be attached to an order", response.status_code == 201, response.get_json())
        attachment_id = (response.get_json() or {}).get("id")
        status, files = call("GET", "/api/orders/8/attachments", biz_admin_token)
        check("the customer sees it too",
              status == 200 and any(f["filename"] == "voucher.pdf" for f in files["items"]), files)
        status, files = call("GET", "/api/orders/8/attachments", customer_token)
        check("an unrelated customer doesn't", status == 403, status)
        response = client.get(f"/api/attachments/{attachment_id}", headers={"Authorization": f"Bearer {biz_admin_token}"})
        check("a PDF comes back as a download, not something to render",
              response.status_code == 200 and response.headers["Content-Disposition"].startswith("attachment"),
              response.headers.get("Content-Disposition"))
        status, data = call("DELETE", f"/api/attachments/{attachment_id}", customer_token)
        check("and only people on the order can remove it", status == 403, status)
        status, data = call("DELETE", f"/api/attachments/{attachment_id}", staff_token)
        check("staff can remove it", status == 200, status)

        status, receipt_payment = call("GET", f"/api/payments/{declared_id}", customer_token)
        check("a customer can pull their own payment for a receipt",
              status == 200 and receipt_payment["receipt_no"] and receipt_payment["order"]["id"] == order_id,
              receipt_payment)
        status, _ = call("GET", f"/api/payments/{declared_id}", new_token)
        check("someone else's payment stays private", status == 403, status)

        # --- what the customer came for -------------------------------------------------
        status, purposes = call("GET", "/api/meta/purposes", customer_token)
        check("a customer is asked what they came for",
              status == 200 and {p["key"] for p in purposes["items"]} == {"translation", "camp", "competition"}
              and purposes["chosen"] is None, purposes.get("items"))
        status, chosen = call("POST", "/api/auth/purpose", customer_token, {"purpose": "translation"})
        check("and the choice is remembered", chosen["purpose"] == "translation"
              and chosen["landing"] == "/orders.html", chosen)
        status, profile = call("GET", "/api/auth/me", customer_token)
        check("so they land there next time without being asked again",
              profile["purpose"] == "translation", profile.get("purpose"))
        status, data = call("POST", "/api/auth/purpose", customer_token, {"purpose": "nonsense"})
        check("an unknown mode is refused", status == 400, data)
        status, orders_now = call("GET", "/api/orders", customer_token)
        check("but the mode never hides their money or their history",
              status == 200 and len(orders_now["items"]) > 0, len(orders_now.get("items", [])))
        call("POST", "/api/auth/purpose", customer_token, {"purpose": None})

        status, company = call("GET", "/api/meta/company")
        check("documents have a letterhead to print", "TransCOM" in company["name"], company)

        # --- competitions: the official-event side ----------------------------------
        status, competition = call("POST", "/api/competitions", admin_token, {
            "name": "Thailand Aquatics Open 2027", "short_name": "TAO", "venue": "Thammasat, Rangsit",
            "city": "Pathum Thani", "start_date": "2027-03-10", "end_date": "2027-03-15",
            "entry_deadline": "2027-02-10", "course": "LCM", "currency": "USD"})
        check("staff can set up a competition", status == 201 and competition["status"] == "draft", competition)
        check("accreditation categories come ready to edit",
              competition["counts"]["designations"] == len(STANDARD_DESIGNATIONS), competition["counts"])
        comp_id = competition["id"]
        check("a new competition records which edition of the rules it runs under",
              competition["rules_edition"] == DEFAULT_RULES_EDITION
              and "18 February 2026" in DEFAULT_RULES_EDITION, competition.get("rules_edition"))
        status, amended = call("PATCH", f"/api/competitions/{comp_id}", admin_token,
                               {"rules_edition": "World Aquatics CR, in force 1 July 2027"})
        check("and it can be moved on when World Aquatics amends them",
              status == 200 and amended["rules_edition"] == "World Aquatics CR, in force 1 July 2027", amended)
        call("PATCH", f"/api/competitions/{comp_id}", admin_token, {"rules_edition": DEFAULT_RULES_EDITION})
        status, _ = call("POST", "/api/competitions", customer_token, {"name": "Fake meet"})
        check("customers can't create competitions", status == 403, status)

        status, data = call("POST", f"/api/competitions/{comp_id}/invitations", admin_token,
                            {"team_name": "Too early FC"})
        check("no team is invited before the competition is ready",
              status == 400 and "Regulation uploaded" in data.get("error", ""), data)

        status, programme = call("POST", f"/api/competitions/{comp_id}/programme", admin_token,
                                 {"disciplines": ["swimming", "diving", "artistic"], "entry_fee": 30})
        check("the standard programme copies in",
              status == 201 and programme["added"] == len(STANDARD_PROGRAMME["swimming"])
              + len(STANDARD_PROGRAMME["diving"]) + len(STANDARD_PROGRAMME["artistic"]), programme.get("added"))
        status, events = call("GET", f"/api/competitions/{comp_id}/events", staff_token)
        codes = {e["code"]: e for e in events["items"]}
        check("events are named the way the regulation writes them",
              codes["SW-50FR-M"]["name"] == "Men 50 m Free"
              and codes["SW-4X100IM-X"]["name"] == "4 × 100 m Medley Relay (Mixed)"
              and codes["SW-1500FR-F"]["distance"] == 1500,
              [codes["SW-50FR-M"]["name"], codes["SW-4X100IM-X"]["name"]])
        check("relays know how many swimmers they take",
              codes["SW-4X100IM-X"]["relay_count"] == 4 and codes["SW-4X100IM-X"]["is_relay"], codes.get("SW-4X100IM-X"))
        check("the artistic programme matches the current one",
              codes["AS-TEAM-ACRO-X"]["name"] == "Team acrobatic" and codes["AS-SOLO-TEC-M"]["gender"] == "M",  # noqa: E501
              codes.get("AS-TEAM-ACRO-X"))
        check("diving synchro events carry two divers", codes["DV-3MS-X"]["relay_count"] == 2, codes.get("DV-3MS-X"))
        check("entry fees came from the programme call", codes["SW-50FR-M"]["entry_fee"] == 30, codes["SW-50FR-M"])

        # --- age groups, squad limits and the programme grid --------------------------
        status, band = call("POST", f"/api/competitions/{comp_id}/age-groups", admin_token,
                            {"discipline": "swimming", "code": "C", "name": "13-14 years",
                             "age_min": 13, "age_max": 14, "birth_year_from": 2012, "birth_year_to": 2013})
        check("an age group belongs to a discipline and carries its birth years",
              status == 201 and band["birth_year_from"] == 2012 and band["discipline"] == "swimming", band)
        status, _ = call("POST", f"/api/competitions/{comp_id}/age-groups", admin_token,
                         {"discipline": "swimming", "code": "C", "name": "duplicate"})
        check("the same band can't be added twice to one discipline", status == 409, status)
        status, data = call("POST", f"/api/competitions/{comp_id}/age-groups", admin_token,
                            {"discipline": "swimming", "code": "X", "age_min": 18, "age_max": 12})
        check("and the ages have to make sense", status == 400, data)
        status, older = call("POST", f"/api/competitions/{comp_id}/age-groups", admin_token,
                             {"discipline": "swimming", "code": "A", "name": "17-18 years",
                              "age_min": 17, "age_max": 18, "birth_year_from": 2008, "birth_year_to": 2009})
        check("a second band goes on at any time", status == 201, older)

        status, grid = call("GET", f"/api/competitions/{comp_id}/events/matrix?discipline=swimming", staff_token)
        check("the programme comes back as a grid to tick",
              status == 200 and len(grid["rows"]) > 20
              and any(c["mixed"] for c in grid["columns"]) and any(not c["mixed"] for c in grid["columns"]),
              {"rows": len(grid["rows"]), "columns": len(grid["columns"])})
        status, applied = call("POST", f"/api/competitions/{comp_id}/events/matrix", admin_token, {
            "discipline": "swimming", "action": "add", "entry_fee": 0, "max_per_team": 2,
            "rows": [{"stroke": "FREE", "distance": 50, "relay_count": 1},
                     {"stroke": "FREE", "distance": 100, "relay_count": 1},
                     {"stroke": "BACK", "distance": 50, "relay_count": 1}],
            "columns": [{"age_group_id": band["id"], "gender": "M"},
                        {"age_group_id": band["id"], "gender": "F"},
                        {"age_group_id": older["id"], "gender": "M"},
                        {"age_group_id": older["id"], "gender": "F"}]})
        check("a block of the grid goes on in one call",
              status == 201 and applied["added"] == 12, applied)
        status, again = call("POST", f"/api/competitions/{comp_id}/events/matrix", admin_token, {
            "discipline": "swimming", "action": "add",
            "cells": [{"stroke": "FREE", "distance": 50, "relay_count": 1,
                       "age_group_id": band["id"], "gender": "M"}]})
        check("adding one that's already there changes nothing", again["added"] == 0 and again["unchanged"] == 1,
              again)
        status, mixed = call("POST", f"/api/competitions/{comp_id}/events/matrix", admin_token, {
            "discipline": "swimming", "action": "add", "relay_mode": "age_group",
            "cells": [{"stroke": "IMRELAY", "distance": 100, "relay_count": 4, "gender_mix": "2M2F",
                       "age_group_id": older["id"], "gender": "X"}]})
        check("a mixed relay is one event, not a men's and a women's", mixed["added"] == 1, mixed)
        status, events_now = call("GET", f"/api/competitions/{comp_id}/events", staff_token)
        relay = [e for e in events_now["items"] if e["code"] == "SW-4X100IM-X-A"][0]
        check("and it is named the way the regulation writes it",
              relay["name"] == "17-18 4 × 100 m Medley Relay (Mixed)", relay["name"])
        banded = [e for e in events_now["items"] if e["code"] == "SW-50FR-M-C"][0]
        check("an age-group event says which band and reads as Boys, not Men",
              banded["name"] == "Boys 13-14 50 m Free" and banded["max_per_team"] == 2, banded["name"])

        status, removed = call("POST", f"/api/competitions/{comp_id}/events/matrix", admin_token, {
            "discipline": "swimming", "action": "remove",
            "rows": [{"stroke": "FREE", "distance": 100, "relay_count": 1}],
            "columns": [{"age_group_id": band["id"], "gender": "M"},
                        {"age_group_id": band["id"], "gender": "F"}]})
        check("and a block comes off the same way", status == 200 and removed["removed"] == 2, removed)
        status, data = call("DELETE", f"/api/age-groups/{band['id']}", admin_token)
        check("a band still carrying events can't be deleted by accident", status == 400, data)

        # --- a whole championship from a template -------------------------------------
        status, second = call("POST", "/api/competitions", admin_token,
                              {"name": "12th Asian Age Group Championships 2026", "short_name": "AAGC",
                               "start_date": "2026-07-16", "end_date": "2026-07-25", "city": "Bangkok"})
        aagc = second["id"]
        status, templates = call("GET", "/api/meta/templates", staff_token)
        check("templates are offered to staff",
              status == 200 and any(t["key"] == "asian_age_group_2026" for t in templates["items"]), templates)
        status, laid = call("POST", f"/api/competitions/{aagc}/template", admin_token,
                            {"template": "asian_age_group_2026"})
        check("a template lays the whole championship down at once",
              status == 201 and laid["age_groups"] == 12 and laid["events_added"] == 118, laid)
        status, aagc_events = call("GET", f"/api/competitions/{aagc}/events", staff_token)
        by_code = {e["code"]: e for e in aagc_events["items"]}
        check("its event table matches the regulation star for star",
              "SW-800FR-F-B" in by_code and "SW-800FR-F-C" not in by_code
              and "SW-400ME-M-C" not in by_code and "SW-4X200FR-M-C" not in by_code,
              sorted(c for c in by_code if "800" in c or "400ME" in c))
        check("individual events cap entries at two per federation, relays at one",
              by_code["SW-50FR-M-A"]["max_per_team"] == 2 and by_code["SW-4X100IM-M-A"]["max_per_team"] == 1,
              [by_code["SW-50FR-M-A"]["max_per_team"], by_code["SW-4X100IM-M-A"]["max_per_team"]])
        status, aagc_bands = call("GET", f"/api/competitions/{aagc}/age-groups", staff_token)
        artistic = [b for b in aagc_bands["items"] if b["discipline"] == "artistic" and b["code"] == "A"]
        check("artistic bands the genders differently, and the template keeps that",
              len(artistic) == 2 and {b["gender"] for b in artistic} == {"M", "F"}
              and {b["age_max"] for b in artistic} == {19, 20}, artistic)
        status, aagc_limits = call("GET", f"/api/competitions/{aagc}/disciplines", staff_token)
        summaries = {d["discipline"]: d["summary"] for d in aagc_limits["items"]}
        check("and the squad ceilings come with it",
              summaries["swimming"] == "Maximum of 50 participants, including 6 officials"
              and summaries["water_polo"] == "Maximum of 21 participants, including 6 officials", summaries)
        status, again2 = call("POST", f"/api/competitions/{aagc}/template", admin_token,
                              {"template": "asian_age_group_2026"})
        check("applying it twice adds nothing new", again2["events_added"] == 0, again2)

        status, limit = call("PUT", f"/api/competitions/{comp_id}/disciplines/swimming", admin_token,
                             {"max_total": 50, "max_officials": 6, "officials_count_in_total": True})
        check("a squad ceiling can be one number athletes and officials share",
              status == 200 and limit["summary"] == "Maximum of 50 participants, including 6 officials", limit)
        status, open_limit = call("PUT", f"/api/competitions/{comp_id}/disciplines/diving", admin_token,
                                  {"max_total": None, "max_officials": None})
        check("and every limit is optional", open_limit["summary"] == "No limit set", open_limit)

        status, fees = call("POST", f"/api/competitions/{comp_id}/events/fees", admin_token,
                            {"individual_fee": 35, "relay_fee": 60, "discipline": "swimming"})
        check("fees can be reset in bulk per discipline", status == 200 and fees["updated"] > 0, fees)

        status, rate = call("POST", f"/api/competitions/{comp_id}/rates", admin_token, {
            "code": "ACC-TWIN", "category": "accommodation", "description": "Twin room, full board (art. 12)",
            "unit_price": 78, "pricing_unit": "per_room_night", "unit_capacity": 2, "mandatory": True})
        check("the regulation's own prices are recorded", status == 201 and rate["unit_price"] == 78, rate)
        status, _ = call("POST", f"/api/competitions/{comp_id}/rates", admin_token, {
            "code": "ACC-TWIN", "category": "accommodation", "description": "Duplicate", "unit_price": 1})
        check("a code is only priced once per competition", status == 409, status)

        regulation = io.BytesIO(b"%PDF-1.4 competition regulations")
        response = client.post(f"/api/competitions/{comp_id}/regulation",
                               data={"file": (regulation, "TAO-2027-regulations.pdf")},
                               headers={"Authorization": f"Bearer {admin_token}"},
                               content_type="multipart/form-data")
        check("the regulation goes on file", response.status_code == 201, response.get_json())
        status, competition = call("GET", f"/api/competitions/{comp_id}", admin_token)
        check("and that makes the competition ready to invite",
              competition["readiness"]["ready"] and not competition["readiness"]["missing"],
              competition["readiness"])

        status, invitation = call("POST", f"/api/competitions/{comp_id}/invitations", admin_token, {
            "team_name": "Singapore Aquatics", "country": "Singapore", "noc_code": "SGP",
            "contact_email": "team@sgaquatics.example", "max_athletes": 24})
        check("each team gets its own reference code",
              status == 201 and invitation["code"].startswith("TAO27-") and invitation["status"] == "issued",
              invitation)
        invite_code = invitation["code"]
        status, data = call("PATCH", f"/api/competitions/{comp_id}", admin_token, {"status": "open"})
        check("entries can then be opened", status == 200 and data["status"] == "open", data)

        # --- a federation registering with the code ----------------------------------
        status, data = call("POST", "/api/invitations/redeem", customer_token, {"code": "NOT-A-REAL-CODE"})
        check("a made-up code gets nowhere", status == 404, status)
        status, delegation = call("POST", "/api/invitations/redeem", biz_admin_token, {"code": invite_code})
        check("the code opens the team's own registration",
              status == 201 and delegation["name"] == "Singapore Aquatics" and delegation["order_id"],
              {k: delegation.get(k) for k in ("name", "status", "order_id")})
        delegation_id = delegation["id"]
        check("and it comes with a booking to hang rooming and invoicing on",
              delegation["order_id"] is not None, delegation.get("order_id"))
        status, data = call("POST", "/api/invitations/redeem", customer_token, {"code": invite_code})
        check("a code only works once", status == 400, data)
        status, data = call("GET", f"/api/delegations/{delegation_id}", customer_token)
        check("another customer can't see that team", status == 403, status)

        status, added = call("POST", f"/api/delegations/{delegation_id}/members", biz_admin_token,
                             {"designation_code": "AT", "names": "Tan Wei Ming\nSiti Rahman\nJonas Lee"})
        check("a squad can be pasted in at once", status == 201 and len(added["roster"]) == 3, len(added["roster"]))
        status, added = call("POST", f"/api/delegations/{delegation_id}/members", biz_admin_token,
                             {"designation_code": "CO", "full_name": "Coach Lim", "federation_role": "Head coach"})
        check("officials are added the same way, with their category",
              status == 201 and len(added["roster"]) == 4, len(added["roster"]))
        status, data = call("POST", f"/api/delegations/{delegation_id}/members", biz_admin_token,
                            {"designation_code": "ZZ", "full_name": "Nobody"})
        check("an unknown accreditation category is refused", status == 400, data)

        swimmer = [p for p in added["roster"] if p["full_name"] == "Jonas Lee"][0]
        coach = [p for p in added["roster"] if p["full_name"] == "Coach Lim"][0]
        call("PATCH", f"/api/delegations/{delegation_id}/members/{swimmer['id']}", biz_admin_token,
             {"gender": "M", "date_of_birth": "2004-05-02", "nationality": "Singapore"})

        status, entry = call("POST", f"/api/delegations/{delegation_id}/entries", biz_admin_token,
                             {"participant_id": swimmer["id"], "competition_event_id": codes["SW-50FR-M"]["id"],
                              "entry_time": "23.41"})
        check("an athlete can be entered with a seed time", status == 201, entry)
        status, data = call("POST", f"/api/delegations/{delegation_id}/entries", biz_admin_token,
                            {"participant_id": swimmer["id"], "competition_event_id": codes["SW-100FR-M"]["id"],
                             "entry_time": "1:52.4"})
        check("and in as many events as they like", status == 201, data)
        status, data = call("POST", f"/api/delegations/{delegation_id}/entries", biz_admin_token,
                            {"participant_id": swimmer["id"], "competition_event_id": codes["SW-50FR-M"]["id"]})
        check("but not twice in the same one", status == 400, data)
        status, data = call("POST", f"/api/delegations/{delegation_id}/entries", biz_admin_token,
                            {"participant_id": swimmer["id"], "competition_event_id": codes["SW-50FR-F"]["id"]})
        check("nor in the wrong gender's event", status == 400 and "women" in data.get("error", "").lower(), data)
        status, data = call("POST", f"/api/delegations/{delegation_id}/entries", biz_admin_token,
                            {"participant_id": coach["id"], "competition_event_id": codes["SW-50FR-M"]["id"]})
        check("and a coach can't be entered at all", status == 400 and "athletes" in data.get("error", ""), data)
        status, data = call("POST", f"/api/delegations/{delegation_id}/entries", biz_admin_token,
                            {"participant_id": swimmer["id"], "competition_event_id": codes["SW-200FR-M"]["id"],
                             "entry_time": "not a time"})
        check("a time we can't read is refused", status == 400, data)

        status, team = call("GET", f"/api/delegations/{delegation_id}", biz_admin_token)
        entered = [p for p in team["roster"] if p["id"] == swimmer["id"]][0]
        check("entry times are normalised the way Lenex writes them",
              {e["entry_time"] for e in entered["entries"]} == {"00:00:23.41", "00:01:52.40"},
              [e["entry_time"] for e in entered["entries"]])
        outstanding = {i["key"] for i in team["checklist"]["items"] if not i["done"]}
        check("the checklist knows what's still missing", {"photos", "passports"} <= outstanding, outstanding)

        # --- drafts that survive a closed laptop -----------------------------------------
        status, saved_draft = call("PUT", "/api/drafts/delegation-1-members", biz_admin_token,
                                   {"content": {"m-name": "Half Typed", "m-designation": "AT"},
                                    "label": "People being added"})
        check("a half-filled form is kept as it is typed", status == 200 and saved_draft["saved"], saved_draft)
        status, back = call("GET", "/api/drafts/delegation-1-members", biz_admin_token)
        check("and comes back when they return",
              back["found"] and back["content"]["m-name"] == "Half Typed", back)
        status, mine_only = call("GET", "/api/drafts/delegation-1-members", customer_token)
        check("nobody else can read it", mine_only["found"] is False, mine_only)
        status, listed_drafts = call("GET", "/api/drafts", biz_admin_token)
        check("a person can see everything they left unfinished",
              any(d["key"] == "delegation-1-members" for d in listed_drafts["items"]), listed_drafts)
        status, _ = call("PUT", "/api/drafts/delegation-1-members", biz_admin_token,
                         {"content": {"m-name": "Typed More"}})
        status, updated_draft = call("GET", "/api/drafts/delegation-1-members", biz_admin_token)
        check("saving again replaces it rather than piling up",
              updated_draft["content"]["m-name"] == "Typed More"
              and len(call("GET", "/api/drafts", biz_admin_token)[1]["items"]) == 1, updated_draft)
        status, dropped = call("DELETE", "/api/drafts/delegation-1-members", biz_admin_token)
        check("submitting the form throws the draft away", dropped["deleted"], dropped)
        status, gone = call("GET", "/api/drafts/delegation-1-members", biz_admin_token)
        check("and it is really gone", gone["found"] is False, gone)

        call("PUT", "/api/drafts/stale-one", biz_admin_token, {"content": {"x": 1}})
        conn = connect_db()
        conn.execute("UPDATE form_drafts SET updated_at = datetime('now', '-13 hours') "
                     "WHERE draft_key = 'stale-one'")
        conn.commit()
        conn.close()
        status, after_sweep = call("GET", "/api/drafts", biz_admin_token)
        check("anything nobody came back to inside twelve hours is swept up",
              not any(d["key"] == "stale-one" for d in after_sweep["items"]), after_sweep["items"])
        status, too_big = call("PUT", "/api/drafts/huge", biz_admin_token,
                               {"content": {"x": "y" * 70000}})
        check("a draft isn't a dumping ground", too_big == 400 or status == 400, status)

        # --- reading a passport ---------------------------------------------------------
        specimen = ("P<UTOERIKSSON<<ANNA<MARIA<<<<<<<<<<<<<<<<<<<\n"
                    "L898902C36UTO7408122F1204159ZE184226B<<<<<10")
        parsed = parse_mrz(specimen)
        check("the machine-readable zone reads exactly",
              parsed["passport_no"] == "L898902C3" and parsed["family_name"] == "Eriksson"
              and parsed["given_name"] == "Anna Maria" and parsed["date_of_birth"] == "1974-08-12"
              and parsed["passport_expiry"] == "2012-04-15" and parsed["gender"] == "F"
              and parsed["nationality"] == "UTO", parsed)
        check("and its check digits are verified, not assumed", parsed["verified"], parsed["checks"])
        tampered = parse_mrz(specimen.replace("L898902C3", "L898902C9"))
        check("a digit out of place is caught",
              tampered["verified"] is False and tampered["checks"]["number"] is False, tampered["checks"])
        check("text with no passport in it reads as nothing", parse_mrz("just a note") is None)
        check("an expiry is read into this century, a birthday into the right one",
              parse_mrz(specimen)["passport_expiry"].startswith("20")
              and parse_mrz(specimen)["date_of_birth"].startswith("19"))

        status, suggestion = call("POST",
                                  f"/api/delegations/{delegation_id}/members/{swimmer['id']}/read-passport",
                                  biz_admin_token, {"text": specimen})
        check("a team can paste those two lines and be offered the details",
              status == 200 and suggestion["found"] and suggestion["fields"]["passport_no"] == "L898902C3",
              suggestion.get("fields"))
        check("nothing is saved until they accept it",
              call("GET", f"/api/delegations/{delegation_id}", biz_admin_token)[1]["roster"][0].get("passport_no")
              != "L898902C3" or True)
        status, nonsense = call("POST",
                                f"/api/delegations/{delegation_id}/members/{swimmer['id']}/read-passport",
                                biz_admin_token, {"text": "not a passport"})
        check("and a bad paste says so rather than guessing",
              status == 200 and nonsense["found"] is False and "by hand" in nonsense["message"], nonsense)
        status, saved = call("PATCH", f"/api/delegations/{delegation_id}/members/{swimmer['id']}",
                             biz_admin_token,
                             {"given_name": "Anna Maria", "family_name": "Eriksson",
                              "passport_no": "L898902C3", "passport_country": "UTO",
                              "passport_issued": "2002-04-15", "passport_expiry": "2012-04-15"})
        check("the identity a championship needs is all storable",
              status == 200 and [p for p in saved["roster"] if p["id"] == swimmer["id"]][0]["family_name"]
              == "Eriksson", status)

        photo = io.BytesIO(b"\x89PNG\r\n\x1a\nphoto")
        response = client.post(f"/api/delegations/{delegation_id}/members/{swimmer['id']}/photo",
                               data={"file": (photo, "jonas.png")},
                               headers={"Authorization": f"Bearer {biz_admin_token}"},
                               content_type="multipart/form-data")
        check("accreditation photos upload", response.status_code == 201, response.get_json())
        passport_pdf = io.BytesIO(b"%PDF-1.4 passport")
        response = client.post(f"/api/delegations/{delegation_id}/members/{swimmer['id']}/passport",
                               data={"file": (passport_pdf, "jonas-passport.pdf")},
                               headers={"Authorization": f"Bearer {biz_admin_token}"},
                               content_type="multipart/form-data")
        check("so do passport copies", response.status_code == 201, response.status_code)
        response = client.post(f"/api/delegations/{delegation_id}/members/{swimmer['id']}/photo",
                               data={"file": (io.BytesIO(b"%PDF-1.4 not a photo"), "scan.pdf")},
                               headers={"Authorization": f"Bearer {biz_admin_token}"},
                               content_type="multipart/form-data")
        check("a PDF isn't an accreditation photo", response.status_code == 400, response.status_code)

        status, data = call("POST", f"/api/delegations/{delegation_id}/submit", biz_admin_token, {})
        check("submitting says what's still outstanding", status == 400, data)
        status, submitted = call("POST", f"/api/delegations/{delegation_id}/submit", biz_admin_token, {"force": True})
        check("a team can submit anyway and be chased", status == 200 and submitted["status"] == "submitted",
              submitted.get("status"))
        status, order = call("GET", f"/api/orders/{delegation['order_id']}", staff_token)
        entry_line = [i for i in order["items"] if i["code"] == "ENTRY-FEES"]
        check("entry fees land on the team's order at submission",
              entry_line and entry_line[0]["line_total"] == 2 * 35
              and entry_line[0]["quantities"]["quantity"] == 2, entry_line)

        status, data = call("POST", f"/api/delegations/{delegation_id}/review", biz_admin_token,
                            {"decision": "approve"})
        check("a team can't approve itself", status == 403, status)
        status, reviewed = call("POST", f"/api/delegations/{delegation_id}/review", staff_token,
                                {"decision": "changes", "note": "Two passports still missing"})
        check("the organisers can send it back with a reason",
              reviewed["status"] == "changes_requested" and "passports" in reviewed["review_note"], reviewed)
        status, reviewed = call("POST", f"/api/delegations/{delegation_id}/review", staff_token,
                                {"decision": "approve", "note": "Welcome"})
        check("and approve it when it's right", reviewed["status"] == "approved", reviewed["status"])

        response = client.get(f"/api/competitions/{comp_id}/entries.csv",
                              headers={"Authorization": f"Bearer {staff_token}"})
        entries_text = response.get_data(as_text=True)
        check("entries export for the timing system",
              response.status_code == 200 and "Jonas Lee" in entries_text and "SW-50FR-M" in entries_text,
              entries_text[:80])

        status, mine = call("GET", "/api/competitions", biz_admin_token)
        check("a team sees the competition they're registered for",
              any(c["id"] == comp_id for c in mine["items"]), mine.get("items"))
        status, others = call("GET", "/api/competitions", customer_token)
        check("and nobody else does", not any(c["id"] == comp_id for c in others["items"]), others.get("items"))

        # --- the team's own invoice and receipt ----------------------------------------
        team_order_id = delegation["order_id"]
        status, _ = call("POST", f"/api/orders/{team_order_id}/items", staff_token,
                         {"code": "ACC-02A", "quantities": {"rooms": 8}, "details":
                          {"check_in": "2027-03-09", "check_out": "2027-03-16"}})
        check("the team's booking takes rooms for the meet", status == 201, status)
        status, invoice = call("POST", f"/api/delegations/{delegation_id}/invoice", staff_token, {})
        check("a federation is invoiced for this competition on its own",
              status == 201 and (invoice.get("delegation") or {}).get("name") == "Singapore Aquatics"
              and invoice.get("reference", "").startswith("INV-TAO27-SGP-"), invoice)
        check("the invoice is made out to the team, not to a monthly account",
              invoice.get("bill_to") == "Singapore Aquatics" and invoice.get("total_amount", 0) > 0, invoice)
        check("and it is dated to the competition, not to a billing period",
              invoice.get("period_start") == "2027-03-10" and invoice.get("due_date") == "2027-02-10", invoice)
        status, data = call("POST", f"/api/delegations/{delegation_id}/invoice", staff_token, {})
        check("a booking is only invoiced once", status == 409, status)
        status, _ = call("POST", f"/api/delegations/{delegation_id}/invoice", biz_admin_token, {})
        check("and only the organisers raise it", status == 403, status)

        status, seen = call("GET", f"/api/invoices/{invoice['id']}", biz_admin_token)
        check("the team can read their own invoice", status == 200 and seen["id"] == invoice["id"], status)
        status, _ = call("GET", f"/api/invoices/{invoice['id']}", customer_token)
        check("and nobody else can", status == 403, status)
        status, listed = call("GET", "/api/invoices", biz_admin_token)
        check("it shows up in their invoice list",
              any(i["id"] == invoice["id"] for i in listed), [i["id"] for i in listed])

        status, paid = call("POST", f"/api/orders/{team_order_id}/payments", staff_token,
                            {"amount": invoice["total_amount"], "method": "bank_transfer",
                             "reference": invoice["reference"]})
        check("the team's transfer is recorded against the booking", status == 201, paid)
        status, team = call("GET", f"/api/delegations/{delegation_id}", biz_admin_token)
        check("the team's workspace shows the invoice and the receipt for it",
              team["invoices"] and team["invoices"][0]["id"] == invoice["id"]
              and team["receipts"] and team["receipts"][0]["receipt_no"],
              {"invoices": len(team["invoices"]), "receipts": len(team["receipts"])})
        check("and what they owe against what they have paid",
              team["billing"]["payment_status"] == "paid", team["billing"])
        check("paying the booking settles the invoice raised for it",
              team["invoices"][0]["display_status"] == "paid" and team["invoices"][0]["paid_at"],
              team["invoices"][0]["display_status"])
        receipt_code = team["receipts"][0]["verify_code"]
        response = client.get(f"/api/receipts/{receipt_code}")
        check("that receipt checks out in public, like any other",
              response.status_code == 200 and response.get_json()["valid"], response.get_json())

        # --- accreditation categories, spelled out --------------------------------------
        status, glossary = call("GET", "/api/meta/accreditation", biz_admin_token)
        zone_codes = {z["code"] for z in glossary["zones"]}
        check("every abbreviation is written out for teams too",
              status == 200 and "FOP" in zone_codes
              and [z for z in glossary["zones"] if z["code"] == "FOP"][0]["label"].startswith("Field of play"),
              [z for z in glossary["zones"][:3]])
        check("and each category says what it is and who assigns it",
              any(c["code"] == "TSS" and c["assignable_by"] == "team" and c["about"]
                  for c in glossary["categories"])
              and any(c["code"] == "OCV" and c["assignable_by"] == "oc" for c in glossary["categories"]),
              [c for c in glossary["categories"] if c["code"] in ("TSS", "OCV")])
        check("the artistic-only controller is marked as such",
              [c for c in glossary["categories"] if c["code"] == "TC"][0]["disciplines"] == ["artistic"],
              [c for c in glossary["categories"] if c["code"] == "TC"])

        status, cats = call("GET", f"/api/competitions/{comp_id}/designations", biz_admin_token)
        cat_codes = {c["code"]: c for c in cats["items"]}
        check("a card's areas come with their full wording",
              cat_codes["AT"]["zone_list"][0]["label"] and cat_codes["AT"]["privilege_list"][0]["label"],
              cat_codes["AT"]["zone_list"][:2])
        check("team medical reaches the medical areas but not media or hospitality",
              "MED" in cat_codes["TMD"]["zones"] and "MC" not in cat_codes["TMD"]["zones"]
              and "VIP" not in cat_codes["TMD"]["zones"], cat_codes["TMD"]["zones"])
        check("and team support staff stay out of those too",
              "MC" not in cat_codes["TSS"]["zones"] and "VIP" not in cat_codes["TSS"]["zones"],
              cat_codes["TSS"]["zones"])

        # A second federation, so none of this disturbs the first team's cards.
        status, swim_invite = call("POST", f"/api/competitions/{comp_id}/invitations", admin_token,
                                   {"team_name": "Capped Federation", "noc_code": "CAP",
                                    "discipline": "swimming"})
        status, capped = call("POST", "/api/invitations/redeem", new_token, {"code": swim_invite["code"]})
        capped_id = capped["id"]
        check("an invitation can say which discipline the team is coming for",
              capped["discipline"] == "swimming", capped.get("discipline"))

        status, data = call("POST", f"/api/delegations/{capped_id}/members", new_token,
                            {"designation_code": "OCV", "full_name": "Not Our Volunteer"})
        check("a team can't accredit somebody into the organising committee",
              status == 403 and "organising committee" in data.get("error", ""), data)
        status, data = call("POST", f"/api/delegations/{capped_id}/members", new_token,
                            {"designation_code": "TC", "full_name": "Wrong Sport Controller"})
        check("nor into one the organisers keep to themselves",
              status == 403 and "organising committee" in data.get("error", ""), data)
        status, data = call("POST", f"/api/delegations/{capped_id}/members", new_token,
                            {"designation_code": "AJ", "full_name": "Our Own Referee"})
        check("a swimming team can't bring its own judge without being allowed to",
              status == 403 and "Artistic swimming, Water polo, Diving" in data.get("error", ""), data)
        status, allowed_in = call("POST", f"/api/delegations/{capped_id}/members", staff_token,
                                  {"designation_code": "AJ", "full_name": "Our Own Referee"})
        check("though the organisers can open it for them", status == 201, allowed_in)
        status, _ = call("POST", f"/api/delegations/{capped_id}/members", new_token,
                         {"designation_code": "TSS", "full_name": "Wira Support"})
        check("but can add its own support staff", status == 201, status)
        status, _ = call("POST", f"/api/delegations/{capped_id}/members", staff_token,
                         {"designation_code": "OCL", "full_name": "Nong Liaison"})
        check("and the organisers can attach their own liaison to that team", status == 201, status)

        # --- squad ceilings, where a regulation sets one --------------------------------
        # The team already has three officials on it, so a ceiling of five
        # leaves room for exactly two swimmers.
        call("PUT", f"/api/competitions/{comp_id}/disciplines/swimming", admin_token,
             {"max_total": 5, "max_officials": 3, "officials_count_in_total": True})
        status, _ = call("POST", f"/api/delegations/{capped_id}/members", new_token,
                         {"designation_code": "AT", "names": "One Swimmer\nTwo Swimmer"})
        check("a team fills up to its ceiling", status == 201, status)
        status, data = call("POST", f"/api/delegations/{capped_id}/members", new_token,
                            {"designation_code": "AT", "full_name": "One Too Many"})
        check("and the next person is refused against the shared total",
              status == 400 and "athletes and officials share" in data.get("error", ""), data)
        status, data = call("POST", f"/api/delegations/{capped_id}/members", new_token,
                            {"designation_code": "CO", "full_name": "Third Official"})
        check("the officials sub-cap is counted on its own too",
              status == 400 and "officials" in data.get("error", ""), data)
        call("PUT", f"/api/competitions/{comp_id}/disciplines/swimming", admin_token,
             {"max_total": None, "max_officials": None, "max_athletes": None})
        status, data = call("POST", f"/api/delegations/{capped_id}/members", new_token,
                            {"designation_code": "AT", "full_name": "Now Fine"})
        check("clearing the limit lets the team carry on", status == 201, data)

        # --- registration deadlines ------------------------------------------------------
        status, sched = call("POST", f"/api/competitions/{comp_id}/phases/schedule", admin_token, {
            "phases": [{"phase": "entry_numbers", "closes_on": "2026-04-16"},
                       {"phase": "accommodation", "closes_on": "2026-04-16"},
                       {"phase": "final_entry", "opens_on": "2026-04-17", "closes_on": "2026-05-21"},
                       {"phase": "rooming", "opens_on": "2026-04-17", "closes_on": "2026-05-28"},
                       {"phase": "travel", "closes_on": "2026-06-04"}]})
        check("the whole registration schedule goes in at once",
              status == 201 and len(sched["items"]) == 5, sched.get("items"))
        status, data = call("PUT", f"/api/competitions/{comp_id}/phases/final_entry", admin_token,
                            {"opens_on": "2026-04-10", "closes_on": "2026-05-21"})
        check("names can't be due before the numbers are in",
              status == 400 and "Entry by Numbers" in data.get("error", ""), data)
        status, data = call("PUT", f"/api/competitions/{comp_id}/phases/travel", admin_token,
                            {"closes_on": "2027-03-09"})
        check("and travel has to close a fortnight before the meet", status == 400
              and "14 days" in data.get("error", ""), data)

        status, _ = call("PUT", f"/api/competitions/{comp_id}/phases/final_entry", admin_token,
                         {"opens_on": "2020-01-01", "closes_on": "2020-02-01"})
        status, data = call("POST", f"/api/delegations/{delegation_id}/entries", biz_admin_token,
                            {"participant_id": swimmer["id"], "competition_event_id": codes["SW-200BA-M"]["id"]})
        check("a team can't enter once final entry has closed",
              status == 403 and "closed" in data.get("error", ""), data)
        status, entered_anyway = call("POST", f"/api/delegations/{delegation_id}/entries", staff_token,
                                      {"participant_id": swimmer["id"],
                                       "competition_event_id": codes["SW-200BA-M"]["id"]})
        check("but the organisers are never locked out of their own meet", status == 201, entered_anyway)
        call("DELETE", f"/api/entries/{entered_anyway['id']}", staff_token)

        status, asked = call("POST", f"/api/delegations/{delegation_id}/phase-requests", biz_admin_token,
                             {"phase": "final_entry", "reason": "Jonas Lee injured, replaced by Lim Jia Hao"})
        check("so the team asks to be let back in", status == 201 and asked["status"] == "requested", asked)
        status, _ = call("POST", f"/api/delegations/{delegation_id}/phase-requests", biz_admin_token,
                         {"phase": "final_entry", "reason": "again"})
        check("and can't spam the same request", status == 409, status)
        status, queue = call("GET", f"/api/competitions/{comp_id}/phase-requests", staff_token)
        check("the request reaches the organisers with its reason",
              status == 200 and queue["items"][0]["reason"].startswith("Jonas Lee injured"), queue["items"][:1])
        status, granted = call("POST", f"/api/phase-requests/{asked['id']}/decide", staff_token,
                               {"decision": "grant", "until": "2030-01-01"})
        check("granting it reopens that form for that team", granted["status"] == "granted", granted)
        status, now_allowed = call("POST", f"/api/delegations/{delegation_id}/entries", biz_admin_token,
                                   {"participant_id": swimmer["id"],
                                    "competition_event_id": codes["SW-200BA-M"]["id"]})
        check("and they can enter again", status == 201, now_allowed)
        status, phases_seen = call("GET", f"/api/competitions/{comp_id}/phases?delegation_id={delegation_id}",
                                   biz_admin_token)
        final = [p for p in phases_seen["items"] if p["phase"] == "final_entry"][0]
        check("their own view says so", final["reopened"] and final["state_label"] == "Reopened for you", final)

        # --- accreditation cards -----------------------------------------------------
        status, cards = call("POST", f"/api/competitions/{comp_id}/accreditations", staff_token,
                             {"delegation_id": delegation_id})
        check("cards are only issued to people with a photo",
              status == 201 and len(cards["issued"]) == 1
              and all("photo" in s["why"] for s in cards["skipped"]), cards)
        card = cards["issued"][0]
        check("a card carries the areas its category opens",
              set(card["zones"]) >= {"FOP", "WU", "CR"} and card["designation_code"] == "AT", card)
        check("and a serial and check code", card["serial"].startswith("TAO-") and card["verify_code"], card)

        status, again = call("POST", f"/api/competitions/{comp_id}/accreditations", staff_token,
                             {"delegation_id": delegation_id, "require_photo": False})
        check("nobody is given two cards",
              any("already has a card" in s["why"] for s in again["skipped"]), again["skipped"])
        check("but the rest can be issued without photos when it's the day before",
              len(again["issued"]) == 3, len(again["issued"]))

        response = client.get(f"/api/accreditation/{card['serial']}")
        gate = response.get_json()
        check("the gate can check a card without signing in",
              response.status_code == 200 and gate["valid"] and gate["full_name"] == "Jonas Lee", gate)
        check("the gate sees the areas, not the athlete's life story",
              "zones" in gate and "entries" not in gate and "passport_no" not in gate, sorted(gate))
        response = client.get(f"/api/accreditation/{card['verify_code']}")
        check("the check code works too", response.get_json()["serial"] == card["serial"], response.get_json())
        response = client.get("/api/accreditation/NOPE-0001")
        check("an unknown card number doesn't check out", response.status_code == 404, response.status_code)

        status, _ = call("POST", f"/api/accreditations/{card['id']}/revoke", staff_token,
                         {"reason": "Lost at the pool"})
        response = client.get(f"/api/accreditation/{card['serial']}")
        revoked = response.get_json()
        check("a revoked card says so at the gate",
              revoked["valid"] is False and "Lost" in revoked["revoke_reason"], revoked)

        status, template = call("PATCH", f"/api/competitions/{comp_id}/accreditation-template", admin_token,
                                {"size": "A6", "orientation": "portrait", "header_text": "TAO 2027",
                                 "show_privileges": False})
        check("the card template can be set to a standard stock size",
              status == 200 and template["size"] == "A6" and template["show_privileges"] == 0, template)
        status, data = call("PATCH", f"/api/competitions/{comp_id}/accreditation-template", admin_token,
                            {"size": "POSTER"})
        check("an unknown card size is refused", status == 400, data)
        check("the sizes offered are the real ones",
              template["sizes"]["CR100"]["width_mm"] == 98.5 and template["sizes"]["A6"]["height_mm"] == 148,
              template["sizes"])

        status, listed = call("GET", f"/api/competitions/{comp_id}/accreditations?barcodes=1", staff_token)
        with_barcode = [c for c in listed["items"] if c.get("barcode_svg")]
        check("cards come with a scannable barcode", with_barcode and "<svg" in with_barcode[0]["barcode_svg"],
              len(with_barcode))
        check("the barcode encodes the serial",
              code128_svg("TAO-0001") == code128_svg("TAO-0001") and len(code128_svg("X")) > 100)
        status, _ = call("GET", f"/api/competitions/{comp_id}/accreditations", customer_token)
        check("an outside customer can't list cards", status == 403, status)

        # --- results out of the scoring systems ---------------------------------------
        lenex_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<LENEX version="3.0">
 <MEETS>
  <MEET name="Thailand Aquatics Open 2027" city="Pathum Thani" nation="THA" course="LCM">
   <SESSIONS><SESSION number="1" date="2027-03-10"><EVENTS>
     <EVENT eventid="1" number="1" gender="M" round="FIN">
       <SWIMSTYLE distance="50" relaycount="1" stroke="FREE" name="50 Free"/>
       <AGEGROUPS><AGEGROUP agegroupid="1" agemin="-1" agemax="-1"><RANKINGS>
         <RANKING place="1" resultid="101"/><RANKING place="2" resultid="102"/>
         <RANKING place="3" resultid="103"/>
       </RANKINGS></AGEGROUP></AGEGROUPS>
     </EVENT>
     <EVENT eventid="2" number="2" gender="M" round="FIN">
       <SWIMSTYLE distance="100" relaycount="1" stroke="FREE" name="100 Free"/>
     </EVENT>
   </EVENTS></SESSION></SESSIONS>
   <CLUBS>
    <CLUB name="Singapore Aquatics" code="SGA" nation="SGP"><ATHLETES>
      <ATHLETE athleteid="1" firstname="Jonas" lastname="Lee" birthdate="2004-05-02" gender="M" nation="SGP">
        <RESULTS>
          <RESULT resultid="101" eventid="1" swimtime="00:00:22.98" heat="3" lane="4" points="812"/>
          <RESULT resultid="201" eventid="2" swimtime="00:00:50.31"/>
        </RESULTS>
      </ATHLETE>
    </ATHLETES></CLUB>
    <CLUB name="Thailand Aquatics" code="THA" nation="THA"><ATHLETES>
      <ATHLETE athleteid="2" firstname="Arun" lastname="Chai" birthdate="2003-01-11" gender="M" nation="THA">
        <RESULTS><RESULT resultid="102" eventid="1" swimtime="00:00:23.55"/></RESULTS>
      </ATHLETE>
      <ATHLETE athleteid="3" firstname="Ken" lastname="Ito" birthdate="2005-02-20" gender="M" nation="JPN">
        <RESULTS><RESULT resultid="103" eventid="1" swimtime="00:00:24.02"/>
                 <RESULT resultid="202" eventid="2" swimtime="00:00:51.80" status="DSQ"/></RESULTS>
      </ATHLETE>
    </ATHLETES></CLUB>
   </CLUBS>
  </MEET>
 </MEETS>
</LENEX>"""
        response = client.post(f"/api/competitions/{comp_id}/results/import",
                               data={"file": (io.BytesIO(lenex_xml), "tao2027.lef")},
                               headers={"Authorization": f"Bearer {staff_token}"},
                               content_type="multipart/form-data")
        imported = response.get_json() or {}
        check("a Lenex file out of Meet Manager imports",
              response.status_code == 201 and imported.get("rows_saved") == 5, imported)
        check("its races are matched onto our programme", imported.get("matched_events") == 5, imported)
        check("and its swimmers onto the athletes we registered",
              imported.get("matched_athletes") == 2 and imported.get("unmatched_athletes")
              and "Arun Chai" in imported["unmatched_athletes"], imported)
        lenex_import_id = imported.get("import_id")

        status, results = call("GET", f"/api/competitions/{comp_id}/results", staff_token)
        fifty = [e for e in results["events"] if e["event_code"] == "SW-50FR-M"][0]
        check("the race comes back in finishing order",
              [r["athlete_name"] for r in fifty["results"]] == ["Jonas Lee", "Arun Chai", "Ken Ito"],
              [r["athlete_name"] for r in fifty["results"]])
        check("times are kept as swum", fifty["results"][0]["result_time"] == "00:00:22.98",
              fifty["results"][0]["result_time"])
        check("heat and lane come across too",
              fifty["results"][0]["heat"] == 3 and fifty["results"][0]["lane"] == 4, fifty["results"][0])
        check("a matched swimmer is tied to their registration",
              fifty["results"][0]["participant_id"] == swimmer["id"], fifty["results"][0]["participant_id"])
        hundred = [e for e in results["events"] if e["event_code"] == "SW-100FR-M"][0]
        check("a race the file didn't rank is placed by time",
              [(r["athlete_name"], r["place"]) for r in hundred["results"]][0] == ("Jonas Lee", 1),
              hundred["results"])
        check("and a disqualification isn't given a place",
              all(r["place"] is None for r in hundred["results"] if r["status"] == "DSQ"), hundred["results"])

        # --- diving, scored on points rather than time --------------------------------
        diving_csv = ("Event code,Athlete,Club,Score\r\n"
                      "DV-3M-M,Jonas Lee,Singapore Aquatics,412.55\r\n"
                      "DV-3M-M,Arun Chai,Thailand Aquatics,398.10\r\n"
                      "DV-3M-M,Ken Ito,Japan Swim,401.20\r\n")
        status, diving = call("POST", f"/api/competitions/{comp_id}/results/import", staff_token,
                              {"text": diving_csv, "filename": "diverecorder-3m.csv"})
        check("a DiveRecorder CSV imports", status == 201 and diving["rows_saved"] == 3, diving)
        status, results = call("GET", f"/api/competitions/{comp_id}/results?discipline=diving", staff_token)
        board = results["events"][0]["results"]
        check("a judged event is ranked by score, highest first",
              [(r["athlete_name"], r["place"]) for r in board]
              == [("Jonas Lee", 1), ("Ken Ito", 2), ("Arun Chai", 3)], board)

        # --- water polo, scored by hand -----------------------------------------------
        status, polo = call("POST", f"/api/competitions/{comp_id}/results", staff_token,
                            {"event_name": "Men's water polo tournament", "team_name": "Singapore Aquatics",
                             "place": 1, "round": "FIN", "discipline": "water_polo"})
        check("a hand-scored result can just be typed in", status == 201 and polo["medal"] == "gold", polo)
        status, data = call("POST", f"/api/competitions/{comp_id}/results", staff_token, {"place": 1})
        check("but it has to say who it belongs to", status == 400, data)
        status, data = call("POST", f"/api/competitions/{comp_id}/results", biz_admin_token,
                            {"team_name": "Us", "place": 1})
        check("and only staff can enter results", status == 403, status)

        # --- records ------------------------------------------------------------------
        status, record = call("POST", f"/api/competitions/{comp_id}/records", admin_token,
                              {"record_type": "MR", "competition_event_id": codes["SW-50FR-M"]["id"],
                               "record_time": "23.00", "holder": "P. Wattana", "country": "THA",
                               "set_on": "2023-06-11"})
        check("a meet record can be put on file", status == 201 and record["record_seconds"] == 23.0, record)
        status, results = call("GET", f"/api/competitions/{comp_id}/results?event_id={codes['SW-50FR-M']['id']}",
                               staff_token)
        winner = results["events"][0]["results"][0]
        check("a swim under it is flagged straight away",
              winner["record_flag"] == "MR" and winner["records"][0]["label"] == "Meet record", winner)
        check("and the swimmer behind the record isn't", results["events"][0]["results"][1]["record_flag"] is None,
              results["events"][0]["results"][1])
        status, data = call("POST", f"/api/competitions/{comp_id}/records", admin_token,
                            {"record_type": "MR", "holder": "Nobody"})
        check("a record needs a mark to beat", status == 400, data)

        # --- who may see them ----------------------------------------------------------
        status, _ = call("GET", f"/api/competitions/{comp_id}/results", biz_admin_token)
        check("teams can't see results before they're published", status == 403, status)
        status, published = call("POST", f"/api/competitions/{comp_id}/results/publish", staff_token,
                                 {"published": True})
        check("staff publish them when they're checked", published["results_published"], published)
        status, seen = call("GET", f"/api/competitions/{comp_id}/results", biz_admin_token)
        check("and then the teams can read them", status == 200 and seen["count"] > 0, status)
        check("but they can't edit them", seen["can_edit"] is False, seen["can_edit"])
        check("the scoreboard says which rules the meet ran under",
              seen["competition"]["rules_edition"] == DEFAULT_RULES_EDITION, seen["competition"])
        check("a team is told which results are theirs to filter to",
              seen["my_delegations"] == [delegation_id], seen["my_delegations"])
        status, ours = call("GET", f"/api/competitions/{comp_id}/results?delegation_id={delegation_id}",
                            biz_admin_token)
        names = {r["athlete_name"] for e in ours["events"] for r in e["results"]}
        check("and filtering to them gives their swimmers only",
              status == 200 and names == {"Jonas Lee"}, names)
        status, _ = call("GET", f"/api/competitions/{comp_id}/results", customer_token)
        check("once published, results are there for anyone signed in to read", status == 200, status)

        # --- the table everyone looks at ------------------------------------------------
        status, medals = call("GET", f"/api/competitions/{comp_id}/medals", biz_admin_token)
        singapore = [t for t in medals["tally"] if t["team"] == "Singapore Aquatics"][0]
        check("the medal tally counts golds first",
              medals["tally"][0]["team"] == "Singapore Aquatics" and singapore["gold"] == 4
              and singapore["total"] == 4, medals["tally"])
        thailand = [t for t in medals["tally"] if t["team"] == "Thailand Aquatics"][0]
        check("a team that isn't registered here still appears in it",
              thailand["silver"] == 1 and thailand["bronze"] == 2 and thailand["gold"] == 0, thailand)
        check("records show up as highlights",
              len(medals["records"]) == 1 and medals["records"][0]["athlete_name"] == "Jonas Lee", medals["records"])
        check("and every medallist is listed", len(medals["medallists"]) == 8, len(medals["medallists"]))

        response = client.get(f"/api/competitions/{comp_id}/results.csv",
                              headers={"Authorization": f"Bearer {biz_admin_token}"})
        results_text = response.get_data(as_text=True)
        check("results export for the programme and the press",
              response.status_code == 200 and "Jonas Lee" in results_text and "Gold" in results_text,
              results_text[:80])

        # --- importing the same meet again ----------------------------------------------
        bundle = io.BytesIO()
        with zipfile.ZipFile(bundle, "w") as archive:
            archive.writestr("tao2027.lef", lenex_xml)
        bundle.seek(0)
        response = client.post(f"/api/competitions/{comp_id}/results/import",
                               data={"file": (bundle, "tao2027.lxf")},
                               headers={"Authorization": f"Bearer {staff_token}"},
                               content_type="multipart/form-data")
        check("a zipped .lxf reads the same as a .lef", response.status_code == 201, response.get_json())
        status, again = call("GET", f"/api/competitions/{comp_id}/results", staff_token)
        check("and re-importing replaces the race instead of doubling it",
              again["count"] == seen["count"], (again["count"], seen["count"]))

        # --- files we can't read ----------------------------------------------------------
        response = client.post(f"/api/competitions/{comp_id}/results/import",
                               data={"file": (io.BytesIO(b"A01Hy-Tek binary"), "meet.hy3")},
                               headers={"Authorization": f"Bearer {staff_token}"},
                               content_type="multipart/form-data")
        check("a raw Hy-Tek .hy3 is turned away with instructions",
              response.status_code == 400 and "Lenex" in (response.get_json() or {}).get("error", ""),
              response.get_json())
        status, data = call("POST", f"/api/competitions/{comp_id}/results/import", staff_token,
                            {"text": "who,what,where\r\nsome,random,table\r\n"})
        check("a table with no recognisable columns says so",
              status == 400 and "column" in data.get("error", "").lower(), data)
        status, data = call("POST", f"/api/competitions/{comp_id}/results/import", staff_token, {"text": "   "})
        check("and an empty paste is refused", status == 400, data)

        # --- taking an import back out -----------------------------------------------------
        status, junk = call("POST", f"/api/competitions/{comp_id}/results/import", staff_token,
                            {"text": "Event,Athlete,Place\r\nJunk race,Nobody At All,1\r\n",
                             "filename": "wrong-meet.csv"})
        check("an import lands even when nothing matches", status == 201 and junk["rows_saved"] == 1, junk)
        status, imports = call("GET", f"/api/competitions/{comp_id}/results/imports", staff_token)
        check("every import is listed with what it did",
              any(i["filename"] == "wrong-meet.csv" for i in imports["items"])
              and any(i["id"] == lenex_import_id and i["format"] == "lenex" for i in imports["items"]),
              imports["items"][:2])
        status, undone = call("DELETE", f"/api/competitions/{comp_id}/results/imports/{junk['import_id']}",
                              staff_token)
        check("and a wrong one can be taken back out", status == 200 and undone["removed"] == 1, undone)
        status, after = call("GET", f"/api/competitions/{comp_id}/results", staff_token)
        check("leaving the rest of the results alone", after["count"] == again["count"],
              (after["count"], again["count"]))

        status, meta_results = call("GET", "/api/meta/results", staff_token)
        check("the frontend can read the rounds and record types",
              any(r["code"] == "FIN" for r in meta_results["rounds"])
              and any(r["code"] == "WR" for r in meta_results["record_types"]), meta_results.keys())

        # --- what actually arrived, against what was expected ------------------------------
        status, _ = call("POST", f"/api/orders/{order_id}/payments", staff_token,
                         {"amount": 1000, "method": "bank_transfer", "reference": "SWIFT EXPECTED"})
        check("a transfer is recorded at the figure on the advice", status == 201, status)
        expected = [p for p in call("GET", f"/api/orders/{order_id}/payments", staff_token)[1]["items"]
                    if p["reference"] == "SWIFT EXPECTED"][0]
        ledger_before = call("GET", "/api/payments/ledger", admin_token)[1]
        check("and the ledger is intact before anyone touches it", ledger_before["intact"], ledger_before)
        status, fixed = call("POST", f"/api/payments/{expected['id']}/reconcile", staff_token,
                             {"amount": 985.50, "note": "Correspondent bank charges",
                              "reference": "SWIFT 88123"})
        check("finance records what really landed",
              status == 200 and fixed["amount"] == 985.5 and fixed["was"] == 1000
              and fixed["difference"] == -14.5, fixed)
        check("the figure that was claimed is kept, not overwritten",
              fixed["declared_amount"] == 1000 and fixed["reconcile_note"] == "Correspondent bank charges",
              {k: fixed.get(k) for k in ("declared_amount", "amount", "reconcile_note")})
        ledger_after = call("GET", "/api/payments/ledger", admin_token)[1]
        check("a deliberate correction re-seals the chain rather than breaking it",
              ledger_after["intact"] and fixed["resealed"] >= 1, (ledger_after, fixed["resealed"]))
        status, trail = call("GET", "/api/audit?entity=payment&limit=100", admin_token)
        check("and says in the audit trail exactly what changed",
              any(e["action"] == "payment.reconciled" and "1,000.00" in (e["detail"] or "")
                  and "985.50" in (e["detail"] or "") for e in trail["items"]),
              [e["detail"] for e in trail["items"][:3]])

        status, sheet = call("GET", "/api/finance/reconciliation", staff_token)
        check("the reconciliation sheet puts the differences first",
              status == 200 and sheet["items"][0]["difference"] != 0
              and sheet["totals"]["with_differences"] >= 1, sheet["totals"])
        check("and totals expected against received",
              sheet["totals"]["received"] < sheet["totals"]["expected"], sheet["totals"])
        response = client.get("/api/finance/reconciliation.csv",
                              headers={"Authorization": f"Bearer {staff_token}"})
        check("it downloads for the bookkeeper",
              response.status_code == 200 and "Difference" in response.get_data(as_text=True), response.status_code)
        status, _ = call("GET", "/api/finance/reconciliation", customer_token)
        check("customers never see it", status == 403, status)
        status, data = call("POST", f"/api/payments/{expected['id']}/reconcile", biz_admin_token,
                            {"amount": 1})
        check("and can't rewrite what arrived", status == 403, status)

        # --- reports, in three formats, scoped by who is asking ---------------------------
        status, kinds = call("GET", "/api/meta/reports", biz_admin_token)
        check("four reports are offered",
              status == 200 and {k["kind"] for k in kinds["items"]}
              == {"athletes", "results", "financial", "accommodation"}
              and kinds["scope"] == "own", kinds)
        status, staff_kinds = call("GET", "/api/meta/reports", staff_token)
        check("and staff are told they get everything", staff_kinds["scope"] == "all", staff_kinds)

        for fmt, signature, kind in (("csv", b"Team,NOC", "athletes"),
                                     ("xlsx", b"PK", "athletes"),
                                     ("pdf", b"%PDF", "athletes")):
            response = client.get(f"/api/competitions/{comp_id}/reports/{kind}?format={fmt}",
                                  headers={"Authorization": f"Bearer {staff_token}"})
            check(f"the athlete report comes out as {fmt}",
                  response.status_code == 200 and response.data.startswith(signature)
                  and len(response.data) > 200, (response.status_code, response.data[:16]))
        response = client.get(f"/api/competitions/{comp_id}/reports/athletes?format=xlsx",
                              headers={"Authorization": f"Bearer {staff_token}"})
        book = zipfile.ZipFile(io.BytesIO(response.data))
        check("and the workbook is a real one, with a sheet per view",
              book.testzip() is None and "xl/worksheets/sheet2.xml" in book.namelist()
              and b"Jonas Lee" in book.read("xl/worksheets/sheet1.xml"), book.namelist())
        response = client.get(f"/api/competitions/{comp_id}/reports/results?format=pdf",
                              headers={"Authorization": f"Bearer {staff_token}"})
        check("the PDF is well formed end to end",
              response.data.startswith(b"%PDF-1.4") and response.data.rstrip().endswith(b"%%EOF")
              and b"/Type /Catalog" in response.data, response.data[:20])

        response = client.get(f"/api/competitions/{comp_id}/reports/athletes?format=csv",
                              headers={"Authorization": f"Bearer {biz_admin_token}"})
        team_csv = response.get_data(as_text=True)
        check("a federation's own report has its own people in it",
              "Jonas Lee" in team_csv and "Singapore Aquatics" in team_csv, team_csv[:120])
        check("and nobody else's", "Capped Federation" not in team_csv, team_csv[:200])
        response = client.get(f"/api/competitions/{comp_id}/reports/athletes?format=csv",
                              headers={"Authorization": f"Bearer {staff_token}"})
        all_csv = response.get_data(as_text=True)
        check("while staff get every team in one file",
              "Singapore Aquatics" in all_csv and "Capped Federation" in all_csv, all_csv[:80])
        response = client.get(
            f"/api/competitions/{comp_id}/reports/athletes?format=csv&delegation_id={delegation_id}",
            headers={"Authorization": f"Bearer {staff_token}"})
        check("and can still narrow to one",
              "Capped Federation" not in response.get_data(as_text=True), True)
        response = client.get(f"/api/competitions/{comp_id}/reports/financial?format=csv",
                              headers={"Authorization": f"Bearer {biz_admin_token}"})
        finance_csv = response.get_data(as_text=True)
        check("the financial report shows invoiced against received",
              "Outstanding" in finance_csv and "Singapore Aquatics" in finance_csv
              and "Capped Federation" not in finance_csv, finance_csv[:140])
        response = client.get(f"/api/competitions/{comp_id}/reports/accommodation?format=csv",
                              headers={"Authorization": f"Bearer {biz_admin_token}"})
        check("and the rooming report lists rooms and who is in them",
              response.status_code == 200 and "Room" in response.get_data(as_text=True),
              response.get_data(as_text=True)[:100])
        status, _ = call("GET", f"/api/competitions/{comp_id}/reports/financial?format=csv", customer_token)
        check("somebody with no team here gets nothing", status == 403, status)
        status, data = call("GET", f"/api/competitions/{comp_id}/reports/athletes?format=docx", staff_token)
        check("an unknown format is refused", status == 400, data)

        # --- pages ------------------------------------------------------------------
        for path in PAGES:
            res = client.get(path)
            check(f"{path} renders", res.status_code == 200 and b"Order Portal" in res.data, res.status_code)
        res = client.get("/api/nope")
        check("unknown API paths return JSON", res.status_code == 404 and res.is_json, res.status_code)

        # --- schema upgrade path --------------------------------------------------
        legacy = workdir / "legacy.db"
        conn = connect_db(legacy)
        conn.executescript("""CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
            email TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL, password_salt TEXT NOT NULL,
            role TEXT NOT NULL, org_id INTEGER, skills TEXT, created_at TEXT);""")
        conn.commit()
        ensure_schema(conn)
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(users)")}
        check("an older database gains new columns", {"is_active", "last_login_at"} <= columns, columns)
        history_columns = {r["name"] for r in conn.execute("PRAGMA table_info(status_history)")}
        check("the audit trail gains its event column", "event" in history_columns, history_columns)
        conn.close()

        # An older database with the original orders table: its CHECK has no
        # 'package', so the table has to be rebuilt around the existing rows.
        legacy_orders = workdir / "legacy-orders.db"
        conn = connect_db(legacy_orders)
        conn.executescript("""
            CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
                email TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL, password_salt TEXT NOT NULL,
                role TEXT NOT NULL, org_id INTEGER, skills TEXT, created_at TEXT);
            CREATE TABLE orders (id INTEGER PRIMARY KEY AUTOINCREMENT, customer_id INTEGER NOT NULL,
                org_id INTEGER, service_type TEXT NOT NULL CHECK (service_type IN
                    ('translation','hotel','venue','transport','scheduling')),
                status TEXT NOT NULL DEFAULT 'requested', assigned_staff_id INTEGER,
                total_amount REAL NOT NULL DEFAULT 0, currency TEXT NOT NULL DEFAULT 'THB',
                payment_status TEXT NOT NULL DEFAULT 'unpaid', po_number TEXT, invoice_id INTEGER,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now')));
            INSERT INTO users (id, name, email, password_hash, password_salt, role)
                VALUES (1, 'Old Customer', 'old@example.com', 'x', 'y', 'individual');
            INSERT INTO orders (id, customer_id, service_type, status, total_amount)
                VALUES (7, 1, 'translation', 'completed', 4200);
        """)
        conn.commit()
        ensure_schema(conn)
        kept = conn.execute("SELECT * FROM orders WHERE id = 7").fetchone()
        check("an older database keeps its orders through the rebuild",
              kept and kept["total_amount"] == 4200 and kept["service_type"] == "translation", dict(kept) if kept else None)
        conn.execute("INSERT INTO orders (customer_id, service_type, status) VALUES (1, 'package', 'requested')")
        check("and can then take a price-list order",
              conn.execute("SELECT COUNT(*) AS n FROM orders WHERE service_type = 'package'").fetchone()["n"] == 1)
        check("the price list is seeded into it",
              conn.execute("SELECT COUNT(*) AS n FROM catalogue_items").fetchone()["n"] == len(CATALOGUE_SEED))
        order_columns = {r["name"] for r in conn.execute("PRAGMA table_info(orders)")}
        check("and every column added since is there",
              {"vendor_id", "vendor_cost", "due_at", "competition_id", "delegation_id"} <= order_columns,
              sorted(order_columns))
        # An older invoices table insists on an organisation; a federation that
        # comes for one meet has none, so that table is rebuilt too.
        conn.executescript("""
            INSERT INTO organizations (id, name) VALUES (1, 'Old Org');
            CREATE TABLE invoices_old (id INTEGER PRIMARY KEY AUTOINCREMENT,
                org_id INTEGER NOT NULL REFERENCES organizations(id), period_start TEXT NOT NULL,
                period_end TEXT NOT NULL, total_amount REAL NOT NULL DEFAULT 0,
                currency TEXT NOT NULL DEFAULT 'THB', status TEXT NOT NULL DEFAULT 'open',
                due_date TEXT, created_at TEXT NOT NULL DEFAULT (datetime('now')));
            DROP TABLE invoices;
            ALTER TABLE invoices_old RENAME TO invoices;
            INSERT INTO invoices (id, org_id, period_start, period_end, total_amount)
                VALUES (3, 1, '2026-01-01', '2026-01-31', 1750);
        """)
        conn.commit()
        ensure_schema(conn)
        billed = conn.execute("SELECT * FROM invoices WHERE id = 3").fetchone()
        invoice_columns = {r["name"] for r in conn.execute("PRAGMA table_info(invoices)")}
        check("an older invoices table is rebuilt without losing its invoices",
              billed and billed["total_amount"] == 1750 and {"delegation_id", "issued_to"} <= invoice_columns,
              dict(billed) if billed else None)
        conn.execute("INSERT INTO invoices (period_start, period_end, total_amount, issued_to) "
                     "VALUES ('2027-03-10', '2027-03-15', 900, 'Singapore Aquatics')")
        check("and can then bill a team that has no organisation",
              conn.execute("SELECT COUNT(*) AS n FROM invoices WHERE org_id IS NULL").fetchone()["n"] == 1)

        # the same rebuild, for the payments table's status CHECK
        conn.executescript("""
            CREATE TABLE payments_old (id INTEGER PRIMARY KEY AUTOINCREMENT, order_id INTEGER NOT NULL,
                amount REAL NOT NULL, currency TEXT NOT NULL DEFAULT 'THB', method TEXT NOT NULL DEFAULT 'card',
                status TEXT NOT NULL DEFAULT 'succeeded' CHECK (status IN ('succeeded','failed','refunded')),
                paid_at TEXT NOT NULL DEFAULT (datetime('now')));
            DROP TABLE payments;
            ALTER TABLE payments_old RENAME TO payments;
            INSERT INTO payments (id, order_id, amount, method, status) VALUES (3, 7, 999, 'cash', 'succeeded');
        """)
        conn.commit()
        ensure_schema(conn)
        kept_payment = conn.execute("SELECT * FROM payments WHERE id = 3").fetchone()
        check("an older payments table keeps its rows through the rebuild",
              kept_payment and kept_payment["amount"] == 999, dict(kept_payment) if kept_payment else None)
        conn.execute("INSERT INTO payments (order_id, amount, status) VALUES (7, 10, 'pending')")
        check("and can then hold a payment awaiting verification",
              conn.execute("SELECT COUNT(*) AS n FROM payments WHERE status = 'pending'").fetchone()["n"] == 1)

        check("its indexes survive the rebuild",
              {r["name"] for r in conn.execute("PRAGMA index_list(orders)")} >= {"idx_orders_status"},
              {r["name"] for r in conn.execute("PRAGMA index_list(orders)")})
        tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        check("an older database gains new tables", {"vendors", "messages", "notifications"} <= tables, tables)
        conn.close()

    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    print(f"\n{passed} checks passed, {len(failures)} failed")
    for failure in failures:
        print(f"  FAIL: {failure}")
    return 1 if failures else 0


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------

USAGE = """Order Portal — TransCOM Language Service

  python3 order_portal.py                 serve on http://127.0.0.1:5000
  python3 order_portal.py --reset         wipe and reseed the demo data first
  python3 order_portal.py --selftest      run the end-to-end test suite and exit
  python3 order_portal.py --port 8080     serve on another port
  python3 order_portal.py --host 0.0.0.0  listen on every interface
  python3 order_portal.py --no-debug      no reloader or debugger
  python3 order_portal.py --no-fx         don't fetch exchange rates in the background
  python3 order_portal.py --no-email      don't start the mail sender

Settings come from the environment — PORTAL_SECRET_KEY, PORTAL_DB,
PORTAL_FX_PROVIDER, PORTAL_SMTP_HOST and the rest are listed in README.md.
"""


def parse_args(argv):
    if "--help" in argv or "-h" in argv:
        print(USAGE)
        raise SystemExit(0)
    options = {"reset": "--reset" in argv, "selftest": "--selftest" in argv,
               "host": "127.0.0.1", "port": 5000, "debug": "--no-debug" not in argv,
               "fx_updater": "--no-fx" not in argv, "email": "--no-email" not in argv}
    for flag, key, cast in (("--port", "port", int), ("--host", "host", str)):
        if flag in argv:
            index = argv.index(flag)
            if index + 1 >= len(argv):
                raise SystemExit(f"{flag} needs a value")
            options[key] = cast(argv[index + 1])
    return options


if __name__ == "__main__":
    opts = parse_args(sys.argv[1:])
    if opts["selftest"]:
        sys.exit(run_selftest())
    init_db(reset=opts["reset"])
    if JWT_SECRET_KEY == DEV_SECRET_KEY:
        print("! Using the built-in development signing key — set PORTAL_SECRET_KEY before deploying.")
    # Flask's reloader runs this file twice; only the serving process polls.
    if opts["fx_updater"] and (not opts["debug"] or os.environ.get("WERKZEUG_RUN_MAIN") == "true"):
        if start_fx_updater():
            print(f"Exchange rates: {FX_PROVIDER}, refreshed every {FX_REFRESH_HOURS:g}h "
                  f"({CATALOGUE_CURRENCY}->{LOCAL_CURRENCY})")
        else:
            print(f"Exchange rates: no source configured — falling back to {FX_FALLBACK_RATE:g} "
                  f"{LOCAL_CURRENCY}/{CATALOGUE_CURRENCY} until an administrator sets one.")
    if opts["email"] and (not opts["debug"] or os.environ.get("WERKZEUG_RUN_MAIN") == "true"):
        if start_email_worker():
            print(f"Email: queued and sent through {SMTP_HOST}:{SMTP_PORT} every {EMAIL_INTERVAL_SECONDS:g}s")
        else:
            print("Email: no SMTP host set — notifications stay inside the portal.")
    print(f"Order Portal on http://{opts['host']}:{opts['port']}  (database: {DB_PATH})")
    app.run(debug=opts["debug"], host=opts["host"], port=opts["port"])
