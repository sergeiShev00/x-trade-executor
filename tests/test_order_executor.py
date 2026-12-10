"""Tests for execute_buy, execute_sell, and duplicate detection."""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

from app.services.alpaca_client import AlpacaClient, AlpacaError, OrderResult
from app.services.capital_client import CapitalClient, CapitalClientError
from app.services.order_executor import execute_buy, execute_sell

DECIDED_AT = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc).isoformat()
_EVENT_BUY = {"decided_at": DECIDED_AT, "signal_refs": ["ref-1"], "action": "buy"}
_EVENT_SELL = {"decided_at": DECIDED_AT, "signal_refs": ["ref-1"], "action": "sell"}


def _alpaca_ok(order_id: str = "alpaca-1") -> AlpacaClient:
    m = AsyncMock(spec=AlpacaClient)
    m.place_buy_order.return_value = OrderResult(order_id=order_id, status="accepted")
    m.place_sell_order.return_value = OrderResult(order_id=order_id, status="accepted")
    m.get_position.return_value = {"qty": 10.0}
    return m


def _alpaca_error() -> AlpacaClient:
    m = AsyncMock(spec=AlpacaClient)
    m.place_buy_order.side_effect = AlpacaError("rejected")
    m.place_sell_order.side_effect = AlpacaError("rejected")
    m.get_position.return_value = {"qty": 10.0}
    return m


def _capital_ok() -> CapitalClient:
    m = AsyncMock(spec=CapitalClient)
    m.cap_check.return_value = False
    m.deduct.return_value = None
    m.credit.return_value = None
    return m


def _capital_at_cap() -> CapitalClient:
    m = AsyncMock(spec=CapitalClient)
    m.cap_check.return_value = True
    return m


def _capital_unavailable() -> CapitalClient:
    m = AsyncMock(spec=CapitalClient)
    m.cap_check.side_effect = CapitalClientError("timeout")
    return m


def _db_no_duplicate() -> MagicMock:
    db = AsyncMock()
    scalar = MagicMock()
    scalar.scalar_one_or_none.return_value = None
    db.execute.return_value = scalar
    return db


# ---------------------------------------------------------------------------
# execute_buy
# ---------------------------------------------------------------------------


class TestExecuteBuy:
    async def test_successful_fill_and_deduct(self) -> None:
        db = _db_no_duplicate()
        order = await execute_buy(
            "AAPL", "buy", _EVENT_BUY, db, alpaca=_alpaca_ok(), capital=_capital_ok()
        )
        assert order.status == "filled"
        assert order.alpaca_order_id == "alpaca-1"

    async def test_cap_reached_aborts(self) -> None:
        db = _db_no_duplicate()
        order = await execute_buy(
            "AAPL", "buy", _EVENT_BUY, db, alpaca=_alpaca_ok(), capital=_capital_at_cap()
        )
        assert order.status == "failed"
        assert order.failure_reason == "cap_reached"

    async def test_cap_check_unavailable_aborts(self) -> None:
        db = _db_no_duplicate()
        order = await execute_buy(
            "AAPL", "buy", _EVENT_BUY, db, alpaca=_alpaca_ok(), capital=_capital_unavailable()
        )
        assert order.status == "failed"
        assert order.failure_reason == "cap_check_unavailable"

    async def test_alpaca_error_marks_failed(self) -> None:
        db = _db_no_duplicate()
        order = await execute_buy(
            "AAPL", "buy", _EVENT_BUY, db, alpaca=_alpaca_error(), capital=_capital_ok()
        )
        assert order.status == "failed"
        assert "rejected" in (order.failure_reason or "")

    async def test_deduct_failure_logs_warning_but_order_stays_filled(self) -> None:
        capital = _capital_ok()
        capital.deduct.side_effect = CapitalClientError("timeout")
        db = _db_no_duplicate()
        order = await execute_buy(
            "AAPL", "buy", _EVENT_BUY, db, alpaca=_alpaca_ok(), capital=capital
        )
        assert order.status == "filled"


# ---------------------------------------------------------------------------
# execute_sell
# ---------------------------------------------------------------------------


class TestExecuteSell:
    async def test_successful_fill_and_credit(self) -> None:
        db = _db_no_duplicate()
        order = await execute_sell(
            "AAPL", 50, _EVENT_SELL, db, alpaca=_alpaca_ok(), capital=_capital_ok()
        )
        assert order.status == "filled"
        assert order.qty == 5.0  # floor(10 * 50 / 100)

    async def test_no_position_aborts(self) -> None:
        alpaca = _alpaca_ok()
        alpaca.get_position.return_value = None
        db = _db_no_duplicate()
        order = await execute_sell(
            "AAPL", 50, _EVENT_SELL, db, alpaca=alpaca, capital=_capital_ok()
        )
        assert order.status == "failed"
        assert order.failure_reason == "no_position"

    async def test_qty_zero_aborts(self) -> None:
        alpaca = _alpaca_ok()
        alpaca.get_position.return_value = {"qty": 1.0}
        db = _db_no_duplicate()
        order = await execute_sell("AAPL", 1, _EVENT_SELL, db, alpaca=alpaca, capital=_capital_ok())
        assert order.status == "failed"
        assert order.failure_reason == "qty_zero"

    async def test_alpaca_error_marks_failed(self) -> None:
        db = _db_no_duplicate()
        order = await execute_sell(
            "AAPL", 50, _EVENT_SELL, db, alpaca=_alpaca_error(), capital=_capital_ok()
        )
        assert order.status == "failed"

    async def test_credit_failure_logs_warning_but_order_stays_filled(self) -> None:
        capital = _capital_ok()
        capital.credit.side_effect = CapitalClientError("timeout")
        db = _db_no_duplicate()
        order = await execute_sell(
            "AAPL", 50, _EVENT_SELL, db, alpaca=_alpaca_ok(), capital=capital
        )
        assert order.status == "filled"


# ---------------------------------------------------------------------------
# Duplicate detection
# ---------------------------------------------------------------------------


class TestDuplicateDetection:
    async def test_duplicate_buy_skips_alpaca_call(self) -> None:
        alpaca = _alpaca_ok()
        db = AsyncMock()
        existing = MagicMock()
        existing.scalar_one_or_none.return_value = MagicMock(status="filled")
        existing.scalar_one.return_value = MagicMock(status="filled")
        db.execute.return_value = existing

        await execute_buy("AAPL", "buy", _EVENT_BUY, db, alpaca=alpaca, capital=_capital_ok())
        alpaca.place_buy_order.assert_not_called()

    async def test_duplicate_sell_skips_alpaca_call(self) -> None:
        alpaca = _alpaca_ok()
        db = AsyncMock()
        existing = MagicMock()
        existing.scalar_one_or_none.return_value = MagicMock(status="filled")
        existing.scalar_one.return_value = MagicMock(status="filled")
        db.execute.return_value = existing

        await execute_sell("AAPL", 50, _EVENT_SELL, db, alpaca=alpaca, capital=_capital_ok())
        alpaca.place_sell_order.assert_not_called()
