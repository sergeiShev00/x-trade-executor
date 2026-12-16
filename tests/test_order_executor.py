"""OrderExecutor (consumer path) against the *_test DB with faked AM and Alpaca."""

import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest

from app.services import order_repo
from app.services.decision import Decision
from tests.fakes import (
    Clock,
    FakeAccountManagement,
    FakeAlpaca,
    am_error,
    json_response,
    make_executor,
)


@pytest.fixture
def am() -> FakeAccountManagement:
    return FakeAccountManagement()


@pytest.fixture
def alpaca() -> FakeAlpaca:
    return FakeAlpaca()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def executor(sessions, am, alpaca, clock):
    return make_executor(sessions, am, alpaca, clock)


def _decision(
    clock: Clock,
    action: str = "buy",
    ticker: str = "NVDA",
    pct: int | None = None,
    age: timedelta = timedelta(minutes=1),
    decision_id: str | None = None,
) -> Decision:
    return Decision(
        action=action,
        ticker=ticker,
        decided_at=clock.now - age,
        sell_percentage=pct,
        signal_refs=["ref-1"],
        decision_id=decision_id,
    )


class TestBuy:
    async def test_happy_path_to_submitted(self, executor, am, alpaca, clock) -> None:
        order = await executor.process_decision(_decision(clock))

        assert order.phase == "submitted"
        assert order.status == "pending"
        assert order.broker_status == "accepted"
        assert order.alpaca_order_id == alpaca.only_order()["id"]
        assert order.reservation_id is not None

        [reserve] = am.calls("reserve")
        assert reserve.headers["Idempotency-Key"] == str(order.id)
        assert am.bodies("reserve") == [
            {"side": "buy", "ticker": "NVDA", "notional_usd": "100", "client_ref": str(order.id)}
        ]
        [submitted] = alpaca.submitted_bodies()
        assert submitted == {
            "symbol": "NVDA",
            "side": "buy",
            "type": "market",
            "time_in_force": "day",
            "client_order_id": str(order.id),
            "notional": "100",
        }
        assert am.calls("settle") == []  # accepted is not filled

    async def test_average_down_uses_buy_flow(self, executor, am, clock) -> None:
        order = await executor.process_decision(_decision(clock, action="average_down"))
        assert order.phase == "submitted"
        assert am.bodies("reserve")[0]["side"] == "buy"

    async def test_filled_in_submission_response_settles_inline(
        self, executor, am, alpaca, clock
    ) -> None:
        alpaca.submit_script.append(
            json_response(
                200,
                {
                    "id": "alp-1",
                    "client_order_id": "x",
                    "status": "filled",
                    "filled_qty": "0.712345678",
                    "filled_avg_price": "140.37",
                    "filled_at": "2026-12-16T14:31:05Z",
                    "updated_at": "2026-12-16T14:31:05Z",
                },
            )
        )
        order = await executor.process_decision(_decision(clock))

        assert order.phase == "settled"
        assert order.status == "filled"
        assert order.filled_qty == Decimal("0.712345678")
        assert order.filled_notional == Decimal("99.99196282")
        [settle] = am.bodies("settle")
        assert settle["avg_fill_price"] == "140.37000000"
        assert settle["broker_status"] == "filled"
        assert settle["filled_at"] == "2026-12-16T14:31:05Z"

    @pytest.mark.parametrize(
        "code",
        ["exposure_cap_breached", "insufficient_funds", "idempotency_key_reused"],
    )
    async def test_am_409_closes(self, executor, am, alpaca, clock, code: str) -> None:
        am.reserve_script.append(am_error(409, code))
        order = await executor.process_decision(_decision(clock))
        assert (order.phase, order.status, order.failure_reason) == ("closed", "failed", code)
        assert alpaca.requests == []

    async def test_price_unavailable_not_retried(self, executor, am, alpaca, clock) -> None:
        am.reserve_script.append(am_error(503, "price_unavailable", tickers=["NVDA"]))
        order = await executor.process_decision(_decision(clock))
        assert order.failure_reason == "price_unavailable"
        assert order.phase == "closed"
        assert len(am.calls("reserve")) == 1
        assert alpaca.requests == []

    async def test_am_unreachable(self, executor, am, alpaca, clock) -> None:
        am.reserve_script.extend(
            [httpx.ConnectError, httpx.ReadTimeout, json_response(500, {}), httpx.ConnectError]
        )
        order = await executor.process_decision(_decision(clock))
        assert order.failure_reason == "account_management_unavailable"
        assert order.status == "failed"
        assert len(am.calls("reserve")) == 4
        assert alpaca.requests == []

    async def test_connect_error_then_success(self, executor, am, alpaca, clock) -> None:
        am.reserve_script.append(httpx.ConnectError)
        order = await executor.process_decision(_decision(clock))
        assert order.phase == "submitted"
        keys = {r.headers["Idempotency-Key"] for r in am.calls("reserve")}
        assert keys == {str(order.id)}

    async def test_am_422_contract_error(self, executor, am, clock, caplog) -> None:
        am.reserve_script.append(json_response(422, {"detail": [{"msg": "bad field"}]}))
        with caplog.at_level(logging.ERROR):
            order = await executor.process_decision(_decision(clock))
        assert order.failure_reason == "account_management_contract_error"
        assert "bad field" in (order.failure_detail or "")
        assert any("contract error" in r.message for r in caplog.records)

    async def test_alpaca_4xx_releases_and_fails(self, executor, am, alpaca, clock) -> None:
        alpaca.submit_script.append(
            json_response(403, {"code": 40310000, "message": "account blocked"})
        )
        order = await executor.process_decision(_decision(clock))
        assert order.phase == "settled"
        assert order.status == "failed"
        assert order.failure_reason == "broker_rejected"
        assert "account blocked" in (order.failure_detail or "")
        [settle] = am.bodies("settle")
        assert settle == {
            "filled_qty": "0",
            "avg_fill_price": None,
            "broker": "alpaca",
            "broker_order_id": None,
            "broker_status": "rejected",
            "filled_at": None,
        }

    async def test_alpaca_429_exhausted(self, executor, am, alpaca, clock) -> None:
        alpaca.submit_script.extend(json_response(429, {}) for _ in range(4))
        order = await executor.process_decision(_decision(clock))
        assert order.failure_reason == "broker_unavailable"
        assert order.status == "failed"
        assert am.bodies("settle")[0]["broker_status"] == "not_placed"

    async def test_timeout_but_order_exists(self, executor, am, alpaca, clock) -> None:
        alpaca.lose_submit_reply = httpx.ReadTimeout
        alpaca.submit_status = "new"
        order = await executor.process_decision(_decision(clock))
        assert order.phase == "submitted"
        assert order.alpaca_order_id == alpaca.only_order()["id"]
        assert len(alpaca.calls("submit")) == 1  # never resubmitted blindly
        assert len(alpaca.calls("lookup")) == 1

    async def test_5xx_and_order_missing_releases(self, executor, am, alpaca, clock) -> None:
        alpaca.submit_script.append(json_response(502, {}))
        order = await executor.process_decision(_decision(clock))
        assert order.phase == "settled"
        assert order.failure_reason == "broker_unavailable"
        assert am.bodies("settle")[0]["broker_status"] == "not_placed"
        assert len(alpaca.calls("submit")) == 1

    async def test_lookup_unavailable_stays_submitting(self, executor, am, alpaca, clock) -> None:
        alpaca.submit_script.append(httpx.ConnectError)
        alpaca.lookup_script.extend([httpx.ConnectError] * 4)
        order = await executor.process_decision(_decision(clock))
        assert order.phase == "submitting"
        assert order.status == "pending"
        assert am.calls("settle") == []

    async def test_stale_decision(self, executor, am, alpaca, clock) -> None:
        order = await executor.process_decision(_decision(clock, age=timedelta(hours=2)))
        assert (order.phase, order.status, order.failure_reason) == (
            "closed",
            "failed",
            "decision_stale",
        )
        assert am.requests == [] and alpaca.requests == []


