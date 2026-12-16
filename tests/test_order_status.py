from decimal import Decimal

import pytest

from app.services.order_status import derive_status

Z = Decimal("0")
P = Decimal("0.3")


@pytest.mark.parametrize(
    ("phase", "broker_status", "filled_qty", "expected"),
    [
        ("received", None, None, "pending"),
        ("reserved", None, None, "pending"),
        ("submitting", None, None, "pending"),
        ("submitted", "accepted", None, "pending"),
        ("submitted", "partially_filled", None, "pending"),
        ("settling", "filled", Decimal("1"), "pending"),
        ("closed", None, None, "failed"),
        ("settled", "filled", Decimal("1"), "filled"),
        ("settled", "canceled", P, "partially_filled"),
        ("settled", "expired", P, "partially_filled"),
        ("settled", "canceled", Z, "canceled"),
        ("settled", "expired", Z, "canceled"),
        ("settled", "rejected", Z, "failed"),
        ("settled", "not_placed", Z, "failed"),
        ("reconciliation_required", "filled", Decimal("2"), "filled"),
        ("reconciliation_required", "canceled", P, "partially_filled"),
        ("reconciliation_required", "expired", Z, "canceled"),
        ("reconciliation_required", "not_placed", Z, "failed"),
        ("reconciliation_required", "rejected", Z, "failed"),
    ],
)
def test_derive_status(
    phase: str, broker_status: str | None, filled_qty: Decimal | None, expected: str
) -> None:
    assert derive_status(phase, broker_status, filled_qty) == expected


def test_legacy_is_not_derived() -> None:
    with pytest.raises(ValueError):
        derive_status("legacy", None, None)
