"""import-state and export-state on synthetic v0.1.3 state files: the round
trip (files, import, export, compare: JSON byte for byte, the SQLite file
row for row with storage types and sequences), refusal without --replace,
verification failing on tampered data (after the import and inside the
import transaction), format checks, and that the output holds counts and
hashes only. Throwaway Postgres; synthetic data only."""
import ast
import contextlib
import io
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import _env  # noqa: F401
import _pg

import pgstate  # noqa: E402
import statefiles  # noqa: E402
import sync_bridge  # noqa: E402

LEGACY_DB = Path(__file__).resolve().parent / "legacy" / "amazon_v013" / "db.py"
SECRETS = ("access-synthetic-tok", "refresh-synthetic-tok", "cookie-synthetic-value")
DATA_VALUES = ("Synthetic Gadget", "t-posted-1", "Cat Uno", "ff-77", "blue widget", "otp: synth")


def legacy_schema() -> str:
    tree = ast.parse(LEGACY_DB.read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign) and node.targets[0].id == "SCHEMA_SQL":
            return node.value.value
    raise AssertionError("SCHEMA_SQL not found in the v0.1.3 db.py")


def write_state(d: Path):
    """A synthetic v0.1.3 STATE_DIR, written the way v0.1.3 writes it."""
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True)
    (d / "simplifi_token.json").write_text(json.dumps(
        {"access": SECRETS[0], "refresh": SECRETS[1]}, indent=2))
    ids = [f"t-posted-{i}" for i in range(250)] + ["t-\u00e9", "123"]
    (d / "sync_state.json").write_text(json.dumps(
        {"last_sync": "2026-11-02T14:00:12.345678+00:00", "synced_ids": ids,
         "stats": {"created": 3, "skipped": 240, "errors": 51, "validation_failures": 0},
         "halted": True, "reason": "too_many_errors"}, indent=2))
    (d / "account_map.json").write_text(json.dumps(
        {"acct-b": "ff-77", "acct-a": "12", "9": "3"}, indent=2))
    (d / "category_map.json").write_text(json.dumps(
        {"1": "Cat Uno", "20": "Cat \u00dc", "3": None}, indent=2))
    (d / "amazon_rules.json").write_text(
        '{\n    "version": 1,\n  "category_keywords": [["blue widget", "Cat \u00c4"]],\n'
        '  "llm_fallback_category": null\n}\n', encoding="utf-8")
    (d / "amazonorders").mkdir(exist_ok=True)
    (d / "amazonorders" / "cookies.json").write_bytes(json.dumps({"session-id": SECRETS[2]}).encode())
    (d / "amazonorders" / "config.yml").write_bytes(b"otp: synth\nmax_auth_attempts: 3\n")

    con = sqlite3.connect(d / "amazon_orders.db")
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    con.executescript(legacy_schema())
    con.execute("INSERT INTO orders (order_number, order_date, grand_total, payment_method, payment_last_4, raw_json) "
                "VALUES ('A-1', '2026-01-02', 0.1, 'Visa', '0042', '{\"x\": 1}')")
    con.execute("INSERT INTO orders (order_number, order_date, grand_total) VALUES ('A-2', '2026-01-03', NULL)")
    con.execute("INSERT INTO orders (order_number, order_date, grand_total, created_at) "
                "VALUES ('A-\u00df', '2026-01-04', 1e-7, '2020-01-01 00:00:00')")
    for i in range(5):
        con.execute("INSERT INTO items (order_number, title, price, quantity, category) VALUES (?, ?, ?, ?, ?)",
                    ("A-1", f"Synthetic Gadget {i} \u2603", 0.1 + 0.2 * i if i % 2 else None,
                     None if i == 3 else i, "Cat Uno" if i % 2 else None))
    con.execute("DELETE FROM items WHERE id = 5")      # sqlite_sequence stays at 5
    for i in range(4):
        con.execute("INSERT INTO transactions (order_number, completed_date, grand_total, payment_method, "
                    "seller, is_refund) VALUES (?, ?, ?, ?, ?, ?)",
                    (f"A-{i}", None if i == 2 else f"2026-01-0{i + 1}", 12.34 * i, "Visa", None, i % 2))
    con.execute("INSERT INTO matches (amazon_transaction_id, firefly_transaction_id, order_number, status, "
                "match_score, notes) VALUES (1, 9007199254740993, 'A-0', 'matched', 0.75, 'a | b')")
    con.execute("INSERT INTO matches (amazon_transaction_id, firefly_transaction_id, order_number, status) "
                "VALUES (2, NULL, 'A-1', 'unmatched')")
    con.execute("INSERT INTO category_cache (title_hash, title, category, source) "
                "VALUES ('abc123', 'blue widget thing', 'Cat Uno', 'keyword')")
    con.execute("INSERT INTO sync_log (last_run, orders_fetched, items_fetched, transactions_fetched, status, "
                "details) VALUES ('2026-01-05T10:00:00.123456', 3, 5, 4, 'partial', '{\"errors\": 1}')")
    con.commit()
    con.close()


