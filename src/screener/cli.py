"""`screener ...`: the command line (screener.md section 9). Built so far: profile, config, run, grade, drop, outbox and the
daemon and token commands.

  screener [--home DIR] [--instance NAME] [--port N] [--json] COMMAND
    profile set FILE | validate FILE | use REF | show [REF] | list | example
    config set KEY VALUE [--reason TEXT] | unset KEY [--reason TEXT] | show
    run | grade | drop [--dry-run]    exit 4 when no profile is active or settings are unset (nothing is written)
    outbox status | drain
    runs list [--kind K] [--limit N] | ideas show ID | requests list | show SYM | reject SYM --reason CODE | coverage
    doctor                         read-only checks; 0 ok, 3 database or DataFeeder unreachable, else 1 when a check failed

The profile and the settings are the owner's politics: they change only here, every change appends a history row, and no
command invents a value. `REF` is `name`, `name@version` or a hash prefix. No command takes a secret as an argument.
All output goes through `out`. Exit codes: 0 done, 1 refused or failed, 2 usage, 3 database or dependency unavailable or
job busy, 4 no active profile or settings unset (nothing was done).
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from . import config, doctor, jobs_cmd, owner_cmds, serve_cmds, settings
from .clock import SystemClock
from .errors import (EXIT_FAILED, EXIT_NO_POLICY, EXIT_OK, EXIT_UNAVAILABLE, EXIT_USAGE, ConfigError, DatabaseError,
                     ProfileError, ScreenerError)
from .profile import validate
from .store import open_pg_store

MAX_PROFILE_BYTES = 65536
EXAMPLE_MARK = "EXAMPLE ONLY"

# An illustration of the shape. Its numbers are NOT defaults, are never applied by any command, and `profile set`
# refuses it while the EXAMPLE marker is still in its note.
EXAMPLE_PROFILE = {
    "name": "example_profile",
    "note": EXAMPLE_MARK + ": numbers are illustrative, not defaults, not a recommendation. Edit every value, then remove this marker.",
    "eod": {"benchmark": "SPY", "completeness_pct": 95, "not_before_ny": "17:00", "min_bars": 60},
    "snapshot": {"ema_fast": 20, "ema_slow": 50, "atr_window": 15, "adv_window": 20, "relvol_window": 20,
                 "holidays": ["2026-12-25"]},
    "pipelines": {
        "swing": {"enabled": True, "universe_list": "universe", "horizons": [5, 10, 15], "strategies": [{
            "name": "example_strategy", "asset_class": "STOCK", "direction": "long",
            "filters": [{"field": "avg_dollar_volume", "op": ">=", "value": "20000000"}],
            "rank_by": {"field": "rel_volume", "order": "desc"}, "max_ideas": 10}]},
        "longterm": {"enabled": False, "universe_list": "universe", "horizons": [30, 90, 180, 365], "strategies": []},
    },
    "grade": {"benchmarks": {"STOCK": "SPY", "ETF": "SPY"}, "split_tolerance_bp": 50, "max_wait_sessions": 5},
    "drop": {"levels_bp": [300, 500, 1000], "window": {"tz": "America/New_York", "open": "09:30", "close": "16:15"},
             "max_quote_age_min": 45},
}


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="screener", description="Screener (S5)")
    p.add_argument("--home", help="data directory (default: SCREENER_HOME, else $FINDAEMON_HOME/screener, else ~/.screener)")
    p.add_argument("--instance", help="data set name (default: SCREENER_INSTANCE or 'default')")
    p.add_argument("--port", type=int, help="API port (default: SCREENER_PORT, else 8705; 8805 for instance 'live')")
    p.add_argument("--json", action="store_true", help="JSON output for show and list")
    fs = p.add_subparsers(dest="cmd", required=True)
    pr = fs.add_parser("profile", help="the screening profile (the owner's; changed only here)")
    ps = pr.add_subparsers(dest="profile_cmd", required=True)
    for verb in ("set", "validate"):
        s = ps.add_parser(verb, help="validate FILE" + (", hash it and append a version" if verb == "set" else " only"))
        s.add_argument("file")
        s.add_argument("--benchmarks", help="comma list of the symbols in the DataFeeder list `benchmarks` (default: the symbols the profile names)")
    ps.add_parser("use", help="append an activation row").add_argument("ref")
    sh = ps.add_parser("show")
    sh.add_argument("ref", nargs="?")
    ps.add_parser("list")
    ps.add_parser("example", help="print an example profile (not a default, never applied)")
    c = fs.add_parser("config", help="settings (the owner's; changed only here)")
    cs = c.add_subparsers(dest="config_cmd", required=True)
    cset = cs.add_parser("set")
    cset.add_argument("key")
    cset.add_argument("value")
    cset.add_argument("--reason")
    cun = cs.add_parser("unset")
    cun.add_argument("key")
    cun.add_argument("--reason")
    cs.add_parser("show")
    jobs_cmd.add_run_parser(fs)
    jobs_cmd.add_job_parsers(fs)
    serve_cmds.add_parsers(fs)
    owner_cmds.add_parsers(fs)
    fs.add_parser("doctor", help="read-only checks of the database, token files, DataFeeder, lists and profile")
    return p


def _load_body(path: str) -> dict:
    try:
        with open(path, "rb") as f:
            raw = f.read(MAX_PROFILE_BYTES + 1)
    except OSError:
        raise ProfileError("the profile file cannot be read") from None
    if len(raw) > MAX_PROFILE_BYTES:
        raise ProfileError("the profile file is too large")
    try:
        body = json.loads(raw)
    except ValueError:
        raise ProfileError("the profile file is not valid JSON") from None
    if not isinstance(body, dict):
        raise ProfileError("the profile must be a JSON object")
    return body


def _benchmarks(body: dict, given: str | None) -> list[str]:
    if given:
        return [s.strip().upper() for s in given.split(",") if s.strip()]
    names = []
    eod, grade = body.get("eod"), body.get("grade")
    if isinstance(eod, dict) and isinstance(eod.get("benchmark"), str):
        names.append(eod["benchmark"])
    if isinstance(grade, dict) and isinstance(grade.get("benchmarks"), dict):
        names += [v for v in grade["benchmarks"].values() if isinstance(v, str)]
    return names


def _check_body(args, body: dict) -> None:
    validate(body, _benchmarks(body, args.benchmarks))
    if EXAMPLE_MARK in body.get("note", ""):
        raise ProfileError("this is the example profile: edit it and remove the EXAMPLE note before setting it")


def _ident(r) -> dict:
    return {"name": r.name, "version": r.version, "hash": r.hash}


def _line(r) -> str:
    return f"{r.name} version {r.version} hash {r.hash}"


# ---- profile --------------------------------------------------------------------------------------------------
def _profile(args, factory, instance, clock, out) -> int:
    cmd = args.profile_cmd
    if cmd == "example":
        print(f"# {EXAMPLE_MARK}: not a default, not a recommendation, never applied automatically", file=sys.stderr)
        out(json.dumps(EXAMPLE_PROFILE, indent=2))
        return EXIT_OK
    if cmd == "validate":
        _check_body(args, _load_body(args.file))
        out("valid" + ("" if args.benchmarks else " (benchmark membership checked against the profile's own names only)"))
        return EXIT_OK
    if cmd == "set":
        body = _load_body(args.file)
        _check_body(args, body)
        store = factory(instance, create=True)
        try:
            row, created = store.put_profile(body, clock.now())
        finally:
            store.close()
        out(("stored " if created else "already stored: ") + _line(row) + "; not active (use: screener profile use REF)")
        return EXIT_OK
    store = factory(instance, create=(cmd == "use"))
    try:
        if cmd == "use":
            row = store.resolve_profile(args.ref)
            changed = store.activate(row.hash, clock.now())
            out(("activated " if changed else "already active: ") + _line(row))
        elif cmd == "list":
            rows = store.list_profiles()
            if args.json:
                out(json.dumps([{**_ident(r), "created_at": r.created_at.isoformat(), "active": r.active} for r in rows]))
            for r in ([] if args.json else rows):
                out(f"{r.name:24} v{r.version:<4} {r.hash[:12]}  {r.created_at.isoformat()}  {'ACTIVE' if r.active else ''}".rstrip())
            if not rows and not args.json:
                out("no profiles (screener profile example, then screener profile set FILE)")
        else:                                           # show
            row = store.resolve_profile(args.ref) if args.ref else store.active_profile()
            if row is None:
                out("no active profile; nothing is adopted by default")
                return EXIT_NO_POLICY
            if args.json:
                out(json.dumps({**_ident(row), "active": row.active, "body": row.body}, sort_keys=True))
            else:
                out(_line(row) + (" (active)" if row.active else " (not active)"))
                out(json.dumps(row.body, indent=2, sort_keys=True))
    finally:
        store.close()
    return EXIT_OK


# ---- config ---------------------------------------------------------------------------------------------------
def _file_note(value: str) -> str:
    state = config.secret_file_state(Path(value))
    return {"ok": "file present, mode 600", "missing": "file missing", "bad_mode": "file mode is not 600 (it will be refused)",
            "not_file": "not a regular file"}[state]


def _config(args, factory, instance, clock, out) -> int:
    cmd = args.config_cmd
    store = factory(instance, create=cmd != "show")
    try:
        if cmd == "set":
            value = settings.validate_setting(args.key, args.value)
            changed = store.set_setting(args.key, value, clock.now(), reason=args.reason)
            out(f"{'set' if changed else 'unchanged'}: {args.key} = {value}")
        elif cmd == "unset":
            if args.key not in settings.KEYS:
                raise ConfigError(f"unknown key {args.key!r}; keys: {', '.join(settings.KEYS)}")
            changed = store.unset_setting(args.key, clock.now(), reason=args.reason)
            out(f"{'unset' if changed else 'already unset'}: {args.key}")
        else:
            have = store.get_settings()
            if args.json:
                out(json.dumps({k: have.get(k) for k in settings.KEYS}, sort_keys=True))
            else:
                for k in settings.KEYS:
                    v = have.get(k)
                    out(f"{k:28} " + ("unset" if v is None else v + (f"  [{_file_note(v)}]" if k in settings.FILE_KEYS else "")))
    finally:
        store.close()
    return EXIT_OK


# ---- jobs: the gate is here, the work is in jobs, grade, drop ---------------------------------------------------
def _job(args, factory, instance, clock, out) -> int:
    store = factory(instance, create=False)         # never writes: no schema is created
    try:
        active = store.active_profile()
        if active is not None:
            return jobs_cmd.job_cmd(args, store, active, clock, out)
    finally:
        store.close()
    out(f"no active profile: {args.cmd} did nothing (set one with: screener profile set FILE; screener profile use REF)")
    return EXIT_NO_POLICY


def _owner(args, factory, instance, clock, out) -> int:
    store = factory(instance, create=False)
    try:
        return owner_cmds.owner_cmd(args, store, clock, out)
    finally:
        store.close()


def _outbox(args, factory, instance, out) -> int:
    store = factory(instance, create=False)
    try:
        return jobs_cmd.outbox_cmd(args, store, out)
    finally:
        store.close()


def run(args, instance, *, out, clock, factory) -> int:
    try:
        if args.cmd == "profile":
            return _profile(args, factory, instance, clock, out)
        if args.cmd == "config":
            return _config(args, factory, instance, clock, out)
        if args.cmd in serve_cmds.DAEMON_CMDS or args.cmd in serve_cmds.TOKEN_CMDS:
            return serve_cmds.dispatch(args, instance, out=out, clock=clock, factory=factory)
        if args.cmd in owner_cmds.CMDS:
            return _owner(args, factory, instance, clock, out)
        if args.cmd == "doctor":
            return doctor.doctor(instance, factory, out)
        if args.cmd == "outbox":
            return _outbox(args, factory, instance, out)
        return _job(args, factory, instance, clock, out)
    except DatabaseError as e:
        out(f"error: {e.code}")
        return EXIT_UNAVAILABLE
    except ScreenerError as e:
        out(f"error: {e.reason or e.code}")
        return EXIT_FAILED
    except Exception as e:  # noqa: BLE001 - never a traceback or driver text (it can hold a DSN or a token)
        import psycopg
        if isinstance(e, psycopg.Error):
            out("error: database_unavailable")
            return EXIT_UNAVAILABLE
        out("error: internal_error")
        return EXIT_FAILED


def main(argv=None, out=lambda text="": print(text, flush=True), *, clock=None, sleep=time.sleep, store_factory=None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:
        return EXIT_USAGE if e.code not in (0, None) else EXIT_OK
    try:
        instance = config.get_instance(args.instance, args.home, args.port)
    except ConfigError as e:
        out(f"error: {e.reason}")
        return EXIT_FAILED
    return run(args, instance, out=out, clock=clock or SystemClock(), factory=store_factory or (lambda inst, create: open_pg_store(inst, create=create)))
