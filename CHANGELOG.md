# Changelog

Notable changes to this repository, newest first. Each PR adds a Changie
fragment under `.changes/unreleased/`; merging to `main` releases them.

## v0.3.0 - 2026-12-30

### Changed

* Dependency updates: psycopg, and a pinned Dockerfile syntax image

## v0.2.17 - 2026-12-28

### Fixed

* Dependency updates: feat(python): update urllib3 to 2.8.1 (#45)

## v0.2.16 - 2026-12-28

### Fixed

* Dependency updates: fix(python): update python-dotenv to 1.2.5 (#44)

## v0.2.15 - 2026-12-28

### Fixed

* Dependency updates: chore(container): update image python to df5f432 (#43)

## v0.2.14 - 2026-12-22

### Fixed

* Dependency updates: feat(python): update typing_extensions to 4.16.0 (#42)

## v0.2.13 - 2026-12-21

### Fixed

* Dependency updates: feat(python): update soupsieve to 2.10 (#41)

## v0.2.12 - 2026-12-21

### Fixed

* Dependency updates: feat(python): update pyotp to 2.12.5 (#40)

## v0.2.11 - 2026-12-21

### Fixed

* Dependency updates: chore(container): update image python to d348349 (#39)

## v0.2.10 - 2026-12-16

### Fixed

* Dependency updates: feat(python): update beautifulsoup4 to 4.15.0 (#19)

## v0.2.9 - 2026-12-16

### Fixed

* Dependency updates: feat(python): update certifi to 2026.11.20 (#20)

## v0.2.8 - 2026-12-15

### Fixed

* Dependency updates: feat(python): update charset-normalizer to 3.5.3 (#21)

## v0.2.7 - 2026-12-15

### Fixed

* Dependency updates: fix(python): update pyyaml to 6.0.5 (#23)

## v0.2.6 - 2026-12-15

### Fixed

* Dependency updates: feat(python): update click to 8.5.1 (#22)

## v0.2.5 - 2026-12-14

### Fixed

* Dependency updates: feat(python): update idna to 3.22 (#31)

## v0.2.4 - 2026-12-07

### Fixed

* Dependency updates: chore(container): update image python to 5b5fe80 (#26)

## v0.2.3 - 2026-11-09

### Fixed

* Dependency updates: feat(python): update amazon-orders to 4.12.0 (#17)

## v0.2.2 - 2026-11-09

### Fixed

* Dependency updates: fix(python): update python-dotenv to 1.2.4 (#14)

## v0.2.1 - 2026-11-09

### Fixed

* Dependency updates: chore(container): update image python to 5e2bdb1 (#11)

## v0.2.0 - 2026-11-03

### Changed

* All state moved from files and SQLite to Postgres (`DATABASE_URL`, psycopg 3): the Simplifi token (committed right after every refresh), the sync state, both maps, the Amazon db, the rules and the cookie jar, with schema migrations in code under an advisory lock and one sync at a time. No state files and no volume for the jobs. New `import-state` and `export-state` move state between the v0.1.3 files and Postgres with per-table count and hash checks; `selfcheck` checks Postgres (`--files` for the old files); `amazon rules-load` and `rules-dump` edit the rules.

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
