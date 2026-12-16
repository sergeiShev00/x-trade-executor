"""AlpacaClient and settlement mapping against httpx.MockTransport (no network)."""

import json
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest

from app.services.alpaca_client import (
    AlpacaClient,
    AlpacaOrder,
    Ambiguous,
    NotFound,
    Placed,
    Position,
    RateLimited,
    Rejected,
    Transient,
)
from app.services.settlement import fill_fields
from tests.fakes import json_response, no_sleep

NOW = datetime(2026, 12, 16, 21, 0, tzinfo=UTC)


def _order(**overrides: object) -> dict:
    order = {
        "id": "61e69015-8549-4bfd-b9c3-01e75843f47d",
        "client_order_id": "3d5c0000-0000-4000-8000-000000000001",
        "status": "accepted",
        "filled_qty": "0",
        "filled_avg_price": None,
        "filled_at": None,
        "updated_at": "2026-12-16T14:31:02.123456789Z",
    }
    order.update(overrides)
    return order


class _Script:
    def __init__(self, *replies: httpx.Response | type[httpx.TransportError]) -> None:
        self.replies = list(replies)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        reply = self.replies.pop(0)
        if isinstance(reply, type):
            raise reply("boom", request=request)
        return reply


def _client(script: _Script) -> AlpacaClient:
    return AlpacaClient(
        "http://alpaca.test", "key", "secret", transport=httpx.MockTransport(script), sleep=no_sleep
    )


class TestSubmitOrder:
    async def test_buy_notional_as_string(self) -> None:
        script = _Script(json_response(200, _order()))
        result = await _client(script).submit_order("cid-1", "NVDA", "buy", notional=Decimal("100"))
        assert isinstance(result, Placed)
        assert result.order.status == "accepted"
        body = json.loads(script.requests[0].content)
        assert body == {
            "symbol": "NVDA",
            "side": "buy",
            "type": "market",
            "time_in_force": "day",
            "client_order_id": "cid-1",
            "notional": "100",
        }
        assert script.requests[0].headers["APCA-API-KEY-ID"] == "key"

    async def test_sell_fractional_qty(self) -> None:
        script = _Script(json_response(200, _order()))
        await _client(script).submit_order("cid", "NVDA", "sell", qty=Decimal("0.356172839"))
        body = json.loads(script.requests[0].content)
        assert body["qty"] == "0.356172839"
        assert "notional" not in body

    async def test_4xx_rejected_with_body(self) -> None:
        script = _Script(json_response(403, {"code": 40310000, "message": "insufficient qty"}))
        result = await _client(script).submit_order("cid", "NVDA", "buy", notional=Decimal(100))
        assert isinstance(result, Rejected)
        assert result.status_code == 403
        assert "insufficient qty" in result.body

    async def test_5xx_ambiguous(self) -> None:
        script = _Script(json_response(503, {}))
        result = await _client(script).submit_order("cid", "NVDA", "buy", notional=Decimal(100))
        assert isinstance(result, Ambiguous)
        assert len(script.requests) == 1

    @pytest.mark.parametrize("failure", [httpx.ConnectError, httpx.ReadTimeout])
    async def test_transport_error_ambiguous(self, failure) -> None:
        script = _Script(failure)
        result = await _client(script).submit_order("cid", "NVDA", "buy", notional=Decimal(100))
        assert isinstance(result, Ambiguous)
        assert len(script.requests) == 1

    async def test_429_retried_then_rate_limited(self) -> None:
        script = _Script(*(json_response(429, {"message": "slow down"}) for _ in range(4)))
        result = await _client(script).submit_order("cid", "NVDA", "buy", notional=Decimal(100))
        assert isinstance(result, RateLimited)
        assert len(script.requests) == 4
        assert {json.loads(r.content)["client_order_id"] for r in script.requests} == {"cid"}

    async def test_429_then_success(self) -> None:
        script = _Script(json_response(429, {}), json_response(200, _order()))
        result = await _client(script).submit_order("cid", "NVDA", "buy", notional=Decimal(100))
        assert isinstance(result, Placed)


