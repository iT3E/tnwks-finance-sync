"""Configuration for the Amazon Order Enrichment Pipeline."""

import json
import logging
import os
import sys
from pathlib import Path
from typing import Optional

# pgstate (the Postgres state shared with the sync) sits one level up, in the
# app dir.
_APP_DIR = str(Path(__file__).resolve().parent.parent)
if _APP_DIR not in sys.path:
    sys.path.append(_APP_DIR)

# --- State ---
# All state lives in Postgres (DATABASE_URL): the order database (schema
# amazon), the rules (amazon.rules) and the amazon-orders cookie jar
# (amazon.session, written to a temp dir under /tmp for each scrape). Logs go
# to stdout only.
#
# The v0.1.3 state file paths, used only by import-state and export-state:
STATE_DIR = Path(os.getenv("STATE_DIR", "/state"))
DB_PATH = Path(os.getenv("AMAZON_DB_PATH", str(STATE_DIR / "amazon_orders.db")))
OUTPUT_DIR = Path(os.getenv("AMAZON_OUTPUT_DIR", str(STATE_DIR / "amazon-output")))
AMAZONORDERS_CONFIG_DIR = Path(os.getenv("AMAZONORDERS_CONFIG_DIR", str(STATE_DIR / "amazonorders")))

# --- Firefly III API ---
# FIREFLY_URL, or the older name FIREFLY_API_URL.
FIREFLY_API_URL = (os.getenv("FIREFLY_URL") or os.getenv("FIREFLY_API_URL")
                   or "https://firefly.internal.tnwks.us")


def get_firefly_token() -> str:
    """Firefly III API token from FIREFLY_TOKEN, else from the file named by
    FIREFLY_TOKEN_FILE (or FIREFLY_TOKEN_PATH). The file is either the JSON
    {"token": "..."} written by the old host setup or the bare token."""
    token = os.getenv("FIREFLY_TOKEN", "").strip()
    if token:
        return token
    path = os.getenv("FIREFLY_TOKEN_FILE", "").strip() or os.getenv("FIREFLY_TOKEN_PATH", "").strip()
    if not path:
        raise RuntimeError("Set FIREFLY_TOKEN or FIREFLY_TOKEN_FILE")
    with open(path) as f:
        raw = f.read().strip()
    try:
        data = json.loads(raw)
    except ValueError:
        return raw
    return data["token"] if isinstance(data, dict) else raw


# --- Amazon Credentials (env vars only, never hardcoded) ---
AMAZON_USERNAME_VAR = "AMAZON_USERNAME"
AMAZON_PASSWORD_VAR = "AMAZON_PASSWORD"
AMAZON_OTP_SECRET_VAR = "AMAZON_OTP_SECRET_KEY"

# --- Transaction Matching ---
MATCH_DATE_WINDOW_DAYS = 3
MATCH_AMOUNT_TOLERANCE = 0.0  # exact match by default

# --- Classification and matching rules (data, not code) ---
# The keyword rules, the LLM fallback category and the Amazon-transaction
# match rules are household data, so they live in Postgres (amazon.rules: the
# amazon_rules.json document, verbatim) and are loaded on first use. See
# README.md for the format; "amazon rules-load FILE" stores a new version.
# Without the row the job logs a warning and runs with the generic defaults
# below: no keyword rules (items stay unclassified unless an LLM key is set),
# no fallback category, and Firefly transactions count as Amazon only when
# the description or destination mentions "amazon" or "amzn". The rules file
# (AMAZON_RULES_FILE, else $STATE_DIR/amazon_rules.json) is read only by
# import-state, selfcheck --files and rules-load.
RULES_FILE_ENV = "AMAZON_RULES_FILE"
RULES_FILE_NAME = "amazon_rules.json"

DEFAULT_RULES = {
    # Ordered (pattern, category) pairs, matched as lowercase substrings of
    # the item title, top to bottom, first match wins.
    "category_keywords": [],
    # Category used when the LLM answers with a name that is not a Firefly
    # category, and offered to the LLM as the "none fit" answer. None: no
    # fallback, the item stays unclassified.
    "llm_fallback_category": None,
    # A Firefly withdrawal is a candidate for matching when any of these
    # lowercase substrings appears in a split's description or destination
    # name, or its category name (lowercased) is in category_names.
    "amazon_transaction_match": {
        "description_keywords": ["amazon", "amzn"],
        "destination_keywords": ["amazon", "amzn"],
        "category_names": [],
    },
}

_MATCH_KEYS = ("description_keywords", "destination_keywords", "category_names")


class RulesError(RuntimeError):
    """The rules file exists but cannot be used."""


def rules_path() -> Path:
    """Path of the v0.1.3 rules file: AMAZON_RULES_FILE, else
    $STATE_DIR/amazon_rules.json (import-state, export-state, selfcheck --files)."""
    override = os.getenv(RULES_FILE_ENV, "").strip()
    if override:
        return Path(override)
    return Path(os.getenv("STATE_DIR", "/state")) / RULES_FILE_NAME


def _str_list(value, where: str) -> list:
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise RulesError(f"{where} must be a list of non-empty strings")
    return [v.lower() for v in value]


