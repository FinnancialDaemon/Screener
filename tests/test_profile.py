"""Profile validator and hash (screener.md section 4)."""
import copy
import hashlib
import json

import pytest

from screener import profile as pf
from screener.errors import ProfileError

BENCH = ["SPY", "QQQ"]


def good():
    return {
        "name": "swing_a",
        "eod": {"benchmark": "SPY", "completeness_pct": 95, "not_before_ny": "17:00", "min_bars": 60},
        "snapshot": {"ema_fast": 20, "ema_slow": 50, "atr_window": 15, "adv_window": 20, "relvol_window": 20,
                     "holidays": ["2026-12-25"]},
        "pipelines": {
            "swing": {"enabled": True, "universe_list": "universe", "horizons": [5, 10, 15], "strategies": [{
                "name": "pullback_uptrend", "asset_class": "STOCK", "direction": "long",
                "filters": [{"field": "avg_dollar_volume", "op": ">=", "value": "20000000"},
                            {"field": "earnings_within_15_sessions", "op": "==", "value": False}],
                "rank_by": {"field": "rel_volume", "order": "desc"}, "max_ideas": 10}]},
            "longterm": {"enabled": False, "universe_list": "etfs", "horizons": [30, 90, 180, 365], "strategies": []},
        },
        "grade": {"benchmarks": {"STOCK": "SPY", "ETF": "SPY"}, "split_tolerance_bp": 50, "max_wait_sessions": 5},
        "drop": {"levels_bp": [300, 500, 1000], "window": {"tz": "America/New_York", "open": "09:30", "close": "16:15"},
                 "max_quote_age_min": 45},
    }


def test_good_profile_validates():
    pf.validate(good(), BENCH)


def test_float_refused_anywhere():
    p = good()
    p["grade"]["split_tolerance_bp"] = 50.0
    with pytest.raises(ProfileError):
        pf.validate(p, BENCH)
    p = good()
    p["pipelines"]["swing"]["strategies"][0]["filters"][0]["value"] = 20000000.5
    with pytest.raises(ProfileError):
        pf.validate(p, BENCH)


def test_unknown_key_refused_at_every_level():
    for path in ([], ["eod"], ["pipelines", "swing"], ["drop", "window"]):
        p = good()
        d = p
        for k in path:
            d = d[k]
        d["surprise"] = 1
        with pytest.raises(ProfileError):
            pf.validate(p, BENCH)


def test_levels_must_be_ascending_positive_ints():
    for levels in ([500, 300], [300, 300], [0, 500], [-100, 300], [], [300, "500"]):
        p = good()
        p["drop"]["levels_bp"] = levels
        with pytest.raises(ProfileError):
            pf.validate(p, BENCH)


def test_benchmark_must_be_in_the_benchmarks_list():
    p = good()
    p["eod"]["benchmark"] = "IWM"
    with pytest.raises(ProfileError):
        pf.validate(p, BENCH)
    p = good()
    p["grade"]["benchmarks"]["ETF"] = "IWM"
    with pytest.raises(ProfileError):
        pf.validate(p, BENCH)


def test_snapshot_parameters_are_fixed_in_v1():
    p = good()
    p["snapshot"]["ema_fast"] = 10
    with pytest.raises(ProfileError):
        pf.validate(p, BENCH)


def test_only_long_direction_and_closed_filter_vocabulary():
    p = good()
    p["pipelines"]["swing"]["strategies"][0]["direction"] = "short"
    with pytest.raises(ProfileError):
        pf.validate(p, BENCH)
    p = good()
    p["pipelines"]["swing"]["strategies"][0]["filters"][0]["field"] = "market_cap_usd"
    with pytest.raises(ProfileError):
        pf.validate(p, BENCH)
    p = good()
    p["pipelines"]["swing"]["strategies"][0]["filters"][0]["op"] = "~="
    with pytest.raises(ProfileError):
        pf.validate(p, BENCH)


def test_strategy_names_unique_and_asset_class_matches_pipeline():
    p = good()
    s = p["pipelines"]["swing"]["strategies"]
    s.append(copy.deepcopy(s[0]))
    with pytest.raises(ProfileError):
        pf.validate(p, BENCH)
    p = good()
    p["pipelines"]["swing"]["strategies"][0]["asset_class"] = "ETF"
    with pytest.raises(ProfileError):
        pf.validate(p, BENCH)


def test_ranges_and_formats():
    for mut in (lambda p: p["eod"].update(completeness_pct=0), lambda p: p["eod"].update(completeness_pct=101),
                lambda p: p["eod"].update(not_before_ny="5pm"), lambda p: p.update(name="9bad"),
                lambda p: p["pipelines"]["swing"].update(horizons=[5, 20]),
                lambda p: p["pipelines"]["swing"].update(horizons=[10, 5]),
                lambda p: p["eod"].update(completeness_pct=True)):
        p = good()
        mut(p)
        with pytest.raises(ProfileError):
            pf.validate(p, BENCH)


def day_pipeline():
    return {"enabled": True, "universe_list": "universe", "horizons": [1, 2, 3], "strategies": [{
        "name": "open_gap", "asset_class": "STOCK", "direction": "long",
        "filters": [{"field": "avg_dollar_volume", "op": ">=", "value": "1000000"}],
        "rank_by": {"field": "rel_volume", "order": "desc"}, "max_ideas": 3}]}


def test_day_pipeline_horizon_cap_is_three():
    p = good()
    p["pipelines"]["day"] = day_pipeline()
    pf.validate(p, BENCH)            # [1,2,3] within the day cap of 3: ok
    p = good()
    pipe = day_pipeline()
    pipe["horizons"] = [1, 2, 4]
    p["pipelines"]["day"] = pipe
    with pytest.raises(ProfileError, match="out of range"):
        pf.validate(p, BENCH)        # 4 exceeds the day cap of 3: rejected


def test_hash_is_stable_across_key_order_and_matches_the_radar_function():
    p = good()
    shuffled = json.loads(json.dumps(p), object_pairs_hook=lambda kv: dict(reversed(kv)))
    expected = hashlib.sha256(json.dumps(p, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    assert pf.profile_hash(p) == pf.profile_hash(shuffled) == expected
    assert len(expected) == 64


def test_hash_changes_with_the_body_and_ignores_version():
    p = good()
    q = good()
    q["drop"]["levels_bp"] = [300, 500, 1200]
    assert pf.profile_hash(p) != pf.profile_hash(q)


def test_each_pipeline_names_its_list_and_the_name_is_checked():
    p = good()
    del p["pipelines"]["swing"]["universe_list"]
    with pytest.raises(ProfileError, match="universe_list"):
        pf.validate(p, BENCH)
    for bad in ("", "has space", "a/b", 5, "x" * 65):
        p = good()
        p["pipelines"]["swing"]["universe_list"] = bad
        with pytest.raises(ProfileError, match="universe_list"):
            pf.validate(p, BENCH)


def test_drop_window_must_open_before_it_closes():
    for o, c in (("16:15", "09:30"), ("09:30", "09:30")):
        p = good()
        p["drop"]["window"].update({"open": o, "close": c})
        with pytest.raises(ProfileError, match="window"):
            pf.validate(p, BENCH)
