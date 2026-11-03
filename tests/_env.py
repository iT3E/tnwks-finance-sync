"""Shared test setup: one throwaway STATE_DIR, no real credentials, and the
app code on sys.path. Import this before any app module.

The app code is found next to this directory (a repo checkout) or at /app
(the image, with tests mounted at /tests). FINANCE_SYNC_APP overrides both.
"""
import logging
import os
import sys
import tempfile
from pathlib import Path

# Keep the app's stdout logging out of the test output (the tests capture
# records themselves). FINANCE_SYNC_TEST_LOGS=1 shows it.
if not os.environ.get("FINANCE_SYNC_TEST_LOGS") and not logging.getLogger().handlers:
    logging.basicConfig(level=logging.WARNING, handlers=[logging.NullHandler()])


def _app_dir() -> Path:
    override = os.environ.get("FINANCE_SYNC_APP", "").strip()
    if override:
        return Path(override)
    repo = Path(__file__).resolve().parent.parent
    if (repo / "amazon" / "config.py").is_file():
        return repo
    return Path("/app")


APP_DIR = _app_dir()
AMAZON_DIR = APP_DIR / "amazon"

if "FINANCE_SYNC_TEST_STATE" not in os.environ:
    STATE_DIR = tempfile.mkdtemp(prefix="finance-sync-test-")
    os.environ["FINANCE_SYNC_TEST_STATE"] = STATE_DIR
    # Everything under the throwaway dir; nothing real is ever read.
    for var in ("AMAZON_DB_PATH", "AMAZON_OUTPUT_DIR", "AMAZONORDERS_CONFIG_DIR",
                "SYNC_STATE_FILE", "ACCOUNT_MAP_FILE", "CATEGORY_MAP_FILE",
                "SIMPLIFI_TOKEN_FILE", "FIREFLY_TOKEN_FILE", "FIREFLY_TOKEN_PATH",
                "ANTHROPIC_API_KEY", "OPENAI_API_KEY",
                "ALERTMANAGER_URL", "POD_NAMESPACE", "DRIFT_ALERT_DETAIL", "DATABASE_URL"):
        os.environ.pop(var, None)
    os.environ["STATE_DIR"] = STATE_DIR
    os.environ["FIREFLY_URL"] = "http://firefly.invalid"
    os.environ.pop("FIREFLY_API_URL", None)
STATE_DIR = os.environ["FINANCE_SYNC_TEST_STATE"]

for p in (str(AMAZON_DIR), str(APP_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)
