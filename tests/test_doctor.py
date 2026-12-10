"""`screener doctor` (screener.md section 9): read-only checks, a fixed vocabulary, never a DSN, a token or a path."""
import os

from clifix import configure, go
from runfix import Env
from screener import schema


def mk(tmp_path, **kw):
    e = Env(tmp_path, n=3, **kw)
    e.store.schema_version = lambda: schema.SCHEMA_VERSION
    return e


def lines(e):
    return {ln.split(":")[0].strip(): ln for ln in e.out}


def test_all_good_exits_0_and_names_every_check(tmp_path):
    with mk(tmp_path) as e:
        configure(e)
        e.df.lists["priority"] = ["AAA"]
        assert go(e, "doctor") == 0
        t = lines(e)
        for name in ("database", "schema", "token files", "datafeeder", "list universe", "list priority",
                     "list benchmarks", "eventhub kinds", "active profile", "outbox"):
            assert name in t, name
        assert "not checked" in t["eventhub kinds"]
        assert not any("FAIL" in ln for ln in e.out)
        assert e.store.runs == [] and e.store.outbox == []                  # read-only


def test_empty_or_missing_list_and_missing_profile_fail_with_1(tmp_path):
    with mk(tmp_path) as e:
        configure(e, profile=False)
        e.df.lists["priority"] = []
        del e.df.lists["benchmarks"]
        assert go(e, "doctor") == 1
        t = lines(e)
        assert "FAIL" in t["list priority"] and "FAIL" in t["list benchmarks"] and "ok" in t["list universe"]
        assert "FAIL" in t["active profile"]


def test_settings_unset_is_not_checked_not_invented(tmp_path):
    with mk(tmp_path) as e:
        assert go(e, "doctor") == 1                              # no profile
        t = lines(e)
        assert "not checked" in t["datafeeder"] and "datafeeder.url" in t["datafeeder"]
        assert "not checked" in t["list universe"]


def test_token_file_with_bad_mode_fails_and_never_prints_path_or_secret(tmp_path):
    with mk(tmp_path) as e:
        configure(e)
        tok = e.store.settings["datafeeder.token_file"]
        os.chmod(tok, 0o644)
        assert go(e, "doctor") == 1
        t = lines(e)
        assert "FAIL" in t["token files"] and "datafeeder.token_file" in t["token files"]
        text = "\n".join(e.out)
        assert tok not in text and str(tmp_path) not in text and "dfk_" not in text


def test_datafeeder_down_exits_3(tmp_path):
    with mk(tmp_path) as e:
        configure(e)
        e.df.fail = lambda path, q: 503
        assert go(e, "doctor") == 3
        assert "FAIL" in lines(e)["datafeeder"]


def test_database_down_exits_3_without_driver_text(tmp_path):
    import clifix
    from screener import cli
    from screener.errors import DatabaseError
    out = []

    def factory(inst, create):
        raise DatabaseError("database_unavailable")
    assert cli.main(["--home", str(tmp_path), "doctor"], out.append, store_factory=factory) == 3
    assert "FAIL" in out[0] and "database" in out[0] and "postgresql" not in "\n".join(out)


def test_old_or_missing_schema_fails_and_outbox_backlog_warns(tmp_path):
    with mk(tmp_path) as e:
        configure(e)
        e.store.schema_version = lambda: None
        e.store.outbox.append((1, {"kind": "eod_closed", "subject": "", "ref": "x"}))
        assert go(e, "doctor") == 1
        t = lines(e)
        assert "FAIL" in t["schema"] and "warn" in t["outbox"]
