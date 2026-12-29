"""The REST API (screener.md section 6): read-only `/v1` routes plus the ticker request (IF-B7), stdlib HTTP, loopback only.

Pattern of DataFeeder's `api.py`: a ROUTES tuple and `ScreenerApp.handle(method, path, headers, body, client)`, so every
route is tested without a socket. Rules no route bypasses: every response has the envelope (`as_of`, `provider`, `quality`,
`status`) and `Cache-Control: no-store`; no exception text, SQL or path reaches a client; a request body is read only by the
one POST (at most 256 bytes) and any body over 4096 bytes is 413; the token's scope is checked before the handler; every
authenticated call is audited as endpoint template + status, and the ticker-request POST is audited WITHOUT the token id.

Numbers from the spec: 120 requests per sliding minute per token. NOT given by the spec and therefore unset (None, no limit
applied): the failed-token lockout (`failures_per_minute`). Ticker-request limits are the owner's settings; while they are
unset the POST refuses with 503 `not_configured` (decision A6, section 7.5).
"""
from __future__ import annotations

import ipaddress
import json
import re
import threading
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

from . import __version__
from .auth import AuthError
from .errors import ConfigError, DatabaseError

PROVIDER = "screener"
API_PREFIX = "/v1"
RATE_PER_MINUTE = 120               # per token, screener.md section 6
MAX_BODY = 4096
MAX_POST_BODY = 256
DEFAULT_LIMIT, MAX_LIMIT = 50, 200
MAX_SYMBOLS = 20
RULE = "screener request validation"
TICKER_RE = re.compile(r"^[A-Z][A-Z0-9.-]{0,9}\Z")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\Z")
DIGITS_RE = re.compile(r"^[0-9]{1,18}\Z")
IDEA_RE = re.compile(r"^i_[0-9a-f]{16}\Z")
QUALITY_RANK = {"n/a": 0, "official": 0, "delayed": 2, "unofficial": 3, "realtime": 1}
SUMMARY_KEYS = ("idea_id", "as_of", "ticker", "asset_class", "horizon_class", "strategy", "profile_hash", "reference_price", "created_at")
GRADE_KEYS = ("horizon_days", "as_of_end", "return_pct", "benchmark_ticker", "benchmark_return_pct", "excess_pct", "mfe_pct",
              "mae_pct", "graded_at")
RUN_KEYS = ("run_id", "kind", "profile_hash", "as_of", "started_at", "finished_at", "complete", "symbols_expected",
            "symbols_read", "error", "skipped_count")


class ApiError(Exception):
    def __init__(self, status: int, code: str, reason: str, extra: dict | None = None):
        super().__init__(reason)
        self.status, self.code, self.reason, self.extra = status, code, reason, extra or {}

    def body(self) -> dict:
        return {"code": self.code, "reason": self.reason, "rule": RULE, **self.extra}


def _fail(status, code, reason, **extra):
    raise ApiError(status, code, reason, extra)


@dataclass
class Response:
    status: int
    body: dict | None = None
    headers: dict = field(default_factory=dict)


@dataclass
class Session:
    """What one request uses: a token service, a read store and a closer (a database connection in the daemon)."""
    tokens: object
    data: object
    close: object = lambda: None


@dataclass
class ApiContext:
    open_session: object                        # callable() -> Session; raises DatabaseError when the database is unreachable
    clock: object
    rate_per_minute: int | None = RATE_PER_MINUTE
    failures_per_minute: int | None = None      # not given by the spec: unset means no lockout


class _Window:
    """Events per key inside a sliding window, on the injected clock."""

    def __init__(self, clock, seconds=60):
        self.clock, self.seconds = clock, seconds
        self._hits: dict = defaultdict(deque)
        self._lock = threading.Lock()

    def _trim(self, key):
        edge = self.clock.now() - timedelta(seconds=self.seconds)
        hits = self._hits[key]
        while hits and hits[0] <= edge:
            hits.popleft()
        return hits

    def count(self, key) -> int:
        with self._lock:
            if key not in self._hits:
                return 0
            hits = self._trim(key)
            if not hits:
                del self._hits[key]
            return len(hits)

    def add(self, key) -> int:
        with self._lock:
            hits = self._trim(key)
            hits.append(self.clock.now())
            if len(self._hits) > 4096:
                for k in [k for k in self._hits if k != key and not self._trim(k)]:
                    del self._hits[k]
            return len(hits)


