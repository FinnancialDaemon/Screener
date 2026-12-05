"""`screener run` through cli.main: settings gate, clients from settings, exit codes."""
import json

from runfix import D, Env, T0, make_profile, tokfile
from fake_eventhub import TOKEN as HUB_TOKEN
from fake_feeder import TOKEN
from memstore import MemoryJobStore
from screener import cli
from screener.clock import FakeClock


def go(e, *argv):
    e.store.close = lambda: None
    return cli.main(["--home", str(e.tmp), *argv], e.out.append, clock=e.clock, store_factory=lambda inst, create: e.store)


def configure(e, hub=True):
    s = e.store
    s.put_profile(e.profile.body, T0)
    s.activate(e.profile.hash, T0)
    s.settings.update({"datafeeder.url": e.feed.url, "datafeeder.token_file": str(tokfile(e.tmp, "df.tok", TOKEN)),
                       "http.timeout_s": "5", "http.max_calls_per_minute": "100", "outbox.cap": "100"})
    if hub:
        s.settings.update({"eventhub.url": e.hub.url, "eventhub.token_file": str(tokfile(e.tmp, "hub.tok", HUB_TOKEN))})


def test_run_end_to_end_exit_0(tmp_path):
    with Env(tmp_path) as e:
        configure(e)
        assert go(e, "run") == 0
        assert len(e.store.ideas) == 3 and len(e.hub.stored) == 4


def test_run_without_eventhub_settings_still_exits_0_and_queues(tmp_path):
    with Env(tmp_path) as e:
        configure(e, hub=False)
        assert go(e, "run") == 0 and len(e.store.outbox) == 4 and "not configured" in "\n".join(e.out)


def test_run_dry_run_and_as_of(tmp_path):
    with Env(tmp_path) as e:
        configure(e)
        assert go(e, "run", "--dry-run", "--as-of", "2026-12-01") == 0
        assert e.store.runs == [] and "dry run 2026-12-01" in "\n".join(e.out)


def test_bad_as_of_is_usage_error_2(tmp_path):
    with Env(tmp_path) as e:
        configure(e)
        assert go(e, "run", "--as-of", "yesterday") == 2
        assert go(e, "run", "--as-of", "2026-13-40") == 2


def test_loose_token_file_exits_4_and_writes_nothing(tmp_path):
    import os
    with Env(tmp_path) as e:
        configure(e)
        os.chmod(e.store.settings["datafeeder.token_file"], 0o644)
        assert go(e, "run") == 4 and e.store.runs == [] and e.feed.requests == []


def test_waiting_exits_3(tmp_path):
    with Env(tmp_path, with_bar=10) as e:
        configure(e)
        assert go(e, "run") == 3 and e.store.runs == []
