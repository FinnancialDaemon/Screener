"""Home, instance, ports, secret-file modes."""
import os
from pathlib import Path

import pytest

from screener import config
from screener.errors import ConfigError


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for k in ("SCREENER_HOME", "FINDAEMON_HOME", "SCREENER_PORT", "SCREENER_INSTANCE"):
        monkeypatch.delenv(k, raising=False)


def test_home_chain(monkeypatch, tmp_path):
    assert config.screener_home() == Path.home().absolute() / ".screener"
    monkeypatch.setenv("FINDAEMON_HOME", str(tmp_path))
    assert config.screener_home() == tmp_path / "screener"
    monkeypatch.setenv("SCREENER_HOME", str(tmp_path / "x"))
    assert config.screener_home() == tmp_path / "x"
    monkeypatch.setenv("SCREENER_HOME", "")
    assert config.screener_home() == tmp_path / "screener"


def test_instance_paths(tmp_path):
    i = config.get_instance(None, tmp_path)
    assert i.name == "default"
    assert i.root == tmp_path / "instances" / "default"
    assert i.secrets_dir == tmp_path / "secrets"
    assert i.pg_dsn_file == tmp_path / "secrets" / "pg.dsn"
    assert i.pidfile.name == "screener.pid" and i.logfile.name == "screener.log"


def test_ports(monkeypatch, tmp_path):
    assert config.get_instance(None, tmp_path).port == 8705
    assert config.get_instance("live", tmp_path).port == 8805
    assert config.get_instance(None, tmp_path, 9000).port == 9000
    monkeypatch.setenv("SCREENER_PORT", "9100")
    assert config.get_instance(None, tmp_path).port == 9100
    assert config.get_instance(None, tmp_path, 9000).port == 9000
    monkeypatch.setenv("SCREENER_PORT", "abc")
    with pytest.raises(ConfigError):
        config.get_instance(None, tmp_path).port


def test_bad_names_and_ports(tmp_path):
    for bad in ("Bad", "1x", "a b", "x" * 21, "../x"):
        with pytest.raises(ConfigError):
            config.get_instance(bad, tmp_path)
    with pytest.raises(ConfigError):
        config.get_instance(None, tmp_path, 70000)


def test_instance_env(monkeypatch, tmp_path):
    monkeypatch.setenv("SCREENER_INSTANCE", "paper")
    assert config.get_instance(None, tmp_path).name == "paper"


def test_secret_file_modes(tmp_path):
    f = tmp_path / "pg.dsn"
    assert config.secret_file_state(f) == "missing"
    f.write_text("x")
    os.chmod(f, 0o644)
    assert config.secret_file_state(f) == "bad_mode"
    with pytest.raises(ConfigError, match="mode 600"):
        config.require_secret_file(f)
    os.chmod(f, 0o600)
    assert config.secret_file_state(f) == "ok"
    assert config.require_secret_file(f) == f
    assert config.secret_file_state(tmp_path) == "not_file"
    with pytest.raises(ConfigError, match="missing"):
        config.require_secret_file(tmp_path / "nope")


def test_secrets_dir_state(tmp_path):
    i = config.get_instance(None, tmp_path)
    assert i.secrets_dir_state() == "missing"
    i.secrets_dir.mkdir()
    os.chmod(i.secrets_dir, 0o755)
    assert i.secrets_dir_state() == "bad_mode"
    os.chmod(i.secrets_dir, 0o700)
    assert i.secrets_dir_state() == "ok"
