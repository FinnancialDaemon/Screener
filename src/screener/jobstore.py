"""Job-side database operations of `PgStore` (mixin): runs, end-of-day marks, ideas, outbox.

Every method that announces a fact queues its event row in the SAME transaction as the fact (R3). Events are validated
(`outbox.check_event`) before any write of that transaction, so a bad event aborts the whole unit. The outbox is capped by
the owner's `outbox.cap`; beyond it the newest facts are not queued and are counted (`outbox_counters`).
"""
from __future__ import annotations

from datetime import datetime, timezone

from . import pgdb, schema
from .events import _iso
from .outbox import check_event


class PgJobMixin:
    conn: object

    # ---- readiness and locks ----
    def ensure_ready(self) -> None:
        schema.ensure_schema(self.conn)

    def try_job_lock(self, kind: str) -> bool:
        return pgdb.try_job_lock(self.conn, kind)

    def release_job_lock(self, kind: str) -> None:
        pgdb.release_job_lock(self.conn, kind)

    # ---- outbox ----
    @staticmethod
    def _bump(conn, name: str) -> None:
        conn.execute("INSERT INTO outbox_counters (name, n) VALUES (%s, 1) "
                     "ON CONFLICT (name) DO UPDATE SET n = outbox_counters.n + 1", (name,))

    def _queue(self, e: dict, cap: int) -> bool:
        """Inside a transaction. False when the cap was reached (counted) or the event was already queued."""
        from psycopg.types.json import Jsonb
        if self.conn.execute("SELECT count(*) FROM outbox").fetchone()[0] >= cap:
            self._bump(self.conn, "capped")
            return False
        cur = self.conn.execute(
            "INSERT INTO outbox (kind, subject, ref, event_time, payload) VALUES (%s, %s, %s, %s, %s) "
            "ON CONFLICT (kind, ref, subject) DO NOTHING",
            (e["kind"], e["subject"], e["ref"], datetime.fromisoformat(e["event_time"].replace("Z", "+00:00")),
             Jsonb(e["payload"])))
        return cur.rowcount == 1

    def outbox_next(self, limit: int) -> list[tuple[int, dict]]:
        rows = self.conn.execute("SELECT id, kind, subject, ref, event_time, payload FROM outbox ORDER BY id LIMIT %s",
                                 (limit,)).fetchall()
        return [(i, {"kind": k, "source": "screener", "subject": s, "ref": r,
                     "event_time": _iso(t.astimezone(timezone.utc)), "payload": p}) for i, k, s, r, t, p in rows]

    def outbox_done(self, ids: list[int]) -> None:
        self.conn.execute("DELETE FROM outbox WHERE id = ANY(%s)", (list(ids),))

    def outbox_reject(self, id: int, code: str) -> None:
        with self.conn.transaction():
            self.conn.execute("DELETE FROM outbox WHERE id = %s", (id,))
            self._bump(self.conn, "rejected")

    def outbox_counts(self) -> dict:
        d = dict(self.conn.execute("SELECT name, n FROM outbox_counters").fetchall())
        return {"queued": self.conn.execute("SELECT count(*) FROM outbox").fetchone()[0],
                "rejected": d.get("rejected", 0), "capped": d.get("capped", 0)}

    # ---- end of day ----
    def eod_mark(self, as_of) -> dict | None:
        r = self.conn.execute("SELECT state, symbols_with_bar, universe_size, closed_at FROM eod_marks WHERE as_of = %s",
                              (as_of,)).fetchone()
        return None if r is None else {"state": r[0], "symbols_with_bar": r[1], "universe_size": r[2], "closed_at": r[3]}

    def eod_latest(self):
        return self.conn.execute("SELECT max(as_of) FROM eod_marks").fetchone()[0]

    def set_eod_waiting(self, as_of, have: int, size: int, now: datetime) -> None:
        self.conn.execute(
            "INSERT INTO eod_marks (as_of, state, symbols_with_bar, universe_size, last_checked_at) "
            "VALUES (%s, 'waiting', %s, %s, %s) ON CONFLICT (as_of) DO UPDATE SET symbols_with_bar = EXCLUDED.symbols_with_bar, "
            "universe_size = EXCLUDED.universe_size, last_checked_at = EXCLUDED.last_checked_at "
            "WHERE eod_marks.state <> 'closed'", (as_of, have, size, now))

    def mark_missed(self, dates, now: datetime) -> None:
        with self.conn.transaction():
            for d in dates:
                self.conn.execute(
                    "INSERT INTO eod_marks (as_of, state, symbols_with_bar, universe_size, last_checked_at) "
                    "VALUES (%s, 'missed', 0, 0, %s) ON CONFLICT (as_of) DO UPDATE SET state = 'missed', last_checked_at = EXCLUDED.last_checked_at "
                    "WHERE eod_marks.state = 'waiting'", (d, now))

    def close_eod(self, as_of, have: int, size: int, now: datetime, event: dict, cap: int) -> bool:
        """Close the day and queue `eod_closed` in one transaction; False when it was already closed (nothing queued)."""
        check_event(event)
        with self.conn.transaction():
            cur = self.conn.execute(
                "INSERT INTO eod_marks (as_of, state, symbols_with_bar, universe_size, last_checked_at, closed_at) "
                "VALUES (%s, 'closed', %s, %s, %s, %s) ON CONFLICT (as_of) DO UPDATE SET state = 'closed', "
                "symbols_with_bar = EXCLUDED.symbols_with_bar, universe_size = EXCLUDED.universe_size, "
                "last_checked_at = EXCLUDED.last_checked_at, closed_at = EXCLUDED.closed_at "
                "WHERE eod_marks.state <> 'closed'", (as_of, have, size, now, now))
            if cur.rowcount != 1:
                return False
            self._queue(event, cap)
        return True

    # ---- runs and ideas ----
    def has_complete_run(self, kind: str, profile_hash: str, as_of) -> bool:
        return self.conn.execute("SELECT 1 FROM runs WHERE kind = %s AND profile_hash = %s AND as_of = %s AND complete",
                                 (kind, profile_hash, as_of)).fetchone() is not None

    def begin_run(self, kind, profile_hash, as_of, started_at, bars_as_of, expected: int) -> int:
        return self.conn.execute(
            "INSERT INTO runs (kind, profile_hash, as_of, started_at, bars_as_of, symbols_expected) "
            "VALUES (%s, %s, %s, %s, %s, %s) RETURNING run_id",
            (kind, profile_hash, as_of, started_at, bars_as_of, expected)).fetchone()[0]

    def fail_run(self, run_id: int, error: str, now: datetime, skipped=()) -> None:
        from psycopg.types.json import Jsonb
        self.conn.execute("UPDATE runs SET complete = false, error = %s, finished_at = %s, skipped = %s WHERE run_id = %s",
                          (error, now, Jsonb(list(skipped)), run_id))

    def complete_screen(self, run_id: int, ideas: list[tuple[dict, dict]], symbols_read: int, skipped, now: datetime,
                        cap: int) -> int:
        """One transaction: insert every idea (conflicts ignored), queue `idea_published` for each inserted one, and mark the
        run complete. Returns the number of ideas inserted. Any failure rolls back everything."""
        from psycopg.types.json import Jsonb
        for _, ev in ideas:
            check_event(ev)
        n = 0
        with self.conn.transaction():
            for i, ev in ideas:
                cur = self.conn.execute(
                    "INSERT INTO ideas (idea_id, as_of, ticker, asset_class, horizon_class, strategy, profile_hash, "
                    "reference_price, snapshot, run_id, created_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                    "ON CONFLICT DO NOTHING",
                    (i["idea_id"], i["as_of"], i["ticker"], i["asset_class"], i["horizon_class"], i["strategy"],
                     i["profile_hash"], i["reference_price"], Jsonb(i["snapshot"]), run_id, i["created_at"]))
                if cur.rowcount == 1:
                    n += 1
                    self._queue(ev, cap)
            self.conn.execute("UPDATE runs SET complete = true, finished_at = %s, symbols_read = %s, skipped = %s, error = NULL "
                              "WHERE run_id = %s", (now, symbols_read, Jsonb(list(skipped)), run_id))
        return n
