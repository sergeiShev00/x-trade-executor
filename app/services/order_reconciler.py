"""Background order reconciler (design D7, D8): polls Alpaca, retries settlements, recovers."""

import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

from app.config import Settings
from app.models.order import (
    PHASE_RECEIVED,
    PHASE_RESERVED,
    PHASE_SETTLING,
    PHASE_SUBMITTED,
    PHASE_SUBMITTING,
    Order,
    utcnow,
)
from app.services import alpaca_client as alpaca
from app.services import order_repo
from app.services.alpaca_client import AlpacaClient
from app.services.order_executor import OrderExecutor
from app.services.order_repo import Sessions

logger = logging.getLogger(__name__)

RECOVERABLE_PHASES = (PHASE_RECEIVED, PHASE_RESERVED, PHASE_SUBMITTING)


class OrderReconciler:
    def __init__(
        self,
        executor: OrderExecutor,
        alpaca_client: AlpacaClient,
        sessions: Sessions,
        settings: Settings,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._executor = executor
        self._alpaca = alpaca_client
        self._sessions = sessions
        self._settings = settings
        self._now = clock

    async def run_once(self) -> None:
        """One reconciler tick: poll submitted, settle due, recover stalled."""
        await self.poll_submitted()
        await self.settle_due()
        await self.recover_stalled()

    async def _each(
        self, orders: list[Order], handler: Callable[[Order], Awaitable[object]]
    ) -> None:
        for order in orders:
            try:
                await handler(order)
            except Exception:
                logger.exception("reconciler: error handling order %s (%s)", order.id, order.phase)

    async def poll_submitted(self) -> None:
        orders = await order_repo.list_in_phase(
            self._sessions, (PHASE_SUBMITTED,), self._settings.reconciler_batch_size
        )
        await self._each(orders, self._poll_one)

    async def _poll_one(self, order: Order) -> None:
        if not order.alpaca_order_id:
            logger.error("reconciler: submitted order %s has no alpaca_order_id", order.id)
            return
        result = await self._alpaca.get_order(order.alpaca_order_id)
        match result:
            case alpaca.Placed() if result.order.is_terminal:
                logger.info(
                    "reconciler: order %s terminal at Alpaca: %s", order.id, result.order.status
                )
                await self._executor.on_terminal(order, result.order)
            case alpaca.Placed():
                if result.order.status == "replaced":
                    logger.warning("reconciler: order %s reported as replaced", order.id)
                if result.order.status != order.broker_status:
                    await order_repo.update(
                        self._sessions,
                        order.id,
                        PHASE_SUBMITTED,
                        broker_status=result.order.status,
                    )
            case alpaca.NotFound():
                logger.error(
                    "reconciler: Alpaca order %s of order %s not found",
                    order.alpaca_order_id,
                    order.id,
                )
            case alpaca.Transient():
                logger.warning(
                    "reconciler: polling order %s failed: %s; retry next tick",
                    order.id,
                    result.reason,
                )

    async def settle_due(self) -> None:
        orders = await order_repo.list_in_phase(
            self._sessions,
            (PHASE_SETTLING,),
            self._settings.reconciler_batch_size,
            settlement_due_at=self._now(),
        )
        await self._each(orders, self._executor.settle)

    async def recover_stalled(self) -> None:
        threshold = self._now() - timedelta(minutes=self._settings.recovery_stale_minutes)
        orders = await order_repo.list_in_phase(
            self._sessions,
            RECOVERABLE_PHASES,
            self._settings.reconciler_batch_size,
            updated_before=threshold,
        )
        await self._each(orders, self._executor.recover)
