"""SQLite database schema and helpers for the Amazon Order Enrichment Pipeline."""

import json
import logging
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Optional

from config import DB_PATH

logger = logging.getLogger(__name__)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS orders (
    order_number TEXT PRIMARY KEY,
    order_date   TEXT NOT NULL,
    grand_total  REAL,
    payment_method TEXT,
    payment_last_4 TEXT,
    raw_json     TEXT,
    created_at   TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS items (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    order_number TEXT NOT NULL REFERENCES orders(order_number),
    title        TEXT NOT NULL,
    price        REAL,
    quantity     INTEGER DEFAULT 1,
    seller       TEXT,
    link         TEXT,
    image_link   TEXT,
    category     TEXT,
    created_at   TEXT DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_items_order ON items(order_number);
CREATE INDEX IF NOT EXISTS idx_items_category ON items(category);

CREATE TABLE IF NOT EXISTS transactions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    order_number    TEXT,
    completed_date  TEXT,
    grand_total     REAL,
    payment_method  TEXT,
    seller          TEXT,
    is_refund       INTEGER DEFAULT 0,
    created_at      TEXT DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_transactions_date ON transactions(completed_date);
CREATE INDEX IF NOT EXISTS idx_transactions_amount ON transactions(grand_total);

CREATE TABLE IF NOT EXISTS matches (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    amazon_transaction_id INTEGER REFERENCES transactions(id),
    firefly_transaction_id INTEGER,
    order_number        TEXT,
    status              TEXT NOT NULL CHECK(status IN ('matched', 'ambiguous', 'unmatched')),
    match_score         REAL,
    notes               TEXT,
    created_at          TEXT DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_matches_status ON matches(status);
CREATE INDEX IF NOT EXISTS idx_matches_firefly ON matches(firefly_transaction_id);

CREATE TABLE IF NOT EXISTS category_cache (
    title_hash TEXT PRIMARY KEY,
    title      TEXT NOT NULL,
    category   TEXT NOT NULL,
    source     TEXT NOT NULL CHECK(source IN ('keyword', 'llm', 'manual')),
    created_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS sync_log (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    last_run        TEXT NOT NULL,
    orders_fetched  INTEGER DEFAULT 0,
    items_fetched   INTEGER DEFAULT 0,
    transactions_fetched INTEGER DEFAULT 0,
    status          TEXT NOT NULL,
    details         TEXT,
    created_at      TEXT DEFAULT (datetime('now'))
);
"""


def get_connection(db_path: Optional[Path] = None) -> sqlite3.Connection:
    """Create a new database connection with row factory enabled."""
    path = db_path or DB_PATH
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def get_db(db_path: Optional[Path] = None):
    """Context manager that yields a connection and commits on success."""
    conn = get_connection(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: Optional[Path] = None):
    """Initialize the database schema. Safe to call multiple times."""
    with get_db(db_path) as conn:
        conn.executescript(SCHEMA_SQL)
    logger.info("Database initialized at %s", db_path or DB_PATH)


# --- Order helpers ---

def upsert_order(conn: sqlite3.Connection, order_number: str, order_date: str,
                 grand_total: float, payment_method: str = None,
                 payment_last_4: str = None, raw_json: str = None):
    """Insert or update an order record."""
    conn.execute("""
        INSERT INTO orders (order_number, order_date, grand_total, payment_method, payment_last_4, raw_json)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(order_number) DO UPDATE SET
            order_date = excluded.order_date,
            grand_total = excluded.grand_total,
            payment_method = COALESCE(excluded.payment_method, orders.payment_method),
            payment_last_4 = COALESCE(excluded.payment_last_4, orders.payment_last_4),
            raw_json = COALESCE(excluded.raw_json, orders.raw_json)
    """, (order_number, order_date, grand_total, payment_method, payment_last_4, raw_json))


def insert_item(conn: sqlite3.Connection, order_number: str, title: str,
                price: float = None, quantity: int = 1, seller: str = None,
                link: str = None, image_link: str = None, category: str = None):
    """Insert an item linked to an order. Skips duplicates (same order + title)."""
    existing = conn.execute(
        "SELECT id FROM items WHERE order_number = ? AND title = ?",
        (order_number, title)
    ).fetchone()
    if existing:
        return existing["id"]
    cur = conn.execute("""
        INSERT INTO items (order_number, title, price, quantity, seller, link, image_link, category)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """, (order_number, title, price, quantity, seller, link, image_link, category))
    return cur.lastrowid


def insert_transaction(conn: sqlite3.Connection, order_number: str = None,
                       completed_date: str = None, grand_total: float = None,
                       payment_method: str = None, seller: str = None,
                       is_refund: bool = False):
    """Insert an Amazon transaction record. Skips duplicates by order+date+amount."""
    existing = conn.execute(
        "SELECT id FROM transactions WHERE order_number = ? AND completed_date = ? AND grand_total = ?",
        (order_number, completed_date, grand_total)
    ).fetchone()
    if existing:
        return existing["id"]
    cur = conn.execute("""
        INSERT INTO transactions (order_number, completed_date, grand_total, payment_method, seller, is_refund)
        VALUES (?, ?, ?, ?, ?, ?)
    """, (order_number, completed_date, grand_total, payment_method, seller, int(is_refund)))
    return cur.lastrowid


# --- Match helpers ---

def upsert_match(conn: sqlite3.Connection, amazon_transaction_id: int,
                 firefly_transaction_id: int, order_number: str,
                 status: str, match_score: float = None, notes: str = None):
    """Insert or update a match record."""
    existing = conn.execute(
        "SELECT id FROM matches WHERE amazon_transaction_id = ? AND firefly_transaction_id = ?",
        (amazon_transaction_id, firefly_transaction_id)
    ).fetchone()
    if existing:
        conn.execute("""
            UPDATE matches SET status = ?, match_score = ?, notes = ?, order_number = ?
            WHERE id = ?
        """, (status, match_score, notes, order_number, existing["id"]))
        return existing["id"]
    cur = conn.execute("""
        INSERT INTO matches (amazon_transaction_id, firefly_transaction_id, order_number, status, match_score, notes)
        VALUES (?, ?, ?, ?, ?, ?)
    """, (amazon_transaction_id, firefly_transaction_id, order_number, status, match_score, notes))
    return cur.lastrowid


def insert_unmatched(conn: sqlite3.Connection, amazon_transaction_id: int, order_number: str = None):
    """Record an unmatched Amazon transaction."""
    existing = conn.execute(
        "SELECT id FROM matches WHERE amazon_transaction_id = ? AND status = 'unmatched'",
        (amazon_transaction_id,)
    ).fetchone()
    if existing:
        return existing["id"]
    cur = conn.execute("""
        INSERT INTO matches (amazon_transaction_id, firefly_transaction_id, order_number, status)
        VALUES (?, NULL, ?, 'unmatched')
    """, (amazon_transaction_id, order_number))
    return cur.lastrowid


# --- Category cache helpers ---

def get_cached_category(conn: sqlite3.Connection, title_hash: str) -> Optional[str]:
    """Look up a cached category by title hash."""
    row = conn.execute(
        "SELECT category FROM category_cache WHERE title_hash = ?", (title_hash,)
    ).fetchone()
    return row["category"] if row else None


def cache_category(conn: sqlite3.Connection, title_hash: str, title: str,
                   category: str, source: str = "keyword"):
    """Cache a category classification result."""
    conn.execute("""
        INSERT INTO category_cache (title_hash, title, category, source)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(title_hash) DO UPDATE SET
            category = excluded.category,
            source = excluded.source
    """, (title_hash, title, category, source))


# --- Sync log helpers ---

def log_sync(conn: sqlite3.Connection, orders_fetched: int, items_fetched: int,
             transactions_fetched: int, status: str, details: str = None):
    """Record a sync run in the log."""
    conn.execute("""
        INSERT INTO sync_log (last_run, orders_fetched, items_fetched, transactions_fetched, status, details)
        VALUES (?, ?, ?, ?, ?, ?)
    """, (datetime.now().isoformat(), orders_fetched, items_fetched, transactions_fetched, status, details))


# --- Query helpers ---

def get_all_transactions(conn: sqlite3.Connection) -> list:
    """Get all Amazon transactions."""
    return conn.execute("SELECT * FROM transactions ORDER BY completed_date DESC").fetchall()


def get_unmatched_transactions(conn: sqlite3.Connection) -> list:
    """Get Amazon transactions that haven't been matched yet."""
    return conn.execute("""
        SELECT t.* FROM transactions t
        LEFT JOIN matches m ON t.id = m.amazon_transaction_id AND m.status = 'matched'
        WHERE m.id IS NULL
        ORDER BY t.completed_date DESC
    """).fetchall()


def get_matched_orders(conn: sqlite3.Connection) -> list:
    """Get all matched records with their order details."""
    return conn.execute("""
        SELECT m.*, t.order_number, t.completed_date, t.grand_total
        FROM matches m
        JOIN transactions t ON m.amazon_transaction_id = t.id
        WHERE m.status = 'matched'
        ORDER BY t.completed_date DESC
    """).fetchall()


def get_items_for_order(conn: sqlite3.Connection, order_number: str) -> list:
    """Get all items belonging to an order."""
    return conn.execute(
        "SELECT * FROM items WHERE order_number = ? ORDER BY id", (order_number,)
    ).fetchall()


def get_stats(conn: sqlite3.Connection) -> dict:
    """Get database statistics for the status command."""
    stats = {}
    for table in ["orders", "items", "transactions", "matches", "category_cache", "sync_log"]:
        row = conn.execute(f"SELECT COUNT(*) as cnt FROM {table}").fetchone()
        stats[f"{table}_count"] = row["cnt"]

    # Match breakdown
    for status in ["matched", "ambiguous", "unmatched"]:
        row = conn.execute(
            "SELECT COUNT(*) as cnt FROM matches WHERE status = ?", (status,)
        ).fetchone()
        stats[f"matches_{status}"] = row["cnt"]

    # Category cache breakdown
    for source in ["keyword", "llm", "manual"]:
        row = conn.execute(
            "SELECT COUNT(*) as cnt FROM category_cache WHERE source = ?", (source,)
        ).fetchone()
        stats[f"cache_{source}"] = row["cnt"]

    # Last sync
    row = conn.execute(
        "SELECT * FROM sync_log ORDER BY last_run DESC LIMIT 1"
    ).fetchone()
    stats["last_sync"] = dict(row) if row else None

    # Items without category
    row = conn.execute(
        "SELECT COUNT(*) as cnt FROM items WHERE category IS NULL"
    ).fetchone()
    stats["items_uncategorized"] = row["cnt"]

    return stats
