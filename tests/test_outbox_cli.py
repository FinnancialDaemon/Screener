"""`screener outbox status|drain` and the richer `screener status`."""
from clifix import configure, go
from runfix import T0, Env
from screener import events


def queue(e, n=2):
    for i in range(n):
        e.store._queue(events.eod_closed(f"2026-12-0{i + 1}", 5, 5, T0), 100)


def test_outbox_status_shows_counts(tmp_path):
    with Env(tmp_path) as e:
        queue(e)
        assert go(e, "outbox", "status") == 0
        assert "queued: 2" in e.text() and "rejected: 0" in e.text() and "capped: 0" in e.text()


def test_outbox_drain_delivers_and_empties(tmp_path):
    with Env(tmp_path) as e:
        configure(e)
        queue(e)
        assert go(e, "outbox", "drain") == 0 and e.store.outbox == [] and len(e.hub.stored) == 2


def test_outbox_drain_hub_down_keeps_rows_exit_3(tmp_path):
    with Env(tmp_path) as e:
        configure(e)
        queue(e)
        e.hub.status = 503
        assert go(e, "outbox", "drain") == 3 and len(e.store.outbox) == 2


def test_outbox_drain_without_eventhub_settings_exit_4_nothing_done(tmp_path):
    with Env(tmp_path) as e:
        configure(e, hub=False)
        queue(e)
        assert go(e, "outbox", "drain") == 4 and len(e.store.outbox) == 2 and "eventhub.url" in e.text()


def test_outbox_drain_empty_is_ok(tmp_path):
    with Env(tmp_path) as e:
        configure(e)
        assert go(e, "outbox", "drain") == 0 and e.hub.requests == []


def test_status_shows_profile_outbox_and_last_as_of(tmp_path):
    with Env(tmp_path) as e:
        configure(e)
        queue(e)
        e.store.begin_run("screen", e.profile.hash, __import__("datetime").date(2026, 12, 1), T0, T0, 1)
        e.store.finish_run(1, 1, [], T0)
        assert go(e, "status") == 0
        t = e.text()
        assert "profile: swing_a v1" in t and "outbox: 2 queued" in t and "last screen as_of: 2026-12-01" in t
        assert "daemon: not running" in e.out[-1]


def test_status_without_profile_or_database_still_works(tmp_path):
    with Env(tmp_path) as e:
        assert go(e, "status") == 0 and "profile: none active" in e.text()


def test_outbox_drain_does_not_invent_a_timeout(tmp_path):
    with Env(tmp_path) as e:
        configure(e)
        del e.store.settings["http.timeout_s"]
        queue(e)
        assert go(e, "outbox", "drain") == 4 and "http.timeout_s" in e.text() and len(e.store.outbox) == 2 and e.hub.requests == []
