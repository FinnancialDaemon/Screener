"""The commands of the daemon and of tokens, wired into cli.py:

  serve | start | stop | status
  tokens|token create NAME --ttl 30d [--scopes read[,request]] [--file PATH] | list | revoke NAME | rotate NAME [--grace 1h] | audit [--failed] [--limit N]

A token secret is printed (or written to a new mode-600 --file) only by `create` and `rotate`; no command takes a secret as an argument.
Tokens are created only here, at the local CLI. `rotate` and `audit` follow the feeders' tools.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import timezone
from pathlib import Path

from . import daemon
from .auth import AuthError, utc_z, PgTokenRepo, TokenService, write_token_file
from .errors import EXIT_FAILED, EXIT_OK, EXIT_USAGE

START_WAIT_S = 10
STOP_WAIT_S = 15
DAEMON_CMDS = ("serve", "start", "stop", "status")
TOKEN_CMDS = ("tokens", "token")


def add_parsers(fs) -> None:
    fs.add_parser("serve", help="run the REST daemon in the foreground (loopback)")
    fs.add_parser("start", help="start the daemon in the background")
    fs.add_parser("stop", help="stop the background daemon")
    fs.add_parser("status", help="daemon state")
    t = fs.add_parser("tokens", aliases=["token"], help="API tokens (created only here, at the local CLI)")
    ts = t.add_subparsers(dest="tokens_cmd", required=True)
    tc = ts.add_parser("create", help="create a token (shown once)")
    tc.add_argument("name")
    tc.add_argument("--scopes", default="read", help="comma list of read, request (default read)")
    tc.add_argument("--ttl", help="required, for example 30d (maximum 90d)")
    tc.add_argument("--file", help="write the token to this new file (mode 600) instead of printing it")
    ts.add_parser("list")
    ts.add_parser("revoke").add_argument("name")
    tr = ts.add_parser("rotate", help="new secret for a token (shown once); the old one lives on for --grace (at most 1d)")
    tr.add_argument("name", metavar="SELECTOR", help="token name or id")
    tr.add_argument("--grace", help="for example 1h (default none, maximum 1d)")
    tr.add_argument("--file", help="write the new token to this new file (mode 600); prints only the path")
    ta = ts.add_parser("audit", help="token audit rows: endpoint templates and statuses, never a secret")
    ta.add_argument("--failed", action="store_true", help="refusals only")
    ta.add_argument("--limit", type=int, help="the newest N rows")
    ta.add_argument("--user", help="with --json: list the tokens named USER.<service> (status, expiry, calls, last use)")
    ta.add_argument("--json", dest="audit_json", action="store_true", help="with --user: print a JSON list")


def _start(instance, out) -> int:
    pid = daemon.read_pid(instance)
    if pid:
        out(f"screener already runs (pid {pid})")
        return EXIT_FAILED
    instance.logs_dir.mkdir(parents=True, exist_ok=True)
    argv = [sys.executable, "-m", "screener", "--home", str(instance.home), "--instance", instance.name,
            "--port", str(instance.port), "serve"]
    with open(instance.logfile, "ab") as log:
        proc = subprocess.Popen(argv, stdout=log, stderr=log, stdin=subprocess.DEVNULL, start_new_session=True)
    deadline = time.time() + START_WAIT_S
    while time.time() < deadline:
        if proc.poll() is not None:
            out(f"error: screener exited at start (code {proc.returncode}); see {instance.logfile}")
            return EXIT_FAILED
        if daemon.health(instance.port):
            out(f"screener up on 127.0.0.1:{instance.port} (pid {proc.pid})")
            return EXIT_OK
        time.sleep(0.2)
    out(f"error: screener did not answer on port {instance.port} within {START_WAIT_S}s; see {instance.logfile}")
    return EXIT_FAILED


def _stop(instance, out) -> int:
    pid = daemon.read_pid(instance)
    if pid is None:
        out("screener is not running")
        return EXIT_OK
    os.kill(pid, 15)
    deadline = time.time() + STOP_WAIT_S
    while time.time() < deadline:
        if not daemon.pid_alive(pid):
            instance.pidfile.unlink(missing_ok=True)
            out("screener stopped")
            return EXIT_OK
        time.sleep(0.2)
    out(f"error: pid {pid} did not stop within {STOP_WAIT_S}s")
    return EXIT_FAILED


def _db_status(instance, factory, out) -> None:
    """Active profile, outbox counts and last screened as_of; each line degrades alone. Never writes, never shows driver text."""
    try:
        store = factory(instance, create=False)
    except Exception:
        out("database: unavailable")
        return
    try:
        for label, fn in (("profile", _profile_line), ("outbox", _outbox_line), ("last screen as_of", _asof_line)):
            try:
                out(f"{label}: {fn(store)}")
            except Exception:
                out(f"{label}: unavailable")
    finally:
        store.close()


def _profile_line(store) -> str:
    a = store.active_profile()
    return "none active" if a is None else f"{a.name} v{a.version} ({a.hash[:12]})"


def _outbox_line(store) -> str:
    c = store.outbox_counts()
    return f"{c['queued']} queued, {c['rejected']} refused, {c['capped']} capped"


def _asof_line(store) -> str:
    d = store.last_screen_asof()
    return "none" if d is None else str(d)


def _status(instance, out, factory) -> int:
    _db_status(instance, factory, out)
    pid = daemon.read_pid(instance)
    if pid is None:
        out("daemon: not running (screener start)")
    else:
        out(f"daemon: running (pid {pid}, port {instance.port}, health {'ok' if daemon.health(instance.port) else 'NOT ANSWERING'})")
    return EXIT_OK


def _check_token_path(path: Path) -> Path:
    """Refuse a path with `..` or with a symlink in any existing ancestor (judged without following links)."""
    if ".." in path.parts:
        raise AuthError(f"{path} contains '..'; give the real path")
    path = Path(os.path.abspath(path))
    for anc in [path.parent, *path.parent.parents]:
        if os.path.islink(anc):
            raise AuthError(f"{anc} is a symlink; give the real directory")
    return path


def _make_parents(parent: Path) -> None:
    """Create the missing ancestors one by one, each 0700 whatever the umask (existing ones are left as they are)."""
    for d in reversed([a for a in [parent, *parent.parents] if not a.exists()]):
        d.mkdir(mode=0o700)
        os.chmod(d, 0o700)


def _rotate_to_file(svc, selector, grace, path: Path, out) -> None:
    """Rotate with the new secret delivered to `path` inside the transaction. The file is removed only if this call created it
    and the rotation is known not to have committed; if the commit outcome is unknown and the token row changed, it is kept."""
    created: list = []
    state = {"delivered": False}
    old = svc.repo.find(selector)

    def deliver(token):
        try:
            _make_parents(path.parent)
            write_token_file(path, token, created)
        except OSError:
            raise AuthError(f"cannot write the token file {path}; nothing was rotated") from None
        state["delivered"] = True

    def unlink():
        if created:
            try:
                path.unlink()
            except OSError:
                pass

    try:
        svc.rotate(selector, grace, deliver)
    except BaseException:
        if not state["delivered"]:
            unlink()                                  # failed before the commit was attempted
            raise
        try:                                          # the commit itself (or later) failed: did the rotation land?
            now = svc.repo.find(selector)
            live = old is not None and now is not None and now.secret_sha256 == old.secret_sha256
        except Exception:
            live = False
        if live:
            unlink()
            raise
        if created:
            out(f"error: the commit outcome is unknown; the token file was kept at {path} (check `tokens list`, then use or remove it)")
        raise AuthError("rotation outcome unknown") from None


def _tokens(args, instance, factory, clock, out) -> int:
    cmd = args.tokens_cmd
    path = None
    if cmd == "create" and not (args.ttl or "").strip():
        out("usage error: tokens create needs --ttl (for example --ttl 30d, maximum 90d)")
        return EXIT_USAGE
    if cmd == "audit" and (bool(args.user is not None) != bool(args.audit_json)
                           or (args.user is not None and (args.failed or args.limit is not None))):
        out("usage error: tokens audit: --user NAME and --json go together and take no --failed or --limit")
        return EXIT_USAGE
    if cmd in ("create", "rotate") and args.file is not None:
        if not args.file.strip():
            raise AuthError("--file needs a path")
        path = _check_token_path(Path(args.file).expanduser())
        if os.path.lexists(path):
            raise AuthError(f"{path} already exists; remove it first")
    store = factory(instance, create=(cmd != "list"))
    try:
        svc = TokenService(getattr(store, "token_repo", None) or PgTokenRepo(store.conn), clock)
        if cmd == "create":
            token_id, token = svc.create(args.name, args.scopes, ttl=args.ttl)
            if path:
                try:
                    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    write_token_file(path, token)
                except OSError:
                    svc.revoke(token_id)            # a token nobody holds must not stay active
                    raise AuthError(f"cannot write the token file {path}; the token was revoked") from None
                out(f"token {args.name} written to {path} (mode 600); it is not shown")
            else:
                out(token)
                out("this is the only time the token is shown; give it to its holder as a Bearer token")
        elif cmd == "rotate":
            if path:
                _rotate_to_file(svc, args.name, args.grace, path, out)
                out(str(path))
            else:
                _, token = svc.rotate(args.name, args.grace)
                out(token)
                out("this is the only time the token is shown; redirect it to the holder's file (the old secret ends after the grace)")
        elif cmd == "audit" and args.user is not None:
            out(json.dumps(svc.audit_user(args.user)))
        elif cmd == "audit":
            if args.limit is not None and args.limit < 1:
                raise AuthError("--limit must be 1 or more")
            for at, tid, action, endpoint, status in svc.audit(args.failed, args.limit):
                out(f"{utc_z(at)} {tid or '-':16} {action:14} {endpoint or '-'} {status if status is not None else '-'}")
        elif cmd == "list":
            now = clock.now()
            for t in svc.list():
                out(f"{t.name:20} {t.id} {t.status(now):8} scopes={','.join(t.scopes)} expires={t.expires_at.astimezone(timezone.utc):%Y-%m-%d}")
        else:
            out(f"revoked {svc.revoke(args.name)}")
    finally:
        store.close()
    return EXIT_OK


def dispatch(args, instance, *, out, clock, factory) -> int:
    """Run a daemon or token command. Errors are raised as ScreenerError for cli.run to report."""
    if args.cmd == "serve":
        return daemon.run_with_pidfile(instance, None)
    if args.cmd == "start":
        return _start(instance, out)
    if args.cmd == "stop":
        return _stop(instance, out)
    if args.cmd == "status":
        return _status(instance, out, factory)
    return _tokens(args, instance, factory, clock, out)
