"""Amazon Scraper: pulls order and transaction history using the amazon-orders library.

Authenticates via environment variables: AMAZON_USERNAME, AMAZON_PASSWORD, AMAZON_OTP_SECRET_KEY.
Stores orders, items, and transactions in Postgres (schema amazon).

The library's cookie jar (cookies.json, so a logged-in session survives
between runs) and optional config.yml live in Postgres (amazon.session). For
each scrape they are written to a fresh temp dir under /tmp, which is the
library's config dir; afterwards the cookie jar is saved back if it changed
and the dir is removed. The library's debug output goes to the temp dir too.
"""

import json
import logging
import os
import shutil
import tempfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from amazonorders.conf import AmazonOrdersConfig
from amazonorders.orders import AmazonOrders
from amazonorders.session import AmazonSession
from amazonorders.transactions import AmazonTransactions

import config
import db
import pgstate

logger = logging.getLogger(__name__)


@contextmanager
def session_dir():
    """A temp dir under /tmp holding the amazon-orders files from Postgres.
    On exit the cookie jar is saved back if the library changed it."""
    tmp = Path(tempfile.mkdtemp(prefix="amazonorders-"))
    try:
        stored = pgstate.load_amazon_session()
        if stored["cookies"] is not None:
            (tmp / "cookies.json").write_bytes(stored["cookies"])
        if stored["config_yml"] is not None:
            (tmp / "config.yml").write_bytes(stored["config_yml"])
        logger.info("Amazon session cookies %s", "restored" if stored["cookies"] is not None else "not stored yet")
        try:
            yield tmp
        finally:
            jar = tmp / "cookies.json"
            current = jar.read_bytes() if jar.is_file() else None
            if current is not None and current != stored["cookies"]:
                pgstate.save_amazon_cookies(current)
                logger.info("Amazon session cookies saved")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _get_session(config_dir: Path) -> AmazonSession:
    """Create and authenticate an Amazon session using env vars, with the
    library's files in config_dir (see session_dir)."""
    username = os.environ.get(config.AMAZON_USERNAME_VAR)
    password = os.environ.get(config.AMAZON_PASSWORD_VAR)
    otp_secret = os.environ.get(config.AMAZON_OTP_SECRET_VAR)

    if not username or not password:
        raise RuntimeError(
            f"Set {config.AMAZON_USERNAME_VAR} and {config.AMAZON_PASSWORD_VAR} environment variables"
        )

    # The library's config, cookie jar and debug output in config_dir
    # instead of ~/.config/amazonorders and ./output.
    amazon_config = AmazonOrdersConfig(
        config_path=str(config_dir / "config.yml"),
        data={
            "output_dir": str(config_dir / "output"),
            "cookie_jar_path": str(config_dir / "cookies.json"),
        },
    )
    session = AmazonSession(
        username=username,
        password=password,
        otp_secret_key=otp_secret or None,
        config=amazon_config,
    )
    session.login()
    # Never log the login (an email address) or any other credential.
    logger.info("Amazon session authenticated")
    return session


def _serialize_order(order) -> str:
    """Serialize an order to JSON for storage, handling non-serializable fields."""
    data = {
        "order_number": order.order_number,
        "grand_total": order.grand_total,
        "order_placed_date": str(order.order_placed_date) if order.order_placed_date else None,
        "payment_method": order.payment_method,
        "payment_method_last_4": order.payment_method_last_4,
        "items": [
            {
                "title": item.title,
                "price": item.price,
                "quantity": item.quantity,
                "link": item.link,
                "image_link": item.image_link,
                "seller": item.seller.name if item.seller else None,
            }
            for item in (order.items or [])
        ],
    }
    return json.dumps(data, default=str)


