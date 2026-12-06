"""The Screener's own store: profiles, activations, settings and their history (screener.md sections 3, 4, 5).

`PgStore` is the PostgreSQL implementation over one psycopg connection (autocommit, `conn.transaction()` per write).
The CLI talks to the small `Store` protocol, so it is tested offline against an in-memory fake. Every change of politics
appends a row (profiles, profile_activations, settings_history are append-only at the database level). Nothing here
holds a default for politics.
"""
from __future__ import annotations

import re
import zlib
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Protocol

from .errors import ProfileError
from .jobstore import PgJobMixin
from .ownerstore import PgOwnerMixin
from .profile import profile_hash

ACTOR = "user:cli"
HASH_PREFIX_MIN = 6
_REF_VERSION = re.compile(r"^(?P<name>[A-Za-z][A-Za-z0-9_.-]{0,39})@(?P<v>[0-9]+)\Z")
_HEX = re.compile(r"^[0-9a-f]{%d,64}\Z" % HASH_PREFIX_MIN)
PROFILE_LOCK = (0x53435245, 0x50524F46)


@dataclass(frozen=True)
class ProfileRow:
    name: str
    version: int
    hash: str
    body: dict
    created_at: datetime
    active: bool = False


class Store(Protocol):
    def put_profile(self, body: dict, now: datetime) -> tuple[ProfileRow, bool]: ...
    def list_profiles(self) -> list[ProfileRow]: ...
    def resolve_profile(self, ref: str) -> ProfileRow: ...
    def active_profile(self) -> ProfileRow | None: ...
    def activate(self, hash: str, now: datetime, actor: str = ACTOR) -> bool: ...
    def get_settings(self) -> dict[str, str]: ...
    def set_setting(self, key: str, value: str, now: datetime, actor: str = ACTOR, reason: str | None = None) -> bool: ...
    def unset_setting(self, key: str, now: datetime, actor: str = ACTOR, reason: str | None = None) -> bool: ...
    def close(self) -> None: ...


def pick_profile(rows: list[ProfileRow], ref: str) -> ProfileRow:
    """Resolve `name` (newest version), `name@version` or a hash prefix (at least 6 hex digits) among `rows`."""
    ref = (ref or "").strip()
    m = _REF_VERSION.match(ref)
    if m:
        hit = [r for r in rows if r.name == m["name"] and r.version == int(m["v"])]
        if not hit:
            raise ProfileError(f"no profile {ref}")
        return hit[0]
    named = [r for r in rows if r.name == ref]
    if named:
        return max(named, key=lambda r: r.version)
    if _HEX.match(ref):
        hit = [r for r in rows if r.hash.startswith(ref)]
        if len(hit) == 1:
            return hit[0]
        if len(hit) > 1:
            raise ProfileError(f"hash prefix {ref} is ambiguous; give more digits")
    raise ProfileError(f"no profile {ref or '(empty)'}")


