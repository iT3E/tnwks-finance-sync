"""Simplifi token durability: a refreshed token is committed to Postgres in
its own transaction immediately, so a crash (SIGKILL) right after the refresh,
or after a mid-run refresh on a 401, cannot lose the rotated refresh token.
Simplifi is never called: requests is faked, all tokens are synthetic."""
import os
import signal
import subprocess
import sys
import textwrap
import unittest
from pathlib import Path
from unittest import mock

import _env  # noqa: F401
import _pg

import psycopg  # noqa: E402
import requests  # noqa: E402

import pgstate  # noqa: E402
import sync_bridge  # noqa: E402
from test_exit_codes import CaptureLogs  # noqa: E402

TESTS_DIR = Path(__file__).resolve().parent
OLD = ("access-old-synthetic", "refresh-old-synthetic")

CHILD = textwrap.dedent('''
    import os, signal, sys
    sys.path.insert(0, os.environ["TESTS_DIR"])
    url = os.environ["CHILD_DATABASE_URL"]
    import _env
    os.environ["DATABASE_URL"] = url
    os.environ.update(SIMPLIFI_CLIENT_ID="id-synthetic", SIMPLIFI_CLIENT_SECRET="secret-synthetic",
                      FIREFLY_TOKEN="ff-synthetic")
    from unittest import mock
    import sync_bridge

    tokens = iter([("access-new-1", "refresh-new-1"), ("access-new-2", "refresh-new-2")])

    class TokenResp:
        status_code = 200
        def __init__(self):
            self.a, self.r = next(tokens)
        def raise_for_status(self):
            pass
        def json(self):
            return {"accessToken": self.a, "refreshToken": self.r}

    class Resp:
        def __init__(self, status, body=None):
            self.status_code, self.body = status, body
        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError("synthetic http error")
        def json(self):
            return self.body

    gets = iter([Resp(401), Resp(200, {"resources": [{"id": "ds-1"}], "metaData": {}})])

    def die(*a, **k):
        os.kill(os.getpid(), signal.SIGKILL)

    mode = os.environ["CRASH_MODE"]
    sys.argv = ["sync_bridge.py"]
    with mock.patch.object(sync_bridge.requests, "post", lambda *a, **k: TokenResp()):
        if mode == "after_refresh":
            with mock.patch.object(sync_bridge.SimplifiClient, "get_dataset_id", die):
                sync_bridge.main()
        elif mode == "after_401_refresh":
            with mock.patch.object(sync_bridge.requests.Session, "get", lambda *a, **k: next(gets)), \\
                    mock.patch.object(sync_bridge.FireflyClient, "get", die):
                sync_bridge.main()
    print("not killed")
''')


@_pg.require_pg
class TestTokenDurability(_pg.PgTestCase):
    def setUp(self):
        self.reset_state()
        pgstate.save_simplifi_token(*OLD)

    def stored(self):
        row = pgstate.load_simplifi_token()
        return (row["access"], row["refresh"]) if row else None

    def run_child(self, mode):
        env = dict(os.environ, TESTS_DIR=str(TESTS_DIR), CHILD_DATABASE_URL=self.db_url,
                   CRASH_MODE=mode, PYTHONDONTWRITEBYTECODE="1", FINANCE_SYNC_TEST_LOGS="1")
        p = subprocess.run([sys.executable, "-c", CHILD], env=env, capture_output=True, text=True,
                           timeout=60)
        self.assertEqual(p.returncode, -signal.SIGKILL, f"child was not killed (exit {p.returncode})")
        for secret in ("access-new-1", "refresh-new-1", "access-new-2", "refresh-new-2", *OLD):
            self.assertNotIn(secret, p.stdout + p.stderr)
        return p

    def test_crash_right_after_refresh_keeps_new_token(self):
        before = pgstate.load_simplifi_token()["updated_at"]
        p = self.run_child("after_refresh")
        self.assertIn("Token refreshed successfully", p.stdout)
        self.assertEqual(self.stored(), ("access-new-1", "refresh-new-1"))
        self.assertGreater(pgstate.load_simplifi_token()["updated_at"], before)

    def test_crash_after_mid_run_401_refresh_keeps_latest_token(self):
        self.run_child("after_401_refresh")
        self.assertEqual(self.stored(), ("access-new-2", "refresh-new-2"))

    def test_failed_refresh_keeps_old_token(self):
        class Bad:
            status_code = 400

            def raise_for_status(self):
                raise requests.exceptions.HTTPError("400 synthetic")

        client = sync_bridge.SimplifiClient()
        with mock.patch.object(sync_bridge.requests, "post", lambda *a, **k: Bad()):
            with self.assertRaises(requests.exceptions.HTTPError):
                client.refresh()
        self.assertEqual(self.stored(), OLD)

    def test_refresh_token_kept_when_not_rotated(self):
        class Resp:
            status_code = 200

            def raise_for_status(self):
                pass

            def json(self):
                return {"accessToken": "access-only-synthetic"}

        client = sync_bridge.SimplifiClient()
        with mock.patch.object(sync_bridge.requests, "post", lambda *a, **k: Resp()):
            client.refresh()
        self.assertEqual(self.stored(), ("access-only-synthetic", OLD[1]))

    def test_save_commits_even_inside_an_open_transaction(self):
        c = pgstate.conn()
        with CaptureLogs() as logs:
            with self.assertRaises(ZeroDivisionError):
                with c.transaction():
                    pgstate.save_simplifi_token("access-in-tx", "refresh-in-tx")
                    1 / 0
        self.assertEqual(self.stored(), ("access-in-tx", "refresh-in-tx"))
        self.assertIn("separate connection", logs.text)

    def test_save_retries_a_broken_connection(self):
        real_conn = pgstate.conn
        calls = {"n": 0}

        def flaky():
            calls["n"] += 1
            if calls["n"] == 1:
                raise psycopg.OperationalError("synthetic connection loss")
            return real_conn()

        with mock.patch.object(pgstate, "conn", flaky), \
                mock.patch.object(pgstate, "TOKEN_SAVE_BACKOFF", 0), CaptureLogs() as logs:
            pgstate.save_simplifi_token("access-retry", "refresh-retry")
        self.assertEqual(self.stored(), ("access-retry", "refresh-retry"))
        self.assertIn("Simplifi token save failed (attempt 1/5): OperationalError", logs.text)
        self.assertNotIn("access-retry", logs.text)

    def test_save_gives_up_loudly(self):
        def broken():
            raise psycopg.OperationalError("synthetic")

        with mock.patch.object(pgstate, "conn", broken), \
                mock.patch.object(pgstate, "TOKEN_SAVE_BACKOFF", 0), CaptureLogs() as logs:
            with self.assertRaises(psycopg.OperationalError):
                pgstate.save_simplifi_token("access-lost", "refresh-lost")
        self.assertIn("could NOT be saved", logs.text)
        self.assertEqual(self.stored(), OLD)

    def test_read_only_server_refused_before_refresh(self):
        c = pgstate.conn()
        c.execute("SET default_transaction_read_only = on")
        try:
            with self.assertRaises(pgstate.StateError):
                pgstate.check_writable()
        finally:
            c.execute("SET default_transaction_read_only = off")


if __name__ == "__main__":
    unittest.main()
