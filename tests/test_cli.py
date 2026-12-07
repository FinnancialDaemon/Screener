"""CLI offline against an in-memory store; the same store contract runs against PostgreSQL when a test DSN is set."""
import copy
import json
import os
from datetime import datetime, timezone

import pytest

from memstore import MemoryStore
from pgfix import pg  # noqa: F401
from screener import cli, schema
from screener.clock import FakeClock
from screener.profile import profile_hash, validate
from screener.store import PgStore, pick_profile

CLOCK = FakeClock(datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc))


class Harness:
    def __init__(self, tmp_path):
        self.store = MemoryStore()
        self.out = []
        self.tmp = tmp_path
        self.calls = []

    def factory(self, instance, create):
        self.calls.append(create)
        s = self.store
        s.close = lambda: None
        return s

    def run(self, *argv):
        code = cli.main(["--home", str(self.tmp), *argv], self.out.append, clock=CLOCK, store_factory=self.factory)
        return code

    def text(self):
        return "\n".join(self.out)


@pytest.fixture
def h(tmp_path):
    return Harness(tmp_path)


def write_profile(tmp_path, body=None, name="p.json"):
    body = body or copy.deepcopy(cli.EXAMPLE_PROFILE)
    body = copy.deepcopy(body)
    body["note"] = "mine"
    body["name"] = "swing_a"
    f = tmp_path / name
    f.write_text(json.dumps(body))
    return f, body


# ---- the example -------------------------------------------------------------------------------------------------
def test_example_is_labelled_valid_and_never_settable(h, capsys):
    assert h.run("profile", "example") == 0
    body = json.loads(h.text())
    assert "EXAMPLE ONLY" in body["note"] and "not defaults" in body["note"]
    validate(body, ["SPY"])
    assert "not a default" in capsys.readouterr().err
    f = h.tmp / "ex.json"
    f.write_text(h.text())
    h.out.clear()
    assert h.run("profile", "set", str(f)) == 1
    assert "example" in h.text() and h.store.profiles == []


def test_example_is_not_in_any_default_path():
    import screener.store as st
    assert not hasattr(st, "EXAMPLE_PROFILE")


# ---- profile set / use / show / list ---------------------------------------------------------------------------
def test_set_stores_inactive_and_is_idempotent(h):
    f, body = write_profile(h.tmp)
    assert h.run("profile", "set", str(f)) == 0
    assert "version 1" in h.text() and profile_hash(body) in h.text() and "not active" in h.text()
    assert h.store.active_profile() is None and h.store.activations == []
    h.out.clear()
    assert h.run("profile", "set", str(f)) == 0
    assert "already stored" in h.text() and "version 1" in h.text()
    assert len(h.store.profiles) == 1
    body["grade"]["max_wait_sessions"] = 6
    f.write_text(json.dumps(body))
    h.run("profile", "set", str(f))
    assert [p.version for p in h.store.profiles] == [1, 2]


def test_set_refuses_invalid_and_writes_nothing(h):
    f, body = write_profile(h.tmp)
    body["eod"]["completeness_pct"] = 95.0
    f.write_text(json.dumps(body))
    assert h.run("profile", "set", str(f)) == 1
    assert h.store.profiles == [] and h.calls == []           # not even opened
    bad = h.tmp / "bad.json"
    bad.write_text("{nope")
    assert h.run("profile", "set", str(bad)) == 1
    assert h.run("profile", "set", str(h.tmp / "missing.json")) == 1
    assert str(h.tmp) not in h.text()


def test_benchmarks_option_checks_membership(h):
    f, _ = write_profile(h.tmp)
    assert h.run("profile", "validate", str(f), "--benchmarks", "QQQ") == 1
    assert h.run("profile", "validate", str(f), "--benchmarks", "SPY,QQQ") == 0
    assert h.store.profiles == []


def test_use_appends_activation_rows_and_refs(h):
    f, body = write_profile(h.tmp)
    h.run("profile", "set", str(f))
    body["grade"]["max_wait_sessions"] = 6
    f.write_text(json.dumps(body))
    h.run("profile", "set", str(f))
    h.out.clear()
    assert h.run("profile", "use", "swing_a@1") == 0 and "activated" in h.text()
    assert h.run("profile", "use", "swing_a@1") == 0 and "already active" in h.text()
    assert len(h.store.activations) == 1 and h.store.activations[0][2] == "user:cli"
    assert h.run("profile", "use", "swing_a") == 0                       # newest
    assert h.store.active_profile().version == 2
    assert h.run("profile", "use", h.store.profiles[0].hash[:8]) == 0    # hash prefix
    assert h.store.active_profile().version == 1
    assert len(h.store.activations) == 3
    h.out.clear()
    assert h.run("profile", "use", "swing_a@9") == 1
    assert h.run("profile", "use", "zzz") == 1
    assert len(h.store.activations) == 3


