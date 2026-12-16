from decimal import Decimal

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_port: int = 8003

    database_url: str = "postgresql://postgres:postgres@localhost:5432/x_trade_executor"
    # Used only by the test suite; must point at a database whose name ends with "_test".
    test_database_url: str | None = None
    rabbitmq_url: str = "amqp://guest:guest@localhost/"
    account_management_url: str = "http://localhost:8001"

    alpaca_api_key: str = ""
    alpaca_secret_key: str = ""
    alpaca_base_url: str = "https://paper-api.alpaca.markets"

    # Size of each buy order in USD (Alpaca notional: >= 1, at most 2 fractional digits).
    order_notional_usd: Decimal = Decimal("100")

    # Decisions older than this (still in phase "received") are not traded.
    decision_max_age_minutes: int = 60
    # Order reconciler tick: Alpaca order polling and settlement retries.
    order_poll_seconds: int = 15
    # Failed settlement attempts before an order is flagged reconciliation_required.
    settlement_max_attempts: int = 20
    # In-flight orders (received / reserved / submitting) older than this are recovered.
    recovery_stale_minutes: int = 15
    # Max orders handled per phase per reconciler tick.
    reconciler_batch_size: int = 50

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    @field_validator("order_notional_usd", mode="before")
    @classmethod
    def _notional_from_string(cls, v: object) -> object:
        # Never let a float literal reach Decimal: parse its string form.
        if isinstance(v, float):
            return str(v)
        return v

    @field_validator("order_notional_usd")
    @classmethod
    def _check_notional(cls, v: Decimal) -> Decimal:
        if not v.is_finite():
            raise ValueError("ORDER_NOTIONAL_USD must be a finite decimal")
        if v < 1:
            raise ValueError("ORDER_NOTIONAL_USD must be >= 1")
        exponent = v.normalize().as_tuple().exponent
        if isinstance(exponent, int) and exponent < -2:
            raise ValueError("ORDER_NOTIONAL_USD must have at most 2 fractional digits")
        return v

    @field_validator(
        "decision_max_age_minutes",
        "order_poll_seconds",
        "settlement_max_attempts",
        "recovery_stale_minutes",
        "reconciler_batch_size",
    )
    @classmethod
    def _check_positive(cls, v: int) -> int:
        if v < 1:
            raise ValueError("must be >= 1")
        return v


settings = Settings()
