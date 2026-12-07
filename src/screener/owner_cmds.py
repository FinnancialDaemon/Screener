"""The owner's read and queue commands: `runs list`, `ideas show`, `requests list|show|reject`, and the job `coverage`.

All reads are read-only. `requests reject` and `coverage` write only through the store's atomic decision (state + event).
No number here is the owner's: the run list limit follows the API's (default 50, at most 200); the owner's request
numbers come from settings and are refused when unset.
"""
from __future__ import annotations

import json
import re
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from . import coverage, events, jobs_cmd
from .api import DEFAULT_LIMIT, IDEA_RE, MAX_LIMIT, TICKER_RE
from .errors import EXIT_NO_POLICY, EXIT_OK, ScreenerError

CMDS = ("runs", "ideas", "requests", "coverage")
RUN_KINDS = ("screen", "grade", "drop")
REASON_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}\Z")      # a code: it is published and shown to token holders, never free text


def add_parsers(fs) -> None:
    r = fs.add_parser("runs", help="job runs").add_subparsers(dest="runs_cmd", required=True)
    rl = r.add_parser("list", help="newest first")
    rl.add_argument("--kind", choices=RUN_KINDS)
    rl.add_argument("--limit", type=int, help=f"default {DEFAULT_LIMIT}, at most {MAX_LIMIT}")
    rp = r.add_parser("prune", help="delete finished drop runs older than a window the owner names (manual; never automatic)")
    rp.add_argument("--kind", required=True, help="only `drop` is accepted")
    rp.add_argument("--older-than", required=True, metavar="Nd", help="whole days, for example 30d; there is no default")
    i = fs.add_parser("ideas", help="stored ideas").add_subparsers(dest="ideas_cmd", required=True)
    i.add_parser("show", help="one idea with its snapshot and grades").add_argument("id")
    q = fs.add_parser("requests", help="ticker requests (the owner's queue)").add_subparsers(dest="requests_cmd", required=True)
    q.add_parser("list", help="pending symbols with their count")
    q.add_parser("show").add_argument("symbol")
    rj = q.add_parser("reject", help="reject a pending symbol and queue ticker_status")
    rj.add_argument("symbol")
    rj.add_argument("--reason", required=True, help="a code: lowercase letters, digits and _ (for example not_on_coverage)")
    fs.add_parser("coverage", help="settle pending requests: covered when in the universe with enough bars, expired when old")