def sqlite_dump(path: Path) -> dict:
    """Schema, rows with storage types, sequences and journal mode, read
    from a copy (opening the file itself would leave -wal/-shm behind)."""
    tmp = tempfile.mkdtemp()
    copy = Path(tmp) / "copy.db"
    shutil.copyfile(path, copy)
    try:
        return _dump(copy)
    finally:
        shutil.rmtree(tmp)


def _dump(path: Path) -> dict:
    con = sqlite3.connect(path)
    out = {"schema": sorted(r for r in con.execute("SELECT type, name, sql FROM sqlite_master")),
           "journal_mode": con.execute("PRAGMA journal_mode").fetchone()[0]}
    for t in statefiles.AMAZON_LOAD_ORDER:
        cols = [r[1] for r in con.execute(f"PRAGMA table_info({t})")]
        sel = ", ".join(f"{c}, typeof({c})" for c in cols)
        # By primary key: the hidden rowid of the two text-key tables
        # (orders, category_cache) is insertion order, which Postgres does
        # not keep and no code reads.
        out[t] = con.execute(f"SELECT {sel} FROM {t} ORDER BY {statefiles.AMAZON_PK[t]}").fetchall()
    out["sqlite_sequence"] = sorted(con.execute("SELECT name, seq FROM sqlite_sequence").fetchall())
    con.close()
    return out


def files_of(d: Path) -> dict:
    return {str(p.relative_to(d)): p.read_bytes() for p in sorted(d.rglob("*"))
            if p.is_file() and not p.name.startswith("amazon_orders.db")}


@_pg.require_pg
class ImportExportCase(_pg.PgTestCase):
    def setUp(self):
        self.reset_state()
        pgstate.close()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.src = Path(self.tmp.name) / "state"
        write_state(self.src)

    def run_cmd(self, argv, state_dir=None):
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"STATE_DIR": str(state_dir or self.src)}), \
                contextlib.redirect_stdout(buf):
            code = statefiles.main(argv)
        out = buf.getvalue()
        for v in SECRETS + DATA_VALUES:
            self.assertNotIn(v, out, "a value reached the output")
        return code, out

    def result_lines(self, out):
        return {line.split()[0]: line.split()[-1] for line in out.splitlines()
                if line.split() and line.split()[-1] in ("OK", "MISMATCH")}


