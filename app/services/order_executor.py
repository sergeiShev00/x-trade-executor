"""Order state machine: reserve -> submit -> settle (design D1, D4, D5, D8, D10).

`OrderExecutor` is used by the decision consumer (process_decision) and by the order reconciler
(settle, resolve_submission, recovery). Every phase change is a compare-and-set in its own short
transaction; when a transition loses the race, processing of that order stops (another worker
owns it).
"""

import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from decimal import Decimal

from app.config import Settings
from app.models.order import (
    PHASE_CLOSED,
    PHASE_RECEIVED,
    PHASE_RECONCILIATION_REQUIRED,
    PHASE_RESERVED,
    PHASE_SETTLED,
    PHASE_SETTLING,
    PHASE_SUBMITTED,
    PHASE_SUBMITTING,
    Order,
    utcnow,
)
from app.services import alpaca_client as alpaca
from app.services import capital_client as capital
from app.services import order_repo
from app.services.alpaca_client import AlpacaClient, AlpacaOrder
from app.services.capital_client import CapitalClient
from app.services.decimals import qty9, to_str
from app.services.decision import BUY_ACTIONS, Decision
from app.services.order_repo import Sessions
from app.services.settlement import (
    BROKER_NOT_PLACED,
    BROKER_REJECTED,
    body_from_order,
    fill_fields,
    release_fields,
)

logger = logging.getLogger(__name__)

MAX_SETTLEMENT_BACKOFF_SECONDS = 900

# failure_reason values
DECISION_STALE = "decision_stale"
AM_UNAVAILABLE = "account_management_unavailable"
AM_CONTRACT_ERROR = "account_management_contract_error"
RESERVATION_NOT_HELD = "reservation_not_held"
BROKER_REJECTED_REASON = "broker_rejected"
BROKER_UNAVAILABLE = "broker_unavailable"
NO_BROKER_POSITION = "no_broker_position"
RECOVERY_ABANDONED = "recovery_abandoned"


