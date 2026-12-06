"""`screener drop` (screener.md 7.4): detect drops on the `priority` list.

Levels, window and maximum quote age come from the active profile. A drop is recorded once per (ticker, market date, level);
each newly crossed level writes its row and queues its `price_drop` event in one transaction, so drops found before a read
failure stay. Reads are sequential and paced by the feeder client. Decimal only; the change is exact, never rounded before
the comparison.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from decimal import ROUND_HALF_EVEN, Decimal
from zoneinfo import ZoneInfo

from . import events
from .errors import EXIT_FAILED, EXIT_NO_POLICY, EXIT_OK, FeederNotFound
from .jobs import _drain, _Run, _Stop, guarded, locked

BP = Decimal(10000)


def parse_quote_ts(text, tz: ZoneInfo) -> datetime | None:
    """Aware -> converted to `tz`; naive -> read as `tz` (DataFeeder gives the exchange's local time); unparseable -> None."""
    if not isinstance(text, str) or not text or len(text) > events.MAX_STR:
        return None
    if any(ord(c) < 32 or ord(c) == 127 for c in text):      # the provider text is stored and published as it came: no control characters
        return None
    try:
        t = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return t.astimezone(tz) if t.tzinfo else t.replace(tzinfo=tz)


def _hm(text: str) -> time:
    h, m = text.split(":")
    return time(int(h), int(m))


def drop_job(store, profile, feeder, hub, clock, out, settings: dict, *, dry_run: bool = False) -> int:
    """The whole `screener drop` after the policy gate. `hub` may be None (events stay queued)."""
    d = profile.body.get("drop")
    if not isinstance(d, dict) or not d.get("levels_bp"):
        out("drop did nothing: the active profile has no drop levels")
        return EXIT_NO_POLICY

    def go() -> int:
        T0 = clock.now()
        tz = ZoneInfo(d["window"]["tz"])
        r = _Run(store, profile, clock, T0, T0.astimezone(tz).date(), dry_run, kind="drop")
        code = guarded(r, out, lambda: _steps(r, feeder, hub, out, int(settings["outbox.cap"]), d, tz))
        if code != EXIT_OK and not dry_run:
            _drain(store, hub, out)               # drops recorded before the failure are facts: publish them
        return code
    return locked(store, "drop", out, dry_run, go)


def _steps(r, feeder, hub, out, cap, d, tz) -> int:
    store, clock, dry = r.store, r.clock, r.dry
    now = clock.now()
    now_l = now.astimezone(tz)
    today = now_l.date()
    w = d["window"]
    if now_l.weekday() > 4 or not _hm(w["open"]) <= now_l.time() <= _hm(w["close"]):
        out(f"outside window ({w['open']}-{w['close']} {w['tz']}, weekdays); nothing was read")
        if not dry:
            r.begin(today, 0)
            store.finish_run(r.run_id, 0, [], clock.now())
        return EXIT_OK
    try:
        watch = list(dict.fromkeys(feeder.list("priority")))
    except FeederNotFound:
        raise _Stop("list_missing", EXIT_FAILED) from None
    r.begin(today, len(watch))
    levels = sorted(d["levels_bp"])
    max_age = timedelta(minutes=d["max_quote_age_min"])
    known = store.drops_on(today)
    skipped, found, read = [], 0, 0
    for sym in watch:
        try:
            q = feeder.quote(sym)
        except FeederNotFound:
            skipped.append({"symbol": sym, "reason": "no_quote"})
            continue
        read += 1
        price, prev = q.get("price"), q.get("prev_close")
        if price is None or prev is None or prev <= 0 or price <= 0:     # a zero or negative price is a bad quote, not a -100% drop
            skipped.append({"symbol": sym, "reason": "no_prev_close"})
            continue
        qdt = parse_quote_ts(q.get("ts"), tz)
        if qdt is None:
            skipped.append({"symbol": sym, "reason": "quote_ts_unparsed"})
            continue
        if qdt.date() != today or now - qdt > max_age:
            skipped.append({"symbol": sym, "reason": "stale_quote"})
            continue
        change = (price - prev) / prev * BP
        for lv in levels:
            if change > -lv or (sym, lv) in known:
                continue
            bp = int(change.quantize(Decimal(1), rounding=ROUND_HALF_EVEN))
            if dry:
                out(f"  would record {sym} level {lv} (change {bp} bp)")
                found += 1
                continue
            ev = events.price_drop(today.isoformat(), sym, format(price, "f"), format(prev, "f"), bp, lv, q["ts"],
                                   qdt.astimezone(timezone.utc))
            row = {"ticker": sym, "date": today, "level": lv, "price": price, "prev_close": prev, "change_bp": bp,
                   "quote_ts": q["ts"]}
            if store.record_drop(r.run_id, row, ev, cap):
                found += 1
            known.add((sym, lv))
    if dry:
        out(f"dry run {today}: {found} drop(s), {len(skipped)} skipped; nothing written")
        return EXIT_OK
    store.finish_run(r.run_id, read, skipped, clock.now())
    out(f"{today}: {found} new drop(s) over {len(watch)} symbol(s), {len(skipped)} skipped")
    _drain(store, hub, out)
    return EXIT_OK
