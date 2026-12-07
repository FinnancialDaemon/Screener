"""Owner-side database operations of `PgStore` (mixin): run and idea reads, the ticker-request queue and its decisions.

Reads give plain dicts (money as Decimal). A request decision and its `ticker_status` event are one transaction (R3).
"""
from __future__ import annotations

from datetime import date

RUN_COLS = ("run_id, kind, profile_hash, as_of, started_at, finished_at, complete, symbols_expected, symbols_read, error, "
            "jsonb_array_length(skipped) AS skipped_count")
IDEA_COLS = ("idea_id, as_of, ticker, asset_class, horizon_class, strategy, profile_hash, reference_price, snapshot, "
             "run_id, created_at")
GRADE_COLS = ("horizon_days, as_of_end, return_pct, benchmark_ticker, benchmark_return_pct, excess_pct, mfe_pct, mae_pct, "
              "graded_at")
REQUEST_COLS = "symbol, state, reason, first_requested_on, count, decided_on"


class PgOwnerMixin:
    conn: object

    def _dicts(self, sql: str, params=()) -> list[dict]:
        from psycopg import errors as pgerr
        try:
            cur = self.conn.execute(sql, params)
        except pgerr.UndefinedTable:
            return []
        names = [c.name for c in cur.description]
        return [dict(zip(names, r)) for r in cur.fetchall()]

    def list_runs(self, kind, limit: int) -> list[dict]:
        where, args = ("WHERE kind = %s", [kind]) if kind else ("", [])
        return self._dicts(f"SELECT {RUN_COLS} FROM runs {where} ORDER BY run_id DESC LIMIT %s", (*args, limit))

    def prune_runs(self, kind: str, cutoff) -> tuple[int, int]:
        """Delete runs of `kind` that finished clean (complete, no error) and started before `cutoff`, except the ones a `drops`
        row still references (drops.run_id has a foreign key and `drops` is the record; it is never touched here).
        Returns (deleted, kept because referenced). One statement, so a concurrent job cannot see half of it."""
        row = self.conn.execute(
            "WITH old AS (SELECT run_id FROM runs WHERE kind = %s AND complete AND error IS NULL AND started_at < %s), "
            "gone AS (DELETE FROM runs WHERE run_id IN (SELECT run_id FROM old) "
            "AND NOT EXISTS (SELECT 1 FROM drops d WHERE d.run_id = runs.run_id) RETURNING 1) "
            "SELECT (SELECT count(*) FROM gone), (SELECT count(*) FROM old)", (kind, cutoff)).fetchone()
        return row[0], row[1] - row[0]

    def get_idea(self, idea_id: str):
        rows = self._dicts(f"SELECT {IDEA_COLS} FROM ideas WHERE idea_id = %s", (idea_id,))
        return rows[0] if rows else None

    def idea_grades(self, idea_id: str) -> list[dict]:
        return self._dicts(f"SELECT {GRADE_COLS} FROM grades WHERE idea_id = %s ORDER BY horizon_days", (idea_id,))

    def list_requests(self, state) -> list[dict]:
        where, args = ("WHERE state = %s", [state]) if state else ("", [])
        return self._dicts(f"SELECT {REQUEST_COLS} FROM ticker_requests {where} ORDER BY first_requested_on, symbol", args)

    def get_request(self, symbol: str):
        rows = self._dicts(f"SELECT {REQUEST_COLS} FROM ticker_requests WHERE symbol = %s", (symbol,))
        return rows[0] if rows else None

    def decide_request(self, symbol: str, state: str, reason, today: date, event: dict, cap: int) -> bool:
        """Move a PENDING request to `state` and queue its event, atomically. False when it is not pending any more."""
        from .outbox import check_event
        check_event(event)
        with self.conn.transaction():
            cur = self.conn.execute("UPDATE ticker_requests SET state = %s, reason = %s, decided_on = %s "
                                    "WHERE symbol = %s AND state = 'pending'", (state, reason, today, symbol))
            if cur.rowcount != 1:
                return False
            self._queue(event, cap)
        return True
