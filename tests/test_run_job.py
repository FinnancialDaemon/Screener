"""`screener run`: EOD rule (5), point-in-time (6), atomic runs (7) of screener.md section 12, plus idea storage."""
import copy
from datetime import date, datetime, timedelta, timezone

import pytest

from runfix import D, INGEST_D, SETTINGS, T0, Env, make_profile
from screener import jobs, snapshot
from screener.feeder_client import FeederClient


def kinds(store):
    return [e["kind"] for _, e in store.outbox]


# ---- 5. end of day -----------------------------------------------------------------------------------------------
@pytest.mark.parametrize("with_bar,code", [(95, 0), (94, 3)])
def test_completeness_boundary_95_of_100(tmp_path, with_bar, code):
    with Env(tmp_path, with_bar=with_bar) as e:
        assert e.run() == code
        mark = e.store.marks[D]
        if code == 0:
            assert mark["state"] == "closed" and mark["symbols_with_bar"] == 95
            assert e.store.runs[0]["complete"] and len(e.store.ideas) == 3
        else:
            assert mark["state"] == "waiting" and mark["symbols_with_bar"] == 94
            assert e.store.runs == [] and e.store.ideas == [] and e.store.outbox == [] and e.hub.requests == []


def test_benchmark_bar_missing_waits_even_when_universe_complete(tmp_path):
    with Env(tmp_path) as e:
        e.df.versions["SPY"] = [v for v in e.df.versions["SPY"] if v[0] != D.isoformat()]
        e.df.add("SPY", "2026-11-30", 100)       # benchmark newest bar is the day before
        assert e.run(as_of_override=D) == 3
        assert e.store.marks[D]["state"] == "waiting" and e.store.ideas == []


def test_not_before_ny_warns_but_never_blocks(tmp_path):           # D70: advisory, not a gate
    at = datetime(2026, 12, 1, 20, 0, tzinfo=timezone.utc)          # 15:00 New York on D itself
    with Env(tmp_path, clock_at=at) as e:
        assert e.run() == 0 and "may be provisional" in e.text()
        assert e.store.marks[D]["state"] == "closed" and e.store.runs[0]["complete"]
        # the D bars are ingested at 22:30Z, after this run's asof: point-in-time hides them
        assert all(s["reason"] == "no_bar_for_day" for s in e.store.runs[0]["skipped"])
        e.clock.set(datetime(2026, 12, 1, 22, 30, tzinfo=timezone.utc))      # 17:30 New York
        assert e.run() == 0 and "already done" in e.text()


def test_stale_day_weekend_warns_and_screens(tmp_path):             # D70: no market-clock gate
    at = datetime(2026, 12, 6, 15, 0, tzinfo=timezone.utc)          # a Sunday; bars end on D
    with Env(tmp_path, clock_at=at) as e:
        assert e.run() == 0
        assert f"today 2026-12-06 has no SPY bar" in e.text() and "most recent day 2026-12-01" in e.text()
        assert e.store.marks[D]["state"] == "closed" and len(e.store.ideas) == 3


def test_stale_day_already_done_warns_and_noops(tmp_path):
    at = datetime(2026, 12, 6, 15, 0, tzinfo=timezone.utc)          # a Sunday
    with Env(tmp_path, clock_at=at) as e:
        assert e.run() == 0
        n = len(e.store.runs)
        assert e.run() == 0 and "already done" in e.text()
        assert "today 2026-12-06 has no SPY bar" in e.text() and len(e.store.runs) == n


def test_eod_closed_published_once_across_two_runs(tmp_path):
    with Env(tmp_path) as e:
        e.df.fail = lambda p, q: 500 if p == "/v1/bars" and "asof" in q and "SPY" in q["symbols"].split(",") else None
        assert e.run() == 3
        assert [x["kind"] for x in e.hub.stored] == ["eod_closed"]
        e.df.fail = None
        assert e.run() == 0
        assert [x["kind"] for x in e.hub.stored].count("eod_closed") == 1
        assert [x["kind"] for x in e.hub.stored].count("idea_published") == 3
        assert e.store.outbox == []


