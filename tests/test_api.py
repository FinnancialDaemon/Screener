import json
import re
import threading
import urllib.error
import urllib.request
from datetime import timedelta
from decimal import Decimal

import pytest

from memapi import T0, make_app
from pgfix import pg  # noqa: F401
from screener import api, schema
from screener.clock import FakeClock

H = lambda t: {"Authorization": f"Bearer {t}"}


@pytest.fixture
def env():
    clock = FakeClock(T0)
    app, svc, repo, data = make_app(clock)
    _, read = svc.create("reader", "read", ttl="30d")
    _, req = svc.create("requester", "read,request", ttl="30d")
    return app, svc, repo, data, read, req, clock


def get(app, path, token=None, method="GET", body=b"", client="1.2.3.4"):
    return app.handle(method, path, H(token) if token else {}, body, client)


def test_health_public_envelope(env):
    app, svc, repo, data, read, req, clock = env
    r = get(app, "/v1/health?ignored=1")
    assert r.status == 200 and r.headers["Cache-Control"] == "no-store"
    assert r.body["provider"] == "screener" and r.body["as_of"] == "2026-12-05T12:00:00Z" and r.body["status"] == "ready"
    assert r.body["active_profile"]["name"] == "p" and r.body["version"] == "0.1.0"
    data.active = None
    assert get(app, "/v1/health").body["status"] == "no_active_profile"
    data.down = True
    r = get(app, "/v1/health")
    assert r.status == 503 and r.body["code"] == "not_ready"


def test_auth_required_and_scopes(env):
    app, svc, repo, data, read, req, clock = env
    assert get(app, "/v1/ideas").status == 401
    assert get(app, "/v1/ideas", "sc_bad").status == 401
    r = get(app, "/v1/ticker-requests", read, "POST", b'{"symbol":"AB"}')
    assert r.status == 403 and r.body["code"] == "forbidden"
    assert get(app, "/v1/ideas", read).status == 200
    svc.revoke("reader")
    assert get(app, "/v1/ideas", read).status == 401
    assert get(app, "/v1/ideas", read, method="DELETE").status == 405
    assert get(app, "/v1/ideas", read, method="DELETE").headers["Allow"] == "GET"
    assert get(app, "/v1/nope", req).status == 404


def test_no_secret_or_exception_text_in_any_response(env):
    app, svc, repo, data, read, req, clock = env
    data.ideas = lambda **k: 1 / 0
    r = get(app, "/v1/ideas", read)
    assert r.status == 500 and r.body["reason"] == "internal error" and "division" not in json.dumps(r.body)
    assert read.split("_")[2] not in api.encode(get(app, "/v1/ideas", "sc_x").body)


def test_ideas_paging_filters_validation(env):
    app, svc, repo, data, read, req, clock = env
    r = get(app, "/v1/ideas?limit=2", read)
    assert [i["idea_id"][-1] for i in r.body["ideas"]] == ["1", "2"] and r.body["next_after"] == "2"
    assert r.body["quality"] == "delayed" and "snapshot" not in r.body["ideas"][0]
    r2 = get(app, "/v1/ideas?limit=2&after=2", read)
    assert r2.body["ideas"][0]["idea_id"].endswith("3")
    last = get(app, "/v1/ideas?limit=2&after=4", read)
    assert len(last.body["ideas"]) == 1 and last.body["next_after"] is None
    assert get(app, "/v1/ideas?ticker=zzz", read).body["ideas"] == []
    for bad in ("limit=0", "limit=201", "limit=x", "after=-1", "ticker=1X", "as_of=2026-02-30", "as_of=2026-1-1",
                "since=2026-12-01", "horizon=WEEK"):
        assert get(app, "/v1/ideas?" + bad, read).status == 422, bad
    r = get(app, "/v1/ideas?foo=1", read)
    assert r.status == 422 and r.body["code"] == "unknown_parameter"
    assert get(app, "/v1/ideas?since=2026-12-01T00:00:00Z&as_of=2026-12-04&horizon=SWING&ticker=aaa", read).status == 200


def test_horizon_filter_day_short_accepted_day_rejected(env):
    app, svc, repo, data, read, req, clock = env
    # DAY/SHORT is a valid horizon_class; a bare DAY is not.
    assert get(app, "/v1/ideas?horizon=DAY%2FSHORT", read).status == 200
    assert get(app, "/v1/ideas?horizon=DAY", read).status == 422
    assert get(app, "/v1/ideas?horizon=DAY%2FSHORT", read).body["ideas"] == []


