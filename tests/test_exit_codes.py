"""Exit codes and log hygiene of the sync and the amazon steps, with fake
Simplifi, Firefly and Amazon clients (no network, synthetic data only). State
is in a throwaway Postgres database (tests/_pg.py)."""
import logging
import os
import sys
import unittest
from unittest import mock

import _env  # noqa: F401  (sets STATE_DIR and sys.path)
import _pg  # noqa: E402

import requests  # noqa: E402
from click.testing import CliRunner  # noqa: E402

import db  # noqa: E402
import main as amazon_main  # noqa: E402
import pgstate  # noqa: E402
import scraper  # noqa: E402
import writer  # noqa: E402
import sync_bridge  # noqa: E402

FAKE_LOGIN = "someone@example.invalid"


class CaptureLogs:
    """Collect every formatted log line from the root logger."""

    def __enter__(self):
        self.lines = []
        outer = self

        class H(logging.Handler):
            def emit(self, record):
                outer.lines.append(self.format(record))

        self.h = H(level=logging.DEBUG)
        self.root = logging.getLogger()
        self.old_level = self.root.level
        self.root.addHandler(self.h)
        self.root.setLevel(logging.DEBUG)
        return self

    def __exit__(self, *exc):
        self.root.removeHandler(self.h)
        self.root.setLevel(self.old_level)

    @property
    def text(self):
        return "\n".join(self.lines)


# ---------------------------------------------------------------- amazon ----

class FakeSession:
    def __init__(self, username, password, otp_secret_key=None, config=None):
        self.username = username

    def login(self):
        pass


def _orders(fail):
    class FakeOrders:
        def __init__(self, session):
            pass

        def get_order_history(self, **kwargs):
            if fail:
                raise RuntimeError("synthetic order history failure")
            return []
    return FakeOrders


def _txns(fail):
    class FakeTxns:
        def __init__(self, session):
            pass

        def get_transactions(self, **kwargs):
            if fail:
                raise RuntimeError("synthetic transactions failure")
            return []
    return FakeTxns


AMAZON_ENV = {"AMAZON_USERNAME": FAKE_LOGIN, "AMAZON_PASSWORD": "pw-synthetic",
              "AMAZON_OTP_SECRET_KEY": "otp-synthetic"}


