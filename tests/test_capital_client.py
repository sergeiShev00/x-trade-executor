import json

import httpx
import pytest

from app.services.capital_client import CapitalClient, CapitalClientError


class _JsonTransport(httpx.AsyncBaseTransport):
    def __init__(self, status: int, data: object = None) -> None:
        self._status = status
        self._body = json.dumps(data or {}).encode()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(self._status, content=self._body)


class _TimeoutTransport(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        raise httpx.TimeoutException("timed out", request=request)


def _client(transport: httpx.AsyncBaseTransport) -> CapitalClient:
    return CapitalClient("http://localhost:8001", transport=transport)


class TestCapCheck:
    async def test_returns_true_when_at_cap(self) -> None:
        client = _client(_JsonTransport(200, {"at_cap": True}))
        assert await client.cap_check("AAPL") is True

    async def test_returns_false_when_not_at_cap(self) -> None:
        client = _client(_JsonTransport(200, {"at_cap": False}))
        assert await client.cap_check("AAPL") is False

    async def test_non_2xx_raises(self) -> None:
        client = _client(_JsonTransport(500, {}))
        with pytest.raises(CapitalClientError):
            await client.cap_check("AAPL")

    async def test_timeout_raises(self) -> None:
        client = _client(_TimeoutTransport())
        with pytest.raises(CapitalClientError, match="timeout"):
            await client.cap_check("AAPL")


class TestDeduct:
    async def test_success_on_200(self) -> None:
        client = _client(_JsonTransport(200, {}))
        await client.deduct("AAPL", 100.0)

    async def test_success_on_204(self) -> None:
        client = _client(_JsonTransport(204, {}))
        await client.deduct("AAPL", 100.0)

    async def test_non_2xx_raises(self) -> None:
        client = _client(_JsonTransport(422, {}))
        with pytest.raises(CapitalClientError):
            await client.deduct("AAPL", 100.0)

    async def test_timeout_raises(self) -> None:
        client = _client(_TimeoutTransport())
        with pytest.raises(CapitalClientError, match="timeout"):
            await client.deduct("AAPL", 100.0)


class TestCredit:
    async def test_success_on_200(self) -> None:
        client = _client(_JsonTransport(200, {}))
        await client.credit("AAPL", 95.0)

    async def test_non_2xx_raises(self) -> None:
        client = _client(_JsonTransport(500, {}))
        with pytest.raises(CapitalClientError):
            await client.credit("AAPL", 95.0)

    async def test_timeout_raises(self) -> None:
        client = _client(_TimeoutTransport())
        with pytest.raises(CapitalClientError, match="timeout"):
            await client.credit("AAPL", 95.0)
