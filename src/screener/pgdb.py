"""PostgreSQL access (psycopg 3, one connection per process; jobs are short-lived processes, so no pool).

The DSN is passed in and never stored, printed or put in an exception: connection failures become a fixed
`DatabaseError("database_unavailable")` without driver text. Each job kind takes a session advisory lock (GAP-9).
"""
from __future__ import annotations

import re
import zlib
from contextlib import contextmanager

import psycopg

from .errors import DatabaseError, JobBusy

SCHEMA_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}\Z")
JOB_KINDS = ("run", "grade", "drop", "coverage")
LOCK_NAMESPACE = 0x53435245          # "SCRE": first half of the advisory-lock key; the second is the job kind
CONNECT_TIMEOUT_S = 15


def lock_key(kind: str) -> tuple[int, int]:
    """The two-int advisory-lock key of `screener:<kind>`."""
    if kind not in JOB_KINDS:
        raise ValueError(f"unknown job kind {kind!r}")
    return LOCK_NAMESPACE, zlib.crc32(f"screener:{kind}".encode()) - (1 << 31)


def connect(dsn: str, *, schema: str | None = None, autocommit: bool = True) -> psycopg.Connection:
    """Open a connection (autocommit; use `conn.transaction()` for atomic units). `schema` sets the search_path."""
    if schema is not None and not SCHEMA_RE.match(schema):
        raise ValueError("bad schema name")
    opts = f"-c search_path={schema}" if schema else None
    try:
        return psycopg.connect(dsn, connect_timeout=CONNECT_TIMEOUT_S, autocommit=autocommit,
                               application_name="screener", **({"options": opts} if opts else {}))
    except psycopg.Error:
        raise DatabaseError("database_unavailable") from None


def try_job_lock(conn, kind: str) -> bool:
    """Take the session advisory lock for `kind` on `conn`; False when another session holds it."""
    ns, key = lock_key(kind)
    return bool(conn.execute("SELECT pg_try_advisory_lock(%s, %s)", (ns, key)).fetchone()[0])


def release_job_lock(conn, kind: str) -> None:
    ns, key = lock_key(kind)
    conn.execute("SELECT pg_advisory_unlock(%s, %s)", (ns, key))


@contextmanager
def job_lock(dsn: str, kind: str):
    """Hold the lock of `kind` on a dedicated connection for the block; JobBusy (exit 3) when it is taken."""
    conn = connect(dsn)
    try:
        if not try_job_lock(conn, kind):
            raise JobBusy(f"another {kind} job is running")
        yield
    finally:
        conn.close()                        # closing the session releases the lock
