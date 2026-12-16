"""CapitalClient against httpx.MockTransport (no network)."""

import json
import uuid
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest

from app.services.capital_client import (
    CapitalClient,
    ContractError,
    Rejected,
    Reserved,
    Settled,
    SettlementBody,
    SettlementConflict,
    Transient,
)
from tests.fakes import am_error, json_response, no_sleep

ORDER_ID = uuid.UUID("3d5c0000-0000-4000-8000-000000000001")
RES_ID = uuid.UUID("a1b2c3d4-0000-4000-8000-000000000002")


def _reservation(status: str = "held", side: str = "buy") -> dict:
    return {
        "id": str(RES_ID),
        "side": side,
        "ticker": "NVDA",
        "status": status,
        "expired": False,
        "reserved_cash": "100.00000000" if side == "buy" else None,
        "reserved_qty": None if side == "buy" else "0.356172839",
        "exposure": None,
        "client_ref": str(ORDER_ID),
        "created_at": "2026-12-16T14:31:02Z",
        "expires_at": "2026-12-19T14:31:02Z",
        "settlement": None,
    }


class _Script:
    """Replies in order; records requests."""

    def __init__(self, *replies: httpx.Response | type[httpx.TransportError]) -> None:
        self.replies = list(replies)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        reply = self.replies.pop(0)
        if isinstance(reply, type):
            raise reply("boom", request=request)
        return reply


def _client(script: _Script) -> CapitalClient:
    return CapitalClient("http://am.test", transport=httpx.MockTransport(script), sleep=no_sleep)


async def _reserve_buy(client: CapitalClient):
    return await client.create_reservation(ORDER_ID, "buy", "NVDA", notional_usd=Decimal("100"))


class TestCreateReservation:
    async def test_buy_201(self) -> None:
        script = _Script(json_response(201, _reservation()))
        result = await _reserve_buy(_client(script))
        assert result == Reserved(RES_ID, "held", Decimal("100.00000000"), None, False)
        req = script.requests[0]
        assert req.url.path == "/api/v1/reservations"
        assert req.headers["Idempotency-Key"] == str(ORDER_ID)
        assert json.loads(req.content) == {
            "side": "buy",
            "ticker": "NVDA",
            "notional_usd": "100",
            "client_ref": str(ORDER_ID),
        }

    async def test_sell_body_has_only_sell_fields(self) -> None:
        script = _Script(json_response(201, _reservation(side="sell")))
        result = await _client(script).create_reservation(
            ORDER_ID, "sell", "NVDA", sell_fraction=Decimal(50) / Decimal(100)
        )
        assert isinstance(result, Reserved)
        assert result.reserved_qty == Decimal("0.356172839")
        body = json.loads(script.requests[0].content)
        assert body["sell_fraction"] == "0.5"
        assert "notional_usd" not in body

    async def test_200_replay(self) -> None:
        script = _Script(
            json_response(200, _reservation(), {"Idempotent-Replayed": "true"}),
        )
        result = await _reserve_buy(_client(script))
        assert isinstance(result, Reserved)
        assert result.replayed is True
        assert result.status == "held"

    @pytest.mark.parametrize(
        "code",
        [
            "exposure_cap_breached",
            "insufficient_funds",
            "no_open_position",
            "qty_too_small",
            "idempotency_key_reused",
        ],
    )
    async def test_409_codes(self, code: str) -> None:
        script = _Script(am_error(409, code))
        result = await _reserve_buy(_client(script))
        assert isinstance(result, Rejected)
        assert result.code == code
        assert len(script.requests) == 1

    async def test_503_price_unavailable_not_retried(self) -> None:
        script = _Script(am_error(503, "price_unavailable", tickers=["NVDA"]))
        result = await _reserve_buy(_client(script))
        assert isinstance(result, Rejected)
        assert result.code == "price_unavailable"
        assert len(script.requests) == 1

    async def test_422_is_contract_error(self) -> None:
        script = _Script(json_response(422, {"detail": [{"msg": "bad"}]}))
        result = await _reserve_buy(_client(script))
        assert isinstance(result, ContractError)
        assert "bad" in result.body
        assert len(script.requests) == 1

    @pytest.mark.parametrize(
        "failure",
        [httpx.ConnectError, httpx.ReadTimeout, json_response(500, {"detail": "boom"})],
    )
    async def test_transient_exhausted(self, failure) -> None:
        def make():
            return failure if isinstance(failure, type) else json_response(500, {})

        script = _Script(make(), make(), make(), make())
        result = await _reserve_buy(_client(script))
        assert isinstance(result, Transient)
        assert len(script.requests) == 4

    async def test_retry_then_success_uses_same_key_and_body(self) -> None:
        sleeps: list[float] = []

        async def record_sleep(seconds: float) -> None:
            sleeps.append(seconds)

        script = _Script(
            httpx.ConnectError,
            json_response(500, {}),
            json_response(201, _reservation()),
        )
        client = CapitalClient(
            "http://am.test", transport=httpx.MockTransport(script), sleep=record_sleep
        )
        result = await _reserve_buy(client)
        assert isinstance(result, Reserved)
        assert len(script.requests) == 3
        assert {r.headers["Idempotency-Key"] for r in script.requests} == {str(ORDER_ID)}
        assert len({r.content for r in script.requests}) == 1
        assert sleeps == [0.5, 1.0]

    async def test_timeout_then_replay(self) -> None:
        script = _Script(
            httpx.ReadTimeout,
            json_response(200, _reservation(), {"Idempotent-Replayed": "true"}),
        )
        result = await _reserve_buy(_client(script))
        assert isinstance(result, Reserved)
        assert result.replayed


