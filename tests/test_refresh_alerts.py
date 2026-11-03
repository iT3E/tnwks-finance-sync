"""The refresh-wait alerts pushed to Alertmanager: FinanceBankConnectionBroken
(one per broken account, labelled by a hash of the account id) and
FinanceRefreshTimeout. Payload shape, privacy (no account names by default),
when they are sent, and that delivery failures never change the exit code or
the existing log lines. A local stub HTTP server stands in for Alertmanager;
nothing real is called. Synthetic data only."""
import hashlib
import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import _env  # noqa: F401  (sets STATE_DIR and sys.path)

import requests  # noqa: E402

import sync_bridge  # noqa: E402
from test_drift_alert import CaptureLogs, StubAlertmanager, closed_port_url  # noqa: E402
from test_exit_codes import SYNC_ENV, FakeFirefly, FakeSimplifi, _sim_txns  # noqa: E402

BROKEN_NAME_1 = "Zed Example Old Savings"
BROKEN_NAME_2 = "Quux Example Card"
INSTITUTION_NAMES = ("Example Bank One", "Example Bank Two", "Example Fresh A", "Example Fresh B")
BROKEN_LAST_OK = "2026-08-26T17:54:46Z"
FUTURE = "2099-01-01T00:00:00Z"   # refreshed "after" the run started
PAST = "2020-01-01T00:00:00Z"     # never refreshed during the run

ALL_LABELS_BROKEN = {"alertname", "severity", "job", "namespace", "connection"}


def cid(account_id):
    return hashlib.sha256(str(account_id).encode()).hexdigest()[:10]


def broken_account(account_id, name, status="ACCOUNT_NOT_FOUND", last_ok=BROKEN_LAST_OK,
                   login="L2", atype="BANK"):
    return {"id": account_id, "name": name, "type": atype, "subType": "SAVINGS",
            "isConnected": True, "institutionLoginId": login,
            "lastSuccessfulRefreshAt": last_ok,
            "cpData": {"aggregators": [{"aggStatus": status}]}}


def healthy_account(account_id="a1", name="Test Checking", last_ok=FUTURE, login="L1"):
    return {"id": account_id, "name": name, "type": "BANK", "subType": "CHECKING",
            "isConnected": True, "institutionLoginId": login,
            "lastSuccessfulRefreshAt": last_ok, "currentBalanceAsOf": 0.0,
            "cpData": {"aggregators": [{"aggStatus": "OK"}]}}


def fresh_account(account_id, login):
    """An account at an institution Simplifi answers ACCEPTED_NO_ACTION for."""
    return {"id": account_id, "name": f"Fresh {account_id}", "type": "BANK",
            "subType": "CHECKING", "isConnected": True, "institutionLoginId": login,
            "lastSuccessfulRefreshAt": PAST, "currentBalanceAsOf": None}


class RefreshSimplifi(FakeSimplifi):
    """FakeSimplifi with the refresh endpoints. The account-derived methods
    (get_broken_accounts, get_oldest_refresh_time, ...) are the real ones."""
    logins = []
    refresh_status = {}
    broken_error = None

    broken_agg_status = staticmethod(sync_bridge.SimplifiClient.broken_agg_status)
    _real_get_broken_accounts = sync_bridge.SimplifiClient.get_broken_accounts
    get_oldest_refresh_time = sync_bridge.SimplifiClient.get_oldest_refresh_time
    get_bank_institution_login_ids = sync_bridge.SimplifiClient.get_bank_institution_login_ids

    def get_broken_accounts(self, dataset_id):
        if self.broken_error:
            raise self.broken_error
        return self._real_get_broken_accounts(dataset_id)

    def get_institution_logins(self, dataset_id):
        return self.logins

    def trigger_refresh(self, dataset_id, login_id):
        return self.refresh_status.get(login_id, "ACCEPTED")


