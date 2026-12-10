"""The settings keys of screener.md section 3 and their validation. No value has a default: unset means unset."""
from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import urlsplit

from .errors import ConfigError

LOOPBACK = {"127.0.0.1", "localhost", "::1"}
URL_KEYS = ("datafeeder.url", "newsfeeder.url", "eventhub.url")
FILE_KEYS = ("datafeeder.token_file", "newsfeeder.token_file", "eventhub.token_file")
# key -> (low, high) inclusive. The call cap stays below the read token's 120 per minute (DataFeeder API).
INT_KEYS = {"http.timeout_s": (1, 300), "http.max_calls_per_minute": (1, 119), "outbox.cap": (1, 1_000_000),
            # ticker requests (A6, adopted in v2.0): the owner's limits, no defaults; 1 is the mechanical floor (0 would disable)
            "requests.per_token_per_day": (1, 1_000_000), "requests.max_pending": (1, 1_000_000),
            "requests.expiry_days": (1, 100_000), "requests.min_bars": (1, 100_000)}
TYPE_KEY = "requests.allowed_types"      # screener.md 7.5: a comma list drawn from the closed set below, no default
INSTRUMENT_TYPES = ("etf", "stock")
KEYS = URL_KEYS + FILE_KEYS + tuple(INT_KEYS) + (TYPE_KEY,)
REQUIRED_BY_JOBS = ("datafeeder.url", "datafeeder.token_file", "http.timeout_s", "http.max_calls_per_minute", "outbox.cap")


def _url(key: str, value: str) -> str:
    try:
        p = urlsplit(value)
        host, _ = p.hostname, p.port
    except ValueError:
        raise ConfigError(f"{key}: not a valid URL") from None
    if p.scheme != "http" or host not in LOOPBACK or p.username or p.password or p.path not in ("", "/") or p.query or p.fragment:
        raise ConfigError(f"{key}: a loopback http URL is required, like http://127.0.0.1:8703")
    return value.rstrip("/")


def validate_setting(key: str, value: str) -> str:
    """The normalised value, or ConfigError. Token files are only named here (their mode is checked when used)."""
    if key not in KEYS:
        raise ConfigError(f"unknown key {key!r}; keys: {', '.join(KEYS)}")
    value = value.strip()
    if not value or "\n" in value:
        raise ConfigError(f"{key}: a one-line value is required")
    if key in URL_KEYS:
        return _url(key, value)
    if key in FILE_KEYS:
        path = Path(value).expanduser()
        if not path.is_absolute():
            raise ConfigError(f"{key}: an absolute path is required")
        return str(path)
    if key == TYPE_KEY:
        got = sorted({t.strip().lower() for t in value.split(",")})
        if any(t not in INSTRUMENT_TYPES for t in got) or any(not t.strip() for t in value.split(",")):
            raise ConfigError(f"{key}: a comma list of {' and '.join(INSTRUMENT_TYPES)} is required, like stock,etf")
        return ",".join(got)
    lo, hi = INT_KEYS[key]
    if not re.fullmatch(r"[0-9]{1,9}", value) or not lo <= int(value) <= hi:
        raise ConfigError(f"{key}: an integer from {lo} to {hi} is required")
    return str(int(value))
