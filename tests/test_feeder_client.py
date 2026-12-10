import os
from decimal import Decimal

import pytest

from fake_feeder import TOKEN, FakeFeeder
from screener import errors as E
from screener.feeder_client import FeederClient, check_base_url, read_token


@pytest.fixture
def tokfile(tmp_path):
    p = tmp_path / "df.token"
    p.write_text(TOKEN + "\n")
    os.chmod(p, 0o600)
    return p


@pytest.fixture
def fake():
    with FakeFeeder() as f:
        yield f


def client(fake, tokfile, **kw):
    sleeps = []
    c = FeederClient(fake.url, tokfile, sleep=sleeps.append, backoff_s=0.5, **kw)
    c.sleeps = sleeps
    return c


def bars_handler(path, q):
    syms = q["symbols"].split(",")
    return 200, {"bars": {s: [{"ts": "2026-12-01", "open": 1.1, "high": 2, "low": 1, "close": 1.25, "volume": 1000.0}]
                          for s in syms}}


def test_chunks_250_symbols_into_3_requests(fake, tokfile):
    fake.handler = bars_handler
    syms = [f"S{i}" for i in range(250)]
    out = client(fake, tokfile).bars(syms, start="2026-12-01", end="2026-12-01")
    sizes = [len(q["symbols"].split(",")) for p, q in fake.requests]
    assert sizes == [100, 100, 50] and len(out) == 250
    assert out["S0"][0]["close"] == Decimal("1.25") and isinstance(out["S0"][0]["close"], Decimal)
    assert isinstance(out["S0"][0]["open"], Decimal) and out["S0"][0]["high"] == Decimal(2)


def test_401_fails_at_once_without_retry_and_token_not_in_text(fake, tokfile):
    fake.script["/v1/lists/universe"] = [("status", 401)]
    c = client(fake, tokfile)
    with pytest.raises(E.FeederAuthError) as ei:
        c.list("universe")
    assert len(fake.requests) == 1 and c.sleeps == []
    assert TOKEN not in str(ei.value) and TOKEN not in repr(ei.value) and TOKEN not in repr(c)


def test_503_then_200_retries_with_injected_sleep(fake, tokfile):
    fake.script["/v1/lists/universe"] = [("status", 503), ("json", 200, {"symbols": ["A", "B"]})]
    c = client(fake, tokfile)
    assert c.list("universe") == ["A", "B"]
    assert len(fake.requests) == 2 and c.sleeps == [0.5]


def test_persistent_5xx_and_429_fail_after_bounded_retries(fake, tokfile):
    for code in (500, 429):
        fake.requests.clear()
        fake.script["/v1/health"] = [("status", code)]
        c = client(fake, tokfile, retries=2)
        with pytest.raises(E.FeederUnavailable) as ei:
            c.health()
        assert len(fake.requests) == 3 and c.sleeps == [0.5, 1.0] and ei.value.dependency
        assert TOKEN not in str(ei.value)


def test_truncated_body_is_partial_read(fake, tokfile):
    fake.script["/v1/bars"] = [("truncated",)]
    c = client(fake, tokfile, retries=1)
    with pytest.raises(E.FeederPartialRead):
        c.bars(["A"])
    assert len(fake.requests) == 2


def test_malformed_json_and_wrong_shape(fake, tokfile):
    fake.script["/v1/health"] = [("raw", b"{not json")]
    with pytest.raises(E.FeederMalformed):
        client(fake, tokfile).health()
    fake.script["/v1/lists/universe"] = [("json", 200, {"symbols": "AAPL"})]
    with pytest.raises(E.FeederMalformed):
        client(fake, tokfile).list("universe")
    fake.script["/v1/symbols"] = [("raw", b'{"symbols": [NaN]}')]
    with pytest.raises(E.FeederMalformed):
        client(fake, tokfile).symbols()


def test_404_is_not_a_dependency_error(fake, tokfile):
    fake.script["/v1/quotes/ZZZ"] = [("status", 404)]
    with pytest.raises(E.FeederNotFound) as ei:
        client(fake, tokfile).quote("ZZZ")
    assert not ei.value.dependency


