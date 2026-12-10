import asyncio
import json
import logging

import aio_pika
from aio_pika.abc import AbstractIncomingMessage

from app.database import AsyncSessionLocal
from app.services.order_executor import execute_buy, execute_sell

logger = logging.getLogger(__name__)

EXCHANGE_NAME = "decision.made"
REQUIRED_FIELDS = {"action", "ticker", "sell_percentage", "decided_at", "signal_refs"}
_MAX_RETRIES = 5
_RETRY_BASE_SECONDS = 2.0


class DecisionConsumer:
    def __init__(self, rabbitmq_url: str) -> None:
        self._url = rabbitmq_url
        self._connection: aio_pika.abc.AbstractRobustConnection | None = None
        self._channel: aio_pika.abc.AbstractChannel | None = None

    async def connect(self) -> None:
        last_exc: Exception | None = None
        for attempt in range(1, _MAX_RETRIES + 1):
            try:
                self._connection = await aio_pika.connect_robust(self._url)
                self._channel = await self._connection.channel()
                exchange = await self._channel.declare_exchange(
                    EXCHANGE_NAME, aio_pika.ExchangeType.FANOUT, durable=True
                )
                queue = await self._channel.declare_queue(exclusive=True)
                await queue.bind(exchange)
                await queue.consume(self._handle, no_ack=False)
                logger.info("Connected to RabbitMQ, consuming %s", EXCHANGE_NAME)
                return
            except Exception as exc:
                last_exc = exc
                wait = _RETRY_BASE_SECONDS * (2 ** (attempt - 1))
                logger.warning(
                    "RabbitMQ connect attempt %d/%d failed: %s — retrying in %.1fs",
                    attempt,
                    _MAX_RETRIES,
                    exc,
                    wait,
                )
                if attempt < _MAX_RETRIES:
                    await asyncio.sleep(wait)
        raise RuntimeError(f"Failed to connect after {_MAX_RETRIES} attempts") from last_exc

    async def disconnect(self) -> None:
        if self._connection:
            await self._connection.close()
            self._connection = None
            self._channel = None

    async def _handle(self, message: AbstractIncomingMessage) -> None:
        try:
            body = json.loads(message.body)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            logger.error("Invalid JSON in message: %s", exc)
            await message.nack(requeue=False)
            return

        missing = REQUIRED_FIELDS - body.keys()
        if missing:
            logger.error("Missing fields in decision event: %s", missing)
            await message.nack(requeue=False)
            return

        action = body.get("action")
        ticker = body["ticker"]

        try:
            async with AsyncSessionLocal() as db:
                if action in ("buy", "average_down"):
                    await execute_buy(ticker, action, body, db)
                elif action == "sell":
                    await execute_sell(ticker, body["sell_percentage"], body, db)
                else:
                    logger.warning("Unknown action '%s' — dead-lettering", action)
                    await message.nack(requeue=False)
                    return
        except Exception:
            logger.exception("Unhandled error processing message for %s", ticker)
            await message.nack(requeue=True)
            return

        await message.ack()
