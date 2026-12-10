"""The PostgreSQL connection string: read from <home>/secrets/pg.dsn (mode 600), validated, never printed.

`redact` and `scrub` strip the password from anything shown. Nothing here imports psycopg.
"""
from __future__ import annotations

import re
from urllib.parse import urlsplit, urlunsplit

from .config import Instance, require_secret_file
from .errors import ConfigError

_URI = re.compile(r"^postgres(ql)?://", re.I)
_KV_PASSWORD = re.compile(r"(\bpassword\s*=\s*)('(?:[^'\\]|\\.)*'|\S+)", re.I)


def check_dsn(dsn: str) -> str:
    dsn = (dsn or "").strip()
    if not dsn or "\n" in dsn or "\r" in dsn:
        raise ConfigError("the connection string must be one non-empty line")
    if not _URI.match(dsn) and "=" not in dsn:
        raise ConfigError("the connection string must be a postgresql:// URL or 'host=... dbname=...' pairs")
    return dsn


def redact(dsn: str) -> str:
    """The DSN with its password removed (URL or key=value form)."""
    if _URI.match(dsn):
        try:
            parts = urlsplit(dsn)
            netloc = parts.netloc
            if "@" in netloc:
                userinfo, host = netloc.rsplit("@", 1)
                netloc = (userinfo.split(":", 1)[0] + ":***@" if ":" in userinfo else userinfo + "@") + host
            query = re.sub(r"(?i)(password=)[^&]*", r"\1***", parts.query)
            return urlunsplit((parts.scheme, netloc, parts.path, query, ""))
        except ValueError:
            return "postgresql://***"
    return _KV_PASSWORD.sub(r"\1***", dsn)


def password_of(dsn: str) -> str | None:
    if _URI.match(dsn):
        try:
            return urlsplit(dsn).password
        except ValueError:
            return None
    m = _KV_PASSWORD.search(dsn)
    return m.group(2).strip("'") if m else None


def scrub(text: str, dsn: str | None) -> str:
    """`text` without the DSN, its password or any `password=` pair."""
    if dsn:
        text = text.replace(dsn, redact(dsn))
        pw = password_of(dsn)
        if pw:
            text = text.replace(pw, "***")
    return _KV_PASSWORD.sub(r"\1***", text)


def load_dsn(instance: Instance) -> str:
    """The DSN from <home>/secrets/pg.dsn. Refuses a missing file or any mode but 600; messages never hold the content."""
    path = instance.pg_dsn_file
    if not path.exists():
        raise ConfigError(f"no PostgreSQL connection string: put it in {path} (mode 600), created by InfraSetup's mkdsn flow")
    require_secret_file(path, "the PostgreSQL connection string file")
    return check_dsn(path.read_text())
