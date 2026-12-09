import json
import os
import stat
import threading
import urllib.request
from datetime import datetime, timezone

import pytest

from memapi import MemTokenRepo
from memstore import MemoryStore
from pgfix import pg  # noqa: F401
from screener import cli, config, daemon
from screener.clock import FakeClock

CLOCK = FakeClock(datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc))


class TokStore(MemoryStore):
    def __init__(self):
        super().__init__()
        self.token_repo = MemTokenRepo()


class Harness:
    def __init__(self, tmp):
        self.store, self.out, self.tmp = TokStore(), [], tmp
        self.store.close = lambda: None

    def run(self, *argv):
        return cli.main(["--home", str(self.tmp), *argv], self.out.append, clock=CLOCK, store_factory=lambda i, create: self.store)


def test_token_create_requires_ttl(tmp_path):
    h = Harness(tmp_path)
    assert h.run("tokens", "create", "nottl") != 0 and "--ttl" in h.out[-1] and len(h.out) == 1
    h.out.clear()
    assert h.run("tokens", "list") == 0 and not any("nottl" in line for line in h.out)
    for blank in ("", "  "):                                                                # blank is the same usage error
        h.out.clear()
        assert h.run("tokens", "create", "nottl", "--ttl", blank) != 0 and "--ttl" in h.out[-1]
    assert h.run("tokens", "create", "nottl", "--ttl", "91d") == 1                             # the 90 day maximum stays
    assert h.run("tokens", "create", "nottl", "--ttl", "90d") == 0

def test_token_create_list_revoke_cli(tmp_path):
    h = Harness(tmp_path)
    assert h.run("tokens", "create", "desk", "--scopes", "read,request", "--ttl", "7d") == 0
    token = h.out[0]
    assert token.startswith("sc_") and "only time" in h.out[1]
    h.out.clear()
    assert h.run("token", "list") == 0
    assert "desk" in h.out[0] and "scopes=read,request" in h.out[0] and "active" in h.out[0] and token.split("_")[2] not in h.out[0]
    assert h.run("tokens", "create", "desk", "--ttl", "30d") == 1 and "exists" in h.out[-1]
    assert h.run("tokens", "create", "x", "--ttl", "30d", "--scopes", "admin") == 1
    assert h.run("tokens", "revoke", "desk") == 0
    assert h.run("tokens", "revoke", "desk") == 1
    assert h.run("tokens", "create", "y", "--ttl", "200d") == 1
    # no secret ever sits in the audit rows
    assert not any(token.split("_")[2] in str(a) for a in h.store.token_repo.audit)


def test_token_file_mode_600_and_secret_not_printed(tmp_path):
    h = Harness(tmp_path)
    f = tmp_path / "secrets" / "desk.token"
    assert h.run("tokens", "create", "desk", "--ttl", "30d", "--file", str(f)) == 0
    assert stat.S_IMODE(f.stat().st_mode) == 0o600 and f.read_text().startswith("sc_")
    assert f.read_text().strip() not in "\n".join(h.out)
    assert h.run("tokens", "create", "desk2", "--ttl", "30d", "--file", str(f)) == 1          # never overwrites
    assert [r.name for r in h.store.token_repo.list()] == ["desk"]


def test_no_secret_flag_exists():
    p = cli.build_parser()
    with pytest.raises(SystemExit):
        p.parse_args(["tokens", "create", "x", "--ttl", "30d", "--secret", "abc"])


def test_status_and_stop_without_a_daemon(tmp_path):
    h = Harness(tmp_path)
    assert h.run("status") == 0 and "not running" in h.out[-1]
    assert h.run("stop") == 0 and "not running" in h.out[-1]


def test_pidfile_handling(tmp_path):
    inst = config.get_instance(None, tmp_path, None)
    assert daemon.read_pid(inst) is None
    inst.run_dir.mkdir(parents=True)
    inst.pidfile.write_text("999999999")
    assert daemon.read_pid(inst) is None and not inst.pidfile.exists()       # stale file removed
    inst.pidfile.write_text(str(os.getpid()))
    assert daemon.read_pid(inst) == os.getpid()
    other = os.getppid()
    inst.pidfile.write_text(str(other))
    out = []
    assert daemon.run_with_pidfile(inst, out.append) == 1 and "already runs" in out[0]


def test_serve_refuses_without_dsn(tmp_path):
    inst = config.get_instance(None, tmp_path, 0)
    out = []
    assert daemon.run_with_pidfile(inst, out.append) == 1
    assert not inst.pidfile.exists()


