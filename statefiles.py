#!/usr/bin/env python3
"""import-state and export-state: move the job state between the v0.1.3
state files (under STATE_DIR) and Postgres (DATABASE_URL).

    statefiles.py import [--replace] [--verify-only]
    statefiles.py export [--replace]

import reads every v0.1.3 state file (same paths and env overrides as
v0.1.3) and loads it into Postgres in ONE transaction, refusing a database
that already holds state unless --replace. Before committing it compares,
per table, the row count and a sha256 of a canonical serialization computed
from the files and again from Postgres; any difference rolls the whole load
back. --verify-only only compares (no writes).

export is the rollback: it writes Postgres back to the v0.1.3 files, in the
v0.1.3 formats (the JSON files byte for byte as v0.1.3 writes them, the rules
and cookie files verbatim, the SQLite file with the v0.1.3 schema), then
reads the written files back and compares them with Postgres the same way.
Existing files are kept as <name>.pre-export-<UTC time> with --replace and
never overwritten without it.

Both print counts and hashes only, never values. Exit 0 only when every
table matches; 1 on a mismatch or refusal; 2 on a usage error or a missing
DATABASE_URL.
"""
import argparse
import base64
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
for _p in (str(APP_DIR), str(APP_DIR / "amazon")):
    if _p not in sys.path:
        sys.path.append(_p)

import psycopg  # noqa: E402

import pgstate  # noqa: E402

# The v0.1.3 SQLite schema (amazon/db.py SCHEMA_SQL), used to write the file
# back on export. Do not change: it is the rollback format.
SQLITE_SCHEMA_V013 = """
CREATE TABLE IF NOT EXISTS orders (
    order_number TEXT PRIMARY KEY,
    order_date   TEXT NOT NULL,
    grand_total  REAL,
    payment_method TEXT,
    payment_last_4 TEXT,
    raw_json     TEXT,
    created_at   TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS items (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    order_number TEXT NOT NULL REFERENCES orders(order_number),
    title        TEXT NOT NULL,
    price        REAL,
    quantity     INTEGER DEFAULT 1,
    seller       TEXT,
    link         TEXT,
    image_link   TEXT,
    category     TEXT,
    created_at   TEXT DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_items_order ON items(order_number);
CREATE INDEX IF NOT EXISTS idx_items_category ON items(category);

CREATE TABLE IF NOT EXISTS transactions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    order_number    TEXT,
    completed_date  TEXT,
    grand_total     REAL,
    payment_method  TEXT,
    seller          TEXT,
    is_refund       INTEGER DEFAULT 0,
    created_at      TEXT DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_transactions_date ON transactions(completed_date);
CREATE INDEX IF NOT EXISTS idx_transactions_amount ON transactions(grand_total);

CREATE TABLE IF NOT EXISTS matches (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    amazon_transaction_id INTEGER REFERENCES transactions(id),
    firefly_transaction_id INTEGER,
    order_number        TEXT,
    status              TEXT NOT NULL CHECK(status IN ('matched', 'ambiguous', 'unmatched')),
    match_score         REAL,
    notes               TEXT,
    created_at          TEXT DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_matches_status ON matches(status);
CREATE INDEX IF NOT EXISTS idx_matches_firefly ON matches(firefly_transaction_id);

CREATE TABLE IF NOT EXISTS category_cache (
    title_hash TEXT PRIMARY KEY,
    title      TEXT NOT NULL,
    category   TEXT NOT NULL,
    source     TEXT NOT NULL CHECK(source IN ('keyword', 'llm', 'manual')),
    created_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS sync_log (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    last_run        TEXT NOT NULL,
    orders_fetched  INTEGER DEFAULT 0,
    items_fetched   INTEGER DEFAULT 0,
    transactions_fetched INTEGER DEFAULT 0,
    status          TEXT NOT NULL,
    details         TEXT,
    created_at      TEXT DEFAULT (datetime('now'))
);
"""

