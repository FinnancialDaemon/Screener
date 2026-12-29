"""`screener grade` (screener.md 7.3): horizons on benchmark sessions, Decimal excess, split safety, atomic and idempotent."""
import copy
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from clifix import configure, go
from runfix import SETTINGS, T0, Env
from screener import grade, jobs
from screener.profile import profile_hash
from screener.store import ProfileRow

D = date(2026, 12, 1)                                        # Tuesday; sessions after: 2,3,4,7,8,9,10,11
DAYS = ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04", "2026-12-07", "2026-12-08", "2026-12-09"]
NOW = datetime(2026, 12, 4, 23, 0, tzinfo=timezone.utc)       # after the close of Dec 4


def profile(horizons=(2, 5), long_h=None, **grade):
    from runfix import make_profile
    p = make_profile()
    body = copy.deepcopy(p.body)
    body["pipelines"]["swing"]["horizons"] = list(horizons)
    if long_h:
        body["pipelines"]["longterm"]["horizons"] = list(long_h)
    body["grade"].update(grade)
    return ProfileRow("swing_a", 1, profile_hash(body), body, T0, True)


def bars(e, sym, closes, days=DAYS, ingest="2026-01-01T00:00:00Z"):
    for d, c in zip(days, closes):
        e.df.add(sym, d, c, ingest, spread=1)


def idea(e, ticker="AAA", ref="100", as_of=D, horizon_class="SWING", n=1):
    i = {"idea_id": f"i_{n:016d}", "as_of": as_of, "ticker": ticker, "asset_class": "STOCK", "horizon_class": horizon_class,
         "strategy": "liquid", "profile_hash": e.profile.hash, "reference_price": Decimal(ref), "snapshot": {},
         "created_at": datetime(2026, 12, 1, 22, 40, tzinfo=timezone.utc), "run_id": 1}
    e.store.ideas.append(i)
    return i


def mk(tmp_path, closes_a=(100, 101, 103, 104), closes_b=(200, 200, 201, 202), **kw):
    e = Env(tmp_path, n=3)
    e.profile = profile(**kw)
    e.df.versions.pop("SPY")
    bars(e, "AAA", closes_a)
    bars(e, "SPY", closes_b)
    e.df.lists["benchmarks"] = ["SPY"]
    idea(e)
    return e


def go_grade(e, **kw):
    return grade.grade_job(e.store, e.profile, e.feeder(), e.hubclient(), e.clock, e.out.append, SETTINGS, **kw)


def test_excess_bp_rounds_half_even():
    assert grade.excess_bp(Decimal("0.0250")) == 2 and grade.excess_bp(Decimal("0.0350")) == 4
    assert grade.excess_bp(Decimal("-0.0250")) == -2 and grade.excess_bp(Decimal("2.5000")) == 250


def test_grades_only_due_horizons_with_decimal_numbers(tmp_path):
    with mk(tmp_path) as e:
        e.clock.set(NOW)
        assert go_grade(e) == 0
        assert [g["horizon_days"] for g in e.store.grades] == [2]            # 2nd session after Dec 1 is Dec 3
        g = e.store.grades[0]
        assert g["as_of_end"] == date(2026, 12, 3)
        assert g["return_pct"] == Decimal("3.0000") and g["benchmark_return_pct"] == Decimal("0.5000")
        assert g["excess_pct"] == Decimal("2.5000") and g["benchmark_ticker"] == "SPY"
        assert g["mfe_pct"] == Decimal("4.0000") and g["mae_pct"] == Decimal("0.0000")      # highs 102,104; lows 100,102 vs base 100
        assert all(isinstance(g[k], Decimal) for k in ("return_pct", "benchmark_return_pct", "excess_pct", "mfe_pct", "mae_pct"))
        assert [(x["kind"], x["ref"], x["payload"]["excess_bp"]) for x in e.hub.stored] == [("idea_graded", "i_0000000000000001:2", 250)]


def test_events_drain_at_end_and_validate(tmp_path):
    with mk(tmp_path) as e:
        e.clock.set(NOW)
        assert go_grade(e) == 0
        assert [x["kind"] for x in e.hub.stored] == ["idea_graded"] and e.store.outbox == []
        assert e.hub.stored[0]["payload"]["url"] == "/v1/ideas/i_0000000000000001/grades"


