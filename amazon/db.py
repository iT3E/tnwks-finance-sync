"""Postgres tables and helpers for the Amazon Order Enrichment Pipeline.

The six tables of the old SQLite file (orders, items, transactions, matches,
category_cache, sync_log) live in the amazon schema of the DATABASE_URL
database, with the same names, columns and types (see pgstate.MIGRATION_1).
The connection's search_path includes amazon, so the queries below use the
bare table names, as they did on SQLite.

Port notes: ? placeholders are %s, lastrowid is RETURNING id, rows are dicts
(dict_row), PRAGMAs are gone, ON CONFLICT is unchanged. Each statement runs
in a savepoint, so a failing statement is undone on its own and the rest of
the transaction carries on, as on SQLite (the scraper skips one bad order and
keeps the others). ORDER BY keeps SQLite's order: NULLs sort first, so last
under DESC, and ties come out in the order SQLite's plan gave them.
"""

import logging
from contextlib import contextmanager
from datetime import datetime
from typing import Optional

import psycopg

import config  # noqa: F401  (puts the app dir, with pgstate, on sys.path)
import pgstate

logger = logging.getLogger(__name__)


def get_connection(db_path=None) -> psycopg.Connection:
    """The process's Postgres connection (migrated). db_path is ignored; it
    is kept so old callers still work."""
    return pgstate.conn()


@contextmanager
def get_db(db_path=None):
    """Context manager that yields the connection inside a transaction:
    committed on success, rolled back on an exception. Nested use is a
    savepoint."""
    conn = get_connection()
    with conn.transaction():
        yield conn


def init_db(db_path=None):
    """Connect and bring the schema up to date. Safe to call multiple times."""
    pgstate.conn()
    logger.info("Database initialized (Postgres, schema version %d)", pgstate.LATEST)


def _execute(conn: psycopg.Connection, sql: str, params=None):
    """Run one statement in a savepoint (SQLite statement atomicity)."""
    with conn.transaction():
        return conn.execute(sql, params)


# --- Order helpers ---

def upsert_order(conn: psycopg.Connection, order_number: str, order_date: str,
                 grand_total: float, payment_method: str = None,
                 payment_last_4: str = None, raw_json: str = None):
    """Insert or update an order record."""
    _execute(conn, """
        INSERT INTO orders (order_number, order_date, grand_total, payment_method, payment_last_4, raw_json)
        VALUES (%s, %s, %s, %s, %s, %s)
        ON CONFLICT(order_number) DO UPDATE SET
            order_date = excluded.order_date,
            grand_total = excluded.grand_total,
            payment_method = COALESCE(excluded.payment_method, orders.payment_method),
            payment_last_4 = COALESCE(excluded.payment_last_4, orders.payment_last_4),
            raw_json = COALESCE(excluded.raw_json, orders.raw_json)
    """, (order_number, order_date, grand_total, payment_method, payment_last_4, raw_json))


def insert_item(conn: psycopg.Connection, order_number: str, title: str,
                price: float = None, quantity: int = 1, seller: str = None,
                link: str = None, image_link: str = None, category: str = None):
    """Insert an item linked to an order. Skips duplicates (same order + title)."""
    existing = _execute(conn, 
        "SELECT id FROM items WHERE order_number = %s AND title = %s",
        (order_number, title)
    ).fetchone()
    if existing:
        return existing["id"]
    cur = _execute(conn, """
        INSERT INTO items (order_number, title, price, quantity, seller, link, image_link, category)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING id
    """, (order_number, title, price, quantity, seller, link, image_link, category))
    return cur.fetchone()["id"]


def insert_transaction(conn: psycopg.Connection, order_number: str = None,
                       completed_date: str = None, grand_total: float = None,
                       payment_method: str = None, seller: str = None,
                       is_refund: bool = False):
    """Insert an Amazon transaction record. Skips duplicates by order+date+amount."""
    existing = _execute(conn, 
        "SELECT id FROM transactions WHERE order_number = %s AND completed_date = %s AND grand_total = %s",
        (order_number, completed_date, grand_total)
    ).fetchone()
    if existing:
        return existing["id"]
    cur = _execute(conn, """
        INSERT INTO transactions (order_number, completed_date, grand_total, payment_method, seller, is_refund)
        VALUES (%s, %s, %s, %s, %s, %s)
        RETURNING id
    """, (order_number, completed_date, grand_total, payment_method, seller, int(is_refund)))
    return cur.fetchone()["id"]


# --- Match helpers ---

def upsert_match(conn: psycopg.Connection, amazon_transaction_id: int,
                 firefly_transaction_id: int, order_number: str,
                 status: str, match_score: float = None, notes: str = None):
    """Insert or update a match record."""
    existing = _execute(conn, 
        "SELECT id FROM matches WHERE amazon_transaction_id = %s AND firefly_transaction_id = %s",
        (amazon_transaction_id, firefly_transaction_id)
    ).fetchone()
    if existing:
        _execute(conn, """
            UPDATE matches SET status = %s, match_score = %s, notes = %s, order_number = %s
            WHERE id = %s
        """, (status, match_score, notes, order_number, existing["id"]))
        return existing["id"]
    cur = _execute(conn, """
        INSERT INTO matches (amazon_transaction_id, firefly_transaction_id, order_number, status, match_score, notes)
        VALUES (%s, %s, %s, %s, %s, %s)
        RETURNING id
    """, (amazon_transaction_id, firefly_transaction_id, order_number, status, match_score, notes))
    return cur.fetchone()["id"]