# Columns of the six SQLite tables, in order, with their SQLite types, and
# each table's primary key.
AMAZON_COLUMNS = {
    "orders": [("order_number", "TEXT"), ("order_date", "TEXT"), ("grand_total", "REAL"),
               ("payment_method", "TEXT"), ("payment_last_4", "TEXT"), ("raw_json", "TEXT"),
               ("created_at", "TEXT")],
    "items": [("id", "INTEGER"), ("order_number", "TEXT"), ("title", "TEXT"), ("price", "REAL"),
              ("quantity", "INTEGER"), ("seller", "TEXT"), ("link", "TEXT"), ("image_link", "TEXT"),
              ("category", "TEXT"), ("created_at", "TEXT")],
    "transactions": [("id", "INTEGER"), ("order_number", "TEXT"), ("completed_date", "TEXT"),
                     ("grand_total", "REAL"), ("payment_method", "TEXT"), ("seller", "TEXT"),
                     ("is_refund", "INTEGER"), ("created_at", "TEXT")],
    "matches": [("id", "INTEGER"), ("amazon_transaction_id", "INTEGER"),
                ("firefly_transaction_id", "INTEGER"), ("order_number", "TEXT"), ("status", "TEXT"),
                ("match_score", "REAL"), ("notes", "TEXT"), ("created_at", "TEXT")],
    "category_cache": [("title_hash", "TEXT"), ("title", "TEXT"), ("category", "TEXT"),
                       ("source", "TEXT"), ("created_at", "TEXT")],
    "sync_log": [("id", "INTEGER"), ("last_run", "TEXT"), ("orders_fetched", "INTEGER"),
                 ("items_fetched", "INTEGER"), ("transactions_fetched", "INTEGER"),
                 ("status", "TEXT"), ("details", "TEXT"), ("created_at", "TEXT")],
}
AMAZON_PK = {"orders": "order_number", "category_cache": "title_hash",
             "items": "id", "transactions": "id", "matches": "id", "sync_log": "id"}
# Parents before children (foreign keys).
AMAZON_LOAD_ORDER = ("orders", "items", "transactions", "matches", "category_cache", "sync_log")
_PY_TYPES = {"TEXT": str, "REAL": float, "INTEGER": int}

# The datasets compared, in report order. "amazon.sequences" is the next-id
# state of the four AUTOINCREMENT tables (sqlite_sequence / identity).
DATASETS = (
    "public.simplifi_token", "public.sync_state", "public.sync_posted",
    "public.account_map", "public.category_map",
    *(f"amazon.{t}" for t in AMAZON_LOAD_ORDER),
    "amazon.sequences", "amazon.rules", "amazon.session",
)

# Files import-state cannot do without (rules and the cookie jar are optional,
# as in v0.1.3).
REQUIRED_FILES = ("simplifi_token", "sync_state", "account_map", "category_map", "amazon_db")


class StateFileError(RuntimeError):
    """A state file is missing, unreadable or not in the v0.1.3 format."""


class Refused(RuntimeError):
    pass


# ------------------------------------------------------------------ paths ----

def state_paths() -> dict:
    """The v0.1.3 state file paths: STATE_DIR plus the per-file overrides."""
    import config as amazon_config  # amazon/config.py
    state_dir = Path(os.environ.get("STATE_DIR", "/state"))
    env = os.environ.get
    orders_dir = Path(env("AMAZONORDERS_CONFIG_DIR", str(state_dir / "amazonorders")))
    return {
        "simplifi_token": Path(env("SIMPLIFI_TOKEN_FILE", str(state_dir / "simplifi_token.json"))),
        "sync_state": Path(env("SYNC_STATE_FILE", str(state_dir / "sync_state.json"))),
        "account_map": Path(env("ACCOUNT_MAP_FILE", str(state_dir / "account_map.json"))),
        "category_map": Path(env("CATEGORY_MAP_FILE", str(state_dir / "category_map.json"))),
        "amazon_db": Path(env("AMAZON_DB_PATH", str(state_dir / "amazon_orders.db"))),
        "amazon_rules": amazon_config.rules_path(),
        "amazon_cookies": orders_dir / "cookies.json",
        "amazon_config_yml": orders_dir / "config.yml",
    }


