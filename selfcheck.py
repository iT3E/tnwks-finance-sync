#!/usr/bin/env python3
"""Preflight check for the finance sync jobs.

Checks, without changing any state:
  - the required environment variables are set (names only, values are never printed)
  - STATE_DIR exists and is writable (a probe file is created and removed)
  - the expected state files exist and are writable (missing ones are reported, never created)
  - the Amazon rules file, if present, is valid (counts only; missing is a warning)
  - Firefly III answers GET /api/v1/about with the configured token

It never calls Simplifi (a token refresh would rotate the refresh token) or Amazon.
Exit code 0 when every check passes, 1 otherwise.
"""
import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

import requests

APP_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(APP_DIR / "amazon"))

import sync_bridge  # noqa: E402  (paths, Firefly URL and token resolution used by the sync)
import config as amazon_config  # noqa: E402  (same for the amazon job)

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


def check_state_dir(state_dir: Path):
    if not state_dir.is_dir():
        fail(f"STATE_DIR {state_dir} does not exist or is not a directory")
        return
    try:
        with tempfile.NamedTemporaryFile(dir=state_dir, prefix=".selfcheck-", delete=True):
            pass
        ok(f"STATE_DIR {state_dir} is writable")
    except OSError as e:
        fail(f"STATE_DIR {state_dir} is not writable: {e.strerror}")


def check_state_file(label: str, path: Path, rewritten: bool):
    if not path.is_file():
        fail(f"state file missing: {label} ({path})")
        return
    if rewritten and not os.access(path, os.W_OK):
        fail(f"state file not writable (the job rewrites it): {label} ({path})")
        return
    ok(f"state file present: {label} ({path}, {path.stat().st_size} bytes)")


def check_rules():
    path = amazon_config.rules_path()
    if not path.is_file():
        warn(f"amazon rules file not present: {path} (classify runs with the empty defaults: "
             f"no keyword rules, no fallback category)")
        return
    try:
        with open(path, encoding="utf-8") as f:
            rules = amazon_config.parse_rules(json.load(f), str(path))
    except (OSError, ValueError, amazon_config.RulesError) as e:
        fail(f"amazon rules file {path} is invalid: {type(e).__name__}")
        return
    if rules["unknown_keys"]:
        warn(f"amazon rules file has unknown keys: {', '.join(rules['unknown_keys'])}")
    ok(f"amazon rules file present: {path} ({len(rules['category_keywords'])} keyword rules, "
       f"fallback category {'set' if rules['llm_fallback_category'] else 'unset'})")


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
        description="Check env, STATE_DIR and Firefly connectivity for the finance sync jobs. "
                    "Never calls Simplifi or Amazon and never creates state files.")
    parser.add_argument("--job", choices=("all", "sync", "amazon-enrich"), default="all",
                        help="which job's requirements to check (default: all)")
    args = parser.parse_args()
    want_sync = args.job in ("all", "sync")
    want_amazon = args.job in ("all", "amazon-enrich")

    print(f"selfcheck: job={args.job}")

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

    # State
    check_state_dir(sync_bridge.STATE_DIR)
    if want_sync:
        check_state_file("Simplifi token", sync_bridge.SIMPLIFI_TOKEN_FILE, rewritten=True)
        check_state_file("sync state", sync_bridge.STATE_FILE, rewritten=True)
        check_state_file("account map", sync_bridge.ACCOUNT_MAP_FILE, rewritten=True)
        check_state_file("category map", sync_bridge.CATEGORY_MAP_FILE, rewritten=True)
    if want_amazon:
        check_state_file("amazon orders db", amazon_config.DB_PATH, rewritten=True)
        for label, d in (("amazon output dir", amazon_config.OUTPUT_DIR),
                         ("amazon-orders config dir", amazon_config.AMAZONORDERS_CONFIG_DIR)):
            if d.is_dir():
                ok(f"{label} present: {d}")
            else:
                warn(f"{label} not present yet (created on first run): {d}")
        check_rules()

    # Firefly connectivity
    if source:
        check_firefly(url)

    if failures:
        print(f"selfcheck: {failures} check(s) failed")
        sys.exit(1)
    print("selfcheck: all checks passed")


if __name__ == "__main__":
    main()
