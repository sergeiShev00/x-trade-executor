"""OrderReconciler: polling, settlement retries, crash recovery (against the *_test DB)."""

import logging
from datetime import timedelta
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
    make_reconciler,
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
def pair(sessions, am, alpaca, clock):
    return make_reconciler(sessions, am, alpaca, clock)


def _decision(clock: Clock, action: str = "buy", pct: int | None = None, did: str = "") -> Decision:
    return Decision(
        action=action,
        ticker="NVDA",
        decided_at=clock.now - timedelta(minutes=1),
        sell_percentage=pct,
        signal_refs=["r"],
        decision_id=did or None,
    )


async def _submitted(pair, clock, **kw):
    executor, _ = pair
    order = await executor.process_decision(_decision(clock, **kw))
    assert order.phase == "submitted"
    return order


class TestPoll:
    async def test_submitted_to_filled_to_settled(self, pair, am, alpaca, clock) -> None:
        order = await _submitted(pair, clock)
        alpaca.fill(order.alpaca_order_id, "0.712345678", "140.37")
        await pair[1].run_once()

        settled = await order_repo.get(pair[0]._sessions, order.id)
        assert settled.phase == "settled"
        assert settled.status == "filled"
        assert settled.filled_notional == Decimal("99.99196282")
        [body] = am.bodies("settle")
        assert body["filled_qty"] == "0.712345678"
        assert body["avg_fill_price"] == "140.37000000"
        assert body["filled_at"] == "2026-12-16T14:31:05.123456Z"

    async def test_partial_then_canceled(self, pair, am, alpaca, clock) -> None:
        order = await _submitted(pair, clock)
        alpaca.fill(
            order.alpaca_order_id,
            "0.3",
            "150",
            status="canceled",
            filled_at=None,
            updated_at="2026-12-16T20:00:00Z",
        )
        await pair[1].run_once()
        row = await order_repo.get(pair[0]._sessions, order.id)
        assert row.status == "partially_filled"
        [body] = am.bodies("settle")
        assert body["filled_at"] == "2026-12-16T20:00:00Z"
        assert body["avg_fill_price"] == "150.00000000"
        assert body["broker_status"] == "canceled"

    async def test_expired_zero_fill_canceled(self, pair, am, alpaca, clock) -> None:
        order = await _submitted(pair, clock)
        alpaca.fill(order.alpaca_order_id, "0", None, status="expired", filled_at=None)
        await pair[1].run_once()
        row = await order_repo.get(pair[0]._sessions, order.id)
        assert row.status == "canceled"
        assert row.filled_notional == Decimal("0")
        assert am.bodies("settle")[0]["avg_fill_price"] is None

    async def test_non_terminal_stays(self, pair, am, alpaca, clock) -> None:
        order = await _submitted(pair, clock)
        alpaca.fill(order.alpaca_order_id, "0.1", "140", status="partially_filled")
        await pair[1].run_once()
        row = await order_repo.get(pair[0]._sessions, order.id)
        assert row.phase == "submitted"
        assert row.broker_status == "partially_filled"
        assert am.calls("settle") == []

    async def test_alpaca_error_stays(self, pair, am, alpaca, clock) -> None:
        order = await _submitted(pair, clock)
        alpaca.get_script.append(httpx.ConnectError)
        await pair[1].run_once()
        row = await order_repo.get(pair[0]._sessions, order.id)
        assert row.phase == "submitted"


class TestSettlementRetry:
    async def _settling(self, pair, am, alpaca, clock):
        order = await _submitted(pair, clock)
        alpaca.fill(order.alpaca_order_id, "1", "155.5")
        am.settle_script.append(httpx.ReadTimeout)
        await pair[1].run_once()
        return await order_repo.get(pair[0]._sessions, order.id)

    async def test_transient_increments_attempts(self, pair, am, alpaca, clock) -> None:
        row = await self._settling(pair, am, alpaca, clock)
        assert row.phase == "settling"
        assert row.settlement_attempts == 1
        assert row.next_settlement_at == clock.now + timedelta(seconds=15)

        # Not yet due: no new attempt.
        await pair[1].run_once()
        assert len(am.calls("settle")) == 1

        # Due: retried with the identical body and succeeds.
        clock.advance(seconds=16)
        await pair[1].run_once()
        row = await order_repo.get(pair[0]._sessions, row.id)
        assert row.phase == "settled"
        first, second = am.calls("settle")
        assert first.content == second.content

    async def test_backoff_capped(self, pair, am, alpaca, clock) -> None:
        row = await self._settling(pair, am, alpaca, clock)
        await order_repo.update(pair[0]._sessions, row.id, "settling", settlement_attempts=10)
        row = await order_repo.get(pair[0]._sessions, row.id)
        am.settle_script.append(json_response(502, {}))
        await pair[0].settle(row)
        row = await order_repo.get(pair[0]._sessions, row.id)
        assert row.settlement_attempts == 11
        assert row.next_settlement_at == clock.now + timedelta(seconds=900)

    async def test_max_attempts_flags_reconciliation(self, pair, am, alpaca, clock, caplog) -> None:
        row = await self._settling(pair, am, alpaca, clock)
        await order_repo.update(pair[0]._sessions, row.id, "settling", settlement_attempts=19)
        row = await order_repo.get(pair[0]._sessions, row.id)
        am.settle_script.append(httpx.ConnectError)
        with caplog.at_level(logging.ERROR):
            await pair[0].settle(row)
        row = await order_repo.get(pair[0]._sessions, row.id)
        assert row.phase == "reconciliation_required"
        assert row.failure_reason == "account_management_unavailable"
        assert row.status == "filled"
        assert any("reconciliation_required" in r.message for r in caplog.records)

    async def test_settles_after_am_recovers(self, pair, am, alpaca, clock) -> None:
        row = await self._settling(pair, am, alpaca, clock)
        await order_repo.update(
            pair[0]._sessions, row.id, "settling", settlement_attempts=3, next_settlement_at=None
        )
        await pair[1].run_once()
        row = await order_repo.get(pair[0]._sessions, row.id)
        assert row.phase == "settled"


