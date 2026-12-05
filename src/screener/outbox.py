"""The outbox (screener.md 7.6): validation before queueing, and the drain at the end of each job.

Queueing happens inside the store, in the same transaction as the fact it announces (see `jobstore`). The drain follows the
DataFeeder sink: 200 deletes (a duplicate answer is a 200 too), 400/413/422 bisect down to the one bad fact, which is
counted as rejected and removed, and any other answer (401, 403, 429, 5xx, unreachable) keeps the rows and stops (the next
job retries; a job has no loop, so "back off" is "stop here").
"""
from __future__ import annotations

from dataclasses import dataclass

from . import events
from .errors import HubUnavailable

BATCH = 100
REJECT_STATUSES = (400, 413, 422)


def check_event(e: dict) -> dict:
    """Raise EventError unless EventHub would accept `e`; returns it. Called before anything is queued."""
    events.validate(e)
    return e


@dataclass
class DrainResult:
    delivered: int = 0
    rejected: int = 0
    error: str | None = None        # fixed text; None when the queue was emptied (or was empty)


def drain(store, hub) -> DrainResult:
    """Post the oldest rows in batches of at most 100 until the queue is empty or a failure stops it."""
    res = DrainResult()
    while True:
        rows = store.outbox_next(BATCH)
        if not rows:
            return res
        if not _deliver(store, hub, rows, res):
            return res


def _deliver(store, hub, rows, res) -> bool:
    try:
        status = hub.post_events([e for _, e in rows])
    except HubUnavailable:
        res.error = "eventhub unreachable"
        return False
    if status == 200:
        store.outbox_done([i for i, _ in rows])
        res.delivered += len(rows)
        return True
    if status in REJECT_STATUSES:
        if len(rows) == 1:
            store.outbox_reject(rows[0][0], f"http {status}")
            res.rejected += 1
            return True
        mid = len(rows) // 2
        return _deliver(store, hub, rows[:mid], res) and _deliver(store, hub, rows[mid:], res)
    res.error = f"eventhub answered http {status}" + (" (token refused)" if status in (401, 403) else "")
    return False
