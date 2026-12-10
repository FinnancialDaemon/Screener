"""Snapshot functions: closed key set, derived fields and filters (screener.md 4 and 7.2). Pure, Decimal only."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import ROUND_HALF_EVEN, Decimal

from .errors import SnapshotError

SNAPSHOT_KEYS = frozenset({
    "bars_as_of", "close", "adjusted_close", "atr_pct_15", "avg_dollar_volume", "ema20", "ema50",
    "rel_volume", "next_earnings_date", "earnings_within_15_sessions", "news_count_3d", "data_refs", "quality",
    # additive radar-port keys (screener.md GAP-11); each is null when its window is not fully available
    "excess_20_pp", "excess_60_pp", "close_over_sma200_bp", "sma50_over_sma200", "range_52w_pos",
    "drawdown_60d_pct", "drawdown_52w_pct", "return_5d_pct", "move_3d_atr",
})
RADAR_KEYS = ("excess_20_pp", "excess_60_pp", "close_over_sma200_bp", "sma50_over_sma200", "range_52w_pos",
              "drawdown_60d_pct", "drawdown_52w_pct", "return_5d_pct", "move_3d_atr")
RANGE_SESSIONS = 252                 # 52 weeks
MIN_HISTORY = RANGE_SESSIONS         # bars the run must read for every radar key to be computable
NUMERIC_FIELDS = frozenset({"close", "adjusted_close", "atr_pct_15", "avg_dollar_volume", "ema20", "ema50",
                            "rel_volume", "news_count_3d", "close_over_ema20_bp", "ema20_over_ema50_bp",
                            "sessions_to_earnings"} | set(RADAR_KEYS))
BOOL_FIELDS = frozenset({"earnings_within_15_sessions"})
OPS = (">=", "<=", ">", "<", "==", "!=")


def D(x) -> Decimal:
    return x if isinstance(x, Decimal) else Decimal(str(x))


def q(value: Decimal, dp: int) -> str:
    """Fixed decimal places, half-even; the stored JSON and any hash of it are stable."""
    exp = Decimal(1).scaleb(-dp)
    return format(D(value).quantize(exp, rounding=ROUND_HALF_EVEN), "f")


def true_ranges(bars: list[dict]) -> list[Decimal]:
    out = []
    for prev, cur in zip(bars, bars[1:]):
        h, l, c = D(cur["high"]), D(cur["low"]), D(prev["close"])
        out.append(max(h - l, abs(h - c), abs(l - c)))
    return out


def atr_pct(bars: list[dict], window: int) -> Decimal:
    trs = true_ranges(bars)
    if len(trs) < window:
        raise SnapshotError("not enough bars for ATR")
    mean = sum(trs[-window:], Decimal(0)) / Decimal(window)
    return mean / D(bars[-1]["close"]) * Decimal(100)


def ema(values: list[Decimal], n: int) -> Decimal:
    """alpha = 2/(n+1), seeded with the SMA of the first n values, then iterated."""
    if len(values) < n:
        raise SnapshotError("not enough values for EMA")
    alpha = Decimal(2) / Decimal(n + 1)
    e = sum(values[:n], Decimal(0)) / Decimal(n)
    for v in values[n:]:
        e = v * alpha + e * (Decimal(1) - alpha)
    return e


def avg_dollar_volume(bars: list[dict], window: int) -> Decimal:
    last = bars[-window:]
    if len(last) < window:
        raise SnapshotError("not enough bars for average dollar volume")
    return sum((D(b["close"]) * D(b["volume"]) for b in last), Decimal(0)) / Decimal(window)


def rel_volume(bars: list[dict], window: int) -> Decimal:
    """Volume of the last bar over the mean volume of the `window` sessions before it; 0 if that mean is 0."""
    prior = bars[-1 - window:-1]
    if len(prior) < window:
        raise SnapshotError("not enough bars for relative volume")
    mean = sum((D(b["volume"]) for b in prior), Decimal(0)) / Decimal(window)
    if mean == 0:
        return Decimal(0)
    return D(bars[-1]["volume"]) / mean


def _day(b: dict) -> str:
    return str(b["ts"])[:10]


def excess_pp(bars: list[dict], bench_bars: list[dict] | None, n: int) -> Decimal | None:
    """Return minus benchmark return over the last n joined sessions, in percentage points. Joined = dates both series
    have; the last joined date must be the symbol's last bar. None when that fails or fewer than n+1 joined sessions."""
    if not bench_bars or not bars:
        return None
    bc = {_day(b): D(b["close"]) for b in bench_bars}
    j = [(D(b["close"]), bc[_day(b)]) for b in bars if _day(b) in bc]
    if len(j) < n + 1 or _day(bars[-1]) not in bc:
        return None
    (s1, b1), (s0, b0) = j[-1], j[-1 - n]
    if s0 == 0 or b0 == 0:
        return None
    return (s1 / s0 - b1 / b0) * Decimal(100)


def sma(values: list[Decimal], n: int) -> Decimal | None:
    if len(values) < n:
        return None
    return sum(values[-n:], Decimal(0)) / Decimal(n)


def _q(v: Decimal | None, dp: int) -> str | None:
    return None if v is None else q(v, dp)


