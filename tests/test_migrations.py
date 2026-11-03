"""Schema migrations: idempotent, safe to run concurrently (advisory lock),
owned by the app role, and a newer schema is refused. Throwaway Postgres."""
import threading
import unittest

import _env  # noqa: F401
import _pg

import pgstate  # noqa: E402


@_pg.require_pg
class TestMigrations(unittest.TestCase):
    def setUp(self):
        self.db_name, self.url = _pg.create_database()
        self.addCleanup(_pg.drop_database, self.db_name)

    def connect(self):
        c = pgstate.connect(self.url)
        self.addCleanup(c.close)
        return c

    def tables(self, c):
        return sorted(f"{r['schemaname']}.{r['tablename']}" for r in c.execute(
            "SELECT schemaname, tablename FROM pg_tables WHERE schemaname IN ('public', 'amazon')"))

    def test_fresh_database_gets_every_table(self):
        c = self.connect()
        self.assertIsNone(pgstate.schema_version(c))
        self.assertEqual(pgstate.migrate(c), len(pgstate.MIGRATIONS))
        self.assertEqual(pgstate.schema_version(c), pgstate.LATEST)
        self.assertEqual(self.tables(c), sorted(list(pgstate.STATE_TABLES) + ["public.schema_migrations"]))

    def test_idempotent(self):
        c = self.connect()
        pgstate.migrate(c)
        before = self.tables(c)
        for _ in range(3):
            self.assertEqual(pgstate.migrate(c), 0)
        self.assertEqual(self.tables(c), before)
        rows = c.execute("SELECT version FROM public.schema_migrations ORDER BY version").fetchall()
        self.assertEqual([r["version"] for r in rows], [v for v, _, _ in pgstate.MIGRATIONS])

    def test_concurrent_runs_apply_once(self):
        n = 8
        barrier = threading.Barrier(n)
        applied, errors = [], []
        conns = [self.connect() for _ in range(n)]

        def run(c):
            try:
                barrier.wait()
                applied.append(pgstate.migrate(c))
            except Exception as e:  # pragma: no cover (reported below)
                errors.append(type(e).__name__)

        threads = [threading.Thread(target=run, args=(c,)) for c in conns]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        self.assertEqual(errors, [])
        self.assertEqual(sorted(applied), [0] * (n - 1) + [len(pgstate.MIGRATIONS)])
        self.assertEqual(pgstate.schema_version(conns[0]), pgstate.LATEST)

    def test_lock_serializes(self):
        # While one session holds the migration lock, another waits for it.
        holder, waiter = self.connect(), self.connect()
        holder.autocommit = False
        holder.execute("SELECT pg_advisory_xact_lock(%s, %s)", pgstate.LOCK_MIGRATE)
        done = threading.Event()

        def run():
            pgstate.migrate(waiter)
            done.set()

        t = threading.Thread(target=run)
        t.start()
        self.assertFalse(done.wait(1.0), "migrate did not wait for the advisory lock")
        holder.rollback()
        self.assertTrue(done.wait(30))
        t.join()

    def test_app_role_owns_everything(self):
        c = self.connect()
        pgstate.migrate(c)
        me = c.execute("SELECT current_user AS u").fetchone()["u"]
        self.assertEqual(me, _pg.APP_ROLE)
        owners = c.execute("""
            SELECT DISTINCT pg_get_userbyid(cl.relowner) AS owner
            FROM pg_class cl JOIN pg_namespace n ON n.oid = cl.relnamespace
            WHERE n.nspname IN ('public', 'amazon') AND cl.relkind IN ('r', 'i', 'S')""").fetchall()
        self.assertEqual({r["owner"] for r in owners}, {me})
        schema_owner = c.execute("SELECT pg_get_userbyid(nspowner) AS o FROM pg_namespace "
                                 "WHERE nspname = 'amazon'").fetchone()["o"]
        self.assertEqual(schema_owner, me)

    def test_newer_schema_is_refused(self):
        c = self.connect()
        pgstate.migrate(c)
        c.execute("INSERT INTO public.schema_migrations (version, name) VALUES (%s, 'from the future')",
                  (pgstate.LATEST + 1,))
        with self.assertRaises(pgstate.SchemaTooNew):
            pgstate.migrate(c)

    def test_process_connection_migrates_on_first_use(self):
        import os
        old = os.environ.get("DATABASE_URL")
        os.environ["DATABASE_URL"] = self.url
        pgstate.close()
        try:
            c = pgstate.conn()
            self.assertEqual(pgstate.schema_version(c), pgstate.LATEST)
            self.assertIs(pgstate.conn(), c)  # one connection per process
            self.assertEqual(c.execute("SHOW TimeZone").fetchone()["TimeZone"], "UTC")
        finally:
            pgstate.close()
            if old is None:
                os.environ.pop("DATABASE_URL", None)
            else:
                os.environ["DATABASE_URL"] = old


if __name__ == "__main__":
    unittest.main()
