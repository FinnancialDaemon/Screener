"""`screener grade` (screener.md 7.3): close-to-close grades of the ideas the Screener stored, per horizon.

Horizons, the benchmark per asset class, the split tolerance and the wait limit all come from the active profile; nothing
here is a default. Reads are current-view (no `asof`: grading uses LATER bars). Atomic: any unreadable input records the run
`complete=false` and writes nothing; all grades and their `idea_graded` events are written in one transaction, append-only,
idempotent per (idea, horizon). Decimal only, ROUND_HALF_EVEN, four decimals.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal

from . import events
from .errors import EXIT_FAILED, EXIT_OK, EXIT_UNAVAILABLE, FeederNotFound
from .jobs import HORIZON, NY, _day, _drain, _list, _Run, _Stop, guarded, locked

PIPELINE = {v: k for k, v in HORIZON.items()}        # SWING -> swing, LONG_TERM -> longterm
Q4 = Decimal("0.0001")
HUNDRED, BP = Decimal(100), Decimal(10000)


def q4(x: Decimal) -> Decimal:
    return x.quantize(Q4, rounding=ROUND_HALF_EVEN)


def excess_bp(excess_pct: Decimal) -> int:
    """The event's integer: excess percent times 100, rounded half-even."""
    return int((excess_pct * 100).quantize(Decimal(1), rounding=ROUND_HALF_EVEN))


def end_session(idea: dict, horizon: int, sessions: list[date]) -> date | None:
    """SWING: the h-th benchmark session strictly after as_of. LONG_TERM: first session on or after as_of + h days. None: not due."""
    if idea["horizon_class"] in ("SWING", "DAY/SHORT"):
        after = [d for d in sessions if d > idea["as_of"]]
        return after[horizon - 1] if len(after) >= horizon else None
    target = idea["as_of"] + timedelta(days=horizon)
    return next((d for d in sessions if d >= target), None)


def grade_job(store, profile, feeder, hub, clock, out, settings: dict, *, dry_run: bool = False) -> int:
    """The whole `screener grade` after the policy gate. `hub` may be None (events stay queued)."""
    def go() -> int:
        T0 = clock.now()
        r = _Run(store, profile, clock, T0, T0.date(), dry_run, kind="grade")
        return guarded(r, out, lambda: _steps(r, feeder, hub, out, int(settings["outbox.cap"])))
    return locked(store, "grade", out, dry_run, go)


def _iso_time(text) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else None


