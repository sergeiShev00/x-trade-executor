"""Decimal helpers: rounding rules of the capital contract and float-free JSON parsing."""

import json
from decimal import ROUND_DOWN, ROUND_HALF_EVEN, Decimal, InvalidOperation
from typing import Any

MONEY_QUANTUM = Decimal("0.00000001")  # 8 dp: money and price per share
QTY_QUANTUM = Decimal("0.000000001")  # 9 dp: share quantity (Alpaca fractional precision)


def money8(value: Decimal) -> Decimal:
    """Money / price to 8 dp, half-even (contract 1.2)."""
    return value.quantize(MONEY_QUANTUM, rounding=ROUND_HALF_EVEN)


def qty9(value: Decimal) -> Decimal:
    """Quantity truncated to 9 dp (never round a share quantity up)."""
    return value.quantize(QTY_QUANTUM, rounding=ROUND_DOWN)


def to_str(value: Decimal) -> str:
    """Plain decimal notation without exponent and without trailing zeros ("1E+2" -> "100")."""
    normalized = value.normalize()
    text = format(normalized, "f")
    return "0" if text in ("-0", "") else text


def fixed_str(value: Decimal | None) -> str | None:
    """Plain notation keeping the stored scale (Numeric(18,8) 100 -> "100.00000000")."""
    if value is None:
        return None
    return format(value, "f")


def to_decimal(value: Any) -> Decimal | None:
    """Convert a JSON value (string, int or Decimal) to Decimal; None stays None.

    Floats are rejected: every JSON body is parsed with ``loads`` below, so a float can only
    appear through a programming error.
    """
    if value is None:
        return None
    if isinstance(value, bool) or isinstance(value, float):
        raise ValueError(f"refusing to convert {type(value).__name__} to Decimal: {value!r}")
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f"not a decimal: {value!r}") from exc


def loads(text: str | bytes) -> Any:
    """``json.loads`` that parses every JSON number with a fraction as Decimal."""
    return json.loads(text, parse_float=Decimal)
