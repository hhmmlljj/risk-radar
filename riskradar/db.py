"""SQLite storage. Every tenant-owned table carries tenant_id; every query helper takes it.

Prototype uses SQLite for zero setup; the schema is plain SQL and ports to Postgres
(where row-level security on tenant_id is the recommended production setup).
"""
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from .config import settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS tenants (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    gorgias_subdomain TEXT NOT NULL,
    gorgias_email TEXT NOT NULL,
    gorgias_api_key_enc TEXT NOT NULL,
    timezone TEXT NOT NULL DEFAULT 'America/New_York',
    review_line INTEGER NOT NULL DEFAULT 60,
    alert_score_threshold INTEGER NOT NULL DEFAULT 70,
    alert_dollar_threshold REAL NOT NULL DEFAULT 100,
    slack_webhook TEXT,
    report_recipients TEXT NOT NULL DEFAULT '[]',
    summary_language TEXT NOT NULL DEFAULT 'en',
    competitors TEXT NOT NULL DEFAULT '[]',
    sync_cursor TEXT,
    live_since TEXT,
    sync_failures INTEGER NOT NULL DEFAULT 0,
    backfill_status TEXT NOT NULL DEFAULT 'pending',
    last_report_week TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00','now'))
);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    email TEXT NOT NULL UNIQUE,
    tenant_id INTEGER REFERENCES tenants(id),
    role TEXT NOT NULL DEFAULT 'member',  -- member | internal
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00','now'))
);

CREATE TABLE IF NOT EXISTS customers (
    id INTEGER PRIMARY KEY,
    tenant_id INTEGER NOT NULL REFERENCES tenants(id),
    gorgias_customer_id TEXT NOT NULL,
    email_hash TEXT,
    display_name_enc TEXT,
    order_count INTEGER,
    order_value_12m REAL,
    last_order_value REAL,
    follow_up_status TEXT NOT NULL DEFAULT 'open',  -- open | contacted | recovered | churned
    follow_up_updated_at TEXT,
    refreshed_at TEXT,
    UNIQUE (tenant_id, gorgias_customer_id)
);

CREATE TABLE IF NOT EXISTS conversations (
    id INTEGER PRIMARY KEY,
    tenant_id INTEGER NOT NULL REFERENCES tenants(id),
    gorgias_ticket_id TEXT NOT NULL,
    customer_id INTEGER REFERENCES customers(id),
    channel TEXT,
    status TEXT,
    subject TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_customer_message_at TEXT,
    redacted_text TEXT NOT NULL,
    message_count INTEGER NOT NULL DEFAULT 0,
    content_hash TEXT,
    analyzed_hash TEXT,
    UNIQUE (tenant_id, gorgias_ticket_id)
);

CREATE TABLE IF NOT EXISTS analyses (
    id INTEGER PRIMARY KEY,
    tenant_id INTEGER NOT NULL REFERENCES tenants(id),
    conversation_id INTEGER NOT NULL REFERENCES conversations(id),
    tier INTEGER NOT NULL,
    model TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    language TEXT, topic TEXT, sub_topic TEXT,
    sentiment_start TEXT, sentiment_end TEXT, urgency TEXT,
    risk_intents TEXT NOT NULL DEFAULT '[]',
    competitor_mentioned TEXT,
    risk_score INTEGER NOT NULL,
    evidence_quote TEXT, summary TEXT, suggested_action TEXT,
    revenue_at_risk REAL,
    is_current INTEGER NOT NULL DEFAULT 1,
    reviewed INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_analyses_current ON analyses (tenant_id, is_current, revenue_at_risk);

CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY,
    tenant_id INTEGER NOT NULL REFERENCES tenants(id),
    type TEXT NOT NULL,                     -- customer | topic
    customer_id INTEGER REFERENCES customers(id),
    conversation_id INTEGER REFERENCES conversations(id),
    analysis_id INTEGER REFERENCES analyses(id),
    intent TEXT, topic TEXT,
    quote TEXT, amount REAL, suggested_action TEXT, message TEXT,
    trigger_count INTEGER NOT NULL DEFAULT 1,
    sent_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    feedback TEXT,                          -- useful | false_alarm
    feedback_at TEXT,
    delivery_status TEXT NOT NULL DEFAULT 'sent'
);