def test_daemon_serves_against_postgres_and_stops(pg, tmp_path):
    dsn = os.environ["SCREENER_TEST_PG_DSN"]
    name = pg.execute("SELECT current_schema()").fetchone()[0]
    inst = config.get_instance(None, tmp_path, 0)
    stop, ready, out = threading.Event(), threading.Event(), []
    box = {}

    def go():
        box["code"] = daemon.run_with_pidfile(inst, out.append, port=0, stop=stop, handle_signals=False, dsn=dsn,
                                              schema_name=name, on_ready=lambda p: (box.setdefault("port", p), ready.set()))
    t = threading.Thread(target=go)
    t.start()
    try:
        assert ready.wait(10)
        assert inst.pidfile.read_text() == str(os.getpid())
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{box['port']}/v1/health") as r:
            body = json.loads(r.read())
        assert r.status == 200 and body["status"] == "no_active_profile" and body["active_profile"] is None
        assert daemon.health(box["port"])
    finally:
        stop.set()
        t.join(10)
    assert box["code"] == 0 and not inst.pidfile.exists()
    assert not any("sc_" in line or "host=" in line for line in out)


def test_token_rotate_and_audit_cli(tmp_path):
    h = Harness(tmp_path)
    h.run("tokens", "create", "desk", "--ttl", "30d")
    old = h.out[0]
    h.out.clear()
    assert h.run("tokens", "rotate", "desk", "--grace", "1h") == 0
    new = h.out[0]
    assert new.startswith("sc_") and new != old and "only time" in h.out[1]
    assert h.run("tokens", "rotate", "desk", "--grace", "2d") == 1
    assert h.run("tokens", "rotate", "nope") == 1
    h.out.clear()
    assert h.run("tokens", "audit") == 0 and any("rotate" in line for line in h.out)
    assert all(old.split("_")[2] not in line and new.split("_")[2] not in line for line in h.out)
    assert h.run("tokens", "audit", "--failed", "--limit", "5") == 0


def test_token_rotate_revoked_and_audit_limit_refusals(tmp_path):
    h = Harness(tmp_path)
    h.run("tokens", "create", "desk", "--ttl", "30d")
    h.run("tokens", "revoke", "desk")
    h.out.clear()
    assert h.run("tokens", "rotate", "desk") == 1 and "revoked" in h.out[-1]
    assert h.run("tokens", "audit", "--limit", "0") == 1
    assert h.run("tokens", "rotate", "desk", "--grace", "soon") == 1


def test_rotate_file_writes_secret_only_to_the_file(tmp_path):
    h = Harness(tmp_path)
    h.run("tokens", "create", "desk", "--ttl", "30d")
    old = h.out[0]
    h.out.clear()
    f = tmp_path / "s" / "new.token"
    assert h.run("tokens", "rotate", "desk", "--grace", "1h", "--file", str(f)) == 0
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    secret = f.read_text().strip()
    assert secret.startswith("sc_") and secret != old
    assert h.out == [str(f)]                                       # prints only the path
    assert secret.split("_")[2] not in "\n".join(h.out)


def test_rotate_file_refusals_change_nothing(tmp_path):
    h = Harness(tmp_path)
    h.run("tokens", "create", "desk", "--ttl", "30d")
    before = h.store.token_repo.find("desk")
    exists = tmp_path / "e.token"
    exists.write_text("keep")
    link = tmp_path / "l.token"
    link.symlink_to(tmp_path / "target")
    for target in (str(exists), str(link), "", "   "):
        assert h.run("tokens", "rotate", "desk", "--file", target) == 1
    assert exists.read_text() == "keep" and not (tmp_path / "target").exists()
    assert h.run("tokens", "rotate", "desk", "--grace", "2d", "--file", str(tmp_path / "g.token")) == 1
    assert not (tmp_path / "g.token").exists()
    assert h.store.token_repo.find("desk") == before
    assert not [a for a in h.store.token_repo.audit if a[1] == "rotate"]


def test_rotate_file_write_failure_commits_nothing(tmp_path):
    h = Harness(tmp_path)
    h.run("tokens", "create", "desk", "--ttl", "30d")
    before = h.store.token_repo.find("desk")
    blocker = tmp_path / "blocker"
    blocker.write_text("x")                                        # parent is a regular file: the write must fail
    assert h.run("tokens", "rotate", "desk", "--file", str(blocker / "n.token")) == 1
    assert h.store.token_repo.find("desk") == before
    assert not [a for a in h.store.token_repo.audit if a[1] == "rotate"]


def test_rotate_without_file_unchanged(tmp_path):
    h = Harness(tmp_path)
    h.run("tokens", "create", "desk", "--ttl", "30d")
    h.out.clear()
    assert h.run("tokens", "rotate", "desk") == 0 and h.out[0].startswith("sc_")


