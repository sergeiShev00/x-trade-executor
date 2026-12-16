"""Order persistence: idempotent insert and compare-and-set phase transitions (design D2, D3).

Every function runs in its own short transaction; no transaction is held across an HTTP call.
"""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.order import PHASE_RECEIVED, STATUS_PENDING, Order, utcnow
from app.services.decision import Decision
from app.services.order_status import derive_status

Sessions = async_sessionmaker[AsyncSession]

_MAX_DETAIL_CHARS = 4000


async def insert_or_get(
    sessions: Sessions, decision: Decision, notional_usd: Decimal | None
) -> Order:
    """Insert the order for a decision unless one with the same decision_key exists; return it."""
    now = utcnow()
    stmt = (
        insert(Order)
        .values(
            id=uuid.uuid4(),
            decision_key=decision.decision_key,
            ticker=decision.ticker,
            action=decision.action,
            status=STATUS_PENDING,
            phase=PHASE_RECEIVED,
            notional_usd=None if decision.is_sell else notional_usd,
            sell_percentage=decision.sell_percentage,
            signal_refs=decision.signal_refs,
            decided_at=decision.decided_at,
            settlement_attempts=0,
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_nothing(index_elements=["decision_key"])
    )
    async with sessions() as session:
        async with session.begin():
            await session.execute(stmt)
    async with sessions() as session:
        result = await session.execute(
            select(Order).where(Order.decision_key == decision.decision_key)
        )
        return result.scalar_one()


async def get(sessions: Sessions, order_id: uuid.UUID) -> Order | None:
    async with sessions() as session:
        return await session.get(Order, order_id)


async def transition(
    sessions: Sessions,
    order_id: uuid.UUID,
    expected_phase: str,
    new_phase: str,
    **fields: Any,
) -> Order | None:
    """Compare-and-set: apply only if the order is still in `expected_phase`.

    Returns the updated order, or None if another worker already moved it. `status` and
    `updated_at` are maintained here.
    """
    if "failure_detail" in fields and fields["failure_detail"] is not None:
        fields["failure_detail"] = str(fields["failure_detail"])[:_MAX_DETAIL_CHARS]
    async with sessions() as session:
        async with session.begin():
            order = await session.get(Order, order_id, with_for_update=True)
            if order is None or order.phase != expected_phase:
                return None
            for name, value in fields.items():
                if not hasattr(Order, name):
                    raise AttributeError(f"Order has no column {name!r}")
                setattr(order, name, value)
            order.phase = new_phase
            order.status = derive_status(new_phase, order.broker_status, order.filled_qty)
            order.updated_at = utcnow()
        return order


async def update(
    sessions: Sessions, order_id: uuid.UUID, expected_phase: str, **fields: Any
) -> Order | None:
    """Compare-and-set update of fields without a phase change."""
    return await transition(sessions, order_id, expected_phase, expected_phase, **fields)


async def list_in_phase(
    sessions: Sessions,
    phases: tuple[str, ...],
    limit: int,
    *,
    updated_before: datetime | None = None,
    settlement_due_at: datetime | None = None,
) -> list[Order]:
    stmt = select(Order).where(Order.phase.in_(phases))
    if updated_before is not None:
        stmt = stmt.where(Order.updated_at < updated_before)
    if settlement_due_at is not None:
        stmt = stmt.where(
            or_(
                Order.next_settlement_at.is_(None),
                Order.next_settlement_at <= settlement_due_at,
            )
        )
    stmt = stmt.order_by(Order.updated_at.asc()).limit(limit)
    async with sessions() as session:
        result = await session.execute(stmt)
        return list(result.scalars().all())
