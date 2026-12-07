"""CLI side of the jobs `run`, `grade`, `drop` and of `outbox`: arguments, the settings gate and the clients. The jobs are
`jobs.run_job`, `grade.grade_job`, `drop.drop_job`."""
from __future__ import annotations

import re
import time
from datetime import date

from . import drop, grade, jobs, outbox, settings
from .errors import EXIT_FAILED, EXIT_NO_POLICY, EXIT_OK, EXIT_UNAVAILABLE, FeederConfigError, HubConfigError
from .eventhub_client import HubClient
from .feeder_client import FeederClient
from .newsfeeder_client import NewsClient


def _day(text: str) -> date:
    import argparse
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        raise argparse.ArgumentTypeError("YYYY-MM-DD")
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError("not a real date") from None


def add_run_parser(fs) -> None:
    p = fs.add_parser("run", help="end-of-day decision, then screen the universe (needs an active profile)")
    p.add_argument("--as-of", type=_day, help="screen this market date (YYYY-MM-DD) instead of the latest benchmark date")
    p.add_argument("--dry-run", action="store_true", help="read and compute; write and publish nothing")
    p.add_argument("--allow-reprofile", action="store_true",
                   help="screen a date that a complete run under another profile already screened (tuning: say so on purpose)")


def add_job_parsers(fs) -> None:
    for job, what in (("grade", "grade the ideas this Screener stored (needs an active profile)"),
                      ("drop", "detect drops on the priority list (needs an active profile)")):
        fs.add_parser(job, help=what).add_argument("--dry-run", action="store_true", help="read and compute; write and publish nothing")
    o = fs.add_parser("outbox", help="events waiting for EventHub")
    os_ = o.add_subparsers(dest="outbox_cmd", required=True)
    os_.add_parser("status", help="queued, refused and capped counts")
    os_.add_parser("drain", help="deliver the queued events now")


def _setup(name, args, store, out, sleep, need_hub=False):
    """(settings, feeder, hub) or an exit code when something owner-set is missing or unusable (nothing is written)."""
    have = store.get_settings()
    missing = [k for k in settings.REQUIRED_BY_JOBS if k not in have]
    if missing:
        out(f"{name} did nothing: settings unset: " + ", ".join(missing) + " (screener config set KEY VALUE)")
        return EXIT_NO_POLICY
    try:
        feeder = FeederClient(have["datafeeder.url"], have["datafeeder.token_file"], timeout_s=int(have["http.timeout_s"]),
                              max_per_minute=int(have["http.max_calls_per_minute"]), sleep=sleep)
    except FeederConfigError as e:
        out(f"{name} did nothing: {e.reason}")
        return EXIT_NO_POLICY
    return have, feeder, _hub(have, out)


def _hub(have, out):
    if "eventhub.url" in have and "eventhub.token_file" in have:
        try:
            return HubClient(have["eventhub.url"], have["eventhub.token_file"], timeout_s=int(have["http.timeout_s"]))
        except HubConfigError as e:
            out(f"warning: events stay queued: {e.reason}")
    return None


def _news(have, out):
    """The optional NewsFeeder client (Standard profile): both `newsfeeder.*` settings must be set; unusable settings warn and
    the run goes on as Basic (news_count_3d null)."""
    if "newsfeeder.url" not in have and "newsfeeder.token_file" not in have:
        return None
    if "newsfeeder.url" not in have or "newsfeeder.token_file" not in have:
        out("warning: newsfeeder needs both newsfeeder.url and newsfeeder.token_file; running without news")
        return None
    try:
        return NewsClient(have["newsfeeder.url"], have["newsfeeder.token_file"], timeout_s=int(have["http.timeout_s"]),
                          max_per_minute=int(have["http.max_calls_per_minute"]))
    except FeederConfigError as e:
        out(f"warning: newsfeeder unusable ({e.reason}); running without news")
        return None


def run_cmd(args, store, profile, clock, out, *, sleep=time.sleep) -> int:
    got = _setup("run", args, store, out, sleep)
    if isinstance(got, int):
        return got
    have, feeder, hub = got
    if not args.dry_run:
        store.ensure_ready()
    return jobs.run_job(store, profile, feeder, hub, clock, out, have, as_of_override=args.as_of, dry_run=args.dry_run,
                        allow_reprofile=args.allow_reprofile, news=_news(have, out))


def job_cmd(args, store, profile, clock, out, *, sleep=time.sleep) -> int:
    """`grade` and `drop`: same gate and clients as `run`."""
    if args.cmd == "run":
        return run_cmd(args, store, profile, clock, out, sleep=sleep)
    got = _setup(args.cmd, args, store, out, sleep)
    if isinstance(got, int):
        return got
    have, feeder, hub = got
    if not args.dry_run:
        store.ensure_ready()
    fn = grade.grade_job if args.cmd == "grade" else drop.drop_job
    return fn(store, profile, feeder, hub, clock, out, have, dry_run=args.dry_run)


def outbox_cmd(args, store, out) -> int:
    """`outbox status` reads only. `outbox drain` needs the EventHub settings; failures keep the rows queued (exit 3)."""
    try:
        counts = store.outbox_counts()
    except Exception:                       # schema or database missing: a fixed text, never driver text (it can hold a DSN)
        out("outbox: not available (database or schema missing)")
        return EXIT_UNAVAILABLE
    if args.outbox_cmd == "status":
        out(f"queued: {counts['queued']}  rejected: {counts['rejected']}  capped: {counts['capped']}")
        return EXIT_OK
    have = store.get_settings()
    missing = [k for k in ("eventhub.url", "eventhub.token_file", "http.timeout_s") if k not in have]
    if missing:
        out("outbox drain did nothing: settings unset: " + ", ".join(missing) + " (screener config set KEY VALUE)")
        return EXIT_NO_POLICY
    hub = _hub(have, out)
    if hub is None:
        return EXIT_NO_POLICY
    res = outbox.drain(store, hub)
    left = store.outbox_counts()["queued"]
    out(f"events: {res.delivered} delivered, {res.rejected} refused, {left} still queued" + (f"; {res.error}" if res.error else ""))
    return EXIT_UNAVAILABLE if res.error else EXIT_OK