LABELS = {
    "simplifi_token": "Simplifi token", "sync_state": "sync state", "account_map": "account map",
    "category_map": "category map", "amazon_db": "amazon orders db", "amazon_rules": "amazon rules",
    "amazon_cookies": "amazon-orders cookie jar", "amazon_config_yml": "amazon-orders config.yml",
}


# -------------------------------------------------------------- canonical ----

def canonical_hash(rows: list) -> str:
    """sha256 of one canonical JSON line per row (sorted keys, no spaces)."""
    h = hashlib.sha256()
    for i, row in enumerate(rows):
        if i:
            h.update(b"\n")
        h.update(json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode())
    return h.hexdigest()


def _b64(b):
    return base64.b64encode(b).decode() if b is not None else None


def _pk_sorted(table: str, rows: list) -> list:
    pk = AMAZON_PK[table]
    return sorted(rows, key=lambda r: r[pk])


# ------------------------------------------------------------- file side ----

def _read_json(path: Path, what: str):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError) as e:
        raise StateFileError(f"{what} ({path}) could not be read: {type(e).__name__}") from None


def _str_map(obj, what: str, values_nullable: bool) -> list:
    if not isinstance(obj, dict):
        raise StateFileError(f"{what}: top level must be a JSON object")
    rows = []
    for i, (k, v) in enumerate(obj.items()):
        if not (isinstance(v, str) or (values_nullable and v is None)):
            raise StateFileError(f"{what}: entry {i} has a value of type {type(v).__name__}, "
                                 f"expected a string")
        rows.append([i, k, v])
    return rows


def read_sqlite(path: Path) -> dict:
    """The six tables (rows in primary key order) and the sequences of the
    v0.1.3 SQLite file. Refuses columns or value types the Postgres tables
    cannot hold faithfully.

    Reads a private copy of the file (and its -wal, whose committed pages a
    reader applies), so the original is never opened: even a read-only open
    of a WAL database leaves -wal and -shm files behind."""
    if not path.is_file():
        raise StateFileError(f"amazon orders db ({path}) does not exist")
    with tempfile.TemporaryDirectory(prefix="statefiles-") as tmp:
        copy = Path(tmp) / "copy.db"
        shutil.copyfile(path, copy)
        wal = Path(str(path) + "-wal")
        if wal.is_file():
            shutil.copyfile(wal, Path(str(copy) + "-wal"))
        return _read_sqlite_copy(copy, path)


def _read_sqlite_copy(copy: Path, path: Path) -> dict:
    try:
        con = sqlite3.connect(copy)
    except sqlite3.Error as e:
        raise StateFileError(f"amazon orders db ({path}) could not be opened: {type(e).__name__}") from None
    con.row_factory = sqlite3.Row
    out = {}
    try:
        for table, cols in AMAZON_COLUMNS.items():
            found = [(r["name"], r["type"].upper()) for r in con.execute(f"PRAGMA table_info({table})")]
            if found != cols:
                raise StateFileError(f"amazon orders db: table {table} is missing or has unexpected columns")
            rows = []
            bad = {}
            for r in con.execute(f"SELECT * FROM {table}"):
                row = {}
                for name, typ in cols:
                    v = r[name]
                    if v is not None and type(v) is not _PY_TYPES[typ]:
                        bad[name] = bad.get(name, 0) + 1
                    row[name] = v
                rows.append(row)
            if bad:
                detail = ", ".join(f"{k} ({n} rows)" for k, n in sorted(bad.items()))
                raise StateFileError(f"amazon orders db: {table} has values whose storage type does "
                                     f"not match the column type: {detail}")
            out[table] = _pk_sorted(table, rows)
        seqs = {}
        has_seq = con.execute("SELECT 1 FROM sqlite_master WHERE name = 'sqlite_sequence'").fetchone()
        if has_seq:
            seqs = {r["name"]: r["seq"] for r in con.execute("SELECT name, seq FROM sqlite_sequence")}
        out["sequences"] = []
        for table in pgstate.AMAZON_ID_TABLES:
            max_id = max((r["id"] for r in out[table]), default=0)
            out["sequences"].append({"table": table, "next_after": max(int(seqs.get(table) or 0), max_id)})
    except sqlite3.Error as e:
        raise StateFileError(f"amazon orders db ({path}) could not be read: {type(e).__name__}") from None
    finally:
        con.close()
    return out