def _plain(v):
    if isinstance(v, Decimal):
        return format(v, "f")
    if isinstance(v, (date, datetime)):
        return v.isoformat()
    if isinstance(v, dict):
        return {k: _plain(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_plain(x) for x in v]
    return v


def _symbol(text: str) -> str:
    if not TICKER_RE.match(text or ""):
        raise ScreenerError("not a ticker symbol")
    return text


PRUNE_DAYS = re.compile(r"^([1-9][0-9]{0,5})d\Z")


def _prune(args, store, clock, out) -> int:
    """screener.md 9: refuses unless --kind drop. Only finished, error-free runs without a `drops` row are deleted; the age is
    the owner's argument (no default)."""
    if args.kind != "drop":
        raise ScreenerError("runs prune refuses every kind but drop")
    m = PRUNE_DAYS.match(args.older_than)
    if not m:
        raise ScreenerError("--older-than must be whole days like 30d (1 or more)")
    cutoff = clock.now() - timedelta(days=int(m.group(1)))
    gone, kept = store.prune_runs("drop", cutoff)
    out(f"pruned {gone} drop run(s) older than {m.group(1)}d; {kept} kept because a drop row references them")
    return EXIT_OK


def _runs(args, store, clock, out) -> int:
    if args.runs_cmd == "prune":
        return _prune(args, store, clock, out)
    limit = DEFAULT_LIMIT if args.limit is None else args.limit
    if not 1 <= limit <= MAX_LIMIT:
        raise ScreenerError(f"--limit must be 1 to {MAX_LIMIT}")
    rows = store.list_runs(args.kind, limit)
    if args.json:
        out(json.dumps(_plain(rows), sort_keys=True))
        return EXIT_OK
    for r in rows:
        state = "complete" if r["complete"] else ("failed: " + r["error"] if r.get("error") else "incomplete")
        out(f"{r['run_id']:<6} {r['kind']:6} {r['as_of']} read {r['symbols_read']}/{r['symbols_expected']} "
            f"skipped {r['skipped_count']} {state}")
    if not rows:
        out("no runs")
    return EXIT_OK


def _idea(args, store, out) -> int:
    row = store.get_idea(args.id) if IDEA_RE.match(args.id) else None
    if row is None:
        raise ScreenerError("no idea with that id")
    doc = {**row, "grades": store.idea_grades(args.id)}
    if args.json:
        out(json.dumps(_plain(doc), sort_keys=True))
        return EXIT_OK
    out(f"{row['idea_id']}  {row['ticker']}  {row['asset_class']} {row['horizon_class']}  {row['strategy']}  as_of {row['as_of']}"
        f"  reference {format(row['reference_price'], 'f')}")
    out(json.dumps(_plain(row["snapshot"]), indent=2, sort_keys=True))
    for g in doc["grades"]:
        out(f"grade {g['horizon_days']}d: return {format(g['return_pct'], 'f')}%  excess {format(g['excess_pct'], 'f')}%")
    if not doc["grades"]:
        out("not graded yet")
    return EXIT_OK


def _request_line(r) -> str:
    return (f"{r['symbol']:10} {r['state']:9} count {r['count']:<4} first requested {r['first_requested_on']}"
            + (f"  decided {r['decided_on']}" if r.get("decided_on") else "") + (f"  reason {r['reason']}" if r.get("reason") else ""))


def _requests(args, store, clock, out) -> int:
    cmd = args.requests_cmd
    if cmd == "list":
        rows = store.list_requests("pending")
        if args.json:
            out(json.dumps(_plain(rows), sort_keys=True))
        for r in ([] if args.json else rows):
            out(_request_line(r))
        if not rows and not args.json:
            out("no pending requests")
        return EXIT_OK
    sym = _symbol(args.symbol)
    if cmd == "show":
        r = store.get_request(sym)
        if r is None:
            raise ScreenerError("no request for that symbol")
        out(json.dumps(_plain(r), sort_keys=True) if args.json else _request_line(r))
        return EXIT_OK
    if not REASON_RE.match(args.reason):
        raise ScreenerError("the reason must be a code: lowercase letters, digits and _, starting with a letter")
    have = store.get_settings()
    if "outbox.cap" not in have:
        out("requests reject did nothing: settings unset: outbox.cap (screener config set KEY VALUE)")
        return EXIT_NO_POLICY
    r = store.get_request(sym)
    if r is None:
        raise ScreenerError("no request for that symbol")
    if r["state"] != "pending":
        raise ScreenerError(f"that request is {r['state']}, not pending")
    now = clock.now()
    ev = events.ticker_status(sym, "rejected", args.reason, now)
    if not store.decide_request(sym, "rejected", args.reason, now.astimezone(timezone.utc).date(), ev, int(have["outbox.cap"])):
        raise ScreenerError("that request is no longer pending")
    out(f"rejected {sym}: {args.reason}; the event is queued (screener outbox drain delivers it)")
    return EXIT_OK


def _coverage(store, clock, out) -> int:
    got = jobs_cmd._setup("coverage", None, store, out, time.sleep)
    if isinstance(got, int):
        return got
    have, feeder, hub = got
    missing = [k for k in coverage.REQUIRED if k not in have]
    if missing:
        out("coverage did nothing: settings unset: " + ", ".join(missing) + " (screener config set KEY VALUE)")
        return EXIT_NO_POLICY
    store.ensure_ready()
    return coverage.coverage_job(store, feeder, hub, clock, out, have)


def owner_cmd(args, store, clock, out) -> int:
    if args.cmd == "runs":
        return _runs(args, store, clock, out)
    if args.cmd == "ideas":
        return _idea(args, store, out)
    if args.cmd == "requests":
        return _requests(args, store, clock, out)
    return _coverage(store, clock, out)
