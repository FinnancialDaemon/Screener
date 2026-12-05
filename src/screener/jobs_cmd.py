"""CLI side of `screener run`: argument parsing, the settings gate and the clients. The job itself is `jobs.run_job`."""
from __future__ import annotations

import re
import time
from datetime import date

from . import jobs, settings
from .errors import EXIT_NO_POLICY, FeederConfigError, HubConfigError
from .eventhub_client import HubClient
from .feeder_client import FeederClient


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


def run_cmd(args, store, profile, clock, out, *, sleep=time.sleep) -> int:
    have = store.get_settings()
    missing = [k for k in settings.REQUIRED_BY_JOBS if k not in have]
    if missing:
        out("run did nothing: settings unset: " + ", ".join(missing) + " (screener config set KEY VALUE)")
        return EXIT_NO_POLICY
    try:
        feeder = FeederClient(have["datafeeder.url"], have["datafeeder.token_file"], timeout_s=int(have["http.timeout_s"]),
                              max_per_minute=int(have["http.max_calls_per_minute"]), sleep=sleep)
    except FeederConfigError as e:
        out(f"run did nothing: {e.reason}")
        return EXIT_NO_POLICY
    hub = None
    if "eventhub.url" in have and "eventhub.token_file" in have:
        try:
            hub = HubClient(have["eventhub.url"], have["eventhub.token_file"], timeout_s=int(have["http.timeout_s"]))
        except HubConfigError as e:
            out(f"warning: events stay queued: {e.reason}")
    if not args.dry_run:
        store.ensure_ready()
    return jobs.run_job(store, profile, feeder, hub, clock, out, have, as_of_override=args.as_of, dry_run=args.dry_run)
