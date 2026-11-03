#!/usr/bin/env python3
"""
Simplifi → Firefly III Sync Bridge
Deterministic, idempotent sync with strict schema validation.
"""
import json
import sys
import os
import logging
import hashlib
import time
from datetime import datetime, timezone, timedelta
from typing import Optional

import psycopg
import requests

import pgstate

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s',
                    stream=sys.stdout)
logger = logging.getLogger(__name__)

# State: all of it lives in Postgres (DATABASE_URL, see pgstate.py): the
# Simplifi token (written in its own transaction right after every refresh,
# the refresh token rotates), the sync state, the account map and the
# category map. The v0.1.3 state files under STATE_DIR are read and written
# only by import-state and export-state (statefiles.py).

# Firefly III: FIREFLY_URL (FIREFLY_API_URL is accepted too, for the amazon job's old name)
FIREFLY_URL = (os.environ.get("FIREFLY_URL") or os.environ.get("FIREFLY_API_URL")
               or "https://firefly.internal.tnwks.us")

# Simplifi API. Client credentials come from the environment, never the code.
SIMPLIFI_BASE = "https://services.quicken.com"
SIMPLIFI_CLIENT_ID = os.environ.get("SIMPLIFI_CLIENT_ID", "")
SIMPLIFI_CLIENT_SECRET = os.environ.get("SIMPLIFI_CLIENT_SECRET", "")
SIMPLIFI_REDIRECT_URI = "https://app.simplifimoney.com/login"

# Reconciliation drift at or above this (absolute dollars) is logged as
# "ALERT drift" and, with ALERTMANAGER_URL set, pushed to Alertmanager.
DRIFT_ALERT_THRESHOLD = 100.0
# Alertmanager push: one POST, no retries, this timeout (seconds).
ALERTMANAGER_TIMEOUT = 10
# How long a pushed drift alert stays active (Alertmanager resolves it at endsAt).
DRIFT_ALERT_DURATION = timedelta(hours=6)
# A broken bank connection is pushed again on every daily run while it stays
# broken; 26h keeps it firing between runs and lets it resolve the day after
# the connection recovers.
BROKEN_CONNECTION_ALERT_DURATION = timedelta(hours=26)
# A refresh wait timeout happens on one run only.
REFRESH_TIMEOUT_ALERT_DURATION = timedelta(hours=6)


def firefly_token_source() -> Optional[str]:
    """Name of the env var that supplies the Firefly token, or None if none is set."""
    for var in ("FIREFLY_TOKEN", "FIREFLY_TOKEN_FILE", "FIREFLY_TOKEN_PATH"):
        if os.environ.get(var, "").strip():
            return var
    return None


def load_firefly_token() -> str:
    """Firefly III token from FIREFLY_TOKEN, else from the file named by
    FIREFLY_TOKEN_FILE (or FIREFLY_TOKEN_PATH). The file is either the JSON
    {"token": "..."} written by the old host setup or the bare token."""
    token = os.environ.get("FIREFLY_TOKEN", "").strip()
    if token:
        return token
    path = (os.environ.get("FIREFLY_TOKEN_FILE", "").strip()
            or os.environ.get("FIREFLY_TOKEN_PATH", "").strip())
    if not path:
        raise RuntimeError("Set FIREFLY_TOKEN or FIREFLY_TOKEN_FILE")
    with open(path) as f:
        raw = f.read().strip()
    try:
        data = json.loads(raw)
    except ValueError:
        return raw
    return data["token"] if isinstance(data, dict) else raw


def missing_sync_env(need_firefly: bool = True) -> list:
    """Required env for the sync that is unset (names only, never values)."""
    missing = [v for v in ("SIMPLIFI_CLIENT_ID", "SIMPLIFI_CLIENT_SECRET", pgstate.DATABASE_URL_VAR)
               if not os.environ.get(v, "").strip()]
    if need_firefly and firefly_token_source() is None:
        missing.append("FIREFLY_TOKEN or FIREFLY_TOKEN_FILE")
    return missing


