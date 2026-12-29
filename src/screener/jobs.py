"""`screener run`: end-of-day decision, then screen (screener.md 7.1 and 7.2). Deterministic, no model.

D is always the most recent benchmark-bar day, whatever the wall clock (D70, 2026-12-20): no market-hours gate.
A stale D (weekend/holiday) or a run before the profile's `not_before_ny` prints a warning; only the
completeness threshold can still hold the day open.

Point-in-time: every screening read carries `end=D` and `asof=T0` (the run's start instant, stored in `runs.bars_as_of` and in
every snapshot). Atomic: any unreadable input records the run `complete=false` with a fixed error code and publishes
nothing; ideas and their events are written in one transaction. Exit codes: 0 done or already done, 1 failed,
3 waiting, lock held or dependency down. (2 and 4 are decided before this module is called.)

News (Standard, optional): with a NewsClient, `news_count_3d` is counted for candidates that passed every other filter, then the
filters on it are re-evaluated before ranking; without one, or when NewsFeeder fails, it is null and filters on it are false (the
run stays complete and `skipped` notes `news_unavailable`). Grade and drop: grade.py, drop.py.
"""
from __future__ import annotations

import hashlib
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from . import events, outbox, snapshot
from .errors import (EXIT_FAILED, EXIT_NO_POLICY, EXIT_OK, EXIT_UNAVAILABLE, DatabaseError, FeederError, FeederNotFound, ScreenerError)

NY = ZoneInfo("America/New_York")
EARNINGS_DAYS = 40                    # calendar window ahead of D (spec W = 40, route maximum 93)
EARNINGS_LIMIT = 5000
RECENT_BARS = 30                      # newest benchmark bars read to find D
_RANK = {"n/a": 0, "official": 0, "delayed": 1, "unofficial": 2}
HORIZON = {"swing": "SWING", "longterm": "LONG_TERM", "day": "DAY/SHORT"}


class _Stop(Exception):
    def __init__(self, code: str, exit_code: int):
        super().__init__(code)
        self.code, self.exit_code = code, exit_code


def worst_quality(seen) -> str:
    """unofficial over delayed over n/a (official ranks with n/a)."""
    best = "n/a"
    for q in seen:
        if _RANK.get(q, 0) > _RANK[best]:
            best = q
    return best


def asof_text(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def idea_id(as_of: date, ticker: str, strategy: str, profile_hash: str) -> str:
    return "i_" + hashlib.sha256(f"{as_of.isoformat()}|{ticker}|{strategy}|{profile_hash}".encode()).hexdigest()[:16]


def _day(bar) -> str:
    return str(bar["ts"])[:10]


def _has_day(rows, d: date) -> bool:
    iso = d.isoformat()
    return any(_day(b) == iso for b in rows)


def _rank_key(order: str, value):
    """Sort key: valued rows first (asc or desc), null last, ticker ascending as the tie-break is added by the caller."""
    return (value is None, 0 if value is None else (-value if order == "desc" else value))


def earliest_confirmed(items: list) -> dict:
    """symbol -> earliest report date among entries with confirmed true; unconfirmed (or unflagged) entries are ignored."""
    out: dict = {}
    for it in items:
        if it.get("confirmed") is True:
            d = date.fromisoformat(str(it["report_date"])[:10])
            if it["symbol"] not in out or d < out[it["symbol"]]:
                out[it["symbol"]] = d
    return out


def screen_candidates(profile_body: dict, as_of: date, pipeline_lists: dict, bars: dict, next_earn: dict, bars_as_of: str,
                      quality: str, refs: list, news=None):
    """Pure. `pipeline_lists` maps each enabled pipeline to the symbols of its own list; a strategy only ever sees its own
    pipeline's symbols, so the pipeline (not the symbol) fixes the asset class. Returns (kept, skipped) with
    kept = [(pipeline, strategy, symbol, snapshot, close_bar)] after filters, ranking and max_ideas, in strategy order."""
    p = profile_body
    universe = list(dict.fromkeys(s for syms in pipeline_lists.values() for s in syms))
    min_bars = p["eod"]["min_bars"]
    holidays = p["snapshot"].get("holidays", [])
    strategies = [(name, st) for name, pipe in p["pipelines"].items() if pipe["enabled"] for st in pipe["strategies"]]
    skipped, cands = [], {}
    for sym in universe:
        b = bars.get(sym) or []
        if not b:
            skipped.append({"symbol": sym, "reason": "no_data"})
            continue
        if _day(b[-1]) != as_of.isoformat():
            skipped.append({"symbol": sym, "reason": "no_bar_for_day"})
            continue
        if len(b) < min_bars:
            skipped.append({"symbol": sym, "reason": "insufficient_history"})
            continue
        try:
            snap = snapshot.build_snapshot(b, as_of, next_earn.get(sym), p["snapshot"], bars_as_of, quality,
                                           data_refs=tuple(refs), bench_bars=bars.get(p["eod"]["benchmark"]))
        except ScreenerError:
            skipped.append({"symbol": sym, "reason": "insufficient_history"})
            continue
        values = {**snap, **snapshot.derive(snap, as_of, holidays)}
        for pname, st in strategies:
            if sym in pipeline_lists.get(pname, ()) and all(snapshot.passes(f, values) for f in st["filters"]
                                                            if f["field"] != "news_count_3d"):
                cands.setdefault((pname, st["name"]), []).append((sym, snap, values, b[-1]))
    if news is not None or any(f["field"] == "news_count_3d" for _, st in strategies for f in st["filters"]):
        _news_pass(cands, {(pn, st['name']): st['filters'] for pn, st in strategies}, news, skipped, as_of, holidays)
    kept = []
    for pname, st in strategies:
        rows = cands.get((pname, st["name"]), [])
        field, order = st["rank_by"]["field"], st["rank_by"]["order"]
        rows.sort(key=lambda r: (_rank_key(order, None if r[2].get(field) is None else snapshot.D(r[2][field])), r[0]))
        for sym, snap, _, bar in rows[:st["max_ideas"]]:
            kept.append((pname, st, sym, snap, bar))
    return kept, skipped


def _news_pass(cands: dict, filters: dict, news, skipped: list, as_of: date, holidays) -> None:
    """Fill news_count_3d once per distinct candidate symbol, then drop the candidates whose news filters now fail.
    `news(sym)` returns (count, refs) or raises FeederError: after the first failure no further call is made and every
    remaining candidate keeps null (its news filters are false) and is noted `news_unavailable`."""
    got: dict = {}
    down = news is None
    for sym in dict.fromkeys(r[0] for rows in cands.values() for r in rows):
        if not down:
            try:
                got[sym] = news(sym)
            except FeederError:
                down = True
        if sym not in got and news is not None:
            skipped.append({"symbol": sym, "reason": "news_unavailable"})
    for sym, (count, refs) in got.items():                    # one snapshot object per symbol, shared by its strategies
        snap = next(r[1] for rows in cands.values() for r in rows if r[0] == sym)
        snap["news_count_3d"] = count
        snap["data_refs"] = (snap["data_refs"] + refs)[:8]
    for key, rows in cands.items():
        flt = [f for f in filters[key] if f["field"] == "news_count_3d"]
        cands[key] = [(sym, snap, vals, bar) for sym, snap, vals, bar in
                      ((sym, snap, {**snap, **snapshot.derive(snap, as_of, holidays)}, bar) for sym, snap, _, bar in rows)
                      if all(snapshot.passes(f, vals) for f in flt)]


def run_job(store, profile, feeder, hub, clock, out, settings: dict, *, as_of_override: date | None = None,
            dry_run: bool = False, allow_reprofile: bool = False, news=None) -> int:
    """The whole `screener run` after the policy gate. `profile` is a ProfileRow; `hub` may be None (events stay queued)."""
    return locked(store, "run", out, dry_run, lambda: _run(store, profile, feeder, hub, clock, out, settings, as_of_override, dry_run, allow_reprofile, news))


def locked(store, kind: str, out, dry_run: bool, fn) -> int:
    """Run `fn` under the advisory lock of job `kind` (a dry run takes none); exit 3 when another process holds it."""
    if dry_run:
        return fn()
    if not store.try_job_lock(kind):
        out(f"another {kind} job holds the lock; nothing was done")
        return EXIT_UNAVAILABLE
    try:
        return fn()
    finally:
        store.release_job_lock(kind)


def guarded(r, out, fn) -> int:
    """Run `fn`; any failure is recorded against the run `r` with a fixed code and mapped to an exit code."""
    try:
        return fn()
    except _Stop as s:
        out(f"run failed: {s.code}")
        r.fail(s.code)
        return s.exit_code
    except FeederError as e:
        code = "feeder_unavailable" if e.dependency else "internal_error"
        out(f"run failed: {code}")
        r.fail(code)
        return EXIT_UNAVAILABLE if e.dependency else EXIT_FAILED
    except ScreenerError as e:
        if e.code == "database_unavailable":
            raise
        out(f"run failed: internal_error ({e.code})")
        r.fail("internal_error")
        return EXIT_FAILED
    except Exception as e:  # noqa: BLE001 - nothing unexpected may leave a run unrecorded or print driver/exception text
        import psycopg
        if isinstance(e, psycopg.Error):
            raise DatabaseError("database_unavailable") from None      # the CLI maps it to exit 3 without driver text
        out("run failed: internal_error")
        try:
            r.fail("internal_error")
        except psycopg.Error:
            raise DatabaseError("database_unavailable") from None
        return EXIT_FAILED


def _drain(store, hub, out) -> None:
    if hub is None:
        counts = store.outbox_counts()
        out(f"eventhub is not configured: {counts['queued']} event(s) stay queued (screener config set eventhub.url / eventhub.token_file)")
        return
    r = outbox.drain(store, hub)
    out(f"events: {r.delivered} delivered, {r.rejected} refused" + (f"; not delivered: {r.error} (kept queued)" if r.error else ""))


class _Run:
    """State of one run: lets any failure be recorded against the run row (created lazily)."""

    def __init__(self, store, P, clock, T0, guess, dry, kind="screen"):
        self.store, self.P, self.clock, self.T0, self.guess, self.dry, self.kind = store, P, clock, T0, guess, dry, kind
        self.run_id = None

    def begin(self, as_of, expected: int) -> None:
        if not self.dry:
            self.run_id = self.store.begin_run(self.kind, self.P.hash, as_of, self.T0, self.T0, expected)

    def fail(self, code: str) -> None:
        if self.dry:
            return
        if self.run_id is None:
            self.begin(self.guess, 0)
        self.store.fail_run(self.run_id, code, self.clock.now())


def _run(store, P, feeder, hub, clock, out, settings, override, dry, allow_reprofile=False, news=None) -> int:
    T0 = clock.now()
    r = _Run(store, P, clock, T0, override or T0.astimezone(NY).date(), dry)
    return guarded(r, out, lambda: _steps(r, feeder, hub, out, int(settings["outbox.cap"]), override, allow_reprofile, news))


def _list(feeder, name: str) -> list[str]:
    try:
        syms = list(dict.fromkeys(feeder.list(name)))
    except FeederNotFound:
        raise _Stop("list_missing", EXIT_FAILED) from None
    if not syms:
        raise _Stop("list_missing", EXIT_FAILED)
    return syms


def _steps(r, feeder, hub, out, cap, override, allow_reprofile=False, news=None) -> int:
    store, P, clock, T0, dry = r.store, r.P, r.clock, r.T0, r.dry
    body = P.body
    today = T0.astimezone(NY).date()
    unnamed = [f"pipelines.{n}.universe_list" for n, pipe in body["pipelines"].items()
               if pipe["enabled"] and "universe_list" not in pipe]
    if unnamed:
        out("run did nothing: the active profile does not name the list each pipeline screens: " + ", ".join(unnamed)
            + " (set a new profile version with that key, then: screener profile use REF)")
        return EXIT_NO_POLICY
    universe, benchmarks = _list(feeder, "universe"), _list(feeder, "benchmarks")
    pipeline_lists = {n: _list(feeder, pipe["universe_list"]) for n, pipe in body["pipelines"].items()
                      if pipe["enabled"] and pipe["strategies"]}
    members = set(universe)
    if any(s not in members for syms in pipeline_lists.values() for s in syms):
        raise _Stop("profile_invalid", EXIT_FAILED)             # completeness is judged on `universe`: a pipeline list must sit inside it
    bench = body["eod"]["benchmark"]
    if bench not in benchmarks or any(b not in benchmarks for b in body["grade"]["benchmarks"].values()):
        raise _Stop("profile_invalid", EXIT_FAILED)

    # 1. which day
    if override:
        D = override
    else:
        recent = feeder.bars_one(bench, limit=RECENT_BARS)
        if not recent:
            out("no benchmark bars yet; nothing was done")
            return EXIT_UNAVAILABLE
        D = date.fromisoformat(max(_day(b) for b in recent))
        r.guess = D
        last = store.eod_latest()
        if last is not None and not dry:
            sessions = sorted({date.fromisoformat(_day(b)) for b in recent})
            stale = [d for d in sessions if last <= d < D and ((store.eod_mark(d) or {"state": "waiting"})["state"] == "waiting")]
            if stale:
                store.mark_missed(stale, clock.now())
    r.guess = D
    if D < today:                       # D70: no market clock gate; say when the data is stale
        out(f"warning: today {today} has no {bench} bar (weekend/holiday or no data yet); "
            f"using most recent day {D}")
    nb = body["eod"]["not_before_ny"]
    if D == today and T0.astimezone(NY).strftime("%H:%M") < nb:
        out(f"warning: before not_before_ny {nb} New York; the {D} bar may be provisional")
    mark = store.eod_mark(D)
    closed = mark is not None and mark["state"] == "closed"
    if closed and store.has_complete_run("screen", P.hash, D):
        out(f"{D}: already done")
        return EXIT_OK
    if not dry and not allow_reprofile and store.has_complete_run_other_profile("screen", P.hash, D):
        out(f"{D}: already screened under another profile; screening it again is tuning. Nothing was done "
            "(to do it on purpose: screener run --as-of D --allow-reprofile)")
        return EXIT_FAILED

    # 2. completeness
    if not closed:
        have = 0
        for sym, rows in feeder.bars(universe, start=D.isoformat(), end=D.isoformat()).items():
            have += _has_day(rows, D)
        bench_ok = _has_day(feeder.bars_one(bench, start=D.isoformat(), end=D.isoformat()), D)
        if have * 100 < body["eod"]["completeness_pct"] * len(universe) or not bench_ok:
            if not dry:
                store.set_eod_waiting(D, have, len(universe), clock.now())
            out(f"{D}: waiting ({have} of {len(universe)} symbols have the bar" + ("" if bench_ok else "; benchmark bar missing") + ")")
            return EXIT_UNAVAILABLE
        if not dry:
            now = clock.now()
            ev = events.eod_closed(D.isoformat(), have, len(universe), now)
            if store.close_eod(D, have, len(universe), now, ev, cap):
                out(f"{D}: day closed ({have} of {len(universe)})")
            _drain(store, hub, out)

    # 3. screen
    symbols = list(dict.fromkeys(universe + benchmarks))
    r.begin(D, len(symbols))
    feeder.reset_trace()
    bars_as_of = asof_text(T0)
    lookback = max(body["eod"]["min_bars"], body["snapshot"]["ema_slow"] + 10, 60, snapshot.MIN_HISTORY)
    bars = feeder.bars(symbols, end=D.isoformat(), limit=lookback, asof=bars_as_of)
    cal = feeder.earnings_calendar((D + timedelta(days=1)).isoformat(), (D + timedelta(days=EARNINGS_DAYS)).isoformat(),
                                   limit=EARNINGS_LIMIT)
    if cal["truncated"]:
        raise _Stop("earnings_truncated", EXIT_FAILED)
    next_earn = earliest_confirmed(cal["items"])
    refs = feeder.refs[:8]
    quality = worst_quality(feeder.qualities)
    count = None
    if news is not None:
        def count(sym):
            before = len(news.refs)
            n = news.count_news(sym, D, T0)
            return n, news.refs[before:]
    kept, skipped = screen_candidates(body, D, pipeline_lists, bars, next_earn, bars_as_of, quality, refs, count)
    read = sum(1 for s in symbols if bars.get(s))
    if dry:
        out(f"dry run {D}: {len(kept)} candidate(s), {len(skipped)} skipped; nothing written")
        for _, st, sym, _, _ in kept:
            out(f"  {sym} {st['name']}")
        return EXIT_OK
    now = clock.now()
    ideas = []
    for pname, st, sym, snap, bar in kept:
        iid = idea_id(D, sym, st["name"], P.hash)
        ideas.append(({"idea_id": iid, "as_of": D, "ticker": sym, "asset_class": st["asset_class"],
                       "horizon_class": HORIZON[pname], "strategy": st["name"], "profile_hash": P.hash,
                       "reference_price": snapshot.D(bar["close"]).quantize(Decimal("0.000001")), "snapshot": snap,
                       "created_at": now},
                      events.idea_published(iid, sym, HORIZON[pname], st["name"], st["asset_class"],
                                            f"{P.name}@{P.version}", now)))
    n = store.complete_screen(r.run_id, ideas, read, skipped, now, cap)
    out(f"{D}: screened, {n} new idea(s), {len(skipped)} symbol(s) skipped (profile {P.name} v{P.version})")
    _drain(store, hub, out)
    return EXIT_OK