class TestRoundTrip(ImportExportCase):
    def test_schema_copy_is_v013(self):
        self.assertEqual(statefiles.SQLITE_SCHEMA_V013, legacy_schema())

    def test_files_import_export_compare(self):
        code, out = self.run_cmd(["import"])
        self.assertEqual(code, 0, out)
        results = self.result_lines(out)
        self.assertEqual(set(results), set(statefiles.DATASETS))
        self.assertEqual(set(results.values()), {"OK"})

        dst = Path(self.tmp.name) / "exported"
        dst.mkdir()
        code, out = self.run_cmd(["export"], dst)
        self.assertEqual(code, 0, out)
        self.assertEqual(set(self.result_lines(out).values()), {"OK"})

        # JSON, rules, cookies and config.yml: byte for byte.
        self.assertEqual(files_of(self.src), files_of(dst))
        # SQLite: same schema, rows, storage types, sequences and WAL mode.
        self.assertEqual(sqlite_dump(self.src / "amazon_orders.db"), sqlite_dump(dst / "amazon_orders.db"))
        self.assertFalse((dst / "amazon_orders.db-wal").exists())

        # And the exported files import again to the same hashes.
        code, out2 = self.run_cmd(["import", "--verify-only"], dst)
        self.assertEqual(code, 0, out2)

    def test_jobs_read_what_was_imported(self):
        self.assertEqual(self.run_cmd(["import"])[0], 0)
        doc = json.loads((self.src / "sync_state.json").read_text())
        state = sync_bridge.load_state()
        self.assertEqual(state, doc)
        self.assertEqual(list(pgstate.load_account_map().items()),
                         list(json.loads((self.src / "account_map.json").read_text()).items()))
        tok = pgstate.load_simplifi_token()
        self.assertEqual((tok["access"], tok["refresh"]), SECRETS[:2])
        # New Amazon rows continue after the old ids (sqlite_sequence kept).
        import db
        with db.get_db() as conn:
            self.assertEqual(db.insert_item(conn, "A-1", "Synthetic new"), 6)
        # A new posted id goes after the imported ones in the export.
        pgstate.record_posted("t-new")
        self.assertEqual(pgstate.load_synced_ids()[-1], "t-new")

    def test_missing_optional_files(self):
        shutil.rmtree(self.src / "amazonorders")
        (self.src / "amazon_rules.json").unlink()
        code, out = self.run_cmd(["import"])
        self.assertEqual(code, 0, out)
        self.assertEqual(pgstate.table_counts()["amazon.rules"], 0)
        dst = Path(self.tmp.name) / "exported"
        code, out = self.run_cmd(["export"], dst)
        self.assertEqual(code, 0, out)
        self.assertFalse((dst / "amazon_rules.json").exists())
        self.assertFalse((dst / "amazonorders").exists())


class TestRefusals(ImportExportCase):
    def test_refuses_non_empty_target_without_replace(self):
        self.assertEqual(self.run_cmd(["import"])[0], 0)
        pgstate.record_posted("t-after-import")
        before = pgstate.table_counts()
        code, out = self.run_cmd(["import"])
        self.assertEqual(code, 1)
        self.assertIn("pass --replace", out)
        self.assertEqual(pgstate.table_counts(), before)
        code, out = self.run_cmd(["import", "--replace"])
        self.assertEqual(code, 0, out)
        self.assertNotIn("t-after-import", pgstate.load_synced_ids())

    def test_refuses_while_a_sync_runs(self):
        other = pgstate.connect()
        self.addCleanup(other.close)
        self.assertTrue(pgstate.try_sync_lock(other))
        code, out = self.run_cmd(["import"])
        self.assertEqual(code, 1)
        self.assertIn("a sync is running", out)
        code, out = self.run_cmd(["export"], Path(self.tmp.name) / "x")
        self.assertEqual(code, 1)
        self.assertEqual(pgstate.table_counts()["public.simplifi_token"], 0)

    def test_missing_required_file(self):
        (self.src / "simplifi_token.json").unlink()
        code, out = self.run_cmd(["import"])
        self.assertEqual(code, 1)
        self.assertIn("missing state file(s): Simplifi token", out)
        self.assertEqual(sum(pgstate.table_counts().values()), 0)

    def test_bad_formats(self):
        cases = {
            "token without refresh": ("simplifi_token.json", json.dumps({"access": "x"})),
            "non-string synced id": ("sync_state.json", json.dumps({"last_sync": None, "synced_ids": [1]})),
            "bad last_sync": ("sync_state.json", json.dumps({"last_sync": "yesterday", "synced_ids": []})),
            "numeric firefly id": ("account_map.json", json.dumps({"a": 1})),
            "invalid rules": ("amazon_rules.json", json.dumps({"category_keywords": [["only"]]})),
            "not json": ("category_map.json", "{nope"),
        }
        for label, (name, content) in cases.items():
            with self.subTest(label):
                write_state(self.src)
                (self.src / name).write_text(content)
                code, out = self.run_cmd(["import"])
                self.assertEqual(code, 1, out)
                self.assertIn("FAIL", out)
                self.assertEqual(sum(pgstate.table_counts().values()), 0)

    def test_sqlite_column_and_type_checks(self):
        db = self.src / "amazon_orders.db"
        con = sqlite3.connect(db)
        con.execute("UPDATE items SET price = 'cheap' WHERE id = 2")
        con.commit()
        con.close()
        code, out = self.run_cmd(["import"])
        self.assertEqual(code, 1)
        self.assertIn("price (1 rows)", out)
        write_state(Path(self.tmp.name) / "s2")
        con = sqlite3.connect(Path(self.tmp.name) / "s2" / "amazon_orders.db")
        con.execute("ALTER TABLE orders ADD COLUMN extra TEXT")
        con.commit()
        con.close()
        code, out = self.run_cmd(["import"], Path(self.tmp.name) / "s2")
        self.assertEqual(code, 1)
        self.assertIn("unexpected columns", out)

    def test_missing_database_url_exits_2(self):
        with mock.patch.dict(os.environ, {"DATABASE_URL": ""}):
            code, out = self.run_cmd(["import"])
        self.assertEqual(code, 2)

    def test_export_refuses_to_overwrite_without_replace(self):
        self.assertEqual(self.run_cmd(["import"])[0], 0)
        before = files_of(self.src)
        Path(str(self.src / "amazon_orders.db") + "-wal").write_bytes(b"stale")
        code, out = self.run_cmd(["export"])
        self.assertEqual(code, 1)
        self.assertIn("pass --replace", out)
        self.assertEqual(files_of(self.src), before)
        # --replace keeps the old files, a stale -wal included, next to the new ones.
        pgstate.save_simplifi_token("access-rotated-synth", "refresh-rotated-synth")
        code, out = self.run_cmd(["export", "--replace"])
        self.assertEqual(code, 0, out)
        backups = sorted(p.name for p in self.src.glob("*.pre-export-*"))
        self.assertEqual(len([b for b in backups if b.startswith("simplifi_token.json")]), 1)
        self.assertTrue(any(b.startswith("amazon_orders.db-wal.") for b in backups))
        self.assertFalse(Path(str(self.src / "amazon_orders.db") + "-wal").exists())
        self.assertEqual(json.loads((self.src / "simplifi_token.json").read_text()),
                         {"access": "access-rotated-synth", "refresh": "refresh-rotated-synth"})