class SimplifiClient:
    """Simplifi API client with auto token refresh. The token lives in
    Postgres (public.simplifi_token)."""

    def __init__(self):
        self.session = requests.Session()
        self._load_tokens()

    def _load_tokens(self):
        tokens = pgstate.load_simplifi_token()
        if tokens is None:
            raise RuntimeError("Simplifi token not found in Postgres (public.simplifi_token); "
                               "seed it with import-state")
        self.access_token = tokens["access"]
        self.refresh_token = tokens["refresh"]
        self.session.headers["Authorization"] = f"Bearer {self.access_token}"

    def _save_tokens(self):
        # Its own committed transaction, before anything else can fail: the
        # old refresh token is already dead.
        pgstate.save_simplifi_token(self.access_token, self.refresh_token)

    def refresh(self):
        """Refresh access token using refresh token."""
        r = requests.post(f"{SIMPLIFI_BASE}/oauth/token", json={
            "clientId": SIMPLIFI_CLIENT_ID,
            "clientSecret": SIMPLIFI_CLIENT_SECRET,
            "grantType": "refresh_token",
            "refreshToken": self.refresh_token,
            "redirectUri": SIMPLIFI_REDIRECT_URI,
        })
        r.raise_for_status()
        data = r.json()
        self.access_token = data["accessToken"]
        self.refresh_token = data.get("refreshToken", self.refresh_token)
        self.session.headers["Authorization"] = f"Bearer {self.access_token}"
        self._save_tokens()
        logger.info("Token refreshed successfully")

    def _get_paginated(self, path: str, headers: dict = None, params: dict = None):
        """Fetch all pages from a paginated endpoint."""
        all_resources = []
        next_link = path
        while next_link:
            r = self.session.get(f"{SIMPLIFI_BASE}{next_link}",
                                headers=headers or {}, params=params if next_link == path else None)
            if r.status_code == 401:
                logger.info("Token expired, refreshing...")
                self.refresh()
                r = self.session.get(f"{SIMPLIFI_BASE}{next_link}",
                                    headers=headers or {}, params=params if next_link == path else None)
            r.raise_for_status()
            data = r.json()
            all_resources.extend(data["resources"])
            next_link = data.get("metaData", {}).get("nextLink")
        return all_resources

    def get_dataset_id(self) -> str:
        datasets = self._get_paginated("/datasets", params={"limit": 10})
        return datasets[0]["id"]

    def get_accounts(self, dataset_id: str) -> list:
        return self._get_paginated("/accounts",
                                   headers={"Qcs-Dataset-Id": dataset_id},
                                   params={"limit": 1000})

    def get_transactions(self, dataset_id: str) -> list:
        return self._get_paginated("/transactions",
                                   headers={"Qcs-Dataset-Id": dataset_id},
                                   params={"limit": 1000})

    def get_categories(self, dataset_id: str) -> list:
        return self._get_paginated("/categories",
                                   headers={"Qcs-Dataset-Id": dataset_id},
                                   params={"limit": 1000})

    def get_institution_logins(self, dataset_id: str) -> list:
        """Get all institution login connections."""
        return self._get_paginated("/institution-logins",
                                   headers={"Qcs-Dataset-Id": dataset_id},
                                   params={"limit": 100})

    def trigger_refresh(self, dataset_id: str, login_id: str) -> str:
        """Trigger a refresh for a specific institution login. Returns status string."""
        r = self.session.post(f"{SIMPLIFI_BASE}/institution-logins/{login_id}/refresh",
                              headers={"Qcs-Dataset-Id": dataset_id})
        if r.status_code == 401:
            self.refresh()
            r = self.session.post(f"{SIMPLIFI_BASE}/institution-logins/{login_id}/refresh",
                                  headers={"Qcs-Dataset-Id": dataset_id})
        r.raise_for_status()
        return r.json().get("status", "UNKNOWN")

    @staticmethod
    def broken_agg_status(account: dict) -> Optional[str]:
        """Return the aggregator status if EVERY aggregator on this account reports a
        non-OK status (e.g. ACCOUNT_NOT_FOUND). Such an account will never refresh, so
        it must not gate the refresh wait (otherwise every run waits out the full
        refresh timeout)."""
        aggs = (account.get("cpData") or {}).get("aggregators") or []
        statuses = [a.get("aggStatus") for a in aggs if a.get("aggStatus")]
        if statuses and all(s != "OK" for s in statuses):
            return ",".join(sorted(set(statuses)))
        return None

    def get_broken_accounts(self, dataset_id: str) -> list:
        """Bank/credit accounts whose aggregator connection is broken, as dicts
        {"id", "name", "status", "last_ok"} (Simplifi account id and name, the
        aggregator status, lastSuccessfulRefreshAt)."""
        out = []
        for a in self.get_accounts(dataset_id):
            if a.get("type") not in ("BANK", "CREDIT") or a.get("isNotSynced"):
                continue
            st = self.broken_agg_status(a)
            if st:
                out.append({"id": a.get("id"), "name": a.get("name"), "status": st,
                            "last_ok": a.get("lastSuccessfulRefreshAt")})
        return out

    def get_oldest_refresh_time(self, dataset_id: str,
                                exclude_login_ids: Optional[set] = None) -> Optional[datetime]:
        """Get the oldest lastSuccessfulRefreshAt across all connected bank/credit accounts.
        Ignores INVESTMENT/LOAN accounts which may have stale or broken refresh dates,
        and accounts whose aggregator connection is broken (see broken_agg_status)."""
        accounts = self.get_accounts(dataset_id)
        oldest = None
        for a in accounts:
            if a.get("type") not in ("BANK", "CREDIT"):
                continue
            if a.get("isNotSynced"):
                continue
            if self.broken_agg_status(a):
                continue
            # Institutions Simplifi answered ACCEPTED_NO_ACTION ("already fresh") are
            # not re-polled, so their timestamp stays < started_at forever and would
            # hold the wait until it times out.
            if exclude_login_ids and str(a.get("institutionLoginId")) in exclude_login_ids:
                continue
            ts = a.get("lastSuccessfulRefreshAt")
            if ts:
                try:
                    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                    if oldest is None or dt < oldest:
                        oldest = dt
                except (ValueError, TypeError):
                    pass
        return oldest

    def get_bank_institution_login_ids(self, dataset_id: str) -> set:
        """Get institution login IDs that have at least one BANK or CREDIT account."""
        accounts = self.get_accounts(dataset_id)
        login_ids = set()
        for a in accounts:
            if a.get("type") in ("BANK", "CREDIT") and a.get("institutionLoginId"):
                login_ids.add(str(a["institutionLoginId"]))
        return login_ids


# Login IDs that Simplifi reported as already fresh on this run (excluded from wait gate).
FRESH_LOGIN_IDS: set = set()
# Counts from the last trigger_all_refreshes (for the refresh timeout alert).
REFRESH_COUNTS: dict = {"triggered": None, "already_fresh": None}