def test_audit_user_json_lists_that_users_tokens_without_secrets(tmp_path):
    h = Harness(tmp_path)
    h.run("tokens", "create", "ana.screener", "--ttl", "7d")
    secret = h.out[0].split("_")[2]
    h.run("tokens", "create", "ana.desk", "--ttl", "30d")
    h.run("tokens", "create", "anabel.screener", "--ttl", "30d")
    h.run("tokens", "create", "bob.screener", "--ttl", "30d")
    tid = h.store.token_repo.find("ana.screener").id
    h.store.token_repo.add_audit(CLOCK.now(), tid, "call", "GET /v1/ideas", 200)
    h.store.token_repo.add_audit(CLOCK.now(), tid, "call", "GET /v1/ideas", 200)
    h.out.clear()
    assert h.run("tokens", "audit", "--user", "ana", "--json") == 0
    rows = json.loads("\n".join(h.out))
    assert [r["name"] for r in rows] == ["ana.desk", "ana.screener"]
    s = rows[1]
    assert s["status"] == "active" and s["calls"] == 2 and s["expires_at"].startswith("2026-12-12")
    assert s["last_used"] and rows[0]["calls"] == 0 and rows[0]["last_used"] is None
    blob = "\n".join(h.out)
    assert secret not in blob and "sha" not in blob and "hash" not in blob
    h.out.clear()
    assert h.run("tokens", "audit", "--user", "nobody", "--json") == 0 and json.loads(h.out[0]) == []


def test_audit_user_refusals(tmp_path):
    h = Harness(tmp_path)
    for bad in ("Ana", "1a", "a b", "", "a" * 25):
        assert h.run("tokens", "audit", "--user", bad, "--json") == 1
    assert h.run("tokens", "audit", "--user", "ana") == 2          # --user needs --json
    assert h.run("tokens", "audit", "--json") == 2                 # --json needs --user


# ---- hardening pass -------------------------------------------------------------------------------------------

class FlakyCommit:
    """Wraps a MemTokenRepo: leaving atomic() raises (a failed commit); `applied` says whether the change had committed."""
    def __init__(self, repo, applied):
        self._repo, self._applied = repo, applied

    def __getattr__(self, n):
        return getattr(self._repo, n)

    def atomic(self):
        from contextlib import contextmanager

        @contextmanager
        def cm():
            snap = (dict(self._repo.rows), list(self._repo.audit), list(getattr(self._repo, "audit_at", [])))
            with self._repo.atomic():
                yield
            if not self._applied:
                self._repo.rows, self._repo.audit, self._repo.audit_at = snap
            raise RuntimeError("commit failed")
        return cm()


def _real(tmp_path):
    return tmp_path.resolve()


def test_file_path_refuses_dotdot_and_symlinked_ancestors(tmp_path):
    t = _real(tmp_path)
    h = Harness(t)
    h.run("tokens", "create", "desk", "--ttl", "30d")
    (t / "real").mkdir()
    (t / "link").symlink_to(t / "real")
    assert h.run("tokens", "rotate", "desk", "--file", str(t / "real" / ".." / "x.token")) == 1
    assert h.run("tokens", "rotate", "desk", "--file", str(t / "link" / "x.token")) == 1
    assert h.run("tokens", "rotate", "desk", "--file", str(t / "link" / "sub" / "x.token")) == 1
    assert not list((t / "real").iterdir())


def test_new_parents_are_0700_each(tmp_path):
    t = _real(tmp_path)
    h = Harness(t)
    h.run("tokens", "create", "desk", "--ttl", "30d")
    old = os.umask(0o022)
    try:
        assert h.run("tokens", "rotate", "desk", "--file", str(t / "a" / "b" / "x.token")) == 0
    finally:
        os.umask(old)
    assert stat.S_IMODE((t / "a").stat().st_mode) == 0o700 and stat.S_IMODE((t / "a" / "b").stat().st_mode) == 0o700


def test_failure_before_commit_unlinks_only_a_file_this_call_created(tmp_path, monkeypatch):
    t = _real(tmp_path)
    h = Harness(t)
    h.run("tokens", "create", "desk", "--ttl", "30d")
    from screener import auth, serve_cmds
    before = h.store.token_repo.find("desk")

    def boom(fd):
        raise OSError("disk")
    monkeypatch.setattr(os, "fsync", boom)
    f = t / "n.token"
    assert h.run("tokens", "rotate", "desk", "--file", str(f)) == 1
    assert not f.exists() and h.store.token_repo.find("desk") == before
    monkeypatch.undo()
    assert auth and serve_cmds


def test_exists_race_never_touches_other_file(tmp_path, monkeypatch):
    t = _real(tmp_path)
    h = Harness(t)
    h.run("tokens", "create", "desk", "--ttl", "30d")
    f = t / "n.token"
    real_lexists = os.path.lexists
    state = {"n": 0}

    def late(p):                       # the pre-check sees nothing; another process then creates the file
        r = real_lexists(p)
        if str(p) == str(f) and state["n"] == 0:
            state["n"] = 1
            f.write_text("theirs")
            return False
        return r
    monkeypatch.setattr(os.path, "lexists", late)
    assert h.run("tokens", "rotate", "desk", "--file", str(f)) == 1
    assert f.read_text() == "theirs"


