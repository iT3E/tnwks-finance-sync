# tnwks-finance-sync

Container image for two finance jobs that feed Firefly III:

- `sync`: Simplifi to Firefly III daily sync (`sync_bridge.py --refresh`). Triggers a
  bank refresh, waits for it, syncs categories, accounts and transactions, then
  reconciles balances. Drift at or above $100 is logged as `ALERT drift ...` and,
  with `ALERTMANAGER_URL` set, pushed to Alertmanager (see
  [Drift alert](#drift-alert)). Broken bank connections and a refresh wait that
  times out are pushed the same way (see
  [Refresh alerts](#refresh-alerts)).
- `amazon-enrich`: weekly Amazon order enrichment (`amazon/main.py`): scrape the
  last 30 days with full details, match to Firefly transactions, classify items,
  write categories and notes back (`enrich --commit`). Plain HTTP plus TOTP via the
  `amazon-orders` library, no browser.

Image: `ghcr.io/it3e/tnwks-finance-sync:<version>` (also `:sha-<short>`), built and
pushed by CI on a `v*` tag. Runs as uid/gid 1000.

This repo holds code only. State, credentials and household data (the Amazon
classification rules) never go in git or the image (`.dockerignore` denies
everything except the files the Dockerfile copies, and CI fails the build if the
image contains a state, secret or rules file).

## Commands

```
docker run --rm IMAGE --help
docker run --rm IMAGE sync [--refresh-timeout N ...]   # sync_bridge.py --refresh ARGS
docker run --rm IMAGE amazon-enrich                    # scrape, match, classify, enrich --commit
docker run --rm IMAGE selfcheck [--job all|sync|amazon-enrich]
docker run --rm IMAGE amazon status                    # the amazon CLI directly (debugging)
```

Logs go to stdout. Each command exits non-zero on failure; see
[Exit codes](#exit-codes) for exactly what counts as one.

`selfcheck` checks that the required env is set (names only, values are never
printed), that `STATE_DIR` is writable, that the state files exist (it reports
missing ones and never creates them), that the Amazon rules file is valid
(a missing one is a warning) and that Firefly answers
`GET /api/v1/about` with the token. It never calls Simplifi, because refreshing
rotates the Simplifi refresh token, and never calls Amazon.

## Environment

| Name | Required | Purpose |
|---|---|---|
| `STATE_DIR` | no, default `/state` | Base dir for all state (a PVC). Must be writable. |
| `SIMPLIFI_CLIENT_ID` | yes (sync) | Simplifi OAuth client id. |
| `SIMPLIFI_CLIENT_SECRET` | yes (sync) | Simplifi OAuth client secret. |
| `FIREFLY_URL` | no, default `https://firefly.internal.tnwks.us` | Firefly III base URL. `FIREFLY_API_URL` is accepted as the older name. |
| `FIREFLY_TOKEN` | one of these two (both jobs) | Firefly III personal access token. |
| `FIREFLY_TOKEN_FILE` | | File with the token, either `{"token": "..."}` or the bare token. `FIREFLY_TOKEN_PATH` is accepted as the older name. |
| `AMAZON_USERNAME` | yes (amazon-enrich) | Amazon login. |
| `AMAZON_PASSWORD` | yes (amazon-enrich) | Amazon password. |
| `AMAZON_OTP_SECRET_KEY` | yes (amazon-enrich) | TOTP secret for Amazon 2FA. |
| `LLM_PROVIDER`, `ANTHROPIC_API_KEY`, `ANTHROPIC_MODEL`, `OPENAI_API_KEY`, `OPENAI_MODEL` | no | Optional LLM fallback for `classify`. Without a key, keyword rules only. |
| `ALERTMANAGER_URL` | no | sync: Alertmanager base URL, e.g. `http://alertmanager.monitoring.svc.cluster.local:9093`. Unset: no alert is pushed (drift, broken connection or refresh timeout; the log lines stay). |
| `DRIFT_ALERT_DETAIL` | no, default `counts` | sync: covers every finance alert despite the name (drift and broken connection). `counts` keeps account names out of the alerts; `names` adds account display names to the description (never to labels or the summary). Any other value logs a warning and means `counts`. |
| `POD_NAMESPACE` | no | sync: sets the alerts' `namespace` label (downward API `metadata.namespace`). Unset: no `namespace` label. |
| `LOG_LEVEL` | no, default `INFO` | amazon job log level. |
| `TZ` | no, default `America/Los_Angeles` | Local dates (today's date, future-dated skips). |

Per-file overrides (default under `STATE_DIR`): `SIMPLIFI_TOKEN_FILE`,
`SYNC_STATE_FILE`, `ACCOUNT_MAP_FILE`, `CATEGORY_MAP_FILE`, `AMAZON_DB_PATH`,
`AMAZON_OUTPUT_DIR`, `AMAZONORDERS_CONFIG_DIR`, `AMAZON_RULES_FILE`.

## State files

| Default path | Job | Notes |
|---|---|---|
| `$STATE_DIR/simplifi_token.json` | sync | `{"access", "refresh"}`. Rewritten every run: the refresh token rotates. Must be seeded. |
| `$STATE_DIR/sync_state.json` | sync | Synced transaction ids. Rewritten every run. |
| `$STATE_DIR/account_map.json` | sync | Simplifi account id to Firefly account id. Rewritten every run. |
| `$STATE_DIR/category_map.json` | sync | Simplifi category id to name. Rewritten every run. |
| `$STATE_DIR/amazon_orders.db` | amazon-enrich | SQLite (WAL, so `-wal`/`-shm` files appear next to it). |
| `$STATE_DIR/amazon-output/` | amazon-enrich | amazon-orders debug output dir. |
| `$STATE_DIR/amazonorders/` | amazon-enrich | amazon-orders `config.yml` (optional) and `cookies.json` session jar. |
| `$STATE_DIR/amazon_rules.json` | amazon-enrich | Classification and match rules, read only. Seed it; see below. |

Only one copy of the sync may ever run against a given Simplifi token: two runs
racing the refresh would leave one holding a dead refresh token.

## Amazon rules file

The keyword rules, category names and match rules come from the household's own
purchases, so they are data, not code. `amazon-enrich` reads them from
`$STATE_DIR/amazon_rules.json` (or `AMAZON_RULES_FILE`) on first use and logs
only counts:

```json
{
  "version": 1,
  "category_keywords": [["blue widget", "Category A"], ["widget", "Category B"]],
  "llm_fallback_category": "Category B",
  "amazon_transaction_match": {
    "description_keywords": ["amazon", "amzn"],
    "destination_keywords": ["amazon", "amzn"],
    "category_names": []
  }
}
```

- `category_keywords`: ordered `[pattern, category]` pairs. A pattern matches as a
  case-insensitive substring of the item title; the first match wins, so put
  specific patterns before generic ones. Categories should exist in Firefly.
- `llm_fallback_category`: used when the LLM answers with a name that is not a
  Firefly category, and offered to it as the "none fit" answer. `null`: no
  fallback, the item stays unclassified.
- `amazon_transaction_match`: a Firefly withdrawal is a match candidate when a
  split's description or destination name contains one of the keywords, or its
  category name equals one of `category_names` (all case-insensitive).

Every key is optional; a missing key keeps its default (shown above, with no
keyword rules and no fallback). A key that is present replaces the default list.
Unknown keys are logged as a warning. If the file is missing the job logs a
warning and runs with the defaults: nothing is classified by keyword, only by
the LLM if a key is set. An unreadable or invalid file is an error (exit 1).

## Drift alert

After reconciliation, if any account drifted by $100 or more (the accounts
logged as `ALERT drift ...`) and `ALERTMANAGER_URL` is set, the sync POSTs one
alert to `$ALERTMANAGER_URL/api/v2/alerts`. Job failures and staleness are left
to the cluster's kube-state-metrics alerts; this covers a problem the sync
fixes on its own and still exits 0 for.

```json
[
  {
    "labels": {
      "alertname": "FinanceReconciliationDrift",
      "severity": "warning",
      "job": "finance-sync",
      "namespace": "finance"
    },
    "annotations": {
      "summary": "Reconciliation drift over $100 on 2 account(s), corrected",
      "description": "The Simplifi to Firefly III sync found 2 account(s) whose Firefly balance was off from Simplifi by $100 or more, and corrected them by adjusting the opening balance. Largest absolute drift $250.50, total absolute drift $400.50. Missing or duplicate transactions are the usual cause; the finance-sync job log has the per-account detail (ALERT drift lines)."
    },
    "startsAt": "2026-01-02T03:04:05Z",
    "endsAt": "2026-01-02T09:04:05Z"
  }
]
```

- The alert resolves on its own 6 hours after `startsAt`. A later run that drifts
  again pushes a fresh one.
- By default it carries counts and amounts only, never account names: names can
  contain people's names and the alert goes to a group chat. With
  `DRIFT_ALERT_DETAIL=names` the description ends with
  `Accounts: <name> $+150.00; <name> $-250.50.` Names never go in labels or the
  summary. The job log keeps the full per-account detail either way.
- `namespace` comes from `POD_NAMESPACE` and is left out when that is unset.
- Delivery is best effort: one attempt, 10s timeout, no retries. A failure logs
  `Drift alert not delivered: <error type>` or `... answered HTTP <code>` as a
  WARNING and does not change the exit code. The URL is never logged. Success
  logs `Drift alert sent to Alertmanager (N account(s))`.

## Refresh alerts

Two conditions in the refresh wait are neither a failure nor drift, and the
pod logs are kept only for the last few runs, so the sync pushes them as
alerts. Both go to `$ALERTMANAGER_URL/api/v2/alerts` exactly like the
[drift alert](#drift-alert): only with `ALERTMANAGER_URL` set, `namespace` from
`POD_NAMESPACE`, one attempt, 10s timeout, a failure is a WARNING
(`Broken connection alert not delivered: ...`,
`Refresh timeout alert not delivered: ...`) and never changes the exit code.
The log lines they come from are unchanged.

Both come from the refresh wait, which runs when at least one institution was
triggered (`Refresh: N triggered, ...` with N > 0). A run where every
institution answers "already fresh" skips the wait and pushes neither.

### FinanceBankConnectionBroken

One alert per account logged as
`BROKEN CONNECTION (excluded from wait): <name> aggStatus=... last successful refresh ...`
(a bank or credit account whose aggregators all report a non-OK status). All of
a run's broken accounts go in one POST.

```json
[
  {
    "labels": {
      "alertname": "FinanceBankConnectionBroken",
      "severity": "warning",
      "job": "finance-sync",
      "connection": "717a7366ee",
      "namespace": "finance"
    },
    "annotations": {
      "summary": "A bank connection in Simplifi is broken (no refresh since 2026-08-26)",
      "description": "Simplifi reports aggStatus=ACCOUNT_NOT_FOUND for a bank or credit account, so it no longer refreshes. Last successful refresh 2026-08-26 (67 days ago). The sync leaves it out of the refresh wait and keeps syncing the other accounts. Fix the connection in Simplifi; if the account is closed or no longer used, silence connection=717a7366ee. The finance-sync job log names it (BROKEN CONNECTION lines)."
    },
    "startsAt": "2026-11-02T14:00:00Z",
    "endsAt": "2026-11-03T16:00:00Z"
  }
]
```

(Example values: `connection` here is the hash of the made-up id
`example-account-id-1`.)

- `connection` is the first 10 hex characters of sha256 of the Simplifi
  **account id** (`python3 -c 'import hashlib,sys; print(hashlib.sha256(sys.argv[1].encode()).hexdigest()[:10])' <id>`).
  It stays the same across runs and renames, and does not identify the account
  by itself.
- `endsAt` is 26 hours after the run, so while the account stays broken each
  daily run keeps the alert firing, and it resolves on its own the day after the
  connection recovers (the first run that no longer pushes it).
- No account or institution names by default. With `DRIFT_ALERT_DETAIL=names`
  the description ends with `Account: <name>.` Names never go in labels or the
  summary. The job log names the account either way.
- Success logs `Broken connection alert sent to Alertmanager (N connection(s))`.

A known-dead account (closed, or a connection you do not plan to fix) can be
silenced on its own, so a newly broken one still alerts:

```
amtool silence add alertname=FinanceBankConnectionBroken connection=717a7366ee \
  --duration=8760h --comment="closed account, not reconnecting"
```

Or in the Alertmanager UI: open the alert, choose Silence, keep the
`alertname` and `connection` matchers, drop the others. Do not silence on
`alertname` alone, which would hide every broken connection.

### FinanceRefreshTimeout

One alert when the wait logs `Refresh wait timed out after <N>s` (the sync then
logs `Proceeding with potentially stale data` and carries on).

```json
[
  {
    "labels": {
      "alertname": "FinanceRefreshTimeout",
      "severity": "warning",
      "job": "finance-sync",
      "namespace": "finance"
    },
    "annotations": {
      "summary": "Simplifi refresh wait timed out after 300s; the sync used potentially stale data",
      "description": "The Simplifi to Firefly III sync waited 300s for the bank refresh and gave up, then synced what Simplifi had. Refresh: 9 triggered, 2 already fresh. Already fresh above 0 matches an old bug: institutions Simplifi answered as already fresh were waited on, their refresh time never moved and the wait ran out. They should be left out of the wait, so check that this has not come back."
    },
    "startsAt": "2026-11-02T14:00:00Z",
    "endsAt": "2026-11-02T20:00:00Z"
  }
]
```

- The counts are the run's `Refresh: N triggered, M already fresh`. With 0
  already fresh the description says instead that this is not the old bug and a
  bank was slow to refresh.
- The alert resolves on its own 6 hours after `startsAt`.
- Success logs `Refresh timeout alert sent to Alertmanager`.

## Exit codes

Non-zero means the run failed and needs a look (a Kubernetes Job failure).
Everything else the jobs tolerate exits 0 and is only logged.

| Job | Exit | When |
|---|---|---|
| all | 2 | Usage error (unknown command or option). |
| `sync` | 2 | Missing `SIMPLIFI_CLIENT_ID`, `SIMPLIFI_CLIENT_SECRET` or the Firefly token. |
| `sync` | 1 | Any unhandled error: Simplifi token file missing or unreadable, Simplifi token refresh, dataset, account, category or transaction fetch failing, Firefly `/about` failing, state files not writable. |
| `sync` | 1 | More than 10 Simplifi transactions failing schema validation (`Too many validation failures! HALTING sync.`). |
| `sync` | 1 | More than 50 transactions failing to post to Firefly (`Too many errors! HALTING sync.`). State is saved with `halted: true` and reconciliation is skipped, so opening balances are not adjusted around the missing transactions. |
| `sync` | 1 | A Firefly account that could not be created (`Failed to create account`). The rest of the sync and the reconciliation still run first. |
| `sync` | 1 | A reconciliation failure: a Firefly account that could not be fetched or corrected (`Reconciliation failures`). The other accounts are still reconciled first. |
| `sync` | 0 | Up to 50 transactions failing to post (`Failed txn ...`); they are retried next run. |
| `sync` | 0 | Up to 10 schema validation failures (skipped). |
| `sync` | 0 | Drift corrected, including `ALERT drift ...` (at or above $100). The sync pushes the [drift alert](#drift-alert) itself. |
| `sync` | unchanged | The drift alert POST failing (`Drift alert not delivered: ...` warning). |
| `sync` | 0 | Refresh wait timed out (`Proceeding with potentially stale data`), a refresh trigger failing for one institution, or a `BROKEN CONNECTION` account. The sync pushes the [refresh alerts](#refresh-alerts) for the timeout and broken connections itself. |
| `sync` | unchanged | A refresh alert POST failing (`Broken connection alert not delivered: ...`, `Refresh timeout alert not delivered: ...` warnings). |
| `amazon-enrich` | step's code | Stops at the first failing step and exits with its code. |
| `amazon-enrich` | 1 | scrape: Amazon login failing, or `AMAZON_USERNAME` or `AMAZON_PASSWORD` missing. |
| `amazon-enrich` | 1 | scrape: fetching the order history or the transaction list failing (`Failed to fetch orders`, `Failed to fetch transactions`, then `Scrape FAILED`). The other fetch still runs and is stored first. |
| `amazon-enrich` | 1 | match: any Firefly error (the transaction list fetch is not caught). |
| `amazon-enrich` | 1 | classify: the rules file exists but is unreadable or invalid. |
| `amazon-enrich` | 1 | enrich: every matched record failing (`Enrich FAILED: all N matched records failed`, e.g. Firefly down). |
| `amazon-enrich` | 1 | Any other unhandled error (database, Firefly token missing). |
| `amazon-enrich` | 0 | scrape: a single order or transaction that could not be stored (`Error processing order ...`). |
| `amazon-enrich` | 0 | match or classify: no data yet (`Run 'scrape' first`, `Run 'match' first`). |
| `amazon-enrich` | 0 | classify: rules file missing (warning), Firefly categories not fetched for the LLM (warning), an LLM call failing, items left unclassified. |
| `amazon-enrich` | 0 | enrich: some matched records failing, tag creation failing (an existing tag answers 422). |
| `selfcheck` | 1 | Any check failed (`FAIL` lines). `WARN` lines do not fail it. |

## Development

- Dependencies: `amazon/requirements.txt` (top level) and `constraints.txt` (full
  frozen set). `amazoncaptcha` caps Pillow below 9.6, which has no cp312 wheel, so
  the Dockerfile builds wheels in a separate stage.
- `bin/image-data-guard IMAGE` fails if the image has `*.db`, `*.sqlite*`, `.env`,
  `*token*.json`, `account_map.json`, `category_map.json`, `sync_state.json` or
  `amazon_rules.json` outside site-packages.
- Tests: `tests/` (unittest, synthetic data only; pytest collects them too), run
  in the built image by CI:
  `docker run --rm -v "$PWD/tests:/tests:ro" --entrypoint python3 IMAGE -m unittest discover -s /tests -v`.
  `tests/test_drift_alert.py` and `tests/test_refresh_alerts.py` stand up a
  local stub HTTP server for Alertmanager; nothing real is called.
  `tests/test_rules_equivalence.py` is local only: with `ORIGINAL_AMAZON_DIR` (the
  old host code) and `AMAZON_RULES_FILE` (mount both) it checks that the rules
  file reproduces the old hard-coded rules and results exactly, printing only
  counts and hashes. Without them it is skipped.
- `bin/privacy-check` is a copy of the tnwks-ops script; the term list is the
  `PRIVACY_TERMS` Actions secret, synced from tnwks-ops.
