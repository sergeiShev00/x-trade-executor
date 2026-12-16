"""In-memory fakes of x-account-management and Alpaca, served through httpx.MockTransport.

The real `CapitalClient` / `AlpacaClient` are used against these fakes, so tests exercise the
real HTTP request / response mapping without any network access.

Scripts: each endpoint has a list of scripted replies consumed in order before the default
behaviour applies. A reply is an `httpx.Response`, or an `httpx.TransportError` subclass (type),
which is raised as if the network failed.
"""

import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, ROUND_HALF_EVEN, Decimal
from typing import Any

import httpx

from app.config import Settings
from app.models.order import utcnow
from app.services.alpaca_client import AlpacaClient
from app.services.capital_client import CapitalClient
from app.services.order_executor import OrderExecutor
from app.services.order_reconciler import OrderReconciler

Reply = httpx.Response | type[httpx.TransportError]


async def no_sleep(_: float) -> None:
    return None


def json_response(status: int, body: Any, headers: dict[str, str] | None = None) -> httpx.Response:
    return httpx.Response(status, content=json.dumps(body).encode(), headers=headers or {})


def am_error(status: int, code: str, **fields: Any) -> httpx.Response:
    return json_response(status, {"detail": {"error": code, "message": code, **fields}})


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _play(script: list[Reply], request: httpx.Request) -> httpx.Response | None:
    if not script:
        return None
    reply = script.pop(0)
    if isinstance(reply, type) and issubclass(reply, httpx.TransportError):
        raise reply("scripted transport failure", request=request)
    assert isinstance(reply, httpx.Response)
    return reply