class TestSettlementConflicts:
    async def test_fill_exceeds_position(self, pair, am, alpaca, clock, caplog) -> None:
        alpaca.add_position("NVDA", "2")
        am.sell_qty = Decimal("2")
        order = await _submitted(pair, clock, action="sell", pct=100)
        alpaca.fill(order.alpaca_order_id, "2", "155.5")
        am.settle_script.append(am_error(409, "fill_exceeds_position", open_qty="1.5"))
        with caplog.at_level(logging.ERROR):
            await pair[1].run_once()
        row = await order_repo.get(pair[0]._sessions, order.id)
        assert row.phase == "reconciliation_required"
        assert row.status == "filled"
        assert row.failure_reason == "fill_exceeds_position"
        assert "open_qty" in (row.failure_detail or "")
        assert any("reconciliation_required" in r.message for r in caplog.records)

        await pair[1].run_once()  # no further attempt
        assert len(am.calls("settle")) == 1

    async def test_already_settled_fetches_reservation(self, pair, am, alpaca, clock) -> None:
        order = await _submitted(pair, clock)
        alpaca.fill(order.alpaca_order_id, "1", "100")
        am.settle_script.append(am_error(409, "already_settled"))
        await pair[1].run_once()
        row = await order_repo.get(pair[0]._sessions, order.id)
        assert row.failure_reason == "already_settled"
        assert len(am.calls("get")) == 1

    async def test_reservation_not_found(self, pair, am, alpaca, clock) -> None:
        order = await _submitted(pair, clock)
        alpaca.fill(order.alpaca_order_id, "1", "100")
        am.settle_script.append(am_error(404, "reservation_not_found"))
        await pair[1].run_once()
        row = await order_repo.get(pair[0]._sessions, order.id)
        assert (row.phase, row.failure_reason) == (
            "reconciliation_required",
            "reservation_not_found",
        )


class TestIsolation:
    async def test_one_bad_order_does_not_block_another(self, pair, am, alpaca, clock) -> None:
        executor, reconciler = pair
        a = await _submitted(pair, clock, did="a")
        b = await _submitted(pair, clock, did="b")
        alpaca.fill(a.alpaca_order_id, "1", "100")
        alpaca.fill(b.alpaca_order_id, "1", "100")
        real_on_terminal = executor.on_terminal

        async def failing_for_a(order, placed):
            if order.id == a.id:
                raise RuntimeError("unexpected bug for order A")
            return await real_on_terminal(order, placed)

        executor.on_terminal = failing_for_a
        await reconciler.run_once()
        row_a = await order_repo.get(executor._sessions, a.id)
        row_b = await order_repo.get(executor._sessions, b.id)
        assert row_a.phase == "submitted"
        assert row_b.phase == "settled"


