"""Client for the x-account-management reservation / settlement API (contracts/capital-api.md)."""

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx

from app.services.decimals import loads, money8, to_decimal, to_str

logger = logging.getLogger(__name__)

TIMEOUT = 10.0
API_PREFIX = "/api/v1"
RETRY_DELAYS = (0.5, 1.0, 2.0)
REPLAY_HEADER = "Idempotent-Replayed"
_MAX_DETAIL_CHARS = 4000

Sleep = Callable[[float], Awaitable[None]]


# --- Results -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Reserved:
    reservation_id: uuid.UUID
    status: str  # held / settled / released
    reserved_cash: Decimal | None
    reserved_qty: Decimal | None
    replayed: bool


@dataclass(frozen=True)
class Rejected:
    """Business rejection (409 <code>) or 503 price_unavailable: permanent for this decision."""

    code: str
    status_code: int
    body: str


@dataclass(frozen=True)
class Transient:
    """Transport error or retryable 5xx: AM state unknown or unavailable."""

    reason: str


@dataclass(frozen=True)
class ContractError:
    """422 or an unexpected response: the executor sent something AM does not accept."""

    status_code: int
    body: str


@dataclass(frozen=True)
class Settled:
    amount: Decimal
    status: str
    replayed: bool


@dataclass(frozen=True)
class SettlementConflict:
    """Permanent 4xx on settlement: needs a human (design D10)."""

    code: str
    status_code: int
    body: str


ReserveResult = Reserved | Rejected | Transient | ContractError
SettleResult = Settled | SettlementConflict | Transient


# --- Settlement request body -------------------------------------------------------------------


