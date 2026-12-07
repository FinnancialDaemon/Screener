# Screener

Server component S5 (port 8705): decides when the market day is complete, screens the `universe` list with an owner-set, versioned, hashed profile (deterministic, no model), stores shared ideas with a frozen quantitative snapshot, grades every idea it stored, detects drops on `priority`, and serves it read-only. **Status 2026-12-06 (branch `build-pure-core`, head after `82c90aa`, not merged, no git remote; 312 tests with PostgreSQL, 282 without): built: config, PostgreSQL layer with append-only and TRUNCATE triggers, profile and config CLI (the profile requires `pipelines.<p>.universe_list`, GAP-19, which changes the profile hash), DataFeeder and EventHub clients, `run` (with `--allow-reprofile`, GAP-27), `grade`, `drop`, `coverage` (owner numbers from settings), outbox, tokens (create, list, revoke, rotate, audit), REST, daemon, `doctor` (exit 0 ok, 3 database or DataFeeder unreachable, 1 other: proposed, owner to confirm), `runs list`, `ideas show`, `requests list|show|reject`, event `ticker_status`, install.sh, setup.sh, systemd. Not built: `runs prune`, `requests.allowed_types`, REST coverage route, NewsFeeder-based filters, `drops.event_id` stays unfillable; the failed-token lockout number is unset. Smoke 2026-12-06: ran on a throwaway PostgreSQL with a fake DataFeeder and EventHub; the live DataFeeder (8703) was not exercised beyond health; `drop` untested.** Design: `~/FinnancialDaemon/Blueprints/docs/server/screener.md` (read it first; its pseudocode is normative for tests). Blueprint: `~/FinnancialDaemon/design.md` v2.0, section 4.6 S5. If a doc and the code disagree, the code wins and the doc gets fixed, except the Blueprint, which always wins: stop and report.

Siblings (own repos, same conventions): DataFeeder, NewsFeeder, EventHub, Registrar, InfraSetup, under `~/FinnancialDaemon/`. The Screener reaches them over REST only and never imports them.

## Layout
`src/screener/`: `errors.py`, `clock.py`, `events.py` (the four event kinds and EventHub's payload rules), `profile.py` (validator and hash), `snapshot.py` (closed snapshot keys, derived fields, filters; pure). `config` (home, instance, ports 8705/8805, mode checks), `dbconfig` + `pgdb` (DSN from `secrets/pg.dsn`, job advisory locks), `schema` (DDL, append-only triggers), `settings`, `store` (profiles, activations, settings + history), `cli` (`profile`, `config`; `run|grade|drop` gate only, exit 4 without a profile). Later: `api`, `auth`, `daemon`, jobs. PG tests read `SCREENER_TEST_PG_DSN` (skip when unset). `tests/`: pytest, offline.

## Rules (do not weaken without asking)
- **Standalone:** import nothing from DataFeeder, NewsFeeder, EventHub, Analysts, Registrar or the trading system (a test enforces it); open no database but its own.
- **No model, no user, no thesis:** deterministic code only; it knows no user, position, thesis or plan.
- **No defaults for politics:** screening rules, thresholds, levels and schedules are the owner's, set only at the local CLI. With no active profile `run`, `grade` and `drop` do nothing and exit 4 saying so.
- **Money and percent arithmetic in `Decimal`**, `ROUND_HALF_EVEN`; the profile validator rejects floats; event payloads hold strings, ints and bools only, at most 16 keys, strings at most 512 characters.
- **Atomic runs:** a run that cannot read everything records `complete=false` and publishes nothing.
- Secrets stay outside the repo; tokens only from mode-600 files, never in argv or logs; dependencies pinned, ask before adding one; every change ships with tests (failing first, no network).

## Environment
Python 3.12, always in `.venv`. Data lives outside the repo: `SCREENER_HOME` (default `$FINDAEMON_HOME/screener`, else `~/.screener`). Run tests with `.venv/bin/pytest`.

## Working style
Short, decision-oriented answers with a recommended option; say what was not verified. Do not commit or push unless asked.
