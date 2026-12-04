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
