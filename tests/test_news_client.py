"""NewsFeeder client (screener.md 7.2 news count, GAP-21/22): counts stored items per ticker, point-in-time, capped at 400."""
import os
from datetime import date, datetime, timezone

import pytest

from fake_feeder import TOKEN, FakeFeeder
from screener import errors as E
from screener.newsfeeder_client import NEWS_CAP, NewsClient

D = date(2026, 12, 1)
T0 = datetime(2026, 12, 2, 15, 0, tzinfo=timezone.utc)


@pytest.fixture
def tokfile(tmp_path):
    p = tmp_path / "nf.token"
    p.write_text(TOKEN + "\n")
    os.chmod(p, 0o600)
    return p


@pytest.fixture
def fake():
    with FakeFeeder() as f:
        yield f


def client(fake, tokfile, **kw):
    return NewsClient(fake.url, tokfile, sleep=lambda s: None, **kw)


def pages(sizes):
    """A handler serving pages of the given sizes, linked by next_cursor."""
    def h(path, q):
        i = int(q["before"]) if "before" in q else 0
        nxt = str(i + 1) if i + 1 < len(sizes) else None
        return 200, {"items": [{"id": i * 1000 + k, "title": "SECRET TITLE", "body": "SECRET BODY"} for k in range(sizes[i])],
                     "next_cursor": nxt}
    return h


def test_query_is_point_in_time_and_one_page(fake, tokfile):
    fake.handler = pages([3])
    assert client(fake, tokfile).count_news("ABC", D, T0) == 3
    path, q = fake.requests[0]
    assert path == "/v1/news"
    assert q == {"ticker": "ABC", "since": "2026-11-28T00:00:00Z", "until": "2026-12-01T23:59:59Z",
                 "fetched_until": "2026-12-02T15:00:00Z", "limit": "200"}


def test_pages_with_before_up_to_two_pages(fake, tokfile):
    fake.handler = pages([200, 200, 50])
    assert client(fake, tokfile).count_news("ABC", D, T0) == 400          # third page never read
    assert [q.get("before") for _, q in fake.requests] == [None, "1"] and len(fake.requests) == 2


def test_second_page_partial_and_cap(fake, tokfile):
    fake.handler = pages([200, 20])
    assert client(fake, tokfile).count_news("ABC", D, T0) == 220
    fake.handler = lambda p, q: (200, {"items": [{}] * 200, "next_cursor": "c"})      # an endless feed
    assert client(fake, tokfile).count_news("ABC", D, T0) == NEWS_CAP == 400


def test_empty_is_zero(fake, tokfile):
    fake.handler = lambda p, q: (200, {"items": [], "next_cursor": None})
    assert client(fake, tokfile).count_news("ABC", D, T0) == 0


def test_titles_and_bodies_are_never_returned(fake, tokfile):
    fake.handler = pages([2])
    v = client(fake, tokfile).count_news("ABC", D, T0)
    assert type(v) is int


def test_refusals_are_feeder_errors_and_malformed_shapes_fail(fake, tokfile):
    fake.script["/v1/news"] = [("status", 403)]
    with pytest.raises(E.FeederAuthError):
        client(fake, tokfile).count_news("ABC", D, T0)
    fake.script.clear()
    fake.handler = lambda p, q: (200, {"items": "x"})
    with pytest.raises(E.FeederMalformed):
        client(fake, tokfile).count_news("ABC", D, T0)
    fake.handler = lambda p, q: (200, {"items": [1], "next_cursor": 5})
    with pytest.raises(E.FeederMalformed):
        client(fake, tokfile).count_news("ABC", D, T0)


def test_down_server_is_unavailable(tokfile):
    c = NewsClient("http://127.0.0.1:1", tokfile, sleep=lambda s: None, retries=0)
    with pytest.raises(E.FeederUnavailable):
        c.count_news("ABC", D, T0)


def test_bad_symbol_is_refused_before_any_request(fake, tokfile):
    with pytest.raises(ValueError):
        client(fake, tokfile).count_news("a b&x=1", D, T0)
    assert fake.requests == []