class PgStore(PgJobMixin, PgOwnerMixin):
    def __init__(self, conn):
        self.conn = conn

    def close(self) -> None:
        self.conn.close()

    def _rows(self, sql: str, params=()):
        """Read rows; a missing table (schema never created) reads as empty."""
        from psycopg import errors as pgerr
        try:
            return self.conn.execute(sql, params).fetchall()
        except pgerr.UndefinedTable:
            return []

    def schema_version(self) -> int | None:
        r = self._rows("SELECT max(version) FROM schema_version")
        return r[0][0] if r else None

    # profiles -------------------------------------------------------------------------------------------------
    def list_profiles(self) -> list[ProfileRow]:
        active = self._active_hash()
        return [ProfileRow(n, v, h, b, c, h == active) for n, v, h, b, c in self._rows(
            "SELECT name, version, hash, body, created_at FROM profiles ORDER BY name, version")]

    def _active_hash(self) -> str | None:
        r = self._rows("SELECT hash FROM profile_activations ORDER BY id DESC LIMIT 1")
        return r[0][0] if r else None

    def active_profile(self) -> ProfileRow | None:
        return next((r for r in self.list_profiles() if r.active), None)

    def resolve_profile(self, ref: str) -> ProfileRow:
        return pick_profile(self.list_profiles(), ref)

    def put_profile(self, body: dict, now: datetime) -> tuple[ProfileRow, bool]:
        from psycopg.types.json import Jsonb
        h = profile_hash(body)
        with self.conn.transaction():
            self.conn.execute("SELECT pg_advisory_xact_lock(%s, %s)", PROFILE_LOCK)
            have = self.conn.execute("SELECT name, version, hash, body, created_at FROM profiles WHERE hash = %s", (h,)).fetchone()
            if have:
                return ProfileRow(*have), False
            version = self.conn.execute("SELECT COALESCE(MAX(version), 0) + 1 FROM profiles WHERE name = %s",
                                        (body["name"],)).fetchone()[0]
            self.conn.execute("INSERT INTO profiles (name, version, hash, body, created_at) VALUES (%s, %s, %s, %s, %s)",
                              (body["name"], version, h, Jsonb(body), now))
        return ProfileRow(body["name"], version, h, body, now), True

    def activate(self, hash: str, now: datetime, actor: str = ACTOR) -> bool:
        with self.conn.transaction():
            self.conn.execute("SELECT pg_advisory_xact_lock(%s, %s)", PROFILE_LOCK)
            last = self.conn.execute("SELECT hash FROM profile_activations ORDER BY id DESC LIMIT 1").fetchone()
            if last and last[0] == hash:
                return False
            self.conn.execute("INSERT INTO profile_activations (hash, activated_at, actor) VALUES (%s, %s, %s)", (hash, now, actor))
        return True

    # settings -------------------------------------------------------------------------------------------------
    def get_settings(self) -> dict[str, str]:
        return {k: v for k, v in self._rows("SELECT key, value FROM settings ORDER BY key")}

    def set_setting(self, key, value, now, actor=ACTOR, reason=None) -> bool:
        with self.conn.transaction():
            self.conn.execute("SELECT pg_advisory_xact_lock(%s, %s)", (PROFILE_LOCK[0], zlib.crc32(key.encode()) - (1 << 31)))
            old = self.conn.execute("SELECT value FROM settings WHERE key = %s", (key,)).fetchone()
            if old and old[0] == value:
                return False
            self.conn.execute("INSERT INTO settings (key, value, updated_at) VALUES (%s, %s, %s) "
                              "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = EXCLUDED.updated_at",
                              (key, value, now))
            self.conn.execute("INSERT INTO settings_history (at, key, old, new, actor, reason) VALUES (%s, %s, %s, %s, %s, %s)",
                              (now, key, old[0] if old else None, value, actor, reason))
        return True

    def unset_setting(self, key, now, actor=ACTOR, reason=None) -> bool:
        with self.conn.transaction():
            self.conn.execute("SELECT pg_advisory_xact_lock(%s, %s)", (PROFILE_LOCK[0], zlib.crc32(key.encode()) - (1 << 31)))
            old = self.conn.execute("SELECT value FROM settings WHERE key = %s", (key,)).fetchone()
            if not old:
                return False
            self.conn.execute("DELETE FROM settings WHERE key = %s", (key,))
            self.conn.execute("INSERT INTO settings_history (at, key, old, new, actor, reason) VALUES (%s, %s, %s, NULL, %s, %s)",
                              (now, key, old[0], actor, reason))
        return True


def open_pg_store(instance, *, create: bool) -> PgStore:
    """Open the store of `instance` (DSN from <home>/secrets/pg.dsn). `create=True` ensures the schema (writes DDL)."""
    from . import dbconfig, pgdb, schema
    conn = pgdb.connect(dbconfig.load_dsn(instance))
    try:
        if create:
            schema.ensure_schema(conn)
    except BaseException:
        conn.close()
        raise
    return PgStore(conn)
