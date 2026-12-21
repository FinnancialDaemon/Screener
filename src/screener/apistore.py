"""Read side of the REST API over PostgreSQL (screener.md section 6) and the ticker-request rows (section 5).

`PgReadStore` takes one psycopg connection (autocommit, search_path = the Screener's schema). Any driver error becomes a fixed
`DatabaseError` (never driver text). Rows come back as dicts of Python values (Decimal, date, datetime); the API serialises them.
Request limits are the owner's politics: read from `settings` on each call, None when not both set (no defaults).
"""
from __future__ import annotations

from contextlib import contextmanager

from .errors import DatabaseError
from .store import PgStore

SUMMARY_COLS = "seq, idea_id, as_of, ticker, asset_class, horizon_class, strategy, profile_hash, reference_price, created_at"
GRADE_COLS = "horizon_days, as_of_end, return_pct, benchmark_ticker, benchmark_return_pct, excess_pct, mfe_pct, mae_pct, graded_at"
LIMIT_KEYS = ("requests.per_token_per_day", "requests.max_pending")


@contextmanager
def _guard():
    import psycopg
    try:
        yield
    except psycopg.Error:
        raise DatabaseError("database_unavailable") from None


def _page(rows: list, limit: int):
    more = len(rows) > limit
    rows = rows[:limit]
    return rows, (str(rows[-1]["seq"]) if more else None)


class PgReadStore:
    def __init__(self, conn):
        self.conn = conn

    def _all(self, sql, params=()):
        with _guard():
            cur = self.conn.execute(sql, params)
            names = [d.name for d in cur.description]
            return [dict(zip(names, r)) for r in cur.fetchall()]

    def _one(self, sql, params=()):
        rows = self._all(sql, params)
        return rows[0] if rows else None

    def health(self) -> dict:
        last = self._one("SELECT max(as_of) AS d FROM runs WHERE kind = 'screen' AND complete")
        with _guard():
            active = PgStore(self.conn).active_profile()
        wait = self._one("SELECT as_of, symbols_with_bar, universe_size, state FROM eod_marks ORDER BY as_of DESC LIMIT 1")
        return {"last_complete_as_of": last["d"],
                "active_profile": {"name": active.name, "version": active.version, "hash": active.hash} if active else None,
                "waiting_for": ({k: wait[k] for k in ("as_of", "symbols_with_bar", "universe_size")}
                                if wait and wait["state"] == "waiting" else None)}

    def ideas(self, *, since, as_of, horizon, ticker, limit, after, status="all"):
        where, args = ["seq > %s"], [int(after or 0)]
        for cond, val in (("created_at >= %s", since), ("as_of = %s", as_of), ("horizon_class = %s", horizon), ("ticker = %s", ticker)):
            if val is not None:
                where.append(cond)
                args.append(val)
        if status == "graded":
            where.append("EXISTS (SELECT 1 FROM grades g WHERE g.idea_id = i.idea_id)")
        elif status == "ungraded":
            where.append("NOT EXISTS (SELECT 1 FROM grades g WHERE g.idea_id = i.idea_id)")
        rows = self._all(f"SELECT {SUMMARY_COLS}, snapshot->>'quality' AS quality, "
                         f"g.horizon_days, g.as_of_end, g.return_pct, g.benchmark_ticker, g.benchmark_return_pct, "
                         f"g.excess_pct, g.mfe_pct, g.mae_pct, g.graded_at "
                         f"FROM ideas i "
                         f"LEFT JOIN LATERAL ("
                         f"  SELECT horizon_days, as_of_end, return_pct, benchmark_ticker, benchmark_return_pct, "
                         f"         excess_pct, mfe_pct, mae_pct, graded_at "
                         f"  FROM grades WHERE idea_id = i.idea_id ORDER BY graded_at DESC, seq DESC LIMIT 1"
                         f") g ON true "
                         f"WHERE {' AND '.join(where)} "
                         f"ORDER BY i.seq LIMIT %s", (*args, limit + 1))
        return _page(rows, limit)

    def idea(self, idea_id):
        return self._one(f"SELECT {SUMMARY_COLS}, snapshot, run_id, snapshot->>'quality' AS quality FROM ideas WHERE idea_id = %s", (idea_id,))

    def idea_grades(self, idea_id):
        return self._all(f"SELECT {GRADE_COLS} FROM grades WHERE idea_id = %s ORDER BY horizon_days", (idea_id,))

    def grades(self, *, since, horizon_days, limit, after):
        where, args = ["seq > %s"], [int(after or 0)]
        for cond, val in (("graded_at >= %s", since), ("horizon_days = %s", horizon_days)):
            if val is not None:
                where.append(cond)
                args.append(val)
        rows = self._all(f"SELECT seq, idea_id, {GRADE_COLS} FROM grades WHERE {' AND '.join(where)} ORDER BY seq LIMIT %s",
                         (*args, limit + 1))
        return _page(rows, limit)

    def profiles(self):
        with _guard():
            return [{"name": r.name, "version": r.version, "hash": r.hash, "created_at": r.created_at, "active": r.active,
                     "body": r.body} for r in PgStore(self.conn).list_profiles()]

    def runs(self, *, kind, limit):
        where, args = ("WHERE kind = %s", [kind]) if kind else ("", [])
        return self._all("SELECT run_id, kind, profile_hash, as_of, started_at, finished_at, complete, symbols_expected, "
                         f"symbols_read, error, jsonb_array_length(skipped) AS skipped_count FROM runs {where} "
                         "ORDER BY run_id DESC LIMIT %s", (*args, limit))

    # ticker requests ------------------------------------------------------------------------------------------
    def request_limits(self):
        with _guard():
            have = PgStore(self.conn).get_settings()
        vals = [have.get(k, "") for k in LIMIT_KEYS]
        if not all(v.isdigit() and int(v) >= 1 for v in vals):
            return None
        return {"per_token_per_day": int(vals[0]), "max_pending": int(vals[1])}

    def ticker_status(self, symbols):
        rows = self._all("SELECT symbol, state, reason FROM ticker_requests WHERE symbol = ANY(%s)", (list(symbols),))
        return {r["symbol"]: (r["state"], r["reason"]) for r in rows}

    def request_ticker(self, symbol, today, max_pending):
        """'covered' | 'pending' | 'rejected' | 'cap'. Stores a symbol, a count and a DATE only."""
        with _guard(), self.conn.transaction():
            self.conn.execute("SELECT pg_advisory_xact_lock(%s, %s)", (0x53435245, 0x52455153))
            row = self.conn.execute("SELECT state FROM ticker_requests WHERE symbol = %s", (symbol,)).fetchone()
            if row and row[0] in ("covered", "rejected"):
                return row[0]
            if row and row[0] == "pending":
                self.conn.execute("UPDATE ticker_requests SET count = count + 1 WHERE symbol = %s", (symbol,))
                return "pending"
            pending = self.conn.execute("SELECT count(*) FROM ticker_requests WHERE state = 'pending'").fetchone()[0]
            if pending >= max_pending:
                return "cap"
            if row:                                   # expired: asked for again
                self.conn.execute("UPDATE ticker_requests SET state = 'pending', reason = NULL, decided_on = NULL, "
                                  "count = count + 1 WHERE symbol = %s", (symbol,))
            else:
                self.conn.execute("INSERT INTO ticker_requests (symbol, state, first_requested_on) VALUES (%s, 'pending', %s)",
                                  (symbol, today))
            return "pending"