def insert_unmatched(conn: psycopg.Connection, amazon_transaction_id: int, order_number: str = None):
    """Record an unmatched Amazon transaction."""
    existing = _execute(conn, 
        "SELECT id FROM matches WHERE amazon_transaction_id = %s AND status = 'unmatched'",
        (amazon_transaction_id,)
    ).fetchone()
    if existing:
        return existing["id"]
    cur = _execute(conn, """
        INSERT INTO matches (amazon_transaction_id, firefly_transaction_id, order_number, status)
        VALUES (%s, NULL, %s, 'unmatched')
        RETURNING id
    """, (amazon_transaction_id, order_number))
    return cur.fetchone()["id"]


# --- Category cache helpers ---

def get_cached_category(conn: psycopg.Connection, title_hash: str) -> Optional[str]:
    """Look up a cached category by title hash."""
    row = _execute(conn, 
        "SELECT category FROM category_cache WHERE title_hash = %s", (title_hash,)
    ).fetchone()
    return row["category"] if row else None


def cache_category(conn: psycopg.Connection, title_hash: str, title: str,
                   category: str, source: str = "keyword"):
    """Cache a category classification result."""
    _execute(conn, """
        INSERT INTO category_cache (title_hash, title, category, source)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT(title_hash) DO UPDATE SET
            category = excluded.category,
            source = excluded.source
    """, (title_hash, title, category, source))


def set_item_category(conn: psycopg.Connection, item_id: int, category: str):
    """Set an item's category (the classifier)."""
    _execute(conn, "UPDATE items SET category = %s WHERE id = %s", (category, item_id))


# --- Sync log helpers ---

def log_sync(conn: psycopg.Connection, orders_fetched: int, items_fetched: int,
             transactions_fetched: int, status: str, details: str = None):
    """Record a sync run in the log."""
    _execute(conn, """
        INSERT INTO sync_log (last_run, orders_fetched, items_fetched, transactions_fetched, status, details)
        VALUES (%s, %s, %s, %s, %s, %s)
    """, (datetime.now().isoformat(), orders_fetched, items_fetched, transactions_fetched, status, details))


# --- Query helpers ---

def get_all_transactions(conn: psycopg.Connection) -> list:
    """Get all Amazon transactions."""
    return _execute(conn, "SELECT * FROM transactions ORDER BY completed_date DESC NULLS LAST, id DESC").fetchall()


def get_unmatched_transactions(conn: psycopg.Connection) -> list:
    """Get Amazon transactions that haven't been matched yet."""
    return _execute(conn, """
        SELECT t.* FROM transactions t
        LEFT JOIN matches m ON t.id = m.amazon_transaction_id AND m.status = 'matched'
        WHERE m.id IS NULL
        ORDER BY t.completed_date DESC NULLS LAST, t.id DESC
    """).fetchall()


def get_matched_orders(conn: psycopg.Connection) -> list:
    """Get all matched records with their order details. order_number is the
    match's (m.* last: a dict row keeps the last duplicate name, SQLite's Row
    gave the first, which was m.order_number)."""
    return _execute(conn, """
        SELECT t.order_number, t.completed_date, t.grand_total, m.*
        FROM matches m
        JOIN transactions t ON m.amazon_transaction_id = t.id
        WHERE m.status = 'matched'
        ORDER BY t.completed_date DESC NULLS LAST, m.id
    """).fetchall()


def get_items_for_order(conn: psycopg.Connection, order_number: str) -> list:
    """Get all items belonging to an order."""
    return _execute(conn, 
        "SELECT * FROM items WHERE order_number = %s ORDER BY id", (order_number,)
    ).fetchall()


def get_stats(conn: psycopg.Connection) -> dict:
    """Get database statistics for the status command."""
    stats = {}
    for table in ["orders", "items", "transactions", "matches", "category_cache", "sync_log"]:
        row = _execute(conn, f"SELECT COUNT(*) as cnt FROM {table}").fetchone()
        stats[f"{table}_count"] = row["cnt"]

    # Match breakdown
    for status in ["matched", "ambiguous", "unmatched"]:
        row = _execute(conn, 
            "SELECT COUNT(*) as cnt FROM matches WHERE status = %s", (status,)
        ).fetchone()
        stats[f"matches_{status}"] = row["cnt"]

    # Category cache breakdown
    for source in ["keyword", "llm", "manual"]:
        row = _execute(conn, 
            "SELECT COUNT(*) as cnt FROM category_cache WHERE source = %s", (source,)
        ).fetchone()
        stats[f"cache_{source}"] = row["cnt"]

    # Last sync
    row = _execute(conn, 
        "SELECT * FROM sync_log ORDER BY last_run DESC NULLS LAST, id LIMIT 1"
    ).fetchone()
    stats["last_sync"] = dict(row) if row else None

    # Items without category
    row = _execute(conn, 
        "SELECT COUNT(*) as cnt FROM items WHERE category IS NULL"
    ).fetchone()
    stats["items_uncategorized"] = row["cnt"]

    return stats
