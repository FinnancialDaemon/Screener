"""CLI helpers shared by the job CLI tests: run `screener ...` against an Env with an in-memory store."""
from fake_eventhub import TOKEN as HUB_TOKEN
from fake_feeder import TOKEN
from runfix import T0, tokfile
from screener import cli


def go(e, *argv):
    e.store.close = lambda: None
    return cli.main(["--home", str(e.tmp), *argv], e.out.append, clock=e.clock, store_factory=lambda inst, create: e.store)


def configure(e, hub=True, profile=True):
    s = e.store
    if profile:
        s.put_profile(e.profile.body, T0)
        s.activate(e.profile.hash, T0)
    s.settings.update({"datafeeder.url": e.feed.url, "datafeeder.token_file": str(tokfile(e.tmp, "df.tok", TOKEN)),
                       "http.timeout_s": "5", "http.max_calls_per_minute": "100", "outbox.cap": "100"})
    if hub:
        s.settings.update({"eventhub.url": e.hub.url, "eventhub.token_file": str(tokfile(e.tmp, "hub.tok", HUB_TOKEN))})