def reset_fakes():
    for f in (sync_bridge.STATE_FILE, sync_bridge.ACCOUNT_MAP_FILE, sync_bridge.CATEGORY_MAP_FILE):
        Path(f).unlink(missing_ok=True)
    sync_bridge.FRESH_LOGIN_IDS.clear()
    sync_bridge.REFRESH_COUNTS.update(triggered=None, already_fresh=None)
    RefreshSimplifi.accounts = [healthy_account()]
    RefreshSimplifi.txns = _sim_txns(2)
    RefreshSimplifi.logins = [{"id": "L1", "name": INSTITUTION_NAMES[0], "isConnected": True},
                              {"id": "L2", "name": INSTITUTION_NAMES[1], "isConnected": True}]
    RefreshSimplifi.refresh_status = {}
    RefreshSimplifi.broken_error = None
    FakeFirefly.create_txn_error = None
    FakeFirefly.create_account_error = None
    FakeFirefly.put_error = None
    FakeFirefly.get_account_error = None
    FakeFirefly.balance = 0.0  # no drift: only the refresh alerts can be posted


def run_sync(testcase, env, timeout=None):
    argv = ["sync_bridge.py", "--refresh"]
    if timeout is not None:
        argv += ["--refresh-timeout", str(timeout)]
    with mock.patch.dict(os.environ, {**SYNC_ENV, **env}), \
            mock.patch.object(sync_bridge, "SimplifiClient", RefreshSimplifi), \
            mock.patch.object(sync_bridge, "FireflyClient", FakeFirefly), \
            mock.patch.object(sync_bridge.time, "sleep", lambda s: None), \
            mock.patch.object(sys, "argv", argv), \
            CaptureLogs() as logs:
        try:
            sync_bridge.main()
            code = 0
        except SystemExit as e:
            code = e.code
    for secret in SYNC_ENV.values():
        testcase.assertNotIn(secret, logs.text)
    return code, logs


def levels_of(logs, text):
    """Level names of the log lines that contain text."""
    return [lvl for lvl, line in zip(logs.levels, logs.lines) if text in line]


def bodies(am):
    return [json.loads(r["body"]) for r in am.requests]


# ------------------------------------------------------------ payloads ----

