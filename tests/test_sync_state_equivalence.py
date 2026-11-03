"""Sync state semantics: v0.1.3 (state in files) and this code (state in
Postgres) make the same skip and post decisions, run side by side on the same
synthetic Simplifi data over several runs (state carried from run to run),
the way the v0.1.1 rules equivalence test compared old and new code.

The v0.1.3 sync is tests/legacy/sync_bridge_v013.py, a verbatim copy of
v0.1.3's sync_bridge.py. Compared per run: the result counts, every Firefly
call in order, the exit code of halting runs, and the saved state (synced ids
as a set, every other key and the key order). Also the account and category
maps. Synthetic data only; Simplifi and Firefly are fakes."""
import contextlib
import copy
import importlib.util
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import _env  # noqa: F401
import _pg

import requests  # noqa: E402

import pgstate  # noqa: E402
import statefiles  # noqa: E402
import sync_bridge  # noqa: E402

LEGACY = Path(__file__).resolve().parent / "legacy" / "sync_bridge_v013.py"


def load_legacy(state_dir: Path):
    spec = importlib.util.spec_from_file_location("sync_bridge_v013", LEGACY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.STATE_FILE = state_dir / "sync_state.json"
    mod.ACCOUNT_MAP_FILE = state_dir / "account_map.json"
    mod.CATEGORY_MAP_FILE = state_dir / "category_map.json"
    return mod


class Crash(BaseException):
    """A hard stop mid-run (the pod is killed): nothing catches it."""


class FakeResponse:
    def __init__(self, text):
        self.text = text
        self.status_code = 400 if "uplicate" in text else 500


class FakeSimplifi:
    def __init__(self, accounts, txns, categories):
        self.accounts, self.txns, self.categories = accounts, txns, categories

    def get_accounts(self, dataset_id):
        return copy.deepcopy(self.accounts)

    def get_transactions(self, dataset_id):
        return copy.deepcopy(self.txns)

    def get_categories(self, dataset_id):
        return copy.deepcopy(self.categories)


class FakeFirefly:
    """Deterministic Firefly. behavior[sid]: exists (search finds it), dup
    (POST answers a duplicate error), http500, conn, crash; default ok.
    Remembers what was created so a search finds it on a later run."""

    def __init__(self, behavior, existing_accounts=(), fail_account=None):
        self.behavior = behavior
        self.calls = []
        self.created_ids = []
        self.existing_accounts = list(existing_accounts)
        self.fail_account = fail_account
        self.next_account = 900

    def search_transactions(self, sid):
        self.calls.append(("search", sid))
        if self.behavior.get(sid) == "exists" or sid in self.created_ids:
            return [{"id": "x"}]
        return []

    def create_transaction(self, txn):
        sid = txn["transactions"][0]["external_id"]
        self.calls.append(("create", json.dumps(txn, sort_keys=True)))
        b = self.behavior.get(sid)
        if b == "dup":
            raise requests.exceptions.HTTPError("422", response=FakeResponse("Duplicate of transaction #1"))
        if b == "http500":
            raise requests.exceptions.HTTPError("500 Server Error", response=FakeResponse("boom"))
        if b == "conn":
            raise requests.exceptions.ConnectionError("synthetic")
        if b == "crash":
            raise Crash()
        self.created_ids.append(sid)
        return {}

    def get(self, path, params=None):
        self.calls.append(("get", path))
        return {"data": [{"id": i, "attributes": {"name": n}} for n, i in self.existing_accounts]}

    def create_account(self, name, **kw):
        self.calls.append(("create_account", name, json.dumps(kw, sort_keys=True)))
        if name == self.fail_account:
            raise requests.exceptions.HTTPError("500")
        self.next_account += 1
        return {"data": {"id": str(self.next_account)}}


ACCOUNTS = [
    {"id": "a-check", "name": "Synthetic Checking", "type": "BANK", "subType": "CHECKING", "isConnected": True},
    {"id": "a-card", "name": "Synthetic Card", "type": "CREDIT", "isConnected": True},
    {"id": "a-save", "name": "Synthetic Savings", "type": "BANK", "subType": "SAVINGS", "isConnected": True},
    {"id": "a-inv", "name": "Synthetic Brokerage", "type": "INVESTMENT", "isConnected": True},
    {"id": "a-loan", "name": "Synthetic Loan", "type": "LOAN", "isConnected": True},
    {"id": "a-gone", "name": "Synthetic Closed", "type": "BANK", "isConnected": False, "onlineBalance": None},
    {"id": "a-fail", "name": "Synthetic Fails To Create", "type": "BANK", "isConnected": True},
    {"id": 4242, "name": "Synthetic Numeric Id", "type": "BANK", "isConnected": True},
]
EXISTING_FF_ACCOUNTS = [("Synthetic Savings", "55")]
CATEGORIES = [{"id": 1, "name": "Cat One"}, {"id": "2", "name": "Cat Two"}, {"id": 3, "name": "Cat Three"}]
PAST, FUTURE = "2026-01-15", "2099-01-01"


def txn(i, acct="a-check", amount=-12.5, state="CLEARED", posted=PAST, coa=None, **extra):
    t = {"id": f"t{i}", "accountId": acct, "amount": amount, "type": "CASH_FLOW", "state": state,
         "postedOn": posted, "payee": f"Payee {i % 7}"}
    if coa is not None:
        t["coa"] = coa
    t.update(extra)
    return t


def dataset_run1():
    txns = []
    accts = ["a-check", "a-card", "a-save", 4242]
    for i in range(170):
        txns.append(txn(i, acct=accts[i % 4], amount=(-1 if i % 3 else 1) * (i + 0.25),
                        coa={"type": "CATEGORY", "id": [1, "2", 3, 99][i % 4]} if i % 5 else
                        {"type": "TAG", "id": 1}))
    txns += [txn(1000, state="PENDING"), txn(1001, posted=FUTURE), txn(1002, amount=0),
             txn(1003, acct="a-inv"), txn(1004, acct="a-loan"), txn(1005, acct="a-gone"),
             txn(1006, acct="a-unknown"), txn(1007, acct="a-fail"), txn(1008, posted=""),
             {"id": "bad1", "amount": 1}, {"accountId": "a-check", "amount": 1, "type": "X"},
             txn(1009, amount=0.0), txn(1010, coa="not a dict")]
    # Duplicate ids in one Simplifi answer: only the first is posted.
    txns.append(txn(5, acct="a-card", amount=-5.0))
    behavior = {"t7": "exists", "t8": "dup", "t9": "http500", "t10": "http500", "t11": "conn",
                "t12": "http500", "t13": "conn"}
    return txns, behavior


class Side:
    """One implementation (v0.1.3 files, or Postgres) with its own Firefly."""

    def __init__(self, name, mod):
        self.name, self.mod = name, mod
        self.behavior = {}
        self.firefly = None

    def run(self, simplifi, behavior):
        self.firefly.behavior = behavior
        self.firefly.calls = []
        try:
            result = self.mod.sync_transactions(simplifi, self.firefly, "ds-1", self.account_map,
                                                self.category_map, self.balance_only)
            code = None
        except SystemExit as e:
            result, code = None, e.code
        except Crash:
            result, code = None, "crash"
        return {"result": result, "exit": code, "calls": list(self.firefly.calls)}


@_pg.require_pg
class TestSyncStateEquivalence(_pg.PgTestCase):
    def setUp(self):
        self.reset_state()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.legacy = load_legacy(Path(self.tmp.name))
        self.old = Side("v0.1.3", self.legacy)
        self.new = Side("postgres", sync_bridge)
        for side in (self.old, self.new):
            side.firefly = FakeFirefly({}, EXISTING_FF_ACCOUNTS, fail_account="Synthetic Fails To Create")

    # -- state as each side saved it --
    def old_state(self):
        return json.loads(self.legacy.STATE_FILE.read_text())

    def new_state(self):
        return sync_bridge.load_state()

    def assert_same_state(self, label):
        o, n = self.old_state(), self.new_state()
        self.assertEqual(list(o), list(n), f"{label}: state keys or key order differ")
        self.assertEqual(set(o["synced_ids"]), set(n["synced_ids"]), f"{label}: synced ids differ")
        self.assertEqual(len(o["synced_ids"]), len(n["synced_ids"]))
        for k in o:
            if k not in ("last_sync", "synced_ids"):
                self.assertEqual(o[k], n[k], f"{label}: state key {k} differs")
        return o, n

    def run_both(self, label, txns, behavior):
        simplifi = FakeSimplifi(ACCOUNTS, txns, CATEGORIES)
        out = {}
        for side in (self.old, self.new):
            out[side.name] = side.run(simplifi, dict(behavior))
        o, n = out["v0.1.3"], out["postgres"]
        self.assertEqual(o["exit"], n["exit"], f"{label}: exit differs")
        self.assertEqual(o["result"], n["result"], f"{label}: result counts differ")
        self.assertEqual(o["calls"], n["calls"], f"{label}: Firefly calls differ")
        return o

    def setup_maps(self):
        simplifi = FakeSimplifi(ACCOUNTS, [], CATEGORIES)
        maps = {}
        for side in (self.old, self.new):
            side.firefly.calls = []
            cat = side.mod.sync_categories(simplifi, side.firefly, "ds-1")
            amap, bal, failed = side.mod.sync_accounts(simplifi, side.firefly, "ds-1")
            side.account_map, side.category_map, side.balance_only = amap, cat, bal
            maps[side.name] = (cat, amap, bal, failed, list(side.firefly.calls))
        self.assertEqual(maps["v0.1.3"], maps["postgres"])
        # The saved maps, order included.
        self.assertEqual(list(json.loads(self.legacy.ACCOUNT_MAP_FILE.read_text()).items()),
                         list(pgstate.load_account_map().items()))
        self.assertEqual(list(json.loads(self.legacy.CATEGORY_MAP_FILE.read_text()).items()),
                         list(pgstate.load_category_map().items()))
        return maps["postgres"]

    def test_runs_side_by_side(self):
        cat, amap, bal, failed, _ = self.setup_maps()
        self.assertEqual(failed, 1)
        self.assertIn("a-save", amap)       # mapped by name, not created
        self.assertIn("4242", amap)         # ids are strings
        self.assertEqual(bal, {"a-inv", "a-loan"})

        txns, behavior = dataset_run1()
        # Run 1: posts, skips of every kind, tolerated failures, periodic saves.
        r1 = self.run_both("run 1", txns, behavior)["result"]
        self.assertGreater(r1["created"], 100)
        self.assertEqual((r1["errors"], r1["validation_failures"]), (6, 2))
        self.assert_same_state("run 1")

        # Run 2: the failed ones now go through; the posted ones are skipped.
        txns2 = txns + [txn(2000 + i, acct="a-card") for i in range(5)]
        r2 = self.run_both("run 2", txns2, {"t7": "exists"})["result"]
        self.assertEqual(r2["created"], 6 + 5)
        self.assert_same_state("run 2")

        # Run 3: more than MAX_TXN_ERRORS failures: halted, too_many_errors.
        bad = [txn(3000 + i) for i in range(sync_bridge.MAX_TXN_ERRORS + 10)]
        r3 = self.run_both("run 3", txns2 + bad, {t["id"]: "http500" for t in bad})["result"]
        self.assertTrue(r3["halted"])
        o, n = self.assert_same_state("run 3")
        self.assertEqual((n["halted"], n["reason"]), (True, "too_many_errors"))

        # Run 4: too many schema failures: exit 1, halted, schema_validation.
        broken = [{"id": f"v{i}"} for i in range(sync_bridge.MAX_VALIDATION_FAILURES + 1)]
        self.assertEqual(self.run_both("run 4", broken + txns2, {})["exit"], 1)
        o, n = self.assert_same_state("run 4")
        self.assertEqual(list(n), ["last_sync", "synced_ids", "errors", "halted", "reason"])

        # Run 5: a clean run clears the halted flag again.
        r5 = self.run_both("run 5", txns2 + bad, {})["result"]
        self.assertFalse(r5["halted"])
        o, n = self.assert_same_state("run 5")
        self.assertNotIn("halted", n)

        # export-state renders the same document as v0.1.3 wrote, apart from
        # last_sync and the order of the synced ids (a set in both).
        out = Path(self.tmp.name) / "export"
        out.mkdir()
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"STATE_DIR": str(out)}), contextlib.redirect_stdout(buf):
            self.assertEqual(statefiles.main(["export"]), 0, buf.getvalue())
        exported = json.loads((out / "sync_state.json").read_text())
        old = self.old_state()
        self.assertEqual(list(exported), list(old))
        self.assertEqual(set(exported["synced_ids"]), set(old["synced_ids"]))
        self.assertEqual({k: v for k, v in exported.items() if k not in ("last_sync", "synced_ids")},
                         {k: v for k, v in old.items() if k not in ("last_sync", "synced_ids")})
        self.assertEqual(json.loads((out / "account_map.json").read_text()),
                         json.loads(self.legacy.ACCOUNT_MAP_FILE.read_text()))

    def test_crash_mid_run_posts_nothing_twice(self):
        # A pod killed mid-run: v0.1.3 kept only what reached the last save
        # (and leaned on the Firefly search next run); Postgres has every
        # posted id. Either way the next run posts each transaction once.
        self.setup_maps()
        txns = [txn(i) for i in range(150)]
        o = self.run_both("crash run", txns, {"t130": "crash"})
        self.assertEqual(o["exit"], "crash")
        self.assertEqual(len(self.old_state()["synced_ids"]), 100)       # periodic save only
        self.assertEqual(len(pgstate.load_synced_ids()), 130)              # every posted one
        simplifi = FakeSimplifi(ACCOUNTS, txns, CATEGORIES)
        for side in (self.old, self.new):
            side.run(simplifi, {})
            self.assertEqual(sorted(side.firefly.created_ids), sorted(t["id"] for t in txns),
                             f"{side.name}: Firefly content")
        self.assertEqual(set(self.old_state()["synced_ids"]), set(self.new_state()["synced_ids"]))
        # Only the search-vs-skip path differs: v0.1.3 searched again for
        # the 30 it had forgotten.
        self.assertEqual(self.old_state()["stats"], self.new_state()["stats"])

    def test_state_write_failure_is_not_a_transaction_failure(self):
        # A Postgres error while recording a post stops the run (exit 1 as an
        # unhandled error) instead of being counted as a failed transaction.
        import psycopg
        self.setup_maps()
        simplifi = FakeSimplifi(ACCOUNTS, [txn(1), txn(2)], CATEGORIES)
        self.new.firefly.behavior = {}
        with mock.patch.object(pgstate, "record_posted",
                               side_effect=psycopg.OperationalError("synthetic")):
            with self.assertRaises(psycopg.OperationalError):
                sync_bridge.sync_transactions(simplifi, self.new.firefly, "ds-1", self.new.account_map,
                                              self.new.category_map, self.new.balance_only)


if __name__ == "__main__":
    unittest.main()
