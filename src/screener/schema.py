"""The database schema: DDL of screener.md section 5, `ensure_schema`, append-only triggers.

No migration framework (siblings have none): `CREATE ... IF NOT EXISTS` plus one `schema_version` row. Table names are
unqualified, so a caller chooses the schema with search_path (the tests use a throwaway schema per test).
"""
from __future__ import annotations

SCHEMA_VERSION = 1
APPEND_ONLY = ("profiles", "profile_activations", "settings_history", "ideas", "grades", "token_audit")
TABLES = ("profiles", "profile_activations", "settings", "settings_history", "runs", "eod_marks", "ideas", "grades",
          "drops", "outbox", "outbox_counters", "tokens", "token_audit", "ticker_requests", "schema_version")
LOCK_KEY = (0x53435245, 0x5343484D)       # serialises concurrent ensure_schema calls (transaction-scoped)

DDL = """
CREATE TABLE IF NOT EXISTS profiles (
  name        text        NOT NULL,
  version     integer     NOT NULL,
  hash        char(64)    PRIMARY KEY,
  body        jsonb       NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now(),
  UNIQUE (name, version)
);
CREATE TABLE IF NOT EXISTS profile_activations (
  id          bigserial   PRIMARY KEY,
  hash        char(64)    NOT NULL REFERENCES profiles(hash),
  activated_at timestamptz NOT NULL DEFAULT now(),
  actor       text        NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (key text PRIMARY KEY, value text NOT NULL, updated_at timestamptz NOT NULL);
CREATE TABLE IF NOT EXISTS settings_history (id bigserial PRIMARY KEY, at timestamptz NOT NULL, key text NOT NULL,
                               old text, new text, actor text NOT NULL, reason text);

CREATE TABLE IF NOT EXISTS runs (
  run_id           bigserial   PRIMARY KEY,
  kind             text        NOT NULL CHECK (kind IN ('screen','grade','drop')),
  profile_hash     char(64)    NOT NULL REFERENCES profiles(hash),
  as_of            date        NOT NULL,
  started_at       timestamptz NOT NULL,
  finished_at      timestamptz,
  complete         boolean     NOT NULL DEFAULT false,
  symbols_expected integer     NOT NULL DEFAULT 0,
  symbols_read     integer     NOT NULL DEFAULT 0,
  error            text,
  bars_as_of       timestamptz,
  skipped          jsonb       NOT NULL DEFAULT '[]'
);
CREATE UNIQUE INDEX IF NOT EXISTS runs_one_complete ON runs (kind, profile_hash, as_of) WHERE complete AND kind IN ('screen','grade');

CREATE TABLE IF NOT EXISTS eod_marks (
  as_of              date        PRIMARY KEY,
  state              text        NOT NULL CHECK (state IN ('waiting','closed','missed')),
  symbols_with_bar   integer     NOT NULL,
  universe_size      integer     NOT NULL,
  last_checked_at    timestamptz NOT NULL,
  closed_at          timestamptz
);

CREATE TABLE IF NOT EXISTS ideas (
  seq             bigserial    UNIQUE,
  idea_id         text         PRIMARY KEY,
  as_of           date         NOT NULL,
  ticker          text         NOT NULL,
  asset_class     text         NOT NULL CHECK (asset_class IN ('STOCK','ETF')),
  horizon_class   text         NOT NULL CHECK (horizon_class IN ('SWING','LONG_TERM','DAY/SHORT')),
  strategy        text         NOT NULL,
  profile_hash    char(64)     NOT NULL REFERENCES profiles(hash),
  reference_price numeric(18,6) NOT NULL,
  snapshot        jsonb        NOT NULL,
  run_id          bigint       NOT NULL REFERENCES runs(run_id),
  created_at      timestamptz  NOT NULL DEFAULT now(),
  UNIQUE (as_of, ticker, strategy, profile_hash)
);
CREATE INDEX IF NOT EXISTS ideas_asof ON ideas (as_of, seq);

CREATE TABLE IF NOT EXISTS grades (
  seq                  bigserial    UNIQUE,
  idea_id              text         NOT NULL REFERENCES ideas(idea_id),
  horizon_days         integer      NOT NULL,
  as_of_end            date         NOT NULL,
  return_pct           numeric(14,4) NOT NULL,
  benchmark_ticker     text         NOT NULL,
  benchmark_return_pct numeric(14,4) NOT NULL,
  excess_pct           numeric(14,4) NOT NULL,
  mfe_pct              numeric(14,4) NOT NULL,
  mae_pct              numeric(14,4) NOT NULL,
  graded_at            timestamptz  NOT NULL DEFAULT now(),
  run_id               bigint       NOT NULL REFERENCES runs(run_id),
  PRIMARY KEY (idea_id, horizon_days)
);

CREATE TABLE IF NOT EXISTS drops (
  ticker      text        NOT NULL,
  date        date        NOT NULL,
  level       integer     NOT NULL,
  price       numeric(18,6) NOT NULL,
  prev_close  numeric(18,6) NOT NULL,
  change_bp   integer     NOT NULL,
  quote_ts    text        NOT NULL,
  event_id    bigint,
  run_id      bigint      REFERENCES runs(run_id),
  PRIMARY KEY (ticker, date, level)
);

CREATE TABLE IF NOT EXISTS outbox (
  id        bigserial   PRIMARY KEY,
  kind      text        NOT NULL,
  subject   text        NOT NULL,
  ref       text        NOT NULL,
  event_time timestamptz NOT NULL,
  payload   jsonb       NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (kind, ref, subject)
);

CREATE TABLE IF NOT EXISTS outbox_counters (
  name text PRIMARY KEY,
  n    bigint NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS tokens (id char(16) PRIMARY KEY, name text UNIQUE NOT NULL, scopes text NOT NULL,
                     secret_sha256 char(64) NOT NULL, prev_sha256 char(64), prev_valid_until timestamptz,
                     created_at timestamptz NOT NULL, expires_at timestamptz NOT NULL, revoked_at timestamptz);
CREATE TABLE IF NOT EXISTS token_audit (id bigserial PRIMARY KEY, at timestamptz NOT NULL, token_id char(16),
                          action text NOT NULL, endpoint text, status integer);

CREATE TABLE IF NOT EXISTS ticker_requests (
  symbol            text        PRIMARY KEY,
  state             text        NOT NULL CHECK (state IN ('pending','covered','rejected','expired')),
  reason            text,
  first_requested_on date       NOT NULL,
  count             integer     NOT NULL DEFAULT 1,
  decided_on        date
);

CREATE TABLE IF NOT EXISTS schema_version (version integer PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now());
"""

