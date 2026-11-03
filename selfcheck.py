#!/usr/bin/env python3
"""Preflight check for the finance sync jobs.

Checks, without changing any state:
  - the required environment variables are set (names only, values are never printed)
  - Postgres (DATABASE_URL) answers, accepts writes (not a standby) and its
    schema is at this image's version (migrations current; selfcheck never
    migrates)
  - the state is present in Postgres: the Simplifi token, the sync state and
    the account and category maps (sync), the Amazon order tables and rules
    (amazon-enrich). Counts only; missing rules or cookies are warnings.
  - Firefly III answers GET /api/v1/about with the configured token

With --files it checks the v0.1.3 state files under STATE_DIR instead (for
the import-state job): present, readable and in the v0.1.3 format, counts
only. No Postgres and no Firefly check then.

It never calls Simplifi (a token refresh would rotate the refresh token) or Amazon.
Exit code 0 when every check passes, 1 otherwise.
"""
import argparse
import json
import os
import sys
from pathlib import Path

import requests

APP_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(APP_DIR / "amazon"))

import sync_bridge  # noqa: E402  (Firefly URL and token resolution used by the sync)
import config as amazon_config  # noqa: E402  (same for the amazon job)
import pgstate  # noqa: E402

failures = 0


def ok(msg: str):
    print(f"OK    {msg}")


def fail(msg: str):
    global failures
    failures += 1
    print(f"FAIL  {msg}")


def warn(msg: str):
    print(f"WARN  {msg}")


def check_env(names):
    for name in names:
        if os.environ.get(name, "").strip():
            ok(f"env {name} is set")
        else:
            fail(f"env {name} is missing")


def _rules_summary(rules: dict) -> str:
    return (f"{len(rules['category_keywords'])} keyword rules, "
            f"fallback category {'set' if rules['llm_fallback_category'] else 'unset'}")


# -------------------------------------------------------------- Postgres ----

def check_postgres(want_sync: bool, want_amazon: bool):
    if not pgstate.database_url():
        fail(f"env {pgstate.DATABASE_URL_VAR} is missing")
        return
    ok(f"env {pgstate.DATABASE_URL_VAR} is set")
    try:
        c = pgstate.connect()
    except Exception as e:
        fail(f"Postgres connection failed: {type(e).__name__}")
        return
    try:
        _check_postgres(c, want_sync, want_amazon)
    except Exception as e:
        fail(f"Postgres check failed: {type(e).__name__}")
    finally:
        c.close()


def _check_postgres(c, want_sync: bool, want_amazon: bool):
    row = c.execute("SELECT current_setting('server_version') AS v, pg_is_in_recovery() AS standby, "
                    "current_setting('transaction_read_only') AS ro").fetchone()
    ok(f"Postgres connection (server {row['v']})")
    if row["standby"] or row["ro"] == "on":
        fail("Postgres is read-only (standby or read-only session); the jobs need the primary")
    else:
        ok("Postgres accepts writes (primary)")

    version = pgstate.schema_version(c)
    if version == pgstate.LATEST:
        ok(f"schema migrations current (version {version})")
    else:
        have = "no schema" if not version else f"version {version}"
        if not version or version < pgstate.LATEST:
            fail(f"schema is at {have}, this image expects version {pgstate.LATEST} "
                 f"(run import-state, or any job command, to migrate)")
        else:
            fail(f"schema is at {have}, newer than this image (version {pgstate.LATEST})")
        return

    n = pgstate.table_counts(c)
    if want_sync:
        if n["public.simplifi_token"]:
            ok("Simplifi token present in Postgres")
        else:
            fail("Simplifi token missing in Postgres (public.simplifi_token); seed it with import-state")
        if n["public.sync_state"]:
            ok(f"sync state present ({n['public.sync_posted']} synced transaction ids)")
        else:
            fail("sync state missing in Postgres (public.sync_state); seed it with import-state")
        for key, label in (("public.account_map", "account map"), ("public.category_map", "category map")):
            if n[key]:
                ok(f"{label} present ({n[key]} entries)")
            else:
                fail(f"{label} empty in Postgres ({key}); seed it with import-state")
    if want_amazon:
        counts = ", ".join(f"{t} {n['amazon.' + t]}" for t in pgstate.AMAZON_DB_TABLES)
        if any(n["amazon." + t] for t in pgstate.AMAZON_DB_TABLES):
            ok(f"amazon order tables present ({counts})")
        else:
            fail("amazon order tables are empty (amazon schema); seed them with import-state")
        text = pgstate.load_rules_text(c)
        if text is None:
            warn("amazon rules not present in Postgres (amazon.rules); classify runs with the empty "
                 "defaults: no keyword rules, no fallback category")
        else:
            try:
                rules = amazon_config.parse_rules_text(text, "amazon.rules")
            except amazon_config.RulesError as e:
                fail(f"amazon rules in Postgres are invalid: {type(e).__name__}")
            else:
                if rules["unknown_keys"]:
                    warn(f"amazon rules have unknown keys: {', '.join(rules['unknown_keys'])}")
                ok(f"amazon rules present in Postgres ({_rules_summary(rules)})")
        if pgstate.load_amazon_session(c)["cookies"] is not None:
            ok("amazon-orders cookie jar present in Postgres")
        else:
            warn("amazon-orders cookie jar not stored yet (saved after the first login)")


# ----------------------------------------------------------------- files ----

