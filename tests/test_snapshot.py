"""Snapshot functions against hand-computed fixtures (screener.md 7.2)."""
from datetime import date
from decimal import Decimal

import pytest

from screener import snapshot as sn
from screener.errors import SnapshotError


def bar(ts, h, l, c, v=1000, o=None):
    return {"ts": ts, "open": str(o if o is not None else c), "high": str(h), "low": str(l), "close": str(c), "volume": v}


ATR_BARS = [
    bar("2026-11-30", 10, 8, 9),
    bar("2026-12-01", 11, 9, 10),
    bar("2026-12-02", 12, 10, 11),
    bar("2026-12-03", 13, 9, 12),
    bar("2026-12-04", 12, 11, "11.5"),
]


def test_true_range():
    assert sn.true_ranges(ATR_BARS) == [Decimal(2), Decimal(2), Decimal(4), Decimal(1)]


def test_atr_pct_window_three():
    # mean of last 3 TR (2, 4, 1) = 7/3; / close 11.5 * 100 = 20.2899
    assert sn.q(sn.atr_pct(ATR_BARS, 3), 4) == "20.2899"


def test_atr_needs_enough_bars():
    with pytest.raises(SnapshotError):
        sn.atr_pct(ATR_BARS[:3], 3)


def test_ema_seeded_with_sma_of_first_n():
    closes = [Decimal(x) for x in (1, 2, 3, 4, 5, 6)]
    assert sn.q(sn.ema(closes, 3), 4) == "5.0000"      # seed 2, then 3, 4, 5


def test_ema_needs_n_values():
    with pytest.raises(SnapshotError):
        sn.ema([Decimal(1), Decimal(2)], 3)


def test_rel_volume_and_zero_mean():
    b = [bar("2026-12-0%d" % i, 1, 1, 1, v) for i, v in enumerate((100, 200, 300, 400), 1)]
    assert sn.q(sn.rel_volume(b, 3), 3) == "2.000"
    z = [bar("2026-12-0%d" % i, 1, 1, 1, v) for i, v in enumerate((0, 0, 0, 50), 1)]
    assert sn.rel_volume(z, 3) == Decimal(0)


def test_avg_dollar_volume_half_even_zero_dp():
    b = [bar("2026-12-01", 1, 1, 1001, 1), bar("2026-12-02", 1, 1, 1000, 1)]
    assert sn.q(sn.avg_dollar_volume(b, 2), 0) == "1000"      # 1000.5 -> half-even


def test_sessions_between_weekdays_after_d_minus_holidays():
    d, e = date(2026, 12, 4), date(2026, 12, 9)       # Fri -> Wed: Mon, Tue, Wed
    assert sn.sessions_between(d, e, ()) == 3
    assert sn.sessions_between(d, e, (date(2026, 12, 8),)) == 2
    assert sn.sessions_between(e, d, ()) == 0
    assert sn.sessions_between(d, d, ()) == 0


PARAMS = {"ema_fast": 3, "ema_slow": 4, "atr_window": 3, "adv_window": 3, "relvol_window": 3, "holidays": []}


def test_build_snapshot_has_the_closed_key_set():
    s = sn.build_snapshot(ATR_BARS, date(2026, 12, 4), None, PARAMS, "2026-12-04T21:00:00Z", "ok")
    assert set(s) == sn.SNAPSHOT_KEYS
    assert s["close"] == "11.5000" and s["adjusted_close"] == "11.5000"
    assert s["atr_pct_15"] == "20.2899"
    assert s["next_earnings_date"] is None and s["earnings_within_15_sessions"] is False
    assert s["news_count_3d"] is None
    assert s["bars_as_of"] == "2026-12-04T21:00:00Z"


def test_build_snapshot_earnings_within_window():
    s = sn.build_snapshot(ATR_BARS, date(2026, 12, 4), date(2026, 12, 9), PARAMS, "t", "ok")
    assert s["next_earnings_date"] == "2026-12-09" and s["earnings_within_15_sessions"] is True


def test_extra_key_fails_validation():
    s = sn.build_snapshot(ATR_BARS, date(2026, 12, 4), None, PARAMS, "t", "ok")
    s["market_cap_usd"] = "1"
    with pytest.raises(SnapshotError):
        sn.validate_snapshot(s)


def test_derived_fields_and_null_filter_is_false():
    s = sn.build_snapshot(ATR_BARS, date(2026, 12, 4), date(2026, 12, 9), PARAMS, "t", "ok")
    d = sn.derive(s, date(2026, 12, 4), ())
    assert d["sessions_to_earnings"] == 3
    assert d["close_over_ema20_bp"] is not None and d["ema20_over_ema50_bp"] is not None
    s2 = sn.build_snapshot(ATR_BARS, date(2026, 12, 4), None, PARAMS, "t", "ok")
    d2 = sn.derive(s2, date(2026, 12, 4), ())
    assert d2["sessions_to_earnings"] is None
    f = {"field": "sessions_to_earnings", "op": "<=", "value": "5"}
    assert sn.passes(f, {**s2, **d2}) is False        # null is false, never an error
    assert sn.passes(f, {**s, **d}) is True


@pytest.mark.parametrize("op,value,expect", [(">=", "10", True), (">", "11.5", False), ("<", "12", True), ("==", "11.5", True), ("!=", "11.5", False)])
def test_passes_operators_on_decimals(op, value, expect):
    s = sn.build_snapshot(ATR_BARS, date(2026, 12, 4), None, PARAMS, "t", "ok")
    assert sn.passes({"field": "close", "op": op, "value": value}, {**s, **sn.derive(s, date(2026, 12, 4), ())}) is expect


