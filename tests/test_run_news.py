"""Standard profile: news_count_3d for candidates only, filters on it re-evaluated, news_unavailable degrades (screener.md 7.2, 10)."""
import copy

import pytest

from fake_feeder import TOKEN, FakeFeeder
from runfix import Env, tokfile
from screener.newsfeeder_client import NewsClient
from screener.profile import profile_hash
from screener.store import ProfileRow

COUNTS = {"S099": 5, "S098": 0, "S097": 2, "S096": 1, "S095": 3}


def news_handler(path, q):
    return 200, {"items": [{}] * COUNTS.get(q["ticker"], 1), "next_cursor": None}


def profile(e, filters):
    body = copy.deepcopy(e.profile.body)
    body["pipelines"]["swing"]["strategies"][0]["filters"] = filters
    return ProfileRow("swing_a", 1, profile_hash(body), body, e.profile.created_at, True)


RELVOL = {"field": "rel_volume", "op": ">=", "value": "10"}              # S090..S099 only
NEWS1 = {"field": "news_count_3d", "op": ">=", "value": "1"}


@pytest.fixture
def nf():
    with FakeFeeder() as f:
        f.handler = news_handler
        yield f


def client(e, nf, **kw):
    return NewsClient(nf.url, tokfile(e.tmp, "nf.token", TOKEN), sleep=lambda s: None, **kw)


def tickers(e):
    return [i["ticker"] for i in e.store.ideas]


def test_news_is_asked_for_candidates_only_and_stored(tmp_path, nf):
    with Env(tmp_path) as e:
        e.profile = profile(e, [RELVOL])
        assert e.run(news=client(e, nf)) == 0
        assert sorted(q["ticker"] for _, q in nf.requests) == [f"S{i:03d}" for i in range(90, 100)]
        top = e.store.ideas[0]["snapshot"]
        assert top["news_count_3d"] == 5 and e.store.ideas[0]["ticker"] == "S099"
        assert any(r.startswith("/v1/news?") and "ticker=S099" in r for r in top["data_refs"]) and len(top["data_refs"]) <= 8
        assert all("http" not in r for r in top["data_refs"])
        assert e.store.runs[0]["skipped"] == []


def test_news_filter_is_reevaluated_before_ranking_and_the_cap(tmp_path, nf):
    with Env(tmp_path) as e:
        e.profile = profile(e, [RELVOL, {"field": "news_count_3d", "op": ">", "value": "0"}])
        assert e.run(news=client(e, nf)) == 0
        assert tickers(e) == ["S099", "S097", "S096"]         # S098 has 0 items and drops out; the cap of 3 fills from below


def test_without_a_news_client_the_value_is_null_and_its_filters_are_false(tmp_path):
    with Env(tmp_path) as e:
        e.profile = profile(e, [RELVOL])
        assert e.run() == 0 and all(i["snapshot"]["news_count_3d"] is None for i in e.store.ideas) and len(e.store.ideas) == 3
    (tmp_path / "b").mkdir()
    with Env(tmp_path / "b") as e:
        e.profile = profile(e, [RELVOL, NEWS1])
        assert e.run() == 0 and e.store.ideas == [] and e.store.runs[0]["complete"]


def test_news_down_degrades_the_run_stays_complete_and_notes_it(tmp_path, nf):
    with Env(tmp_path) as e:
        e.profile = profile(e, [RELVOL])
        nf.script["/v1/news"] = [("status", 403)]
        assert e.run(news=client(e, nf)) == 0
        run = e.store.runs[0]
        assert run["complete"] and run["error"] is None
        assert len(nf.requests) == 1                          # no more calls after the first failure
        assert tickers(e) == ["S099", "S098", "S097"] and all(i["snapshot"]["news_count_3d"] is None for i in e.store.ideas)
        notes = [s for s in run["skipped"] if s["reason"] == "news_unavailable"]
        assert sorted(s["symbol"] for s in notes) == [f"S{i:03d}" for i in range(90, 100)]
        assert [x["kind"] for x in e.hub.stored].count("idea_published") == 3


def test_news_down_with_a_news_filter_gives_no_ideas_but_a_complete_run(tmp_path, nf):
    with Env(tmp_path) as e:
        e.profile = profile(e, [RELVOL, NEWS1])
        nf.script["/v1/news"] = [("status", 500)]
        assert e.run(news=client(e, nf, retries=0)) == 0
        assert e.store.ideas == [] and e.store.runs[0]["complete"]
        assert {s["reason"] for s in e.store.runs[0]["skipped"]} == {"news_unavailable"}


def test_dry_run_reads_news_but_writes_nothing(tmp_path, nf):
    with Env(tmp_path) as e:
        e.profile = profile(e, [RELVOL, {"field": "news_count_3d", "op": ">", "value": "0"}])
        assert e.run(news=client(e, nf), dry_run=True) == 0
        assert "S098" not in e.text() and "S099" in e.text() and e.store.runs == []
