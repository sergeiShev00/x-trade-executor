from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.order import Order

router = APIRouter(prefix="/orders", tags=["orders"])


@router.get("")
async def list_orders(
    ticker: str | None = Query(default=None),
    status: str | None = Query(default=None),
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1)] = 20,
    db: AsyncSession = Depends(get_db),
) -> dict:
    page_size = min(page_size, 100)

    base_q = select(Order)
    if ticker:
        base_q = base_q.where(Order.ticker == ticker)
    if status:
        base_q = base_q.where(Order.status == status)

    total_result = await db.execute(select(func.count()).select_from(base_q.subquery()))
    total = total_result.scalar_one()

    rows_result = await db.execute(
        base_q.order_by(Order.created_at.desc()).offset((page - 1) * page_size).limit(page_size)
    )
    items = rows_result.scalars().all()

    return {
        "items": [
            {
                "id": str(o.id),
                "ticker": o.ticker,
                "action": o.action,
                "status": o.status,
                "alpaca_order_id": o.alpaca_order_id,
                "notional_usd": o.notional_usd,
                "qty": o.qty,
                "sell_percentage": o.sell_percentage,
                "failure_reason": o.failure_reason,
                "signal_refs": o.signal_refs,
                "decided_at": o.decided_at.isoformat() if o.decided_at else None,
                "created_at": o.created_at.isoformat() if o.created_at else None,
            }
            for o in items
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
    }