def trigger_all_refreshes(simplifi: SimplifiClient, dataset_id: str):
    """Trigger refresh for institution logins that have bank/credit accounts.
    Skips investment-only institutions which may have stale/broken connections."""
    logins = simplifi.get_institution_logins(dataset_id)
    bank_login_ids = simplifi.get_bank_institution_login_ids(dataset_id)

    connected = [l for l in logins if l.get("isConnected")]
    # Only refresh institutions that have bank/credit accounts
    bank_connected = [l for l in connected if str(l["id"]) in bank_login_ids]
    invest_only = len(connected) - len(bank_connected)

    logger.info(f"Triggering refresh for {len(bank_connected)} bank/credit institutions (skipping {invest_only} investment-only)...")

    triggered = 0
    already_fresh = 0
    for login in bank_connected:
        lid = login["id"]
        name = login.get("name", "Unknown")
        try:
            status = simplifi.trigger_refresh(dataset_id, lid)
            if status == "ACCEPTED_NO_ACTION":
                already_fresh += 1
                FRESH_LOGIN_IDS.add(str(lid))
            else:
                triggered += 1
                logger.info(f"  {name}: {status}")
        except Exception as e:
            logger.warning(f"  {name}: refresh failed: {e}")

    logger.info(f"Refresh: {triggered} triggered, {already_fresh} already fresh")
    REFRESH_COUNTS.update(triggered=triggered, already_fresh=already_fresh)
    return triggered


def wait_for_refresh(simplifi: SimplifiClient, dataset_id: str,
                     started_at: datetime, timeout_secs: int = 300, poll_secs: int = 15):
    """Wait until all bank/credit accounts have refreshed after started_at.

    Broken connections are logged and, with ALERTMANAGER_URL set, pushed as one
    FinanceBankConnectionBroken alert each. A timeout is logged and pushed as
    FinanceRefreshTimeout. Both pushes are best effort."""
    deadline = time.time() + timeout_secs
    logger.info(f"Waiting for refreshes to complete (timeout {timeout_secs}s)...")

    # Broken connections never refresh; surface them loudly instead of letting
    # them masquerade as a slow refresh.
    broken = []
    try:
        broken = simplifi.get_broken_accounts(dataset_id)
        for b in broken:
            logger.warning(f"BROKEN CONNECTION (excluded from wait): {b['name']} "
                           f"aggStatus={b['status']} last successful refresh {b['last_ok']}")
    except Exception as e:
        broken = []
        logger.warning(f"Could not check for broken connections: {e}")
    # Best effort: never changes the exit code.
    push_broken_connection_alerts(broken)

    while time.time() < deadline:
        oldest = simplifi.get_oldest_refresh_time(dataset_id, exclude_login_ids=FRESH_LOGIN_IDS)
        if oldest and oldest > started_at:
            logger.info(f"All refreshes complete. Oldest refresh: {oldest.isoformat()}")
            return True
        time.sleep(poll_secs)
        remaining = int(deadline - time.time())
        logger.info(f"  Still waiting... oldest refresh: {oldest.isoformat() if oldest else 'unknown'} (timeout in {remaining}s)")

    logger.warning(f"Refresh wait timed out after {timeout_secs}s")
    # Best effort: never changes the exit code.
    push_refresh_timeout_alert(timeout_secs, REFRESH_COUNTS.get("triggered"),
                               REFRESH_COUNTS.get("already_fresh"))
    return False


class FireflyClient:
    """Firefly III API client."""

    def __init__(self, base_url: str, token: str):
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        })

    def get(self, path: str, params: dict = None) -> dict:
        r = self.session.get(f"{self.base_url}/api/v1{path}", params=params)
        r.raise_for_status()
        return r.json()

    def post(self, path: str, data: dict) -> dict:
        r = self.session.post(f"{self.base_url}/api/v1{path}", json=data)
        if r.status_code >= 400:
            logger.error(f"POST {path} failed: {r.status_code} {r.text[:500]}")
        r.raise_for_status()
        return r.json()

    def put(self, path: str, data: dict) -> dict:
        r = self.session.put(f"{self.base_url}/api/v1{path}", json=data)
        r.raise_for_status()
        return r.json()

    def search_transactions(self, external_id: str) -> list:
        """Search for transactions by external_id."""
        r = self.session.get(f"{self.base_url}/api/v1/search/transactions",
                            params={"query": f'external_id:"{external_id}"', "limit": 5})
        r.raise_for_status()
        return r.json().get("data", [])

    def create_account(self, name: str, account_type: str, account_role: str = "defaultAsset",
                       currency: str = "USD",
                       opening_balance: float = 0, opening_balance_date: str = None,
                       credit_card_type: str = None, monthly_payment_date: str = None) -> dict:
        data = {
            "name": name,
            "type": account_type,
            "currency_code": currency,
            "account_role": account_role,
        }
        if account_role == "ccAsset":
            # Firefly needs a payment date for credit cards; only the day of the
            # month matters. Default: the 1st.
            data["credit_card_type"] = credit_card_type or "monthlyFull"
            data["monthly_payment_date"] = (monthly_payment_date
                                            or datetime.now().strftime("%Y-%m-01"))
        if opening_balance and opening_balance_date:
            data["opening_balance"] = str(opening_balance)
            data["opening_balance_date"] = opening_balance_date
        return self.post("/accounts", data)

    def create_transaction(self, txn: dict) -> dict:
        return self.post("/transactions", txn)


# Schema validation for Simplifi transactions
REQUIRED_TXN_FIELDS = {"id", "accountId", "amount", "type"}
EXPECTED_TXN_FIELDS = {"id", "clientId", "userModifiedAt", "createdAt", "modifiedAt",
                        "dbVersion", "source", "accountId", "postedOn", "payee", "coa",
                        "amount", "state", "matchState", "type"}


def validate_transaction(txn: dict) -> bool:
    """Validate a Simplifi transaction has required fields."""
    missing = REQUIRED_TXN_FIELDS - set(txn.keys())
    if missing:
        logger.error(f"Transaction {txn.get('id', '?')} missing required fields: {missing}")
        return False
    return True