def run_scraper(year: int = None, time_filter: str = None, full_details: bool = False) -> dict:
    """Scrape Amazon orders and transactions.

    Args:
        year: Specific year to fetch orders for. Defaults to current year.
        time_filter: Time filter string (e.g., "last30", "months-3").
        full_details: If True, fetch full details per order (slow, 1 request per order).

    Returns:
        Summary dict with counts. "fetch_failures" counts the order-history
        and transaction-list fetches that failed outright; the scrape command
        exits non-zero when it is above 0. "errors" also counts single orders
        or transactions that could not be stored, which are tolerated.
    """
    logger.info("Starting Amazon scrape (year=%s, time_filter=%s, full_details=%s)",
                year, time_filter, full_details)

    db.init_db()
    with session_dir() as config_dir:
        return _scrape(config_dir, year, time_filter, full_details)


def _scrape(config_dir: Path, year, time_filter, full_details) -> dict:
    session = _get_session(config_dir)
    results = {"orders": 0, "items": 0, "transactions": 0, "errors": 0, "fetch_failures": 0}

    # --- Scrape Orders ---
    try:
        amazon_orders = AmazonOrders(session)
        kwargs = {"full_details": full_details}
        if time_filter:
            kwargs["time_filter"] = time_filter
        elif year:
            kwargs["year"] = year
        else:
            kwargs["year"] = datetime.now().year

        logger.info("Fetching order history with %s", kwargs)
        orders = amazon_orders.get_order_history(**kwargs)
        logger.info("Fetched %d orders from Amazon", len(orders))

        with db.get_db() as conn:
            for order in orders:
                try:
                    order_date = str(order.order_placed_date) if order.order_placed_date else None
                    raw_json = _serialize_order(order)

                    # payment_method_last_4 is an int from the library, convert to str
                    last_4 = str(order.payment_method_last_4) if order.payment_method_last_4 else None

                    db.upsert_order(
                        conn,
                        order_number=order.order_number,
                        order_date=order_date,
                        grand_total=order.grand_total,
                        payment_method=order.payment_method,
                        payment_last_4=last_4,
                        raw_json=raw_json,
                    )
                    results["orders"] += 1

                    for item in (order.items or []):
                        seller_name = item.seller.name if item.seller else None
                        db.insert_item(
                            conn,
                            order_number=order.order_number,
                            title=item.title,
                            price=item.price,
                            quantity=item.quantity,
                            seller=seller_name,
                            link=item.link,
                            image_link=item.image_link,
                        )
                        results["items"] += 1

                except Exception as e:
                    logger.error("Error processing order %s: %s",
                                 getattr(order, "order_number", "UNKNOWN"), e)
                    results["errors"] += 1

    except Exception as e:
        logger.error("Failed to fetch orders: %s", e)
        results["errors"] += 1
        results["fetch_failures"] += 1

    # --- Scrape Transactions ---
    try:
        amazon_txns = AmazonTransactions(session)
        logger.info("Fetching Amazon transactions...")
        transactions = amazon_txns.get_transactions()
        logger.info("Fetched %d transactions from Amazon", len(transactions))

        with db.get_db() as conn:
            for txn in transactions:
                try:
                    completed_date = str(txn.completed_date) if txn.completed_date else None
                    db.insert_transaction(
                        conn,
                        order_number=txn.order_number,
                        completed_date=completed_date,
                        grand_total=abs(txn.grand_total) if txn.grand_total else None,
                        payment_method=txn.payment_method,
                        seller=txn.seller,
                        is_refund=txn.is_refund,
                    )
                    results["transactions"] += 1

                except Exception as e:
                    logger.error("Error processing transaction for order %s: %s",
                                 getattr(txn, "order_number", "UNKNOWN"), e)
                    results["errors"] += 1

    except Exception as e:
        logger.error("Failed to fetch transactions: %s", e)
        results["errors"] += 1
        results["fetch_failures"] += 1

    # Log sync result
    if results["fetch_failures"]:
        status = "failed"
    elif results["errors"]:
        status = "partial"
    else:
        status = "success"
    with db.get_db() as conn:
        db.log_sync(conn, results["orders"], results["items"], results["transactions"],
                     status, json.dumps(results))

    logger.info("Scrape complete: %s", results)
    return results
