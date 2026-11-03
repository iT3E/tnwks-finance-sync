"""The reconciliation drift alert pushed to Alertmanager: payload shape,
privacy (no account names by default), when it is sent, and that delivery
failures never change the exit code. A local stub HTTP server stands in for
Alertmanager; nothing real is called. Synthetic data only."""
import json
import os
import socket
import sys
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import _env  # noqa: F401  (sets STATE_DIR and sys.path)

import requests  # noqa: E402

import sync_bridge  # noqa: E402
from test_exit_codes import SYNC_ENV, FakeFirefly, FakeSimplifi, _sim_txns  # noqa: E402
from test_exit_codes import CaptureLogs as _CaptureLogs  # noqa: E402

SYNTHETIC_NAME = "Zed Example Checking"


class CaptureLogs(_CaptureLogs):
    """CaptureLogs that also keeps each record's level name."""

    def __enter__(self):
        super().__enter__()
        self.levels = []
        emit = self.h.emit

        def emit_and_record(record):
            self.levels.append(record.levelname)
            emit(record)
        self.h.emit = emit_and_record
        return self


class StubAlertmanager:
    """Records every request; answers with `status`."""

    def __init__(self, status=200):
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length)
                outer.requests.append({"path": self.path,
                                       "content_type": self.headers.get("Content-Type"),
                                       "body": body.decode()})
                self.send_response(outer.status)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        self.status = status
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


def closed_port_url():
    """A localhost URL nothing listens on (connection refused)."""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return f"http://127.0.0.1:{port}"


class NamedFirefly(FakeFirefly):
    """FakeFirefly whose account has a distinctive synthetic name."""

    def get(self, path, params=None):
        data = super().get(path, params)
        if path.startswith("/accounts/"):
            data["data"]["attributes"]["name"] = SYNTHETIC_NAME
        return data


class TestBuildDriftAlert(unittest.TestCase):
    ALERTS = [{"name": SYNTHETIC_NAME, "drift": 150.0},
              {"name": "Other Example Card", "drift": -250.5}]
    NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)

    def test_payload_shape_and_labels(self):
        payload = sync_bridge.build_drift_alert(self.ALERTS, now=self.NOW, namespace="finance")
        self.assertIsInstance(payload, list)
        self.assertEqual(len(payload), 1)
        alert = payload[0]
        self.assertEqual(set(alert), {"labels", "annotations", "startsAt", "endsAt"})
        self.assertEqual(alert["labels"], {"alertname": "FinanceReconciliationDrift",
                                           "severity": "warning", "namespace": "finance",
                                           "job": "finance-sync"})
        self.assertEqual(set(alert["annotations"]), {"summary", "description"})
        self.assertEqual(alert["annotations"]["summary"],
                         "Reconciliation drift over $100 on 2 account(s), corrected")
        desc = alert["annotations"]["description"]
        self.assertIn("Largest absolute drift $250.50", desc)
        self.assertIn("total absolute drift $400.50", desc)
        self.assertEqual(alert["startsAt"], "2026-01-02T03:04:05Z")
        self.assertEqual(alert["endsAt"], "2026-01-02T09:04:05Z")
        starts = datetime.fromisoformat(alert["startsAt"].replace("Z", "+00:00"))
        ends = datetime.fromisoformat(alert["endsAt"].replace("Z", "+00:00"))
        self.assertEqual(ends - starts, timedelta(hours=6))
        json.dumps(payload)  # serializable

    def test_no_namespace_label_without_namespace(self):
        alert = sync_bridge.build_drift_alert(self.ALERTS, now=self.NOW)[0]
        self.assertNotIn("namespace", alert["labels"])

    def test_default_has_no_account_names(self):
        text = json.dumps(sync_bridge.build_drift_alert(self.ALERTS, now=self.NOW))
        for a in self.ALERTS:
            self.assertNotIn(a["name"], text)

    def test_names_mode_includes_names(self):
        alert = sync_bridge.build_drift_alert(self.ALERTS, now=self.NOW, detail="names")[0]
        desc = alert["annotations"]["description"]
        self.assertIn(f"{SYNTHETIC_NAME} $+150.00", desc)
        self.assertIn("Other Example Card $-250.50", desc)
        # Names never go into labels or the summary.
        self.assertNotIn(SYNTHETIC_NAME, json.dumps(alert["labels"]))
        self.assertNotIn(SYNTHETIC_NAME, alert["annotations"]["summary"])

    def test_detail_env(self):
        for value, want in (("", "counts"), ("counts", "counts"), ("names", "names"),
                            (" Names ", "names"), ("everything", "counts")):
            with mock.patch.dict(os.environ, {"DRIFT_ALERT_DETAIL": value}):
                self.assertEqual(sync_bridge.drift_alert_detail(), want, value)

    def test_push_uses_10s_timeout_once(self):
        with mock.patch.dict(os.environ, {"ALERTMANAGER_URL": "http://am.invalid:9093/"}), \
                mock.patch.object(sync_bridge.requests, "post") as post:
            post.return_value.status_code = 200
            self.assertTrue(sync_bridge.push_drift_alert(self.ALERTS))
        post.assert_called_once()
        args, kwargs = post.call_args
        self.assertEqual(args[0], "http://am.invalid:9093/api/v2/alerts")
        self.assertEqual(kwargs["timeout"], 10)

    def test_push_timeout_is_a_warning(self):
        with mock.patch.dict(os.environ, {"ALERTMANAGER_URL": "http://am.invalid:9093"}), \
                mock.patch.object(sync_bridge.requests, "post",
                                  side_effect=requests.exceptions.Timeout("synthetic")) as post, \
                CaptureLogs() as logs:
            self.assertFalse(sync_bridge.push_drift_alert(self.ALERTS))
        post.assert_called_once()
        self.assertIn("WARNING", logs.levels)
        self.assertIn("Drift alert not delivered: Timeout", logs.text)