def _steps(r, feeder, hub, out, cap) -> int:
    store, P, clock, dry = r.store, r.P, r.clock, r.dry
    body = P.body
    g = body["grade"]
    benchmarks = _list(feeder, "benchmarks")
    bench = body["eod"]["benchmark"]
    if bench not in benchmarks or any(b not in benchmarks for b in g["benchmarks"].values()):
        raise _Stop("profile_invalid", EXIT_FAILED)
    recent = feeder.bars_one(bench, limit=1)
    if not recent:
        out("no benchmark bars yet; nothing was done")
        return EXIT_UNAVAILABLE
    today = date.fromisoformat(_day(recent[-1]))
    r.guess = today
    real_today = clock.now().astimezone(NY).date()
    if today < real_today:              # D70: warn when the newest data is from an earlier day
        out(f"warning: today {real_today} has no {bench} bar (weekend/holiday or no data yet); "
            f"grading against most recent day {today}")
    if store.has_complete_run("grade", P.hash, today):
        out(f"{today}: already done")
        return EXIT_OK

    pending, skipped = [], []
    for i in store.grading_candidates():
        pipe = body["pipelines"].get(PIPELINE[i["horizon_class"]])
        if pipe is None:                 # the profile has no horizons for this class: say so, never guess some
            skipped.append({"idea_id": i["idea_id"], "horizon_days": None, "reason": "no_horizons"})
            continue
        for h in pipe["horizons"]:
            if h not in i["graded"]:
                pending.append((i, h))
    tickers_all = len({i["ticker"] for i, _ in pending})
    r.begin(today, tickers_all)
    due = []
    series: dict[str, dict[str, dict]] = {}
    if pending:
        first = min(i["as_of"] for i, _ in pending).isoformat()
        for bk in sorted({g["benchmarks"].get(i["asset_class"]) for i, _ in pending} - {None}):
            series[bk] = {_day(b): b for b in feeder.bars_one(bk, start=first)}
    for i, h in pending:
        bk = g["benchmarks"].get(i["asset_class"])
        sessions = sorted(date.fromisoformat(d) for d in series.get(bk, {}))
        end = end_session(i, h, sessions) if bk else None
        if bk is None:
            skipped.append({"idea_id": i["idea_id"], "horizon_days": h, "reason": "no_benchmark"})
        elif end is not None:
            due.append((i, h, bk, end, sum(1 for d in sessions if d > end)))
    bars = {}
    if due:
        bars = feeder.bars(sorted({i["ticker"] for i, *_ in due}), start=min(i["as_of"] for i, *_ in due).isoformat())
    tol = Decimal(g["split_tolerance_bp"])
    adjustments: dict[str, list] = {}
    grades = []
    for i, h, bk, end, since in due:
        iid, why = i["idea_id"], None
        rows = bars.get(i["ticker"]) or []
        by_day = {_day(b): b for b in rows}
        if _day_s(end) not in by_day:
            why = "ungradable" if since > g["max_wait_sessions"] else "end_bar_missing"
        elif _day_s(i["as_of"]) not in by_day:
            why = "no_base_bar"
        elif _day_s(i["as_of"]) not in series[bk]:
            why = "no_benchmark_bar"
        if why is None:
            base = Decimal(by_day[_day_s(i["as_of"])]["close"])
            ref = Decimal(i["reference_price"])
            if base <= 0 or ref <= 0:
                why = "base_mismatch"
            elif abs(base / ref - 1) * BP > tol:
                if i["ticker"] not in adjustments:
                    try:
                        adjustments[i["ticker"]] = feeder.adjustments(i["ticker"])
                    except FeederNotFound:
                        adjustments[i["ticker"]] = []
                if not any((t := _iso_time(a.get("detected_at"))) is not None and t > i["created_at"]
                           for a in adjustments[i["ticker"]]):
                    why = "base_mismatch"            # unexplained: never guess
        if why is not None:
            skipped.append({"idea_id": iid, "horizon_days": h, "reason": why})
            continue
        grades.append((i, h, bk, end, base, by_day, series[bk]))
    out_rows = []
    now = clock.now()
    for i, h, bk, end, base, by_day, bser in grades:
        a, e = _day_s(i["as_of"]), _day_s(end)
        ret = q4((Decimal(by_day[e]["close"]) / base - 1) * HUNDRED)
        bbase, bend = Decimal(bser[a]["close"]), Decimal(bser[e]["close"])
        bret = q4((bend / bbase - 1) * HUNDRED) if bbase > 0 else None
        if bret is None:
            skipped.append({"idea_id": i["idea_id"], "horizon_days": h, "reason": "no_benchmark_bar"})
            continue
        window = [b for d, b in by_day.items() if a < d <= e]
        mfe = q4((max(Decimal(b["high"]) for b in window) / base - 1) * HUNDRED)
        mae = q4((min(Decimal(b["low"]) for b in window) / base - 1) * HUNDRED)
        excess = ret - bret
        row = {"idea_id": i["idea_id"], "horizon_days": h, "as_of_end": end, "return_pct": ret, "benchmark_ticker": bk,
               "benchmark_return_pct": bret, "excess_pct": excess, "mfe_pct": mfe, "mae_pct": mae}
        out_rows.append((row, events.idea_graded(i["idea_id"], i["ticker"], h, excess_bp(excess), now)))
    read = len({i["ticker"] for i, *_ in due})
    if dry:
        out(f"dry run {today}: {len(out_rows)} grade(s) due, {len(skipped)} skipped, {len(pending)} pending; nothing written")
        for row, _ in out_rows:
            out(f"  {row['idea_id']} h={row['horizon_days']} end={row['as_of_end']} excess={row['excess_pct']}")
        return EXIT_OK
    n = store.complete_grade(r.run_id, out_rows, read, skipped, now, cap)
    out(f"{today}: graded, {n} new grade(s), {len(skipped)} pair(s) skipped, {len(pending) - n - sum(1 for k in skipped if k['horizon_days'] is not None)} not yet due "
        f"(profile {P.name} v{P.version})")
    _drain(store, hub, out)
    return EXIT_OK


def _day_s(d: date) -> str:
    return d.isoformat()