class OrderExecutor:
    def __init__(
        self,
        capital_client: CapitalClient,
        alpaca_client: AlpacaClient,
        sessions: Sessions,
        settings: Settings,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._capital = capital_client
        self._alpaca = alpaca_client
        self._sessions = sessions
        self._settings = settings
        self._now = clock

    # ------------------------------------------------------------------------------------------
    # Consumer entry point
    # ------------------------------------------------------------------------------------------

    async def process_decision(self, decision: Decision) -> Order:
        """Insert-or-load the order for a decision and drive it to a hand-off point."""
        order = await order_repo.insert_or_get(
            self._sessions, decision, self._settings.order_notional_usd
        )
        if order.phase != PHASE_RECEIVED:
            logger.info(
                "decision %s already known: order %s phase=%s",
                order.decision_key,
                order.id,
                order.phase,
            )
        return await self.resume(order)

    async def resume(self, order: Order) -> Order:
        """Continue from the stored phase until a hand-off point (design D4).

        Hand-off points: `submitted`, `settling` (the reconciler owns retries), any terminal phase,
        or `submitting` with an unresolved order lookup.
        """
        current = order
        if current.phase == PHASE_RECEIVED:
            nxt = await self._reserve(current)
            if nxt is None:
                return await self._reload(current)
            current = nxt
        if current.phase == PHASE_RESERVED:
            nxt = await self._place(current)
            if nxt is None:
                return await self._reload(current)
            return nxt
        if current.phase == PHASE_SUBMITTING:
            nxt = await self.resolve_submission(current, not_found_reason=BROKER_UNAVAILABLE)
            return nxt if nxt is not None else await self._reload(current)
        return current

    async def _reload(self, order: Order) -> Order:
        reloaded = await order_repo.get(self._sessions, order.id)
        return reloaded if reloaded is not None else order

    # ------------------------------------------------------------------------------------------
    # Step 1: reservation
    # ------------------------------------------------------------------------------------------

    def _is_stale(self, order: Order) -> bool:
        max_age = timedelta(minutes=self._settings.decision_max_age_minutes)
        return self._now() - order.decided_at > max_age

    async def _request_reservation(self, order: Order) -> capital.ReserveResult:
        if order.action in BUY_ACTIONS:
            notional = order.notional_usd or self._settings.order_notional_usd
            return await self._capital.create_reservation(
                order.id, "buy", order.ticker, notional_usd=notional
            )
        fraction = Decimal(order.sell_percentage or 0) / Decimal(100)
        return await self._capital.create_reservation(
            order.id, "sell", order.ticker, sell_fraction=fraction
        )

    async def _reserve(self, order: Order) -> Order | None:
        if self._is_stale(order):
            logger.warning(
                "decision %s for %s decided at %s is stale; not trading",
                order.decision_key,
                order.ticker,
                order.decided_at,
            )
            return await self._close(order, DECISION_STALE)

        result = await self._request_reservation(order)
        match result:
            case capital.Reserved(status="held"):
                logger.info(
                    "order %s: reservation %s held (%s %s)",
                    order.id,
                    result.reservation_id,
                    order.action,
                    order.ticker,
                )
                return await order_repo.transition(
                    self._sessions,
                    order.id,
                    PHASE_RECEIVED,
                    PHASE_RESERVED,
                    reservation_id=result.reservation_id,
                    reserved_qty=result.reserved_qty if order.action == "sell" else None,
                )
            case capital.Reserved():
                logger.error(
                    "order %s: reservation %s replayed in status %s; not trading",
                    order.id,
                    result.reservation_id,
                    result.status,
                )
                return await self._close(
                    order, RESERVATION_NOT_HELD, f"reservation {result.reservation_id}"
                )
            case capital.Rejected():
                logger.info("order %s: reservation rejected: %s", order.id, result.code)
                return await self._close(order, result.code, result.body)
            case capital.Transient():
                logger.error(
                    "order %s: account-management unavailable after retries: %s",
                    order.id,
                    result.reason,
                )
                return await self._close(order, AM_UNAVAILABLE, result.reason)
            case capital.ContractError():
                logger.error(
                    "order %s: account-management contract error HTTP %s: %s",
                    order.id,
                    result.status_code,
                    result.body,
                )
                return await self._close(order, AM_CONTRACT_ERROR, result.body)
        raise AssertionError(f"unexpected reservation result {result!r}")

    async def _close(self, order: Order, reason: str, detail: str | None = None) -> Order | None:
        return await order_repo.transition(
            self._sessions,
            order.id,
            PHASE_RECEIVED,
            PHASE_CLOSED,
            failure_reason=reason,
            failure_detail=detail,
        )

    # ------------------------------------------------------------------------------------------
    # Step 2: broker order
    # ------------------------------------------------------------------------------------------

    async def _place(self, order: Order) -> Order | None:
        if order.action == "sell":
            qty = await self._sell_quantity(order)
            if isinstance(qty, str):  # failure reason: position missing / unavailable
                return await self.release(order, PHASE_RESERVED, BROKER_NOT_PLACED, qty)
            submitting = await order_repo.transition(
                self._sessions, order.id, PHASE_RESERVED, PHASE_SUBMITTING, qty=qty
            )
            if submitting is None:
                return None
            result = await self._alpaca.submit_order(str(order.id), order.ticker, "sell", qty=qty)
        else:
            submitting = await order_repo.transition(
                self._sessions, order.id, PHASE_RESERVED, PHASE_SUBMITTING
            )
            if submitting is None:
                return None
            notional = order.notional_usd or self._settings.order_notional_usd
            result = await self._alpaca.submit_order(
                str(order.id), order.ticker, "buy", notional=notional
            )

        match result:
            case alpaca.Placed():
                return await self._on_placed(submitting, result.order)
            case alpaca.Rejected():
                detail = f"HTTP {result.status_code}: {result.body}"
                return await self.release(
                    submitting,
                    PHASE_SUBMITTING,
                    BROKER_REJECTED,
                    BROKER_REJECTED_REASON,
                    detail,
                )
            case alpaca.RateLimited():
                return await self.release(
                    submitting,
                    PHASE_SUBMITTING,
                    BROKER_NOT_PLACED,
                    BROKER_UNAVAILABLE,
                    f"HTTP 429 after retries: {result.body}",
                )
            case alpaca.Ambiguous():
                logger.warning(
                    "order %s: submission ambiguous (%s); looking up by client_order_id",
                    order.id,
                    result.reason,
                )
                return await self.resolve_submission(
                    submitting, not_found_reason=BROKER_UNAVAILABLE
                )
        raise AssertionError(f"unexpected submit result {result!r}")

    async def _sell_quantity(self, order: Order) -> Decimal | str:
        """min(reserved_qty, Alpaca qty_available) truncated to 9 dp, or a failure reason."""
        position = await self._alpaca.get_position(order.ticker)
        reserved = order.reserved_qty or Decimal("0")
        match position:
            case alpaca.NotFound():
                logger.warning(
                    "ledger_broker_mismatch: order %s %s reserved_qty=%s, no Alpaca position",
                    order.id,
                    order.ticker,
                    to_str(reserved),
                )
                return NO_BROKER_POSITION
            case alpaca.Transient():
                logger.error(
                    "order %s: Alpaca position lookup unavailable: %s", order.id, position.reason
                )
                return BROKER_UNAVAILABLE
            case alpaca.Position():
                qty = qty9(min(reserved, position.qty_available))
                if qty <= 0:
                    logger.warning(
                        "ledger_broker_mismatch: order %s %s reserved_qty=%s qty_available=%s",
                        order.id,
                        order.ticker,
                        to_str(reserved),
                        to_str(position.qty_available),
                    )
                    return NO_BROKER_POSITION
                if reserved != position.qty_available:
                    logger.warning(
                        "ledger_broker_mismatch: order %s %s reserved_qty=%s qty_available=%s; "
                        "selling %s",
                        order.id,
                        order.ticker,
                        to_str(reserved),
                        to_str(position.qty_available),
                        to_str(qty),
                    )
                return qty
        raise AssertionError(f"unexpected position result {position!r}")

    async def resolve_submission(self, order: Order, not_found_reason: str) -> Order | None:
        """Look an order in phase `submitting` up by client_order_id (ambiguous submission)."""
        result = await self._alpaca.get_order_by_client_id(str(order.id))
        match result:
            case alpaca.Placed():
                logger.info("order %s: found at Alpaca as %s", order.id, result.order.id)
                return await self._on_placed(order, result.order)
            case alpaca.NotFound():
                logger.warning("order %s: not found at Alpaca; releasing reservation", order.id)
                return await self.release(
                    order, PHASE_SUBMITTING, BROKER_NOT_PLACED, not_found_reason
                )
            case alpaca.Transient():
                logger.warning(
                    "order %s: lookup by client_order_id unavailable (%s); left in submitting",
                    order.id,
                    result.reason,
                )
                return order
        raise AssertionError(f"unexpected lookup result {result!r}")

    async def _on_placed(self, order: Order, placed: AlpacaOrder) -> Order | None:
        if placed.status == "replaced":
            logger.warning("order %s: Alpaca reports status replaced", order.id)
        if placed.is_terminal:
            settling = await order_repo.transition(
                self._sessions,
                order.id,
                PHASE_SUBMITTING,
                PHASE_SETTLING,
                next_settlement_at=None,
                **fill_fields(placed, self._now()),
            )
            return await self.settle(settling) if settling is not None else None
        return await order_repo.transition(
            self._sessions,
            order.id,
            PHASE_SUBMITTING,
            PHASE_SUBMITTED,
            alpaca_order_id=placed.id,
            broker_status=placed.status,
        )

    # ------------------------------------------------------------------------------------------
    # Step 3: settlement
    # ------------------------------------------------------------------------------------------

    async def release(
        self,
        order: Order,
        expected_phase: str,
        broker_status: str,
        reason: str,
        detail: str | None = None,
    ) -> Order | None:
        """Settle a held reservation with a zero fill (releases cash / shares in AM)."""
        settling = await order_repo.transition(
            self._sessions,
            order.id,
            expected_phase,
            PHASE_SETTLING,
            failure_reason=reason,
            failure_detail=detail,
            next_settlement_at=None,
            **release_fields(broker_status),
        )
        return await self.settle(settling) if settling is not None else None

    async def on_terminal(self, order: Order, placed: AlpacaOrder) -> Order | None:
        """Reconciler: a submitted order reached a terminal Alpaca status."""
        settling = await order_repo.transition(
            self._sessions,
            order.id,
            PHASE_SUBMITTED,
            PHASE_SETTLING,
            next_settlement_at=None,
            **fill_fields(placed, self._now()),
        )
        return await self.settle(settling) if settling is not None else None

    async def settle(self, order: Order) -> Order | None:
        """One settlement attempt for an order in phase `settling`."""
        if order.reservation_id is None:
            raise ValueError(f"order {order.id} in settling has no reservation_id")
        body = body_from_order(order)
        result = await self._capital.settle(order.reservation_id, body)
        match result:
            case capital.Settled():
                if result.replayed:
                    logger.info("order %s: settlement replayed by AM", order.id)
                settled = await order_repo.transition(
                    self._sessions,
                    order.id,
                    PHASE_SETTLING,
                    PHASE_SETTLED,
                    filled_notional=abs(result.amount),
                    next_settlement_at=None,
                )
                if settled is not None:
                    logger.info(
                        "order %s settled: status=%s broker_status=%s filled_qty=%s amount=%s",
                        order.id,
                        settled.status,
                        settled.broker_status,
                        to_str(settled.filled_qty or Decimal("0")),
                        to_str(result.amount),
                    )
                return settled
            case capital.SettlementConflict():
                return await self._flag_reconciliation(order, result.code, result.body)
            case capital.Transient():
                return await self._schedule_retry(order, result.reason)
        raise AssertionError(f"unexpected settlement result {result!r}")

    async def _schedule_retry(self, order: Order, reason: str) -> Order | None:
        attempts = order.settlement_attempts + 1
        if attempts >= self._settings.settlement_max_attempts:
            return await self._flag_reconciliation(
                order, AM_UNAVAILABLE, f"{attempts} settlement attempts failed; last: {reason}"
            )
        delay = min(
            self._settings.order_poll_seconds * 2 ** (attempts - 1),
            MAX_SETTLEMENT_BACKOFF_SECONDS,
        )
        logger.warning(
            "order %s: settlement attempt %d failed (%s); retry in %ss",
            order.id,
            attempts,
            reason,
            delay,
        )
        return await order_repo.update(
            self._sessions,
            order.id,
            PHASE_SETTLING,
            settlement_attempts=attempts,
            next_settlement_at=self._now() + timedelta(seconds=delay),
        )

    async def _flag_reconciliation(self, order: Order, code: str, detail: str) -> Order | None:
        logger.error(
            "reconciliation_required: order=%s ticker=%s action=%s reason=%s reservation_id=%s "
            "alpaca_order_id=%s broker_status=%s filled_qty=%s filled_avg_price=%s detail=%s",
            order.id,
            order.ticker,
            order.action,
            code,
            order.reservation_id,
            order.alpaca_order_id,
            order.broker_status,
            order.filled_qty,
            order.filled_avg_price,
            detail,
        )
        if code == "already_settled" and order.reservation_id is not None:
            stored = await self._capital.get_reservation(order.reservation_id)
            logger.error(
                "reconciliation_required: AM stored reservation %s: %s",
                order.reservation_id,
                stored,
            )
        return await order_repo.transition(
            self._sessions,
            order.id,
            PHASE_SETTLING,
            PHASE_RECONCILIATION_REQUIRED,
            failure_reason=code,
            failure_detail=detail,
            next_settlement_at=None,
        )

    # ------------------------------------------------------------------------------------------
    # Crash recovery (design D8) — never places a broker order
    # ------------------------------------------------------------------------------------------

    async def recover(self, order: Order) -> Order | None:
        if order.phase == PHASE_RECEIVED:
            return await self._recover_received(order)
        if order.phase == PHASE_RESERVED:
            logger.warning("recovery: order %s stalled in reserved; releasing", order.id)
            return await self.release(order, PHASE_RESERVED, BROKER_NOT_PLACED, RECOVERY_ABANDONED)
        if order.phase == PHASE_SUBMITTING:
            logger.warning("recovery: order %s stalled in submitting; looking up", order.id)
            return await self.resolve_submission(order, not_found_reason=RECOVERY_ABANDONED)
        return order

    async def _recover_received(self, order: Order) -> Order | None:
        logger.warning("recovery: order %s stalled in received; replaying reservation", order.id)
        result = await self._request_reservation(order)
        match result:
            case capital.Reserved(status="held"):
                reserved = await order_repo.transition(
                    self._sessions,
                    order.id,
                    PHASE_RECEIVED,
                    PHASE_RESERVED,
                    reservation_id=result.reservation_id,
                    reserved_qty=result.reserved_qty if order.action == "sell" else None,
                )
                if reserved is None:
                    return None
                return await self.release(
                    reserved, PHASE_RESERVED, BROKER_NOT_PLACED, RECOVERY_ABANDONED
                )
            case capital.Transient():
                logger.warning(
                    "recovery: order %s reservation replay unavailable (%s); retry next tick",
                    order.id,
                    result.reason,
                )
                return order
            case _:
                # Rejected / contract error / not held: nothing is held for this order.
                return await self._close(order, RECOVERY_ABANDONED, repr(result)[:500])