def simplifi_type_to_firefly(account_type: str, subtype: str = None) -> str:
    """Map Simplifi account type to Firefly III account type."""
    mapping = {
        "BANK": "asset",
        "CREDIT": "asset",  # Firefly treats CC as asset with negative balance
        "INVESTMENT": "asset",
        "LOAN": "asset",  # Liability tracked as asset with negative balance
        "REAL_ESTATE": "asset",
        "GOAL": "asset",
    }
    return mapping.get(account_type, "asset")


def simplifi_account_role(account_type: str, subtype: str = None) -> str:
    """Map to Firefly III account role."""
    if account_type == "CREDIT":
        return "ccAsset"
    if subtype in ("CHECKING",):
        return "defaultAsset"
    if subtype in ("SAVINGS",):
        return "savingAsset"
    return "defaultAsset"


def load_state() -> dict:
    """The v0.1.3 sync_state.json document, from Postgres. Only synced_ids is
    read by the sync."""
    row = pgstate.load_sync_state()
    if row is None:
        # v0.1.3's default for a missing file, with any ids already recorded.
        return {"last_sync": None, "synced_ids": pgstate.load_synced_ids(),
                "account_map": {}, "category_map": {}}
    return {"last_sync": row["last_sync"].isoformat() if row["last_sync"] else None,
            "synced_ids": pgstate.load_synced_ids(), **row["extra"]}


def save_state(state: dict):
    """The v0.1.3 save_state: the whole document, in one transaction.
    last_sync is an ISO timestamp (stored as timestamptz), synced_ids goes to
    public.sync_posted, every other key (in order) to sync_state.extra."""
    last_sync = state.get("last_sync")
    if isinstance(last_sync, str):
        last_sync = datetime.fromisoformat(last_sync)
    extra = {k: v for k, v in state.items() if k not in ("last_sync", "synced_ids")}
    pgstate.save_sync_state(last_sync, extra, state.get("synced_ids", []))


def record_posted(sid: str):
    """One transaction the sync now considers posted, committed at once (in
    v0.1.3 it reached the state file at the next save)."""
    pgstate.record_posted(sid)


# Failure limits for one run (see sync_transactions).
MAX_TXN_ERRORS = 50
MAX_VALIDATION_FAILURES = 10

# Account types where transactions should NOT be synced (balance-only tracking)
# Investment transactions (share buys/sells/rebalances) don't map to income/expense.
# Loan accounts only need balance tracking.
BALANCE_ONLY_TYPES = {"INVESTMENT", "LOAN"}


def sync_accounts(simplifi: SimplifiClient, firefly: FireflyClient, dataset_id: str) -> tuple:
    """Sync accounts from Simplifi to Firefly. Returns (simplifi_id → firefly_id map,
    balance_only_account_ids set, number of accounts that could not be created)."""
    logger.info("Syncing accounts...")

    # Load existing map
    account_map = pgstate.load_account_map()

    s_accounts = simplifi.get_accounts(dataset_id)
    logger.info(f"Simplifi accounts: {len(s_accounts)}")

    # Get existing Firefly accounts
    f_accounts = firefly.get("/accounts", params={"limit": 100, "type": "asset"})
    f_by_name = {a["attributes"]["name"]: a["id"] for a in f_accounts.get("data", [])}

    created = 0
    skipped = 0
    failed = 0

    for sa in s_accounts:
        sid = str(sa["id"])

        # Skip disconnected / inactive
        if not sa.get("isConnected", True) and sa.get("onlineBalance") is None:
            skipped += 1
            continue

        if sid in account_map:
            continue  # Already mapped

        name = sa.get("name", "Unknown")
        atype = sa.get("type", "BANK")
        subtype = sa.get("subType", "")
        # NOTE: We intentionally use opening_balance=0 here. The account's true
        # balance is built from synced transaction history. Using today's
        # onlineBalance as the opening balance double-counts history because
        # transactions from years ago then get added on top of it, drifting
        # the balance permanently. Any residual gap between Firefly and
        # Simplifi is caught + corrected by reconcile_balances() below.
        balance = 0
        _online_ref = sa.get("onlineBalance") or sa.get("currentBalanceAsOf") or 0  # noqa: F841  (kept for logging)

        # Check if already exists in Firefly by name
        if name in f_by_name:
            account_map[sid] = f_by_name[name]
            logger.info(f"  Mapped existing: {name} → {f_by_name[name]}")
            continue

        # Create in Firefly
        try:
            ff_type = simplifi_type_to_firefly(atype, subtype)
            role = simplifi_account_role(atype, subtype)

            result = firefly.create_account(
                name=name,
                account_type=ff_type,
                account_role=role,
                opening_balance=balance,
                opening_balance_date=datetime.now().strftime("%Y-%m-%d"),
            )
            ff_id = result["data"]["id"]
            account_map[sid] = ff_id
            created += 1
            logger.info(f"  Created: {name} (${balance:,.2f}) → {ff_id}")
        except Exception as e:
            failed += 1
            logger.error(f"  Failed to create account {name}: {e}")

    # Save map
    pgstate.save_account_map(account_map)

    # Build set of Simplifi account IDs that are balance-only (no transaction sync)
    balance_only_ids = set()
    for sa in s_accounts:
        if sa.get("type", "") in BALANCE_ONLY_TYPES:
            balance_only_ids.add(str(sa["id"]))

    logger.info(f"Accounts: {created} created, {skipped} skipped, {failed} failed, {len(account_map)} total mapped, {len(balance_only_ids)} balance-only")
    return account_map, balance_only_ids, failed