CREATE TABLE IF NOT EXISTS topics (
    id INTEGER PRIMARY KEY,
    tenant_id INTEGER NOT NULL REFERENCES tenants(id),
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    UNIQUE (tenant_id, name)
);

CREATE TABLE IF NOT EXISTS audits (
    id INTEGER PRIMARY KEY,
    tenant_id INTEGER NOT NULL REFERENCES tenants(id),
    analysis_id INTEGER NOT NULL REFERENCES analyses(id),
    reviewer TEXT NOT NULL,
    correct INTEGER NOT NULL,
    notes TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS usage (
    id INTEGER PRIMARY KEY,
    tenant_id INTEGER NOT NULL REFERENCES tenants(id),
    date TEXT NOT NULL,
    model TEXT NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    calls INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0,
    UNIQUE (tenant_id, date, model)
);

CREATE TABLE IF NOT EXISTS admin_log (
    id INTEGER PRIMARY KEY,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    tenant_id INTEGER,
    detail TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00','now'))
);

CREATE TABLE IF NOT EXISTS reports (
    id INTEGER PRIMARY KEY,
    tenant_id INTEGER NOT NULL REFERENCES tenants(id),
    week_start TEXT NOT NULL,
    total_at_risk REAL NOT NULL,
    html_path TEXT,
    sent_at TEXT NOT NULL
);
"""


def connect(path: str | None = None) -> sqlite3.Connection:
    path = path or settings.database_path
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def init(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


@contextmanager
def session(path: str | None = None):
    conn = connect(path)
    init(conn)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def jloads(value, default=None):
    if value in (None, ""):
        return default
    return json.loads(value)


def log_admin(conn, actor: str, action: str, tenant_id: int | None = None, detail: str = "") -> None:
    conn.execute(
        "INSERT INTO admin_log (actor, action, tenant_id, detail) VALUES (?,?,?,?)",
        (actor, action, tenant_id, detail),
    )


DEFAULT_TOPICS = [
    ("Order status", "Where is my order, tracking, delivery estimate"),
    ("Shipping delay", "Late, stuck or lost shipments"),
    ("Damaged item", "Item arrived broken or defective"),
    ("Wrong item", "Received the wrong product, size or colour"),
    ("Sizing and fit", "Size questions, exchanges for fit"),
    ("Product quality", "Quality complaints, product stopped working"),
    ("Returns and refunds", "Return requests, refund status"),
    ("Billing and payments", "Charges, double charges, payment failures, chargebacks"),
    ("Subscription", "Subscription changes, skips, cancellations"),
    ("Discounts and promotions", "Promo codes, price matching"),
    ("Product question", "Pre-purchase product questions"),
    ("Account and login", "Account access, password, profile"),
    ("Address change", "Change shipping address on an order"),
    ("Order change or cancel", "Edit or cancel an order before shipping"),
    ("Praise", "Positive feedback and thanks"),
    ("Other", "Anything else"),
]


def seed_topics(conn, tenant_id: int) -> None:
    for name, desc in DEFAULT_TOPICS:
        conn.execute(
            "INSERT OR IGNORE INTO topics (tenant_id, name, description) VALUES (?,?,?)",
            (tenant_id, name, desc),
        )


def tenant(conn, tenant_id: int):
    return conn.execute("SELECT * FROM tenants WHERE id = ?", (tenant_id,)).fetchone()


def topics_for(conn, tenant_id: int) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM topics WHERE tenant_id = ? ORDER BY id", (tenant_id,)).fetchall()