class TestSell:
    async def test_fractional_sell(self, executor, am, alpaca, clock) -> None:
        alpaca.add_position("NVDA", "0.712345678")
        order = await executor.process_decision(_decision(clock, action="sell", pct=50))

        assert order.phase == "submitted"
        assert order.reserved_qty == Decimal("0.356172839")
        assert order.qty == Decimal("0.356172839")
        [reserve] = am.bodies("reserve")
        assert reserve["sell_fraction"] == "0.5"
        assert "notional_usd" not in reserve
        [submitted] = alpaca.submitted_bodies()
        assert submitted["qty"] == "0.356172839"
        assert submitted["side"] == "sell"
        assert "notional" not in submitted

    async def test_broker_holds_less_than_reserved(
        self, executor, am, alpaca, clock, caplog
    ) -> None:
        am.sell_qty = Decimal("1.0")
        alpaca.add_position("NVDA", "1.0", qty_available="0.8")
        with caplog.at_level(logging.WARNING):
            order = await executor.process_decision(_decision(clock, action="sell", pct=100))
        assert alpaca.submitted_bodies()[0]["qty"] == "0.8"
        assert order.qty == Decimal("0.8")
        assert any("ledger_broker_mismatch" in r.message for r in caplog.records)

    async def test_no_broker_position(self, executor, am, alpaca, clock, caplog) -> None:
        with caplog.at_level(logging.WARNING):
            order = await executor.process_decision(_decision(clock, action="sell", pct=50))
        assert order.phase == "settled"
        assert order.status == "failed"
        assert order.failure_reason == "no_broker_position"
        assert alpaca.calls("submit") == []
        assert am.bodies("settle")[0]["broker_status"] == "not_placed"
        assert any("ledger_broker_mismatch" in r.message for r in caplog.records)

    async def test_position_lookup_unavailable(self, executor, am, alpaca, clock) -> None:
        alpaca.position_script.extend([httpx.ConnectError] * 4)
        order = await executor.process_decision(_decision(clock, action="sell", pct=50))
        assert order.failure_reason == "broker_unavailable"
        assert alpaca.calls("submit") == []
        assert len(am.calls("settle")) == 1

    async def test_no_open_position_in_am(self, executor, am, alpaca, clock) -> None:
        am.reserve_script.append(am_error(409, "no_open_position", ticker="NVDA"))
        order = await executor.process_decision(_decision(clock, action="sell", pct=50))
        assert (order.phase, order.failure_reason) == ("closed", "no_open_position")
        assert alpaca.requests == []