def _body(qty: str = "0.712345678", price: str | None = "140.37") -> SettlementBody:
    return SettlementBody(
        filled_qty=Decimal(qty),
        avg_fill_price=Decimal(price) if price else None,
        broker_order_id="61e69015-8549-4bfd-b9c3-01e75843f47d",
        broker_status="filled",
        filled_at=datetime(2026, 12, 15, 14, 31, 5, tzinfo=UTC),
    )


def _settled(amount: str, status: str = "settled") -> dict:
    res = _reservation(status=status)
    res["settlement"] = {"amount": amount, "filled_qty": "0.712345678"}
    return res


class TestSettle:
    async def test_200(self) -> None:
        script = _Script(json_response(200, _settled("-99.99196282")))
        result = await _client(script).settle(RES_ID, _body())
        assert result == Settled(Decimal("-99.99196282"), "settled", False)
        req = script.requests[0]
        assert req.url.path == f"/api/v1/reservations/{RES_ID}/settlement"
        assert json.loads(req.content) == {
            "filled_qty": "0.712345678",
            "avg_fill_price": "140.37000000",
            "broker": "alpaca",
            "broker_order_id": "61e69015-8549-4bfd-b9c3-01e75843f47d",
            "broker_status": "filled",
            "filled_at": "2026-12-15T14:31:05Z",
        }

    async def test_200_replayed(self) -> None:
        script = _Script(
            json_response(200, _settled("-99.99196282"), {"Idempotent-Replayed": "true"})
        )
        result = await _client(script).settle(RES_ID, _body())
        assert isinstance(result, Settled)
        assert result.replayed

    async def test_zero_fill_body(self) -> None:
        body = SettlementBody(Decimal("0"), None, None, "not_placed", None)
        assert body.to_json() == {
            "filled_qty": "0",
            "avg_fill_price": None,
            "broker": "alpaca",
            "broker_order_id": None,
            "broker_status": "not_placed",
            "filled_at": None,
        }

    @pytest.mark.parametrize(
        ("status", "code"),
        [
            (409, "fill_exceeds_position"),
            (409, "fill_exceeds_reservation"),
            (409, "already_settled"),
            (404, "reservation_not_found"),
        ],
    )
    async def test_conflicts(self, status: int, code: str) -> None:
        script = _Script(am_error(status, code, open_qty="1.5"))
        result = await _client(script).settle(RES_ID, _body())
        assert isinstance(result, SettlementConflict)
        assert result.code == code
        assert "open_qty" in result.body

    async def test_422_is_contract_error_conflict(self) -> None:
        script = _Script(json_response(422, {"detail": [{"msg": "bad"}]}))
        result = await _client(script).settle(RES_ID, _body())
        assert isinstance(result, SettlementConflict)
        assert result.code == "account_management_contract_error"

    @pytest.mark.parametrize("failure", [httpx.ReadTimeout, httpx.ConnectError])
    async def test_transport_error_is_transient(self, failure) -> None:
        script = _Script(failure)
        result = await _client(script).settle(RES_ID, _body())
        assert isinstance(result, Transient)
        assert len(script.requests) == 1  # no inline retry; the reconciler retries

    async def test_5xx_is_transient(self) -> None:
        script = _Script(json_response(502, {}))
        assert isinstance(await _client(script).settle(RES_ID, _body()), Transient)


class TestGetReservation:
    async def test_found(self) -> None:
        script = _Script(json_response(200, _reservation()))
        data = await _client(script).get_reservation(RES_ID)
        assert data is not None and data["id"] == str(RES_ID)

    async def test_errors_return_none(self) -> None:
        script = _Script(am_error(404, "reservation_not_found"), httpx.ConnectError)
        client = _client(script)
        assert await client.get_reservation(RES_ID) is None
        assert await client.get_reservation(RES_ID) is None