def parse_rules(data, source: str = "rules") -> dict:
    """Validate a rules document and return the effective rules (defaults for
    missing keys, patterns lowercased). Raises RulesError when it is invalid."""
    if not isinstance(data, dict):
        raise RulesError(f"{source}: top level must be a JSON object")
    rules = {
        "category_keywords": list(DEFAULT_RULES["category_keywords"]),
        "llm_fallback_category": DEFAULT_RULES["llm_fallback_category"],
        "amazon_transaction_match": {k: list(v) for k, v in DEFAULT_RULES["amazon_transaction_match"].items()},
        "unknown_keys": sorted(k for k in data if k not in DEFAULT_RULES and k not in ("version", "comment")),
    }

    if "category_keywords" in data:
        kws = data["category_keywords"]
        if not isinstance(kws, list):
            raise RulesError(f"{source}: category_keywords must be a list of [pattern, category] pairs")
        parsed = []
        for i, pair in enumerate(kws):
            if (not isinstance(pair, (list, tuple)) or len(pair) != 2
                    or not all(isinstance(v, str) and v.strip() for v in pair)):
                raise RulesError(f"{source}: category_keywords[{i}] must be a [pattern, category] pair of non-empty strings")
            parsed.append((pair[0].lower(), pair[1]))
        rules["category_keywords"] = parsed

    if "llm_fallback_category" in data:
        fb = data["llm_fallback_category"]
        if fb is not None and not (isinstance(fb, str) and fb.strip()):
            raise RulesError(f"{source}: llm_fallback_category must be a non-empty string or null")
        rules["llm_fallback_category"] = fb

    if "amazon_transaction_match" in data:
        m = data["amazon_transaction_match"]
        if not isinstance(m, dict):
            raise RulesError(f"{source}: amazon_transaction_match must be an object")
        for key in m:
            if key not in _MATCH_KEYS:
                rules["unknown_keys"].append(f"amazon_transaction_match.{key}")
        for key in _MATCH_KEYS:
            if key in m:
                rules["amazon_transaction_match"][key] = _str_list(m[key], f"{source}: amazon_transaction_match.{key}")
    return rules


def load_rules(path: Optional[Path] = None) -> dict:
    """Read and validate the rules: from the file at path when given, else
    from Postgres (amazon.rules). Missing rules give the defaults and a
    warning; unreadable or invalid rules raise RulesError. Logs counts only,
    never the rules themselves."""
    if path is None:
        return _load_rules_db()
    path = Path(path)
    log = logging.getLogger("config")
    if not path.is_file():
        log.warning("Amazon rules file %s not found: using the empty defaults "
                    "(no keyword rules, no fallback category). Set %s or put the file in STATE_DIR.",
                    path, RULES_FILE_ENV)
        rules = parse_rules({}, str(path))
        rules["source"] = None
        return rules
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        raise RulesError(f"Amazon rules file {path} could not be read: {type(e).__name__}: {e}") from None
    rules = parse_rules(data, str(path))
    rules["source"] = str(path)
    _log_loaded(rules, f"Amazon rules file {path}", str(path))
    return rules


RULES_DB_SOURCE = "postgres:amazon.rules"


def parse_rules_text(text: str, source: str) -> dict:
    """parse_rules for a JSON document given as text (RulesError if it is not JSON)."""
    try:
        data = json.loads(text)
    except ValueError as e:
        raise RulesError(f"{source} could not be read: {type(e).__name__}: {e}") from None
    return parse_rules(data, source)


def _load_rules_db() -> dict:
    import pgstate
    log = logging.getLogger("config")
    text = pgstate.load_rules_text()
    if text is None:
        log.warning("Amazon rules not found in Postgres (amazon.rules): using the empty defaults "
                    "(no keyword rules, no fallback category). Load them with "
                    "'amazon rules-load FILE' or import-state.")
        rules = parse_rules({}, RULES_DB_SOURCE)
        rules["source"] = None
        return rules
    rules = parse_rules_text(text, RULES_DB_SOURCE)
    rules["source"] = RULES_DB_SOURCE
    _log_loaded(rules, "Amazon rules in Postgres", "Postgres (amazon.rules)")
    return rules


def _log_loaded(rules: dict, what: str, where: str):
    log = logging.getLogger("config")
    if rules["unknown_keys"]:
        log.warning("%s: ignoring unknown keys %s", what, ", ".join(rules["unknown_keys"]))
    m = rules["amazon_transaction_match"]
    log.info("Loaded Amazon rules from %s: %d keyword rules, %d categories, fallback category %s, "
             "match keywords %d description / %d destination / %d category names",
             where, len(rules["category_keywords"]),
             len({c for _, c in rules["category_keywords"]}),
             "set" if rules["llm_fallback_category"] else "unset",
             len(m["description_keywords"]), len(m["destination_keywords"]), len(m["category_names"]))


_RULES: Optional[dict] = None


def get_rules() -> dict:
    """The rules for this process, loaded on first use."""
    global _RULES
    if _RULES is None:
        _RULES = load_rules()
    return _RULES


def reset_rules():
    """Forget the loaded rules (tests)."""
    global _RULES
    _RULES = None


# --- LLM Settings (for Tier 2 classification fallback) ---
LLM_PROVIDER = os.getenv("LLM_PROVIDER", "anthropic")  # "anthropic" or "openai"
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
ANTHROPIC_MODEL = os.getenv("ANTHROPIC_MODEL", "claude-sonnet-4-20250514")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
LLM_MAX_RETRIES = 2

# --- Logging ---
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")
LOG_FORMAT = "%(asctime)s %(levelname)s [%(name)s] %(message)s"