def test_commit_failure_with_old_secret_still_live_unlinks(tmp_path):
    t = _real(tmp_path)
    h = Harness(t)
    h.run("tokens", "create", "desk", "--ttl", "30d")
    h.store.token_repo = FlakyCommit(h.store.token_repo, applied=False)
    f = t / "n.token"
    assert h.run("tokens", "rotate", "desk", "--file", str(f)) == 1
    assert not f.exists()


def test_commit_failure_unknown_outcome_keeps_file_and_says_so(tmp_path):
    t = _real(tmp_path)
    h = Harness(t)
    h.run("tokens", "create", "desk", "--ttl", "30d")
    h.store.token_repo = FlakyCommit(h.store.token_repo, applied=True)
    f = t / "n.token"
    h.out.clear()
    assert h.run("tokens", "rotate", "desk", "--file", str(f)) == 1
    assert f.exists() and any("unknown" in line and str(f) in line for line in h.out)
    assert f.read_text().strip() not in "\n".join(h.out)


def test_keyboard_interrupt_before_commit_unlinks(tmp_path, monkeypatch):
    t = _real(tmp_path)
    h = Harness(t)
    h.run("tokens", "create", "desk", "--ttl", "30d")

    def stop(fd):
        raise KeyboardInterrupt
    monkeypatch.setattr(os, "fsync", stop)
    f = t / "n.token"
    with pytest.raises(KeyboardInterrupt):
        h.run("tokens", "rotate", "desk", "--file", str(f))
    assert not f.exists()


def test_file_is_fsynced_before_commit(tmp_path, monkeypatch):
    t = _real(tmp_path)
    h = Harness(t)
    h.run("tokens", "create", "desk", "--ttl", "30d")
    calls = []
    real = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: (calls.append(len(h.store.token_repo.audit)), real(fd))[1])
    n_audit = len(h.store.token_repo.audit)
    assert h.run("tokens", "rotate", "desk", "--file", str(t / "n.token")) == 0
    assert calls and calls[0] == n_audit + 1          # synced after the rotate row was staged, inside the transaction


def test_audit_user_json_rejects_failed_and_limit_with_usage_exit(tmp_path):
    h = Harness(tmp_path)
    assert h.run("tokens", "audit", "--user", "ana", "--json", "--failed") == 2
    assert h.run("tokens", "audit", "--user", "ana", "--json", "--limit", "3") == 2
    assert h.run("tokens", "audit", "--user", "ana") == 2
    assert h.run("tokens", "audit", "--json") == 2


def test_audit_json_and_text_outputs_are_really_utc(tmp_path, monkeypatch):
    import time
    from dataclasses import replace
    from datetime import timedelta, timezone
    monkeypatch.setenv("TZ", "America/Chicago")
    time.tzset()
    try:
        h = Harness(tmp_path)
        h.run("tokens", "create", "ana.screener", "--ttl", "1d")
        repo = h.store.token_repo
        row = repo.find("ana.screener")
        cst = timezone(timedelta(hours=-6))                      # PostgreSQL hands back the session's zone
        repo.rows[row.id] = replace(row, expires_at=row.expires_at.astimezone(cst), created_at=row.created_at.astimezone(cst))
        repo.add_audit(CLOCK.now().astimezone(cst), row.id, "call", "GET /v1/ideas", 200)
        want_exp = (CLOCK.now() + timedelta(days=1)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        h.out.clear()
        assert h.run("tokens", "audit", "--user", "ana", "--json") == 0
        r = json.loads("\n".join(h.out))[0]
        assert r["expires_at"] == want_exp
        assert r["last_used"] == CLOCK.now().astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        h.out.clear()
        assert h.run("tokens", "audit") == 0
        assert any(CLOCK.now().astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") in line for line in h.out)
    finally:
        monkeypatch.undo()
        time.tzset()


def test_create_file_refuses_dotdot_and_symlinked_ancestors(tmp_path):
    t = tmp_path.resolve()
    h = Harness(t)
    (t / "real").mkdir()
    (t / "link").symlink_to(t / "real")
    assert h.run("tokens", "create", "a", "--ttl", "30d", "--file", str(t / "real" / ".." / "x.token")) == 1
    assert h.run("tokens", "create", "b", "--ttl", "30d", "--file", str(t / "link" / "x.token")) == 1
    assert h.run("tokens", "create", "c", "--ttl", "30d", "--file", str(t / "link" / "n" / "x.token")) == 1
    assert not list((t / "real").iterdir()) and h.store.token_repo.list() == []
