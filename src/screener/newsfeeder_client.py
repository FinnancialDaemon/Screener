"""NewsFeeder REST client (screener.md 7.2 "News count"): the same read-only transport as the DataFeeder client, one route.

The token scope is `read:untrusted` (GAP-22). The Screener counts stored items of a ticker; titles and bodies are dropped
at once and never leave this module (R10). The count is capped at 400, and 400 means "400 or more" (GAP-21).
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone

from .errors import FeederMalformed
from .feeder_client import FeederClient

NEWS_CAP = 400
PAGE = 200                 # the route's maximum `limit`
MAX_PAGES = 2              # spec: at most 2 calls per candidate
LOOKBACK_DAYS = 3          # `news_count_3d`: D-3 calendar days
_SYMBOL = re.compile(r"^[A-Z0-9][A-Z0-9.\-]{0,11}\Z")     # NewsFeeder's own symbol rule


class NewsClient(FeederClient):
    def __repr__(self):
        return f"NewsClient({self.base})"

    def count_news(self, symbol: str, day: date, t0: datetime) -> int:
        if not isinstance(symbol, str) or not _SYMBOL.match(symbol):
            raise ValueError("invalid symbol")
        query = {"ticker": symbol, "since": (day - timedelta(days=LOOKBACK_DAYS)).isoformat() + "T00:00:00Z",
                 "until": day.isoformat() + "T23:59:59Z",
                 "fetched_until": t0.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "limit": str(PAGE)}
        total = 0
        for _ in range(MAX_PAGES):
            data = self._get("/v1/news", query)
            items, cursor = data.get("items"), data.get("next_cursor")
            if not isinstance(items, list) or not (cursor is None or isinstance(cursor, str)):
                raise FeederMalformed("news answer has no items array or a bad cursor")
            total += len(items)
            if total >= NEWS_CAP:
                return NEWS_CAP
            if not cursor:
                break
            query = {**query, "before": cursor}
        return min(total, NEWS_CAP)