def check_files(want_sync: bool, want_amazon: bool):
    """The v0.1.3 state files (import-state's input)."""
    import statefiles
    state_dir = Path(os.environ.get("STATE_DIR", "/state"))
    if state_dir.is_dir() and os.access(state_dir, os.R_OK | os.X_OK):
        ok(f"STATE_DIR {state_dir} is readable")
    else:
        fail(f"STATE_DIR {state_dir} does not exist or is not readable")
        return
    paths = statefiles.state_paths()
    keys = []
    if want_sync:
        keys += ["simplifi_token", "sync_state", "account_map", "category_map"]
    if want_amazon:
        keys += ["amazon_db"]
    for k in keys:
        p = paths[k]
        if p.is_file() and os.access(p, os.R_OK):
            ok(f"state file present: {statefiles.LABELS[k]} ({p}, {p.stat().st_size} bytes)")
        else:
            fail(f"state file missing or unreadable: {statefiles.LABELS[k]} ({p})")
    try:
        data = statefiles.read_files(paths, require=False)
    except statefiles.StateFileError as e:
        fail(f"state files not in the v0.1.3 format: {e}")
        data = None
    if data is not None:
        shown = []
        if want_sync:
            shown += ["public.simplifi_token", "public.sync_state", "public.sync_posted",
                      "public.account_map", "public.category_map"]
        if want_amazon:
            shown += [f"amazon.{t}" for t in pgstate.AMAZON_DB_TABLES] + ["amazon.rules", "amazon.session"]
        ok("state files readable: " + ", ".join(f"{d} {len(data[d])}" for d in shown))
    if want_amazon:
        path = amazon_config.rules_path()
        if not path.is_file():
            warn(f"amazon rules file not present: {path} (import-state leaves amazon.rules empty)")
        else:
            try:
                with open(path, encoding="utf-8") as f:
                    rules = amazon_config.parse_rules(json.load(f), str(path))
            except (OSError, ValueError, amazon_config.RulesError) as e:
                fail(f"amazon rules file {path} is invalid: {type(e).__name__}")
            else:
                if rules["unknown_keys"]:
                    warn(f"amazon rules file has unknown keys: {', '.join(rules['unknown_keys'])}")
                ok(f"amazon rules file present: {path} ({_rules_summary(rules)})")
        jar = paths["amazon_cookies"]
        if jar.is_file():
            ok(f"amazon-orders cookie jar present: {jar}")
        else:
            warn(f"amazon-orders cookie jar not present: {jar}")


# --------------------------------------------------------------- Firefly ----

def check_firefly(url: str):
    try:
        token = sync_bridge.load_firefly_token()
    except Exception as e:
        fail(f"Firefly token could not be loaded: {type(e).__name__}")
        return
    if not token:
        fail("Firefly token is empty")
        return
    endpoint = f"{url.rstrip('/')}/api/v1/about"
    headers = {"Authorization": "Bear" + "er " + token, "Accept": "application/json"}
    try:
        r = requests.get(endpoint, headers=headers, timeout=20)
    except requests.RequestException as e:
        fail(f"Firefly GET {endpoint} failed: {type(e).__name__}")
        return
    if r.status_code != 200:
        fail(f"Firefly GET {endpoint} returned HTTP {r.status_code}")
        return
    try:
        version = r.json()["data"]["version"]
    except (ValueError, KeyError, TypeError):
        version = "unknown"
    ok(f"Firefly GET {endpoint} returned HTTP 200 (Firefly III v{version})")


def main():
    parser = argparse.ArgumentParser(
        prog="selfcheck",
        description="Check env, the Postgres state and Firefly connectivity for the finance sync "
                    "jobs (with --files: the v0.1.3 state files instead). Never calls Simplifi or "
                    "Amazon and never changes state.")
    parser.add_argument("--job", choices=("all", "sync", "amazon-enrich"), default="all",
                        help="which job's requirements to check (default: all)")
    parser.add_argument("--files", action="store_true",
                        help="check the v0.1.3 state files under STATE_DIR (import-state's input) "
                             "instead of Postgres and Firefly")
    args = parser.parse_args()
    want_sync = args.job in ("all", "sync")
    want_amazon = args.job in ("all", "amazon-enrich")

    print(f"selfcheck: job={args.job}{' files' if args.files else ''}")

    if args.files:
        check_files(want_sync, want_amazon)
    else:
        # Environment
        if want_sync:
            check_env(("SIMPLIFI_CLIENT_ID", "SIMPLIFI_CLIENT_SECRET"))
        if want_amazon:
            check_env(("AMAZON_USERNAME", "AMAZON_PASSWORD", "AMAZON_OTP_SECRET_KEY"))
        source = sync_bridge.firefly_token_source()
        if source:
            ok(f"Firefly token source: {source}")
        else:
            fail("env FIREFLY_TOKEN or FIREFLY_TOKEN_FILE is missing")
        if want_amazon and not (amazon_config.ANTHROPIC_API_KEY or amazon_config.OPENAI_API_KEY):
            warn("no LLM API key set; classify uses keyword rules only (same as the host setup)")

        # Firefly URL: both jobs resolve it the same way
        url = sync_bridge.FIREFLY_URL
        if want_amazon and amazon_config.FIREFLY_API_URL != url:
            fail(f"Firefly URL differs between jobs: sync={url} amazon={amazon_config.FIREFLY_API_URL}")
        else:
            ok(f"Firefly URL: {url}")

        check_postgres(want_sync, want_amazon)

        # Firefly connectivity
        if source:
            check_firefly(url)

    if failures:
        print(f"selfcheck: {failures} check(s) failed")
        sys.exit(1)
    print("selfcheck: all checks passed")


if __name__ == "__main__":
    main()
