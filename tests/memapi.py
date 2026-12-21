"""In-memory token repo and read store for offline API tests (same contracts as PgTokenRepo and PgReadStore)."""
from contextlib import contextmanager
from datetime import date, datetime, timezone
from decimal import Decimal

from screener.api import ApiContext, Session, GRADE_KEYS
from screener.auth import TokenService


class MemTokenRepo:
    def __init__(self):
        self.rows, self.audit = {}, []

    @contextmanager
    def atomic(self):                                   # like a transaction: an exception restores the state
        rows, audit, at = dict(self.rows), list(self.audit), list(getattr(self, "audit_at", []))
        try:
            yield
        except BaseException:
            self.rows, self.audit, self.audit_at = rows, audit, at
            raise

    def get(self, i): return self.rows.get(i)
    def find(self, s): return next((r for r in self.rows.values() if s in (r.id, r.name)), None)
    def name_taken(self, n): return any(r.name == n for r in self.rows.values())
    def insert(self, row): self.rows[row.id] = row

    def set_revoked(self, i, at):
        from dataclasses import replace
        self.rows[i] = replace(self.rows[i], revoked_at=at)

    def list(self): return sorted(self.rows.values(), key=lambda r: (r.created_at, r.name))
    def add_audit(self, at, token_id, action, endpoint, status):
        self.audit.append((token_id, action, endpoint, status))
        self.audit_at = getattr(self, "audit_at", []) + [at]

    def set_rotated(self, token_id, secret_sha256, prev_sha256, prev_valid_until, expires_at):
        from dataclasses import replace
        self.rows[token_id] = replace(self.rows[token_id], secret_sha256=secret_sha256, prev_sha256=prev_sha256,
                                      prev_valid_until=prev_valid_until, expires_at=expires_at)

    def audit_rows(self, failed_only, limit):
        rows = [(at, *a) for at, a in zip(getattr(self, "audit_at", []), self.audit)]
        rows = [r for r in rows if not failed_only or r[2].startswith("denied") or (r[4] or 0) >= 400]
        return rows[-limit:] if limit else rows


T0 = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)


def idea(n, **kw):
    base = {"seq": n, "idea_id": f"i_{n:016x}", "as_of": date(2026, 12, 4), "ticker": "AAA", "asset_class": "STOCK",
            "horizon_class": "SWING", "strategy": "s", "profile_hash": "a" * 64, "reference_price": Decimal("187.500000"),
            "created_at": T0, "snapshot": {"close": "187.5", "quality": "delayed"}, "run_id": 1, "quality": "delayed"}
    return {**base, **kw}


class MemData:
    def __init__(self):
        self.ideas_rows = [idea(n) for n in range(1, 6)]
        self.grade_rows = [{"seq": 1, "idea_id": self.ideas_rows[0]["idea_id"], "horizon_days": 5, "as_of_end": date(2026, 12, 11),
                            "return_pct": Decimal("1.2500"), "benchmark_ticker": "SPY", "benchmark_return_pct": Decimal("0.5000"),
                            "excess_pct": Decimal("0.7500"), "mfe_pct": Decimal("2.0000"), "mae_pct": Decimal("-0.5000"),
                            "graded_at": T0}]
        self.active = {"name": "p", "version": 1, "hash": "a" * 64}
        self.limits = None
        self.requests = {}
        self.down = False
        self.run_rows = [{"run_id": 1, "kind": "screen", "profile_hash": "a" * 64, "as_of": date(2026, 12, 4), "started_at": T0,
                          "finished_at": T0, "complete": True, "symbols_expected": 3, "symbols_read": 3, "error": None,
                          "skipped_count": 0}]

    def _chk(self):
        if self.down:
            from screener.errors import DatabaseError
            raise DatabaseError("database_unavailable")

    def health(self):
        self._chk()
        return {"last_complete_as_of": date(2026, 12, 4), "active_profile": self.active, "waiting_for": None}

    def _page(self, rows, limit, after):
        rows = [r for r in rows if r["seq"] > int(after or 0)]
        more = len(rows) > limit
        rows = rows[:limit]
        return rows, (str(rows[-1]["seq"]) if more else None)

    def ideas(self, *, since, as_of, horizon, ticker, limit, after, status="all"):
        rows = [dict(r) for r in self.ideas_rows
                if (not ticker or r["ticker"] == ticker) and (not horizon or r["horizon_class"] == horizon)
                and (not as_of or r["as_of"] == as_of) and (not since or r["created_at"] >= since)]
        if status != "all":
            graded = {g["idea_id"] for g in self.grade_rows}
            rows = [r for r in rows if (r["idea_id"] in graded) == (status == "graded")]
        by_idea = {}
        for g in self.grade_rows:
            by_idea.setdefault(g["idea_id"], []).append(g)
        for r in rows:
            gs = by_idea.get(r["idea_id"], [])
            if gs:
                newest = max(gs, key=lambda x: (x["graded_at"], x["seq"]))
                for k in GRADE_KEYS:
                    r[k] = newest[k]
            else:
                for k in GRADE_KEYS:
                    r[k] = None
        return self._page(rows, limit, after)

    def idea(self, i): return next((r for r in self.ideas_rows if r["idea_id"] == i), None)
    def idea_grades(self, i): return [g for g in self.grade_rows if g["idea_id"] == i]

    def grades(self, *, since, horizon_days, limit, after):
        rows = [g for g in self.grade_rows if horizon_days in (None, g["horizon_days"])]
        return self._page(rows, limit, after)

    def profiles(self): return [{**self.active, "created_at": T0, "active": True, "body": {"name": "p"}}]
    def runs(self, *, kind, limit): return [r for r in self.run_rows if kind in (None, r["kind"])][:limit]
    def request_limits(self): return self.limits
    def ticker_status(self, symbols): return {s: self.requests[s] for s in symbols if s in self.requests}

    def request_ticker(self, symbol, today, max_pending):
        have = self.requests.get(symbol)
        if have and have[0] in ("covered", "rejected"):
            return have[0]
        if not have:
            if sum(1 for v in self.requests.values() if v[0] == "pending") >= max_pending:
                return "cap"
            self.requests[symbol] = ("pending", None)
        return "pending"


def make_app(clock, **ctx_kw):
    from screener.api import ScreenerApp
    repo, data = MemTokenRepo(), MemData()
    svc = TokenService(repo, clock)
    ctx = ApiContext(open_session=lambda: Session(svc, data), clock=clock, **ctx_kw)
    return ScreenerApp(ctx), svc, repo, data