def test_boolean_filter():
    s = sn.build_snapshot(ATR_BARS, date(2026, 12, 4), date(2026, 12, 9), PARAMS, "t", "ok")
    v = {**s, **sn.derive(s, date(2026, 12, 4), ())}
    assert sn.passes({"field": "earnings_within_15_sessions", "op": "==", "value": True}, v) is True
    assert sn.passes({"field": "earnings_within_15_sessions", "op": "!=", "value": True}, v) is False


# ---- radar port: additive keys (radar-to-screener.md items 1-3; hand-computed, Decimal) ------------------------------------
NEW_KEYS = ("excess_20_pp", "excess_60_pp", "close_over_sma200_bp", "sma50_over_sma200", "range_52w_pos",
            "drawdown_60d_pct", "drawdown_52w_pct", "return_5d_pct", "move_3d_atr")


def day(i):
    return "d%04d" % i          # sortable stand-in; the join is by the ts text, only equality matters


def series(closes, hi=None, lo=None):
    return [bar(day(i), (hi or {}).get(i, c + 1), (lo or {}).get(i, c - 1), c) for i, c in enumerate(closes)]


def snap_of(bars, bench=None):
    return sn.build_snapshot(bars, date(2026, 12, 4), None, PARAMS, "t", "ok", bench_bars=bench)


def test_new_keys_are_in_the_closed_set_and_the_filter_vocabulary():
    assert set(NEW_KEYS) <= sn.SNAPSHOT_KEYS and set(NEW_KEYS) <= sn.NUMERIC_FIELDS
    assert "market_cap_usd" not in sn.SNAPSHOT_KEYS
    s = snap_of(ATR_BARS)
    assert set(s) == sn.SNAPSHOT_KEYS


def test_excess_is_return_minus_benchmark_over_the_same_joined_sessions():
    sym = series([100 + i for i in range(22)])
    bench = series([200] * 21 + [220])
    s = snap_of(sym, bench)
    # sym 121 / 101 - 1 = 19.8020 %, bench 220 / 200 - 1 = 10 %  -> 9.8020 pp
    assert s["excess_20_pp"] == "9.8020" and s["excess_60_pp"] is None
    # a benchmark session missing at index 5 shifts the joined window: 121/100 - 1 = 21 %, bench 10 % -> 11.0000
    gap = [b for b in bench if b["ts"] != day(5)]
    assert snap_of(sym, gap)["excess_20_pp"] == "11.0000"


def test_excess_is_null_without_the_benchmark_bar_of_the_last_session_or_without_a_benchmark():
    sym = series([100 + i for i in range(22)])
    assert snap_of(sym, series([200] * 21))["excess_20_pp"] is None      # benchmark lacks the last session
    assert snap_of(sym)["excess_20_pp"] is None
    assert snap_of(sym, series([200] * 22)[:15])["excess_20_pp"] is None


def test_sma200_keys_and_the_199_bar_null():
    s = snap_of(series(list(range(1, 201))))
    # sma200 = 100.5, sma50 = mean(151..200) = 175.5, close 200
    assert s["close_over_sma200_bp"] == "9900.50" and s["sma50_over_sma200"] == "1.7463"
    short = snap_of(series(list(range(2, 201))))                           # 199 bars
    assert short["close_over_sma200_bp"] is None and short["sma50_over_sma200"] is None
    v = {**short, **sn.derive(short, date(2026, 12, 4), ())}
    assert sn.passes({"field": "close_over_sma200_bp", "op": ">", "value": "0"}, v) is False   # null counts false
    assert sn.passes({"field": "close_over_sma200_bp", "op": "<=", "value": "0"}, v) is False


def test_range_drawdown_return_and_move_3d_atr_hand_computed():
    s = snap_of(series([100] * 251 + [90], hi={100: 120}))
    # hi52 120, lo52 89 (last bar low), hi60 101 (the 120 is older than 60 bars)
    assert s["range_52w_pos"] == "0.0323"            # (90 - 89) / (120 - 89)
    assert s["drawdown_52w_pct"] == "25.0000"        # (1 - 90/120) * 100
    assert s["drawdown_60d_pct"] == "10.8911"        # (1 - 90/101) * 100
    assert s["return_5d_pct"] == "-10.0000"          # 90 / 100 - 1
    # TR of the last three bars: 2, 2, max(2, |91-100|, |89-100|) = 11 -> ATR 5; move 90 - 100 = -10
    assert s["move_3d_atr"] == "-2.0000"


def test_range_keys_need_their_full_windows():
    base = [100] * 250 + [90]
    s251 = snap_of(series(base))
    assert s251["range_52w_pos"] is None and s251["drawdown_52w_pct"] is None and s251["drawdown_60d_pct"] is not None
    s59 = snap_of(series([100] * 58 + [90]))
    assert s59["drawdown_60d_pct"] is None and s59["return_5d_pct"] is not None
    assert snap_of(ATR_BARS)["return_5d_pct"] is None                       # 5 bars: no close 5 sessions back


def test_move_3d_atr_uses_the_existing_mean_true_range():
    # closes 9 10 11 12 11.5: move over 3 sessions = 11.5 - 10 = 1.5; ATR(3) = 7/3 -> 0.642857
    assert snap_of(ATR_BARS)["move_3d_atr"] == "0.6429"


def test_range_with_a_flat_span_is_null_not_a_division_error():
    flat = [bar(day(i), 5, 5, 5) for i in range(252)]
    assert snap_of(flat)["range_52w_pos"] is None