def sync_categories(simplifi: SimplifiClient, firefly: FireflyClient, dataset_id: str) -> dict:
    """Build category name map (Simplifi category ID → name)."""
    logger.info("Syncing categories...")

    s_cats = simplifi.get_categories(dataset_id)
    cat_map = {str(c["id"]): c["name"] for c in s_cats}

    pgstate.save_category_map(cat_map)

    logger.info(f"Categories: {len(cat_map)} mapped")
    return cat_map


def sync_transactions(simplifi: SimplifiClient, firefly: FireflyClient,
                       dataset_id: str, account_map: dict, category_map: dict,
                       balance_only_ids: set = None,
                       skip_pending: bool = True) -> dict:
    """Sync transactions from Simplifi to Firefly III.

    Single failed transactions are logged and counted; the sync carries on and
    retries them next run. More than MAX_TXN_ERRORS failures halts the sync
    (returned as halted=True; the caller exits non-zero). More than
    MAX_VALIDATION_FAILURES schema failures exits 1 straight away."""
    logger.info("Syncing transactions...")
    if balance_only_ids is None:
        balance_only_ids = set()

    state = load_state()
    synced_ids = set(state.get("synced_ids", []))

    s_txns = simplifi.get_transactions(dataset_id)
    logger.info(f"Simplifi transactions: {len(s_txns)}")

    created = 0
    skipped = 0
    errors = 0
    validation_failures = 0
    halted = False

    for txn in s_txns:
        # Validate schema
        if not validate_transaction(txn):
            validation_failures += 1
            if validation_failures > MAX_VALIDATION_FAILURES:
                logger.critical("Too many validation failures! HALTING sync.")
                save_state({"last_sync": datetime.now(timezone.utc).isoformat(),
                           "synced_ids": list(synced_ids), "errors": errors,
                           "halted": True, "reason": "schema_validation"})
                sys.exit(1)
            continue

        sid = str(txn["id"])

        # Skip pending if configured
        if skip_pending and txn.get("state") == "PENDING":
            skipped += 1
            continue

        # Skip future scheduled transactions
        posted = txn.get("postedOn", "")
        if posted and posted > datetime.now().strftime("%Y-%m-%d"):
            skipped += 1
            continue

        # Skip if already synced
        if sid in synced_ids:
            skipped += 1
            continue

        # Skip $0 transactions (e.g. portfolio rebalance events)
        amount = txn.get("amount", 0)
        if amount == 0:
            skipped += 1
            continue

        # Map account
        acct_id = str(txn.get("accountId", ""))

        # Skip investment/loan accounts: balance-only tracking
        if acct_id in balance_only_ids:
            skipped += 1
            continue

        ff_acct_id = account_map.get(acct_id)
        if not ff_acct_id:
            skipped += 1
            continue

        # Map category
        cat_name = None
        coa = txn.get("coa", {})
        if isinstance(coa, dict) and coa.get("type") == "CATEGORY":
            cat_name = category_map.get(str(coa.get("id", "")))

        # Build Firefly transaction
        payee = txn.get("payee", "Unknown")
        date = txn.get("postedOn", datetime.now().strftime("%Y-%m-%d"))

        # Determine transaction type
        if amount >= 0:
            # Income / deposit
            ff_txn = {
                "transactions": [{
                    "type": "deposit",
                    "date": date,
                    "amount": str(abs(amount)),
                    "description": payee,
                    "destination_id": str(ff_acct_id),
                    "source_name": payee,
                    "category_name": cat_name,
                    "external_id": sid,
                }]
            }
        else:
            # Expense / withdrawal
            ff_txn = {
                "transactions": [{
                    "type": "withdrawal",
                    "date": date,
                    "amount": str(abs(amount)),
                    "description": payee,
                    "source_id": str(ff_acct_id),
                    "destination_name": payee,
                    "category_name": cat_name,
                    "external_id": sid,
                }]
            }

        try:
            # Belt-and-suspenders idempotency: check Firefly by external_id
            # before creating. This protects against sync_state.json getting
            # corrupted or reset.
            existing = firefly.search_transactions(sid)
            if existing:
                record_posted(sid)
                synced_ids.add(sid)
                skipped += 1
                continue

            firefly.create_transaction(ff_txn)
            record_posted(sid)
            synced_ids.add(sid)
            created += 1
            if created % 100 == 0:
                logger.info(f"  Progress: {created} created, {skipped} skipped...")
                # Periodic state save
                save_state({"last_sync": datetime.now(timezone.utc).isoformat(),
                           "synced_ids": list(synced_ids)})
        except psycopg.Error:
            # A state write failing is not a transaction failure: stop the run.
            raise
        except requests.exceptions.HTTPError as e:
            if "Duplicate" in str(e) or "duplicate" in str(getattr(e, 'response', {}).text if hasattr(e, 'response') else ''):
                record_posted(sid)
                synced_ids.add(sid)
                skipped += 1
            else:
                errors += 1
                logger.error(f"  Failed txn {sid} ({payee}): {e}")
        except Exception as e:
            errors += 1
            logger.error(f"  Failed txn {sid}: {e}")
        if errors > MAX_TXN_ERRORS:
            logger.critical("Too many errors! HALTING sync.")
            halted = True
            break

    # Save final state
    final = {
        "last_sync": datetime.now(timezone.utc).isoformat(),
        "synced_ids": list(synced_ids),
        "stats": {"created": created, "skipped": skipped, "errors": errors,
                  "validation_failures": validation_failures}
    }
    if halted:
        final.update({"halted": True, "reason": "too_many_errors"})
    save_state(final)

    logger.info(f"Transactions: {created} created, {skipped} skipped, {errors} errors, {validation_failures} validation failures")
    return {"created": created, "skipped": skipped, "errors": errors,
            "validation_failures": validation_failures, "halted": halted}


