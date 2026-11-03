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

Since v0.2.0 all state lives in Postgres (`DATABASE_URL`): no state files and no
volume. The jobs need only `/tmp` writable. `import-state` and `export-state`
move state between the v0.1.3 files and Postgres (the cutover and its rollback).

## Commands

```
docker run --rm IMAGE --help
docker run --rm IMAGE sync [--refresh-timeout N ...]   # sync_bridge.py --refresh ARGS
docker run --rm IMAGE amazon-enrich                    # scrape, match, classify, enrich --commit
docker run --rm IMAGE selfcheck [--job all|sync|amazon-enrich] [--files]
docker run --rm IMAGE import-state [--replace] [--verify-only]
docker run --rm IMAGE export-state [--replace]
docker run --rm IMAGE amazon status                    # the amazon CLI directly (debugging)
docker run --rm -i IMAGE amazon rules-load - < amazon_rules.json
docker run --rm IMAGE amazon rules-dump -
```

Logs go to stdout. Each command exits non-zero on failure; see
[Exit codes](#exit-codes) for exactly what counts as one.

Every command that touches Postgres first brings the schema up to date (see
[State](#state)). `selfcheck` does not: it reports a schema that is behind.

`selfcheck` checks that the required env is set (names only, values are never
printed), that Postgres answers and accepts writes (not a standby), that the
schema is at this image's version, that the state is present (counts only: the
Simplifi token, the sync state and both maps for `sync`; the Amazon tables and
rules for `amazon-enrich`; missing rules or cookie jar are warnings) and that
Firefly answers `GET /api/v1/about` with the token. With `--files` it checks the
v0.1.3 state files under `STATE_DIR` instead (present, readable, in the v0.1.3
format; counts only; no Postgres or Firefly check), for the import job. It never
calls Simplifi, because refreshing rotates the Simplifi refresh token, and never
calls Amazon.

`import-state` reads every v0.1.3 state file (same paths and env overrides as
v0.1.3, see [State files (v0.1.3)](#state-files-v013)) and loads it into Postgres
in one transaction. It refuses a database that already holds state unless
`--replace` (which empties the state tables in the same transaction), and
refuses while a sync is running. Before committing it compares, per table, the
row count and a sha256 of a canonical serialization computed from the files and
again from Postgres, and rolls everything back on any difference. It prints
paths, counts and hashes only, never values, and exits 0 only when every table
matches. `--verify-only` makes the same comparison against what is in Postgres
and writes nothing. The token, sync state, both maps and the Amazon db are
required; the rules file and the cookie jar are optional (as in v0.1.3).

`export-state` is the rollback: it writes Postgres back to the v0.1.3 files in
`STATE_DIR`: the JSON files exactly as v0.1.3 writes them (`json.dump(...,
indent=2)`, same key and list order), the rules file and cookie jar verbatim,
and `amazon_orders.db` with the v0.1.3 schema, the same rows, storage types and
`sqlite_sequence`, in WAL mode. Then it reads the written files back and makes
the same per-table comparison. It refuses to overwrite existing files unless
`--replace`, which keeps each one (a stale `-wal`/`-shm` included) as
`<name>.pre-export-<UTC time>`. It refuses while a sync is running.

`amazon rules-load FILE` validates a rules document (as below) and stores it in
Postgres verbatim; `amazon rules-dump FILE` writes it back out exactly (`-` is
stdin or stdout). They are how the rules are edited now.

## Environment

| Name | Required | Purpose |
|---|---|---|
| `DATABASE_URL` | yes (every command but `selfcheck --files`) | Postgres URL, e.g. `postgresql://finance_sync:...@host:5432/finance_sync?sslmode=require`. Never logged. |
| `STATE_DIR` | no, default `/state` | Base dir of the v0.1.3 state files. Read by `import-state` and `selfcheck --files`, written by `export-state`; the jobs never touch it. |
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

Per-file overrides for `import-state`, `export-state` and `selfcheck --files`
(default under `STATE_DIR`, as in v0.1.3): `SIMPLIFI_TOKEN_FILE`,
`SYNC_STATE_FILE`, `ACCOUNT_MAP_FILE`, `CATEGORY_MAP_FILE`, `AMAZON_DB_PATH`,
`AMAZONORDERS_CONFIG_DIR`, `AMAZON_RULES_FILE`. `AMAZON_OUTPUT_DIR` is no longer
used: the amazon-orders debug output goes to the per-run temp dir.

## State

One database (`finance_sync`, owned by the role the jobs connect as, which owns
everything the migrations create). One connection per run, autocommit, and every
write is its own short transaction; none is held open across a Simplifi, Firefly
or Amazon call.

| Table | Holds | v0.1.3 file |
|---|---|---|
| `public.schema_migrations` | Applied migrations (version, name, time). | |
| `public.simplifi_token` | One row: `access`, `refresh`, `updated_at`. | `simplifi_token.json` |
| `public.sync_state` | One row: `last_sync` (timestamptz), `extra` (json: the other keys, `stats`, `halted`, `reason`, `errors`, in file order). | `sync_state.json` |
| `public.sync_posted` | Simplifi transaction ids the sync considers posted (`simplifi_id` primary key, `pos` order). | `sync_state.json` `synced_ids` |
| `public.account_map` | Simplifi account id to Firefly account id, in order. | `account_map.json` |
| `public.category_map` | Simplifi category id to name, in order. | `category_map.json` |
| `amazon.orders`, `amazon.items`, `amazon.transactions`, `amazon.matches`, `amazon.category_cache`, `amazon.sync_log` | The six SQLite tables: same names, columns and types (TEXT as text with byte order `COLLATE "C"`, REAL as double precision, INTEGER as bigint, AUTOINCREMENT as identity, `created_at` still text in SQLite's UTC `YYYY-MM-DD HH:MM:SS` form), same constraints and indexes. | `amazon_orders.db` |
| `amazon.rules` | One row: the rules document, verbatim (`json` keeps the text as given). | `amazon_rules.json` |
| `amazon.session` | One row: the amazon-orders `cookies.json` (and an optional `config.yml`), verbatim. | `amazonorders/` |

- **Migrations** are ordered and append-only, in `pgstate.py`. Every command
  except `selfcheck` applies the pending ones in one transaction under an
  advisory lock, so concurrent runs wait and then find them applied. A database
  newer than the image is refused.
- **The Simplifi token** is written in its own committed transaction right
  after every refresh (the first one, and any on a 401 mid-run), before
  anything else can fail: the old refresh token is already dead by then. A
  failed write is retried on a new connection (5 attempts). Before the first
  refresh the sync checks that Postgres takes writes.
- **One sync at a time**: the sync holds a session advisory lock for the whole
  run. A second one exits 1 (`Another sync is running`); `import-state` and
  `export-state` refuse while it is held.
- **Sync state**: the skip and post decisions are unchanged from v0.1.3. Each
  transaction the sync posts (or finds already in Firefly) is recorded in
  `sync_posted` at once, in its own transaction, so a pod killed mid-run no
  longer forgets what it posted since the last save. The saves of v0.1.3
  (every 100 created, the final one, the `halted` ones) write `last_sync`, the
  ids and the other keys in one transaction. `halted` is still written and still
  not read; the next run clears it as before.
- **Amazon db**: each statement runs in a savepoint, so a failing statement is
  undone on its own and the rest of the step carries on, as on SQLite (the
  scraper skips one bad order and keeps the others). `ORDER BY` keeps SQLite's
  order (NULLs last under `DESC`, ties as SQLite's plan returned them).
- **Cookie jar**: for each scrape, `amazon.session` is written to a fresh temp
  dir under `/tmp`, which is the library's config dir; after the scrape the jar
  is saved back if it changed and the dir is removed.

### State files (v0.1.3)

Only `import-state`, `export-state` and `selfcheck --files` use these.

| Default path | Notes |
|---|---|
| `$STATE_DIR/simplifi_token.json` | `{"access", "refresh"}`. |
| `$STATE_DIR/sync_state.json` | `last_sync`, `synced_ids`, `stats`, and `halted`, `reason`, `errors` after a halt. |
| `$STATE_DIR/account_map.json` | Simplifi account id to Firefly account id. |
| `$STATE_DIR/category_map.json` | Simplifi category id to name. |
| `$STATE_DIR/amazon_orders.db` | SQLite (WAL). `import-state` reads a private copy (with its `-wal`), so the original is never opened. |
| `$STATE_DIR/amazonorders/` | amazon-orders `cookies.json` and optional `config.yml`. |
| `$STATE_DIR/amazon_rules.json` | Classification and match rules. |

## Cutover from v0.1.3 and rollback

1. Suspend both CronJobs and let a running job finish.
2. Run `selfcheck --files`, then `import-state`, as a Job with the old volume
   mounted at `/state` and `DATABASE_URL` set. Exit 0 with every table `OK`.
3. Run `selfcheck` with the CronJobs' env (no volume): exit 0.
4. Switch the CronJobs to v0.2.0 without the volume and resume them.

Rollback: suspend the CronJobs, run `export-state --replace` with the volume
mounted (it writes the current token, which has rotated since the import),
then go back to v0.1.3 with the volume.

## Amazon rules

The keyword rules, category names and match rules come from the household's own
purchases, so they are data, not code. `amazon-enrich` reads them from Postgres
(`amazon.rules`) on first use and logs only counts. They get there with
`import-state` (from `$STATE_DIR/amazon_rules.json` or `AMAZON_RULES_FILE`) or
`amazon rules-load FILE`, which validate them the same way:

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
Unknown keys are logged as a warning. If no rules are stored the job logs a
warning and runs with the defaults: nothing is classified by keyword, only by
the LLM if a key is set. Invalid stored rules are an error (exit 1);
`rules-load` and `import-state` refuse an invalid document.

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
| `sync` | 2 | Missing `SIMPLIFI_CLIENT_ID`, `SIMPLIFI_CLIENT_SECRET`, `DATABASE_URL` or the Firefly token. |
| `sync` | 1 | Any unhandled error: Simplifi token missing in Postgres, Simplifi token refresh, dataset, account, category or transaction fetch failing, Firefly `/about` failing, Postgres unreachable, read-only or failing a write (including the token save after its retries), a schema newer than the image. |
| `sync` | 1 | Another sync holds the advisory lock (`Another sync is running`). |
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
| `amazon-enrich` | 1 | classify: the stored rules are invalid. |
| `amazon-enrich` | 1 | enrich: every matched record failing (`Enrich FAILED: all N matched records failed`, e.g. Firefly down). |
| `amazon-enrich` | 1 | Any other unhandled error (Postgres, `DATABASE_URL` missing, Firefly token missing). |
| `amazon-enrich` | 0 | scrape: a single order or transaction that could not be stored (`Error processing order ...`). |
| `amazon-enrich` | 0 | match or classify: no data yet (`Run 'scrape' first`, `Run 'match' first`). |
| `amazon-enrich` | 0 | classify: no rules stored (warning), Firefly categories not fetched for the LLM (warning), an LLM call failing, items left unclassified. |
| `amazon-enrich` | 0 | enrich: some matched records failing, tag creation failing (an existing tag answers 422). |
| `selfcheck` | 1 | Any check failed (`FAIL` lines). `WARN` lines do not fail it. |
| `import-state` | 0 | Loaded and every table matches (or, `--verify-only`, every table matches). |
| `import-state` | 1 | A required file missing or not in the v0.1.3 format, Postgres already holding state without `--replace`, a sync running, any table `MISMATCH` (rolled back), a Postgres error. |
| `import-state`, `export-state` | 2 | `DATABASE_URL` missing, or a usage error. |
| `export-state` | 0 | Written and every table read back matches. |
| `export-state` | 1 | A file exists without `--replace`, a sync running, a table `MISMATCH`, a Postgres error. |
| `amazon rules-load` | 1 | Invalid rules document (nothing stored). |
| `amazon rules-dump` | 1 | No rules stored. |

## Development

- Dependencies: `amazon/requirements.txt` (top level) and `constraints.txt` (full
  frozen set). `amazoncaptcha` caps Pillow below 9.6, which has no cp312 wheel, so
  the Dockerfile builds wheels in a separate stage. Postgres: psycopg 3 with the
  binary wheel (`psycopg[binary]`), pinned.
- `bin/image-data-guard IMAGE` fails if the image has `*.db`, `*.sqlite*`, `.env`,
  `*token*.json`, `account_map.json`, `category_map.json`, `sync_state.json`,
  `amazon_rules.json` or `cookies.json` outside site-packages.
- Tests: `tests/` (unittest, synthetic data only; pytest collects them too), run
  in the built image by CI against a throwaway `postgres:18` service container
  (`task test` does the same locally with docker; both run `bin/image-test`):
  `docker run --rm --network host -v "$PWD/tests:/tests:ro" -e TEST_DATABASE_URL=postgresql://postgres@127.0.0.1:5432/postgres?sslmode=disable -e FINANCE_SYNC_REQUIRE_PG=1 --entrypoint python3 IMAGE -m unittest discover -s /tests -v`.
  `TEST_DATABASE_URL` is an admin connection; each test class gets a fresh
  database owned by a plain role and drops it afterwards. Without it the
  Postgres tests skip, unless `FINANCE_SYNC_REQUIRE_PG=1` (CI) makes that a
  failure.
  - `test_migrations.py`: idempotent, concurrent runs apply once (advisory
    lock), the app role owns everything, a newer schema is refused.
  - `test_token_durability.py`: the sync is SIGKILLed right after the token
    refresh, and after a mid-run refresh on a 401; the new token is in
    Postgres. Also retries, an open transaction, a read-only server.
  - `test_sync_state_equivalence.py`: v0.1.3's sync (`tests/legacy/`, a verbatim
    copy) and this one, side by side on the same synthetic data over several
    runs: same Firefly calls, counts, exit codes and saved state, halts
    included.
  - `test_amazon_db_parity.py`: v0.1.3's amazon code on SQLite and this one on
    Postgres run the same scrape, match, classify and enrich pipeline; every
    result, Firefly write, table and query helper must match.
  - `test_import_export.py`: the round trip (files, import, export, compare),
    refusal without `--replace`, verification failing on tampered data, format
    checks, no values in the output. `test_selfcheck.py`: pass and fail.
  - `test_drift_alert.py` and `test_refresh_alerts.py` stand up a local stub
    HTTP server for Alertmanager; nothing real is called.
  - Local only, skipped otherwise: `test_rules_equivalence.py` (with
    `ORIGINAL_AMAZON_DIR`, the old host code, and `AMAZON_RULES_FILE`: the rules
    reproduce the old hard-coded rules and results exactly) and
    `test_real_state_equivalence.py` (with `REAL_STATE_JSON_DIR`,
    `REAL_STATE_AMAZON_DB`, `REAL_STATE_RULES`: copies of the real state go
    through import and export into a throwaway Postgres and come back
    identical). Both print counts and hashes only.
- `bin/image-test IMAGE`: the image tests CI runs before any push (smoke
  tests, the unit tests against `$TEST_POSTGRES_URL`, the data-file guard).
- `bin/privacy-check` comes from app-repo-template (same matching as tnwks-ops);
  the term list is the `PRIVACY_TERMS` Actions secret, synced from
  tnwks-ops (`task privacy:sync`).

## Workflow

This repo follows the app-repo standard in
[iT3E/app-repo-template](https://github.com/iT3E/app-repo-template), with
CI from [iT3E/github-workflows](https://github.com/iT3E/github-workflows);
`AGENTS.md` has the short version.

- Changes go through PRs, never straight to `main`. Merge only when every
  check is green (`gh-merge-safe.sh <pr> iT3E/tnwks-finance-sync`).
- `task precommit:init` installs the hooks: betterleaks and the privacy
  denylist (staged files, git identity, commit message). ruff format is a
  manual hook (`task format -- FILES`) until the tree is formatted.
- Each PR adds a Changie fragment (`changie new`) or carries the
  `skip-changelog` label. Merging fragments cuts a release (`vX.Y.Z` tag,
  GitHub Release, image `:X.Y.Z`); `main` itself pushes no image.
- Renovate keeps Python packages, the base image (pinned by digest),
  Actions and hooks current. Patch, digest and non-0.x minor updates merge
  themselves once CI is green; majors and Python image minors wait for
  review. Template releases arrive as their own `renovate/template` PRs.