def test_show_and_list(h):
    assert h.run("profile", "show") == 4 and "no active profile" in h.text()
    f, body = write_profile(h.tmp)
    h.run("profile", "set", str(f))
    h.run("profile", "use", "swing_a")
    h.out.clear()
    assert h.run("profile", "show") == 0
    assert "(active)" in h.text() and '"completeness_pct": 95' in h.text()
    h.out.clear()
    assert h.run("--json", "profile", "list") == 0
    rows = json.loads(h.text())
    assert rows[0]["active"] is True and rows[0]["hash"] == profile_hash(body)
    h.out.clear()
    assert h.run("profile", "list") == 0 and "ACTIVE" in h.text()


def test_pick_profile_ambiguous_prefix():
    now = CLOCK.now()
    from screener.store import ProfileRow
    rows = [ProfileRow("a", 1, "abcdef" + "0" * 58, {}, now), ProfileRow("b", 1, "abcdef" + "1" * 58, {}, now)]
    with pytest.raises(Exception, match="ambiguous"):
        pick_profile(rows, "abcdef")
    assert pick_profile(rows, "abcdef1").name == "b"


# ---- config -------------------------------------------------------------------------------------------------------
def test_config_set_unset_history(h):
    assert h.run("config", "set", "datafeeder.url", "http://127.0.0.1:8703/", "--reason", "setup") == 0
    assert h.store.settings == {"datafeeder.url": "http://127.0.0.1:8703"}
    assert h.store.history == [(CLOCK.now(), "datafeeder.url", None, "http://127.0.0.1:8703", "user:cli", "setup")]
    assert h.run("config", "set", "datafeeder.url", "http://127.0.0.1:8703") == 0 and "unchanged" in h.text()
    assert len(h.store.history) == 1
    assert h.run("config", "set", "datafeeder.url", "http://localhost:9") == 0
    assert h.store.history[-1][2:4] == ("http://127.0.0.1:8703", "http://localhost:9")
    assert h.run("config", "unset", "datafeeder.url") == 0
    assert h.store.history[-1][2:4] == ("http://localhost:9", None) and h.store.settings == {}
    assert h.run("config", "unset", "datafeeder.url") == 0 and "already unset" in h.text()
    assert len(h.store.history) == 3


@pytest.mark.parametrize("key,value", [
    ("datafeeder.url", "https://127.0.0.1:8703"), ("datafeeder.url", "http://example.com"),
    ("datafeeder.url", "http://u:p@127.0.0.1"), ("datafeeder.token_file", "relative/path"),
    ("http.max_calls_per_minute", "120"), ("http.timeout_s", "0"), ("http.timeout_s", "1.5"),
    ("outbox.cap", "-1"), ("nope.key", "x"), ("ticker_requests.enabled", "1"),
])
def test_config_refuses_bad_values_and_writes_nothing(h, key, value):
    assert h.run("config", "set", key, value) == 1
    assert h.store.settings == {} and h.store.history == []


def test_config_unset_unknown_key(h):
    assert h.run("config", "unset", "nope") == 1


def test_config_show_never_prints_token_and_has_no_defaults(h):
    tok = h.tmp / "df.token"
    tok.write_text("TOPSECRETTOKEN")
    os.chmod(tok, 0o644)
    h.run("config", "set", "datafeeder.token_file", str(tok))
    h.out.clear()
    assert h.run("config", "show") == 0
    text = h.text()
    assert "TOPSECRETTOKEN" not in text and "not 600" in text
    assert "datafeeder.url               unset" in text and "outbox.cap                   unset" in text
    os.chmod(tok, 0o600)
    h.out.clear()
    h.run("config", "show")
    assert "mode 600" in h.text()


# ---- jobs without a profile -----------------------------------------------------------------------------------------
@pytest.mark.parametrize("job", ["run", "grade", "drop"])
def test_jobs_without_profile_exit_4_and_write_nothing(h, job):
    assert h.run(job) == 4
    assert "no active profile" in h.text()
    assert h.calls == [False]                       # opened without schema creation
    assert h.store.profiles == [] and h.store.activations == [] and h.store.history == []


@pytest.mark.parametrize("job", ["grade", "drop"])
def test_job_with_profile_but_settings_unset_does_nothing(h, job):
    f, _ = write_profile(h.tmp)
    h.run("profile", "set", str(f))
    h.run("profile", "use", "swing_a")
    h.out.clear()
    assert h.run(job) == 4 and "settings unset" in h.text()


def test_run_with_profile_but_unset_settings_exits_4(h):
    f, _ = write_profile(h.tmp)
    h.run("profile", "set", str(f))
    h.run("profile", "use", "swing_a")
    h.out.clear()
    assert h.run("run") == 4 and "settings unset" in h.text() and "datafeeder.url" in h.text()


# ---- errors and usage --------------------------------------------------------------------------------------------------
def test_usage_error_is_2(h):
    assert h.run("profile") == 2
    assert h.run("nonsense") == 2
    assert h.run("--port", "x", "config", "show") == 2


def test_bad_instance_name(h):
    assert h.run("--instance", "Bad!", "config", "show") == 1