def test_ideas_status_filter_embedded_grade(env):
    app, svc, repo, data, read, req, clock = env
    iid = data.ideas_rows[0]["idea_id"]
    # all: every idea; grade embedded on the first (graded) idea only
    r = get(app, "/v1/ideas?status=all", read)
    assert r.status == 200 and len(r.body["ideas"]) == 5
    assert r.body["ideas"][0]["idea_id"] == iid
    g = r.body["ideas"][0]["grade"]
    assert g is not None and set(g) == set(api.GRADE_KEYS)
    assert g["horizon_days"] == 5 and g["excess_pct"] == Decimal("0.7500")
    for idea in r.body["ideas"][1:]:
        assert idea["grade"] is None
    # SUMMARY_KEYS kept, grade added; envelope intact
    assert set(r.body["ideas"][0]) == set(api.SUMMARY_KEYS) | {"grade"}
    assert set(r.body) == {"ideas", "next_after", "as_of", "provider", "quality", "status"}
    assert r.body["provider"] == "screener"
    # graded: only ideas that have a grade
    r = get(app, "/v1/ideas?status=graded", read)
    assert len(r.body["ideas"]) == 1 and r.body["ideas"][0]["idea_id"] == iid
    assert r.body["ideas"][0]["grade"] is not None
    # ungraded: ideas without a grade, grade null
    r = get(app, "/v1/ideas?status=ungraded", read)
    assert len(r.body["ideas"]) == 4
    assert all(idea["grade"] is None for idea in r.body["ideas"])
    assert {idea["idea_id"] for idea in r.body["ideas"]} == {i["idea_id"] for i in data.ideas_rows[1:]}
    # newest grade wins (by graded_at, then seq)
    data.grade_rows.append({**data.grade_rows[0], "seq": 2, "horizon_days": 10,
                            "excess_pct": Decimal("1.2500"),
                            "graded_at": T0 + timedelta(seconds=1)})
    r = get(app, "/v1/ideas?status=graded", read)
    assert len(r.body["ideas"]) == 1
    assert r.body["ideas"][0]["grade"]["horizon_days"] == 10
    assert r.body["ideas"][0]["grade"]["excess_pct"] == Decimal("1.2500")
    # validation
    r = get(app, "/v1/ideas?status=bogus", read)
    assert r.status == 422 and r.body["code"] == "invalid_field"
    r = get(app, "/v1/ideas?status=all&foo=1", read)
    assert r.status == 422 and r.body["code"] == "unknown_parameter"


def test_idea_and_grades_routes(env):
    app, svc, repo, data, read, req, clock = env
    iid = data.ideas_rows[0]["idea_id"]
    r = get(app, f"/v1/ideas/{iid}", read)
    assert r.body["idea"]["snapshot"]["close"] == "187.5" and r.body["idea"]["run_id"] == 1
    assert get(app, "/v1/ideas/i_bad", read).status == 404
    assert get(app, f"/v1/ideas/i_{'f' * 16}", read).status == 404
    assert get(app, f"/v1/ideas/{iid}/grades", read).body["grades"][0]["horizon_days"] == 5
    assert get(app, f"/v1/ideas/{data.ideas_rows[1]['idea_id']}/grades", read).body["grades"] == []
    assert get(app, f"/v1/ideas/i_{'f' * 16}/grades", read).status == 404
    g = get(app, "/v1/grades?horizon_days=5", read).body
    assert g["grades"][0]["idea_id"] == iid and g["next_after"] is None
    assert get(app, "/v1/grades?horizon_days=x", read).status == 422
    assert get(app, "/v1/profiles", read).body["profiles"][0]["body"] == {"name": "p"}
    assert get(app, "/v1/runs?kind=screen", read).body["runs"][0]["skipped_count"] == 0
    assert get(app, "/v1/runs?kind=bad", read).status == 422


def test_numbers_are_written_as_json_numbers_not_floats(env):
    app, svc, repo, data, read, req, clock = env
    r = get(app, "/v1/grades", read)
    text = api.encode(r.body)
    assert '"return_pct":1.2500' in text and '"mae_pct":-0.5000' in text
    assert '"reference_price":187.500000' in api.encode(get(app, "/v1/ideas", read).body)
    assert json.loads(text)["grades"][0]["excess_pct"] == 0.75


