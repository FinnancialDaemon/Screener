"""Shared fixtures for the run job: fake DataFeeder + fake EventHub + MemoryJobStore + a valid profile."""
import copy
import os
from datetime import date, datetime, timezone

import pytest

from fake_df import FakeDF, weekdays_ending
from fake_eventhub import FakeHub
from fake_eventhub import TOKEN as HUB_TOKEN
from fake_feeder import TOKEN, FakeFeeder
from memstore import MemoryJobStore
from screener import cli, jobs
from screener.clock import FakeClock
from screener.eventhub_client import HubClient
from screener.feeder_client import FeederClient
from screener.store import ProfileRow

D = date(2026, 12, 1)                                   # a Tuesday
T0 = datetime(2026, 12, 2, 15, 0, tzinfo=timezone.utc)  # the day after D, 10:00 New York
INGEST_D = "2026-12-01T22:30:00Z"                       # the bar of D arrived after the close
SETTINGS = {"outbox.cap": "100", "http.timeout_s": "5", "http.max_calls_per_minute": "100"}


def make_profile(**over):
    body = copy.deepcopy(cli.EXAMPLE_PROFILE)
    body["note"] = "test"
    body["name"] = "swing_a"
    body["eod"].update({"benchmark": "SPY", "completeness_pct": 95, "not_before_ny": "17:00", "min_bars": 60})
    st = body["pipelines"]["swing"]["strategies"][0]
    st.update({"name": "liquid", "filters": [{"field": "avg_dollar_volume", "op": ">=", "value": "1000000"}],
               "rank_by": {"field": "rel_volume", "order": "desc"}, "max_ideas": 3})
    for k, v in over.items():
        body[k] = v
    from screener.profile import profile_hash
    return ProfileRow("swing_a", 1, profile_hash(body), body, T0, True)


def tokfile(tmp_path, name, token):
    f = tmp_path / name
    f.write_text(token + "\n")
    os.chmod(f, 0o600)
    return f


class Env:
    def __init__(self, tmp_path, n=100, with_bar=100, store=None, clock_at=T0):
        self.df = FakeDF()
        self.feed = FakeFeeder()
        self.feed.handler = self.df.handle
        self.hub = FakeHub()
        self.tmp = tmp_path
        self.store = store or MemoryJobStore()
        self.clock = FakeClock(clock_at)
        self.out = []
        self.syms = [f"S{i:03d}" for i in range(n)]
        self.df.lists["universe"] = self.syms
        self.df.lists["benchmarks"] = ["SPY"]
        self.df.lists["priority"] = []
        for i, s in enumerate(self.syms):
            if i < with_bar:
                self.series(s, i)
            else:
                self.series(s, i, through=date(2026, 11, 30))
        self.series("SPY", 0)
        self.profile = make_profile()

    def series(self, sym, i, through=D, n=70):
        days = weekdays_ending(through, n)
        for k, d in enumerate(days):
            last = k == len(days) - 1
            vol = 1_000_000 * (10 + i) if last else 1_000_000 * 10
            self.df.add(sym, d.isoformat(), round(100 + k * 0.1, 4), INGEST_D if last else "2026-01-01T00:00:00Z", vol)

    def __enter__(self):
        self.feed.__enter__()
        self.hub.__enter__()
        return self

    def __exit__(self, *a):
        self.feed.__exit__()
        self.hub.__exit__()

    def feeder(self):
        return FeederClient(self.feed.url, tokfile(self.tmp, "df.token", TOKEN), sleep=lambda s: None)

    def hubclient(self):
        return HubClient(self.hub.url, tokfile(self.tmp, "hub.token", HUB_TOKEN))

    def run(self, hub=True, **kw):
        return jobs.run_job(self.store, self.profile, self.feeder(), self.hubclient() if hub else None, self.clock,
                            self.out.append, SETTINGS, **kw)

    def text(self):
        return "\n".join(self.out)


@pytest.fixture
def env(tmp_path):
    with Env(tmp_path) as e:
        yield e
