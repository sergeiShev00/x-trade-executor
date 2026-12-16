"""decision.made consumer: durable quorum queue + DLQ, prefetch 1 (design D11)."""

import asyncio
import json
import logging

import aio_pika
from aio_pika.abc import AbstractIncomingMessage

from app.services.decision import InvalidDecisionError, parse_decision
from app.services.order_executor import OrderExecutor

logger = logging.getLogger(__name__)

EXCHANGE_NAME = "decision.made"
DLX_NAME = "decision.made.dlx"
QUEUE_NAME = "x-trade-executor.decision.made"
DLQ_NAME = "x-trade-executor.decision.made.dlq"
DELIVERY_LIMIT = 5
PREFETCH_COUNT = 1

QUEUE_ARGUMENTS = {
    "x-queue-type": "quorum",
    "x-delivery-limit": DELIVERY_LIMIT,
    "x-dead-letter-exchange": DLX_NAME,
}
DLQ_ARGUMENTS = {"x-queue-type": "quorum"}

_MAX_RETRIES = 5
_RETRY_BASE_SECONDS = 2.0


class DecisionConsumer:
    def __init__(self, rabbitmq_url: str, executor: OrderExecutor) -> None:
        self._url = rabbitmq_url
        self._executor = executor
        self._connection: aio_pika.abc.AbstractRobustConnection | None = None
        self._channel: aio_pika.abc.AbstractChannel | None = None

    async def connect(self) -> None:
        last_exc: Exception | None = None
        for attempt in range(1, _MAX_RETRIES + 1):
            try:
                self._connection = await aio_pika.connect_robust(self._url)
                self._channel = await self._connection.channel()
                await self._channel.set_qos(prefetch_count=PREFETCH_COUNT)

                exchange = await self._channel.declare_exchange(
                    EXCHANGE_NAME, aio_pika.ExchangeType.FANOUT, durable=True
                )
                dlx = await self._channel.declare_exchange(
                    DLX_NAME, aio_pika.ExchangeType.FANOUT, durable=True
                )
                dlq = await self._channel.declare_queue(
                    DLQ_NAME, durable=True, arguments=DLQ_ARGUMENTS
                )
                await dlq.bind(dlx)
                queue = await self._channel.declare_queue(
                    QUEUE_NAME, durable=True, arguments=QUEUE_ARGUMENTS
                )
                await queue.bind(exchange)
                await queue.consume(self._handle, no_ack=False)
                logger.info(
                    "Connected to RabbitMQ, consuming %s from %s", QUEUE_NAME, EXCHANGE_NAME
                )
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
                if self._connection is not None:
                    await self._close_quietly()
                if attempt < _MAX_RETRIES:
                    await asyncio.sleep(wait)
        raise RuntimeError(f"Failed to connect after {_MAX_RETRIES} attempts") from last_exc

    async def _close_quietly(self) -> None:
        try:
            if self._connection is not None:
                await self._connection.close()
        except Exception:
            logger.debug("error closing RabbitMQ connection", exc_info=True)
        self._connection = None
        self._channel = None

    async def disconnect(self) -> None:
        await self._close_quietly()

    async def _handle(self, message: AbstractIncomingMessage) -> None:
        try:
            body = json.loads(message.body)
            decision = parse_decision(body)
        except (json.JSONDecodeError, UnicodeDecodeError, InvalidDecisionError) as exc:
            logger.error(
                "Invalid decision.made message, dead-lettering: %s; body=%r",
                exc,
                message.body[:500],
            )
            await message.nack(requeue=False)
            return

        try:
            order = await self._executor.process_decision(decision)
        except Exception:
            logger.exception(
                "Unhandled error processing %s decision for %s; requeueing",
                decision.action,
                decision.ticker,
            )
            await message.nack(requeue=True)
            return

        logger.info(
            "decision %s %s handed off: order %s phase=%s status=%s",
            decision.action,
            decision.ticker,
            order.id,
            order.phase,
            order.status,
        )
        await message.ack()
