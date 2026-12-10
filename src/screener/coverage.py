"""`screener coverage` (screener.md 7.5): settle the pending ticker requests against the DataFeeder.

A pending symbol that is in the DataFeeder list `universe` and has at least `requests.min_bars` daily bars becomes `covered`
(`ticker_status covered in_universe`). A pending symbol that is NOT in the universe and is older than `requests.expiry_days`
becomes `expired` (`ticker_status rejected expired`). A symbol already in the universe but still short of bars stays pending
(its backfill is in progress; the spec's `elif` belongs to the universe test). Approval itself is the owner's, elsewhere; this
job never adds a symbol to any list. Both numbers are the owner's, no defaults.
"""
from __future__ import annotations

from datetime import timezone

from . import events
from .errors import EXIT_FAILED, EXIT_OK, EXIT_UNAVAILABLE, FeederError, FeederNotFound
from .jobs import _drain, locked

REQUIRED = ("requests.min_bars", "requests.expiry_days")


def coverage_job(store, feeder, hub, clock, out, settings: dict) -> int:
    min_bars, expiry = int(settings["requests.min_bars"]), int(settings["requests.expiry_days"])
    cap = int(settings["outbox.cap"])

    def go() -> int:
        now = clock.now()
        today = now.astimezone(timezone.utc).date()
        pending = store.list_requests("pending")
        if not pending:
            out("no pending requests")
            return EXIT_OK
        try:
            universe = set(feeder.list("universe"))
            bars = {r.get("symbol"): r.get("bars") for r in feeder.symbols()}
        except FeederNotFound:
            out("coverage failed: list_missing")
            return EXIT_FAILED
        except FeederError as e:
            out("coverage failed: " + ("feeder_unavailable" if e.dependency else "internal_error"))
            return EXIT_UNAVAILABLE if e.dependency else EXIT_FAILED
        covered = expired = 0
        for r in pending:
            sym = r["symbol"]
            if sym in universe:
                n = bars.get(sym)
                if isinstance(n, int) and not isinstance(n, bool) and n >= min_bars:
                    ev = events.ticker_status(sym, "covered", "in_universe", now)
                    covered += store.decide_request(sym, "covered", None, today, ev, cap)
            elif (today - r["first_requested_on"]).days > expiry:
                ev = events.ticker_status(sym, "rejected", "expired", now)
                expired += store.decide_request(sym, "expired", None, today, ev, cap)
        out(f"coverage: {covered} covered, {expired} expired, {len(pending) - covered - expired} still pending")
        _drain(store, hub, out)
        return EXIT_OK
    return locked(store, "coverage", out, False, go)