def test_rate_limit_120_per_minute_per_token(env):
    app, svc, repo, data, read, req, clock = env
    assert all(get(app, "/v1/runs", read).status == 200 for _ in range(120))
    r = get(app, "/v1/runs", read)
    assert r.status == 429 and r.body["code"] == "rate_limited"
    assert get(app, "/v1/runs", req).status == 200            # another token is unaffected
    clock.set(T0 + timedelta(seconds=61))
    assert get(app, "/v1/runs", read).status == 200


def test_failure_lockout_unset_by_default_and_keyed_by_address_and_prefix():
    clock = FakeClock(T0)
    app, svc, *_ = make_app(clock)
    assert all(get(app, "/v1/runs", "sc_" + "0" * 16 + "_" + "1" * 64).status == 401 for _ in range(50))   # unset: never locks
    app, svc, *_ = make_app(clock, failures_per_minute=2)
    bad = "sc_" + "0" * 16 + "_" + "1" * 64
    assert [get(app, "/v1/runs", bad, client="a").status for _ in range(3)] == [401, 401, 429]
    assert get(app, "/v1/runs", bad, client="b").status == 401
    other = "sc_" + "2" * 16 + "_" + "1" * 64
    assert get(app, "/v1/runs", other, client="a").status == 401


def test_body_too_large(env):
    app, svc, repo, data, read, req, clock = env
    assert get(app, "/v1/runs", read, body=b"x" * 4097).status == 413


def test_audit_endpoint_templates_only_and_ticker_post_has_no_token_id(env):
    app, svc, repo, data, read, req, clock = env
    iid = data.ideas_rows[0]["idea_id"]
    get(app, f"/v1/ideas/{iid}?x=1", read)
    data.limits = {"per_token_per_day": 5, "max_pending": 5}
    get(app, "/v1/ticker-requests", req, "POST", b'{"symbol":"ABC"}')
    calls = [a for a in repo.audit if a[1] == "call"]
    assert calls[0][2] == "GET /v1/ideas/{idea_id}" and calls[0][0] is not None
    assert calls[1] == (None, "call", "POST /v1/ticker-requests", 200)
    assert not any(iid in str(a) or "ABC" in str(a) for a in repo.audit)
    get(app, "/v1/ticker-requests", read, "POST", b'{"symbol":"ABC"}')           # 403: still no token id on this route
    assert repo.audit[-1] == (None, "call", "POST /v1/ticker-requests", 403) or repo.audit[-1][1] == "denied_scope"
    assert all(a[0] is None for a in repo.audit if a[2] == "POST /v1/ticker-requests")


# ---- ticker requests ------------------------------------------------------------------------------------------------
def post(app, token, doc):
    return get(app, "/v1/ticker-requests", token, "POST", doc if isinstance(doc, bytes) else json.dumps(doc).encode())


def test_ticker_post_refuses_when_limits_unset(env):
    app, svc, repo, data, read, req, clock = env
    r = post(app, req, {"symbol": "ABC"})
    assert r.status == 503 and r.body["code"] == "not_configured" and "decision A6" in r.body["reason"]
    assert data.requests == {}


def test_ticker_post_rules(env):
    app, svc, repo, data, read, req, clock = env
    data.limits = {"per_token_per_day": 3, "max_pending": 2}
    assert post(app, req, {"symbol": " abc "}).body == {**post(app, req, {"symbol": "ABC"}).body}
    r = post(app, req, {"symbol": "abc"})
    assert r.status == 200 and r.body["symbol"] == "ABC" and r.body["status"] == "pending"
    # the daily limit is 3 calls; the 4th is refused (counted in memory by token id)
    r = post(app, req, {"symbol": "XYZ"})
    assert r.status == 429 and r.body["code"] == "rate_limited"
    clock = app.ctx.clock
    clock.set(T0 + timedelta(days=1))
    assert post(app, req, {"symbol": "XYZ"}).status == 200
    r = post(app, req, {"symbol": "QQQ"})              # pending cap 2 reached (ABC, XYZ)
    assert r.status == 429 and r.body["code"] == "refused" and r.body["reason"] == "pending_cap_reached"
    data.limits = {"per_token_per_day": 100, "max_pending": 2}
    data.requests["ABC"] = ("covered", None)
    assert post(app, req, {"symbol": "ABC"}).body["status"] == "covered"
    data.requests["REJ"] = ("rejected", "no_data")
    assert post(app, req, {"symbol": "REJ"}).status == 422


