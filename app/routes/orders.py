from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.order import Order
from app.services.decimals import fixed_str

router = APIRouter(prefix="/orders", tags=["orders"])

MAX_PAGE_SIZE = 100


def _ts(value: datetime | None) -> str | None:
    return value.astimezone(UTC).isoformat() if value is not None else None


def serialize_order(o: Order) -> dict[str, Any]:
    """Decimals as strings (or null), timestamps as UTC ISO 8601 (design D12, D15)."""
    return {
        "id": str(o.id),
        "decision_key": o.decision_key,
        "ticker": o.ticker,
        "action": o.action,
        "status": o.status,
        "phase": o.phase,
        "alpaca_order_id": o.alpaca_order_id,
        "notional_usd": fixed_str(o.notional_usd),
        "qty": fixed_str(o.qty),
        "sell_percentage": o.sell_percentage,
        "reservation_id": str(o.reservation_id) if o.reservation_id else None,
        "reserved_qty": fixed_str(o.reserved_qty),
        "broker_status": o.broker_status,
        "filled_qty": fixed_str(o.filled_qty),
        "filled_avg_price": fixed_str(o.filled_avg_price),
        "filled_notional": fixed_str(o.filled_notional),
        "filled_at": _ts(o.filled_at),
        "failure_reason": o.failure_reason,
        "failure_detail": o.failure_detail,
        "settlement_attempts": o.settlement_attempts,
        "signal_refs": o.signal_refs,
        "decided_at": _ts(o.decided_at),
        "created_at": _ts(o.created_at),
        "updated_at": _ts(o.updated_at),
    }


@router.get("")
async def list_orders(
    ticker: str | None = Query(default=None),
    status: str | None = Query(default=None),
    phase: str | None = Query(default=None),
    decision_key: str | None = Query(default=None),
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1)] = 20,
    db: AsyncSession = Depends(get_db),
) -> dict:
    page_size = min(page_size, MAX_PAGE_SIZE)

    base_q = select(Order)
    if ticker:
        base_q = base_q.where(Order.ticker == ticker.upper())
    if status:
        base_q = base_q.where(Order.status == status)
    if phase:
        base_q = base_q.where(Order.phase == phase)
    if decision_key:
        base_q = base_q.where(Order.decision_key == decision_key)

    total_result = await db.execute(select(func.count()).select_from(base_q.subquery()))
    total = total_result.scalar_one()

    rows_result = await db.execute(
        base_q.order_by(Order.created_at.desc(), Order.id)
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    items = rows_result.scalars().all()

    return {
        "items": [serialize_order(o) for o in items],
        "total": total,
        "page": page,
        "page_size": page_size,
    }