def reconcile_balances(simplifi: SimplifiClient, firefly: FireflyClient,
                       dataset_id: str, account_map: dict,
                       alert_threshold: float = 100.0) -> dict:
    """Post-sync reconciliation: compare Firefly account balances to Simplifi truth.

    For each mapped account, adjust the Firefly opening_balance so the account's
    current balance matches Simplifi's currentBalanceAsOf. This auto-heals any drift
    from missing/extra transactions without touching the transaction history itself.

    Reports per-account drift. If any account's drift exceeded alert_threshold before
    correction, that's returned in the summary so the caller can escalate. An account
    that could not be fetched or corrected is returned in "failures"; the caller
    exits non-zero for those.

    Only reconciles BANK and CREDIT accounts. INVESTMENT/LOAN/REAL_ESTATE are
    balance-only and use a different mechanism.
    """
    logger.info("Reconciling balances against Simplifi...")

    s_accounts = simplifi.get_accounts(dataset_id)
    s_by_id = {str(a["id"]): a for a in s_accounts}

    stats = {"checked": 0, "in_sync": 0, "corrected": 0, "alerts": [], "failures": []}

    for s_id, ff_id in account_map.items():
        sa = s_by_id.get(s_id)
        if not sa:
            continue
        if sa.get("type") not in ("BANK", "CREDIT"):
            continue

        # Simplifi truth: prefer currentBalanceAsOf (settled), fall back to onlineBalance
        truth = sa.get("currentBalanceAsOf")
        if truth is None:
            truth = sa.get("onlineBalance")
        if truth is None:
            continue

        try:
            acct = firefly.get(f"/accounts/{ff_id}")
        except Exception as e:
            stats["failures"].append({"name": f"Firefly account {ff_id}", "drift": None,
                                      "error": f"could not fetch: {e}"})
            logger.error(f"  Could not fetch Firefly account {ff_id}: {e}")
            continue

        attr = acct["data"]["attributes"]
        ff_balance = float(attr["current_balance"])
        drift = ff_balance - truth
        stats["checked"] += 1

        if abs(drift) < 0.01:
            stats["in_sync"] += 1
            continue

        # Compute corrective opening_balance
        current_open = float(attr.get("opening_balance") or 0)
        # txn_sum = ff_balance - current_open ; new_open = truth - txn_sum
        new_open = truth - (ff_balance - current_open)
        open_date_raw = attr.get("opening_balance_date")
        open_date = (open_date_raw or datetime.now(timezone.utc).strftime("%Y-%m-%d"))[:10]

        try:
            if abs(new_open) < 0.005:
                # Firefly refuses to set opening_balance to exactly 0 while an
                # opening balance transaction exists. Use $0.01 nudge if needed,
                # or delete the opening balance txn to reach true zero. Nudge is
                # safer and imperceptible.
                new_open = 0.01 if truth >= 0 else -0.01

            firefly.put(f"/accounts/{ff_id}", {
                "opening_balance": f"{new_open:.2f}",
                "opening_balance_date": open_date,
            })
            stats["corrected"] += 1
            if abs(drift) >= alert_threshold:
                stats["alerts"].append({
                    "name": attr["name"], "drift": round(drift, 2),
                    "opening_before": current_open, "opening_after": round(new_open, 2),
                })
                logger.warning(f"  ALERT drift ${drift:+,.2f}: {attr['name']} "
                               f"(opening {current_open:.2f} -> {new_open:.2f})")
            else:
                logger.info(f"  Corrected ${drift:+,.2f}: {attr['name']}")
        except Exception as e:
            stats["failures"].append({"name": attr["name"], "drift": round(drift, 2), "error": str(e)})
            logger.error(f"  Failed to reconcile {attr['name']}: {e}")

    logger.info(
        f"Reconciliation: {stats['in_sync']}/{stats['checked']} in sync, "
        f"{stats['corrected']} corrected, {len(stats['alerts'])} alerts, {len(stats['failures'])} failures"
    )
    return stats