def test_quote_and_adjustments_decimal(fake, tokfile):
    def h(path, q):
        if path.startswith("/v1/quotes"):
            return 200, {"quote": {"symbol": "A", "price": 111.5, "bid": None, "ask": 111.6, "volume": 5, "prev_close": 110}}
        return 200, {"adjustments": [{"symbol": "A", "old_close": 100.5, "new_close": 50.25, "ratio": 0.5}]}
    fake.handler = h
    c = client(fake, tokfile)
    q = c.quote("A")
    assert q["price"] == Decimal("111.5") and q["bid"] is None and q["prev_close"] == Decimal(110)
    assert c.adjustments("A", limit=5)[0]["ratio"] == Decimal("0.5")
    assert fake.requests[-1][1] == {"symbol": "A", "limit": "5"}


def test_earnings_window_split(fake, tokfile):
    seen = []

    def h(path, q):
        seen.append((q["from"], q["to"]))
        return 200, {"items": [{"symbol": "A", "report_date": q["from"]}], "truncated": q["from"] == "2027-01-02" or False}
    fake.handler = h
    out = client(fake, tokfile).earnings_calendar("2026-12-01", "2027-06-30")
    from datetime import date
    assert len(seen) == 3 and seen[0][0] == "2026-12-01"
    for (a, b), nxt in zip(seen, seen[1:] + [None]):
        assert (date.fromisoformat(b) - date.fromisoformat(a)).days <= 93
        if nxt:
            assert (date.fromisoformat(nxt[0]) - date.fromisoformat(b)).days == 1
    assert seen[-1][1] == "2027-06-30" and len(out["items"]) == 3 and out["truncated"] is False
    seen.clear()
    client(fake, tokfile).earnings_calendar("2026-12-01", "2027-03-04")        # exactly 93 days apart
    assert len(seen) == 1


def test_earnings_truncated_flag_propagates(fake, tokfile):
    fake.handler = lambda p, q: (200, {"items": [], "truncated": True})
    assert client(fake, tokfile).earnings_calendar("2026-12-01", "2026-12-10")["truncated"] is True


def test_bars_one_and_symbols_and_health(fake, tokfile):
    def h(path, q):
        if path == "/v1/bars/AAPL":
            return 200, {"symbol": "AAPL", "bars": [{"ts": "2026-12-01", "close": 3.5}]}
        if path == "/v1/symbols":
            return 200, {"symbols": [{"symbol": "AAPL"}]}
        return 200, {"status": "ready"}
    fake.handler = h
    c = client(fake, tokfile)
    assert c.bars_one("AAPL", end="2026-12-01", limit=60)[0]["close"] == Decimal("3.5")
    assert c.symbols() == [{"symbol": "AAPL"}] and c.health()["status"] == "ready"


def test_connection_refused_is_unavailable(tokfile):
    c = FeederClient("http://127.0.0.1:1", tokfile, sleep=lambda s: None, retries=1)
    with pytest.raises(E.FeederUnavailable):
        c.health()


def test_url_validation():
    assert check_base_url("http://127.0.0.1:8701/") == "http://127.0.0.1:8701"
    assert check_base_url("https://example.org/proxy/df") == "https://example.org/proxy/df"
    for bad in ("http://example.org:80", "http://127.0.0.1", "ftp://127.0.0.1:1", "http://u:p@127.0.0.1:1",
                "http://127.0.0.1:1/a?b=c", "https://x.org/a b", "http://127.0.0.1:1/%2e%2e", ""):
        with pytest.raises(E.FeederConfigError):
            check_base_url(bad)


def test_token_file_rules(tmp_path):
    p = tmp_path / "t"
    p.write_text("secretvalue123\n")
    os.chmod(p, 0o644)
    with pytest.raises(E.FeederConfigError) as ei:
        read_token(p)
    assert "secretvalue123" not in str(ei.value) and str(p) not in str(ei.value)
    os.chmod(p, 0o600)
    assert read_token(p) == "secretvalue123"
    p.write_text("two\nlines\n")
    with pytest.raises(E.FeederConfigError):
        read_token(p)
    with pytest.raises(E.FeederConfigError):
        read_token(tmp_path / "missing")


def test_https_prefix_path_used(fake, tokfile):
    c = FeederClient(fake.url + "/df", tokfile, sleep=lambda s: None)
    fake.script["/df/v1/health"] = [("json", 200, {"status": "ready"})]
    assert c.health()["status"] == "ready"