@dataclass(frozen=True)
class Route:
    method: str
    template: str
    handler: str
    scope: str | None            # None = public
    anonymous: bool = False      # audited without the token id
    pattern: re.Pattern = field(default=None, compare=False, repr=False)


def _route(method, template, handler, scope, anonymous=False) -> Route:
    regex = re.sub(r"\{(\w+)\}", lambda m: f"(?P<{m.group(1)}>[^/]+)", template)
    return Route(method, template, handler, scope, anonymous, re.compile(f"^{regex}$"))


P = API_PREFIX
ROUTES = (
    _route("GET", f"{P}/health", "health", None),
    _route("GET", f"{P}/ideas", "ideas", "read"),
    _route("GET", f"{P}/ideas/{{idea_id}}", "idea", "read"),
    _route("GET", f"{P}/ideas/{{idea_id}}/grades", "idea_grades", "read"),
    _route("GET", f"{P}/grades", "grades", "read"),
    _route("GET", f"{P}/profiles", "profiles", "read"),
    _route("GET", f"{P}/runs", "runs", "read"),
    _route("GET", f"{P}/ticker-requests", "requests_get", "read"),
    _route("POST", f"{P}/ticker-requests", "requests_post", "request", anonymous=True),
)


# ---- JSON without float: Decimal is written from its string -------------------------------------------------------
def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if dt.microsecond == 0 else \
        dt.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def encode(value) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, datetime):
        return json.dumps(_iso(value))
    if isinstance(value, date):
        return json.dumps(value.isoformat())
    if isinstance(value, dict):
        return "{" + ",".join(json.dumps(str(k)) + ":" + encode(v) for k, v in value.items()) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(encode(v) for v in value) + "]"
    raise TypeError(type(value).__name__)


# ---- validation ---------------------------------------------------------------------------------------------------
def _unknown(query, allowed):
    extra = sorted(set(query) - set(allowed))
    if extra:
        _fail(422, "unknown_parameter", f"unknown parameter: {', '.join(extra)}")


def _ticker(value: str) -> str:
    t = value.strip().upper()
    if not TICKER_RE.match(t):
        _fail(422, "invalid_field", "ticker must be 1-10 characters: a letter, then letters, digits, '.' or '-'")
    return t


def _day(query, name):
    raw = query.get(name)
    if raw is None:
        return None
    try:
        if not DATE_RE.match(raw):
            raise ValueError
        return date.fromisoformat(raw)
    except ValueError:
        _fail(422, "invalid_field", f"{name} must be a real date YYYY-MM-DD")


def _instant(query, name):
    raw = query.get(name)
    if raw is None:
        return None
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        dt = None
    if dt is None or dt.tzinfo is None:
        _fail(422, "invalid_field", f"{name} must be an ISO instant with a zone, like 2026-12-01T00:00:00Z")
    return dt


def _limit(query):
    raw = query.get("limit")
    if raw is None:
        return DEFAULT_LIMIT
    if not re.fullmatch(r"[0-9]{1,9}", raw) or not 1 <= int(raw) <= MAX_LIMIT:
        _fail(422, "invalid_field", f"limit must be an integer from 1 to {MAX_LIMIT}")
    return int(raw)


def _after(query):
    raw = query.get("after")
    if raw is not None and not DIGITS_RE.match(raw):
        _fail(422, "invalid_field", "after must be the digits of a previous next_after")
    return raw


def _pick(row, keys):
    return {k: row[k] for k in keys}


def _idea_summary(row):
    """One idea summary: the SUMMARY_KEYS fields plus its newest grade (null when ungraded)."""
    summary = _pick(row, SUMMARY_KEYS)
    if any(row.get(k) is not None for k in GRADE_KEYS):
        summary["grade"] = _pick(row, GRADE_KEYS)
    else:
        summary["grade"] = None
    return summary