def test_idempotent_same_day_and_later_day_adds_only_new_horizon(tmp_path):
    with mk(tmp_path, closes_a=(100, 101, 103, 104, 105, 108, 110), closes_b=(200,) * 7) as e:
        e.clock.set(NOW)
        e.df.fail = lambda p, q: None
        # bars through Dec 4 only for the first run
        saved = {s: list(v) for s, v in e.df.versions.items()}
        for s in saved:
            e.df.versions[s] = [v for v in saved[s] if v[0] <= "2026-12-04"]
        assert go_grade(e) == 0 and len(e.store.grades) == 1
        assert go_grade(e) == 0 and len(e.store.grades) == 1 and "already done" in e.out[-1]
        for s in saved:
            e.df.versions[s] = saved[s]
        e.clock.set(datetime(2026, 12, 8, 23, 0, tzinfo=timezone.utc))
        assert go_grade(e) == 0
        assert sorted(g["horizon_days"] for g in e.store.grades) == [2, 5]
        assert e.store.grades[1]["as_of_end"] == date(2026, 12, 8)
        assert [x["ref"] for x in e.hub.stored] == ["i_0000000000000001:2", "i_0000000000000001:5"]


def test_grade_runs_against_a_second_pass_without_duplicate_rows(tmp_path):
    with mk(tmp_path) as e:
        e.clock.set(NOW)
        go_grade(e)
        before = list(e.store.grades)
        e.store.runs.clear()                       # a fresh run row for the same state must not add rows or events
        assert go_grade(e) == 0 and e.store.grades == before and len(e.hub.stored) == 1


def test_end_bar_missing_then_ungradable_after_max_wait(tmp_path):
    with mk(tmp_path, closes_a=(100, 101, 103, 104), max_wait_sessions=0) as e:
        e.df.versions["AAA"] = [v for v in e.df.versions["AAA"] if v[0] != "2026-12-03"]   # AAA lacks the end bar
        e.clock.set(NOW)
        assert go_grade(e) == 0
        assert e.store.grades == []
        assert e.store.runs[-1]["complete"] and e.store.runs[-1]["skipped"] == [
            {"idea_id": "i_0000000000000001", "horizon_days": 2, "reason": "ungradable"}]


def test_end_bar_missing_within_wait_is_skipped_not_failed(tmp_path):
    with mk(tmp_path, closes_a=(100, 101, 103, 104), max_wait_sessions=5) as e:
        e.df.versions["AAA"] = [v for v in e.df.versions["AAA"] if v[0] != "2026-12-03"]
        e.clock.set(NOW)
        assert go_grade(e) == 0 and e.store.grades == []
        assert e.store.runs[-1]["skipped"][0]["reason"] == "end_bar_missing"


def test_split_unexplained_is_base_mismatch_and_explained_uses_rebased_series(tmp_path):
    with mk(tmp_path, closes_a=(25, 25.25, 25.75, 26)) as e:       # history rebased 4:1, frozen reference still 100
        e.clock.set(NOW)
        assert go_grade(e) == 0 and e.store.grades == []
        assert e.store.runs[-1]["skipped"] == [{"idea_id": "i_0000000000000001", "horizon_days": 2, "reason": "base_mismatch"}]
    with mk(tmp_path, closes_a=(25, 25.25, 25.75, 26)) as e:
        e.df.adjustments.append({"symbol": "AAA", "detected_at": "2026-12-02T14:30:00.000000Z", "ratio": 4.0})
        e.clock.set(NOW)
        assert go_grade(e) == 0 and e.store.grades[0]["return_pct"] == Decimal("3.0000")


def test_old_adjustment_before_the_idea_does_not_explain(tmp_path):
    with mk(tmp_path, closes_a=(25, 25.25, 25.75, 26)) as e:
        e.df.adjustments.append({"symbol": "AAA", "detected_at": "2026-11-01T14:30:00.000000Z", "ratio": 4.0})
        e.clock.set(NOW)
        assert go_grade(e) == 0 and e.store.grades == []


def test_within_tolerance_needs_no_adjustment(tmp_path):
    with mk(tmp_path, closes_a=(100.4, 101, 103.4, 104), split_tolerance_bp=50) as e:       # 40 bp off the reference
        e.clock.set(NOW)
        assert go_grade(e) == 0 and len(e.store.grades) == 1
        assert all(p != "/v1/adjustments" for p, _ in e.feed.requests)


def test_feeder_failure_is_atomic_exit_3(tmp_path):
    with mk(tmp_path) as e:
        e.clock.set(NOW)
        e.df.fail = lambda p, q: 500 if p == "/v1/bars" else None
        assert go_grade(e) == 3
        assert e.store.grades == [] and e.store.outbox == [] and e.hub.requests == []
        assert e.store.runs[-1]["complete"] is False and e.store.runs[-1]["error"] == "feeder_unavailable"


