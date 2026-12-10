"""DSN handling and job locks."""
import os

import pytest

from pgfix import pg  # noqa: F401
from screener import config, dbconfig, pgdb
from screener.errors import ConfigError, DatabaseError, JobBusy

DSN = "postgresql://screener:s3cretpw@db.example:5432/screener"


def inst(tmp_path):
    return config.get_instance(None, tmp_path)


def write_dsn(tmp_path, text=DSN + "\n", mode=0o600):
    i = inst(tmp_path)
    i.secrets_dir.mkdir(parents=True, exist_ok=True)
    i.pg_dsn_file.write_text(text)
    os.chmod(i.pg_dsn_file, mode)
    return i


def test_load_dsn_ok(tmp_path):
    assert dbconfig.load_dsn(write_dsn(tmp_path)) == DSN


def test_load_dsn_requires_mode_600_and_never_echoes(tmp_path):
    i = write_dsn(tmp_path, mode=0o644)
    with pytest.raises(ConfigError) as e:
        dbconfig.load_dsn(i)
    assert "s3cretpw" not in str(e.value) and "mode 600" in str(e.value)


def test_load_dsn_missing_and_bad(tmp_path):
    with pytest.raises(ConfigError, match="pg.dsn"):
        dbconfig.load_dsn(inst(tmp_path))
    i = write_dsn(tmp_path, text="not a dsn\n")
    with pytest.raises(ConfigError) as e:
        dbconfig.load_dsn(i)
    assert "not a dsn" not in str(e.value)


def test_redact_and_scrub():
    assert "s3cretpw" not in dbconfig.redact(DSN)
    kv = "host=h dbname=d user=u password='p w'"
    assert "p w" not in dbconfig.redact(kv)
    assert "s3cretpw" not in dbconfig.scrub(f"failed for {DSN} with s3cretpw", DSN)


def test_lock_keys_distinct_and_stable():
    keys = {k: pgdb.lock_key(k) for k in pgdb.JOB_KINDS}
    assert len(set(keys.values())) == 4
    assert keys["run"] == pgdb.lock_key("run")
    for ns, k in keys.values():
        assert -(1 << 31) <= k < (1 << 31) and ns < (1 << 31)
    with pytest.raises(ValueError):
        pgdb.lock_key("serve")


def test_connect_failure_hides_dsn():
    bad = "postgresql://u:topsecretpw@127.0.0.1:1/x"
    with pytest.raises(DatabaseError) as e:
        pgdb.connect(bad)
    assert "topsecretpw" not in str(e.value) and "127.0.0.1" not in str(e.value)
    assert e.value.code == "database_unavailable"
    assert e.value.__cause__ is None and e.value.__suppress_context__


def test_bad_schema_name():
    with pytest.raises(ValueError):
        pgdb.connect(DSN, schema="x; drop")


def test_job_lock_is_exclusive_per_kind(pg):  # noqa: F811
    import psycopg
    dsn = os.environ["SCREENER_TEST_PG_DSN"]
    assert pgdb.try_job_lock(pg, "run")
    other = psycopg.connect(dsn, autocommit=True)
    try:
        assert not pgdb.try_job_lock(other, "run")
        assert pgdb.try_job_lock(other, "grade")
    finally:
        other.close()
    pgdb.release_job_lock(pg, "run")
    with pgdb.job_lock(dsn, "run"):
        with pytest.raises(JobBusy):
            with pgdb.job_lock(dsn, "run"):
                pass
