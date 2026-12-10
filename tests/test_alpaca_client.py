import json

import httpx
import pytest

from app.services.alpaca_client import AlpacaClient, AlpacaError


class _JsonTransport(httpx.AsyncBaseTransport):
    def __init__(self, status: int, data: object) -> None:
        self._status = status
        self._body = json.dumps(data).encode()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(self._status, content=self._body)


class _TimeoutTransport(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        raise httpx.TimeoutException("timed out", request=request)


def _client(transport: httpx.AsyncBaseTransport) -> AlpacaClient:
    return AlpacaClient("https://paper-api.alpaca.markets", "key", "secret", transport=transport)


_BUY_RESPONSE = {"id": "order-123", "status": "accepted"}
_POSITION_RESPONSE = {"symbol": "AAPL", "qty": "5.5"}


class TestPlaceBuyOrder:
    async def test_happy_path_returns_order_result(self) -> None:
        client = _client(_JsonTransport(201, _BUY_RESPONSE))
        result = await client.place_buy_order("AAPL", 100.0)
        assert result.order_id == "order-123"
        assert result.status == "accepted"

    async def test_non_2xx_raises_alpaca_error(self) -> None:
        client = _client(_JsonTransport(422, {"message": "bad request"}))
        with pytest.raises(AlpacaError):
            await client.place_buy_order("AAPL", 100.0)

    async def test_timeout_raises_alpaca_error(self) -> None:
        client = _client(_TimeoutTransport())
        with pytest.raises(AlpacaError, match="timeout"):
            await client.place_buy_order("AAPL", 100.0)


class TestPlaceSellOrder:
    async def test_happy_path_returns_order_result(self) -> None:
        client = _client(_JsonTransport(201, _BUY_RESPONSE))
        result = await client.place_sell_order("AAPL", 2.0)
        assert result.order_id == "order-123"

    async def test_non_2xx_raises_alpaca_error(self) -> None:
        client = _client(_JsonTransport(403, {"message": "forbidden"}))
        with pytest.raises(AlpacaError):
            await client.place_sell_order("AAPL", 2.0)

    async def test_timeout_raises_alpaca_error(self) -> None:
        client = _client(_TimeoutTransport())
        with pytest.raises(AlpacaError, match="timeout"):
            await client.place_sell_order("AAPL", 2.0)


class TestGetPosition:
    async def test_happy_path_returns_qty(self) -> None:
        client = _client(_JsonTransport(200, _POSITION_RESPONSE))
        result = await client.get_position("AAPL")
        assert result == {"qty": 5.5}

    async def test_404_returns_none(self) -> None:
        client = _client(_JsonTransport(404, {"message": "position not found"}))
        result = await client.get_position("AAPL")
        assert result is None

    async def test_non_2xx_non_404_raises(self) -> None:
        client = _client(_JsonTransport(500, {"message": "server error"}))
        with pytest.raises(AlpacaError):
            await client.get_position("AAPL")
