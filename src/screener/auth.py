"""API tokens (screener.md sections 5 and 6), stored hashed in PostgreSQL.

Pattern of EventHub's `auth.py`, ported to the `tokens` and `token_audit` tables: prefix `sc`, opaque bearer strings
`sc_<id>_<secret>`, scopes `read` (the read routes and GET ticker-requests) and `request` (POST ticker-requests), no
`source`. Only the SHA-256 of the 256-bit secret is stored; it is compared in constant time. The secret is shown or written
once, by `create`, to stdout or to a new mode-600 file; never in argv, logs, errors or audit rows. `token_audit` is
append-only (a database trigger) and holds the endpoint TEMPLATE and status, never a query, body or secret. A call whose
audit id is None (the ticker-request POST) leaves no token id behind (anonymity, GAP-14).

`TokenService` holds the rules over a small repository, so they are tested offline; `PgTokenRepo` is the SQL.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Protocol

from .errors import ScreenerError

PREFIX = "sc"
SCOPES = frozenset({"read", "request"})
DAY = timedelta(days=1)
MAX_TTL = 90 * DAY          # screener.md section 2 (copied from the feeders)
MAX_GRACE = DAY                                    # rotation grace: at most one day (same in all three sibling stores)
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,39}\Z")
USER_RE = re.compile(r"^[a-z][a-z0-9_-]{0,23}\Z")
ID_RE = re.compile(r"^[0-9a-f]{16}\Z")
SECRET_RE = re.compile(r"^[0-9a-f]{64}\Z")
TTL_RE = re.compile(r"^([0-9]+)([dhm])\Z")
_DUMMY_HASH = hashlib.sha256(b"screener-dummy").hexdigest()   # compared when the id is unknown, so timing does not tell


class AuthError(ScreenerError):
    """A token was refused or a token command was invalid. `token_id` is set when the presented id named a real token."""
    code = "auth"

    def __init__(self, reason: str = "", token_id: str | None = None):
        super().__init__(reason)
        self.token_id = token_id


@dataclass(frozen=True)
class TokenRow:
    id: str
    name: str
    scopes: tuple
    secret_sha256: str
    created_at: datetime
    expires_at: datetime
    revoked_at: datetime | None = None
    prev_sha256: str | None = None
    prev_valid_until: datetime | None = None

    def status(self, now: datetime) -> str:
        if self.revoked_at is not None:
            return "revoked"
        return "expired" if now >= self.expires_at else "active"


class TokenRepo(Protocol):
    def atomic(self): ...
    def get(self, token_id: str) -> TokenRow | None: ...
    def find(self, selector: str) -> TokenRow | None: ...          # by id, else by name
    def name_taken(self, name: str) -> bool: ...
    def insert(self, row: TokenRow) -> None: ...
    def set_revoked(self, token_id: str, at: datetime) -> None: ...
    def list(self) -> list[TokenRow]: ...
    def add_audit(self, at: datetime, token_id: str | None, action: str, endpoint: str | None, status: int | None) -> None: ...
    def set_rotated(self, token_id: str, secret_sha256: str, prev_sha256: str | None, prev_valid_until: datetime | None,
                    expires_at: datetime) -> None: ...
    def audit_rows(self, failed_only: bool, limit: int | None) -> list: ...      # (at, token_id, action, endpoint, status), oldest first


def parse_ttl(text) -> timedelta:
    """'30d', '12h' or '90m' -> timedelta."""
    if text is None:
        raise AuthError("ttl is required: use a number and d, h or m (for example 30d)")
    if isinstance(text, timedelta):
        ttl = text
    else:
        m = TTL_RE.match(str(text).strip())
        if not m:
            raise AuthError("bad ttl: use a number and d, h or m (for example 30d)")
        try:
            ttl = timedelta(**{{"d": "days", "h": "hours", "m": "minutes"}[m.group(2)]: int(m.group(1))})
        except OverflowError:
            raise AuthError("ttl too large") from None
    if ttl <= timedelta(0):
        raise AuthError("ttl must be positive")
    return ttl


def utc_z(at: datetime) -> str:
    """`at` as UTC text with a Z (a row may arrive in the database session's zone)."""
    return at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _scopes(value) -> list[str]:
    if isinstance(value, str):
        value = [v.strip() for v in value.split(",") if v.strip()]
    return sorted(set(value))


def parse_token(token):
    """(id, secret), or None when the string is not shaped like a token."""
    if not isinstance(token, str):
        return None
    parts = token.split("_", 2)
    if len(parts) != 3 or parts[0] != PREFIX or not ID_RE.match(parts[1]) or not SECRET_RE.match(parts[2]):
        return None
    return parts[1], parts[2]


def write_token_file(path: Path, token: str, created: list | None = None) -> None:
    """Create `path` exclusively with mode 600 (never overwrites, never follows a symlink), write the token, flush and fsync it.
    `created` gets an item as soon as THIS call owns the file (the exclusive open succeeded), so the caller may remove it later."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    if created is not None:
        created.append(path)
    with os.fdopen(fd, "w") as f:
        f.write(token + "\n")
        f.flush()
        os.fsync(f.fileno())


class TokenService:
    def __init__(self, repo: TokenRepo, clock):
        self.repo, self.clock = repo, clock

    def _now(self) -> datetime:
        return self.clock.now().astimezone(timezone.utc)

    def create(self, name, scopes=("read",), *, ttl) -> tuple[str, str]:
        """(id, token string). The string is shown once and never stored."""
        if not isinstance(name, str) or not NAME_RE.match(name):
            raise AuthError("bad token name: use lowercase letters, digits, '-', '_' or '.' (max 40)")
        scopes = _scopes(scopes)
        if not scopes:
            raise AuthError("a token needs at least one scope")
        if any(s not in SCOPES for s in scopes):
            raise AuthError(f"scope not allowed (known: {', '.join(sorted(SCOPES))})")
        ttl = parse_ttl(ttl)      # required: no library default; None is refused
        if ttl > MAX_TTL:
            raise AuthError(f"ttl too long: the maximum is {MAX_TTL.days} days")
        if self.repo.name_taken(name):
            raise AuthError(f"a token named {name!r} exists (names are unique, revoked ones included)")
        token_id, secret, now = secrets.token_hex(8), secrets.token_hex(32), self._now()
        with self.repo.atomic():
            self.repo.insert(TokenRow(token_id, name, tuple(scopes), _sha(secret), now, now + ttl))
            self.repo.add_audit(now, token_id, "create", None, None)
        return token_id, f"{PREFIX}_{token_id}_{secret}"

    def verify(self, token, required_scope=None, *, anonymous: bool = False) -> TokenRow:
        """The token's row, or AuthError. Failures of a token whose id exists are audited (no endpoint); a malformed or
        unknown token is not (nothing identifies it, and the table must not grow with noise). With `anonymous` (the ticker-request
        POST) the refusal is audited without the token id."""
        parsed = parse_token(token)
        if parsed is None:
            raise AuthError("invalid token")
        token_id, secret = parsed
        row = self.repo.get(token_id)
        now = self._now()
        digest = _sha(secret)
        if row is None:
            hmac.compare_digest(digest, _DUMMY_HASH)
            raise AuthError("invalid token")
        ok = hmac.compare_digest(digest, row.secret_sha256)
        if not ok and row.prev_sha256 and row.prev_valid_until and now < row.prev_valid_until:
            ok = hmac.compare_digest(digest, row.prev_sha256)

        def deny(public: str, action: str):
            self.repo.add_audit(now, None if anonymous else token_id, action, None, 401 if action != "denied_scope" else 403)
            raise AuthError(public, token_id=token_id)

        if not ok:
            deny("invalid token", "denied_secret")
        if row.revoked_at is not None:
            deny("token revoked", "denied_revoked")
        if now >= row.expires_at:
            deny("token expired", "denied_expired")
        if required_scope is not None and required_scope not in row.scopes:
            deny(f"missing scope: {required_scope}", "denied_scope")
        return row

    def audit_call(self, token_id: str | None, endpoint: str, status: int) -> None:
        """One API call: endpoint TEMPLATE and status. `token_id` None leaves no id (the ticker-request POST)."""
        self.repo.add_audit(self._now(), token_id, "call", endpoint, status)

    def list(self) -> list[TokenRow]:
        return self.repo.list()

    def rotate(self, selector: str, grace=None, deliver=None) -> tuple[str, str]:
        """(id, new token string): a new secret for the same id, scopes and lifetime (expiry restarts from now). The old secret
        stays valid for `grace` (none by default, at most one day). The string is shown once and never stored.
        `deliver(token)`, when given, runs inside the transaction: if it raises, nothing is committed."""
        row = self.repo.find(selector)
        if row is None:
            raise AuthError("no such token")
        if row.revoked_at is not None:
            raise AuthError("token is revoked")
        g = timedelta(0) if grace is None else parse_ttl(grace) if not isinstance(grace, timedelta) else grace
        if g > MAX_GRACE:
            raise AuthError("grace too long: the maximum is 1 day")
        now = self._now()
        secret = secrets.token_hex(32)
        with self.repo.atomic():
            self.repo.set_rotated(row.id, _sha(secret), row.secret_sha256 if g > timedelta(0) else None,
                                  now + g if g > timedelta(0) else None, now + (row.expires_at - row.created_at))
            self.repo.add_audit(now, row.id, "rotate", None, None)
            if deliver is not None:
                deliver(f"{PREFIX}_{row.id}_{secret}")
        return row.id, f"{PREFIX}_{row.id}_{secret}"

    def audit(self, failed_only: bool = False, limit: int | None = None) -> list:
        """Audit rows (at, token_id, action, endpoint, status), oldest first. `failed_only`: refusals and statuses of 400 or more."""
        return self.repo.audit_rows(failed_only, limit)

    def audit_user(self, user: str) -> list[dict]:
        """The tokens named `<user>.<service>`: name, status, expiry, calls, last use. Never a secret or a hash."""
        if not isinstance(user, str) or not USER_RE.match(user):
            raise AuthError("bad user name: use [a-z][a-z0-9_-]{0,23}")
        now, calls, last = self._now(), {}, {}
        for at, tid, action, _endpoint, _status in self.repo.audit_rows(False, None):
            if action == "call" and tid:
                calls[tid] = calls.get(tid, 0) + 1
                last[tid] = at
        return [{"name": t.name, "status": t.status(now), "expires_at": utc_z(t.expires_at),
                 "calls": calls.get(t.id, 0),
                 "last_used": utc_z(last[t.id]) if t.id in last else None}
                for t in sorted(self.repo.list(), key=lambda t: t.name) if t.name.startswith(user + ".")]

    def revoke(self, selector: str) -> str:
        row = self.repo.find(selector)
        if row is None:
            raise AuthError("no such token")
        if row.revoked_at is not None:
            raise AuthError("token is already revoked")
        now = self._now()
        with self.repo.atomic():
            self.repo.set_revoked(row.id, now)
            self.repo.add_audit(now, row.id, "revoke", None, None)
        return row.id


class PgTokenRepo:
    """SQL over a psycopg connection (autocommit) whose search_path names the Screener's schema."""

    def __init__(self, conn):
        self.conn = conn

    def atomic(self):
        return self.conn.transaction()

    @staticmethod
    def _row(r) -> TokenRow:
        return TokenRow(r[0], r[1], tuple(r[2].split(",")), r[3], r[4], r[5], r[6], r[7], r[8])

    _COLS = "id, name, scopes, secret_sha256, created_at, expires_at, revoked_at, prev_sha256, prev_valid_until"

    def get(self, token_id):
        r = self.conn.execute(f"SELECT {self._COLS} FROM tokens WHERE id = %s", (token_id,)).fetchone()
        return self._row(r) if r else None

    def find(self, selector):
        r = self.conn.execute(f"SELECT {self._COLS} FROM tokens WHERE id = %s OR name = %s LIMIT 1", (selector, selector)).fetchone()
        return self._row(r) if r else None

    def name_taken(self, name):
        return self.conn.execute("SELECT 1 FROM tokens WHERE name = %s", (name,)).fetchone() is not None

    def insert(self, row):
        from psycopg import errors as pgerr
        try:
            self.conn.execute("INSERT INTO tokens (id, name, scopes, secret_sha256, created_at, expires_at) VALUES (%s,%s,%s,%s,%s,%s)",
                              (row.id, row.name, ",".join(row.scopes), row.secret_sha256, row.created_at, row.expires_at))
        except pgerr.UniqueViolation:
            raise AuthError(f"a token named {row.name!r} exists (names are unique, revoked ones included)") from None

    def set_revoked(self, token_id, at):
        self.conn.execute("UPDATE tokens SET revoked_at = %s WHERE id = %s", (at, token_id))

    def list(self):
        return [self._row(r) for r in self.conn.execute(f"SELECT {self._COLS} FROM tokens ORDER BY created_at, name")]

    def set_rotated(self, token_id, secret_sha256, prev_sha256, prev_valid_until, expires_at):
        self.conn.execute("UPDATE tokens SET secret_sha256 = %s, prev_sha256 = %s, prev_valid_until = %s, expires_at = %s "
                          "WHERE id = %s", (secret_sha256, prev_sha256, prev_valid_until, expires_at, token_id))

    def audit_rows(self, failed_only, limit):
        where = "WHERE action LIKE 'denied%%' OR status >= 400" if failed_only else ""
        rows = self.conn.execute(f"SELECT at, token_id, action, endpoint, status FROM (SELECT * FROM token_audit {where} "
                                 "ORDER BY id DESC LIMIT %s) t ORDER BY id", (limit,)).fetchall()
        return rows

    def add_audit(self, at, token_id, action, endpoint, status):
        self.conn.execute("INSERT INTO token_audit (at, token_id, action, endpoint, status) VALUES (%s,%s,%s,%s,%s)",
                          (at, token_id, action, endpoint, status))