class TestBuildBrokenConnectionAlerts(unittest.TestCase):
    NOW = datetime(2026, 11, 2, 14, 0, 0, tzinfo=timezone.utc)
    BROKEN = [{"id": "acct-1001", "name": BROKEN_NAME_1, "status": "ACCOUNT_NOT_FOUND",
               "last_ok": BROKEN_LAST_OK},
              {"id": 2002, "name": BROKEN_NAME_2, "status": "FI_WEBSITE_UNAVAILABLE",
               "last_ok": "2026-10-31T18:00:12Z"}]

    def build(self, broken=None, **kw):
        kw.setdefault("now", self.NOW)
        return sync_bridge.build_broken_connection_alerts(
            self.BROKEN if broken is None else broken, **kw)

    def test_one_alert_per_account_shape_and_labels(self):
        payload = self.build(namespace="finance")
        self.assertIsInstance(payload, list)
        self.assertEqual(len(payload), 2)
        for alert, b in zip(payload, self.BROKEN):
            self.assertEqual(set(alert), {"labels", "annotations", "startsAt", "endsAt"})
            self.assertEqual(alert["labels"], {"alertname": "FinanceBankConnectionBroken",
                                               "severity": "warning", "job": "finance-sync",
                                               "namespace": "finance", "connection": cid(b["id"])})
            self.assertEqual(set(alert["annotations"]), {"summary", "description"})
            self.assertEqual(alert["startsAt"], "2026-11-02T14:00:00Z")
            self.assertEqual(alert["endsAt"], "2026-11-03T16:00:00Z")
            starts = datetime.fromisoformat(alert["startsAt"].replace("Z", "+00:00"))
            ends = datetime.fromisoformat(alert["endsAt"].replace("Z", "+00:00"))
            self.assertEqual(ends - starts, timedelta(hours=26))
        first, second = payload
        self.assertEqual(first["annotations"]["summary"],
                         "A bank connection in Simplifi is broken (no refresh since 2026-08-26)")
        d1 = first["annotations"]["description"]
        self.assertIn("aggStatus=ACCOUNT_NOT_FOUND", d1)
        self.assertIn("Last successful refresh 2026-08-26 (67 days ago).", d1)
        self.assertIn(f"silence connection={cid('acct-1001')}", d1)
        self.assertEqual(second["annotations"]["summary"],
                         "A bank connection in Simplifi is broken (no refresh since 2026-10-31)")
        d2 = second["annotations"]["description"]
        self.assertIn("aggStatus=FI_WEBSITE_UNAVAILABLE", d2)
        self.assertIn("Last successful refresh 2026-10-31 (1 days ago).", d2)
        json.dumps(payload)  # serializable

    def test_connection_is_sha256_of_the_id(self):
        self.assertEqual(sync_bridge.connection_id("acct-1001"),
                         hashlib.sha256(b"acct-1001").hexdigest()[:10])
        self.assertEqual(sync_bridge.connection_id(2002), sync_bridge.connection_id("2002"))
        label = self.build()[0]["labels"]["connection"]
        self.assertEqual(len(label), 10)
        self.assertRegex(label, r"^[0-9a-f]{10}$")
        self.assertNotEqual(label, hashlib.sha256(BROKEN_NAME_1.encode()).hexdigest()[:10])

    def test_connection_stable_and_from_id_not_name(self):
        one = dict(self.BROKEN[0])
        later = self.build([one], now=self.NOW + timedelta(days=3))[0]["labels"]["connection"]
        self.assertEqual(self.build([one])[0]["labels"]["connection"], later)
        renamed = dict(one, name="Renamed Example", status="OTHER", last_ok=None)
        self.assertEqual(self.build([renamed])[0]["labels"]["connection"], later)
        other_id = dict(one, id="acct-9999")
        self.assertNotEqual(self.build([other_id])[0]["labels"]["connection"], later)

    def test_default_has_no_names(self):
        text = json.dumps(self.build(namespace="finance"))
        for name in (BROKEN_NAME_1, BROKEN_NAME_2):
            self.assertNotIn(name, text)

    def test_names_mode_only_in_description(self):
        payload = self.build(detail="names")
        for alert, b in zip(payload, self.BROKEN):
            self.assertTrue(alert["annotations"]["description"].endswith(f" Account: {b['name']}."))
            self.assertNotIn(b["name"], json.dumps(alert["labels"]))
            self.assertNotIn(b["name"], alert["annotations"]["summary"])

    def test_no_namespace_label_without_namespace(self):
        for alert in self.build():
            self.assertEqual(set(alert["labels"]), ALL_LABELS_BROKEN - {"namespace"})

    def test_missing_or_bad_last_refresh(self):
        for last_ok in (None, "", "not-a-date"):
            alert = self.build([dict(self.BROKEN[0], last_ok=last_ok)])[0]
            self.assertEqual(alert["annotations"]["summary"],
                             "A bank connection in Simplifi is broken (no successful refresh on record)")
            self.assertIn("No successful refresh on record.", alert["annotations"]["description"])

    def test_nothing_broken_is_empty(self):
        self.assertEqual(self.build([]), [])