def _worst(qualities):
    return max(qualities, key=lambda q: QUALITY_RANK.get(q, 3), default="n/a")


class ScreenerApp:
    def __init__(self, ctx: ApiContext):
        self.ctx = ctx
        self._rate = _Window(ctx.clock)
        self._failures = _Window(ctx.clock)
        self._daily: dict = {}              # token id -> (date, count); memory only, never written
        self._daily_lock = threading.Lock()
        self._status = "ready"

    @staticmethod
    def route_table() -> list[dict]:
        return [{"method": r.method, "path": r.template, "scope": r.scope} for r in ROUTES]

    # ---- entry point ------------------------------------------------------------------------------
    def handle(self, method: str, raw_path: str, headers: dict, body: bytes = b"", client: str = "-") -> Response:
        headers = {k.lower(): v for k, v in headers.items()}
        url = urlparse(raw_path)
        query = {k: v[0] for k, v in parse_qs(url.query, keep_blank_values=True).items()}
        try:
            route, params = self._match(method, url.path)
            if len(body) > MAX_BODY:
                _fail(413, "body_too_large", f"bodies are limited to {MAX_BODY} bytes")
            response = self._run(route, params, query, headers, body, client)
        except ApiError as e:
            response = Response(e.status, e.body())
            if e.status == 405:
                response.headers["Allow"] = response.body.pop("allow")
        except DatabaseError:
            response = Response(503, {"code": "not_ready", "reason": "the database is not available", "rule": RULE})
        except Exception:  # noqa: BLE001 - no exception text, path or SQL reaches a client
            response = Response(500, {"code": "internal_error", "reason": "internal error", "rule": RULE})
        return self._decorate(response)

    def _decorate(self, response: Response) -> Response:
        if response.body is not None:
            quality = response.body.pop("_quality", "n/a")
            status = response.body.pop("_status", None) or "ready"
            response.body = {"as_of": _iso(self.ctx.clock.now()), "provider": PROVIDER, "quality": quality, "status": status,
                             **response.body}
        response.headers.setdefault("Cache-Control", "no-store")
        return response

    def _match(self, method, path):
        allowed = []
        for route in ROUTES:
            m = route.pattern.match(path)
            if m:
                if route.method == method:
                    return route, {k: unquote(v) for k, v in m.groupdict().items()}
                allowed.append(route.method)
        if allowed:
            _fail(405, "method_not_allowed", f"{method} is not allowed here", allow=", ".join(allowed))
        _fail(404, "not_found", "no such route")

    # ---- authentication, rate limit, audit ---------------------------------------------------------
    def _run(self, route, params, query, headers, body, client) -> Response:
        session = self.ctx.open_session()
        try:
            if route.scope is None:
                return self._call(route, params, query, body, session, None)
            token = self._bearer(headers)
            if token is None:
                _fail(401, "unauthenticated", "a bearer token is required")
            key = f"{client}|{token[:24]}"
            cap = self.ctx.failures_per_minute
            if cap is not None and self._failures.count(key) >= cap:
                _fail(429, "too_many_failures", "too many failed attempts with this token; wait a minute")
            info = self._verify(session, token, route, key)
            audit_id = None if route.anonymous else info.id
            endpoint, status = f"{route.method} {route.template}", 500
            try:
                if self.ctx.rate_per_minute is not None and self._rate.add(info.id) > self.ctx.rate_per_minute:
                    _fail(429, "rate_limited", "too many requests for this token; wait a minute")
                response = self._call(route, params, query, body, session, info)
                status = response.status
                return response
            except ApiError as e:
                status = e.status
                raise
            finally:
                session.tokens.audit_call(audit_id, endpoint, status)
        finally:
            session.close()

    @staticmethod
    def _bearer(headers):
        scheme, _, value = headers.get("authorization", "").partition(" ")
        return value.strip() if scheme.lower() == "bearer" and value.strip() else None

    def _verify(self, session, token, route, key):
        try:
            return session.tokens.verify(token, required_scope=route.scope, anonymous=route.anonymous)
        except AuthError as e:
            message = e.reason
            if message.startswith("missing scope"):
                if e.token_id and not route.anonymous:
                    session.tokens.audit_call(e.token_id, f"{route.method} {route.template}", 403)
                _fail(403, "forbidden", message)
            if message not in ("token revoked", "token expired"):
                self._failures.add(key)
            _fail(401, "unauthenticated", message)

    def _call(self, route, params, query, body, session, info) -> Response:
        result = getattr(self, f"_h_{route.handler}")(params, query, body, session, info)
        return result if isinstance(result, Response) else Response(200, result)

    # ---- handlers ----------------------------------------------------------------------------------
    def _profile_status(self, session):
        return "ready" if session.data.health()["active_profile"] else "no_active_profile"

    def _h_health(self, params, query, body, session, info):
        try:
            h = session.data.health()
        except DatabaseError:
            _fail(503, "not_ready", "the database is not available")
        return {"version": __version__, **h, "_status": "ready" if h["active_profile"] else "no_active_profile"}

    def _h_ideas(self, params, query, body, session, info):
        _unknown(query, {"since", "as_of", "horizon", "ticker", "limit", "after",
                         "status"})
        horizon = query.get("horizon")
        if horizon is not None and horizon not in ("DAY/SHORT", "SWING", "LONG_TERM"):
            _fail(422, "invalid_field",
                  "horizon must be DAY/SHORT, SWING or LONG_TERM")
        status = query.get("status", "all")
        if status not in ("all", "graded", "ungraded"):
            _fail(422, "invalid_field", "status must be all, graded or ungraded")
        rows, nxt = session.data.ideas(since=_instant(query, "since"), as_of=_day(query, "as_of"), horizon=horizon,
                                       ticker=_ticker(query["ticker"]) if "ticker" in query else None,
                                       limit=_limit(query), after=_after(query), status=status)
        return {"ideas": [_idea_summary(r) for r in rows], "next_after": nxt,
                "_quality": _worst([r.get("quality") or "n/a" for r in rows]), "_status": self._profile_status(session)}

    def _h_idea(self, params, query, body, session, info):
        _unknown(query, set())
        row = session.data.idea(params["idea_id"]) if IDEA_RE.match(params["idea_id"]) else None
        if row is None:
            _fail(404, "not_found", "no such idea")
        return {"idea": {**_pick(row, SUMMARY_KEYS), "snapshot": row["snapshot"], "run_id": row["run_id"]},
                "_quality": row.get("quality") or "n/a", "_status": self._profile_status(session)}

    def _h_idea_grades(self, params, query, body, session, info):
        _unknown(query, set())
        if not IDEA_RE.match(params["idea_id"]) or session.data.idea(params["idea_id"]) is None:
            _fail(404, "not_found", "no such idea")
        return {"idea_id": params["idea_id"], "grades": [_pick(r, GRADE_KEYS) for r in session.data.idea_grades(params["idea_id"])],
                "_status": self._profile_status(session)}

    def _h_grades(self, params, query, body, session, info):
        _unknown(query, {"since", "horizon_days", "limit", "after"})
        hd = query.get("horizon_days")
        if hd is not None and not re.fullmatch(r"[0-9]{1,9}", hd):
            _fail(422, "invalid_field", "horizon_days must be an integer")
        rows, nxt = session.data.grades(since=_instant(query, "since"), horizon_days=int(hd) if hd is not None else None,
                                        limit=_limit(query), after=_after(query))
        return {"grades": [{"idea_id": r["idea_id"], **_pick(r, GRADE_KEYS)} for r in rows], "next_after": nxt,
                "_status": self._profile_status(session)}

    def _h_profiles(self, params, query, body, session, info):
        _unknown(query, set())
        return {"profiles": session.data.profiles(), "_status": self._profile_status(session)}

    def _h_runs(self, params, query, body, session, info):
        _unknown(query, {"kind", "limit"})
        kind = query.get("kind")
        if kind is not None and kind not in ("screen", "grade", "drop"):
            _fail(422, "invalid_field", "kind must be screen, grade or drop")
        rows = session.data.runs(kind=kind, limit=_limit(query))
        return {"runs": [_pick(r, RUN_KEYS) for r in rows], "_status": self._profile_status(session)}

    def _h_requests_get(self, params, query, body, session, info):
        _unknown(query, {"symbols"})
        raw = query.get("symbols", "")
        symbols = [_ticker(s) for s in raw.split(",") if s.strip()]
        symbols = list(dict.fromkeys(symbols))
        if not 1 <= len(symbols) <= MAX_SYMBOLS:
            _fail(422, "invalid_field", f"symbols must list 1 to {MAX_SYMBOLS} symbols")
        have = session.data.ticker_status(symbols)
        return {"requests": [{"symbol": s, "status": have[s][0] if s in have else "unknown",
                              "reason": have[s][1] if s in have else None} for s in symbols],
                "_status": self._profile_status(session)}

    def _h_requests_post(self, params, query, body, session, info):
        _unknown(query, set())
        limits = session.data.request_limits()
        if limits is None:
            _fail(503, "not_configured", "ticker requests are not enabled: the owner has not set the request limits "
                  "(requests.per_token_per_day, requests.max_pending); decision A6 is pending")
        if len(body) > MAX_POST_BODY:
            _fail(413, "body_too_large", f"the body is limited to {MAX_POST_BODY} bytes")
        try:
            doc = json.loads(body)
        except ValueError:
            doc = None
        if not isinstance(doc, dict) or set(doc) != {"symbol"} or not isinstance(doc["symbol"], str):
            _fail(422, "invalid_field", 'the body must be {"symbol": "XYZ"} and nothing else')
        symbol = doc["symbol"].strip().upper()
        if ":" in symbol and "FUT" in symbol:
            _fail(422, "refused", "futures_not_requestable")
        if symbol.startswith("_"):
            _fail(422, "refused", "index_not_requestable")
        if not TICKER_RE.match(symbol):
            _fail(422, "invalid_field", "symbol must be 1-10 characters: a letter, then letters, digits, '.' or '-'")
        today = self.ctx.clock.now().astimezone(timezone.utc).date()
        with self._daily_lock:
            day, n = self._daily.get(info.id, (today, 0))
            n = n if day == today else 0
            if n >= limits["per_token_per_day"]:
                _fail(429, "rate_limited", "the daily ticker-request limit for this token is used up")
            self._daily[info.id] = (today, n + 1)
        state = session.data.request_ticker(symbol, today, limits["max_pending"])
        if state == "cap":
            _fail(429, "refused", "pending_cap_reached")
        if state == "rejected":
            _fail(422, "refused", "request_rejected")
        return {"symbol": symbol, "status": state}