TRIGGER_FUNCTION = """
CREATE OR REPLACE FUNCTION screener_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION '% is append-only', TG_TABLE_NAME;
END;
$$;
"""


def trigger_name(table: str) -> str:
    return f"{table}_append_only"


def trigger_ddl(table: str) -> str:
    return (f"CREATE OR REPLACE TRIGGER {trigger_name(table)} BEFORE UPDATE OR DELETE ON {table} "
            f"FOR EACH ROW EXECUTE FUNCTION screener_append_only();")


def truncate_trigger_ddl(table: str) -> str:
    """TRUNCATE does not fire row triggers, so each append-only table also gets a statement-level one."""
    return (f"CREATE OR REPLACE TRIGGER {trigger_name(table)}_truncate BEFORE TRUNCATE ON {table} "
            f"FOR EACH STATEMENT EXECUTE FUNCTION screener_append_only();")


def full_sql() -> str:
    return DDL + TRIGGER_FUNCTION + "\n".join(trigger_ddl(t) + "\n" + truncate_trigger_ddl(t) for t in APPEND_ONLY)


def ensure_schema(conn) -> None:
    """Create what is missing (idempotent; concurrent callers take turns) and record the schema version.
    `conn` is a psycopg connection whose search_path names the target schema."""
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s, %s)", LOCK_KEY)
        conn.execute(full_sql())
        conn.execute("INSERT INTO schema_version (version) VALUES (%s) ON CONFLICT DO NOTHING", (SCHEMA_VERSION,))
