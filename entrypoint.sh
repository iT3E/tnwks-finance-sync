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
  selfcheck [--job JOB]  Check env, STATE_DIR, state files and Firefly connectivity.
                         Never calls Simplifi or Amazon. Run "selfcheck --help".
  amazon [ARGS...]       Run the amazon CLI (main.py) directly, e.g. "amazon status"

State lives under STATE_DIR (default /state). See README.md for the env contract.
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
FIREFLY_TOKEN (or FIREFLY_TOKEN_FILE) and a writable STATE_DIR. Classification
rules come from STATE_DIR/amazon_rules.json (or AMAZON_RULES_FILE); without it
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
