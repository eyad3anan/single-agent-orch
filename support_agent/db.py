"""Orders, refunds and outgoing emails in SQLite."""

import sqlite3
from contextlib import closing, contextmanager
from datetime import date, timedelta

SCHEMA = """
CREATE TABLE orders (
  order_id         TEXT PRIMARY KEY,
  customer_email   TEXT NOT NULL,
  product_name     TEXT NOT NULL,
  category         TEXT NOT NULL CHECK (category IN ('electronics', 'clothing', 'home')),
  item_price_cents INTEGER NOT NULL CHECK (item_price_cents > 0),
  shipping_cents   INTEGER NOT NULL CHECK (shipping_cents >= 0),
  final_sale       INTEGER NOT NULL DEFAULT 0,
  delivered_date   TEXT
);
CREATE TABLE refunds (
  order_id        TEXT PRIMARY KEY REFERENCES orders(order_id),
  idempotency_key TEXT NOT NULL UNIQUE,
  amount_cents    INTEGER NOT NULL CHECK (amount_cents > 0),
  reason          TEXT NOT NULL,
  created_at      TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE outbox (
  idempotency_key TEXT PRIMARY KEY,
  to_email        TEXT NOT NULL,
  subject         TEXT NOT NULL,
  body            TEXT NOT NULL,
  created_at      TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""

# order_id, customer, product, category, item, shipping, final sale, days since delivery
SAMPLE_ORDERS = [
    ("1001", "maya@example.com", "Wireless headphones", "electronics", 12999, 799, 0, 10),
    ("1002", "noah@example.com", "Bluetooth speaker", "electronics", 12999, 799, 0, 10),
    ("1003", "maya@example.com", "USB-C charger", "electronics", 2499, 499, 0, 45),
    ("1004", "liam@example.com", "Rain jacket", "clothing", 5950, 500, 0, 20),
    ("1005", "liam@example.com", "Clearance T-shirt", "clothing", 2500, 500, 1, 3),
    ("1006", "sara@example.com", "Table lamp", "home", 8000, 1200, 0, 5),
    ("1007", "sara@example.com", "Wool blanket", "home", 6500, 900, 0, None),
]


@contextmanager
def connect(path):
    """Commit on success, roll back on error, always close."""
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        with conn:
            yield conn


def get_order(conn, order_id: str, customer_email: str) -> dict | None:
    row = conn.execute(
        """SELECT orders.*, refunds.amount_cents AS refunded_cents
           FROM orders LEFT JOIN refunds USING (order_id)
           WHERE order_id = ? AND customer_email = ?""",
        (order_id, customer_email),
    ).fetchone()
    return dict(row) if row else None


def get_thread_refund(conn, thread_id: str) -> dict | None:
    """The refund this ticket issued, if any. Refund keys are `thread_id:tool_call_id`."""
    row = conn.execute(
        "SELECT order_id, amount_cents FROM refunds WHERE substr(idempotency_key, 1, length(?) + 1) = ? || ':'",
        (thread_id, thread_id),
    ).fetchone()
    return dict(row) if row else None


def has_activity(path) -> bool:
    """True if the database holds refunds or emails that seeding would erase."""
    if not path.exists():
        return False
    with connect(path) as conn:
        tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        return any(
            conn.execute(f"SELECT EXISTS (SELECT 1 FROM {table})").fetchone()[0]
            for table in ("refunds", "outbox")
            if table in tables
        )


def seed(path, today: date) -> None:
    """Replace all tables with the sample orders."""
    orders = [
        (*order, None if days is None else (today - timedelta(days=days)).isoformat())
        for *order, days in SAMPLE_ORDERS
    ]
    with connect(path) as conn:
        conn.executescript(
            "DROP TABLE IF EXISTS refunds; DROP TABLE IF EXISTS outbox; DROP TABLE IF EXISTS orders;" + SCHEMA
        )
        conn.executemany("INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?, ?, ?)", orders)