def format_utc(value: datetime) -> str:
    """UTC ISO 8601 with a "Z" suffix (contract 1.3)."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class SettlementBody:
    filled_qty: Decimal
    avg_fill_price: Decimal | None
    broker_order_id: str | None
    broker_status: str
    filled_at: datetime | None

    def to_json(self) -> dict[str, Any]:
        zero_fill = self.filled_qty == 0
        return {
            "filled_qty": to_str(self.filled_qty),
            "avg_fill_price": (
                None
                if zero_fill or self.avg_fill_price is None
                else format(money8(self.avg_fill_price), "f")
            ),
            "broker": "alpaca",
            "broker_order_id": self.broker_order_id,
            "broker_status": self.broker_status,
            "filled_at": None
            if zero_fill or self.filled_at is None
            else format_utc(self.filled_at),
        }


# --- Helpers -----------------------------------------------------------------------------------


def _truncate(text: str) -> str:
    return text[:_MAX_DETAIL_CHARS]


def _error_code(resp: httpx.Response) -> str | None:
    """`detail.error` of a contract error body, or None."""
    try:
        data = loads(resp.content)
    except ValueError:
        return None
    if isinstance(data, dict):
        detail = data.get("detail")
        if isinstance(detail, dict):
            code = detail.get("error")
            if isinstance(code, str) and code:
                return code
    return None


def _parse_reservation(resp: httpx.Response) -> Reserved:
    data = loads(resp.content)
    return Reserved(
        reservation_id=uuid.UUID(str(data["id"])),
        status=str(data["status"]),
        reserved_cash=to_decimal(data.get("reserved_cash")),
        reserved_qty=to_decimal(data.get("reserved_qty")),
        replayed=resp.headers.get(REPLAY_HEADER, "").lower() == "true",
    )


class CapitalClient:
    def __init__(
        self,
        base_url: str,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self._base_url = base_url.rstrip("/") + API_PREFIX
        self._transport = transport
        self._sleep = sleep

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self._base_url, transport=self._transport, timeout=TIMEOUT
        )

    # --- POST /reservations ---------------------------------------------------------------------

    async def create_reservation(
        self,
        order_id: uuid.UUID,
        side: str,
        ticker: str,
        *,
        notional_usd: Decimal | None = None,
        sell_fraction: Decimal | None = None,
    ) -> ReserveResult:
        """Reserve cash (buy) or shares (sell); retries transient failures with the same key."""
        body: dict[str, Any] = {"side": side, "ticker": ticker, "client_ref": str(order_id)}
        # Side-specific fields only: AM rejects the other side's field with 422 (AM gap 3).
        if side == "buy":
            if notional_usd is None:
                raise ValueError("notional_usd is required for a buy reservation")
            body["notional_usd"] = to_str(notional_usd)
        else:
            if sell_fraction is None:
                raise ValueError("sell_fraction is required for a sell reservation")
            body["sell_fraction"] = to_str(sell_fraction)
        headers = {"Idempotency-Key": str(order_id)}

        last: Transient = Transient("not attempted")
        for attempt in range(len(RETRY_DELAYS) + 1):
            if attempt:
                await self._sleep(RETRY_DELAYS[attempt - 1])
            result = await self._reserve_once(body, headers)
            if not isinstance(result, Transient):
                return result
            last = result
            logger.warning(
                "reservation attempt %d/%d for order %s failed: %s",
                attempt + 1,
                len(RETRY_DELAYS) + 1,
                order_id,
                result.reason,
            )
        return last

    async def _reserve_once(self, body: dict[str, Any], headers: dict[str, str]) -> ReserveResult:
        try:
            async with self._client() as client:
                resp = await client.post("/reservations", json=body, headers=headers)
        except httpx.TransportError as exc:
            return Transient(f"{type(exc).__name__}: {exc}")

        if resp.status_code in (200, 201):
            try:
                reserved = _parse_reservation(resp)
            except (ValueError, KeyError, TypeError) as exc:
                logger.error("unparseable reservation response %s: %s", resp.status_code, resp.text)
                return ContractError(resp.status_code, _truncate(f"{exc}: {resp.text}"))
            if reserved.replayed:
                logger.info("reservation %s replayed by AM", reserved.reservation_id)
            return reserved

        code = _error_code(resp)
        if resp.status_code == 503 and code == "price_unavailable":
            return Rejected(code, resp.status_code, _truncate(resp.text))
        if resp.status_code >= 500:
            return Transient(f"HTTP {resp.status_code}: {resp.text[:200]}")
        if resp.status_code == 409 and code:
            return Rejected(code, resp.status_code, _truncate(resp.text))
        logger.error("reservation request rejected with %s: %s", resp.status_code, resp.text)
        return ContractError(resp.status_code, _truncate(resp.text))

    # --- POST /reservations/{id}/settlement -----------------------------------------------------

    async def settle(self, reservation_id: uuid.UUID, body: SettlementBody) -> SettleResult:
        """One settlement attempt; the caller (reconciler) owns retries and backoff."""
        try:
            async with self._client() as client:
                resp = await client.post(
                    f"/reservations/{reservation_id}/settlement", json=body.to_json()
                )
        except httpx.TransportError as exc:
            return Transient(f"{type(exc).__name__}: {exc}")

        if resp.status_code == 200:
            try:
                data = loads(resp.content)
                amount = to_decimal(data["settlement"]["amount"])
                if amount is None:
                    raise ValueError("settlement.amount is null")
                return Settled(
                    amount=amount,
                    status=str(data["status"]),
                    replayed=resp.headers.get(REPLAY_HEADER, "").lower() == "true",
                )
            except (ValueError, KeyError, TypeError) as exc:
                # AM committed (2xx) but the body is unusable: retrying replays the same result.
                logger.error("unparseable settlement response: %s", resp.text)
                return Transient(f"unparseable settlement response: {exc}")
        if resp.status_code >= 500:
            return Transient(f"HTTP {resp.status_code}: {resp.text[:200]}")
        if resp.status_code == 422:
            code = "account_management_contract_error"
        else:
            code = _error_code(resp) or "account_management_contract_error"
        return SettlementConflict(code, resp.status_code, _truncate(resp.text))

    # --- GET /reservations/{id} -----------------------------------------------------------------

    async def get_reservation(self, reservation_id: uuid.UUID) -> dict[str, Any] | None:
        """Best-effort read used for diagnostics; None on any failure."""
        try:
            async with self._client() as client:
                resp = await client.get(f"/reservations/{reservation_id}")
        except httpx.TransportError as exc:
            logger.warning("get_reservation %s failed: %s", reservation_id, exc)
            return None
        if resp.status_code != 200:
            logger.warning(
                "get_reservation %s returned %s: %s", reservation_id, resp.status_code, resp.text
            )
            return None
        try:
            data = loads(resp.content)
        except ValueError:
            return None
        return data if isinstance(data, dict) else None