def test_ticker_post_validation(env):
    app, svc, repo, data, read, req, clock = env
    data.limits = {"per_token_per_day": 100, "max_pending": 100}
    for body in (b"", b"[]", b"{}", b'{"symbol":1}', b'{"symbol":"AB","x":1}', b'{"symbol":"1AB"}', b'{"symbol":"A B"}', b"not json"):
        r = post(app, req, body)
        assert r.status == 422 and r.body["code"] == "invalid_field", body
    assert post(app, req, b'{"symbol":"' + b"A" * 300 + b'"}').status == 413
    r = post(app, req, {"symbol": "ES:FUT:front"})
    assert r.status == 422 and r.body["code"] == "refused" and r.body["reason"] == "futures_not_requestable"
    r = post(app, req, {"symbol": "_VIX"})
    assert r.status == 422 and r.body["reason"] == "index_not_requestable"
    assert data.requests == {}


def test_ticker_get(env):
    app, svc, repo, data, read, req, clock = env
    data.requests["ABC"] = ("rejected", "no_data")
    r = get(app, "/v1/ticker-requests?symbols=abc,zzz,ABC", read)
    assert r.body["requests"] == [{"symbol": "ABC", "status": "rejected", "reason": "no_data"},
                                  {"symbol": "ZZZ", "status": "unknown", "reason": None}]
    assert get(app, "/v1/ticker-requests", read).status == 422
    assert get(app, "/v1/ticker-requests?symbols=" + ",".join(f"A{i}" for i in range(21)), read).status == 422
    assert get(app, "/v1/ticker-requests?symbols=A,B&x=1", read).status == 422


# ---- socket ---------------------------------------------------------------------------------------------------------
def test_loopback_socket_smoke(env):
    app, svc, repo, data, read, req, clock = env
    with pytest.raises(Exception):
        api.make_server(app.ctx, "0.0.0.0", 0)
    server = api.make_server(app.ctx, "127.0.0.1", 0)
    assert server.server_address[0] == "127.0.0.1"
    t = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.005}, daemon=True)
    t.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(base + "/v1/health") as r:
            assert r.status == 200 and r.headers["Cache-Control"] == "no-store"
        rq = urllib.request.Request(base + "/v1/grades", headers=H(read))
        with opener.open(rq) as r:
            raw = r.read().decode()
        assert '"return_pct":1.2500' in raw and json.loads(raw)["provider"] == "screener"
        with pytest.raises(urllib.error.HTTPError) as e:
            opener.open(base + "/v1/grades")
        assert e.value.code == 401
        data.limits = {"per_token_per_day": 5, "max_pending": 5}
        rq = urllib.request.Request(base + "/v1/ticker-requests", data=b'{"symbol":"ABC"}', headers=H(req), method="POST")
        with opener.open(rq) as r:
            assert json.loads(r.read())["status"] == "pending"
    finally:
        server.shutdown()
        server.server_close()


