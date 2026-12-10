"""`screener drop` (screener.md 7.4): first crossing per (ticker, date, level), window, stale and naive quotes, atomic reads."""
from datetime import datetime, timezone
from decimal import Decimal

from clifix import configure, go
from drop_helpers import quote as q
from runfix import SETTINGS, T0, Env
from screener import drop

WED_10 = datetime(2026, 12, 2, 15, 0, tzinfo=timezone.utc)        # 10:00 New York
DAY = "2026-12-02"


def mk(tmp_path, quotes, watch=("AAA",)):
    e = Env(tmp_path, n=3, clock_at=WED_10)
    e.df.lists["priority"] = list(watch)
    e.df.quotes.update(quotes)
    return e


def go_drop(e, **kw):
    return drop.drop_job(e.store, e.profile, e.feeder(), e.hubclient(), e.clock, e.out.append, SETTINGS, **kw)


def test_boundary_exactly_minus_500_crosses_and_two_levels_at_once(tmp_path):
    with mk(tmp_path, {"AAA": q(95.0)}) as e:
        assert go_drop(e) == 0
        assert sorted((d["level"], d["change_bp"]) for d in e.store.drops) == [(300, -500), (500, -500)]
        assert sorted(x["ref"] for x in e.hub.stored) == [f"{DAY}:AAA:300", f"{DAY}:AAA:500"]
        p = [x for x in e.hub.stored if x["ref"].endswith(":500")][0]["payload"]
        assert p == {"price": "95.0", "prev_close": "100", "change_bp": -500, "level": 500, "quote_ts": "2026-12-02T10:00:00",
                     "list": "priority"}
        assert e.store.runs[-1]["complete"] and e.store.runs[-1]["kind"] == "drop"


def test_just_inside_the_level_does_not_cross(tmp_path):
    with mk(tmp_path, {"AAA": q(95.0001)}) as e:                 # -499.99 bp
        assert go_drop(e) == 0
        assert [d["level"] for d in e.store.drops] == [300]


def test_once_per_symbol_day_level_then_only_new_levels(tmp_path):
    with mk(tmp_path, {"AAA": q(95.0)}) as e:
        go_drop(e)
        assert go_drop(e) == 0 and len(e.store.drops) == 2 and len(e.hub.stored) == 2
        e.df.quotes["AAA"] = q(89.0)
        assert go_drop(e) == 0
        assert sorted(d["level"] for d in e.store.drops) == [300, 500, 1000] and len(e.hub.stored) == 3
        assert e.store.drops[-1]["change_bp"] == -1100
        e.clock.set(datetime(2026, 12, 3, 15, 0, tzinfo=timezone.utc))      # next day: levels are new again
        e.df.quotes["AAA"] = q(95.0, ts="2026-12-03T10:00:00")
        assert go_drop(e) == 0 and len(e.store.drops) == 5


def test_naive_timestamp_is_read_as_new_york_and_aware_converted(tmp_path):
    with mk(tmp_path, {"AAA": q(90.0, ts="2026-12-02T10:00:00"), "BBB": q(90.0, ts="2026-12-02T15:00:00Z")}, ("AAA", "BBB")) as e:
        assert go_drop(e) == 0
        assert {d["ticker"] for d in e.store.drops} == {"AAA", "BBB"}
        assert e.store.runs[-1]["skipped"] == []


def test_stale_quotes_and_unparseable_are_skipped(tmp_path):
    quotes = {"AAA": q(90.0, ts="2026-12-01T15:55:00"), "BBB": q(90.0, ts="2026-12-02T09:00:00"), "CCC": q(90.0, ts="garbage")}
    with mk(tmp_path, quotes, ("AAA", "BBB", "CCC")) as e:
        assert go_drop(e) == 0 and e.store.drops == []
        assert [(s["symbol"], s["reason"]) for s in e.store.runs[-1]["skipped"]] == [
            ("AAA", "stale_quote"), ("BBB", "stale_quote"), ("CCC", "quote_ts_unparsed")]


def test_quote_age_boundary_is_max_quote_age_min(tmp_path):
    ok, old = "2026-12-02T09:15:00", "2026-12-02T09:14:59"        # now 10:00 NY, limit 45 min
    with mk(tmp_path, {"AAA": q(90.0, ts=ok), "BBB": q(90.0, ts=old)}, ("AAA", "BBB")) as e:
        go_drop(e)
        assert {d["ticker"] for d in e.store.drops} == {"AAA"}


