# Changelog

Notable changes to this repository, newest first. Each PR adds a Changie
fragment under `.changes/unreleased/`; merging to `main` releases them.

## v0.1.3 - 2026-11-02

### Added

* sync: broken bank connections and refresh wait timeouts are pushed to Alertmanager too (`FinanceBankConnectionBroken`, one alert per account), on the drift alert's path.

## v0.1.2 - 2026-11-02

### Added

* sync: reconciliation drift of $100 or more is pushed to Alertmanager as `FinanceReconciliationDrift` when `ALERTMANAGER_URL` is set (counts only by default, `DRIFT_ALERT_DETAIL=names` adds account names).

## v0.1.1 - 2026-11-02

### Fixed

* Household rules (Amazon keyword and match rules, the LLM fallback category) moved out of the image into `amazon_rules.json` in `STATE_DIR` (`AMAZON_RULES_FILE`). The Amazon login is no longer logged, and the jobs exit non-zero on real failures.

## v0.1.0 - 2026-11-02

### Added

* Container image for the two finance jobs that feed Firefly III: `sync` (Simplifi to Firefly III, daily) and `amazon-enrich` (Amazon order enrichment, weekly), plus `selfcheck`. Code only; state, credentials and household data come from `STATE_DIR` and env.
