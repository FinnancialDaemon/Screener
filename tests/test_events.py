"""Event contracts (screener.md section 8) against EventHub's payload rules."""
from datetime import datetime, timezone

import pytest

from screener import events
from screener.errors import EventError

T = datetime(2026, 12, 4, 21, 30, tzinfo=timezone.utc)


def test_eod_closed_exact_keys():
    e = events.eod_closed("2026-12-04", 97, 100, T)
    assert e["kind"] == "eod_closed" and e["subject"] == "" and e["ref"] == "2026-12-04"
    assert e["payload"] == {"as_of": "2026-12-04", "symbols_with_bar": 97, "universe_size": 100}
    events.validate(e)


def test_idea_published_exact_keys():
    e = events.idea_published("i_0123456789abcdef", "NVDA", "SWING", "pullback", "STOCK", "swing_a@1", T)
    assert set(e["payload"]) == {"idea_id", "horizon", "strategy", "asset_class", "profile", "url"}
    assert e["payload"]["url"] == "/v1/ideas/i_0123456789abcdef"
    assert e["subject"] == "NVDA" and e["ref"] == "i_0123456789abcdef"
    events.validate(e)


def test_idea_graded_exact_keys():
    e = events.idea_graded("i_0123456789abcdef", "NVDA", 5, -123, T)
    assert e["ref"] == "i_0123456789abcdef:5"
    assert set(e["payload"]) == {"idea_id", "horizon_days", "excess_bp", "url"}
    assert e["payload"]["url"] == "/v1/ideas/i_0123456789abcdef/grades"
    events.validate(e)


def test_price_drop_exact_keys():
    e = events.price_drop("2026-12-04", "NVDA", "101.5000", "110.0000", -773, 500, "2026-12-04T10:15:00-05:00", T)
    assert e["ref"] == "2026-12-04:NVDA:500"
    assert set(e["payload"]) == {"price", "prev_close", "change_bp", "level", "quote_ts", "list"}
    assert e["payload"]["list"] == "priority"
    events.validate(e)


@pytest.mark.parametrize("bad", [1.5, ["x"], {"a": 1}, None])
def test_value_types_refused(bad):
    e = events.eod_closed("2026-12-04", 97, 100, T)
    e["payload"]["universe_size"] = bad
    with pytest.raises(EventError):
        events.validate(e)


def test_unregistered_key_refused():
    e = events.eod_closed("2026-12-04", 97, 100, T)
    e["payload"]["extra"] = "x"
    with pytest.raises(EventError):
        events.validate(e)


def test_missing_key_refused():
    e = events.eod_closed("2026-12-04", 97, 100, T)
    del e["payload"]["as_of"]
    with pytest.raises(EventError):
        events.validate(e)


def test_long_string_refused():
    e = events.idea_published("i_0123456789abcdef", "NVDA", "SWING", "x" * 513, "STOCK", "p@1", T)
    with pytest.raises(EventError):
        events.validate(e)


def test_reserved_key_text_refused():
    e = events.eod_closed("2026-12-04", 97, 100, T)
    e["payload"]["text"] = "hi"
    with pytest.raises(EventError):
        events.validate(e)


def test_bad_subject_and_naive_time_refused():
    e = events.idea_published("i_0123456789abcdef", "NV DA", "SWING", "s", "STOCK", "p@1", T)
    with pytest.raises(EventError):
        events.validate(e)
    e = events.eod_closed("2026-12-04", 97, 100, T)
    e["event_time"] = "2026-12-04T21:30:00"
    with pytest.raises(EventError):
        events.validate(e)


def test_unknown_kind_refused():
    with pytest.raises(EventError):
        events.validate({"kind": "message", "subject": "", "ref": "x",
                         "event_time": "2026-12-04T21:30:00Z", "payload": {}})


def test_bool_allowed_as_a_value_but_not_a_float():
    assert events.value_ok(True) and events.value_ok(3) and events.value_ok("s")
    assert not events.value_ok(1.0)


def test_a_fact_has_exactly_the_five_fields_eventhub_accepts():
    """EventHub refuses a whole batch holding any other field (store._validate_fact); `source` comes from the token."""
    from datetime import datetime, timezone
    t = datetime(2026, 12, 1, 22, 30, tzinfo=timezone.utc)
    facts = [events.eod_closed("2026-12-01", 95, 100, t), events.idea_published("i_" + "a" * 16, "AAA", "SWING", "s", "STOCK", "p@1", t),
             events.idea_graded("i_" + "a" * 16, "AAA", 5, 12, t),
             events.price_drop("2026-12-01", "AAA", "9.5", "10", -500, 500, "2026-12-01T10:00:00", t)]
    for f in facts:
        assert set(f) == {"kind", "subject", "ref", "event_time", "payload"}
        events.validate(f)
        with pytest.raises(EventError):
            events.validate({**f, "source": "screener"})


def test_ticker_status_exact_keys():
    e = events.ticker_status("XYZ", "rejected", "expired", T)
    assert e["kind"] == "ticker_status" and e["subject"] == "XYZ" and e["ref"] == "XYZ:rejected"
    assert e["payload"] == {"symbol": "XYZ", "status": "rejected", "reason": "expired"}
    events.validate(e)
    with pytest.raises(EventError):
        events.ticker_status("XYZ", "pending", "x", T)