@_pg.require_pg
class TestAmazonScrape(_pg.PgTestCase):
    def run_scrape(self, orders_fail=False, txns_fail=False):
        with mock.patch.dict(os.environ, AMAZON_ENV), \
                mock.patch.object(scraper, "AmazonSession", FakeSession), \
                mock.patch.object(scraper, "AmazonOrders", _orders(orders_fail)), \
                mock.patch.object(scraper, "AmazonTransactions", _txns(txns_fail)), \
                CaptureLogs() as logs:
            result = CliRunner().invoke(amazon_main.cli, ["scrape", "--time-filter", "last30"])
        return result, logs

    def test_success_exits_0_and_hides_login(self):
        result, logs = self.run_scrape()
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("Amazon session authenticated", logs.text)
        for secret in AMAZON_ENV.values():
            self.assertNotIn(secret, logs.text)
            self.assertNotIn(secret, result.output)

    def test_order_fetch_failure_exits_1(self):
        result, logs = self.run_scrape(orders_fail=True)
        self.assertEqual(result.exit_code, 1)
        self.assertIn("Scrape FAILED", logs.text)
        self.assertNotIn(FAKE_LOGIN, logs.text)

    def test_transaction_fetch_failure_exits_1(self):
        result, _ = self.run_scrape(txns_fail=True)
        self.assertEqual(result.exit_code, 1)

    def test_failed_run_is_logged_as_failed(self):
        self.run_scrape(orders_fail=True)
        with db.get_db() as conn:
            row = conn.execute("SELECT status FROM sync_log ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(row["status"], "failed")


@_pg.require_pg
class TestAmazonEnrich(_pg.PgTestCase):
    def setUp(self):
        db.init_db()
        with db.get_db() as conn:
            conn.execute("DELETE FROM matches")
            conn.execute("DELETE FROM transactions")
            for i in range(3):
                tid = db.insert_transaction(conn, order_number=f"T-{i}", completed_date="2026-01-0%d" % (i + 1),
                                            grand_total=10.0 + i)
                db.upsert_match(conn, tid, 1000 + i, f"T-{i}", "matched", 1.0)

    def run_enrich(self, get_transaction):
        client = mock.MagicMock()
        client.get_transaction.side_effect = get_transaction
        with mock.patch.object(writer, "FireflyClient", return_value=client), CaptureLogs() as logs:
            result = CliRunner().invoke(amazon_main.cli, ["enrich", "--commit"])
        return result, logs, client

    def test_all_failed_exits_1(self):
        def boom(_id):
            raise requests.exceptions.ConnectionError("synthetic: firefly down")
        result, logs, _ = self.run_enrich(boom)
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn("Enrich FAILED: all 3 matched records failed", logs.text)

    def test_some_failed_exits_0(self):
        def mixed(fid):
            if fid == 1000:
                raise requests.exceptions.ConnectionError("synthetic")
            return {"attributes": {"transactions": [{"tags": ["amazon-enriched"]}]}}
        result, _, _ = self.run_enrich(mixed)
        self.assertEqual(result.exit_code, 0, result.output)


# ------------------------------------------------------------------ sync ----

class FakeResponse:
    text = "synthetic server error"
    status_code = 500


def http_error():
    return requests.exceptions.HTTPError("500 Server Error", response=FakeResponse())


class FakeSimplifi:
    accounts = []
    txns = []

    def __init__(self):
        pass

    def refresh(self):
        pass

    def get_dataset_id(self):
        return "ds-1"

    def get_categories(self, dataset_id):
        return [{"id": 1, "name": "Cat A"}]

    def get_accounts(self, dataset_id):
        return self.accounts

    def get_transactions(self, dataset_id):
        return self.txns


class FakeFirefly:
    """Firefly with one asset account per created Simplifi account."""
    create_txn_error = None
    create_account_error = None
    put_error = None
    get_account_error = None
    balance = 0.0

    def __init__(self, base_url, token):
        self.created = []
        self.reconcile_fetches = 0
        FakeFirefly.last = self

    def get(self, path, params=None):
        if path == "/about":
            return {"data": {"version": "0.0-test"}}
        if path == "/accounts":
            return {"data": []}
        if path.startswith("/accounts/"):
            self.reconcile_fetches += 1
            if self.get_account_error:
                raise self.get_account_error
            return {"data": {"attributes": {"name": "Test Checking", "current_balance": str(self.balance),
                                            "opening_balance": "0", "opening_balance_date": "2026-01-01"}}}
        raise AssertionError(path)

    def put(self, path, data):
        if self.put_error:
            raise self.put_error
        return {}

    def search_transactions(self, external_id):
        return []

    def create_account(self, **kwargs):
        if self.create_account_error:
            raise self.create_account_error
        return {"data": {"id": "77"}}

    def create_transaction(self, txn):
        if self.create_txn_error:
            raise self.create_txn_error()
        self.created.append(txn)
        return {}


SYNC_ENV = {"SIMPLIFI_CLIENT_ID": "id-synthetic", "SIMPLIFI_CLIENT_SECRET": "secret-synthetic",
            "FIREFLY_TOKEN": "token-synthetic"}


def _sim_txns(n):
    return [{"id": f"s{i}", "accountId": "a1", "amount": -5.0, "type": "CASH_FLOW",
             "postedOn": "2026-01-02", "payee": "Shop", "state": "CLEARED"} for i in range(n)]


def seed_sync_state():
    """Empty Postgres state with a synthetic Simplifi token (what import-state
    leaves for a first run)."""
    _pg.PgTestCase.reset_state()
    pgstate.save_simplifi_token("access-synthetic", "refresh-synthetic")


@_pg.require_pg
class TestSyncExitCodes(_pg.PgTestCase):
    def setUp(self):
        seed_sync_state()
        FakeSimplifi.accounts = [{"id": "a1", "name": "Test Checking", "type": "BANK",
                                  "subType": "CHECKING", "isConnected": True,
                                  "currentBalanceAsOf": 0.0}]
        FakeSimplifi.txns = _sim_txns(2)
        FakeFirefly.create_txn_error = None
        FakeFirefly.create_account_error = None
        FakeFirefly.put_error = None
        FakeFirefly.get_account_error = None
        FakeFirefly.balance = 0.0

    def run_sync(self, argv=()):
        with mock.patch.dict(os.environ, SYNC_ENV), \
                mock.patch.object(sync_bridge, "SimplifiClient", FakeSimplifi), \
                mock.patch.object(sync_bridge, "FireflyClient", FakeFirefly), \
                mock.patch.object(sys, "argv", ["sync_bridge.py", *argv]), \
                CaptureLogs() as logs:
            try:
                sync_bridge.main()
                code = 0
            except SystemExit as e:
                code = e.code
        for secret in SYNC_ENV.values():
            self.assertNotIn(secret, logs.text)
        return code, logs

    def test_success_exits_0(self):
        code, logs = self.run_sync()
        self.assertEqual(code, 0)
        self.assertEqual(len(FakeFirefly.last.created), 2)
        self.assertIn("Sync complete!", logs.text)

    def test_some_txn_errors_exit_0(self):
        FakeSimplifi.txns = _sim_txns(5)
        FakeFirefly.create_txn_error = http_error
        code, logs = self.run_sync()
        self.assertEqual(code, 0)
        self.assertIn("5 errors", logs.text)

    def test_too_many_http_errors_exit_1_without_reconcile(self):
        FakeSimplifi.txns = _sim_txns(sync_bridge.MAX_TXN_ERRORS + 5)
        FakeFirefly.create_txn_error = http_error
        code, logs = self.run_sync()
        self.assertEqual(code, 1)
        self.assertIn("Too many errors! HALTING sync.", logs.text)
        self.assertEqual(FakeFirefly.last.reconcile_fetches, 0)
        state = sync_bridge.load_state()
        self.assertTrue(state["halted"])
        self.assertEqual(state["reason"], "too_many_errors")

    def test_too_many_other_errors_exit_1(self):
        FakeSimplifi.txns = _sim_txns(sync_bridge.MAX_TXN_ERRORS + 5)
        FakeFirefly.create_txn_error = lambda: requests.exceptions.ConnectionError("synthetic")
        code, logs = self.run_sync()
        self.assertEqual(code, 1)
        self.assertIn("Too many errors! HALTING sync.", logs.text)

    def test_validation_failures_exit_1(self):
        FakeSimplifi.txns = [{"id": f"bad{i}"} for i in range(sync_bridge.MAX_VALIDATION_FAILURES + 1)]
        code, _ = self.run_sync()
        self.assertEqual(code, 1)

    def test_drift_alert_exits_0_and_keeps_log_text(self):
        FakeFirefly.balance = 150.0
        code, logs = self.run_sync()
        self.assertEqual(code, 0)
        self.assertIn("  ALERT drift $+150.00: Test Checking (opening 0.00 -> -150.00)", logs.text)

    def test_reconcile_put_failure_exits_1(self):
        FakeFirefly.balance = 5.0
        FakeFirefly.put_error = http_error()
        code, logs = self.run_sync()
        self.assertEqual(code, 1)
        self.assertIn("Sync FAILED: 1 reconciliation failures", logs.text)

    def test_reconcile_fetch_failure_exits_1(self):
        FakeFirefly.get_account_error = requests.exceptions.ConnectionError("synthetic")
        code, _ = self.run_sync()
        self.assertEqual(code, 1)

    def test_account_create_failure_exits_1(self):
        FakeFirefly.create_account_error = http_error()
        code, logs = self.run_sync()
        self.assertEqual(code, 1)
        self.assertIn("1 accounts could not be created", logs.text)

    def test_missing_database_url_exits_2(self):
        with mock.patch.dict(os.environ, {**SYNC_ENV, "DATABASE_URL": ""}), \
                mock.patch.object(sys, "argv", ["sync_bridge.py"]), CaptureLogs() as logs:
            with self.assertRaises(SystemExit) as cm:
                sync_bridge.main()
        self.assertEqual(cm.exception.code, 2)
        self.assertIn("DATABASE_URL", logs.text)

    def test_missing_token_is_an_unhandled_error(self):
        # Unhandled, so the process exits 1 (as v0.1.3 with no token file).
        self.reset_state()
        with self.assertRaises(RuntimeError) as cm:
            sync_bridge.SimplifiClient()
        self.assertIn("import-state", str(cm.exception))

    def test_second_sync_refused_while_one_runs(self):
        other = pgstate.connect()
        try:
            self.assertTrue(pgstate.try_sync_lock(other))
            code, logs = self.run_sync()
            self.assertEqual(code, 1)
            self.assertIn("Another sync is running", logs.text)
        finally:
            other.close()
        code, _ = self.run_sync()
        self.assertEqual(code, 0)

    def test_missing_env_exits_2(self):
        with mock.patch.dict(os.environ, {"SIMPLIFI_CLIENT_ID": "", "SIMPLIFI_CLIENT_SECRET": ""}), \
                mock.patch.object(sys, "argv", ["sync_bridge.py"]):
            with self.assertRaises(SystemExit) as cm:
                sync_bridge.main()
        self.assertEqual(cm.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