def test_second_run_after_complete_is_a_noop(tmp_path):
    with Env(tmp_path) as e:
        assert e.run() == 0
        n_runs, n_req = len(e.store.runs), len(e.hub.requests)
        assert e.run() == 0 and "already done" in e.text()
        assert len(e.store.runs) == n_runs and len(e.hub.requests) == n_req and len(e.store.ideas) == 3


def test_older_waiting_day_becomes_missed(tmp_path):
    with Env(tmp_path) as e:
        e.store.marks[date(2026, 11, 30)] = {"state": "waiting", "symbols_with_bar": 3, "universe_size": 100, "closed_at": None}
        assert e.run() == 0
        assert e.store.marks[date(2026, 11, 30)]["state"] == "missed" and e.store.marks[D]["state"] == "closed"


def test_dry_run_writes_nothing(tmp_path):
    with Env(tmp_path) as e:
        assert e.run(dry_run=True) == 0 and "dry run" in e.text()
        assert e.store.marks == {} and e.store.runs == [] and e.store.outbox == [] and e.hub.requests == []


# ---- ideas ----------------------------------------------------------------------------------------------------------
def test_ideas_ranked_capped_with_frozen_snapshot_and_events(tmp_path):
    with Env(tmp_path) as e:
        e.df.earnings = [{"symbol": "S099", "report_date": "2026-12-10", "confirmed": True},
                         {"symbol": "S099", "report_date": "2026-12-04", "confirmed": False},
                         {"symbol": "S098", "report_date": "2026-12-09", "confirmed": True}]
        assert e.run() == 0
        ideas = e.store.ideas
        assert [i["ticker"] for i in ideas] == ["S099", "S098", "S097"]            # rel_volume desc, max_ideas 3
        top = ideas[0]
        assert top["idea_id"] == jobs.idea_id(D, "S099", "liquid", e.profile.hash) and top["idea_id"].startswith("i_")
        assert (top["asset_class"], top["horizon_class"], top["strategy"]) == ("STOCK", "SWING", "liquid")
        assert str(top["reference_price"]) == "106.900000"
        snap = top["snapshot"]
        snapshot.validate_snapshot(snap)
        assert snap["next_earnings_date"] == "2026-12-10" and snap["bars_as_of"] == "2026-12-02T15:00:00Z"
        assert snap["quality"] == "unofficial" and snap["news_count_3d"] is None and 0 < len(snap["data_refs"]) <= 8
        assert all("Authorization" not in r and "http" not in r for r in snap["data_refs"])
        run = e.store.runs[0]
        assert run["complete"] and run["bars_as_of"] == T0 and run["symbols_read"] == 101 and run["skipped"] == []
        pub = [x for x in e.hub.stored if x["kind"] == "idea_published"]
        assert [x["subject"] for x in pub] == ["S099", "S098", "S097"]
        assert pub[0]["payload"] == {"idea_id": top["idea_id"], "horizon": "SWING", "strategy": "liquid",
                                     "asset_class": "STOCK", "profile": "swing_a@1", "url": f"/v1/ideas/{top['idea_id']}"}


def test_as_of_override_screens_that_date(tmp_path):
    with Env(tmp_path) as e:
        assert e.run(as_of_override=D) == 0 and e.store.ideas[0]["as_of"] == D


def test_unreachable_eventhub_exits_0_and_keeps_rows(tmp_path):
    with Env(tmp_path) as e:
        e.hub.status = 503
        assert e.run() == 0
        assert len(e.store.ideas) == 3 and len(e.store.outbox) == 4 and "kept queued" in e.text()


def test_no_eventhub_configured_queues_and_says_so(tmp_path):
    with Env(tmp_path) as e:
        assert e.run(hub=False) == 0 and len(e.store.outbox) == 4 and "not configured" in e.text()