def read_files(paths: dict, require: bool = True) -> dict:
    """Every dataset from the v0.1.3 files, canonical. Raises StateFileError
    for a missing required file or one not in the v0.1.3 format."""
    import config as amazon_config
    missing = [k for k in REQUIRED_FILES if not paths[k].is_file()]
    if missing and require:
        raise StateFileError("missing state file(s): " +
                             ", ".join(f"{LABELS[k]} ({paths[k]})" for k in missing))
    data = {}

    tok = _read_json(paths["simplifi_token"], LABELS["simplifi_token"]) if paths["simplifi_token"].is_file() else None
    if tok is not None and not (isinstance(tok, dict) and isinstance(tok.get("access"), str)
                                and isinstance(tok.get("refresh"), str)):
        raise StateFileError("Simplifi token: expected an object with string access and refresh")
    data["public.simplifi_token"] = [tok] if tok is not None else []

    st = _read_json(paths["sync_state"], LABELS["sync_state"]) if paths["sync_state"].is_file() else None
    if st is not None:
        if not isinstance(st, dict):
            raise StateFileError("sync state: top level must be a JSON object")
        ids = st.get("synced_ids", [])
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
            raise StateFileError("sync state: synced_ids must be a list of strings")
        if len(set(ids)) != len(ids):
            raise StateFileError("sync state: synced_ids has duplicates")
        last = st.get("last_sync")
        if last is not None:
            if not isinstance(last, str):
                raise StateFileError("sync state: last_sync must be an ISO timestamp or null")
            try:
                datetime.fromisoformat(last)
            except ValueError:
                raise StateFileError("sync state: last_sync is not an ISO timestamp") from None
        data["public.sync_state"] = [{k: v for k, v in st.items() if k != "synced_ids"}]
        data["public.sync_posted"] = [[i, s] for i, s in enumerate(ids)]
    else:
        data["public.sync_state"] = []
        data["public.sync_posted"] = []

    for key, nullable in (("account_map", False), ("category_map", True)):
        obj = _read_json(paths[key], LABELS[key]) if paths[key].is_file() else {}
        data[f"public.{key}"] = _str_map(obj, LABELS[key], nullable)

    if paths["amazon_db"].is_file():
        sq = read_sqlite(paths["amazon_db"])
    else:
        sq = {t: [] for t in AMAZON_COLUMNS}
        sq["sequences"] = [{"table": t, "next_after": 0} for t in pgstate.AMAZON_ID_TABLES]
    for t in AMAZON_LOAD_ORDER:
        data[f"amazon.{t}"] = sq[t]
    data["amazon.sequences"] = sq["sequences"]

    rules_path = paths["amazon_rules"]
    if rules_path.is_file():
        try:
            text = rules_path.read_text(encoding="utf-8")
        except (OSError, ValueError) as e:
            raise StateFileError(f"amazon rules ({rules_path}) could not be read: {type(e).__name__}") from None
        try:
            amazon_config.parse_rules_text(text, "amazon rules file")
        except amazon_config.RulesError:
            raise StateFileError(f"amazon rules ({rules_path}) is not a valid rules document "
                                 f"(selfcheck --files shows why)") from None
        data["amazon.rules"] = [text]
    else:
        data["amazon.rules"] = []

    cookies = paths["amazon_cookies"].read_bytes() if paths["amazon_cookies"].is_file() else None
    yml = paths["amazon_config_yml"].read_bytes() if paths["amazon_config_yml"].is_file() else None
    data["amazon.session"] = ([{"cookies": _b64(cookies), "config_yml": _b64(yml)}]
                              if cookies is not None or yml is not None else [])
    return data


