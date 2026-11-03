"""Throwaway Postgres databases for the tests.

TEST_DATABASE_URL is an admin connection (a superuser, e.g. the postgres:18
service container in CI). Each test class gets a fresh database owned by a
plain role (fs_app, no superuser, no CREATEDB), like the real finance_sync
role, and DATABASE_URL points at it. The database is dropped afterwards.

Without TEST_DATABASE_URL the Postgres tests are skipped, unless
FINANCE_SYNC_REQUIRE_PG=1 (CI), which turns the skip into a failure.
"""
import os
import unittest
import uuid
from urllib.parse import urlsplit, urlunsplit

import _env  # noqa: F401

ADMIN_URL = os.environ.get("TEST_DATABASE_URL", "").strip()
REQUIRED = os.environ.get("FINANCE_SYNC_REQUIRE_PG", "").strip() == "1"
APP_ROLE = "fs_app"
APP_PASSWORD = "fs-app-synthetic"  # betterleaks:allow (synthetic test role)


def available() -> bool:
    if ADMIN_URL:
        return True
    if REQUIRED:
        raise RuntimeError("FINANCE_SYNC_REQUIRE_PG=1 but TEST_DATABASE_URL is not set")
    return False


def _admin():
    import psycopg
    return psycopg.connect(ADMIN_URL, autocommit=True)


def _url_for(dbname: str) -> str:
    parts = urlsplit(ADMIN_URL)
    host = parts.hostname or "localhost"
    netloc = f"{APP_ROLE}:{APP_PASSWORD}@{host}" + (f":{parts.port}" if parts.port else "")
    query = parts.query or "sslmode=disable"
    return urlunsplit((parts.scheme, netloc, f"/{dbname}", query, ""))


def create_database() -> tuple:
    """(name, url) of a new empty database owned by the app role."""
    name = "fs_test_" + uuid.uuid4().hex[:12]
    with _admin() as c:
        exists = c.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (APP_ROLE,)).fetchone()
        if not exists:
            c.execute(f"CREATE ROLE {APP_ROLE} LOGIN PASSWORD '{APP_PASSWORD}' "
                      f"NOSUPERUSER NOCREATEDB NOCREATEROLE")
        c.execute(f"CREATE DATABASE {name} OWNER {APP_ROLE}")
    return name, _url_for(name)


def drop_database(name: str):
    with _admin() as c:
        c.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


def require_pg(cls):
    """Class decorator: skip without a test server (fail with REQUIRED)."""
    return unittest.skipUnless(available(), "set TEST_DATABASE_URL (a throwaway Postgres)")(cls)


class PgTestCase(unittest.TestCase):
    """A fresh database per test class, as DATABASE_URL; pgstate reconnects."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        import pgstate
        cls.db_name, cls.db_url = create_database()
        cls._old_url = os.environ.get("DATABASE_URL")
        os.environ["DATABASE_URL"] = cls.db_url
        pgstate.close()

    @classmethod
    def tearDownClass(cls):
        import pgstate
        pgstate.close()
        if cls._old_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = cls._old_url
        drop_database(cls.db_name)
        super().tearDownClass()

    @staticmethod
    def reset_state():
        """Empty every state table (schema stays), identities restarted."""
        import pgstate
        c = pgstate.conn()
        c.execute("TRUNCATE " + ", ".join(pgstate.STATE_TABLES) + " RESTART IDENTITY CASCADE")