class TestBuildRefreshTimeoutAlert(unittest.TestCase):
    NOW = datetime(2026, 10, 4, 13, 5, 5, tzinfo=timezone.utc)

    def test_shape_labels_and_counts(self):
        payload = sync_bridge.build_refresh_timeout_alert(300, 9, 2, now=self.NOW,
                                                          namespace="finance")
        self.assertIsInstance(payload, list)
        self.assertEqual(len(payload), 1)
        alert = payload[0]
        self.assertEqual(set(alert), {"labels", "annotations", "startsAt", "endsAt"})
        self.assertEqual(alert["labels"], {"alertname": "FinanceRefreshTimeout",
                                           "severity": "warning", "job": "finance-sync",
                                           "namespace": "finance"})
        self.assertEqual(alert["annotations"]["summary"],
                         "Simplifi refresh wait timed out after 300s; "
                         "the sync used potentially stale data")
        desc = alert["annotations"]["description"]
        self.assertIn("waited 300s", desc)
        self.assertIn("Refresh: 9 triggered, 2 already fresh.", desc)
        self.assertIn("Already fresh above 0 matches an old bug", desc)
        self.assertEqual(alert["startsAt"], "2026-10-04T13:05:05Z")
        self.assertEqual(alert["endsAt"], "2026-10-04T19:05:05Z")
        json.dumps(payload)

    def test_zero_already_fresh_is_not_the_old_bug(self):
        alert = sync_bridge.build_refresh_timeout_alert(120, 11, 0, now=self.NOW)[0]
        desc = alert["annotations"]["description"]
        self.assertIn("Refresh: 11 triggered, 0 already fresh.", desc)
        self.assertIn("this is not the old already-fresh wait bug", desc)
        self.assertNotIn("namespace", alert["labels"])

    def test_unknown_counts(self):
        alert = sync_bridge.build_refresh_timeout_alert(60, None, None, now=self.NOW)[0]
        self.assertIn("Refresh: unknown triggered, unknown already fresh.",
                      alert["annotations"]["description"])

    def test_push_uses_10s_timeout_once(self):
        with mock.patch.dict(os.environ, {"ALERTMANAGER_URL": "http://am.invalid:9093/"}), \
                mock.patch.object(sync_bridge.requests, "post") as post:
            post.return_value.status_code = 200
            self.assertTrue(sync_bridge.push_refresh_timeout_alert(300, 1, 2))
            self.assertTrue(sync_bridge.push_broken_connection_alerts(
                TestBuildBrokenConnectionAlerts.BROKEN))
        self.assertEqual(post.call_count, 2)  # one per push, no retries
        for args, kwargs in post.call_args_list:
            self.assertEqual(args[0], "http://am.invalid:9093/api/v2/alerts")
            self.assertEqual(kwargs["timeout"], 10)
        self.assertEqual(len(post.call_args_list[1].kwargs["json"]), 2)

    def test_push_timeout_is_a_warning(self):
        with mock.patch.dict(os.environ, {"ALERTMANAGER_URL": "http://am.invalid:9093"}), \
                mock.patch.object(sync_bridge.requests, "post",
                                  side_effect=requests.exceptions.Timeout("synthetic")) as post, \
                CaptureLogs() as logs:
            self.assertFalse(sync_bridge.push_refresh_timeout_alert(300, 1, 2))
            self.assertFalse(sync_bridge.push_broken_connection_alerts(
                TestBuildBrokenConnectionAlerts.BROKEN))
        self.assertEqual(post.call_count, 2)
        self.assertEqual(logs.levels.count("WARNING"), 2)
        self.assertIn("Refresh timeout alert not delivered: Timeout", logs.text)
        self.assertIn("Broken connection alert not delivered: Timeout", logs.text)

    def test_build_error_is_a_warning(self):
        with mock.patch.dict(os.environ, {"ALERTMANAGER_URL": "http://am.invalid:9093"}), \
                mock.patch.object(sync_bridge.requests, "post") as post, \
                CaptureLogs() as logs:
            self.assertFalse(sync_bridge.push_broken_connection_alerts([None]))
        post.assert_not_called()
        self.assertIn("Broken connection alert not delivered:", logs.text)


# ------------------------------------------------------- in the sync run ----

