"""DataFeeder REST client (stdlib only). Read-only GETs with a bearer token read from a mode-600 file.

Contract (docs/server/screener.md): 429, 5xx, timeouts and connection failures are retried a bounded number of times with the
injected `sleep`, then fail (`FeederUnavailable`); 401/403 fail at once (`FeederAuthError`); a body that ends early is retried
then fails (`FeederPartialRead`); non-JSON or the wrong shape is `FeederMalformed`; 404 is `FeederNotFound` with the route's
meaning left to the caller. Prices parse to `Decimal` (JSON floats never become `float`). The token is never put in an
exception, a log line or a URL, and never echoed from a response.

Technical constants (parameters of `FeederClient`, not owner policy): timeout_s=10 per request, retries=3 extra attempts,
backoff_s=0.5 doubling per attempt, at most 100 symbols per bars call (the route's cap), earnings windows of at most 93 days.
"""
from __future__ import annotations

import http.client
import ipaddress
import json
import os
import re
import stat
import time
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from urllib.parse import quote, urlencode, urlsplit

from .errors import (FeederAuthError, FeederConfigError, FeederMalformed, FeederNotFound, FeederPartialRead,
                     FeederRejected, FeederUnavailable)

MAX_SYMBOLS_PER_CALL = 100
MAX_EARNINGS_DAYS = 93          # `to` may be at most this many days after `from`
MAX_BODY = 32 * 1024 * 1024
TOKEN_MAX = 512
_TOKEN = re.compile(r"^[!-~]+\Z")
_PATH = re.compile(r"^(/[A-Za-z0-9._~-]+)*\Z")
_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}\Z")

BAR_MONEY = ("open", "high", "low", "close", "volume")
QUOTE_MONEY = ("price", "bid", "ask", "volume", "prev_close")
ADJUSTMENT_MONEY = ("old_close", "new_close", "ratio", "tolerance")


def _loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_base_url(url) -> str:
    """Normalised base URL (no trailing slash): http only on loopback, or https anywhere; explicit port for http; optional path
    prefix of plain segments (a proxy later); no user info, query or fragment."""
    if not isinstance(url, str) or not url or len(url) > 256 or url != url.strip() or re.search(r"[\x00-\x20\x7f]", url):
        raise FeederConfigError("the DataFeeder url must be one short line, for example http://127.0.0.1:8701")
    try:
        parts = urlsplit(url)
        port, host = parts.port, parts.hostname
    except ValueError:
        raise FeederConfigError("the DataFeeder url is not valid") from None
    if parts.scheme not in ("http", "https") or not host:
        raise FeederConfigError("the DataFeeder url must be http (loopback) or https")
    if "@" in parts.netloc or parts.query or parts.fragment:
        raise FeederConfigError("the DataFeeder url must have no user info, query or fragment")
    if parts.scheme == "http" and not _loopback(host):
        raise FeederConfigError("plain http is allowed on loopback only")
    if parts.scheme == "http" and port is None:
        raise FeederConfigError("an http DataFeeder url needs an explicit port")
    path = parts.path.rstrip("/")
    if not _PATH.match(path):
        raise FeederConfigError("the DataFeeder url path may contain only letters, digits and . _ ~ -")
    hostpart = f"[{host}]" if ":" in host else host
    return f"{parts.scheme}://{hostpart}{':' + str(port) if port else ''}{path}"


def read_token(path) -> str:
    """The token in the mode-600 file at `path`. Errors never contain the content or the path."""
    if not isinstance(path, (str, os.PathLike)) or not str(path):
        raise FeederConfigError("no token file is set")
    try:
        st = os.stat(path)
    except OSError:
        raise FeederConfigError("the token file cannot be read (missing?)") from None
    if not stat.S_ISREG(st.st_mode):
        raise FeederConfigError("the token file is not a regular file")
    if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise FeederConfigError("the token file must not be readable by others (chmod 600)")
    try:
        with open(path, "r", encoding="ascii") as f:
            text = f.read(TOKEN_MAX + 8)
    except (OSError, ValueError):
        raise FeederConfigError("the token file cannot be read as plain text") from None
    token = text.strip()
    if not token or len(token) > TOKEN_MAX or not _TOKEN.match(token):
        raise FeederConfigError("the token file must hold one token on one line")
    return token