class FakeAccountManagement:
    """Implements the reservation / settlement endpoints actually deployed in AM."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.reserve_script: list[Reply] = []
        self.settle_script: list[Reply] = []
        self.get_script: list[Reply] = []
        self.reservations: dict[str, dict[str, Any]] = {}  # id -> reservation
        self.keys: dict[str, str] = {}  # idempotency key -> reservation id
        self.sell_qty = Decimal("0.356172839")

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def client(self) -> CapitalClient:
        return CapitalClient("http://am.test", transport=self.transport(), sleep=no_sleep)

    # --- inspection ---------------------------------------------------------------------------

    def calls(self, kind: str) -> list[httpx.Request]:
        out = []
        for r in self.requests:
            path = r.url.path
            if kind == "reserve" and r.method == "POST" and path == "/api/v1/reservations":
                out.append(r)
            elif kind == "settle" and r.method == "POST" and path.endswith("/settlement"):
                out.append(r)
            elif kind == "get" and r.method == "GET":
                out.append(r)
        return out

    def bodies(self, kind: str) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.calls(kind)]

    # --- handler ------------------------------------------------------------------------------

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if request.method == "POST" and path == "/api/v1/reservations":
            return _play(self.reserve_script, request) or self._reserve(request)
        if request.method == "POST" and path.endswith("/settlement"):
            return _play(self.settle_script, request) or self._settle(request)
        if request.method == "GET" and path.startswith("/api/v1/reservations/"):
            scripted = _play(self.get_script, request)
            if scripted:
                return scripted
            res = self.reservations.get(path.rsplit("/", 1)[-1])
            if res is None:
                return am_error(404, "reservation_not_found")
            return json_response(200, res)
        return json_response(404, {"detail": "Not Found"})

    def _reserve(self, request: httpx.Request) -> httpx.Response:
        key = request.headers.get("Idempotency-Key")
        if not key:
            return json_response(422, {"detail": [{"msg": "Idempotency-Key required"}]})
        body = json.loads(request.content)
        if key in self.keys:
            return json_response(
                200, self.reservations[self.keys[key]], {"Idempotent-Replayed": "true"}
            )
        if body["side"] == "buy" and "sell_fraction" in body:
            return json_response(422, {"detail": [{"msg": "sell_fraction not allowed"}]})
        if body["side"] == "sell" and "notional_usd" in body:
            return json_response(422, {"detail": [{"msg": "notional_usd not allowed"}]})
        rid = str(uuid.uuid4())
        sell = body["side"] == "sell"
        res = {
            "id": rid,
            "side": body["side"],
            "ticker": body["ticker"],
            "status": "held",
            "expired": False,
            "reserved_cash": None if sell else f"{Decimal(body['notional_usd']):.8f}",
            "reserved_qty": str(self.sell_qty) if sell else None,
            "exposure": None,
            "client_ref": body.get("client_ref"),
            "created_at": _iso(utcnow()),
            "expires_at": _iso(utcnow() + timedelta(hours=72)),
            "settlement": None,
        }
        self.reservations[rid] = res
        self.keys[key] = rid
        return json_response(201, res)

    def _settle(self, request: httpx.Request) -> httpx.Response:
        rid = request.url.path.split("/")[-2]
        res = self.reservations.get(rid)
        if res is None:
            return am_error(404, "reservation_not_found")
        body = json.loads(request.content)
        if res["status"] != "held":
            if res["settlement"]["_body"] == body:
                return json_response(200, res, {"Idempotent-Replayed": "true"})
            return am_error(409, "already_settled")
        qty = Decimal(body["filled_qty"])
        if qty > 0:
            gross = (qty * Decimal(body["avg_fill_price"])).quantize(
                Decimal("0.00000001"), rounding=ROUND_HALF_EVEN
            )
            amount = -gross if res["side"] == "buy" else gross
            res["status"] = "settled"
        else:
            amount = Decimal("0")
            res["status"] = "released"
        res["settlement"] = {
            "filled_qty": body["filled_qty"],
            "avg_fill_price": body["avg_fill_price"],
            "amount": f"{amount:.8f}",
            "broker": body.get("broker"),
            "broker_order_id": body.get("broker_order_id"),
            "broker_status": body["broker_status"],
            "filled_at": body.get("filled_at"),
            "purchase_id": None,
            "sale_id": None,
            "capital_transaction_id": None,
            "settled_at": _iso(utcnow()),
            "_body": body,
        }
        return json_response(200, res)


class FakeAlpaca:
    """Implements the subset of the Alpaca trading API the executor uses."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.submit_script: list[Reply] = []
        self.lookup_script: list[Reply] = []
        self.get_script: list[Reply] = []
        self.position_script: list[Reply] = []
        self.orders: dict[str, dict[str, Any]] = {}
        self.positions: dict[str, dict[str, Any]] = {}
        self.submit_status = "accepted"
        # When set, the order is created at Alpaca but the submission reply is this failure.
        self.lose_submit_reply: type[httpx.TransportError] | None = None

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def client(self) -> AlpacaClient:
        return AlpacaClient(
            "http://alpaca.test", "key", "secret", transport=self.transport(), sleep=no_sleep
        )

    def calls(self, kind: str) -> list[httpx.Request]:
        out = []
        for r in self.requests:
            path = r.url.path
            if kind == "submit" and r.method == "POST":
                out.append(r)
            elif kind == "lookup" and path.endswith(":by_client_order_id"):
                out.append(r)
            elif kind == "get" and r.method == "GET" and path.startswith("/v2/orders/"):
                out.append(r)
            elif kind == "position" and path.startswith("/v2/positions/"):
                out.append(r)
        return out

    def submitted_bodies(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.calls("submit")]

    def add_position(self, symbol: str, qty: str, qty_available: str | None = None) -> None:
        self.positions[symbol] = {
            "symbol": symbol,
            "qty": qty,
            "qty_available": qty_available if qty_available is not None else qty,
        }

    def fill(
        self,
        order_id: str,
        qty: str,
        price: str | None,
        status: str = "filled",
        filled_at: str | None = "2026-12-16T14:31:05.123456789Z",
        updated_at: str | None = "2026-12-16T14:31:06Z",
    ) -> None:
        o = self.orders[order_id]
        o.update(
            status=status,
            filled_qty=qty,
            filled_avg_price=price,
            filled_at=filled_at,
            updated_at=updated_at,
        )

    def only_order(self) -> dict[str, Any]:
        assert len(self.orders) == 1, self.orders
        return next(iter(self.orders.values()))

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if request.method == "POST" and path == "/v2/orders":
            scripted = _play(self.submit_script, request)
            if scripted:
                return scripted
            return self._submit(request)
        if path == "/v2/orders:by_client_order_id":
            scripted = _play(self.lookup_script, request)
            if scripted:
                return scripted
            cid = request.url.params.get("client_order_id")
            for o in self.orders.values():
                if o["client_order_id"] == cid:
                    return json_response(200, o)
            return json_response(404, {"code": 40410000, "message": "order not found"})
        if path.startswith("/v2/orders/"):
            scripted = _play(self.get_script, request)
            if scripted:
                return scripted
            o = self.orders.get(path.rsplit("/", 1)[-1])
            if o is None:
                return json_response(404, {"code": 40410000, "message": "order not found"})
            return json_response(200, o)
        if path.startswith("/v2/positions/"):
            scripted = _play(self.position_script, request)
            if scripted:
                return scripted
            p = self.positions.get(path.rsplit("/", 1)[-1])
            if p is None:
                return json_response(404, {"code": 40410000, "message": "position does not exist"})
            return json_response(200, p)
        return json_response(404, {"message": "not found"})

    def _submit(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        for o in self.orders.values():
            if o["client_order_id"] == body["client_order_id"]:
                return json_response(
                    422, {"code": 40010001, "message": "client_order_id must be unique"}
                )
        oid = str(uuid.uuid4())
        order = {
            "id": oid,
            "client_order_id": body["client_order_id"],
            "symbol": body["symbol"],
            "side": body["side"],
            "notional": body.get("notional"),
            "qty": body.get("qty"),
            "status": self.submit_status,
            "filled_qty": "0",
            "filled_avg_price": None,
            "filled_at": None,
            "updated_at": _iso(utcnow()),
        }
        self.orders[oid] = order
        if self.lose_submit_reply is not None:
            raise self.lose_submit_reply("reply lost", request=request)
        return json_response(200, order)


def qty_down(value: str) -> Decimal:
    return Decimal(value).quantize(Decimal("0.000000001"), rounding=ROUND_DOWN)


class Clock:
    """Controllable clock for stale-decision and recovery tests."""

    def __init__(self, now: datetime | None = None) -> None:
        self.now = now or datetime.now(UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> None:
        self.now = self.now + timedelta(**kwargs)


def make_settings(**overrides: Any) -> Settings:
    return Settings(**overrides)


def make_executor(
    sessions: Any,
    am: FakeAccountManagement,
    alpaca: FakeAlpaca,
    clock: Clock | None = None,
    **settings_overrides: Any,
) -> OrderExecutor:
    return OrderExecutor(
        capital_client=am.client(),
        alpaca_client=alpaca.client(),
        sessions=sessions,
        settings=make_settings(**settings_overrides),
        clock=clock or Clock(),
    )


def make_reconciler(
    sessions: Any,
    am: FakeAccountManagement,
    alpaca: FakeAlpaca,
    clock: Clock | None = None,
    **settings_overrides: Any,
) -> tuple[OrderExecutor, OrderReconciler]:
    clock = clock or Clock()
    executor = make_executor(sessions, am, alpaca, clock, **settings_overrides)
    reconciler = OrderReconciler(
        executor=executor,
        alpaca_client=alpaca.client(),
        sessions=sessions,
        settings=make_settings(**settings_overrides),
        clock=clock,
    )
    return executor, reconciler
