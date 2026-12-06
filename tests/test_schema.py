"""Offline checks of the DDL text against screener.md section 5, plus PG-backed behaviour (skipped without a test DSN)."""
import re

import pytest

from pgfix import pg  # noqa: F401
from screener import schema

SQL = schema.full_sql()

COLUMNS = {
    "profiles": "name version hash body created_at",
    "profile_activations": "id hash activated_at actor",
    "settings": "key value updated_at",
    "settings_history": "id at key old new actor reason",
    "runs": "run_id kind profile_hash as_of started_at finished_at complete symbols_expected symbols_read error bars_as_of skipped",
    "eod_marks": "as_of state symbols_with_bar universe_size last_checked_at closed_at",
    "ideas": "seq idea_id as_of ticker asset_class horizon_class strategy profile_hash reference_price snapshot run_id created_at",
    "grades": "seq idea_id horizon_days as_of_end return_pct benchmark_ticker benchmark_return_pct excess_pct mfe_pct mae_pct graded_at run_id",
    "drops": "ticker date level price prev_close change_bp quote_ts event_id run_id",
    "outbox": "id kind subject ref event_time payload created_at",
    "outbox_counters": "name n",
    "tokens": "id name scopes secret_sha256 prev_sha256 prev_valid_until created_at expires_at revoked_at",
    "token_audit": "id at token_id action endpoint status",
    "ticker_requests": "symbol state reason first_requested_on count decided_on",
    "schema_version": "version applied_at",
}


def table_body(name):
    m = re.search(rf"CREATE TABLE IF NOT EXISTS {name} \((.*?)\n?\);", schema.DDL, re.S)
    assert m, name
    return m.group(1)


@pytest.mark.parametrize("table", sorted(COLUMNS))
def test_table_and_columns_present(table):
    body = table_body(table)
    for col in COLUMNS[table].split():
        assert re.search(rf"(^|[\s(,]){col}\s+(bigserial|text|integer|char|jsonb|date|timestamptz|boolean|numeric|bigint)", body), (table, col)


def test_every_table_is_listed():
    assert set(COLUMNS) == set(schema.TABLES)
    assert len(re.findall(r"CREATE TABLE IF NOT EXISTS", schema.DDL)) == len(schema.TABLES)


def test_no_bare_create_table():
    assert not re.search(r"CREATE TABLE (?!IF NOT EXISTS)", SQL)
    assert not re.search(r"CREATE (UNIQUE )?INDEX (?!IF NOT EXISTS)", SQL)


def test_keys_and_constraints_of_the_spec():
    assert "hash        char(64)    PRIMARY KEY" in schema.DDL
    assert "UNIQUE (name, version)" in schema.DDL
    assert "UNIQUE (as_of, ticker, strategy, profile_hash)" in schema.DDL
    assert "PRIMARY KEY (idea_id, horizon_days)" in schema.DDL
    assert "PRIMARY KEY (ticker, date, level)" in schema.DDL
    assert "UNIQUE (kind, ref, subject)" in schema.DDL
    assert "WHERE complete AND kind IN ('screen','grade')" in schema.DDL
    assert "CHECK (kind IN ('screen','grade','drop'))" in schema.DDL
    assert "CHECK (state IN ('waiting','closed','missed'))" in schema.DDL
    assert "CHECK (state IN ('pending','covered','rejected','expired'))" in schema.DDL


def test_append_only_triggers_named_by_the_spec():
    assert set(schema.APPEND_ONLY) == {"profiles", "profile_activations", "settings_history", "ideas", "grades", "token_audit"}
    for t in schema.APPEND_ONLY:
        ddl = schema.trigger_ddl(t)
        assert f"BEFORE UPDATE OR DELETE ON {t}" in ddl and "screener_append_only" in ddl
        assert ddl in SQL
    for t in ("runs", "eod_marks", "outbox", "drops", "ticker_requests", "settings", "tokens"):
        assert f"ON {t} " not in schema.TRIGGER_FUNCTION + "".join(schema.trigger_ddl(x) for x in schema.APPEND_ONLY)


