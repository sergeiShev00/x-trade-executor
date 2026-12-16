"""Public order status derived from the internal phase and the broker outcome (design D1)."""

from decimal import Decimal

from app.models.order import (
    ACTIVE_PHASES,
    PHASE_CLOSED,
    PHASE_RECONCILIATION_REQUIRED,
    PHASE_SETTLED,
    STATUS_CANCELED,
    STATUS_FAILED,
    STATUS_FILLED,
    STATUS_PARTIALLY_FILLED,
    STATUS_PENDING,
)


def derive_status(phase: str, broker_status: str | None, filled_qty: Decimal | None) -> str:
    if phase in ACTIVE_PHASES:
        return STATUS_PENDING
    if phase == PHASE_CLOSED:
        return STATUS_FAILED
    if phase in (PHASE_SETTLED, PHASE_RECONCILIATION_REQUIRED):
        if broker_status == "filled":
            return STATUS_FILLED
        if filled_qty is not None and filled_qty > 0:
            return STATUS_PARTIALLY_FILLED
        if broker_status in ("canceled", "expired"):
            return STATUS_CANCELED
        return STATUS_FAILED  # rejected / not_placed / unknown
    raise ValueError(f"status is not derived for phase {phase!r}")