class TestReads:
    async def test_lookup_by_client_id(self) -> None:
        script = _Script(json_response(200, _order(status="new")))
        result = await _client(script).get_order_by_client_id("cid-1")
        assert isinstance(result, Placed)
        req = script.requests[0]
        assert req.url.path == "/v2/orders:by_client_order_id"
        assert req.url.params["client_order_id"] == "cid-1"

    async def test_lookup_404(self) -> None:
        script = _Script(json_response(404, {}))
        assert isinstance(await _client(script).get_order_by_client_id("cid"), NotFound)

    async def test_lookup_retries_transient(self) -> None:
        script = _Script(
            httpx.ConnectError, json_response(500, {}), json_response(429, {}), httpx.ReadTimeout
        )
        result = await _client(script).get_order_by_client_id("cid")
        assert isinstance(result, Transient)
        assert len(script.requests) == 4

    async def test_get_order_no_retry(self) -> None:
        script = _Script(httpx.ConnectError)
        assert isinstance(await _client(script).get_order("oid"), Transient)
        assert len(script.requests) == 1

    async def test_position_qty_available(self) -> None:
        script = _Script(
            json_response(200, {"symbol": "NVDA", "qty": "0.712345678", "qty_available": "0.5"})
        )
        result = await _client(script).get_position("NVDA")
        assert result == Position("NVDA", Decimal("0.712345678"), Decimal("0.5"))

    async def test_position_404(self) -> None:
        script = _Script(json_response(404, {}))
        assert isinstance(await _client(script).get_position("NVDA"), NotFound)

    async def test_position_transient_after_retries(self) -> None:
        script = _Script(*(httpx.ConnectError for _ in range(4)))
        assert isinstance(await _client(script).get_position("NVDA"), Transient)
        assert len(script.requests) == 4


class TestAlpacaOrderParsing:
    def test_numeric_price_parsed_as_decimal(self) -> None:
        raw = b'{"id": "o", "status": "filled", "filled_qty": "1", "filled_avg_price": 140.37}'
        from app.services.decimals import loads

        order = AlpacaOrder.from_json(loads(raw))
        assert order.filled_avg_price == Decimal("140.37")
        assert isinstance(order.filled_avg_price, Decimal)

    @pytest.mark.parametrize(
        ("status", "terminal"),
        [
            ("filled", True),
            ("canceled", True),
            ("expired", True),
            ("rejected", True),
            ("accepted", False),
            ("new", False),
            ("partially_filled", False),
            ("replaced", False),
            ("done_for_day", False),
        ],
    )
    def test_is_terminal(self, status: str, terminal: bool) -> None:
        assert AlpacaOrder.from_json(_order(status=status)).is_terminal is terminal


class TestFillFields:
    def test_filled(self) -> None:
        order = AlpacaOrder.from_json(
            _order(
                status="filled",
                filled_qty="0.712345678",
                filled_avg_price="140.37",
                filled_at="2026-12-16T14:31:05Z",
            )
        )
        f = fill_fields(order, NOW)
        assert f["filled_qty"] == Decimal("0.712345678")
        assert f["filled_avg_price"] == Decimal("140.37000000")
        assert f["filled_at"] == datetime(2026, 12, 16, 14, 31, 5, tzinfo=UTC)
        assert f["broker_status"] == "filled"

    def test_canceled_partial_fill_uses_updated_at(self) -> None:
        order = AlpacaOrder.from_json(
            _order(
                status="canceled",
                filled_qty="0.3",
                filled_avg_price="150",
                filled_at=None,
                updated_at="2026-12-16T20:00:00Z",
            )
        )
        f = fill_fields(order, NOW)
        assert f["filled_at"] == datetime(2026, 12, 16, 20, 0, tzinfo=UTC)
        assert f["filled_avg_price"] == Decimal("150.00000000")

    def test_partial_fill_without_timestamps_uses_now(self) -> None:
        order = AlpacaOrder.from_json(
            _order(
                status="expired",
                filled_qty="0.3",
                filled_avg_price="150",
                filled_at=None,
                updated_at=None,
            )
        )
        assert fill_fields(order, NOW)["filled_at"] == NOW

    def test_expired_zero_fill(self) -> None:
        order = AlpacaOrder.from_json(_order(status="expired", filled_qty="0"))
        f = fill_fields(order, NOW)
        assert f["filled_qty"] == Decimal("0")
        assert f["filled_avg_price"] is None
        assert f["filled_at"] is None

    def test_price_with_nine_decimals(self) -> None:
        order = AlpacaOrder.from_json(
            _order(status="filled", filled_qty="1", filled_avg_price="140.123456789")
        )
        assert fill_fields(order, NOW)["filled_avg_price"] == Decimal("140.12345679")

    def test_qty_with_ten_decimals_truncated(self) -> None:
        order = AlpacaOrder.from_json(
            _order(status="filled", filled_qty="0.7123456789", filled_avg_price="1")
        )
        assert fill_fields(order, NOW)["filled_qty"] == Decimal("0.712345678")
