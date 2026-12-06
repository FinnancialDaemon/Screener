"""`screener doctor` (screener.md section 9): read-only checks, one line each: `ok`, `warn`, `FAIL` or `not checked`.

Nothing is written, no schema is created, no DSN, token or path is printed (only setting names and fixed words).
Exit code: 0 when nothing failed (warnings and unchecked items allowed); 3 when the database or the DataFeeder cannot be
reached; otherwise 1 when a check failed. EventHub's registered kinds are not checked (GAP-26: the Screener holds no EventHub
read token).
"""
from __future__ import annotations

from pathlib import Path

from . import config, schema
from .errors import (EXIT_FAILED, EXIT_OK, EXIT_UNAVAILABLE, DatabaseError, FeederConfigError, FeederError, FeederNotFound)
from .feeder_client import FeederClient
from .settings import FILE_KEYS

LISTS = ("universe", "priority", "benchmarks")
STATE_WORD = {"missing": "missing", "bad_mode": "mode is not 600", "not_file": "not a regular file"}


def _say(out, name: str, level: str, detail: str = "") -> None:
    out(f"{name:16}: {level}" + (f" ({detail})" if detail else ""))


def doctor(instance, factory, out) -> int:
    failed, down = False, False

    def say(name, level, detail=""):
        nonlocal failed
        failed = failed or level == "FAIL"
        _say(out, name, level, detail)

    try:
        store = factory(instance, create=False)
    except DatabaseError:
        say("database", "FAIL", "unreachable")
        return EXIT_UNAVAILABLE
    except Exception:                       # never driver text: it can hold a DSN
        say("database", "FAIL", "unreachable")
        return EXIT_UNAVAILABLE
    try:
        say("database", "ok", "reachable")
        have: dict = {}
        try:
            have = store.get_settings()
        except Exception:
            say("settings", "FAIL", "unreadable")
        try:
            v = store.schema_version()
            if v is None:
                say("schema", "FAIL", "not created (a job or `screener config set` creates it)")
            elif v < schema.SCHEMA_VERSION:
                say("schema", "FAIL", f"version {v}, expected {schema.SCHEMA_VERSION}")
            else:
                say("schema", "ok", f"version {v}")
        except Exception:
            say("schema", "FAIL", "unreadable")

        bad = []
        for key in FILE_KEYS:
            if key in have:
                s = config.secret_file_state(Path(have[key]))
                if s != "ok":
                    bad.append(f"{key}: {STATE_WORD[s]}")
        named = [k for k in FILE_KEYS if k in have]
        if bad:
            say("token files", "FAIL", "; ".join(bad))
        elif named:
            say("token files", "ok", ", ".join(named) + " mode 600")
        else:
            say("token files", "not checked", "no token file setting is set")

        feeder = None
        miss = [k for k in ("datafeeder.url", "datafeeder.token_file") if k not in have]
        if miss:
            say("datafeeder", "not checked", "settings unset: " + ", ".join(miss))
        else:
            try:
                feeder = FeederClient(have["datafeeder.url"], have["datafeeder.token_file"],
                                      timeout_s=int(have.get("http.timeout_s", "10")), retries=1)
                feeder.health()
                say("datafeeder", "ok", "answers /v1/health")
            except FeederConfigError as e:
                feeder = None
                say("datafeeder", "FAIL", e.reason)
            except FeederError:
                feeder, down = None, True
                say("datafeeder", "FAIL", "unreachable or refused")
        for name in LISTS:
            label = f"list {name}"
            if feeder is None:
                say(label, "not checked", "DataFeeder not checked")
                continue
            try:
                n = len(feeder.list(name))
                say(label, "ok" if n else "FAIL", f"{n} symbols" if n else "empty")
            except FeederNotFound:
                say(label, "FAIL", "missing")
            except FeederError:
                down = True
                say(label, "FAIL", "unreachable or refused")

        say("eventhub kinds", "not checked", "the Screener holds no EventHub read token (GAP-26)")
        if "eventhub.url" in have and "eventhub.token_file" in have:
            say("eventhub", "not checked", "publishing is checked by `outbox drain`")

        try:
            a = store.active_profile()
            say("active profile", "ok" if a else "FAIL", f"{a.name} v{a.version}" if a else "none; nothing is adopted by default")
        except Exception:
            say("active profile", "FAIL", "unreadable")
        try:
            c = store.outbox_counts()
            if c["queued"] or c["rejected"] or c["capped"]:
                say("outbox", "warn", f"{c['queued']} queued, {c['rejected']} refused, {c['capped']} capped")
            else:
                say("outbox", "ok", "empty")
        except Exception:
            say("outbox", "not checked", "table missing")
    finally:
        store.close()
    if down:
        return EXIT_UNAVAILABLE
    return EXIT_FAILED if failed else EXIT_OK