def test_no_quote_and_null_prev_close_skipped_run_complete(tmp_path):
    with mk(tmp_path, {"BBB": q(90.0, prev=None)}, ("AAA", "BBB")) as e:
        assert go_drop(e) == 0
        assert [(s["symbol"], s["reason"]) for s in e.store.runs[-1]["skipped"]] == [("AAA", "no_quote"), ("BBB", "no_prev_close")]
        assert e.store.runs[-1]["complete"] and e.store.drops == []


def test_outside_window_and_weekend_record_a_complete_run_and_read_nothing(tmp_path):
    with mk(tmp_path, {"AAA": q(90.0)}) as e:
        e.clock.set(datetime(2026, 12, 2, 22, 0, tzinfo=timezone.utc))      # 17:00 NY, after 16:15
        assert go_drop(e) == 0 and "outside window" in e.text()
        e.clock.set(datetime(2026, 12, 5, 15, 0, tzinfo=timezone.utc))      # Saturday
        assert go_drop(e) == 0
        assert [r["complete"] for r in e.store.runs] == [True, True] and e.feed.requests == []


def test_window_edges_are_inclusive(tmp_path):
    with mk(tmp_path, {"AAA": q(90.0, ts="2026-12-02T09:30:00")}) as e:
        e.clock.set(datetime(2026, 12, 2, 14, 30, tzinfo=timezone.utc))     # 09:30 NY
        go_drop(e)
        assert e.store.drops and "outside window" not in e.text()


def test_feeder_error_keeps_earlier_drops_run_incomplete_exit_3(tmp_path):
    with mk(tmp_path, {"AAA": q(90.0), "BBB": q(90.0)}, ("AAA", "BBB")) as e:
        e.df.fail = lambda p, qq: 500 if p == "/v1/quotes/BBB" else None
        assert go_drop(e) == 3
        assert {d["ticker"] for d in e.store.drops} == {"AAA"}
        assert e.store.runs[-1]["complete"] is False and e.store.runs[-1]["error"] == "feeder_unavailable"
        assert e.hub.stored and all(x["subject"] == "AAA" for x in e.hub.stored)


def test_missing_priority_list_records_list_missing(tmp_path):
    with mk(tmp_path, {}) as e:
        del e.df.lists["priority"]
        assert go_drop(e) == 1 and e.store.runs[-1]["error"] == "list_missing"


def test_lock_held_and_dry_run(tmp_path):
    with mk(tmp_path, {"AAA": q(90.0)}) as e:
        e.store.lock_busy = True
        assert go_drop(e) == 3 and e.store.runs == []
        e.store.lock_busy = False
        assert go_drop(e, dry_run=True) == 0
        assert e.store.runs == [] and e.store.drops == [] and e.store.outbox == [] and "AAA" in e.text()


def test_events_queued_when_hub_down_and_drop_row_stays(tmp_path):
    with mk(tmp_path, {"AAA": q(95.0)}) as e:
        e.hub.status = 503
        assert go_drop(e) == 0 and len(e.store.drops) == 2 and len(e.store.outbox) == 2


def test_decimal_only_in_rows(tmp_path):
    with mk(tmp_path, {"AAA": q(95.0)}) as e:
        go_drop(e)
        d = e.store.drops[0]
        assert isinstance(d["price"], Decimal) and isinstance(d["prev_close"], Decimal) and isinstance(d["change_bp"], int)


def test_cli_gate_and_end_to_end(tmp_path):
    with mk(tmp_path, {"AAA": q(95.0)}) as e:
        assert go(e, "drop") == 4 and e.store.runs == [] and e.feed.requests == []
        configure(e)
        assert go(e, "drop") == 0 and len(e.store.drops) == 2 and len(e.hub.stored) == 2


def test_control_characters_in_quote_ts_are_unparsed_not_stored(tmp_path):
    quotes = {"AAA": q(90.0, ts="2026-12-02T10:00:00\n"), "BBB": q(90.0, ts="2026-12-02T10:00:00\x00"),
              "CCC": q(90.0, ts="2026-12-02T10:00:00\x7f")}
    with mk(tmp_path, quotes, ("AAA", "BBB", "CCC")) as e:
        assert go_drop(e) == 0 and e.store.drops == [] and e.hub.stored == []
        assert [s["reason"] for s in e.store.runs[-1]["skipped"]] == ["quote_ts_unparsed"] * 3


def test_non_positive_price_is_skipped_never_a_drop(tmp_path):
    with mk(tmp_path, {"AAA": q(0), "BBB": q(-5.0)}, ("AAA", "BBB")) as e:
        assert go_drop(e) == 0 and e.store.drops == [] and e.hub.stored == []
        assert [(s["symbol"], s["reason"]) for s in e.store.runs[-1]["skipped"]] == [("AAA", "no_prev_close"), ("BBB", "no_prev_close")]
