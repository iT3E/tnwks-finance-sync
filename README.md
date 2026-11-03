# tnwks-finance-sync

Container image for two finance jobs that feed Firefly III:

- `sync`: Simplifi to Firefly III daily sync (`sync_bridge.py --refresh`). Triggers a
  bank refresh, waits for it, syncs categories, accounts and transactions, then
  reconciles balances. Drift at or above $100 is logged as `ALERT drift ...`.
- `amazon-enrich`: weekly Amazon order enrichment (`amazon/main.py`): scrape the
  last 30 days with full details, match to Firefly transactions, classify items,
  write categories and notes back (`enrich --commit`). Plain HTTP plus TOTP via the
  `amazon-orders` library, no browser.

Image: `ghcr.io/it3e/tnwks-finance-sync:<version>` (also `:sha-<short>`), built and
pushed by CI on a `v*` tag. Runs as uid/gid 1000.

This repo holds code only. State and credentials never go in git or the image
(`.dockerignore` denies everything except the files the Dockerfile copies, and CI
fails the build if the image contains a state or secret file).

## Commands

```
docker run --rm IMAGE --help
docker run --rm IMAGE sync [--refresh-timeout N ...]   # sync_bridge.py --refresh ARGS
docker run --rm IMAGE amazon-enrich                    # scrape, match, classify, enrich --commit
docker run --rm IMAGE selfcheck [--job all|sync|amazon-enrich]
docker run --rm IMAGE amazon status                    # the amazon CLI directly (debugging)
```

Logs go to stdout. Each command exits non-zero on failure.

`selfcheck` checks that the required env is set (names only, values are never
printed), that `STATE_DIR` is writable, that the state files exist (it reports
missing ones and never creates them) and that Firefly answers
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
| `LOG_LEVEL` | no, default `INFO` | amazon job log level. |
| `TZ` | no, default `America/Los_Angeles` | Local dates (today's date, future-dated skips). |

Per-file overrides (default under `STATE_DIR`): `SIMPLIFI_TOKEN_FILE`,
`SYNC_STATE_FILE`, `ACCOUNT_MAP_FILE`, `CATEGORY_MAP_FILE`, `AMAZON_DB_PATH`,
`AMAZON_OUTPUT_DIR`, `AMAZONORDERS_CONFIG_DIR`.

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

Only one copy of the sync may ever run against a given Simplifi token: two runs
racing the refresh would leave one holding a dead refresh token.

## Development

- Dependencies: `amazon/requirements.txt` (top level) and `constraints.txt` (full
  frozen set). `amazoncaptcha` caps Pillow below 9.6, which has no cp312 wheel, so
  the Dockerfile builds wheels in a separate stage.
- `bin/image-data-guard IMAGE` fails if the image has `*.db`, `*.sqlite*`, `.env`,
  `*token*.json`, `account_map.json`, `category_map.json` or `sync_state.json`
  outside site-packages.
- `bin/privacy-check` is a copy of the tnwks-ops script; the term list is the
  `PRIVACY_TERMS` Actions secret, synced from tnwks-ops.