# ---- 6. point in time --------------------------------------------------------------------------------------------------
def test_reads_carry_end_and_asof_and_later_revision_is_ignored(tmp_path):
    with Env(tmp_path) as e:
        e.df.add("S099", D.isoformat(), 500, "2026-12-02T16:00:00Z", 10 ** 9)       # revised after T0 (15:00Z)
        e.df.add("S099", "2026-12-02", 120, "2026-12-02T15:30:00Z")                  # a later day: beyond D anyway
        assert e.run() == 0
        screen_reads = [q for p, q in e.feed.requests if p == "/v1/bars" and "asof" in q]
        assert screen_reads and all(q["end"] == "2026-12-01" and q["asof"] == "2026-12-02T15:00:00Z" for q in screen_reads)
        top = e.store.ideas[0]
        assert top["ticker"] == "S099" and str(top["reference_price"]) == "106.900000"        # not 500
        # the stored bars_as_of re-derives the same snapshot, even after yet another revision
        e.df.add("S099", D.isoformat(), 777, "2026-12-03T00:00:00Z")
        bench = e.profile.body["eod"]["benchmark"]
        got = e.feeder().bars(["S099", bench], end="2026-12-01", limit=snapshot.MIN_HISTORY, asof=top["snapshot"]["bars_as_of"])
        bars = got["S099"]
        again = snapshot.build_snapshot(bars, D, None if top["snapshot"]["next_earnings_date"] is None else date.fromisoformat(
            top["snapshot"]["next_earnings_date"]), e.profile.body["snapshot"], top["snapshot"]["bars_as_of"],
            top["snapshot"]["quality"], data_refs=tuple(top["snapshot"]["data_refs"]), bench_bars=got[bench])
        assert again == top["snapshot"]


# ---- 7. atomic and honest runs --------------------------------------------------------------------------------------------
def test_feeder_500_on_last_chunk_leaves_no_ideas_and_complete_false(tmp_path):
    with Env(tmp_path) as e:
        e.df.fail = lambda p, q: 500 if p == "/v1/bars" and "asof" in q and "SPY" in q["symbols"].split(",") else None
        assert e.run(hub=False) == 3
        run = e.store.runs[0]
        assert run["complete"] is False and run["error"] == "feeder_unavailable"
        assert e.store.ideas == [] and "idea_published" not in kinds(e.store)


def test_earnings_calendar_failure_is_also_atomic(tmp_path):
    with Env(tmp_path) as e:
        e.df.fail = lambda p, q: 503 if p == "/v1/earnings/calendar" else None
        assert e.run(hub=False) == 3 and e.store.ideas == [] and e.store.runs[0]["error"] == "feeder_unavailable"


def test_truncated_earnings_calendar_fails_the_run(tmp_path):
    with Env(tmp_path) as e:
        e.df.truncated = True
        assert e.run(hub=False) == 1 and e.store.runs[0]["error"] == "earnings_truncated" and e.store.ideas == []


def test_empty_bars_is_a_skip_not_a_failure(tmp_path):
    with Env(tmp_path) as e:
        e.df.versions["S050"] = []
        assert e.run() == 0
        run = e.store.runs[0]
        assert run["complete"] and {"symbol": "S050", "reason": "no_data"} in run["skipped"]


def test_skip_reasons_no_bar_for_day_and_insufficient_history(tmp_path):
    with Env(tmp_path, with_bar=96) as e:
        e.df.versions["S010"] = []
        e.series("S010", 10, n=40)                      # only 40 bars: insufficient_history
        assert e.run() == 0
        sk = {(s["symbol"], s["reason"]) for s in e.store.runs[0]["skipped"]}
        assert ("S010", "insufficient_history") in sk and ("S099", "no_bar_for_day") in sk