class TestRecovery:
    async def test_reserved_is_released(self, sessions, am, alpaca, clock) -> None:
        executor, reconciler = make_reconciler(sessions, am, alpaca, clock)
        alpaca.submit_script.append(httpx.ConnectError)
        alpaca.lookup_script.extend([httpx.ConnectError] * 4)
        order = await executor.process_decision(_decision(clock))
        await order_repo.transition(sessions, order.id, "submitting", "reserved")
        submits_before = len(alpaca.calls("submit"))

        clock.advance(minutes=20)
        await reconciler.run_once()

        row = await order_repo.get(sessions, order.id)
        assert row.phase == "settled"
        assert row.status == "failed"
        assert row.failure_reason == "recovery_abandoned"
        assert am.bodies("settle")[0]["broker_status"] == "not_placed"
        assert len(alpaca.calls("submit")) == submits_before  # never places an order

    async def test_submitting_found_moves_to_submitted(self, sessions, am, alpaca, clock) -> None:
        executor, reconciler = make_reconciler(sessions, am, alpaca, clock)
        alpaca.lose_submit_reply = httpx.ReadTimeout
        alpaca.lookup_script.extend([httpx.ConnectError] * 4)
        order = await executor.process_decision(_decision(clock))
        assert order.phase == "submitting"
        alpaca.lose_submit_reply = None

        clock.advance(minutes=20)
        await reconciler.run_once()
        row = await order_repo.get(sessions, order.id)
        assert row.phase == "submitted"
        assert row.alpaca_order_id == alpaca.only_order()["id"]

        alpaca.fill(row.alpaca_order_id, "1", "100")
        await reconciler.run_once()
        row = await order_repo.get(sessions, order.id)
        assert row.phase == "settled" and row.status == "filled"
        assert len(alpaca.calls("submit")) == 1

    async def test_submitting_not_found_released(self, sessions, am, alpaca, clock) -> None:
        executor, reconciler = make_reconciler(sessions, am, alpaca, clock)
        alpaca.submit_script.append(httpx.ConnectError)
        alpaca.lookup_script.extend([httpx.ConnectError] * 4)
        order = await executor.process_decision(_decision(clock))
        clock.advance(minutes=20)
        await reconciler.run_once()
        row = await order_repo.get(sessions, order.id)
        assert (row.phase, row.failure_reason) == ("settled", "recovery_abandoned")
        assert len(alpaca.calls("submit")) == 1

    async def test_received_with_held_replay_released(self, sessions, am, alpaca, clock) -> None:
        _, reconciler = make_reconciler(sessions, am, alpaca, clock)
        # Crash before the reservation response was stored: AM holds a reservation created
        # with the order id as key, the row is still `received`.
        row = await order_repo.insert_or_get(sessions, _decision(clock), Decimal("100"))
        await am.client().create_reservation(row.id, "buy", "NVDA", notional_usd=Decimal("100"))
        reserve_calls = len(am.calls("reserve"))

        clock.advance(minutes=20)
        await reconciler.run_once()

        row = await order_repo.get(sessions, row.id)
        assert row.phase == "settled"
        assert row.failure_reason == "recovery_abandoned"
        assert len(am.calls("reserve")) == reserve_calls + 1  # replayed, 200
        assert am.reservations[str(row.reservation_id)]["status"] == "released"
        assert alpaca.calls("submit") == []

    async def test_received_rejected_replay_closed(self, sessions, am, alpaca, clock) -> None:
        _, reconciler = make_reconciler(sessions, am, alpaca, clock)
        row = await order_repo.insert_or_get(sessions, _decision(clock), Decimal("100"))
        am.reserve_script.append(am_error(409, "insufficient_funds"))
        clock.advance(minutes=20)
        await reconciler.run_once()
        row = await order_repo.get(sessions, row.id)
        assert (row.phase, row.failure_reason) == ("closed", "recovery_abandoned")
        assert am.calls("settle") == []

    async def test_fresh_rows_untouched(self, sessions, am, alpaca, clock) -> None:
        executor, reconciler = make_reconciler(sessions, am, alpaca, clock)
        alpaca.submit_script.append(httpx.ConnectError)
        alpaca.lookup_script.extend([httpx.ConnectError] * 4)
        order = await executor.process_decision(_decision(clock))
        await order_repo.transition(sessions, order.id, "submitting", "reserved")
        am.requests.clear()
        alpaca.requests.clear()

        clock.advance(minutes=1)
        await reconciler.run_once()
        row = await order_repo.get(sessions, order.id)
        assert row.phase == "reserved"
        assert am.requests == [] and alpaca.requests == []


class TestRace:
    async def test_consumer_and_recovery_race(self, sessions, am, alpaca, clock) -> None:
        executor, _ = make_reconciler(sessions, am, alpaca, clock)
        alpaca.submit_script.append(httpx.ConnectError)
        alpaca.lookup_script.extend([httpx.ConnectError] * 4)
        order = await executor.process_decision(_decision(clock))
        stale_copy = await order_repo.get(sessions, order.id)

        # Consumer wins: submitting -> submitted.
        alpaca.lookup_script.clear()
        alpaca.submit_script.clear()
        moved = await order_repo.transition(
            sessions, order.id, "submitting", "submitted", alpaca_order_id="alp-x"
        )
        assert moved is not None
        # Recovery acting on its stale copy loses the CAS and stops.
        alpaca.orders["alp-x"] = {
            "id": "alp-x",
            "client_order_id": str(order.id),
            "status": "new",
            "filled_qty": "0",
            "filled_avg_price": None,
            "filled_at": None,
            "updated_at": None,
        }
        assert await executor.recover(stale_copy) is None
        row = await order_repo.get(sessions, order.id)
        assert row.phase == "submitted" and row.alpaca_order_id == "alp-x"