# --------------------------------------------------------- Postgres side ----

def read_pg(c: psycopg.Connection) -> dict:
    """Every dataset from Postgres, in the same canonical form as read_files."""
    data = {}
    tok = c.execute("SELECT access, refresh FROM public.simplifi_token").fetchall()
    data["public.simplifi_token"] = [{"access": r["access"], "refresh": r["refresh"]} for r in tok]
    st = c.execute("SELECT last_sync, extra FROM public.sync_state").fetchall()
    data["public.sync_state"] = [
        {"last_sync": r["last_sync"].isoformat() if r["last_sync"] else None, **r["extra"]} for r in st]
    posted = c.execute("SELECT simplifi_id FROM public.sync_posted ORDER BY pos").fetchall()
    data["public.sync_posted"] = [[i, r["simplifi_id"]] for i, r in enumerate(posted)]
    data["public.account_map"] = [[i, r["simplifi_id"], r["firefly_id"]] for i, r in enumerate(
        c.execute("SELECT simplifi_id, firefly_id FROM public.account_map ORDER BY pos"))]
    data["public.category_map"] = [[i, r["simplifi_id"], r["name"]] for i, r in enumerate(
        c.execute("SELECT simplifi_id, name FROM public.category_map ORDER BY pos"))]
    for t in AMAZON_LOAD_ORDER:
        cols = ", ".join(n for n, _ in AMAZON_COLUMNS[t])
        rows = [dict(r) for r in c.execute(f"SELECT {cols} FROM amazon.{t}")]
        data[f"amazon.{t}"] = _pk_sorted(t, rows)
    seqs = []
    for t in pgstate.AMAZON_ID_TABLES:
        name = c.execute("SELECT pg_get_serial_sequence(%s, 'id') AS s", (f"amazon.{t}",)).fetchone()["s"]
        r = c.execute(f"SELECT last_value, is_called FROM {name}").fetchone()
        seqs.append({"table": t, "next_after": r["last_value"] if r["is_called"] else 0})
    data["amazon.sequences"] = seqs
    data["amazon.rules"] = [r["doc"] for r in c.execute("SELECT doc::text AS doc FROM amazon.rules")]
    data["amazon.session"] = [{"cookies": _b64(_bytes(r["cookies"])), "config_yml": _b64(_bytes(r["config_yml"]))}
                              for r in c.execute("SELECT cookies, config_yml FROM amazon.session")]
    return data


def _bytes(v):
    return bytes(v) if v is not None else None


def load_pg(c: psycopg.Connection, data: dict, raw: dict):
    """Insert the datasets (inside the caller's transaction). raw holds what
    canonical form loses: the exact sync_state document order."""
    for tok in data["public.simplifi_token"]:
        c.execute("INSERT INTO public.simplifi_token (id, access, refresh) VALUES (1, %s, %s)",
                  (tok["access"], tok["refresh"]))
    for st in data["public.sync_state"]:
        last = st.get("last_sync")
        extra = {k: v for k, v in raw["sync_state_doc"].items() if k not in ("last_sync", "synced_ids")}
        c.execute("INSERT INTO public.sync_state (id, last_sync, extra) VALUES (1, %s, %s)",
                  (datetime.fromisoformat(last) if last else None, psycopg.types.json.Json(extra)))
    with c.cursor() as cur:
        posted = data["public.sync_posted"]
        if posted:
            cur.executemany("INSERT INTO public.sync_posted (pos, simplifi_id) VALUES (%s, %s)", posted)
            cur.execute("SELECT setval(pg_get_serial_sequence('public.sync_posted', 'pos'), %s, true)",
                        (len(posted) - 1 if len(posted) > 1 else 1,))
        for key, col in (("account_map", "firefly_id"), ("category_map", "name")):
            rows = data[f"public.{key}"]
            if rows:
                cur.executemany(f"INSERT INTO public.{key} (pos, simplifi_id, {col}) VALUES (%s, %s, %s)", rows)
        for t in AMAZON_LOAD_ORDER:
            rows = data[f"amazon.{t}"]
            if not rows:
                continue
            cols = [n for n, _ in AMAZON_COLUMNS[t]]
            sql = (f"INSERT INTO amazon.{t} ({', '.join(cols)}) "
                   f"VALUES ({', '.join(['%s'] * len(cols))})")
            cur.executemany(sql, [tuple(r[n] for n in cols) for r in rows])
        for s in data["amazon.sequences"]:
            seq = f"amazon.{s['table']}"
            if s["next_after"] > 0:
                cur.execute("SELECT setval(pg_get_serial_sequence(%s, 'id'), %s, true)", (seq, s["next_after"]))
            else:
                cur.execute("SELECT setval(pg_get_serial_sequence(%s, 'id'), 1, false)", (seq,))
    for text in data["amazon.rules"]:
        c.execute("INSERT INTO amazon.rules (id, doc) VALUES (1, %s::json)", (text,))
    for s in data["amazon.session"]:
        c.execute("INSERT INTO amazon.session (id, cookies, config_yml) VALUES (1, %s, %s)",
                  (raw["cookies"], raw["config_yml"]))


# ----------------------------------------------------------------- report ----

def compare(left: dict, right: dict, left_name: str, right_name: str) -> bool:
    """Print counts and hashes per dataset; True when everything matches."""
    w = max(len(d) for d in DATASETS)
    print(f"{'table':<{w}}  {left_name + ' rows':>10}  {right_name + ' rows':>10}  "
          f"{'sha256 ' + left_name:<17}  {'sha256 ' + right_name:<17}  result")
    ok = True
    for d in DATASETS:
        lr, rr = left.get(d, []), right.get(d, [])
        lfull, rfull = canonical_hash(lr), canonical_hash(rr)
        lh, rh = lfull[:16], rfull[:16]
        same = len(lr) == len(rr) and lfull == rfull
        ok &= same
        print(f"{d:<{w}}  {len(lr):>10}  {len(rr):>10}  {lh:<17}  {rh:<17}  {'OK' if same else 'MISMATCH'}")
    return ok


# ------------------------------------------------------------------ import ----

# Tests set this to tamper with the loaded data inside the import transaction.
_after_load_hook = None


def _raw_extras(paths: dict) -> dict:
    """What the canonical datasets drop: the sync_state key order and the
    exact cookie and config.yml bytes."""
    raw = {"sync_state_doc": {}, "cookies": None, "config_yml": None}
    if paths["sync_state"].is_file():
        raw["sync_state_doc"] = _read_json(paths["sync_state"], LABELS["sync_state"])
    if paths["amazon_cookies"].is_file():
        raw["cookies"] = paths["amazon_cookies"].read_bytes()
    if paths["amazon_config_yml"].is_file():
        raw["config_yml"] = paths["amazon_config_yml"].read_bytes()
    return raw


class _Mismatch(Exception):
    pass