def test_database_down_is_3_and_hides_dsn(tmp_path):
    from screener import config as cfg
    i = cfg.get_instance(None, tmp_path)
    i.secrets_dir.mkdir()
    i.pg_dsn_file.write_text("postgresql://u:topsecretpw@127.0.0.1:1/x\n")
    os.chmod(i.pg_dsn_file, 0o600)
    out = []
    assert cli.main(["--home", str(tmp_path), "config", "show"], out.append) == 3
    assert out == ["error: database_unavailable"]
    assert cli.main(["--home", str(tmp_path / "other"), "config", "show"], out.append) == 1     # no pg.dsn
    assert "pg.dsn" in out[-1] and "topsecretpw" not in "".join(out)


def test_main_module_exists():
    import screener.__main__  # noqa: F401  (imports cli; exit happens only when run as a program)


# ---- the real store, same contract (skipped without SCREENER_TEST_PG_DSN) -------------------------------------------
def test_pgstore_contract(pg):  # noqa: F811
    import psycopg
    s = PgStore(pg)
    assert s.active_profile() is None and s.list_profiles() == [] and s.get_settings() == {}      # no schema yet: empty
    schema.ensure_schema(pg)
    body = {"name": "n", "k": ["v"]}
    r1, c1 = s.put_profile(body, CLOCK.now())
    r2, c2 = s.put_profile(body, CLOCK.now())
    assert (c1, c2) == (True, False) and r1.version == r2.version == 1 and r1.hash == profile_hash(body)
    r3, _ = s.put_profile({"name": "n", "k": []}, CLOCK.now())
    assert r3.version == 2
    assert s.activate(r1.hash, CLOCK.now()) and not s.activate(r1.hash, CLOCK.now())
    assert s.activate(r3.hash, CLOCK.now())
    assert s.active_profile().hash == r3.hash and s.resolve_profile("n@1").hash == r1.hash
    assert s.resolve_profile(r1.hash[:10]).version == 1
    assert pg.execute("SELECT count(*) FROM profile_activations").fetchone()[0] == 2
    assert s.set_setting("outbox.cap", "5", CLOCK.now(), reason="r") and not s.set_setting("outbox.cap", "5", CLOCK.now())
    assert s.set_setting("outbox.cap", "6", CLOCK.now())
    assert s.get_settings() == {"outbox.cap": "6"}
    assert s.unset_setting("outbox.cap", CLOCK.now()) and not s.unset_setting("outbox.cap", CLOCK.now())
    hist = pg.execute("SELECT key, old, new, actor, reason FROM settings_history ORDER BY id").fetchall()
    assert hist == [("outbox.cap", None, "5", "user:cli", "r"), ("outbox.cap", "5", "6", "user:cli", None),
                    ("outbox.cap", "6", None, "user:cli", None)]
    with pytest.raises(psycopg.Error, match="append-only"):
        pg.execute("DELETE FROM settings_history")


def test_unexpected_exception_prints_a_fixed_line_and_exits_1(tmp_path):
    out = []

    def factory(inst, create):
        raise RuntimeError("boom postgresql://u:hunter2@h/db")
    assert cli.main(["--home", str(tmp_path), "profile", "list"], out.append, clock=CLOCK, store_factory=factory) == 1
    assert out == ["error: internal_error"]


def test_driver_error_prints_a_fixed_line_and_exits_3(tmp_path):
    import psycopg
    out = []

    def factory(inst, create):
        raise psycopg.OperationalError("connection to host=h password=hunter2 failed")
    assert cli.main(["--home", str(tmp_path), "profile", "list"], out.append, clock=CLOCK, store_factory=factory) == 3
    assert out == ["error: database_unavailable"]


@pytest.mark.parametrize("key", ["requests.per_token_per_day", "requests.max_pending", "requests.expiry_days", "requests.min_bars"])
def test_request_limits_can_be_set_by_the_owner_and_have_no_defaults(h, key):
    """Ticker requests are adopted (v2.0): the limits are the owner's numbers, settable at the CLI, unset until then."""
    assert h.run("config", "show") == 0 and f"{key}" in h.text() and h.store.settings == {}
    assert h.run("config", "set", key, "7") == 0 and h.store.settings == {key: "7"}
    for bad in ("0", "-1", "1.5", "x"):
        assert h.run("config", "set", key, bad) == 1
    assert h.store.settings == {key: "7"}


def test_allowed_types_is_a_validated_owner_setting_with_no_default(h):
    """screener.md 7.5: `requests.allowed_types` (`stock,etf`): a closed list, normalised, never defaulted."""
    assert h.run("config", "show") == 0 and "requests.allowed_types" in h.text() and h.store.settings == {}
    assert h.run("config", "set", "requests.allowed_types", " ETF , stock,etf ") == 0
    assert h.store.settings == {"requests.allowed_types": "etf,stock"}
    for bad in ("future", "stock,,etf", "stock;etf", ",", "stock etf", "index"):
        assert h.run("config", "set", "requests.allowed_types", bad) == 1
    assert h.store.settings == {"requests.allowed_types": "etf,stock"}
