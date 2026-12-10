"""Outbox: queueing inside the fact's transaction, validation first, cap, and the drain semantics (DataFeeder sink)."""
import os
from datetime import datetime, timezone

import pytest

from fake_eventhub import TOKEN, FakeHub
from memstore import MemoryJobStore
from screener import events, outbox
from screener.errors import EventError, HubConfigError
from screener.eventhub_client import HubClient

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)


def tokfile(tmp_path, token=TOKEN, mode=0o600):
    f = tmp_path / "hub.token"
    f.write_text(token + "\n")
    os.chmod(f, mode)
    return f


def ev(i):
    return events.eod_closed(f"2026-01-{i:02d}", 95, 100, NOW)


def filled(n=5, cap=100):
    s = MemoryJobStore()
    for i in range(1, n + 1):
        s._queue(ev(i), cap)
    return s


@pytest.fixture
def hub(tmp_path):
    with FakeHub() as h:
        h.client = HubClient(h.url, tokfile(tmp_path))
        yield h


def test_drain_200_deletes_and_sends_token(hub):
    s = filled(3)
    r = outbox.drain(s, hub.client)
    assert (r.delivered, r.rejected, r.error) == (3, 0, None)
    assert s.outbox == [] and len(hub.stored) == 3 and all(hub.auth_ok)
    assert hub.stored[0]["payload"]["universe_size"] == 100          # ints stay ints


def test_drain_empty_posts_nothing(hub):
    assert outbox.drain(MemoryJobStore(), hub.client).delivered == 0 and hub.requests == []


def test_batches_of_at_most_100(hub):
    s = filled(150, cap=1000)
    outbox.drain(s, hub.client)
    assert [len(b) for b in hub.requests] == [100, 50]


def test_503_keeps_rows_and_reports(hub):
    hub.status = 503
    s = filled(3)
    r = outbox.drain(s, hub.client)
    assert r.error and "503" in r.error and len(s.outbox) == 3 and len(hub.requests) == 1


@pytest.mark.parametrize("status", [401, 403, 429, 500])
def test_auth_and_server_errors_keep_rows(hub, status):
    hub.status = status
    s = filled(2)
    assert outbox.drain(s, hub.client).error and len(s.outbox) == 2


def test_unreachable_keeps_rows(tmp_path):
    h = FakeHub()                                   # never started: connection refused
    c = HubClient(h.url, tokfile(tmp_path))
    h.server.server_close()
    s = filled(2)
    assert outbox.drain(s, c).error == "eventhub unreachable" and len(s.outbox) == 2


def test_duplicate_answer_counts_delivered(hub):
    s = filled(2)
    outbox.drain(s, hub.client)
    s._queue(ev(1), 100)                            # same fact again after a crash before delete
    r = outbox.drain(s, hub.client)
    assert r.delivered == 1 and s.outbox == [] and len(hub.stored) == 2


def test_422_bisects_to_the_one_bad_fact(hub):
    s = filled(5)
    hub.bad_refs = {"2026-01-04"}
    r = outbox.drain(s, hub.client)
    assert (r.delivered, r.rejected, r.error) == (4, 1, None)
    assert s.outbox == [] and s.counters["rejected"] == 1
    assert sorted(e["ref"] for e in hub.stored) == ["2026-01-01", "2026-01-02", "2026-01-03", "2026-01-05"]


@pytest.mark.parametrize("status", [400, 413])
def test_other_refusals_bisect_too(hub, status):
    hub.statuses = [status]
    s = filled(1)
    r = outbox.drain(s, hub.client)
    assert r.rejected == 1 and s.outbox == []


def test_cap_counts_and_does_not_queue():
    s = filled(3, cap=2)
    assert len(s.outbox) == 2 and s.counters["capped"] == 1
    assert s.outbox_counts() == {"queued": 2, "rejected": 0, "capped": 1}


def test_invalid_event_is_refused_before_queueing():
    s = MemoryJobStore()
    bad = ev(1)
    bad["payload"]["universe_size"] = 1.5
    with pytest.raises(EventError):
        s._queue(bad, 10)
    assert s.outbox == []


def test_client_refuses_remote_http_and_loose_token(tmp_path):
    with pytest.raises(HubConfigError, match="loopback"):
        HubClient("http://example.com:8704", tokfile(tmp_path))
    with pytest.raises(HubConfigError, match="chmod 600"):
        HubClient("http://127.0.0.1:8704", tokfile(tmp_path, mode=0o644))
    with pytest.raises(HubConfigError):
        HubClient("http://127.0.0.1:8704", tmp_path / "missing")
    HubClient("https://example.com", tokfile(tmp_path))     # https anywhere is fine


def test_token_never_in_repr_or_errors(tmp_path):
    c = HubClient("http://127.0.0.1:1", tokfile(tmp_path))
    assert TOKEN not in repr(c)
    with pytest.raises(Exception) as e:
        c.post_events([ev(1)])
    assert TOKEN not in str(e.value)