# ---- the socket server ----------------------------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "screener"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = 10

    def log_message(self, *args):     # no access log: nothing of a request is written
        pass

    def _send(self, status, body, headers=None):
        data = encode(body).encode() if body is not None else b""
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _dispatch(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = -1
        if length < 0:
            self.close_connection = True
            return self._send(400, {"code": "bad_request", "reason": "bad Content-Length", "rule": RULE})
        if length > MAX_BODY:
            self.close_connection = True
            return self._send(413, {"code": "body_too_large", "reason": f"bodies are limited to {MAX_BODY} bytes", "rule": RULE})
        body = self.rfile.read(length) if length else b""
        r = self.server.app.handle(self.command, self.path, dict(self.headers), body, self.client_address[0])
        self._send(r.status, r.body, r.headers)

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = _dispatch


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class _Server(ThreadingHTTPServer):
    request_queue_size = 64
    daemon_threads = True


def make_server(ctx: ApiContext, host: str = "127.0.0.1", port: int = 0) -> ThreadingHTTPServer:
    """Create (not start) the server. Loopback only: any other host is refused."""
    if not _is_loopback(host):
        raise ConfigError(f"refusing to bind {host}: the screener API is plain HTTP on loopback only")
    server = _Server((host, port), Handler)
    server.app = ScreenerApp(ctx)
    return server
