"""The Screener daemon: `screener serve` (foreground) and `start|stop|status` (background, pidfile). REST only, no scheduler
(screener.md section 2); jobs are separate processes. Binds 127.0.0.1. SIGTERM/SIGINT stop it; the pidfile is removed on
every exit path. Log lines carry a UTC time and never a header, a token, a DSN or a request body.
Exit codes of `serve`: 0 clean stop, 1 refused or failed to start, 3 database unavailable.
"""
from __future__ import annotations

import os
import signal
import threading
import urllib.error
import urllib.request
from datetime import timezone

from . import dbconfig, pgdb, schema
from .api import ApiContext, Session, make_server
from .apistore import PgReadStore
from .auth import PgTokenRepo, TokenService
from .clock import SystemClock
from .errors import ConfigError, DatabaseError

LOOPBACK = "127.0.0.1"


def make_out(clock=None):
    clock = clock or SystemClock()

    def out(text):
        print(f"{clock.now().astimezone(timezone.utc):%Y-%m-%dT%H:%M:%SZ} {text}", flush=True)
    return out


def pg_session_factory(dsn: str, clock, *, schema_name: str | None = None):
    """A callable giving each request its own connection (closed after the request)."""
    def open_session() -> Session:
        conn = pgdb.connect(dsn, schema=schema_name)
        return Session(TokenService(PgTokenRepo(conn), clock), PgReadStore(conn), conn.close)
    return open_session


def run(instance, out=None, *, port=None, host=LOOPBACK, stop=None, on_ready=None, clock=None, handle_signals=True,
        dsn=None, schema_name=None, ctx_overrides=None) -> int:
    """Run in the foreground until `stop` is set or SIGTERM/SIGINT. The keyword arguments are for tests."""
    clock = clock or SystemClock()
    out = out or make_out(clock)
    stop = stop or threading.Event()
    try:
        dsn = dsn or dbconfig.load_dsn(instance)
        conn = pgdb.connect(dsn, schema=schema_name)
        try:
            schema.ensure_schema(conn)
        finally:
            conn.close()
        ctx = ApiContext(open_session=pg_session_factory(dsn, clock, schema_name=schema_name), clock=clock, **(ctx_overrides or {}))
        server = make_server(ctx, host, instance.port if port is None else port)
    except DatabaseError:
        out("error: screener could not reach its database")
        return 3
    except (ConfigError, OSError) as e:
        out(f"error: screener could not start: {getattr(e, 'reason', None) or type(e).__name__}")
        return 1
    if handle_signals:
        signal.signal(signal.SIGTERM, lambda *_: stop.set())
        signal.signal(signal.SIGINT, lambda *_: stop.set())
    serving = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.2}, name="screener-api", daemon=True)
    bound = server.server_address[1]
    serving.start()
    out(f"screener up on {host}:{bound} (instance {instance.name})")
    if on_ready:
        on_ready(bound)
    stop.wait()
    server.shutdown()
    server.server_close()
    serving.join(timeout=5)
    out("screener stopped")
    return 0


def health(port) -> bool:
    """GET /v1/health on 127.0.0.1 (no proxy): the daemon answers 200."""
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{port}/v1/health", timeout=2) as r:
            return r.status == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def read_pid(instance):
    """The pid in the pidfile when that process is alive, else None (a stale file is removed)."""
    try:
        pid = int(instance.pidfile.read_text().strip())
    except (OSError, ValueError):
        return None
    if pid_alive(pid):
        return pid
    instance.pidfile.unlink(missing_ok=True)
    return None


def run_with_pidfile(instance, out=None, **kwargs) -> int:
    out = out or make_out(kwargs.get("clock"))
    existing = read_pid(instance)
    if existing is not None and existing != os.getpid():
        out(f"error: screener already runs for instance {instance.name} (pid {existing})")
        return 1
    instance.run_dir.mkdir(parents=True, exist_ok=True)
    instance.pidfile.write_text(str(os.getpid()))
    try:
        return run(instance, out, **kwargs)
    finally:
        instance.pidfile.unlink(missing_ok=True)
