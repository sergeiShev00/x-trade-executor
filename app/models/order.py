import uuid
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import ARRAY, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

# --- Internal processing phase (design D1) ---------------------------------------------------
PHASE_RECEIVED = "received"
PHASE_RESERVED = "reserved"
PHASE_SUBMITTING = "submitting"
PHASE_SUBMITTED = "submitted"
PHASE_SETTLING = "settling"
PHASE_SETTLED = "settled"
PHASE_CLOSED = "closed"
PHASE_RECONCILIATION_REQUIRED = "reconciliation_required"
PHASE_LEGACY = "legacy"

ACTIVE_PHASES = (
    PHASE_RECEIVED,
    PHASE_RESERVED,
    PHASE_SUBMITTING,
    PHASE_SUBMITTED,
    PHASE_SETTLING,
)
TERMINAL_PHASES = (
    PHASE_SETTLED,
    PHASE_CLOSED,
    PHASE_RECONCILIATION_REQUIRED,
    PHASE_LEGACY,
)
ALL_PHASES = ACTIVE_PHASES + TERMINAL_PHASES

# --- Public status (GET /orders, dashboard) ----------------------------------------------------
STATUS_PENDING = "pending"
STATUS_FILLED = "filled"
STATUS_PARTIALLY_FILLED = "partially_filled"
STATUS_CANCELED = "canceled"
STATUS_FAILED = "failed"

ALL_STATUSES = (
    STATUS_PENDING,
    STATUS_FILLED,
    STATUS_PARTIALLY_FILLED,
    STATUS_CANCELED,
    STATUS_FAILED,
)

MONEY = Numeric(18, 8, asdecimal=True)
QTY = Numeric(20, 9, asdecimal=True)


def _in_list(column: str, values: tuple[str, ...]) -> str:
    quoted = ", ".join(f"'{v}'" for v in values)
    return f"{column} IN ({quoted})"


def utcnow() -> datetime:
    return datetime.now(UTC)


class Order(Base):
    """
    One row per decision.made event (unique decision_key). The row is a persisted state machine:
    `phase` drives processing and crash recovery, `status` is the public outcome derived from the
    phase and the broker result (design D1).
    """

    __tablename__ = "orders"
    __table_args__ = (
        UniqueConstraint("decision_key", name="uq_orders_decision_key"),
        CheckConstraint(_in_list("phase", ALL_PHASES), name="ck_orders_phase"),
        CheckConstraint(_in_list("status", ALL_STATUSES), name="ck_orders_status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    decision_key: Mapped[str] = mapped_column(String(100), nullable=False)
    ticker: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    action: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    phase: Mapped[str] = mapped_column(String(32), nullable=False, index=True)

    alpaca_order_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    notional_usd: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    qty: Mapped[Decimal | None] = mapped_column(QTY, nullable=True)
    sell_percentage: Mapped[int | None] = mapped_column(nullable=True)

    reservation_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    reserved_qty: Mapped[Decimal | None] = mapped_column(QTY, nullable=True)

    broker_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    filled_qty: Mapped[Decimal | None] = mapped_column(QTY, nullable=True)
    filled_avg_price: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    filled_notional: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    filled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    failure_reason: Mapped[str | None] = mapped_column(String(100), nullable=True)
    failure_detail: Mapped[str | None] = mapped_column(Text, nullable=True)

    settlement_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    next_settlement_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    signal_refs: Mapped[list[str] | None] = mapped_column(ARRAY(Text), nullable=True)
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )
