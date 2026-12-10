"""`runs list`, `ideas show`, `requests list|show|reject`, `coverage` (screener.md sections 7.5 and 9)."""
import json
from datetime import date, datetime, timezone
from decimal import Decimal

from clifix import configure, go
from runfix import Env

D0 = date(2026, 12, 1)


def mk(tmp_path):
    return Env(tmp_path, n=3)


def seed_run_and_idea(e):
    e.store.begin_run("screen", "h" * 64, D0, datetime(2026, 12, 2, 15, tzinfo=timezone.utc), None, 3)
    e.store.begin_run("drop", "h" * 64, D0, datetime(2026, 12, 2, 16, tzinfo=timezone.utc), None, 1)
    e.store.finish_run(2, 1, [{"symbol": "AAA", "reason": "stale_quote"}], datetime(2026, 12, 2, 16, 1, tzinfo=timezone.utc))
    e.store.ideas.append({"idea_id": "i_0123456789abcdef", "as_of": D0, "ticker": "NVDA", "asset_class": "STOCK",
                          "horizon_class": "SWING", "strategy": "liquid", "profile_hash": "h" * 64,
                          "reference_price": Decimal("100.5"), "snapshot": {"quality": "delayed"}, "run_id": 1})
    e.store.grades.append({"idea_id": "i_0123456789abcdef", "horizon_days": 5, "excess_pct": Decimal("1.2"), "return_pct": Decimal("2.0")})


def test_runs_list_newest_first_filter_and_limit(tmp_path):
    with mk(tmp_path) as e:
        seed_run_and_idea(e)
        assert go(e, "runs", "list") == 0
        assert e.out[0].split()[1] == "drop" and e.out[1].split()[1] == "screen"
        e.out.clear()
        assert go(e, "runs", "list", "--kind", "screen") == 0 and len(e.out) == 1
        e.out.clear()
        assert go(e, "runs", "list", "--limit", "1") == 0 and len(e.out) == 1
        assert go(e, "runs", "list", "--kind", "coverage") == 2
        e.out.clear()
        assert go(e, "--json", "runs", "list") == 0
        rows = json.loads(e.out[0])
        assert rows[0]["run_id"] == 2 and rows[0]["skipped_count"] == 1


def test_runs_list_limit_bounds_are_the_api_ones(tmp_path):
    with mk(tmp_path) as e:
        assert go(e, "runs", "list", "--limit", "0") == 1
        assert go(e, "runs", "list", "--limit", "201") == 1


def test_ideas_show_with_grades_and_unknown(tmp_path):
    with mk(tmp_path) as e:
        seed_run_and_idea(e)
        assert go(e, "--json", "ideas", "show", "i_0123456789abcdef") == 0
        d = json.loads("\n".join(e.out))
        assert d["ticker"] == "NVDA" and d["reference_price"] == "100.5" and d["snapshot"] == {"quality": "delayed"}
        assert d["grades"][0]["horizon_days"] == 5
        e.out.clear()
        assert go(e, "ideas", "show", "i_0123456789abcdef") == 0 and "NVDA" in "\n".join(e.out)
        e.out.clear()
        assert go(e, "ideas", "show", "i_nope") == 1 and "no idea" in e.out[0]
        assert go(e, "ideas", "show", "bad id;") == 1


def seed_requests(e):
    e.store.requests.update({
        "AAA": {"state": "pending", "reason": None, "first_requested_on": date(2026, 11, 20), "count": 3, "decided_on": None},
        "BBB": {"state": "covered", "reason": None, "first_requested_on": date(2026, 11, 1), "count": 1, "decided_on": date(2026, 11, 5)}})


def test_requests_list_pending_with_count_and_show(tmp_path):
    with mk(tmp_path) as e:
        seed_requests(e)
        assert go(e, "requests", "list") == 0
        assert len(e.out) == 1 and "AAA" in e.out[0] and "3" in e.out[0] and "BBB" not in e.out[0]
        e.out.clear()
        assert go(e, "requests", "show", "BBB") == 0 and "covered" in "\n".join(e.out)
        assert go(e, "requests", "show", "ZZZ") == 1
        assert go(e, "requests", "show", "bad sym") == 1


def test_reject_needs_outbox_cap_then_queues_ticker_status(tmp_path):
    with mk(tmp_path) as e:
        seed_requests(e)
        assert go(e, "requests", "reject", "AAA", "--reason", "not_on_coverage") == 4
        assert "outbox.cap" in e.out[-1] and e.store.requests["AAA"]["state"] == "pending"
        configure(e)
        assert go(e, "requests", "reject", "AAA", "--reason", "not_on_coverage") == 0
        r = e.store.requests["AAA"]
        assert r["state"] == "rejected" and r["reason"] == "not_on_coverage"
        ev = e.store.outbox[-1][1]
        assert ev["kind"] == "ticker_status" and ev["ref"] == "AAA:rejected" and ev["payload"]["reason"] == "not_on_coverage"
        assert go(e, "requests", "reject", "AAA", "--reason", "x") == 1             # no longer pending
        assert go(e, "requests", "reject", "BBB", "--reason", "x") == 1
        assert go(e, "requests", "reject", "ZZZ", "--reason", "x") == 1
        assert go(e, "requests", "reject", "AAA", "--reason", "Bad Code!") == 1
        assert go(e, "requests", "reject", "AAA") == 2                               # --reason is required


