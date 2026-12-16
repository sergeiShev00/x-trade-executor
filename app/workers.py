import asyncio
import logging

from app.config import Settings
from app.database import AsyncSessionLocal
from app.services.alpaca_client import AlpacaClient
from app.services.capital_client import CapitalClient
from app.services.consumer import DecisionConsumer
from app.services.order_executor import OrderExecutor
from app.services.order_reconciler import OrderReconciler
from app.services.order_repo import Sessions

logger = logging.getLogger(__name__)


def build_executor(settings: Settings, sessions: Sessions = AsyncSessionLocal) -> OrderExecutor:
    return OrderExecutor(
        capital_client=CapitalClient(settings.account_management_url),
        alpaca_client=_alpaca(settings),
        sessions=sessions,
        settings=settings,
    )


def _alpaca(settings: Settings) -> AlpacaClient:
    return AlpacaClient(
        base_url=settings.alpaca_base_url,
        api_key=settings.alpaca_api_key,
        secret_key=settings.alpaca_secret_key,
    )


class ConsumerWorker:
    """Connects to RabbitMQ in the background so startup never blocks on the broker."""

    def __init__(self, rabbitmq_url: str, executor: OrderExecutor) -> None:
        self._consumer = DecisionConsumer(rabbitmq_url, executor)
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="consumer_worker")

    async def _run(self) -> None:
        try:
            await self._consumer.connect()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error("RabbitMQ unavailable at startup — consumer disabled")
            return
        await asyncio.Future()  # keep consuming until cancelled

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        await self._consumer.disconnect()


class ReconcilerWorker:
    """Runs the order reconciler once at startup and then every `order_poll_seconds`."""

    def __init__(self, reconciler: OrderReconciler, interval_seconds: float) -> None:
        self._reconciler = reconciler
        self._interval = interval_seconds
        self._task: asyncio.Task | None = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="order_reconciler")

    async def _run(self) -> None:
        while True:
            try:
                await self._reconciler.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("order reconciler tick failed")
            await asyncio.sleep(self._interval)

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None


def build_reconciler_worker(
    settings: Settings, executor: OrderExecutor, sessions: Sessions = AsyncSessionLocal
) -> ReconcilerWorker:
    reconciler = OrderReconciler(
        executor=executor,
        alpaca_client=_alpaca(settings),
        sessions=sessions,
        settings=settings,
    )
    return ReconcilerWorker(reconciler, settings.order_poll_seconds)
