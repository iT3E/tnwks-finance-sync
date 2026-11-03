#!/usr/bin/env bash
# Container entrypoint for the finance sync jobs. Logs go to stdout/stderr;
# the exit code is non-zero when the job fails.
set -euo pipefail

APP_DIR="/app"
PY="python3"

usage() {
  cat <<'EOF'
usage: <image> COMMAND [ARGS...]

Commands:
  sync [ARGS...]         Simplifi to Firefly III sync: sync_bridge.py --refresh ARGS...
                         (run "sync --help" for the sync options)
  amazon-enrich          Amazon order enrichment: scrape (last 30 days, full details),
                         match, classify, enrich --commit
  selfcheck [--job JOB] [--files]
                         Check env, the Postgres state and Firefly connectivity
                         (--files: the v0.1.3 state files under STATE_DIR instead).
                         Never calls Simplifi or Amazon. Run "selfcheck --help".
  import-state [--replace] [--verify-only]
                         Load the v0.1.3 state files from STATE_DIR into Postgres in
                         one transaction and verify counts and hashes per table.
  export-state [--replace]
                         Write the Postgres state back to the v0.1.3 state files in
                         STATE_DIR (rollback) and verify them.
  amazon [ARGS...]       Run the amazon CLI (main.py) directly, e.g. "amazon status",
                         "amazon rules-load FILE"

State lives in Postgres (DATABASE_URL). See README.md for the env contract.
EOF
}

amazon_enrich_usage() {
  cat <<'EOF'
usage: <image> amazon-enrich

Runs the weekly Amazon enrichment pipeline, stopping at the first failing step:
  main.py scrape --time-filter last30 --full-details
  main.py match
  main.py classify
  main.py enrich --commit

Takes no arguments. Needs AMAZON_USERNAME, AMAZON_PASSWORD, AMAZON_OTP_SECRET_KEY,
FIREFLY_TOKEN (or FIREFLY_TOKEN_FILE) and DATABASE_URL. Classification rules
come from Postgres (amazon.rules, see "amazon rules-load"); without them
nothing is classified by keyword.
Exits with the failing step's exit code.
EOF
}

amazon_enrich() {
  local main="${APP_DIR}/amazon/main.py" rc=0
  echo "=== Amazon enrich started: $(date -Iseconds) ==="
  "$PY" "$main" scrape --time-filter last30 --full-details \
    && "$PY" "$main" match \
    && "$PY" "$main" classify \
    && "$PY" "$main" enrich --commit \
    || rc=$?
  if [ "$rc" -eq 0 ]; then
    echo "=== Amazon enrich completed: $(date -Iseconds) ==="
  else
    echo "=== Amazon enrich FAILED (exit $rc): $(date -Iseconds) ===" >&2
  fi
  return "$rc"
}

cmd="${1:-}"
[ "$#" -gt 0 ] && shift

case "$cmd" in
  sync)
    exec "$PY" "${APP_DIR}/sync_bridge.py" --refresh "$@"
    ;;
  amazon-enrich)
    case "${1:-}" in
      -h|--help) amazon_enrich_usage; exit 0 ;;
      "") ;;
      *) echo "amazon-enrich takes no arguments" >&2; amazon_enrich_usage >&2; exit 2 ;;
    esac
    amazon_enrich
    ;;
  selfcheck)
    exec "$PY" "${APP_DIR}/selfcheck.py" "$@"
    ;;
  import-state)
    exec "$PY" "${APP_DIR}/statefiles.py" import "$@"
    ;;
  export-state)
    exec "$PY" "${APP_DIR}/statefiles.py" export "$@"
    ;;
  amazon)
    exec "$PY" "${APP_DIR}/amazon/main.py" "$@"
    ;;
  ""|-h|--help|help)
    usage
    ;;
  *)
    echo "unknown command: $cmd" >&2
    usage >&2
    exit 2
    ;;
esac
