"""Tests for GET /orders endpoint."""

import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from app.database import get_db
from app.main import app


def _make_order(ticker: str = "AAPL", status: str = "filled") -> MagicMock:
    o = MagicMock()
    o.id = uuid.uuid4()
    o.ticker = ticker
    o.action = "buy"
    o.status = status
    o.alpaca_order_id = "alpaca-1"
    o.notional_usd = 100.0
    o.qty = None
    o.sell_percentage = None
    o.failure_reason = None
    o.signal_refs = ["ref-1"]
    o.decided_at = datetime(2026, 12, 10, tzinfo=timezone.utc)
    o.created_at = datetime(2026, 12, 10, tzinfo=timezone.utc)
    return o


def _override_db(orders: list, total: int):
    async def _db():
        db = AsyncMock()
        total_result = MagicMock()
        total_result.scalar_one.return_value = total
        rows_result = MagicMock()
        rows_result.scalars.return_value.all.return_value = orders
        db.execute.side_effect = [total_result, rows_result]
        yield db

    return _db


@pytest.fixture(autouse=True)
def reset_overrides():
    yield
    app.dependency_overrides.clear()


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


class TestListOrders:
    def test_no_filter_returns_all(self, client: TestClient) -> None:
        orders = [_make_order(), _make_order("MSFT", "failed")]
        app.dependency_overrides[get_db] = _override_db(orders, 2)
        resp = client.get("/orders")
        assert resp.status_code == 200
        body = resp.json()
        assert body["total"] == 2
        assert body["page"] == 1
        assert body["page_size"] == 20
        assert len(body["items"]) == 2

    def test_ticker_filter_in_query(self, client: TestClient) -> None:
        orders = [_make_order("AAPL")]
        app.dependency_overrides[get_db] = _override_db(orders, 1)
        resp = client.get("/orders?ticker=AAPL")
        assert resp.status_code == 200
        assert resp.json()["total"] == 1

    def test_status_filter_in_query(self, client: TestClient) -> None:
        orders = [_make_order(status="failed")]
        app.dependency_overrides[get_db] = _override_db(orders, 1)
        resp = client.get("/orders?status=failed")
        assert resp.status_code == 200
        assert resp.json()["items"][0]["status"] == "failed"

    def test_page_size_capped_at_100(self, client: TestClient) -> None:
        app.dependency_overrides[get_db] = _override_db([], 0)
        resp = client.get("/orders?page_size=200")
        assert resp.status_code == 200
        assert resp.json()["page_size"] == 100

    def test_empty_db_returns_empty_list(self, client: TestClient) -> None:
        app.dependency_overrides[get_db] = _override_db([], 0)
        resp = client.get("/orders")
        assert resp.status_code == 200
        assert resp.json()["items"] == []
        assert resp.json()["total"] == 0