# ---- coverage -----------------------------------------------------------------------------------------------------
def cov_env(tmp_path, today=datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)):
    e = Env(tmp_path, n=3, clock_at=today)
    e.store.requests.update({
        "NEWC": {"state": "pending", "reason": None, "first_requested_on": date(2026, 12, 1), "count": 2, "decided_on": None},
        "THIN": {"state": "pending", "reason": None, "first_requested_on": date(2026, 12, 1), "count": 1, "decided_on": None},
        "OLDX": {"state": "pending", "reason": None, "first_requested_on": date(2026, 11, 1), "count": 1, "decided_on": None},
        "WAIT": {"state": "pending", "reason": None, "first_requested_on": date(2026, 12, 5), "count": 1, "decided_on": None}})
    e.df.lists["universe"] = ["S000", "NEWC", "THIN"]
    e.df.symbols = [{"symbol": "NEWC", "bars": 80}, {"symbol": "THIN", "bars": 10}]
    return e


def configure_cov(e, **over):
    configure(e, profile=False)
    e.store.settings.update({"requests.min_bars": "60", "requests.expiry_days": "14", **over})


def test_coverage_refuses_without_owner_numbers(tmp_path):
    with cov_env(tmp_path) as e:
        configure(e, profile=False)
        assert go(e, "coverage") == 4
        assert "requests.expiry_days" in e.out[-1] and "requests.min_bars" in e.out[-1]
        assert all(r["state"] == "pending" for r in e.store.requests.values())


def test_coverage_covers_expires_and_leaves_the_rest_pending(tmp_path):
    with cov_env(tmp_path) as e:
        configure_cov(e)
        assert go(e, "coverage") == 0
        s = {k: v["state"] for k, v in e.store.requests.items()}
        assert s == {"NEWC": "covered", "THIN": "pending", "OLDX": "expired", "WAIT": "pending"}
        assert e.store.requests["NEWC"]["decided_on"] == date(2026, 12, 6)
        evs = sorted((x["ref"], x["payload"]["reason"]) for x in e.hub.stored)
        assert evs == [("NEWC:covered", "in_universe"), ("OLDX:rejected", "expired")]       # delivered by the drain
        assert go(e, "coverage") == 0 and len(e.hub.stored) == 2                            # nothing new on a re-run


def test_coverage_age_boundary_and_busy_lock(tmp_path):
    with cov_env(tmp_path) as e:
        configure_cov(e, **{"requests.expiry_days": "35"})                    # OLDX is 35 days old: not more than 35
        go(e, "coverage")
        assert e.store.requests["OLDX"]["state"] == "pending"
        e.store.lock_busy = True
        assert go(e, "coverage") == 3


def test_coverage_missing_universe_list_and_feeder_down(tmp_path):
    with cov_env(tmp_path) as e:
        configure_cov(e)
        del e.df.lists["universe"]
        assert go(e, "coverage") == 1 and all(r["state"] == "pending" for r in e.store.requests.values())
        e.df.lists["universe"] = ["NEWC"]
        e.df.fail = lambda path, q: 503
        assert go(e, "coverage") == 3


# ---- runs prune (screener.md sections 5 and 9) ----------------------------------------------------------------------
def seed_prune(e):
    """T0 is 2026-12-02 15:00Z. Ids: 1 screen(old) 2 drop old done 3 drop old with a drop row 4 drop old failed
    5 drop old unfinished 6 drop recent done 7 drop done just inside 30d."""
    s = e.store
    t = lambda day: datetime(2026, 11, day, 16, tzinfo=timezone.utc)
    s.begin_run("screen", "h" * 64, D0, t(1), None, 3)
    for day in (1, 1, 1, 1, 30, 2):
        s.begin_run("drop", "h" * 64, D0, t(day), None, 1)
    for rid in (2, 3, 6, 7):
        s.finish_run(rid, 1, [], t(1))
    s.fail_run(4, "feeder_unavailable", t(1))
    s.drops.append({"ticker": "AAA", "date": D0, "level": 300, "run_id": 3})


def test_prune_deletes_only_finished_clean_drop_runs_without_drops_older_than_n_days(tmp_path):
    with mk(tmp_path) as e:
        configure(e)
        seed_prune(e)
        assert go(e, "runs", "prune", "--kind", "drop", "--older-than", "30d") == 0
        kept = {r["run_id"] for r in e.store.runs}
        assert kept == {1, 3, 4, 5, 6, 7}                 # 7 started 30 days less one hour ago: not older than 30d
        assert "pruned 1 drop run(s)" in e.out[-1] and "1 kept" in e.out[-1]         # run 3 is referenced by a drop
        assert len(e.store.drops) == 1 and e.hub.requests == []


def test_prune_boundary_is_strict_and_a_young_window_deletes_nothing(tmp_path):
    with mk(tmp_path) as e:
        configure(e)
        seed_prune(e)
        assert go(e, "runs", "prune", "--kind", "drop", "--older-than", "1d") == 0
        assert {2, 7}.isdisjoint({r["run_id"] for r in e.store.runs})
        e.out.clear()
        assert go(e, "runs", "prune", "--kind", "drop", "--older-than", "1d") == 0 and "pruned 0 drop run(s)" in e.out[-1]


def test_prune_refuses_other_kinds_missing_or_bad_arguments_and_deletes_nothing(tmp_path):
    with mk(tmp_path) as e:
        configure(e)
        seed_prune(e)
        n = len(e.store.runs)
        assert go(e, "runs", "prune", "--kind", "screen", "--older-than", "30d") == 1 and "drop" in e.out[-1]
        assert go(e, "runs", "prune", "--kind", "grade", "--older-than", "30d") == 1
        assert go(e, "runs", "prune", "--older-than", "30d") == 2                    # --kind is required
        assert go(e, "runs", "prune", "--kind", "drop") == 2                         # no default retention: the owner names it
        for bad in ("0d", "30", "d", "-3d", "1.5d", "30h", "99999999999d"):
            assert go(e, "runs", "prune", "--kind", "drop", f"--older-than={bad}") == 1
        assert len(e.store.runs) == n