# ---- PostgreSQL end to end ------------------------------------------------------------------------------------------
def test_pg_read_store_and_routes(pg):
    import json as _j
    from psycopg.types.json import Jsonb
    from screener.apistore import PgReadStore
    from screener.auth import PgTokenRepo, TokenService
    schema.ensure_schema(pg)
    clock = FakeClock(T0)
    h = "a" * 64
    pg.execute("INSERT INTO profiles (name, version, hash, body, created_at) VALUES ('p', 1, %s, %s, now())", (h, Jsonb({"name": "p"})))
    pg.execute("INSERT INTO profile_activations (hash, actor) VALUES (%s, 'user:cli')", (h,))
    pg.execute("INSERT INTO runs (kind, profile_hash, as_of, started_at, complete, finished_at) VALUES ('screen', %s, '2026-12-04', now(), true, now())", (h,))
    for n in range(3):
        pg.execute("INSERT INTO ideas (idea_id, as_of, ticker, asset_class, horizon_class, strategy, profile_hash, reference_price, snapshot, run_id) "
                   "VALUES (%s, '2026-12-04', %s, 'STOCK', 'SWING', %s, %s, 187.5, %s, 1)",
                   (f"i_{n:016x}", "AAA", f"s{n}", h, Jsonb({"close": "1", "quality": "unofficial"})))
    pg.execute("INSERT INTO grades (idea_id, horizon_days, as_of_end, return_pct, benchmark_ticker, benchmark_return_pct, excess_pct, mfe_pct, mae_pct, run_id) "
               "VALUES (%s, 5, '2026-12-11', 1.25, 'SPY', 0.5, 0.75, 2, -0.5, 1)", (f"i_{0:016x}",))
    pg.execute("INSERT INTO eod_marks VALUES ('2026-12-05', 'waiting', 410, 500, now(), NULL)")
    svc = TokenService(PgTokenRepo(pg), clock)
    _, read = svc.create("r", "read", ttl="30d")
    _, req = svc.create("q", "read,request", ttl="30d")
    app = api.ScreenerApp(api.ApiContext(open_session=lambda: api.Session(svc, PgReadStore(pg)), clock=clock))
    r = get(app, "/v1/health")
    assert r.body["active_profile"]["hash"] == h and str(r.body["last_complete_as_of"]) == "2026-12-04"
    assert r.body["waiting_for"] == {"as_of": __import__("datetime").date(2026, 12, 5), "symbols_with_bar": 410, "universe_size": 500}
    r = get(app, "/v1/ideas?limit=2", read)
    assert len(r.body["ideas"]) == 2 and r.body["next_after"] and r.body["quality"] == "unofficial"
    assert len(get(app, f"/v1/ideas?limit=2&after={r.body['next_after']}", read).body["ideas"]) == 1
    wire = _j.loads(api.encode(get(app, f"/v1/ideas/i_{1:016x}", read).body))
    assert wire["idea"]["reference_price"] == 187.5 and wire["idea"]["snapshot"]["close"] == "1"
    assert '"return_pct":1.2500' in api.encode(get(app, "/v1/grades", read).body)
    assert get(app, f"/v1/ideas/i_{0:016x}/grades", read).body["grades"][0]["excess_pct"] == __import__("decimal").Decimal("0.7500")
    assert get(app, "/v1/runs", read).body["runs"][0]["complete"] is True
    assert get(app, "/v1/profiles", read).body["profiles"][0]["active"] is True
    # ticker requests: refuse while unset, then work from the settings table, storing a date and a count only
    assert post(app, req, {"symbol": "ABC"}).status == 503
    pg.execute("INSERT INTO settings VALUES ('requests.per_token_per_day', '5', now'), ('requests.max_pending', '1', now())".replace("now'", "now()"))
    assert post(app, req, {"symbol": "ABC"}).body["status"] == "pending"
    assert post(app, req, {"symbol": "abc"}).body["status"] == "pending"
    assert post(app, req, {"symbol": "XYZ"}).body["reason"] == "pending_cap_reached"
    assert pg.execute("SELECT symbol, state, count, first_requested_on FROM ticker_requests").fetchall() == \
        [("ABC", "pending", 2, __import__("datetime").date(2026, 12, 5))]
    assert get(app, "/v1/ticker-requests?symbols=ABC,XYZ", read).body["requests"][1]["status"] == "unknown"
    assert pg.execute("SELECT count(*) FROM token_audit WHERE endpoint LIKE 'POST%%' AND token_id IS NOT NULL").fetchone()[0] == 0


def test_ticker_post_leaves_no_token_id_even_when_the_token_is_refused(env):
    """The route is anonymous: no audit row of a POST /v1/ticker-requests may carry a token id, refused or not."""
    app, svc, repo, data, read, req, clock = env
    data.limits = {"per_token_per_day": 5, "max_pending": 5}
    before = len(repo.audit)
    secret_id = req.split("_")[1]
    bad = f"sc_{secret_id}_{'0' * 64}"
    assert post(app, bad, {"symbol": "ABC"}).status == 401                       # right id, wrong secret
    svc.revoke("requester")
    assert post(app, req, {"symbol": "ABC"}).status == 401                       # revoked
    new = [a for a in repo.audit[before:] if a[1] != "revoke"]
    assert new and all(a[0] is None for a in new), new