class TestTampering(ImportExportCase):
    def tamper_and_verify(self, sql):
        self.assertEqual(self.run_cmd(["import"])[0], 0)
        pgstate.conn().execute(sql)
        code, out = self.run_cmd(["import", "--verify-only"])
        self.assertEqual(code, 1)
        return {k for k, v in self.result_lines(out).items() if v == "MISMATCH"}

    def test_changed_value(self):
        self.assertEqual(self.tamper_and_verify("UPDATE amazon.items SET price = price + 0.000001 WHERE id = 2"),
                         {"amazon.items"})

    def test_missing_row(self):
        self.assertEqual(self.tamper_and_verify("DELETE FROM public.sync_posted WHERE simplifi_id = 't-posted-7'"),
                         {"public.sync_posted"})

    def test_reordered_map(self):
        self.assertEqual(self.tamper_and_verify(
            "UPDATE public.account_map SET pos = -1 WHERE pos = 0; "
            "UPDATE public.account_map SET pos = 0 WHERE pos = 1; "
            "UPDATE public.account_map SET pos = 1 WHERE pos = -1"),
            {"public.account_map"})

    def test_token_and_sequence(self):
        self.assertEqual(self.tamper_and_verify(
            "UPDATE public.simplifi_token SET refresh = refresh || 'x'; "
            "SELECT setval(pg_get_serial_sequence('amazon.items', 'id'), 99)"),
            {"public.simplifi_token", "amazon.sequences"})

    def test_tamper_inside_the_import_rolls_back(self):
        def hook(c):
            c.execute("UPDATE amazon.orders SET grand_total = 0.30000000000000004 WHERE order_number = 'A-1'")
        with mock.patch.object(statefiles, "_after_load_hook", hook):
            code, out = self.run_cmd(["import"])
        self.assertEqual(code, 1)
        self.assertIn("rolled back", out)
        self.assertEqual({k for k, v in self.result_lines(out).items() if v == "MISMATCH"}, {"amazon.orders"})
        self.assertEqual(sum(pgstate.table_counts().values()), 0)


if __name__ == "__main__":
    unittest.main()