def test_no_float_columns():
    assert not re.search(r"\b(real|double precision|float)", SQL, re.I)


# ---- PostgreSQL-backed (skipped without SCREENER_TEST_PG_DSN) -------------------------------------------------
H = "a" * 64


def test_ensure_schema_idempotent_and_versioned(pg):
    schema.ensure_schema(pg)
    schema.ensure_schema(pg)
    assert pg.execute("SELECT version FROM schema_version").fetchall() == [(schema.SCHEMA_VERSION,)]
    names = {r[0] for r in pg.execute("SELECT tablename FROM pg_tables WHERE schemaname = current_schema()")}
    assert set(schema.TABLES) <= names


def test_append_only_refuses_update_and_delete(pg):
    import psycopg
    schema.ensure_schema(pg)
    pg.execute("INSERT INTO profiles (name, version, hash, body) VALUES ('p', 1, %s, '{}')", (H,))
    pg.execute("INSERT INTO profile_activations (hash, actor) VALUES (%s, 'user:cli')", (H,))
    pg.execute("INSERT INTO settings_history (at, key, new, actor) VALUES (now(), 'k', 'v', 'user:cli')")
    pg.execute("INSERT INTO token_audit (at, action) VALUES (now(), 'x')")
    for table, upd in (("profiles", "SET name = 'q'"), ("profile_activations", "SET actor = 'q'"),
                       ("settings_history", "SET key = 'q'"), ("token_audit", "SET action = 'q'")):
        with pytest.raises(psycopg.Error, match="append-only"):
            pg.execute(f"UPDATE {table} {upd}")
        with pytest.raises(psycopg.Error, match="append-only"):
            pg.execute(f"DELETE FROM {table}")


def test_ideas_and_grades_append_only(pg):
    import psycopg
    schema.ensure_schema(pg)
    pg.execute("INSERT INTO profiles (name, version, hash, body) VALUES ('p', 1, %s, '{}')", (H,))
    rid = pg.execute("INSERT INTO runs (kind, profile_hash, as_of, started_at) VALUES ('screen', %s, '2026-01-02', now()) RETURNING run_id", (H,)).fetchone()[0]
    pg.execute("INSERT INTO ideas (idea_id, as_of, ticker, asset_class, horizon_class, strategy, profile_hash, reference_price, snapshot, run_id) "
               "VALUES ('i_1', '2026-01-02', 'AAA', 'STOCK', 'SWING', 's', %s, 1.5, '{}', %s)", (H, rid))
    pg.execute("INSERT INTO grades (idea_id, horizon_days, as_of_end, return_pct, benchmark_ticker, benchmark_return_pct, excess_pct, mfe_pct, mae_pct, run_id) "
               "VALUES ('i_1', 5, '2026-01-09', 1, 'SPY', 1, 0, 1, 0, %s)", (rid,))
    for table in ("ideas", "grades"):
        with pytest.raises(psycopg.Error, match="append-only"):
            pg.execute(f"DELETE FROM {table}")
    with pytest.raises(psycopg.Error, match="append-only"):
        pg.execute("UPDATE ideas SET ticker = 'BBB'")
    pg.execute("UPDATE runs SET complete = true, finished_at = now()")      # runs are not append-only


def test_append_only_refuses_truncate(pg):
    """TRUNCATE skips row triggers: every append-only table needs a statement-level trigger too."""
    import psycopg
    schema.ensure_schema(pg)
    pg.execute("INSERT INTO settings_history (at, key, new, actor) VALUES (now(), 'k', 'v', 'user:cli')")
    pg.execute("INSERT INTO token_audit (at, action) VALUES (now(), 'x')")
    for table in schema.APPEND_ONLY:
        with pytest.raises(psycopg.Error, match="append-only"):
            pg.execute(f"TRUNCATE {table} CASCADE")
    assert pg.execute("SELECT count(*) FROM token_audit").fetchone()[0] == 1
    assert pg.execute("SELECT count(*) FROM settings_history").fetchone()[0] == 1