class TestRefreshAlertsInSync(unittest.TestCase):
    def setUp(self):
        reset_fakes()

    def add_broken(self):
        RefreshSimplifi.accounts += [broken_account("acct-1001", BROKEN_NAME_1),
                                     broken_account("acct-2002", BROKEN_NAME_2,
                                                    status="FI_WEBSITE_UNAVAILABLE",
                                                    last_ok="2026-10-31T18:00:12Z",
                                                    atype="CREDIT")]

    def test_one_alert_per_broken_account(self):
        self.add_broken()
        with StubAlertmanager() as am:
            code, logs = run_sync(self, {"ALERTMANAGER_URL": am.url, "POD_NAMESPACE": "finance"})
        self.assertEqual(code, 0)
        self.assertEqual(len(am.requests), 1)  # one POST, wait succeeded: no timeout alert
        req = am.requests[0]
        self.assertEqual(req["path"], "/api/v2/alerts")
        self.assertEqual(req["content_type"], "application/json")
        for name in (BROKEN_NAME_1, BROKEN_NAME_2, *INSTITUTION_NAMES):
            self.assertNotIn(name, req["body"])
        payload = json.loads(req["body"])
        self.assertEqual(len(payload), 2)
        self.assertEqual([a["labels"] for a in payload], [
            {"alertname": "FinanceBankConnectionBroken", "severity": "warning",
             "job": "finance-sync", "namespace": "finance", "connection": cid("acct-1001")},
            {"alertname": "FinanceBankConnectionBroken", "severity": "warning",
             "job": "finance-sync", "namespace": "finance", "connection": cid("acct-2002")},
        ])
        self.assertIn("aggStatus=ACCOUNT_NOT_FOUND", payload[0]["annotations"]["description"])
        # The log lines are unchanged and still carry the names.
        self.assertIn(f"BROKEN CONNECTION (excluded from wait): {BROKEN_NAME_1} "
                      f"aggStatus=ACCOUNT_NOT_FOUND last successful refresh {BROKEN_LAST_OK}",
                      logs.text)
        self.assertIn(f"BROKEN CONNECTION (excluded from wait): {BROKEN_NAME_2} "
                      f"aggStatus=FI_WEBSITE_UNAVAILABLE last successful refresh "
                      f"2026-10-31T18:00:12Z", logs.text)
        self.assertEqual(levels_of(logs, "BROKEN CONNECTION (excluded from wait): "),
                         ["WARNING", "WARNING"])
        self.assertIn("Broken connection alert sent to Alertmanager (2 connection(s))", logs.text)
        self.assertIn("All refreshes complete.", logs.text)
        self.assertIn("Sync complete!", logs.text)

    def test_connection_stable_across_runs(self):
        self.add_broken()
        labels = []
        for _ in range(2):
            reset_fakes()
            self.add_broken()
            if labels:  # second run: the names changed, the ids did not
                for a in RefreshSimplifi.accounts[1:]:
                    a["name"] = a["name"] + " Renamed"
            with StubAlertmanager() as am:
                code, _ = run_sync(self, {"ALERTMANAGER_URL": am.url})
            self.assertEqual(code, 0)
            labels.append([a["labels"]["connection"] for a in bodies(am)[0]])
        self.assertEqual(labels[0], labels[1])
        self.assertEqual(labels[0], [cid("acct-1001"), cid("acct-2002")])

    def test_names_mode_names_only_in_description(self):
        self.add_broken()
        with StubAlertmanager() as am:
            code, _ = run_sync(self, {"ALERTMANAGER_URL": am.url, "DRIFT_ALERT_DETAIL": "names"})
        self.assertEqual(code, 0)
        payload = bodies(am)[0]
        self.assertTrue(payload[0]["annotations"]["description"].endswith(f"Account: {BROKEN_NAME_1}."))
        self.assertTrue(payload[1]["annotations"]["description"].endswith(f"Account: {BROKEN_NAME_2}."))
        for alert in payload:
            self.assertNotIn("namespace", alert["labels"])
            for name in (BROKEN_NAME_1, BROKEN_NAME_2):
                self.assertNotIn(name, json.dumps(alert["labels"]))
                self.assertNotIn(name, alert["annotations"]["summary"])

    def test_ignored_accounts_do_not_alert(self):
        # Broken but not bank/credit, or not synced: not a BROKEN CONNECTION line, no alert.
        RefreshSimplifi.accounts += [broken_account("inv-1", "Example Brokerage", atype="INVESTMENT"),
                                     dict(broken_account("ns-1", "Example Unsynced"), isNotSynced=True)]
        with StubAlertmanager() as am:
            code, logs = run_sync(self, {"ALERTMANAGER_URL": am.url})
        self.assertEqual(code, 0)
        self.assertEqual(am.requests, [])
        self.assertNotIn("BROKEN CONNECTION", logs.text)

    def test_nothing_broken_and_wait_succeeded_posts_nothing(self):
        with StubAlertmanager() as am, \
                mock.patch.object(sync_bridge.requests, "post", wraps=requests.post) as post:
            code, logs = run_sync(self, {"ALERTMANAGER_URL": am.url, "POD_NAMESPACE": "finance"})
        self.assertEqual(code, 0)
        post.assert_not_called()
        self.assertEqual(am.requests, [])
        self.assertIn("All refreshes complete.", logs.text)
        self.assertNotIn("alert sent", logs.text)
        self.assertNotIn("not delivered", logs.text)

    def test_no_post_without_url(self):
        self.add_broken()
        RefreshSimplifi.accounts[0]["lastSuccessfulRefreshAt"] = PAST
        with mock.patch.object(sync_bridge.requests, "post") as post:
            code, logs = run_sync(self, {"ALERTMANAGER_URL": ""}, timeout=0)
        self.assertEqual(code, 0)
        post.assert_not_called()
        self.assertIn(f"BROKEN CONNECTION (excluded from wait): {BROKEN_NAME_1} ", logs.text)
        self.assertIn("Refresh wait timed out after 0s", logs.text)

    def test_broken_check_error_posts_no_broken_alert(self):
        self.add_broken()
        RefreshSimplifi.broken_error = requests.exceptions.ConnectionError("synthetic")
        with StubAlertmanager() as am:
            code, logs = run_sync(self, {"ALERTMANAGER_URL": am.url})
        self.assertEqual(code, 0)
        self.assertEqual(am.requests, [])
        self.assertIn("Could not check for broken connections: synthetic", logs.text)

    def test_refresh_timeout_alert(self):
        # The 2026-10-04 signature: a timeout with 2 institutions already fresh.
        RefreshSimplifi.accounts[0]["lastSuccessfulRefreshAt"] = PAST
        RefreshSimplifi.accounts += [fresh_account("f1", "L3"), fresh_account("f2", "L4")]
        RefreshSimplifi.logins += [{"id": "L3", "name": INSTITUTION_NAMES[2], "isConnected": True},
                                   {"id": "L4", "name": INSTITUTION_NAMES[3], "isConnected": True}]
        RefreshSimplifi.refresh_status = {"L3": "ACCEPTED_NO_ACTION", "L4": "ACCEPTED_NO_ACTION"}
        with StubAlertmanager() as am:
            code, logs = run_sync(self, {"ALERTMANAGER_URL": am.url, "POD_NAMESPACE": "finance"},
                                  timeout=0)
        self.assertEqual(code, 0)
        self.assertEqual(len(am.requests), 1)
        payload = bodies(am)[0]
        self.assertEqual(len(payload), 1)
        self.assertEqual(payload[0]["labels"], {"alertname": "FinanceRefreshTimeout",
                                                "severity": "warning", "job": "finance-sync",
                                                "namespace": "finance"})
        desc = payload[0]["annotations"]["description"]
        self.assertIn("waited 0s", desc)
        # L2 has no bank account in this fixture, so only L1 is triggered.
        self.assertIn("Refresh: 1 triggered, 2 already fresh.", desc)
        self.assertIn("Already fresh above 0 matches an old bug", desc)
        for name in INSTITUTION_NAMES:
            self.assertNotIn(name, am.requests[0]["body"])
        starts = datetime.fromisoformat(payload[0]["startsAt"].replace("Z", "+00:00"))
        ends = datetime.fromisoformat(payload[0]["endsAt"].replace("Z", "+00:00"))
        self.assertEqual(ends - starts, timedelta(hours=6))
        # Log text unchanged.
        self.assertIn("Refresh: 1 triggered, 2 already fresh", logs.text)
        self.assertEqual(levels_of(logs, "Refresh wait timed out after 0s"), ["WARNING"])
        self.assertIn("Proceeding with potentially stale data", logs.text)
        self.assertIn("Refresh timeout alert sent to Alertmanager", logs.text)
        self.assertIn("Sync complete!", logs.text)

    def test_timeout_with_broken_posts_both(self):
        self.add_broken()
        RefreshSimplifi.accounts[0]["lastSuccessfulRefreshAt"] = PAST
        with StubAlertmanager() as am:
            code, _ = run_sync(self, {"ALERTMANAGER_URL": am.url}, timeout=0)
        self.assertEqual(code, 0)
        names = [[a["labels"]["alertname"] for a in p] for p in bodies(am)]
        self.assertEqual(names, [["FinanceBankConnectionBroken"] * 2, ["FinanceRefreshTimeout"]])
        self.assertIn("Refresh: 2 triggered, 0 already fresh.",
                      bodies(am)[1][0]["annotations"]["description"])

    def test_no_wait_no_alerts(self):
        # Every institution already fresh: no wait, so no broken check and no timeout.
        self.add_broken()
        RefreshSimplifi.refresh_status = {"L1": "ACCEPTED_NO_ACTION", "L2": "ACCEPTED_NO_ACTION"}
        with StubAlertmanager() as am:
            code, logs = run_sync(self, {"ALERTMANAGER_URL": am.url})
        self.assertEqual(code, 0)
        self.assertEqual(am.requests, [])
        self.assertIn("All institutions already fresh: no wait needed", logs.text)

    def test_http_error_keeps_exit_0(self):
        self.add_broken()
        RefreshSimplifi.accounts[0]["lastSuccessfulRefreshAt"] = PAST
        with StubAlertmanager(status=500) as am:
            code, logs = run_sync(self, {"ALERTMANAGER_URL": am.url}, timeout=0)
        self.assertEqual(code, 0)
        self.assertEqual(len(am.requests), 2)  # one attempt each, no retries
        self.assertIn("Broken connection alert not delivered: Alertmanager answered HTTP 500", logs.text)
        self.assertIn("Refresh timeout alert not delivered: Alertmanager answered HTTP 500", logs.text)
        self.assertEqual(levels_of(logs, "alert not delivered"), ["WARNING", "WARNING"])
        self.assertIn("Sync complete!", logs.text)

    def test_connection_refused_keeps_exit_0_and_hides_url(self):
        self.add_broken()
        RefreshSimplifi.accounts[0]["lastSuccessfulRefreshAt"] = PAST
        url = closed_port_url().replace("http://", "http://am-user:am-pass-synthetic@")
        code, logs = run_sync(self, {"ALERTMANAGER_URL": url}, timeout=0)
        self.assertEqual(code, 0)
        self.assertIn("Broken connection alert not delivered: ConnectionError", logs.text)
        self.assertIn("Refresh timeout alert not delivered: ConnectionError", logs.text)
        self.assertEqual(levels_of(logs, "alert not delivered"), ["WARNING", "WARNING"])
        self.assertNotIn("am-pass-synthetic", logs.text)
        self.assertIn("Sync complete!", logs.text)

    def test_post_failure_keeps_exit_1(self):
        # A failing sync still exits 1 whether or not the alerts land.
        self.add_broken()
        RefreshSimplifi.accounts[0]["lastSuccessfulRefreshAt"] = PAST
        FakeFirefly.get_account_error = requests.exceptions.ConnectionError("synthetic")
        for status in (None, 200, 500):
            with self.subTest(status=status):
                sync_bridge.FRESH_LOGIN_IDS.clear()
                if status is None:
                    code, logs = run_sync(self, {"ALERTMANAGER_URL": closed_port_url()}, timeout=0)
                else:
                    with StubAlertmanager(status=status) as am:
                        code, logs = run_sync(self, {"ALERTMANAGER_URL": am.url}, timeout=0)
                    self.assertEqual(len(am.requests), 2)
                self.assertEqual(code, 1)
                self.assertIn("Sync FAILED: 1 reconciliation failures", logs.text)

    def test_refresh_only_mode_alerts_too(self):
        self.add_broken()
        with StubAlertmanager() as am, \
                mock.patch.dict(os.environ, {**SYNC_ENV, "ALERTMANAGER_URL": am.url}), \
                mock.patch.object(sync_bridge, "SimplifiClient", RefreshSimplifi), \
                mock.patch.object(sync_bridge.time, "sleep", lambda s: None), \
                mock.patch.object(sys, "argv", ["sync_bridge.py", "--refresh-only"]), \
                CaptureLogs() as logs:
            sync_bridge.main()
        self.assertEqual(len(am.requests), 1)
        self.assertIn("Refresh-only mode: skipping sync", logs.text)


if __name__ == "__main__":
    unittest.main()
