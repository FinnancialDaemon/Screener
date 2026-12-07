"""In-memory Store used to test the CLI offline; it records history rows like the append-only tables do."""
from screener.profile import profile_hash
from screener.store import ACTOR, ProfileRow, pick_profile


class MemoryStore:
    def __init__(self):
        self.profiles = []            # ProfileRow (active ignored)
        self.activations = []         # (hash, at, actor)
        self.settings = {}
        self.history = []             # (at, key, old, new, actor, reason)
        self.closed = False

    def close(self):
        self.closed = True

    def _active_hash(self):
        return self.activations[-1][0] if self.activations else None

    def list_profiles(self):
        a = self._active_hash()
        return [ProfileRow(p.name, p.version, p.hash, p.body, p.created_at, p.hash == a)
                for p in sorted(self.profiles, key=lambda p: (p.name, p.version))]

    def active_profile(self):
        return next((p for p in self.list_profiles() if p.active), None)

    def resolve_profile(self, ref):
        return pick_profile(self.list_profiles(), ref)

    def put_profile(self, body, now):
        h = profile_hash(body)
        for p in self.profiles:
            if p.hash == h:
                return p, False
        v = max([p.version for p in self.profiles if p.name == body["name"]], default=0) + 1
        row = ProfileRow(body["name"], v, h, body, now)
        self.profiles.append(row)
        return row, True

    def activate(self, hash, now, actor=ACTOR):
        if self._active_hash() == hash:
            return False
        self.activations.append((hash, now, actor))
        return True

    def get_settings(self):
        return dict(sorted(self.settings.items()))

    def set_setting(self, key, value, now, actor=ACTOR, reason=None):
        old = self.settings.get(key)
        if old == value:
            return False
        self.settings[key] = value
        self.history.append((now, key, old, value, actor, reason))
        return True

    def unset_setting(self, key, now, actor=ACTOR, reason=None):
        if key not in self.settings:
            return False
        self.history.append((now, key, self.settings.pop(key), None, actor, reason))
        return True