def test_missing_list_records_list_missing(tmp_path):
    with Env(tmp_path) as e:
        del e.df.lists["universe"]
        assert e.run(hub=False) == 1 and e.store.runs[0]["error"] == "list_missing"


def test_profile_benchmark_not_in_list_is_profile_invalid(tmp_path):
    with Env(tmp_path) as e:
        e.df.lists["benchmarks"] = ["QQQ"]
        assert e.run(hub=False) == 1 and e.store.runs[0]["error"] == "profile_invalid" and e.store.ideas == []


def test_lock_held_exits_3_and_does_nothing(tmp_path):
    with Env(tmp_path) as e:
        e.store.lock_busy = True
        assert e.run() == 3 and "lock" in e.text() and e.feed.requests == []


def test_lock_released_after_the_job(tmp_path):
    with Env(tmp_path) as e:
        e.run()
        assert e.store.locked == set()


def test_unexpected_error_is_internal_error_exit_1(tmp_path):
    with Env(tmp_path) as e:
        e.profile.body["pipelines"]["swing"]["strategies"][0]["filters"] = [{"field": "close", "op": "~", "value": "1"}]
        assert e.run(hub=False) == 1 and e.store.runs[0]["error"] == "internal_error"


def test_worst_quality_order():
    assert jobs.worst_quality({"n/a", "delayed"}) == "delayed"
    assert jobs.worst_quality({"delayed", "unofficial", "official"}) == "unofficial"
    assert jobs.worst_quality(set()) == "n/a"


def test_pacing_sleeps_when_over_the_per_minute_cap(tmp_path):
    with Env(tmp_path) as e:
        slept, now = [], [0.0]
        c = FeederClient(e.feed.url, __import__("runfix").tokfile(tmp_path, "t", __import__("fake_feeder").TOKEN),
                         sleep=slept.append, max_per_minute=2, monotonic=lambda: now[0])
        c.list("universe"); c.list("universe")
        assert slept == []
        c.list("universe")
        assert slept == [60]


# ---- unexpected failures are recorded, never leaked -----------------------------------------------------------------
def test_unexpected_exception_is_recorded_as_internal_error_without_its_text(tmp_path):
    with Env(tmp_path) as e:
        def boom(*a, **k):
            raise RuntimeError("secret-detail postgresql://u:pw@h/db")
        e.store.complete_screen = boom
        assert e.run() == 1
        assert e.store.runs[-1]["complete"] is False and e.store.runs[-1]["error"] == "internal_error"
        assert "secret-detail" not in e.text() and "pw@h" not in e.text()
        assert e.store.ideas == [] and e.store.locked == set()


def test_database_error_mid_run_is_a_database_unavailable_exit(tmp_path):
    import psycopg
    from screener.errors import DatabaseError
    with Env(tmp_path) as e:
        def gone(*a, **k):
            raise psycopg.OperationalError("connection to host=h password=pw lost")
        e.store.complete_screen = gone
        with pytest.raises(DatabaseError):
            e.run()
        assert e.store.locked == set()


# ---- GAP-27: screening the same day under another profile is tuning ----------------------------------------------------
def _other_profile(e):
    body = copy.deepcopy(e.profile.body)
    body["pipelines"]["swing"]["strategies"][0]["max_ideas"] = 1
    from screener.profile import profile_hash
    from screener.store import ProfileRow
    return ProfileRow("swing_a", 2, profile_hash(body), body, T0, True)


def test_second_profile_on_a_screened_day_is_refused_without_allow_reprofile(tmp_path):
    with Env(tmp_path) as e:
        assert e.run() == 0 and len(e.store.ideas) == 3
        runs, reads = len(e.store.runs), sum("asof" in q for _, q in e.feed.requests)
        e.profile = _other_profile(e)
        assert e.run() == 1 and "--allow-reprofile" in e.text()
        assert len(e.store.runs) == runs and len(e.store.ideas) == 3 and sum("asof" in q for _, q in e.feed.requests) == reads
        assert e.run(allow_reprofile=True) == 0
        assert len(e.store.ideas) == 4 and e.store.ideas[-1]["profile_hash"] == e.profile.hash