def cmd_import(replace: bool, verify_only: bool) -> int:
    paths = state_paths()
    print(f"import-state: v0.1.3 state files from STATE_DIR={os.environ.get('STATE_DIR', '/state')}")
    for k, p in paths.items():
        print(f"  {LABELS[k]:<26} {'present' if p.is_file() else 'absent':<8} {p}")
    try:
        files = read_files(paths)
        raw = _raw_extras(paths)
    except StateFileError as e:
        print(f"FAIL  {e}")
        return 1

    c = pgstate.connect()
    try:
        if verify_only:
            if pgstate.schema_version(c) != pgstate.LATEST:
                print("FAIL  database schema is not current; nothing to verify")
                return 1
            with c.transaction():
                c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                pg = read_pg(c)
            ok = compare(files, pg, "files", "pg")
            print(f"import-state --verify-only: {'all tables match' if ok else 'MISMATCH, see above'}")
            return 0 if ok else 1

        pgstate.migrate(c)
        try:
            with c.transaction():
                if not c.execute("SELECT pg_try_advisory_xact_lock(%s, %s) AS ok",
                                 pgstate.LOCK_SYNC).fetchone()["ok"]:
                    raise Refused("a sync is running (advisory lock held)")
                counts = pgstate.table_counts(c)
                held = {t: n for t, n in counts.items() if n}
                if held and not replace:
                    print("Postgres already holds state: " +
                          ", ".join(f"{t} {n} rows" for t, n in held.items()))
                    raise Refused("target is not empty; pass --replace to overwrite it")
                if held:
                    c.execute("TRUNCATE " + ", ".join(pgstate.STATE_TABLES) + " RESTART IDENTITY CASCADE")
                    print(f"--replace: cleared {len(held)} table(s)")
                load_pg(c, files, raw)
                if _after_load_hook:
                    _after_load_hook(c)
                pg = read_pg(c)
                ok = compare(files, pg, "files", "pg")
                if not ok:
                    raise _Mismatch()
        except Refused as e:
            print(f"FAIL  refused: {e}")
            return 1
        except _Mismatch:
            print("import-state: MISMATCH, rolled back; Postgres is unchanged")
            return 1
        print("import-state: loaded in one transaction; all tables match")
        return 0
    finally:
        c.close()


# ------------------------------------------------------------------ export ----

def _json_text(obj) -> str:
    # Exactly what v0.1.3 writes: json.dump(obj, f, indent=2), no newline.
    return json.dumps(obj, indent=2)


