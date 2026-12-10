import asyncio
import logging

from app.services.consumer import DecisionConsumer

logger = logging.getLogger(__name__)


class ConsumerWorker:
    def __init__(self, rabbitmq_url: str) -> None:
        self._consumer = DecisionConsumer(rabbitmq_url)
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        try:
            await self._consumer.connect()
        except Exception:
            logger.warning("RabbitMQ unavailable at startup — consumer disabled")
            return

        self._task = asyncio.create_task(self._run(), name="consumer_worker")

    async def _run(self) -> None:
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            pass

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        await self._consumer.disconnect()