class MemoryJobStore(MemoryStore):
    """MemoryStore plus the job-side operations (mirrors jobstore.PgJobMixin; the outbox is a list of event dicts)."""

    def __init__(self):
        super().__init__()
        self.marks = {}               # as_of -> dict
        self.runs = []                # dicts
        self.ideas = []
        self.outbox = []              # (id, event)
        self.counters = {"rejected": 0, "capped": 0}
        self._next = 1
        self.locked = set()
        self.lock_busy = False
        self.grades = []
        self.drops = []
        self.requests = {}            # symbol -> {state, reason, first_requested_on, count, decided_on}

    def ensure_ready(self):
        pass

    def try_job_lock(self, kind):
        if self.lock_busy:
            return False
        self.locked.add(kind)
        return True

    def release_job_lock(self, kind):
        self.locked.discard(kind)

    def _queue(self, e, cap):
        from screener.outbox import check_event
        check_event(e)
        if len(self.outbox) >= cap:
            self.counters["capped"] += 1
            return False
        if any((x["kind"], x["ref"], x["subject"]) == (e["kind"], e["ref"], e["subject"]) for _, x in self.outbox):
            return False
        self.outbox.append((self._next, e))
        self._next += 1
        return True

    def outbox_next(self, limit):
        return list(self.outbox[:limit])

    def outbox_done(self, ids):
        self.outbox = [r for r in self.outbox if r[0] not in set(ids)]

    def outbox_reject(self, id, code):
        self.outbox = [r for r in self.outbox if r[0] != id]
        self.counters["rejected"] += 1

    def outbox_counts(self):
        return {"queued": len(self.outbox), **self.counters}

    def eod_mark(self, as_of):
        return self.marks.get(as_of)

    def eod_latest(self):
        return max(self.marks, default=None)

    def set_eod_waiting(self, as_of, have, size, now):
        if self.marks.get(as_of, {}).get("state") != "closed":
            self.marks[as_of] = {"state": "waiting", "symbols_with_bar": have, "universe_size": size, "closed_at": None}

    def mark_missed(self, dates, now):
        for d in dates:
            if self.marks.get(d, {"state": "waiting"})["state"] == "waiting":
                self.marks[d] = {"state": "missed", "symbols_with_bar": 0, "universe_size": 0, "closed_at": None}

    def close_eod(self, as_of, have, size, now, event, cap):
        from screener.outbox import check_event
        check_event(event)
        if self.marks.get(as_of, {}).get("state") == "closed":
            return False
        self.marks[as_of] = {"state": "closed", "symbols_with_bar": have, "universe_size": size, "closed_at": now}
        self._queue(event, cap)
        return True

    def has_complete_run(self, kind, profile_hash, as_of):
        return any(r["kind"] == kind and r["profile_hash"] == profile_hash and r["as_of"] == as_of and r["complete"] for r in self.runs)

    def has_complete_run_other_profile(self, kind, profile_hash, as_of):
        return any(r["kind"] == kind and r["profile_hash"] != profile_hash and r["as_of"] == as_of and r["complete"] for r in self.runs)

    def begin_run(self, kind, profile_hash, as_of, started_at, bars_as_of, expected):
        self.runs.append({"run_id": len(self.runs) + 1, "kind": kind, "profile_hash": profile_hash, "as_of": as_of,
                          "started_at": started_at, "bars_as_of": bars_as_of, "symbols_expected": expected,
                          "complete": False, "error": None, "skipped": [], "symbols_read": 0})
        return len(self.runs)

    def fail_run(self, run_id, error, now, skipped=()):
        self.runs[run_id - 1].update(complete=False, error=error, skipped=list(skipped))

    def complete_screen(self, run_id, ideas, symbols_read, skipped, now, cap):
        from screener.outbox import check_event
        for _, ev in ideas:
            check_event(ev)
        n = 0
        for i, ev in ideas:
            if any(x["idea_id"] == i["idea_id"] for x in self.ideas):
                continue
            self.ideas.append({**i, "run_id": run_id})
            n += 1
            self._queue(ev, cap)
        self.runs[run_id - 1].update(complete=True, symbols_read=symbols_read, skipped=list(skipped), error=None)
        return n
    # ---- grade, drop (mirror jobstore.PgJobMixin) ----
    def grading_candidates(self):
        return [{**i, "graded": {g["horizon_days"] for g in self.grades if g["idea_id"] == i["idea_id"]}} for i in self.ideas]

    def complete_grade(self, run_id, grades, symbols_read, skipped, now, cap):
        from screener.outbox import check_event
        for _, ev in grades:
            check_event(ev)
        n = 0
        for g, ev in grades:
            if any((x["idea_id"], x["horizon_days"]) == (g["idea_id"], g["horizon_days"]) for x in self.grades):
                continue
            self.grades.append({**g, "run_id": run_id, "graded_at": now})
            n += 1
            self._queue(ev, cap)
        self.runs[run_id - 1].update(complete=True, symbols_read=symbols_read, skipped=list(skipped), error=None)
        return n

    def drops_on(self, day):
        return {(d["ticker"], d["level"]) for d in self.drops if d["date"] == day}

    def record_drop(self, run_id, row, event, cap):
        from screener.outbox import check_event
        check_event(event)
        if (row["ticker"], row["date"], row["level"]) in {(d["ticker"], d["date"], d["level"]) for d in self.drops}:
            return False
        self.drops.append({**row, "run_id": run_id})
        self._queue(event, cap)
        return True

    def finish_run(self, run_id, symbols_read, skipped, now):
        self.runs[run_id - 1].update(complete=True, symbols_read=symbols_read, skipped=list(skipped), error=None)

    def last_screen_asof(self):
        return max((r["as_of"] for r in self.runs if r["kind"] == "screen" and r["complete"]), default=None)

    # ---- owner reads and the request queue (mirror ownerstore.PgOwnerMixin) ----
    def list_runs(self, kind, limit):
        rows = [r for r in self.runs if kind is None or r["kind"] == kind]
        return [{**r, "skipped_count": len(r["skipped"])} for r in reversed(rows)][:limit]

    def prune_runs(self, kind, cutoff):
        """(deleted, kept because a drop row references it): finished, error-free runs of `kind` started before `cutoff`."""
        old = [r for r in self.runs if r["kind"] == kind and r["complete"] and r["error"] is None and r["started_at"] < cutoff]
        used = {d["run_id"] for d in self.drops}
        gone = [r for r in old if r["run_id"] not in used]
        self.runs = [r for r in self.runs if r not in gone]
        return len(gone), len(old) - len(gone)

    def get_idea(self, idea_id):
        return next((i for i in self.ideas if i["idea_id"] == idea_id), None)

    def idea_grades(self, idea_id):
        return sorted((g for g in self.grades if g["idea_id"] == idea_id), key=lambda g: g["horizon_days"])

    def list_requests(self, state):
        return sorted(({"symbol": k, **v} for k, v in self.requests.items() if state is None or v["state"] == state),
                      key=lambda r: (r["first_requested_on"], r["symbol"]))

    def get_request(self, symbol):
        return {"symbol": symbol, **self.requests[symbol]} if symbol in self.requests else None

    def decide_request(self, symbol, state, reason, today, event, cap):
        from screener.outbox import check_event
        check_event(event)
        r = self.requests.get(symbol)
        if r is None or r["state"] != "pending":
            return False
        r.update(state=state, reason=reason, decided_on=today)
        self._queue(event, cap)
        return True
