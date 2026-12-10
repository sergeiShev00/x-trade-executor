import logging
import math
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.order import Order
from app.services.alpaca_client import AlpacaClient, AlpacaError
from app.services.capital_client import CapitalClient, CapitalClientError

logger = logging.getLogger(__name__)


def _alpaca() -> AlpacaClient:
    return AlpacaClient(
        base_url=settings.alpaca_base_url,
        api_key=settings.alpaca_api_key,
        secret_key=settings.alpaca_secret_key,
    )


def _capital() -> CapitalClient:
    return CapitalClient(base_url=settings.account_management_url)


async def _is_duplicate(db: AsyncSession, ticker: str, action: str, decided_at: datetime) -> bool:
    result = await db.execute(
        select(Order)
        .where(Order.ticker == ticker)
        .where(Order.action == action)
        .where(Order.decided_at == decided_at)
        .where(Order.status == "filled")
        .limit(1)
    )
    return result.scalar_one_or_none() is not None


async def execute_buy(
    ticker: str,
    action: str,
    event: dict[str, Any],
    db: AsyncSession,
    alpaca: AlpacaClient | None = None,
    capital: CapitalClient | None = None,
) -> Order:
    decided_at = datetime.fromisoformat(event["decided_at"])

    if await _is_duplicate(db, ticker, action, decided_at):
        logger.info("Duplicate %s event for %s at %s — skipping", action, ticker, decided_at)
        result = await db.execute(
            select(Order)
            .where(Order.ticker == ticker)
            .where(Order.action == action)
            .where(Order.decided_at == decided_at)
            .limit(1)
        )
        return result.scalar_one()

    alpaca_client = alpaca or _alpaca()
    capital_client = capital or _capital()

    try:
        at_cap = await capital_client.cap_check(ticker)
    except CapitalClientError as exc:
        logger.error("Cap check unavailable for %s: %s", ticker, exc)
        order = Order(
            id=uuid.uuid4(),
            ticker=ticker,
            action=action,
            status="failed",
            failure_reason="cap_check_unavailable",
            notional_usd=settings.order_notional_usd,
            signal_refs=event.get("signal_refs"),
            decided_at=decided_at,
            created_at=datetime.now(tz=timezone.utc),
            updated_at=datetime.now(tz=timezone.utc),
        )
        db.add(order)
        await db.commit()
        return order

    if at_cap:
        order = Order(
            id=uuid.uuid4(),
            ticker=ticker,
            action=action,
            status="failed",
            failure_reason="cap_reached",
            notional_usd=settings.order_notional_usd,
            signal_refs=event.get("signal_refs"),
            decided_at=decided_at,
            created_at=datetime.now(tz=timezone.utc),
            updated_at=datetime.now(tz=timezone.utc),
        )
        db.add(order)
        await db.commit()
        return order

    order = Order(
        id=uuid.uuid4(),
        ticker=ticker,
        action=action,
        status="pending",
        notional_usd=settings.order_notional_usd,
        signal_refs=event.get("signal_refs"),
        decided_at=decided_at,
        created_at=datetime.now(tz=timezone.utc),
        updated_at=datetime.now(tz=timezone.utc),
    )
    db.add(order)
    await db.flush()

    try:
        result = await alpaca_client.place_buy_order(ticker, settings.order_notional_usd)
        order.status = "filled"
        order.alpaca_order_id = result.order_id
        order.updated_at = datetime.now(tz=timezone.utc)
        await db.commit()
    except AlpacaError as exc:
        order.status = "failed"
        order.failure_reason = str(exc)[:100]
        order.updated_at = datetime.now(tz=timezone.utc)
        await db.commit()
        return order

    try:
        await capital_client.deduct(ticker, settings.order_notional_usd)
    except CapitalClientError as exc:
        logger.warning(
            "Reconciliation warning: deduct failed for %s order %s: %s",
            ticker,
            order.alpaca_order_id,
            exc,
        )

    return order


async def execute_sell(
    ticker: str,
    sell_percentage: int,
    event: dict[str, Any],
    db: AsyncSession,
    alpaca: AlpacaClient | None = None,
    capital: CapitalClient | None = None,
) -> Order:
    decided_at = datetime.fromisoformat(event["decided_at"])

    if await _is_duplicate(db, ticker, "sell", decided_at):
        logger.info("Duplicate sell event for %s at %s — skipping", ticker, decided_at)
        result = await db.execute(
            select(Order)
            .where(Order.ticker == ticker)
            .where(Order.action == "sell")
            .where(Order.decided_at == decided_at)
            .limit(1)
        )
        return result.scalar_one()

    alpaca_client = alpaca or _alpaca()
    capital_client = capital or _capital()

    position = await alpaca_client.get_position(ticker)
    if position is None:
        order = Order(
            id=uuid.uuid4(),
            ticker=ticker,
            action="sell",
            status="failed",
            failure_reason="no_position",
            sell_percentage=sell_percentage,
            signal_refs=event.get("signal_refs"),
            decided_at=decided_at,
            created_at=datetime.now(tz=timezone.utc),
            updated_at=datetime.now(tz=timezone.utc),
        )
        db.add(order)
        await db.commit()
        return order

    qty = math.floor(position["qty"] * sell_percentage / 100)
    if qty == 0:
        order = Order(
            id=uuid.uuid4(),
            ticker=ticker,
            action="sell",
            status="failed",
            failure_reason="qty_zero",
            sell_percentage=sell_percentage,
            qty=0.0,
            signal_refs=event.get("signal_refs"),
            decided_at=decided_at,
            created_at=datetime.now(tz=timezone.utc),
            updated_at=datetime.now(tz=timezone.utc),
        )
        db.add(order)
        await db.commit()
        return order

    order = Order(
        id=uuid.uuid4(),
        ticker=ticker,
        action="sell",
        status="pending",
        sell_percentage=sell_percentage,
        qty=float(qty),
        signal_refs=event.get("signal_refs"),
        decided_at=decided_at,
        created_at=datetime.now(tz=timezone.utc),
        updated_at=datetime.now(tz=timezone.utc),
    )
    db.add(order)
    await db.flush()

    try:
        result = await alpaca_client.place_sell_order(ticker, float(qty))
        order.status = "filled"
        order.alpaca_order_id = result.order_id
        order.updated_at = datetime.now(tz=timezone.utc)
        await db.commit()
    except AlpacaError as exc:
        order.status = "failed"
        order.failure_reason = str(exc)[:100]
        order.updated_at = datetime.now(tz=timezone.utc)
        await db.commit()
        return order

    fill_amount = float(qty) * (settings.order_notional_usd / 100)
    try:
        await capital_client.credit(ticker, fill_amount)
    except CapitalClientError as exc:
        logger.warning(
            "Reconciliation warning: credit failed for %s order %s: %s",
            ticker,
            order.alpaca_order_id,
            exc,
        )

    return order
