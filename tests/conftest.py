"""Test configuration.

DB tests run only against a database whose name ends with "_test" (TEST_DATABASE_URL, from the
environment or .env). The application's DATABASE_URL is replaced with that URL *before* the app
is imported, so no test can ever touch the stack database. Without TEST_DATABASE_URL, DB tests are
skipped and DATABASE_URL points at an unreachable placeholder.

External services are never called: Alpaca and x-account-management are faked with
`httpx.MockTransport` (tests/fakes.py) and their URLs are set to unresolvable hosts.
"""

import os
from collections.abc import AsyncGenerator, Iterator
from urllib.parse import urlparse

import pytest
import pytest_asyncio
from pydantic_settings import BaseSettings, SettingsConfigDict


class _TestEnv(BaseSettings):
    test_database_url: str | None = None

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


TEST_DATABASE_URL = _TestEnv().test_database_url or None
_PLACEHOLDER_DB_URL = (
    "postgresql://postgres:postgres@127.0.0.1:1/x_trade_executor_unconfigured_test"
)

if TEST_DATABASE_URL:
    _name = urlparse(TEST_DATABASE_URL).path.lstrip("/")
    if not _name.endswith("_test"):
        raise RuntimeError(
            f"TEST_DATABASE_URL must point at a database ending with '_test', got {_name!r}"
        )
    os.environ["DATABASE_URL"] = TEST_DATABASE_URL
else:
    os.environ["DATABASE_URL"] = _PLACEHOLDER_DB_URL

os.environ["ACCOUNT_MANAGEMENT_URL"] = "http://account-management.invalid"
os.environ["ALPACA_BASE_URL"] = "http://alpaca.invalid"
os.environ["ALPACA_API_KEY"] = "test-key"
os.environ["ALPACA_SECRET_KEY"] = "test-secret"
os.environ["RABBITMQ_URL"] = "amqp://guest:guest@127.0.0.1:1/"
os.environ["ORDER_NOTIONAL_USD"] = "100"

from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.engine import Engine  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker  # noqa: E402

import app.models  # noqa: E402, F401
from app.database import AsyncSessionLocal, engine  # noqa: E402
from app.main import app as fastapi_app  # noqa: E402
from app.models.base import Base  # noqa: E402

_TABLES = ["orders"]


@pytest.fixture(scope="session")
def _schema() -> Iterator[Engine]:
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL is not set")
    sync_engine = create_engine(
        TEST_DATABASE_URL.replace("postgresql://", "postgresql+psycopg2://", 1)
    )
    Base.metadata.drop_all(sync_engine)
    Base.metadata.create_all(sync_engine)
    yield sync_engine
    Base.metadata.drop_all(sync_engine)
    sync_engine.dispose()


@pytest.fixture
def clean_db(_schema: Engine) -> None:
    with _schema.begin() as conn:
        conn.execute(text("TRUNCATE TABLE " + ", ".join(_TABLES) + " CASCADE"))


@pytest_asyncio.fixture(scope="session", autouse=True)
async def _dispose_engine() -> AsyncGenerator[None, None]:
    yield
    await engine.dispose()


@pytest.fixture
def sessions(clean_db: None) -> async_sessionmaker[AsyncSession]:
    return AsyncSessionLocal


@pytest_asyncio.fixture
async def api(clean_db: None) -> AsyncGenerator[AsyncClient, None]:
    async with AsyncClient(transport=ASGITransport(app=fastapi_app), base_url="http://test") as ac:
        yield ac
