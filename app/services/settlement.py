"""Mapping of a broker outcome to persisted fill columns and the AM settlement body (design D6)."""

import logging
from datetime import datetime
from decimal import Decimal
from typing import Any

from app.models.order import Order
from app.services.alpaca_client import AlpacaOrder
from app.services.capital_client import SettlementBody
from app.services.decimals import money8, qty9

logger = logging.getLogger(__name__)

BROKER_NOT_PLACED = "not_placed"
BROKER_REJECTED = "rejected"


def fill_fields(order: AlpacaOrder, now: datetime) -> dict[str, Any]:
    """Order columns written on the transition to `settling` for a terminal Alpaca order."""
    filled_qty = order.filled_qty
    if qty9(filled_qty) != filled_qty:
        logger.warning(
            "alpaca order %s filled_qty %s has more than 9 dp; truncating", order.id, filled_qty
        )
        filled_qty = qty9(filled_qty)

    if filled_qty > 0:
        price = order.filled_avg_price
        avg_price = money8(price) if price is not None else None
        filled_at = order.filled_at or order.updated_at or now
    else:
        avg_price = None
        filled_at = None

    return {
        "alpaca_order_id": order.id,
        "broker_status": order.status,
        "filled_qty": filled_qty,
        "filled_avg_price": avg_price,
        "filled_at": filled_at,
    }


def release_fields(broker_status: str) -> dict[str, Any]:
    """Order columns for a reservation released without any fill."""
    return {
        "broker_status": broker_status,
        "filled_qty": Decimal("0"),
        "filled_avg_price": None,
        "filled_at": None,
    }


def body_from_order(order: Order) -> SettlementBody:
    """Rebuild the settlement body from persisted columns so every retry is byte-equivalent."""
    if order.broker_status is None or order.filled_qty is None:
        raise ValueError(f"order {order.id} has no persisted broker outcome")
    return SettlementBody(
        filled_qty=order.filled_qty,
        avg_fill_price=order.filled_avg_price,
        broker_order_id=order.alpaca_order_id,
        broker_status=order.broker_status,
        filled_at=order.filled_at,
    )