def _write_atomic(path: Path, data: bytes, mode: int):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.export-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _write_sqlite(path: Path, data: dict, mode: int):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.export-")
    os.close(fd)
    os.unlink(tmp)
    try:
        con = sqlite3.connect(tmp)
        con.executescript(SQLITE_SCHEMA_V013)
        for t in AMAZON_LOAD_ORDER:
            cols = [n for n, _ in AMAZON_COLUMNS[t]]
            con.executemany(f"INSERT INTO {t} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                            [tuple(r[n] for n in cols) for r in data[f"amazon.{t}"]])
        for s in data["amazon.sequences"]:
            con.execute("DELETE FROM sqlite_sequence WHERE name = ?", (s["table"],))
            if s["next_after"] > 0:
                con.execute("INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)", (s["table"], s["next_after"]))
        con.commit()
        # v0.1.3 opens the file in WAL mode; the mode is stored in the file.
        con.execute("PRAGMA journal_mode=WAL")
        con.close()
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        for suffix in ("", "-wal", "-shm", "-journal"):
            Path(tmp + suffix).unlink(missing_ok=True)


def _mode_of(path: Path) -> int:
    try:
        return path.stat().st_mode & 0o777
    except OSError:
        return 0o600


def cmd_export(replace: bool) -> int:
    paths = state_paths()
    print(f"export-state: Postgres to v0.1.3 state files in STATE_DIR={os.environ.get('STATE_DIR', '/state')}")
    c = pgstate.connect()
    try:
        pgstate.migrate(c)
        if not pgstate.try_sync_lock(c):
            print("FAIL  refused: a sync is running (advisory lock held)")
            return 1
        with c.transaction():
            c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            pg = read_pg(c)
            st = c.execute("SELECT last_sync, extra FROM public.sync_state").fetchone()
            session = pgstate.load_amazon_session(c)
    finally:
        c.close()

    # What to write: everything v0.1.3 always has, plus the optional files
    # that exist in Postgres.
    out = {}
    if pg["public.simplifi_token"]:
        out["simplifi_token"] = _json_text(pg["public.simplifi_token"][0]).encode()
    else:
        print("WARN  no Simplifi token in Postgres; simplifi_token.json not written")
    if st is not None:
        doc = {"last_sync": st["last_sync"].isoformat() if st["last_sync"] else None,
               "synced_ids": [s for _, s in pg["public.sync_posted"]], **st["extra"]}
        out["sync_state"] = _json_text(doc).encode()
    out["account_map"] = _json_text({k: v for _, k, v in pg["public.account_map"]}).encode()
    out["category_map"] = _json_text({k: v for _, k, v in pg["public.category_map"]}).encode()
    out["amazon_db"] = None  # written by _write_sqlite
    if pg["amazon.rules"]:
        out["amazon_rules"] = pg["amazon.rules"][0].encode("utf-8")
    if session["cookies"] is not None:
        out["amazon_cookies"] = session["cookies"]
    if session["config_yml"] is not None:
        out["amazon_config_yml"] = session["config_yml"]

    targets = {k: paths[k] for k in out}
    existing = [p for p in targets.values() if p.exists()]
    db = paths["amazon_db"]
    existing += [Path(str(db) + s) for s in ("-wal", "-shm") if Path(str(db) + s).exists()]
    if existing and not replace:
        print("FAIL  refused: these files exist; pass --replace to keep them as "
              "<name>.pre-export-<time> and write new ones:")
        for p in existing:
            print(f"  {p}")
        return 1
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    modes = {k: _mode_of(p) for k, p in targets.items()}
    for p in existing:
        backup = p.with_name(f"{p.name}.pre-export-{stamp}")
        os.replace(p, backup)
        print(f"  kept {p.name} as {backup.name}")

    for k, p in targets.items():
        if k == "amazon_db":
            _write_sqlite(p, pg, modes[k])
        else:
            _write_atomic(p, out[k], modes[k])
        print(f"  wrote {LABELS[k]:<26} {p}")

    # Read back what was written and compare with Postgres. Datasets for
    # files not written (absent in Postgres) are empty on both sides.
    try:
        files = read_files(paths, require=False)
    except StateFileError as e:
        print(f"FAIL  written files could not be read back: {e}")
        return 1
    ok = compare(pg, files, "pg", "files")
    print(f"export-state: {'all tables match' if ok else 'MISMATCH, see above'}")
    return 0 if ok else 1


# -------------------------------------------------------------------- main ----

def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="statefiles", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_imp = sub.add_parser("import", prog="import-state",
                           help="load the v0.1.3 state files into Postgres (one transaction)",
                           description="Load every v0.1.3 state file from STATE_DIR into Postgres in "
                                       "one transaction, then compare row counts and content hashes "
                                       "per table. Prints counts and hashes only.")
    p_imp.add_argument("--replace", action="store_true",
                       help="replace state already in Postgres (default: refuse)")
    p_imp.add_argument("--verify-only", action="store_true",
                       help="only compare the files with Postgres; write nothing")
    p_exp = sub.add_parser("export", prog="export-state",
                           help="write Postgres back to the v0.1.3 state files (rollback)",
                           description="Write the Postgres state to the v0.1.3 state files in "
                                       "STATE_DIR, then read them back and compare per table. "
                                       "Prints counts and hashes only.")
    p_exp.add_argument("--replace", action="store_true",
                       help="keep existing files as <name>.pre-export-<time> and write new ones "
                            "(default: refuse)")
    args = parser.parse_args(argv)
    if not pgstate.database_url():
        print(f"FAIL  {pgstate.DATABASE_URL_VAR} is not set")
        return 2
    try:
        if args.cmd == "import":
            return cmd_import(args.replace, args.verify_only)
        return cmd_export(args.replace)
    except pgstate.StateError as e:
        print(f"FAIL  {e}")
        return 1
    except psycopg.Error as e:
        # Only the type and SQLSTATE: messages can quote row values.
        print(f"FAIL  Postgres error: {type(e).__name__} (SQLSTATE {getattr(e, 'sqlstate', None)})")
        return 1


if __name__ == "__main__":
    sys.exit(main())
