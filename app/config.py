from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_port: int = 8003

    database_url: str = "postgresql://postgres:postgres@localhost:5432/x_trade_executor"
    rabbitmq_url: str = "amqp://guest:guest@localhost/"
    account_management_url: str = "http://localhost:8001"

    alpaca_api_key: str = ""
    alpaca_secret_key: str = ""
    alpaca_base_url: str = "https://paper-api.alpaca.markets"

    order_notional_usd: float = 100.0

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()
