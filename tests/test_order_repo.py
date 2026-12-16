"""order_repo against the *_test database."""

from datetime import UTC, datetime
from decimal import Decimal

from app.services import order_repo
from app.services.decision import Decision


def _decision(decision_id: str | None = None) -> Decision:
    return Decision(
        action="buy",
        ticker="AAPL",
        decided_at=datetime(2026, 12, 16, 13, tzinfo=UTC),
        sell_percentage=None,
        signal_refs=["r1"],
        decision_id=decision_id,
    )


async def test_insert_creates_received_pending_row(sessions) -> None:
    order = await order_repo.insert_or_get(sessions, _decision(), Decimal("100"))
    assert order.phase == "received"
    assert order.status == "pending"
    assert order.notional_usd == Decimal("100")
    assert order.settlement_attempts == 0


async def test_second_insert_returns_existing(sessions) -> None:
    first = await order_repo.insert_or_get(sessions, _decision(), Decimal("100"))
    second = await order_repo.insert_or_get(sessions, _decision(), Decimal("100"))
    assert first.id == second.id


async def test_same_timestamp_different_decision_ids(sessions) -> None:
    a = await order_repo.insert_or_get(sessions, _decision("d-1"), Decimal("100"))
    b = await order_repo.insert_or_get(sessions, _decision("d-2"), Decimal("100"))
    assert a.id != b.id


async def test_cas_with_wrong_phase_updates_nothing(sessions) -> None:
    order = await order_repo.insert_or_get(sessions, _decision(), Decimal("100"))
    assert await order_repo.transition(sessions, order.id, "reserved", "submitting") is None
    reloaded = await order_repo.get(sessions, order.id)
    assert reloaded is not None and reloaded.phase == "received"


async def test_cas_applies_and_derives_status(sessions) -> None:
    order = await order_repo.insert_or_get(sessions, _decision(), Decimal("100"))
    closed = await order_repo.transition(
        sessions, order.id, "received", "closed", failure_reason="decision_stale"
    )
    assert closed is not None
    assert closed.phase == "closed"
    assert closed.status == "failed"
    assert closed.updated_at >= order.updated_at
    # The race loser sees no row to update.
    assert await order_repo.transition(sessions, order.id, "received", "reserved") is None


async def test_failure_detail_truncated(sessions) -> None:
    order = await order_repo.insert_or_get(sessions, _decision(), Decimal("100"))
    closed = await order_repo.transition(
        sessions, order.id, "received", "closed", failure_detail="x" * 5000
    )
    assert closed is not None and len(closed.failure_detail or "") == 4000
