"""A scripted DataFeeder behind fake_feeder.FakeFeeder: lists, bars (batch and single) with start/end/limit/asof on
ingest_time, and the earnings calendar. Bars are versioned: add(sym, ts, close, ..., ingest=...)."""
from datetime import date, timedelta


def weekdays_ending(end: date, n: int):
    out, d = [], end
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d -= timedelta(days=1)
    return list(reversed(out))


class FakeDF:
    def __init__(self):
        self.lists = {}
        self.versions = {}      # sym -> list of (ts, bar dict, ingest 'YYYY-MM-DDTHH:MM:SSZ')
        self.earnings = []      # dicts
        self.truncated = False
        self.fail = None        # callable(path, query) -> status or None
        self.symbols = []       # rows of /v1/symbols
        self.quotes = {}        # sym -> quote dict (price, prev_close, ts, ...)
        self.adjustments = []   # dicts with symbol, detected_at, ...

    def add(self, sym, ts, close, ingest="2026-01-01T00:00:00Z", volume=1000000, spread=1):
        c = float(close)
        bar = {"ts": ts, "open": c, "high": c + spread, "low": c - spread, "close": c, "volume": volume}
        self.versions.setdefault(sym, []).append((ts, bar, ingest))

    def history(self, sym, end: date, n=70, base=100.0, ingest="2026-01-01T00:00:00Z", step=0.1, volume=1000000):
        for i, d in enumerate(weekdays_ending(end, n)):
            self.add(sym, d.isoformat(), round(base + i * step, 4), ingest, volume)

    def _bars(self, sym, q):
        best = {}
        for ts, bar, ing in self.versions.get(sym, []):
            if "asof" in q and ing > q["asof"]:
                continue
            if "start" in q and ts < q["start"]:
                continue
            if "end" in q and ts > q["end"]:
                continue
            if ts not in best or ing >= best[ts][1]:
                best[ts] = (bar, ing)
        rows = [best[t][0] for t in sorted(best)]
        if "limit" in q:
            rows = rows[-int(q["limit"]):]
        return rows

    def handle(self, path, q):
        if self.fail:
            st = self.fail(path, q)
            if st:
                return st, {"code": "x"}
        if path == "/v1/symbols":
            return 200, {"symbols": self.symbols}
        if path == "/v1/health":
            return 200, {"status": "ok"}
        if path.startswith("/v1/lists/"):
            name = path.rsplit("/", 1)[1]
            if name not in self.lists:
                return 404, {"code": "not_found"}
            return 200, {"name": name, "symbols": self.lists[name], "quality": "n/a"}
        if path == "/v1/bars":
            syms = q["symbols"].split(",")
            return 200, {"timeframe": "1d", "quality": "delayed", "bars": {s: self._bars(s, q) for s in syms}}
        if path.startswith("/v1/bars/"):
            return 200, {"symbol": path.rsplit("/", 1)[1], "quality": "delayed", "bars": self._bars(path.rsplit("/", 1)[1], q)}
        if path.startswith("/v1/quotes/"):
            sym = path.rsplit("/", 1)[1]
            if sym not in self.quotes:
                return 404, {"code": "not_found"}
            return 200, {"quote": {"symbol": sym, **self.quotes[sym]}, "quality": "delayed"}
        if path == "/v1/adjustments":
            rows = [a for a in self.adjustments if "symbol" not in q or a["symbol"] == q["symbol"]]
            return 200, {"adjustments": rows}
        if path == "/v1/earnings/calendar":
            items = [e for e in self.earnings if q["from"] <= e["report_date"] <= q["to"]]
            return 200, {"quality": "unofficial", "items": items, "truncated": self.truncated, "count": len(items)}
        return 404, {"code": "not_found"}