class TestIdempotency:
    async def test_redelivery_in_reserved_places_without_second_reservation(
        self, sessions, am, alpaca, clock
    ) -> None:
        decision = _decision(clock)
        # First delivery: crash right after the reservation was stored.
        alpaca.submit_script.append(httpx.ConnectError)
        alpaca.lookup_script.extend([httpx.ConnectError] * 4)
        first = make_executor(sessions, am, alpaca, clock)
        order = await first.process_decision(decision)
        assert order.phase == "submitting"
        # Simulate the crash point: move the row back to `reserved` (as if the process died
        # before the submitting transition was persisted).
        await order_repo.transition(sessions, order.id, "submitting", "reserved")

        order = await make_executor(sessions, am, alpaca, clock).process_decision(decision)
        assert order.phase == "submitted"
        assert len(am.calls("reserve")) == 1

    async def test_duplicate_of_terminal_order_makes_no_calls(
        self, executor, am, alpaca, clock
    ) -> None:
        decision = _decision(clock)
        am.reserve_script.append(am_error(409, "insufficient_funds"))
        first = await executor.process_decision(decision)
        am.requests.clear()
        alpaca.requests.clear()

        again = await executor.process_decision(decision)
        assert again.id == first.id
        assert again.phase == "closed"
        assert am.requests == [] and alpaca.requests == []

    async def test_duplicate_of_submitted_order_makes_no_calls(
        self, executor, am, alpaca, clock
    ) -> None:
        decision = _decision(clock, decision_id="dup-1")
        first = await executor.process_decision(decision)
        am.requests.clear()
        alpaca.requests.clear()
        again = await executor.process_decision(decision)
        assert again.id == first.id and again.phase == "submitted"
        assert am.requests == [] and alpaca.requests == []

    async def test_old_decision_redelivered_after_reservation_is_not_stale_guarded(
        self, sessions, am, alpaca
    ) -> None:
        clock = Clock(datetime.now(UTC))
        decision = _decision(clock)
        alpaca.submit_script.append(httpx.ConnectError)
        alpaca.lookup_script.extend([httpx.ConnectError] * 4)
        order = await make_executor(sessions, am, alpaca, clock).process_decision(decision)
        await order_repo.transition(sessions, order.id, "submitting", "reserved")
        clock.advance(hours=3)
        order = await make_executor(sessions, am, alpaca, clock).process_decision(decision)
        assert order.phase == "submitted"
