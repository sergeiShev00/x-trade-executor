"""Alpaca trading API client (paper).

Every call returns a typed result; no transport error escapes.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

import httpx

from app.services.decimals import loads, to_decimal, to_str

logger = logging.getLogger(__name__)

TIMEOUT = 10.0
RETRY_DELAYS = (0.5, 1.0, 2.0)
_MAX_BODY_CHARS = 4000

TERMINAL_STATUSES = frozenset({"filled", "canceled", "expired", "rejected"})

Sleep = Callable[[float], Awaitable[None]]


def _parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    # Python 3.11+ accepts "Z" and truncates nanoseconds to microseconds.
    return datetime.fromisoformat(str(value))


@dataclass(frozen=True)
class AlpacaOrder:
    id: str
    client_order_id: str | None
    status: str
    filled_qty: Decimal
    filled_avg_price: Decimal | None
    filled_at: datetime | None
    updated_at: datetime | None

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "AlpacaOrder":
        return cls(
            id=str(data["id"]),
            client_order_id=data.get("client_order_id"),
            status=str(data["status"]),
            filled_qty=to_decimal(data.get("filled_qty")) or Decimal("0"),
            filled_avg_price=to_decimal(data.get("filled_avg_price")),
            filled_at=_parse_dt(data.get("filled_at")),
            updated_at=_parse_dt(data.get("updated_at")),
        )


@dataclass(frozen=True)
class Position:
    symbol: str
    qty: Decimal
    qty_available: Decimal


# --- Results -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Placed:
    """Order exists at Alpaca (submission accepted or found by lookup)."""

    order: AlpacaOrder


@dataclass(frozen=True)
class Rejected:
    """Definitive 4xx on submission (not 429): the order was not placed."""

    status_code: int
    body: str


@dataclass(frozen=True)
class Ambiguous:
    """Transport error / 5xx / unreadable 2xx on submission: the order may or may not exist."""

    reason: str


@dataclass(frozen=True)
class RateLimited:
    """429 on every submission attempt: Alpaca did not process the order."""

    body: str


@dataclass(frozen=True)
class NotFound:
    pass


@dataclass(frozen=True)
class Transient:
    reason: str


SubmitResult = Placed | Rejected | Ambiguous | RateLimited
LookupResult = Placed | NotFound | Transient
PositionResult = Position | NotFound | Transient


class AlpacaClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        secret_key: str,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._headers = {
            "APCA-API-KEY-ID": api_key,
            "APCA-API-SECRET-KEY": secret_key,
        }
        self._transport = transport
        self._sleep = sleep

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self._base_url,
            headers=self._headers,
            transport=self._transport,
            timeout=TIMEOUT,
        )

    async def _request(
        self, method: str, path: str, **kwargs: Any
    ) -> httpx.Response | httpx.TransportError:
        try:
            async with self._client() as client:
                return await client.request(method, path, **kwargs)
        except httpx.TransportError as exc:
            return exc

    # --- POST /v2/orders --------------------------------------------------------------------

    async def submit_order(
        self,
        client_order_id: str,
        symbol: str,
        side: str,
        *,
        notional: Decimal | None = None,
        qty: Decimal | None = None,
    ) -> SubmitResult:
        payload: dict[str, Any] = {
            "symbol": symbol,
            "side": side,
            "type": "market",
            "time_in_force": "day",
            "client_order_id": client_order_id,
        }
        if notional is not None:
            payload["notional"] = to_str(notional)
        elif qty is not None:
            payload["qty"] = to_str(qty)
        else:
            raise ValueError("either notional or qty is required")

        last_429 = ""
        for attempt in range(len(RETRY_DELAYS) + 1):
            if attempt:
                await self._sleep(RETRY_DELAYS[attempt - 1])
            resp = await self._request("POST", "/v2/orders", json=payload)
            if isinstance(resp, httpx.TransportError):
                logger.warning("alpaca submit %s ambiguous: %r", client_order_id, resp)
                return Ambiguous(f"{type(resp).__name__}: {resp}")
            if resp.status_code == 429:
                last_429 = resp.text[:_MAX_BODY_CHARS]
                logger.warning(
                    "alpaca submit %s rate limited (attempt %d)", client_order_id, attempt + 1
                )
                continue
            if resp.status_code >= 500:
                logger.warning(
                    "alpaca submit %s ambiguous: HTTP %s %s",
                    client_order_id,
                    resp.status_code,
                    resp.text,
                )
                return Ambiguous(f"HTTP {resp.status_code}")
            if 200 <= resp.status_code < 300:
                try:
                    return Placed(AlpacaOrder.from_json(loads(resp.content)))
                except (ValueError, KeyError, TypeError) as exc:
                    logger.error(
                        "alpaca submit %s: unreadable 2xx body %s", client_order_id, resp.text
                    )
                    return Ambiguous(f"unreadable response: {exc}")
            logger.error(
                "alpaca rejected order %s: HTTP %s %s", client_order_id, resp.status_code, resp.text
            )
            return Rejected(resp.status_code, resp.text[:_MAX_BODY_CHARS])
        return RateLimited(last_429)

    # --- Reads ------------------------------------------------------------------------------

    async def _read_order(
        self, path: str, params: dict[str, str] | None, retries: bool
    ) -> LookupResult:
        delays = RETRY_DELAYS if retries else ()
        last = Transient("not attempted")
        for attempt in range(len(delays) + 1):
            if attempt:
                await self._sleep(delays[attempt - 1])
            resp = await self._request("GET", path, params=params)
            if isinstance(resp, httpx.TransportError):
                last = Transient(f"{type(resp).__name__}: {resp}")
                continue
            if resp.status_code == 404:
                return NotFound()
            if resp.status_code == 200:
                try:
                    return Placed(AlpacaOrder.from_json(loads(resp.content)))
                except (ValueError, KeyError, TypeError) as exc:
                    logger.error("alpaca %s: unreadable body %s", path, resp.text)
                    last = Transient(f"unreadable response: {exc}")
                    continue
            logger.warning("alpaca GET %s returned %s: %s", path, resp.status_code, resp.text)
            last = Transient(f"HTTP {resp.status_code}")
            if resp.status_code < 500 and resp.status_code != 429:
                return last
        return last

    async def get_order(self, alpaca_order_id: str) -> LookupResult:
        """Single attempt; the reconciler retries on its next tick."""
        return await self._read_order(f"/v2/orders/{alpaca_order_id}", None, retries=False)

    async def get_order_by_client_id(self, client_order_id: str) -> LookupResult:
        return await self._read_order(
            "/v2/orders:by_client_order_id",
            {"client_order_id": client_order_id},
            retries=True,
        )

    async def get_position(self, symbol: str) -> PositionResult:
        last = Transient("not attempted")
        for attempt in range(len(RETRY_DELAYS) + 1):
            if attempt:
                await self._sleep(RETRY_DELAYS[attempt - 1])
            resp = await self._request("GET", f"/v2/positions/{symbol}")
            if isinstance(resp, httpx.TransportError):
                last = Transient(f"{type(resp).__name__}: {resp}")
                continue
            if resp.status_code == 404:
                return NotFound()
            if resp.status_code == 200:
                try:
                    data = loads(resp.content)
                    qty = to_decimal(data["qty"])
                    available = to_decimal(data.get("qty_available", data["qty"]))
                    if qty is None or available is None:
                        raise ValueError("qty is null")
                    return Position(
                        symbol=str(data.get("symbol", symbol)), qty=qty, qty_available=available
                    )
                except (ValueError, KeyError, TypeError) as exc:
                    logger.error("alpaca position %s: unreadable body %s", symbol, resp.text)
                    last = Transient(f"unreadable response: {exc}")
                    continue
            logger.warning(
                "alpaca position %s returned %s: %s", symbol, resp.status_code, resp.text
            )
            last = Transient(f"HTTP {resp.status_code}")
            if resp.status_code < 500 and resp.status_code != 429:
                return last
        return last
