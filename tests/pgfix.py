"""PostgreSQL test support: SCREENER_TEST_PG_DSN only, one throwaway schema per test, dropped after. Skips when unset.
Never creates a database and never reads any other DSN."""
import os
import uuid

import pytest

ENV = "SCREENER_TEST_PG_DSN"


@pytest.fixture
def pg():
    dsn = os.environ.get(ENV)
    if not dsn:
        pytest.skip(f"{ENV} is not set")
    import psycopg
    from psycopg import sql
    schema = "screener_t_" + uuid.uuid4().hex[:12]
    conn = psycopg.connect(dsn, autocommit=True, connect_timeout=10)
    conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    conn.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
    try:
        yield conn
    finally:
        conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
        conn.close()
