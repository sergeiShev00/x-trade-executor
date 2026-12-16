"""capital_api_integration

Orders become a persisted state machine (decision_key, phase, reservation / broker / fill
columns); money and quantity columns switch from Float to Numeric.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-16 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PHASES = (
    "received",
    "reserved",
    "submitting",
    "submitted",
    "settling",
    "settled",
    "closed",
    "reconciliation_required",
    "legacy",
)
_STATUSES = ("pending", "filled", "partially_filled", "canceled", "failed")


def _in_list(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def upgrade() -> None:
    # 1. Float -> Numeric in place.
    op.alter_column(
        "orders",
        "notional_usd",
        type_=sa.Numeric(18, 8),
        existing_type=sa.Float(),
        existing_nullable=True,
        postgresql_using="notional_usd::numeric(18,8)",
    )
    op.alter_column(
        "orders",
        "qty",
        type_=sa.Numeric(20, 9),
        existing_type=sa.Float(),
        existing_nullable=True,
        postgresql_using="qty::numeric(20,9)",
    )

    # 2. New columns, nullable first.
    op.add_column("orders", sa.Column("decision_key", sa.String(length=100), nullable=True))
    op.add_column("orders", sa.Column("phase", sa.String(length=32), nullable=True))
    op.add_column(
        "orders", sa.Column("reservation_id", postgresql.UUID(as_uuid=True), nullable=True)
    )
    op.add_column("orders", sa.Column("reserved_qty", sa.Numeric(20, 9), nullable=True))
    op.add_column("orders", sa.Column("broker_status", sa.String(length=32), nullable=True))
    op.add_column("orders", sa.Column("filled_qty", sa.Numeric(20, 9), nullable=True))
    op.add_column("orders", sa.Column("filled_avg_price", sa.Numeric(18, 8), nullable=True))
    op.add_column("orders", sa.Column("filled_notional", sa.Numeric(18, 8), nullable=True))
    op.add_column("orders", sa.Column("filled_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("orders", sa.Column("failure_detail", sa.Text(), nullable=True))
    op.add_column(
        "orders",
        sa.Column("settlement_attempts", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "orders", sa.Column("next_settlement_at", sa.DateTime(timezone=True), nullable=True)
    )

    # 3. Backfill rows created before this change: never processed again.
    op.execute("UPDATE orders SET decision_key = 'legacy:' || id::text, phase = 'legacy'")
    # Old code could store statuses outside the new set; legacy rows keep only known values.
    op.execute(f"UPDATE orders SET status = 'failed' WHERE NOT ({_in_list('status', _STATUSES)})")

    # 4. Constraints and indexes.
    op.alter_column("orders", "decision_key", nullable=False)
    op.alter_column("orders", "phase", nullable=False)
    op.create_unique_constraint("uq_orders_decision_key", "orders", ["decision_key"])
    op.create_check_constraint("ck_orders_phase", "orders", _in_list("phase", _PHASES))
    op.create_check_constraint("ck_orders_status", "orders", _in_list("status", _STATUSES))
    op.create_index(op.f("ix_orders_phase"), "orders", ["phase"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_orders_phase"), table_name="orders")
    op.drop_constraint("ck_orders_status", "orders", type_="check")
    op.drop_constraint("ck_orders_phase", "orders", type_="check")
    op.drop_constraint("uq_orders_decision_key", "orders", type_="unique")
    for column in (
        "next_settlement_at",
        "settlement_attempts",
        "failure_detail",
        "filled_at",
        "filled_notional",
        "filled_avg_price",
        "filled_qty",
        "broker_status",
        "reserved_qty",
        "reservation_id",
        "phase",
        "decision_key",
    ):
        op.drop_column("orders", column)
    # Lossy for 9-dp quantities (acceptable for dev, design D13).
    op.alter_column(
        "orders",
        "qty",
        type_=sa.Float(),
        existing_type=sa.Numeric(20, 9),
        existing_nullable=True,
        postgresql_using="qty::double precision",
    )
    op.alter_column(
        "orders",
        "notional_usd",
        type_=sa.Float(),
        existing_type=sa.Numeric(18, 8),
        existing_nullable=True,
        postgresql_using="notional_usd::double precision",
    )