def radar_keys(bars: list[dict], bench_bars: list[dict] | None, atr_window: int) -> dict:
    """The additive radar keys. Windows are the key names: 20/60 sessions, SMA50/SMA200, 60 sessions, 252 (52 weeks),
    5 and 3 sessions. No partial window is ever used: a short history gives null."""
    closes = [D(b["close"]) for b in bars]
    close = closes[-1]
    sma200, sma50 = sma(closes, 200), sma(closes, 50)
    out = {
        "excess_20_pp": _q(excess_pp(bars, bench_bars, 20), 4),
        "excess_60_pp": _q(excess_pp(bars, bench_bars, 60), 4),
        "close_over_sma200_bp": _q((close / sma200 - 1) * 10000, 2) if sma200 else None,
        "sma50_over_sma200": _q(sma50 / sma200, 4) if sma200 else None,
        "range_52w_pos": None, "drawdown_52w_pct": None, "drawdown_60d_pct": None,
        "return_5d_pct": None, "move_3d_atr": None,
    }
    if len(bars) >= RANGE_SESSIONS:
        w = bars[-RANGE_SESSIONS:]
        hi, lo = max(D(b["high"]) for b in w), min(D(b["low"]) for b in w)
        if hi > lo:
            out["range_52w_pos"] = q((close - lo) / (hi - lo), 4)
        if hi > 0:
            out["drawdown_52w_pct"] = q((1 - close / hi) * 100, 4)
    if len(bars) >= 60:
        hi60 = max(D(b["high"]) for b in bars[-60:])
        if hi60 > 0:
            out["drawdown_60d_pct"] = q((1 - close / hi60) * 100, 4)
    if len(closes) >= 6 and closes[-6] != 0:
        out["return_5d_pct"] = q((close / closes[-6] - 1) * 100, 4)
    trs = true_ranges(bars)
    if len(closes) >= 4 and len(trs) >= atr_window:
        atr = sum(trs[-atr_window:], Decimal(0)) / Decimal(atr_window)     # the existing simple mean, in price units
        if atr > 0:
            out["move_3d_atr"] = q((close - closes[-4]) / atr, 4)
    return out


def sessions_between(d: date, e: date, holidays) -> int:
    """Weekdays strictly after d up to and including e, minus the owner's holidays."""
    hol = set(holidays)
    n, cur = 0, d
    while cur < e:
        cur += timedelta(days=1)
        if cur.weekday() < 5 and cur not in hol:
            n += 1
    return n


def build_snapshot(bars: list[dict], as_of: date, next_earn: date | None, params: dict,
                   bars_as_of: str, quality: str, news_count: int | None = None,
                   data_refs: tuple = (), bench_bars: list[dict] | None = None) -> dict:
    holidays = [date.fromisoformat(h) if isinstance(h, str) else h for h in params.get("holidays", [])]
    closes = [D(b["close"]) for b in bars]
    close = closes[-1]
    within = next_earn is not None and sessions_between(as_of, next_earn, holidays) <= 15
    snap = {
        "bars_as_of": bars_as_of,
        "close": q(close, 4),
        "adjusted_close": q(close, 4),
        "atr_pct_15": q(atr_pct(bars, params["atr_window"]), 4),
        "avg_dollar_volume": q(avg_dollar_volume(bars, params["adv_window"]), 0),
        "ema20": q(ema(closes, params["ema_fast"]), 4),
        "ema50": q(ema(closes, params["ema_slow"]), 4),
        "rel_volume": q(rel_volume(bars, params["relvol_window"]), 3),
        "next_earnings_date": next_earn.isoformat() if next_earn else None,
        "earnings_within_15_sessions": bool(within),
        "news_count_3d": news_count,
        "data_refs": list(data_refs)[:8],
        "quality": quality,
        **radar_keys(bars, bench_bars, params["atr_window"]),
    }
    validate_snapshot(snap)
    return snap


def validate_snapshot(s: dict) -> None:
    if set(s) != SNAPSHOT_KEYS:
        raise SnapshotError("snapshot keys differ from the closed key set")


def derive(snap: dict, as_of: date, holidays) -> dict:
    """Derived numbers: pure functions of snapshot values and as_of. Null when an input is null."""
    close, e20, e50 = D(snap["close"]), D(snap["ema20"]), D(snap["ema50"])
    out = {
        "close_over_ema20_bp": (close / e20 - 1) * 10000 if e20 != 0 else None,
        "ema20_over_ema50_bp": (e20 / e50 - 1) * 10000 if e50 != 0 else None,
        "sessions_to_earnings": None,
    }
    if snap["next_earnings_date"] is not None:
        hol = [date.fromisoformat(h) if isinstance(h, str) else h for h in holidays]
        out["sessions_to_earnings"] = sessions_between(as_of, date.fromisoformat(snap["next_earnings_date"]), hol)
    return out


def passes(f: dict, values: dict) -> bool:
    """One declarative filter. A null value is false, never an error."""
    field, op, want = f["field"], f["op"], f["value"]
    if op not in OPS:
        raise SnapshotError("bad operator")
    have = values.get(field)
    if have is None:
        return False
    if field in BOOL_FIELDS:
        if op not in ("==", "!="):
            raise SnapshotError("a boolean field takes == or !=")
        return (have is want or have == want) if op == "==" else not (have == want)
    if field not in NUMERIC_FIELDS:
        raise SnapshotError("unknown field")
    a, b = D(have), D(want)
    return {">=": a >= b, "<=": a <= b, ">": a > b, "<": a < b, "==": a == b, "!=": a != b}[op]
