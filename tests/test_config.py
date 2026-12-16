from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.config import Settings


class TestOrderNotional:
    def test_integer_loads_as_decimal(self) -> None:
        s = Settings(order_notional_usd="100")
        assert s.order_notional_usd == Decimal("100")
        assert isinstance(s.order_notional_usd, Decimal)

    def test_two_decimals_allowed(self) -> None:
        assert Settings(order_notional_usd="12.50").order_notional_usd == Decimal("12.50")

    @pytest.mark.parametrize("value", ["0.5", "100.123", "0", "-5", "abc", "NaN"])
    def test_invalid_values_rejected(self, value: str) -> None:
        with pytest.raises(ValidationError):
            Settings(order_notional_usd=value)

    def test_env_var_invalid_prevents_startup(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ORDER_NOTIONAL_USD", "100.123")
        with pytest.raises(ValidationError):
            Settings()


def test_defaults() -> None:
    s = Settings(_env_file=None)
    assert s.decision_max_age_minutes == 60
    assert s.order_poll_seconds == 15
    assert s.settlement_max_attempts == 20
    assert s.recovery_stale_minutes == 15
    assert s.reconciler_batch_size == 50