class TestDriftAlertInSync(unittest.TestCase):
    def setUp(self):
        for f in (sync_bridge.STATE_FILE, sync_bridge.ACCOUNT_MAP_FILE, sync_bridge.CATEGORY_MAP_FILE):
            Path(f).unlink(missing_ok=True)
        FakeSimplifi.accounts = [{"id": "a1", "name": SYNTHETIC_NAME, "type": "BANK",
                                  "subType": "CHECKING", "isConnected": True,
                                  "currentBalanceAsOf": 0.0}]
        FakeSimplifi.txns = _sim_txns(2)
        FakeFirefly.create_txn_error = None
        FakeFirefly.create_account_error = None
        FakeFirefly.put_error = None
        FakeFirefly.get_account_error = None
        FakeFirefly.balance = 150.0  # drift $+150.00, over the threshold

    def run_sync(self, env):
        full_env = {**SYNC_ENV, **env}
        with mock.patch.dict(os.environ, full_env), \
                mock.patch.object(sync_bridge, "SimplifiClient", FakeSimplifi), \
                mock.patch.object(sync_bridge, "FireflyClient", NamedFirefly), \
                mock.patch.object(sys, "argv", ["sync_bridge.py"]), \
                CaptureLogs() as logs:
            try:
                sync_bridge.main()
                code = 0
            except SystemExit as e:
                code = e.code
        for secret in SYNC_ENV.values():
            self.assertNotIn(secret, logs.text)
        return code, logs

    def test_default_post_has_counts_not_names(self):
        with StubAlertmanager() as am:
            code, logs = self.run_sync({"ALERTMANAGER_URL": am.url, "POD_NAMESPACE": "finance"})
        self.assertEqual(code, 0)
        self.assertEqual(len(am.requests), 1)
        req = am.requests[0]
        self.assertEqual(req["path"], "/api/v2/alerts")
        self.assertEqual(req["content_type"], "application/json")
        self.assertNotIn(SYNTHETIC_NAME, req["body"])
        payload = json.loads(req["body"])
        self.assertEqual(payload[0]["labels"], {"alertname": "FinanceReconciliationDrift",
                                                "severity": "warning", "namespace": "finance",
                                                "job": "finance-sync"})
        self.assertEqual(payload[0]["annotations"]["summary"],
                         "Reconciliation drift over $100 on 1 account(s), corrected")
        self.assertIn("Largest absolute drift $150.00", payload[0]["annotations"]["description"])
        # The log keeps the full per-account detail, unchanged.
        self.assertIn(f"  ALERT drift $+150.00: {SYNTHETIC_NAME} (opening 0.00 -> -150.00)", logs.text)
        self.assertIn("Drift alert sent to Alertmanager (1 account(s))", logs.text)

    def test_names_mode_post_includes_names(self):
        with StubAlertmanager() as am:
            code, _ = self.run_sync({"ALERTMANAGER_URL": am.url, "DRIFT_ALERT_DETAIL": "names"})
        self.assertEqual(code, 0)
        self.assertEqual(len(am.requests), 1)
        payload = json.loads(am.requests[0]["body"])
        self.assertIn(f"{SYNTHETIC_NAME} $+150.00", payload[0]["annotations"]["description"])
        self.assertNotIn("namespace", payload[0]["labels"])

    def test_no_post_without_url(self):
        with StubAlertmanager() as am, \
                mock.patch.object(sync_bridge.requests, "post", wraps=requests.post) as post:
            code, logs = self.run_sync({"ALERTMANAGER_URL": ""})
        self.assertEqual(code, 0)
        post.assert_not_called()
        self.assertEqual(am.requests, [])
        self.assertIn("ALERT drift $+150.00", logs.text)

    def test_no_post_without_drift(self):
        for balance in (0.0, 5.0, 99.99):  # in sync, and corrected below the threshold
            FakeFirefly.balance = balance
            with self.subTest(balance=balance), StubAlertmanager() as am:
                code, logs = self.run_sync({"ALERTMANAGER_URL": am.url})
                self.assertEqual(code, 0)
                self.assertEqual(am.requests, [])
                self.assertNotIn("ALERT drift", logs.text)

    def test_http_error_keeps_exit_0(self):
        with StubAlertmanager(status=500) as am:
            code, logs = self.run_sync({"ALERTMANAGER_URL": am.url})
        self.assertEqual(code, 0)
        self.assertEqual(len(am.requests), 1)  # one attempt, no retries
        self.assertIn("Drift alert not delivered: Alertmanager answered HTTP 500", logs.text)
        self.assertIn("WARNING", logs.levels)
        self.assertIn("Sync complete!", logs.text)

    def test_connection_refused_keeps_exit_0_and_hides_url(self):
        url = closed_port_url().replace("http://", "http://am-user:am-pass-synthetic@")
        code, logs = self.run_sync({"ALERTMANAGER_URL": url})
        self.assertEqual(code, 0)
        self.assertIn("Drift alert not delivered: ConnectionError", logs.text)
        self.assertNotIn("am-pass-synthetic", logs.text)
        self.assertIn("Sync complete!", logs.text)

    def test_post_failure_keeps_exit_1(self):
        # A reconciliation failure still exits 1 whether or not the alert lands.
        FakeSimplifi.accounts.append({"id": "a2", "name": "Second Example", "type": "BANK",
                                      "subType": "SAVINGS", "isConnected": True,
                                      "currentBalanceAsOf": 0.0})
        calls = {"n": 0}
        orig_put = FakeFirefly.put

        def put_second_fails(self, path, data):
            calls["n"] += 1
            if calls["n"] == 2:
                raise requests.exceptions.ConnectionError("synthetic")
            return orig_put(self, path, data)

        with mock.patch.object(FakeFirefly, "put", put_second_fails):
            for url in (None, closed_port_url()):
                calls["n"] = 0
                with self.subTest(url=url):
                    env = {"ALERTMANAGER_URL": url} if url else {"ALERTMANAGER_URL": ""}
                    code, logs = self.run_sync(env)
                    self.assertEqual(code, 1)
                    self.assertIn("Sync FAILED: 1 reconciliation failures", logs.text)


if __name__ == "__main__":
    unittest.main()