def test_long_term_uses_calendar_days_first_session_on_or_after(tmp_path):
    days = ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04", "2026-12-07", "2026-12-08"]
    with Env(tmp_path, n=3) as e:
        e.profile = profile(long_h=(4, 9))
        e.profile.body["pipelines"]["longterm"]["horizons"] = [4, 9]
        e.df.versions.pop("SPY")
        bars(e, "AAA", (100, 101, 102, 103, 104, 110), days)
        bars(e, "SPY", (200,) * 6, days)
        e.df.lists["benchmarks"] = ["SPY"]
        idea(e, horizon_class="LONG_TERM")
        e.clock.set(datetime(2026, 12, 8, 23, 0, tzinfo=timezone.utc))
        assert go_grade(e) == 0
        # Dec 1 + 4 days = Dec 5 (Saturday): first session on or after is Dec 7; +9 = Dec 10: not due
        assert [(g["horizon_days"], g["as_of_end"]) for g in e.store.grades] == [(4, date(2026, 12, 7))]


def test_nothing_pending_completes_with_no_idea_reads(tmp_path):
    with Env(tmp_path, n=3) as e:
        e.profile = profile()
        assert go_grade(e) == 0 and e.store.grades == [] and e.store.runs[-1]["complete"]
        assert not any(p == "/v1/bars" for p, _ in e.feed.requests)


def test_lock_held_exit_3_dry_run_writes_nothing(tmp_path):
    with mk(tmp_path) as e:
        e.clock.set(NOW)
        e.store.lock_busy = True
        assert go_grade(e) == 3 and e.store.runs == []
        e.store.lock_busy = False
        assert go_grade(e, dry_run=True) == 0
        assert e.store.runs == [] and e.store.grades == [] and e.store.outbox == [] and "dry run" in e.text()


def test_cli_gate_no_profile_exit_4_nothing_written(tmp_path):
    from clifix import go
    with mk(tmp_path) as e:
        assert go(e, "grade") == 4 and e.store.runs == [] and e.feed.requests == []


def test_cli_grade_end_to_end(tmp_path):
    with mk(tmp_path) as e:
        configure(e)
        e.store.put_profile(e.profile.body, T0)
        e.store.activate(e.profile.hash, T0)
        e.clock.set(NOW)
        assert go(e, "grade") == 0 and len(e.store.grades) == 1 and len(e.hub.stored) == 1
        assert go(e, "grade", "--dry-run") == 0


def test_cli_missing_settings_exit_4(tmp_path):
    with mk(tmp_path) as e:
        e.store.put_profile(e.profile.body, T0)
        e.store.activate(e.profile.hash, T0)
        assert go(e, "grade") == 4 and e.store.runs == [] and "settings unset" in e.text()


def test_idea_of_a_pipeline_the_profile_no_longer_has_is_skipped_not_a_crash(tmp_path):
    with mk(tmp_path) as e:
        body = copy.deepcopy(e.profile.body)
        del body["pipelines"]["longterm"]                         # optional key; older LONG_TERM ideas stay in the database
        e.profile = ProfileRow("swing_a", 2, profile_hash(body), body, T0, True)
        idea(e, ticker="AAA", horizon_class="LONG_TERM", n=2)
        e.clock.set(NOW)
        assert go_grade(e) == 0
        assert [g["idea_id"] for g in e.store.grades] == ["i_0000000000000001"]
        assert e.store.runs[-1]["complete"] and e.store.runs[-1]["skipped"] == [
            {"idea_id": "i_0000000000000002", "horizon_days": None, "reason": "no_horizons"}]


def test_end_session_day_short_is_the_hth_session_after_as_of():
    from screener.grade import end_session
    idea = {"horizon_class": "DAY/SHORT", "as_of": date(2026, 12, 1)}
    sessions = [date(2026, 12, d) for d in (2, 3, 4, 7, 8, 9)]
    assert end_session(idea, 1, sessions) == date(2026, 12, 2)
    assert end_session(idea, 4, sessions) == date(2026, 12, 7)
    assert end_session(idea, 7, sessions) is None            # not enough sessions: not due yet


def test_day_short_grade_uses_end_session(tmp_path):
    with mk(tmp_path) as e:
        body = copy.deepcopy(e.profile.body)
        body["pipelines"]["day"] = {"enabled": True, "universe_list": "universe",
                                    "horizons": [1, 2], "strategies": []}
        e.profile = ProfileRow(e.profile.name, e.profile.version, profile_hash(body), body,
                               e.profile.created_at, True)
        e.store.ideas = []
        idea(e, horizon_class="DAY/SHORT", n=1)
        e.clock.set(NOW)
        assert go_grade(e) == 0
        got = [(g["horizon_days"], g["as_of_end"]) for g in e.store.grades]
        # DAY/SHORT: h-th benchmark session strictly after as_of (Dec 1)
        assert got == [(1, date(2026, 12, 2)), (2, date(2026, 12, 3))]
