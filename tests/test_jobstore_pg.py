"""PostgreSQL-backed job store and run job (skipped without SCREENER_TEST_PG_DSN)."""
import os
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from pgfix import ENV, pg  # noqa: F401
from runfix import D, T0, Env
from screener import events, outbox, pgdb, schema
from screener.errors import EventError
from screener.store import PgStore

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def store(pg):
    schema.ensure_schema(pg)
    return PgStore(pg)


def make_run(store, h):
    store.conn.execute("INSERT INTO profiles (name, version, hash, body) VALUES ('p', 1, %s, '{}')", (h,))
    return store.begin_run("screen", h, D, T0, T0, 5)


def idea(h, n, ev_ok=True):
    iid = f"i_{n:016d}"
    i = {"idea_id": iid, "as_of": D, "ticker": f"T{n}", "asset_class": "STOCK", "horizon_class": "SWING", "strategy": "s",
         "profile_hash": h, "reference_price": Decimal("10.5"), "snapshot": {"a": "1"}, "created_at": NOW}
    ev = events.idea_published(iid, f"T{n}", "SWING", "s", "STOCK", "p@1", NOW)
    if not ev_ok:
        ev["payload"]["strategy"] = 1.5
    return i, ev


H = "b" * 64


def test_complete_screen_is_one_transaction(store):
    rid = make_run(store, H)
    n = store.complete_screen(rid, [idea(H, 1), idea(H, 2)], 7, [{"symbol": "X", "reason": "no_data"}], NOW, 100)
    assert n == 2
    assert store.conn.execute("SELECT count(*) FROM ideas").fetchone()[0] == 2
    assert [r[0] for r in store.conn.execute("SELECT kind FROM outbox ORDER BY id")] == ["idea_published"] * 2
    assert store.conn.execute("SELECT complete, symbols_read, skipped FROM runs").fetchone() == (True, 7, [{"symbol": "X", "reason": "no_data"}])


def test_invalid_event_rolls_back_ideas_and_run(store):
    rid = make_run(store, H)
    with pytest.raises(EventError):
        store.complete_screen(rid, [idea(H, 1), idea(H, 2, ev_ok=False)], 7, [], NOW, 100)
    assert store.conn.execute("SELECT count(*) FROM ideas").fetchone()[0] == 0
    assert store.conn.execute("SELECT count(*) FROM outbox").fetchone()[0] == 0
    assert store.conn.execute("SELECT complete FROM runs").fetchone()[0] is False


def test_failure_inside_the_transaction_rolls_back(store):
    rid = make_run(store, H)
    bad = idea(H, 2)
    bad[0]["asset_class"] = "BOND"                  # violates the CHECK after idea 1 and its event were written
    import psycopg
    with pytest.raises(psycopg.Error):
        store.complete_screen(rid, [idea(H, 1), bad], 7, [], NOW, 100)
    assert store.conn.execute("SELECT count(*) FROM ideas").fetchone()[0] == 0
    assert store.conn.execute("SELECT count(*) FROM outbox").fetchone()[0] == 0


def test_outbox_cap_next_done_reject_counts(store):
    for i in range(1, 4):
        e = events.eod_closed(f"2026-01-{i:02d}", 95, 100, NOW)
        store.conn.execute("SELECT 1")
        with store.conn.transaction():
            store._queue(e, 2)
    c = store.outbox_counts()
    assert c == {"queued": 2, "rejected": 0, "capped": 1}
    rows = store.outbox_next(10)
    assert [e["ref"] for _, e in rows] == ["2026-01-01", "2026-01-02"]
    assert rows[0][1]["event_time"] == "2026-12-05T12:00:00Z" and rows[0][1]["payload"]["universe_size"] == 100
    store.outbox_reject(rows[0][0], "http 422")
    store.outbox_done([rows[1][0]])
    assert store.outbox_counts() == {"queued": 0, "rejected": 1, "capped": 1}


def test_close_eod_once_and_waiting_never_reopens(store):
    e = events.eod_closed("2026-12-01", 95, 100, NOW)
    store.set_eod_waiting(D, 90, 100, NOW)
    assert store.close_eod(D, 95, 100, NOW, e, 100) is True
    assert store.close_eod(D, 96, 100, NOW, e, 100) is False
    store.set_eod_waiting(D, 1, 100, NOW)
    assert store.eod_mark(D)["state"] == "closed" and store.eod_mark(D)["symbols_with_bar"] == 95
    assert store.conn.execute("SELECT count(*) FROM outbox").fetchone()[0] == 1
    assert store.eod_latest() == D


def test_mark_missed_only_waiting_or_new(store):
    from datetime import date
    store.set_eod_waiting(date(2026, 11, 27), 1, 2, NOW)
    store.close_eod(date(2026, 11, 30), 2, 2, NOW, events.eod_closed("2026-11-30", 2, 2, NOW), 100)
    store.mark_missed([date(2026, 11, 26), date(2026, 11, 27), date(2026, 11, 30)], NOW)
    assert [store.eod_mark(date(2026, 11, d))["state"] for d in (26, 27, 30)] == ["missed", "missed", "closed"]


def test_job_lock_busy_across_sessions(store):
    import psycopg
    assert store.try_job_lock("run") is True
    other = psycopg.connect(os.environ[ENV], autocommit=True)
    try:
        assert pgdb.try_job_lock(other, "run") is False
        assert pgdb.try_job_lock(other, "grade") is True        # per-kind locks are independent
    finally:
        other.close()
    store.release_job_lock("run")


def test_run_job_end_to_end_on_postgres(tmp_path, store):
    with Env(tmp_path, store=store) as e:
        row, _ = store.put_profile(e.profile.body, T0)
        store.activate(row.hash, T0)
        e.profile = row
        assert e.run() == 0
        c = store.conn
        assert c.execute("SELECT state, symbols_with_bar FROM eod_marks").fetchone() == ("closed", 100)
        assert c.execute("SELECT complete, bars_as_of, symbols_read FROM runs").fetchone() == (True, T0, 101)
        assert [r[0] for r in c.execute("SELECT ticker FROM ideas ORDER BY seq")] == ["S099", "S098", "S097"]
        assert c.execute("SELECT reference_price FROM ideas WHERE ticker = 'S099'").fetchone()[0] == Decimal("106.9")
        assert c.execute("SELECT count(*) FROM outbox").fetchone()[0] == 0          # drained
        assert sorted(x["kind"] for x in e.hub.stored) == ["eod_closed"] + ["idea_published"] * 3
        assert e.run() == 0 and "already done" in e.text()
        # another session holds the lock: exit 3
        import psycopg
        other = psycopg.connect(os.environ[ENV], autocommit=True)
        try:
            assert pgdb.try_job_lock(other, "run")
            e.out.clear()
            assert e.run(as_of_override=D) == 3 and "lock" in e.text()
        finally:
            other.close()


def test_run_job_failure_records_incomplete_on_postgres(tmp_path, store):
    with Env(tmp_path, store=store) as e:
        row, _ = store.put_profile(e.profile.body, T0)
        e.profile = row
        e.df.fail = lambda p, q: 500 if p == "/v1/bars" and "asof" in q and "SPY" in q["symbols"].split(",") else None
        assert e.run(hub=False) == 3
        c = store.conn
        assert c.execute("SELECT complete, error FROM runs").fetchone() == (False, "feeder_unavailable")
        assert c.execute("SELECT count(*) FROM ideas").fetchone()[0] == 0
        assert [r[0] for r in c.execute("SELECT kind FROM outbox")] == ["eod_closed"]