def _rfc3339(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def drift_alert_detail() -> str:
    """"counts" (default: no account names) or "names" (DRIFT_ALERT_DETAIL=names).
    Despite the name it covers every finance alert: drift, broken connection."""
    value = os.environ.get("DRIFT_ALERT_DETAIL", "").strip().lower()
    if value in ("", "counts"):
        return "counts"
    if value == "names":
        return "names"
    logger.warning("Unknown DRIFT_ALERT_DETAIL value; using 'counts' (no account names)")
    return "counts"


def build_drift_alert(alerts: list, now: Optional[datetime] = None,
                      detail: str = "counts", namespace: Optional[str] = None,
                      threshold: float = DRIFT_ALERT_THRESHOLD) -> list:
    """Alertmanager v2 payload (a list with one alert) for the drifted accounts.

    By default it carries counts and amounts only. Account display names can
    contain people's names and the alert lands in a group chat, so they are
    included only with detail="names". The job log keeps the full detail.
    """
    now = now or datetime.now(timezone.utc)
    drifts = [abs(float(a["drift"])) for a in alerts]
    n = len(drifts)
    largest = max(drifts)
    total = sum(drifts)
    summary = (f"Reconciliation drift over ${threshold:,.0f} on {n} account(s), corrected")
    description = (
        f"The Simplifi to Firefly III sync found {n} account(s) whose Firefly balance "
        f"was off from Simplifi by ${threshold:,.0f} or more, and corrected them by "
        f"adjusting the opening balance. Largest absolute drift ${largest:,.2f}, "
        f"total absolute drift ${total:,.2f}. Missing or duplicate transactions are "
        f"the usual cause; the finance-sync job log has the per-account detail "
        f"(ALERT drift lines)."
    )
    if detail == "names":
        listed = "; ".join(f"{a['name']} ${float(a['drift']):+,.2f}" for a in alerts)
        description += f" Accounts: {listed}."
    labels = {"alertname": "FinanceReconciliationDrift", "severity": "warning",
              "job": "finance-sync"}
    if namespace:
        labels["namespace"] = namespace
    return [{
        "labels": labels,
        "annotations": {"summary": summary, "description": description},
        "startsAt": _rfc3339(now),
        "endsAt": _rfc3339(now + DRIFT_ALERT_DURATION),
    }]


def connection_id(account_id) -> str:
    """Stable, non-identifying label for one Simplifi account: the first 10 hex
    chars of sha256 of its account id (never the name)."""
    return hashlib.sha256(str(account_id).encode()).hexdigest()[:10]


def _parse_ts(ts) -> Optional[datetime]:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def build_broken_connection_alerts(broken: list, now: Optional[datetime] = None,
                                   detail: str = "counts",
                                   namespace: Optional[str] = None) -> list:
    """Alertmanager v2 payload with one FinanceBankConnectionBroken alert per
    broken account (dicts from SimplifiClient.get_broken_accounts).

    The `connection` label (connection_id of the account id) lets one known
    dead account be silenced on its own. Account names go only into the
    description and only with detail="names".
    """
    now = now or datetime.now(timezone.utc)
    out = []
    for b in broken:
        last_ok = _parse_ts(b.get("last_ok"))
        if last_ok:
            since = last_ok.astimezone(timezone.utc).strftime("%Y-%m-%d")
            days = max(0, (now - last_ok).days)
            summary = f"A bank connection in Simplifi is broken (no refresh since {since})"
            when = f"Last successful refresh {since} ({days} days ago)."
        else:
            summary = "A bank connection in Simplifi is broken (no successful refresh on record)"
            when = "No successful refresh on record."
        cid = connection_id(b.get("id"))
        description = (
            f"Simplifi reports aggStatus={b.get('status')} for a bank or credit account, "
            f"so it no longer refreshes. {when} The sync leaves it out of the refresh "
            f"wait and keeps syncing the other accounts. Fix the connection in Simplifi; "
            f"if the account is closed or no longer used, silence connection={cid}. "
            f"The finance-sync job log names it (BROKEN CONNECTION lines)."
        )
        if detail == "names":
            description += f" Account: {b.get('name')}."
        labels = {"alertname": "FinanceBankConnectionBroken", "severity": "warning",
                  "job": "finance-sync", "connection": cid}
        if namespace:
            labels["namespace"] = namespace
        out.append({
            "labels": labels,
            "annotations": {"summary": summary, "description": description},
            "startsAt": _rfc3339(now),
            "endsAt": _rfc3339(now + BROKEN_CONNECTION_ALERT_DURATION),
        })
    return out


def build_refresh_timeout_alert(timeout_secs: int, triggered: Optional[int],
                                already_fresh: Optional[int],
                                now: Optional[datetime] = None,
                                namespace: Optional[str] = None) -> list:
    """Alertmanager v2 payload (a list with one FinanceRefreshTimeout alert)."""
    now = now or datetime.now(timezone.utc)
    t = "unknown" if triggered is None else str(triggered)
    f = "unknown" if already_fresh is None else str(already_fresh)
    summary = (f"Simplifi refresh wait timed out after {timeout_secs}s; "
               f"the sync used potentially stale data")
    description = (
        f"The Simplifi to Firefly III sync waited {timeout_secs}s for the bank refresh "
        f"and gave up, then synced what Simplifi had. Refresh: {t} triggered, "
        f"{f} already fresh. "
    )
    if already_fresh:
        description += (
            "Already fresh above 0 matches an old bug: institutions Simplifi answered "
            "as already fresh were waited on, their refresh time never moved and the "
            "wait ran out. They should be left out of the wait, so check that this "
            "has not come back."
        )
    else:
        description += (
            "With none already fresh this is not the old already-fresh wait bug "
            "(already fresh above 0 would match it); a bank was slow to refresh."
        )
    labels = {"alertname": "FinanceRefreshTimeout", "severity": "warning",
              "job": "finance-sync"}
    if namespace:
        labels["namespace"] = namespace
    return [{
        "labels": labels,
        "annotations": {"summary": summary, "description": description},
        "startsAt": _rfc3339(now),
        "endsAt": _rfc3339(now + REFRESH_TIMEOUT_ALERT_DURATION),
    }]


def _alert_namespace() -> Optional[str]:
    return os.environ.get("POD_NAMESPACE", "").strip() or None


def _push_alerts(what: str, build) -> bool:
    """POST build() to $ALERTMANAGER_URL/api/v2/alerts, best effort.

    Does nothing without ALERTMANAGER_URL. One attempt with a 10s timeout; a
    failure (including one building the payload) is a WARNING "<what> alert
    not delivered: ..." and never raises. The URL is never logged (it may
    carry credentials). Returns True only when Alertmanager accepted it.
    """
    base = os.environ.get("ALERTMANAGER_URL", "").strip().rstrip("/")
    if not base:
        return False
    try:
        payload = build()
        r = requests.post(f"{base}/api/v2/alerts", json=payload, timeout=ALERTMANAGER_TIMEOUT)
        if r.status_code >= 400:
            logger.warning(f"{what} alert not delivered: Alertmanager answered HTTP {r.status_code}")
            return False
    except Exception as e:
        logger.warning(f"{what} alert not delivered: {type(e).__name__}")
        return False
    return True


def push_drift_alert(alerts: list) -> bool:
    """Push the drift alert (see _push_alerts). Nothing without drifted
    accounts. The drift is already corrected, so a failure is only a WARNING."""
    if not alerts:
        return False
    ok = _push_alerts("Drift", lambda: build_drift_alert(
        alerts, detail=drift_alert_detail(), namespace=_alert_namespace()))
    if ok:
        logger.info(f"Drift alert sent to Alertmanager ({len(alerts)} account(s))")
    return ok


def push_broken_connection_alerts(broken: list) -> bool:
    """Push one FinanceBankConnectionBroken alert per broken account, in one
    POST (see _push_alerts). Nothing when no account is broken."""
    if not broken:
        return False
    ok = _push_alerts("Broken connection", lambda: build_broken_connection_alerts(
        broken, detail=drift_alert_detail(), namespace=_alert_namespace()))
    if ok:
        logger.info(f"Broken connection alert sent to Alertmanager ({len(broken)} connection(s))")
    return ok


def push_refresh_timeout_alert(timeout_secs: int, triggered: Optional[int],
                               already_fresh: Optional[int]) -> bool:
    """Push the FinanceRefreshTimeout alert (see _push_alerts)."""
    ok = _push_alerts("Refresh timeout", lambda: build_refresh_timeout_alert(
        timeout_secs, triggered, already_fresh, namespace=_alert_namespace()))
    if ok:
        logger.info("Refresh timeout alert sent to Alertmanager")
    return ok


def main():
    try:
        _main()
    finally:
        # The session lock also goes with the connection; release it anyway
        # (tests run several syncs on one connection).
        if _SYNC_LOCK_HELD:
            try:
                pgstate.release_sync_lock()
            except Exception:
                pass
            _set_sync_lock(False)


_SYNC_LOCK_HELD = False


def _set_sync_lock(held: bool):
    global _SYNC_LOCK_HELD
    _SYNC_LOCK_HELD = held


def _main():
    import argparse
    parser = argparse.ArgumentParser(description="Simplifi → Firefly III Sync")
    parser.add_argument("--refresh", action="store_true",
                        help="Trigger Simplifi bank refresh and wait for completion before syncing")
    parser.add_argument("--refresh-only", action="store_true",
                        help="Only trigger refresh (no sync). Use as a pre-job 5 min before sync.")
    parser.add_argument("--refresh-timeout", type=int, default=300,
                        help="Max seconds to wait for refresh (default: 300)")
    args = parser.parse_args()

    # Fail fast on missing configuration, before touching Simplifi.
    missing = missing_sync_env(need_firefly=not args.refresh_only)
    if missing:
        logger.critical(f"Missing required environment: {', '.join(missing)}")
        sys.exit(2)

    firefly_url = FIREFLY_URL

    # State: connect and migrate, make sure no other sync runs against the
    # same token, and that Postgres takes writes before the token rotates.
    pgstate.conn()
    if pgstate.try_sync_lock():
        _set_sync_lock(True)
    else:
        logger.critical("Another sync is running (Postgres advisory lock held); refusing to "
                        "start: two runs would race the Simplifi token refresh")
        sys.exit(1)
    pgstate.check_writable()

    # Init Simplifi client
    simplifi = SimplifiClient()
    simplifi.refresh()
    dataset_id = simplifi.get_dataset_id()
    logger.info(f"Simplifi dataset: {dataset_id}")

    # Trigger bank refresh if requested
    if args.refresh or args.refresh_only:
        refresh_start = datetime.now(timezone.utc)
        triggered = trigger_all_refreshes(simplifi, dataset_id)

        if triggered > 0:
            # Wait for refreshes to land
            ok = wait_for_refresh(simplifi, dataset_id, refresh_start,
                                  timeout_secs=args.refresh_timeout)
            if not ok:
                logger.warning("Proceeding with potentially stale data")
        else:
            logger.info("All institutions already fresh: no wait needed")

        if args.refresh_only:
            logger.info("Refresh-only mode: skipping sync")
            return

    # Init Firefly client
    firefly_token = load_firefly_token()
    firefly = FireflyClient(firefly_url, firefly_token)

    # Verify connectivity
    about = firefly.get("/about")
    logger.info(f"Firefly III v{about['data']['version']} connected")

    # Sync
    category_map = sync_categories(simplifi, firefly, dataset_id)
    account_map, balance_only_ids, account_failures = sync_accounts(simplifi, firefly, dataset_id)
    txn_stats = sync_transactions(simplifi, firefly, dataset_id, account_map, category_map, balance_only_ids)
    if txn_stats["halted"]:
        # Don't reconcile: correcting opening balances would paper over the
        # transactions that failed to sync.
        logger.critical(f"Sync FAILED: halted after {txn_stats['errors']} transaction errors "
                        f"(limit {MAX_TXN_ERRORS}); reconciliation skipped")
        sys.exit(1)

    # Post-sync reconciliation: correct any residual drift by adjusting opening balances
    recon = reconcile_balances(simplifi, firefly, dataset_id, account_map,
                               alert_threshold=DRIFT_ALERT_THRESHOLD)
    if recon["alerts"]:
        logger.warning(f"Reconciliation alerts ({len(recon['alerts'])} accounts >$100 drift):")
        for a in recon["alerts"]:
            logger.warning(f"  {a['name']}: drifted ${a['drift']:+,.2f}")
        # Best effort: never changes the exit code.
        push_drift_alert(recon["alerts"])
    if recon["failures"]:
        logger.error(f"Reconciliation failures ({len(recon['failures'])} accounts):")
        for a in recon["failures"]:
            logger.error(f"  {a['name']}: {a['error']}")

    problems = []
    if recon["failures"]:
        problems.append(f"{len(recon['failures'])} reconciliation failures")
    if account_failures:
        problems.append(f"{account_failures} accounts could not be created")
    if problems:
        logger.error(f"Sync FAILED: {', '.join(problems)}")
        sys.exit(1)

    logger.info("Sync complete!")


if __name__ == "__main__":
    main()
