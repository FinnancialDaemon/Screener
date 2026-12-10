"""The Screener event kinds and EventHub's payload rules (screener.md section 8).

Payload values are strings of at most 512 characters, integers or booleans; no float; at most 16 keys; the key
`text` is reserved for `message`; each kind has exactly the registered keys. `event_time` is ISO with a zone.
"""
from __future__ import annotations

import re
from datetime import datetime

from .errors import EventError

SOURCE = "screener"                  # bound to the EventHub publish token, never sent in a fact
FACT_FIELDS = frozenset({"kind", "subject", "ref", "event_time", "payload"})
MAX_KEYS = 16
MAX_STR = 512
SUBJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._=^/:-]{0,63}\Z")

KEYS = {
    "eod_closed": ("as_of", "symbols_with_bar", "universe_size"),
    "idea_published": ("idea_id", "horizon", "strategy", "asset_class", "profile", "url"),
    "idea_graded": ("idea_id", "horizon_days", "excess_bp", "url"),
    "price_drop": ("price", "prev_close", "change_bp", "level", "quote_ts", "list"),
    "ticker_status": ("symbol", "status", "reason"),      # A6, adopted in v2.0
}


def value_ok(v) -> bool:
    """str (<= 512), int or bool. A float is never allowed."""
    if isinstance(v, bool) or isinstance(v, int):
        return True
    return isinstance(v, str) and len(v) <= MAX_STR


def _iso(t: datetime) -> str:
    if t.tzinfo is None:
        raise EventError("event_time needs a zone")
    return t.isoformat().replace("+00:00", "Z")


def _event(kind: str, subject: str, ref: str, t: datetime, payload: dict) -> dict:
    # No `source` field: EventHub binds the source to the publish token and refuses a whole batch holding any field beyond
    # kind, subject, ref, event_time, payload (store._validate_fact).
    return {"kind": kind, "subject": subject, "ref": ref, "event_time": _iso(t), "payload": payload}


def eod_closed(as_of: str, symbols_with_bar: int, universe_size: int, closed_at: datetime) -> dict:
    return _event("eod_closed", "", as_of, closed_at,
                  {"as_of": as_of, "symbols_with_bar": symbols_with_bar, "universe_size": universe_size})


def idea_published(idea_id: str, ticker: str, horizon: str, strategy: str, asset_class: str,
                   profile: str, created_at: datetime) -> dict:
    return _event("idea_published", ticker, idea_id, created_at,
                  {"idea_id": idea_id, "horizon": horizon, "strategy": strategy, "asset_class": asset_class,
                   "profile": profile, "url": f"/v1/ideas/{idea_id}"})


def idea_graded(idea_id: str, ticker: str, horizon_days: int, excess_bp: int, graded_at: datetime) -> dict:
    return _event("idea_graded", ticker, f"{idea_id}:{horizon_days}", graded_at,
                  {"idea_id": idea_id, "horizon_days": horizon_days, "excess_bp": excess_bp,
                   "url": f"/v1/ideas/{idea_id}/grades"})


def price_drop(day: str, ticker: str, price: str, prev_close: str, change_bp: int, level: int,
               quote_ts: str, quote_time: datetime) -> dict:
    return _event("price_drop", ticker, f"{day}:{ticker}:{level}", quote_time,
                  {"price": price, "prev_close": prev_close, "change_bp": change_bp, "level": level,
                   "quote_ts": quote_ts, "list": "priority"})


def ticker_status(symbol: str, status: str, reason: str, decided_at: datetime) -> dict:
    if status not in ("covered", "rejected"):
        raise EventError("bad status")
    return _event("ticker_status", symbol, f"{symbol}:{status}", decided_at,
                  {"symbol": symbol, "status": status, "reason": reason})


def validate(e: dict) -> None:
    """Raise EventError unless the event would be accepted by EventHub for its kind."""
    kind = e.get("kind")
    if kind not in KEYS:
        raise EventError("unknown kind")
    if set(e) - FACT_FIELDS:
        raise EventError("unknown fact field")
    subject = e.get("subject", "")
    if subject != "" and not SUBJECT_RE.match(subject):
        raise EventError("bad subject")
    if not isinstance(e.get("ref"), str) or not e["ref"]:
        raise EventError("bad ref")
    try:
        t = datetime.fromisoformat(str(e.get("event_time")).replace("Z", "+00:00"))
    except ValueError:
        raise EventError("bad event_time") from None
    if t.tzinfo is None:
        raise EventError("event_time needs a zone")
    p = e.get("payload")
    if not isinstance(p, dict) or len(p) > MAX_KEYS:
        raise EventError("bad payload")
    if "text" in p:
        raise EventError("reserved key")
    if set(p) != set(KEYS[kind]):
        raise EventError("payload keys differ from the registered keys")
    for k, v in p.items():
        if not value_ok(v):
            raise EventError(f"bad value for {k}")