def test_allow_reprofile_flag_reaches_the_job_from_the_cli(tmp_path):
    from clifix import configure, go
    with Env(tmp_path) as e:
        configure(e)
        assert go(e, "run") == 0
        e.profile = _other_profile(e)
        e.store.put_profile(e.profile.body, T0)
        e.store.activate(e.profile.hash, T0)
        assert go(e, "run") == 1
        assert go(e, "run", "--allow-reprofile") == 0


# ---- GAP-19: each pipeline screens its own list, and only that list fixes the asset class ---------------------------------
def _two_pipelines(e, etfs=("S098", "S099")):
    from screener.profile import profile_hash
    from screener.store import ProfileRow
    body = copy.deepcopy(e.profile.body)
    e.df.lists["stocks"] = [s for s in e.syms if s not in etfs]
    e.df.lists["etfs"] = list(etfs)
    swing, long_ = body["pipelines"]["swing"], body["pipelines"]["longterm"]
    swing["universe_list"] = "stocks"
    long_.update({"enabled": True, "universe_list": "etfs", "strategies": [{
        "name": "etf_liquid", "asset_class": "ETF", "direction": "long",
        "filters": [{"field": "avg_dollar_volume", "op": ">=", "value": "1000000"}],
        "rank_by": {"field": "rel_volume", "order": "desc"}, "max_ideas": 5}]})
    e.profile = ProfileRow("swing_a", 3, profile_hash(body), body, T0, True)


def test_pipelines_screen_only_their_own_list(tmp_path):
    with Env(tmp_path) as e:
        _two_pipelines(e)
        assert e.run() == 0
        by = {(i["ticker"], i["asset_class"], i["horizon_class"], i["strategy"]) for i in e.store.ideas}
        assert by == {("S097", "STOCK", "SWING", "liquid"), ("S096", "STOCK", "SWING", "liquid"),
                      ("S095", "STOCK", "SWING", "liquid"), ("S099", "ETF", "LONG_TERM", "etf_liquid"),
                      ("S098", "ETF", "LONG_TERM", "etf_liquid")}


def test_pipeline_list_outside_the_universe_is_refused_and_missing_list_is_recorded(tmp_path):
    with Env(tmp_path) as e:
        _two_pipelines(e, etfs=("S098", "NOTINUNIVERSE"))
        assert e.run() == 1 and e.store.runs[-1]["error"] == "profile_invalid" and e.store.ideas == []
    with Env(tmp_path) as e:
        _two_pipelines(e)
        del e.df.lists["etfs"]
        assert e.run() == 1 and e.store.runs[-1]["error"] == "list_missing" and e.store.ideas == []


def test_profile_without_a_list_name_is_refused_with_exit_4_and_says_what_is_missing(tmp_path):
    with Env(tmp_path) as e:
        del e.profile.body["pipelines"]["swing"]["universe_list"]
        assert e.run() == 4 and "pipelines.swing.universe_list" in e.text()
        assert e.store.runs == [] and e.store.ideas == [] and e.feed.requests == []


def test_earliest_confirmed_earnings_pure_rule():
    items = [
        {"symbol": "AAA", "report_date": "2026-12-04", "confirmed": False},        # earliest, but unconfirmed: ignored
        {"symbol": "AAA", "report_date": "2026-12-11", "confirmed": True},
        {"symbol": "AAA", "report_date": "2026-12-09T00:00:00Z", "confirmed": True},  # earliest confirmed wins
        {"symbol": "BBB", "report_date": "2026-12-08", "confirmed": False},        # only unconfirmed: no date at all
        {"symbol": "CCC", "report_date": "2026-12-10"},                              # no flag: not confirmed
    ]
    assert jobs.earliest_confirmed(items) == {"AAA": date(2026, 12, 9)}
