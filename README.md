# Screener (S5)

The Finn Server's end-of-day decision, deterministic
screening, shared ideas, grading and drop detection (port 8705).
Design: `Blueprints/docs/server/screener.md`, bound by `design.md`
v2.1 section 4.6 S5. **Status: built.** `screener run`, `grade` and
`drop` (each `--dry-run`), the read-only REST daemon (`serve`,
loopback 127.0.0.1:8705), the PostgreSQL store (psycopg 3, the
`screener` schema, append-only triggers). Tokens:
`tokens create|rotate|revoke|list|audit` (prefix `sc`, scopes `read`/
`request`). The event outbox is drained at the end of each job, along
with the DataFeeder client and the owner read/queue commands (`runs`,
`ideas`, `requests`, `coverage`); all of this is implemented.
Installers: `install.sh`, `setup.sh`, `deploy/systemd/` templates and
`scripts/create_pg_role.sql`. The pure parts (event contracts, the
profile validator and hash, the snapshot functions) are tested
offline; the store and jobs are tested against a throwaway PostgreSQL
via `SCREENER_TEST_PG_DSN` (331 passed / 33 skipped when set; they
skip otherwise). Ran live on the real macOS Mode C install: the
daemon came up on 8705 and `finndaemon check` passed (`Screener has
no active profile`, as expected); with no profile set it made no
ideas.

Siblings (own repos, same conventions): DataFeeder (8703), NewsFeeder (8701), EventHub (8704), Registrar-Hub (8707), Desk (8706), under `~/FinnancialDaemon/`.

## Install

```
./install.sh --with-tests      # .venv from requirements.lock (exact pins, flat pip freeze), editable install; --dry-run lists the steps
./setup.sh                     # creates the data home and secrets/ (mode 700), PRINTS the commands for the DSN, tokens, settings, profile
.venv/bin/pytest               # offline; PostgreSQL tests need SCREENER_TEST_PG_DSN and skip without it
```

Python 3.12, no sudo, nothing started. `setup.sh` never writes a secret and never sets a setting, profile or schedule: those are the owner's. `scripts/create_pg_role.sql` makes the least-privilege role and database `screener` (run by a DBA or by InfraSetup's server profile with `--include screener`); the connection string then goes in `<home>/secrets/pg.dsn`, mode 600.

## Operations (systemd, Ubuntu)

Templates in `deploy/systemd/` (InfraSetup fills `@USER@`, `@FINDAEMON_HOME@`, `@CODE_DIR@` and installs them):

| Unit | What | Started by |
| :--- | :--- | :--- |
| `findaemon-screener.service` | `screener serve`, read-only REST on 127.0.0.1:8705, loopback-only network | `findaemon.target` |
| `findaemon-screener-run.service` / `.timer` | `screener run` (end-of-day decision, then screen) | its timer or by hand |
| `findaemon-screener-grade.service` / `.timer` | `screener grade` | its timer or by hand |
| `findaemon-screener-drop.service` / `.timer` | `screener drop` | its timer or by hand |

**No schedule is shipped.** The timer templates hold the placeholders `@SCREENER_RUN_CALENDAR@`, `@SCREENER_GRADE_CALENDAR@` and `@SCREENER_DROP_CALENDAR@` (systemd `OnCalendar`, see `man systemd.time`); InfraSetup installs a timer only when the owner passes that calendar. Job exit codes: 0 done, 3 waiting or dependency down (the unit treats it as success, the next timer retries), 4 profile or settings unset (nothing happens until the owner sets them). Logs: `journalctl -u findaemon-screener -f`. Daemon check: `curl -s http://127.0.0.1:8705/v1/health`.

Not verified: no unit was run under systemd, and no install ran on a Linux host.
