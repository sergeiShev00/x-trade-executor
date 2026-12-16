import hashlib
from datetime import UTC, datetime, timedelta, timezone

import pytest

from app.services.decision import (
    InvalidDecisionError,
    compute_decision_key,
    parse_decision,
)


def _body(**overrides: object) -> dict:
    body = {
        "action": "buy",
        "ticker": "aapl",
        "sell_percentage": 0,
        "decided_at": "2026-12-16T13:00:00Z",
        "signal_refs": ["ref-1"],
        "reasoning": "x",
        "trigger": "conviction",
    }
    body.update(overrides)
    return body


class TestDecisionKey:
    def test_offset_and_z_are_equivalent(self) -> None:
        a = parse_decision(_body(decided_at="2026-12-16T14:00:00+01:00"))
        b = parse_decision(_body(decided_at="2026-12-16T13:00:00Z"))
        assert a.decision_key == b.decision_key

    def test_naive_is_utc(self) -> None:
        a = parse_decision(_body(decided_at="2026-12-16T13:00:00"))
        b = parse_decision(_body(decided_at="2026-12-16T13:00:00+00:00"))
        assert a.decision_key == b.decision_key

    def test_hash_format(self) -> None:
        decided = datetime(2026, 12, 16, 13, tzinfo=UTC)
        expected = hashlib.sha256(b"buy|AAPL|2026-12-16T13:00:00+00:00").hexdigest()
        assert compute_decision_key("buy", "aapl", decided) == expected

    def test_decision_id_takes_precedence(self) -> None:
        a = parse_decision(_body(decision_id="d-1"))
        b = parse_decision(_body(decision_id="d-2"))
        assert a.decision_key == "d-1"
        assert b.decision_key == "d-2"

    def test_different_action_different_key(self) -> None:
        a = parse_decision(_body(action="buy"))
        b = parse_decision(_body(action="average_down"))
        assert a.decision_key != b.decision_key


class TestValidation:
    def test_valid_buy(self) -> None:
        d = parse_decision(_body())
        assert d.ticker == "AAPL"
        assert d.sell_percentage is None
        assert d.decided_at.tzinfo is not None
        assert d.decided_at.utcoffset() == timedelta(0)

    def test_valid_sell(self) -> None:
        d = parse_decision(_body(action="sell", sell_percentage=50))
        assert d.sell_percentage == 50
        assert d.is_sell

    @pytest.mark.parametrize(
        "body",
        [
            [],
            {"action": "buy", "ticker": "AAPL"},
            _body(action="hold"),
            _body(ticker="BAD TICKER"),
            _body(ticker=123),
            _body(decided_at="yesterday"),
            _body(decided_at=12345),
            _body(action="sell", sell_percentage=33.5),
            _body(action="sell", sell_percentage=0),
            _body(action="sell", sell_percentage=101),
            _body(action="sell", sell_percentage="50"),
            _body(action="sell", sell_percentage=True),
            _body(signal_refs="ref-1"),
            _body(decision_id=""),
            _body(decision_id="x" * 101),
            _body(decision_id=5),
        ],
    )
    def test_invalid(self, body: object) -> None:
        with pytest.raises(InvalidDecisionError):
            parse_decision(body)

    def test_offset_converted_to_utc(self) -> None:
        d = parse_decision(_body(decided_at="2026-12-16T14:00:00+01:00"))
        assert d.decided_at == datetime(2026, 12, 16, 13, tzinfo=timezone.utc)
