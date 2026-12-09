import os
import stat
from datetime import datetime, timedelta, timezone

import pytest

from memapi import MemTokenRepo
from pgfix import pg  # noqa: F401
from screener import schema
from screener.auth import AuthError, PgTokenRepo, TokenService, parse_ttl, write_token_file
from screener.clock import FakeClock

T0 = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)


def services(pg=None):
    clock = FakeClock(T0)
    if pg is None:
        repo = MemTokenRepo()
    else:
        schema.ensure_schema(pg)
        repo = PgTokenRepo(pg)
    return TokenService(repo, clock), clock, repo


def _audit_rows(repo, pg):
    return repo.audit if pg is None else pg.execute("SELECT token_id, action, endpoint, status FROM token_audit ORDER BY id").fetchall()


@pytest.fixture(params=["memory", "pg"])
def env(request):
    if request.param == "memory":
        yield (*services(), None)
    else:
        conn = request.getfixturevalue("pg")
        yield (*services(conn), conn)


def test_create_verify_scopes_and_audit(env):
    svc, clock, repo, conn = env
    tid, token = svc.create("desk", "read,request", ttl="7d")
    assert token.startswith(f"sc_{tid}_") and len(token) == 3 + 16 + 1 + 64
    row = svc.verify(token, "read")
    assert row.scopes == ("read", "request") and row.expires_at == T0 + timedelta(days=7)
    assert svc.verify(token, "request").id == tid
    # the secret is not stored, only its hash
    assert token.split("_")[2] not in repr(svc.list()) and row.secret_sha256 != token.split("_")[2]
    assert ("create" in [a[1] for a in _audit_rows(repo, conn)])


def test_failures(env):
    svc, clock, repo, conn = env
    tid, token = svc.create("a", "read", ttl="30d")
    for bad in (None, "", "x", "sc_zz_yy", f"sc_{tid}_{'0' * 64}", f"sc_{'1' * 16}_{'0' * 64}"):
        with pytest.raises(AuthError):
            svc.verify(bad)
    with pytest.raises(AuthError, match="missing scope: request") as e:
        svc.verify(token, "request")
    assert e.value.token_id == tid
    svc.revoke("a")
    with pytest.raises(AuthError, match="revoked"):
        svc.verify(token, "read")
    t2 = svc.create("b", "read", ttl="1h")[1]
    clock.set(T0 + timedelta(hours=1))
    with pytest.raises(AuthError, match="expired"):
        svc.verify(t2, "read")
    actions = [a[1] for a in _audit_rows(repo, conn)]
    assert "denied_secret" in actions and "denied_scope" in actions and "denied_revoked" in actions and "denied_expired" in actions
    # nothing in any audit row holds a secret
    assert all("0" * 64 not in str(a) and token.split("_")[2] not in str(a) for a in _audit_rows(repo, conn))


def test_create_rules(env):
    svc, *_ = env
    for name, scopes, ttl in (("Bad Name", "read", None), ("x", "", None), ("x", "publish", None), ("x", "read", "91d"),
                              ("x", "read", "0d"), ("x", "read", "soon")):
        with pytest.raises(AuthError):
            svc.create(name, scopes, ttl=ttl)
    svc.create("x", "read", ttl="30d")
    with pytest.raises(AuthError, match="exists"):
        svc.create("x", "read", ttl="30d")
    assert svc.create("y", "read", ttl="90d")
    with pytest.raises(AuthError):
        svc.revoke("nope")
    svc.revoke("x")
    with pytest.raises(AuthError, match="already"):
        svc.revoke("x")


def test_parse_ttl():
    assert parse_ttl("2h") == timedelta(hours=2) and parse_ttl("30d") == timedelta(days=30)


def test_token_file_is_mode_600_and_never_overwrites(tmp_path):
    p = tmp_path / "sub" / "t.token"
    p.parent.mkdir()
    write_token_file(p, "sc_x")
    assert stat.S_IMODE(p.stat().st_mode) == 0o600 and p.read_text() == "sc_x\n"
    with pytest.raises(FileExistsError):
        write_token_file(p, "other")


def test_pg_audit_is_append_only_and_tokens_are_hashed_in_the_table(pg):
    svc, clock, repo = services(pg)
    tid, token = svc.create("a", "read", ttl="30d")
    stored = pg.execute("SELECT secret_sha256 FROM tokens").fetchone()[0].strip()
    assert stored != token.split("_")[2] and len(stored) == 64
    svc.audit_call(None, "POST /v1/ticker-requests", 200)
    assert pg.execute("SELECT token_id FROM token_audit WHERE endpoint IS NOT NULL").fetchone()[0] is None
    import psycopg
    with pytest.raises(psycopg.Error):
        pg.execute("UPDATE token_audit SET status = 1")
    with pytest.raises(psycopg.Error):
        pg.execute("DELETE FROM token_audit")


def test_rotate_keeps_id_scopes_and_lifetime_and_honours_the_grace(env):
    svc, clock, repo, conn = env
    tid, old = svc.create("a", "read,request", ttl="10d")
    clock.set(T0 + timedelta(days=2))
    rid, new = svc.rotate("a", "1h")
    assert rid == tid and new != old and new.startswith(f"sc_{tid}_")
    assert svc.verify(new, "request").expires_at == T0 + timedelta(days=12)           # lifetime restarts from now
    assert svc.verify(old, "read").id == tid                                          # inside the grace
    clock.set(T0 + timedelta(days=2, hours=1))
    with pytest.raises(AuthError, match="invalid"):
        svc.verify(old, "read")
    assert svc.verify(new, "read")
    _, newer = svc.rotate("a")                                                         # no grace: the old secret dies at once
    with pytest.raises(AuthError):
        svc.verify(new, "read")
    assert svc.verify(newer, "read")
    assert "rotate" in [a[1] for a in _audit_rows(repo, conn)]
    assert all(newer.split("_")[2] not in str(a) and old.split("_")[2] not in str(a) for a in _audit_rows(repo, conn))


def test_rotate_rules(env):
    svc, *_ = env
    svc.create("a", "read", ttl="30d")
    for grace in ("25h", "2d"):
        with pytest.raises(AuthError, match="grace"):
            svc.rotate("a", grace)
    with pytest.raises(AuthError):
        svc.rotate("nope")
    svc.revoke("a")
    with pytest.raises(AuthError, match="revoked"):
        svc.rotate("a")


def test_audit_lists_rows_and_failed_only(env):
    svc, clock, repo, conn = env
    tid, token = svc.create("a", "read", ttl="30d")
    with pytest.raises(AuthError):
        svc.verify(token, "request")
    svc.audit_call(tid, "GET /v1/ideas", 200)
    allrows, failed = svc.audit(), svc.audit(failed_only=True)
    assert [r[2] for r in allrows] == ["create", "denied_scope", "call"]
    assert [r[2] for r in failed] == ["denied_scope"] and len(svc.audit(limit=2)) == 2


def test_create_requires_ttl_no_library_default(env):
    svc, *_ = env
    with pytest.raises(TypeError):
        svc.create("x", "read")
    with pytest.raises(AuthError):
        svc.create("x", "read", ttl=None)
    import screener.auth
    assert not hasattr(screener.auth, "DEFAULT_TTL")


def test_ttl_none_says_ttl_is_required(env):
    svc, *_ = env
    with pytest.raises(AuthError, match="ttl is required"):
        svc.create("x", "read", ttl=None)