def _dec(value, what: str):
    if value is None or isinstance(value, Decimal):
        return value
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise FeederMalformed(f"{what} is not a number")
    try:
        out = Decimal(value)
    except InvalidOperation:
        raise FeederMalformed(f"{what} is not a number") from None
    if not out.is_finite():
        raise FeederMalformed(f"{what} is not a finite number")
    return out


def _row(row, fields, what):
    if not isinstance(row, dict):
        raise FeederMalformed(f"{what} row is not an object")
    out = dict(row)
    for k in fields:
        if k in out:
            out[k] = _dec(out[k], f"{what}.{k}")
    return out


def _check_day(value, name):
    if not isinstance(value, str) or not _DAY.match(value):
        raise ValueError(f"{name} must be YYYY-MM-DD")
    return date.fromisoformat(value)


class FeederClient:
    def __init__(self, base_url: str, token_file, *, timeout_s: float = 10, retries: int = 3, backoff_s: float = 0.5,
                 sleep=time.sleep, max_per_minute: int | None = None, monotonic=time.monotonic):
        self.base = check_base_url(base_url)
        self.max_per_minute, self._mono = max_per_minute, monotonic
        self._stamps: list = []         # monotonic times of calls in the last minute (pacing)
        self.qualities: set = set()     # `quality` values of the answers since reset_trace()
        self.refs: list = []            # request targets (path and query, no host, no token) since reset_trace()
        self._token = read_token(token_file)
        self.timeout_s, self.retries, self.backoff_s, self._sleep = timeout_s, retries, backoff_s, sleep
        parts = urlsplit(self.base)
        self._https = parts.scheme == "https"
        self._host = parts.hostname
        self._port = parts.port or (443 if self._https else 80)
        self._prefix = parts.path
        self.calls = 0

    def __repr__(self):
        return f"FeederClient({self.base})"

    def reset_trace(self) -> None:
        self.qualities, self.refs = set(), []

    def _pace(self) -> None:
        """Keep under max_per_minute calls in any sliding minute (sleeps with the injected sleep)."""
        if not self.max_per_minute:
            return
        now = self._mono()
        self._stamps = [t for t in self._stamps if now - t < 60]
        if len(self._stamps) >= self.max_per_minute:
            self._sleep(60 - (now - self._stamps[0]))
            now = self._mono()
            self._stamps = [t for t in self._stamps if now - t < 60]
        self._stamps.append(now)

    # ---- transport ----
    def _once(self, target: str):
        cls = http.client.HTTPSConnection if self._https else http.client.HTTPConnection
        conn = cls(self._host, self._port, timeout=self.timeout_s)
        try:
            conn.request("GET", target, headers={"Authorization": "Bearer " + self._token, "Accept": "application/json"})
            resp = conn.getresponse()
            body = resp.read(MAX_BODY + 1)
            announced = resp.getheader("Content-Length")
            if announced is not None and announced.isdigit() and len(body) < int(announced):
                raise http.client.IncompleteRead(body, int(announced) - len(body))
            return resp.status, body
        finally:
            conn.close()

    def _get(self, path: str, query: dict | None = None):
        target = self._prefix + path + ("?" + urlencode(query) if query else "")
        last = FeederUnavailable("DataFeeder unreachable")
        for attempt in range(self.retries + 1):
            if attempt:
                self._sleep(self.backoff_s * 2 ** (attempt - 1))
            self._pace()
            self.calls += 1
            try:
                status, body = self._once(target)
            except http.client.IncompleteRead:
                last = FeederPartialRead("DataFeeder answer ended early")
                continue
            except (OSError, http.client.HTTPException):    # timeout, refused, reset, bad status line
                last = FeederUnavailable("DataFeeder unreachable or timed out")
                continue
            if status in (401, 403):
                raise FeederAuthError(f"DataFeeder refused the token (HTTP {status})")
            if status == 404:
                raise FeederNotFound("DataFeeder has no such resource")
            if status == 429 or status >= 500:
                last = FeederUnavailable(f"DataFeeder not available (HTTP {status})")
                continue
            if status != 200:
                raise FeederRejected(f"DataFeeder rejected the request (HTTP {status})")
            if len(body) > MAX_BODY:
                raise FeederMalformed("DataFeeder answer too large")
            try:
                data = json.loads(body.decode("utf-8"), parse_float=Decimal, parse_constant=_reject_constant)
            except (ValueError, UnicodeDecodeError):
                raise FeederMalformed("DataFeeder answer is not valid JSON") from None
            if not isinstance(data, dict):
                raise FeederMalformed("DataFeeder answer is not a JSON object")
            if isinstance(data.get("quality"), str):
                self.qualities.add(data["quality"])
            self.refs.append(target)
            return data
        raise last

    # ---- routes ----
    def health(self) -> dict:
        return self._get("/v1/health")

    def list(self, name: str) -> list[str]:
        if not isinstance(name, str) or not re.match(r"^[A-Za-z0-9_-]{1,64}\Z", name):
            raise ValueError("invalid list name")
        data = self._get(f"/v1/lists/{quote(name, safe='')}")
        syms = data.get("symbols")
        if not isinstance(syms, list) or not all(isinstance(s, str) for s in syms):
            raise FeederMalformed("list answer has no symbols array")
        return syms

    def bars(self, symbols, *, start=None, end=None, limit=None, asof=None, timeframe=None) -> dict:
        """{symbol: [bar, ...]} for any number of symbols, one call per chunk of 100. Every chunk must succeed."""
        unique = list(dict.fromkeys(symbols))
        out: dict = {}
        for i in range(0, len(unique), MAX_SYMBOLS_PER_CALL):
            chunk = unique[i:i + MAX_SYMBOLS_PER_CALL]
            q = {"symbols": ",".join(chunk), **_opts(start=start, end=end, limit=limit, asof=asof, timeframe=timeframe)}
            data = self._get("/v1/bars", q)
            got = data.get("bars")
            if not isinstance(got, dict):
                raise FeederMalformed("bars answer has no bars object")
            for sym in chunk:
                rows = got.get(sym, [])
                if not isinstance(rows, list):
                    raise FeederMalformed("bars entry is not an array")
                out[sym] = [_row(r, BAR_MONEY, "bar") for r in rows]
        return out

    def bars_one(self, symbol: str, *, start=None, end=None, limit=None, asof=None, timeframe=None) -> list[dict]:
        data = self._get(f"/v1/bars/{quote(symbol, safe='')}",
                         _opts(start=start, end=end, limit=limit, asof=asof, timeframe=timeframe))
        rows = data.get("bars")
        if not isinstance(rows, list):
            raise FeederMalformed("bars answer has no bars array")
        return [_row(r, BAR_MONEY, "bar") for r in rows]

    def quote(self, symbol: str) -> dict:
        data = self._get(f"/v1/quotes/{quote(symbol, safe='')}")
        return _row(data.get("quote"), QUOTE_MONEY, "quote")

    def earnings_calendar(self, start: str, end: str, *, limit=None) -> dict:
        """{"items": [...], "truncated": bool} for start..end inclusive; ranges over 93 days are split into windows."""
        d0, d1 = _check_day(start, "start"), _check_day(end, "end")
        if d1 < d0:
            raise ValueError("start is after end")
        items, truncated, cur = [], False, d0
        while cur <= d1:
            stop = min(cur + timedelta(days=MAX_EARNINGS_DAYS), d1)
            data = self._get("/v1/earnings/calendar", {"from": cur.isoformat(), "to": stop.isoformat(), **_opts(limit=limit)})
            rows = data.get("items")
            if not isinstance(rows, list) or not isinstance(data.get("truncated"), bool):
                raise FeederMalformed("earnings answer has no items or truncated flag")
            items.extend(_row(r, (), "earnings") for r in rows)
            truncated = truncated or data["truncated"]
            cur = stop + timedelta(days=1)
        return {"items": items, "truncated": truncated}

    def adjustments(self, symbol=None, *, limit=None) -> list[dict]:
        data = self._get("/v1/adjustments", _opts(symbol=symbol, limit=limit))
        rows = data.get("adjustments")
        if not isinstance(rows, list):
            raise FeederMalformed("adjustments answer has no adjustments array")
        return [_row(r, ADJUSTMENT_MONEY, "adjustment") for r in rows]

    def symbols(self) -> list[dict]:
        data = self._get("/v1/symbols")
        rows = data.get("symbols")
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise FeederMalformed("symbols answer has no symbols array")
        return rows


def _reject_constant(name):
    raise ValueError("non-finite number")


def _opts(**kw) -> dict:
    return {k: str(v) for k, v in kw.items() if v is not None}
