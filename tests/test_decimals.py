from decimal import Decimal

import pytest

from app.services.decimals import fixed_str, loads, money8, qty9, to_decimal, to_str


def test_money8_half_even() -> None:
    assert money8(Decimal("140.123456789")) == Decimal("140.12345679")
    assert money8(Decimal("0.000000005")) == Decimal("0.00000000")  # half-even: tie to even
    assert money8(Decimal("0.000000015")) == Decimal("0.00000002")


def test_qty9_truncates() -> None:
    assert qty9(Decimal("0.7123456789")) == Decimal("0.712345678")
    assert qty9(Decimal("0.9999999999")) == Decimal("0.999999999")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (Decimal("1E+2"), "100"),
        (Decimal("0.500"), "0.5"),
        (Decimal("0E-8"), "0"),
        (Decimal("0.712345678"), "0.712345678"),
        (Decimal("-0"), "0"),
    ],
)
def test_to_str_plain_notation(value: Decimal, expected: str) -> None:
    assert to_str(value) == expected


def test_fixed_str_keeps_scale() -> None:
    assert fixed_str(Decimal("100.00000000")) == "100.00000000"
    assert fixed_str(None) is None


def test_loads_parses_numbers_as_decimal() -> None:
    data = loads('{"price": 140.37, "qty": "0.5", "n": 3}')
    assert data["price"] == Decimal("140.37")
    assert isinstance(data["price"], Decimal)
    assert to_decimal(data["qty"]) == Decimal("0.5")
    assert to_decimal(data["n"]) == Decimal("3")


def test_to_decimal_refuses_float() -> None:
    with pytest.raises(ValueError):
        to_decimal(140.37)
    assert to_decimal(None) is None
