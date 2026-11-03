"""Real-state equivalence (local only, never in CI): copies of the real v0.1.3
state go through import-state into a throwaway Postgres and export-state back
out, and must come back identical (JSON byte for byte, SQLite row for row).

Skipped unless all three are set, plus TEST_DATABASE_URL:

    REAL_STATE_JSON_DIR   dir with simplifi_token.json, sync_state.json,
                          account_map.json, category_map.json
    REAL_STATE_AMAZON_DB  the amazon_orders.db
    REAL_STATE_RULES      the amazon_rules.json

The files are copied into a private temp dir (mode 700) that is deleted
afterwards; the originals are only read (their hashes are checked before and
after). The Simplifi token is data here: nothing calls Simplifi. Prints
counts and hashes only, never values.
"""
import contextlib
import hashlib
import io
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import _env  # noqa: F401
import _pg

import statefiles  # noqa: E402
from test_import_export import files_of, sqlite_dump  # noqa: E402

JSON_DIR = os.environ.get("REAL_STATE_JSON_DIR", "").strip()
AMAZON_DB = os.environ.get("REAL_STATE_AMAZON_DB", "").strip()
RULES = os.environ.get("REAL_STATE_RULES", "").strip()
JSON_FILES = ("simplifi_token.json", "sync_state.json", "account_map.json", "category_map.json")


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


@unittest.skipUnless(JSON_DIR and AMAZON_DB and RULES and _pg.ADMIN_URL,
                     "set REAL_STATE_JSON_DIR, REAL_STATE_AMAZON_DB, REAL_STATE_RULES and "
                     "TEST_DATABASE_URL (local only)")
class TestRealStateEquivalence(unittest.TestCase):
    def test_import_export_round_trip(self):
        sources = [Path(JSON_DIR) / f for f in JSON_FILES] + [Path(AMAZON_DB), Path(RULES)]
        before = {str(p): sha(p) for p in sources}
        name, url = _pg.create_database()
        self.addCleanup(_pg.drop_database, name)
        with tempfile.TemporaryDirectory(prefix="fs-real-") as tmp:
            os.chmod(tmp, 0o700)
            src, dst = Path(tmp) / "state", Path(tmp) / "exported"
            src.mkdir()
            dst.mkdir()
            for f in JSON_FILES:
                shutil.copy2(Path(JSON_DIR) / f, src / f)
            shutil.copy2(AMAZON_DB, src / "amazon_orders.db")
            shutil.copy2(RULES, src / "amazon_rules.json")

            env = {"DATABASE_URL": url, "STATE_DIR": str(src)}
            for var in ("AMAZON_RULES_FILE", "AMAZONORDERS_CONFIG_DIR", "AMAZON_DB_PATH"):
                env[var] = ""
            with mock.patch.dict(os.environ, env):
                for var in ("AMAZON_RULES_FILE", "AMAZONORDERS_CONFIG_DIR", "AMAZON_DB_PATH"):
                    os.environ.pop(var)
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc_import = statefiles.main(["import"])
                    os.environ["STATE_DIR"] = str(dst)
                    rc_export = statefiles.main(["export"])
                    os.environ["STATE_DIR"] = str(src)
                    rc_verify = statefiles.main(["import", "--verify-only"])
            report = [line for line in out.getvalue().splitlines()
                      if line.split() and line.split()[-1] in ("OK", "MISMATCH") or line.startswith("table")]
            print("\n  import-state (files -> pg):")
            for line in report[:len(statefiles.DATASETS) + 1]:
                print("    " + line)
            print("  export-state (pg -> files):")
            for line in report[len(statefiles.DATASETS) + 1:2 * (len(statefiles.DATASETS) + 1)]:
                print("    " + line)
            self.assertEqual((rc_import, rc_export, rc_verify), (0, 0, 0))

            a, b = files_of(src), files_of(dst)
            self.assertEqual(sorted(a), sorted(b))
            for rel in sorted(a):
                same = a[rel] == b[rel]
                print(f"  {rel:<22} {len(a[rel]):>8} bytes  sha256 {hashlib.sha256(a[rel]).hexdigest()[:16]} "
                      f"-> {hashlib.sha256(b[rel]).hexdigest()[:16]}  {'identical' if same else 'DIFFERENT'}")
                self.assertTrue(same, f"{rel} differs after the round trip")
            da, db = sqlite_dump(src / "amazon_orders.db"), sqlite_dump(dst / "amazon_orders.db")
            for t in [*statefiles.AMAZON_LOAD_ORDER, "sqlite_sequence", "schema"]:
                h1 = statefiles.canonical_hash([list(map(str, r)) for r in da[t]])[:16]
                h2 = statefiles.canonical_hash([list(map(str, r)) for r in db[t]])[:16]
                print(f"  amazon_orders.db {t:<16} {len(da[t]):>6} rows  {h1} -> {h2}  "
                      f"{'identical' if da[t] == db[t] else 'DIFFERENT'}")
            self.assertTrue(da == db, "amazon_orders.db differs after the round trip")
        self.assertEqual(before, {str(p): sha(p) for p in sources}, "a source file changed")


if __name__ == "__main__":
    unittest.main()
