"""selfcheck passes and fails as it should, run as the real script: against
Postgres (state present or not, schema current or not) with a local stub
Firefly, and with --files against v0.1.3 state files. Values never reach the
output. Throwaway Postgres; synthetic data only."""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import _env
import _pg

import pgstate  # noqa: E402
import statefiles  # noqa: E402
from test_import_export import SECRETS, write_state  # noqa: E402

SELFCHECK = _env.APP_DIR / "selfcheck.py"
FF_TOKEN = "ff-token-synthetic"


class StubFirefly:
    def __enter__(self):
        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                ok = self.path == "/api/v1/about" and self.headers.get("Authorization") == f"Bearer {FF_TOKEN}"
                body = json.dumps({"data": {"version": "6.0-test"}}).encode()
                self.send_response(200 if ok else 401)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


ENV = {"SIMPLIFI_CLIENT_ID": "id-synthetic", "SIMPLIFI_CLIENT_SECRET": "secret-synthetic",
       "AMAZON_USERNAME": "user@example.invalid", "AMAZON_PASSWORD": "pw-synthetic",  # betterleaks:allow (synthetic)
       "AMAZON_OTP_SECRET_KEY": "otp-synthetic", "FIREFLY_TOKEN": FF_TOKEN}


@_pg.require_pg
class TestSelfcheck(_pg.PgTestCase):
    def setUp(self):
        self.reset_state()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "state"
        write_state(self.state)

    def selfcheck(self, *args, env=None, firefly_url=None):
        e = dict(os.environ, **ENV, STATE_DIR=str(self.state), FIREFLY_URL=firefly_url or "http://127.0.0.1:9",
                 PYTHONDONTWRITEBYTECODE="1")
        e.update(env or {})
        p = subprocess.run([sys.executable, str(SELFCHECK), *args], env=e, capture_output=True, text=True,
                           timeout=60)
        out = p.stdout + p.stderr
        for v in (*SECRETS, *ENV.values(), self.db_url):
            self.assertNotIn(v, out, "a value reached the output")
        return p.returncode, out

    def import_state(self):
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"STATE_DIR": str(self.state)}), contextlib.redirect_stdout(buf):
            self.assertEqual(statefiles.main(["import", "--replace"]), 0, buf.getvalue())

    def test_passes_with_state_and_firefly(self):
        self.import_state()
        with StubFirefly() as ff:
            code, out = self.selfcheck(firefly_url=ff.url)
        self.assertEqual(code, 0, out)
        self.assertIn("OK    schema migrations current (version 1)", out)
        self.assertIn("OK    Simplifi token present in Postgres", out)
        self.assertIn("OK    sync state present (252 synced transaction ids)", out)
        self.assertIn("OK    amazon rules present in Postgres (1 keyword rules, fallback category unset)", out)
        self.assertIn("returned HTTP 200 (Firefly III v6.0-test)", out)
        self.assertNotIn("FAIL", out)

    def test_fails_without_state(self):
        with StubFirefly() as ff:
            code, out = self.selfcheck(firefly_url=ff.url)
        self.assertEqual(code, 1)
        self.assertIn("FAIL  Simplifi token missing in Postgres", out)
        self.assertIn("FAIL  amazon order tables are empty", out)
        self.assertIn("WARN  amazon rules not present in Postgres", out)

    def test_fails_on_old_schema_and_never_migrates(self):
        name, url = _pg.create_database()
        self.addCleanup(_pg.drop_database, name)
        code, out = self.selfcheck("--job", "sync", env={"DATABASE_URL": url})
        self.assertEqual(code, 1)
        self.assertIn("FAIL  schema is at no schema, this image expects version 1", out)
        with pgstate.connect(url) as c:
            self.assertIsNone(pgstate.schema_version(c))

    def test_fails_without_database_url_or_firefly(self):
        code, out = self.selfcheck("--job", "sync", env={"DATABASE_URL": ""})
        self.assertEqual(code, 1)
        self.assertIn("FAIL  env DATABASE_URL is missing", out)
        self.import_state()
        code, out = self.selfcheck("--job", "sync")   # Firefly port closed
        self.assertEqual(code, 1)
        self.assertIn("FAIL  Firefly GET", out)

    def test_files_mode(self):
        code, out = self.selfcheck("--files", env={"DATABASE_URL": ""})
        self.assertEqual(code, 0, out)
        self.assertIn("public.sync_posted 252", out)
        (self.state / "account_map.json").unlink()
        code, out = self.selfcheck("--files", "--job", "sync")
        self.assertEqual(code, 1)
        self.assertIn("FAIL  state file missing or unreadable: account map", out)
        write_state(self.state)
        (self.state / "sync_state.json").write_text("{broken")
        code, out = self.selfcheck("--files")
        self.assertEqual(code, 1)
        self.assertIn("not in the v0.1.3 format", out)


if __name__ == "__main__":
    unittest.main()
