import logging
from dataclasses import dataclass

import httpx

logger = logging.getLogger(__name__)

TIMEOUT = 10.0


class AlpacaError(Exception):
    pass


@dataclass
class OrderResult:
    order_id: str
    status: str


class AlpacaClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        secret_key: str,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._headers = {
            "APCA-API-KEY-ID": api_key,
            "APCA-API-SECRET-KEY": secret_key,
            "Content-Type": "application/json",
        }
        self._transport = transport

    def _client(self) -> httpx.AsyncClient:
        kwargs: dict = {"headers": self._headers, "timeout": TIMEOUT}
        if self._transport is not None:
            kwargs["transport"] = self._transport
        return httpx.AsyncClient(**kwargs)

    async def place_buy_order(self, ticker: str, notional: float) -> OrderResult:
        payload = {
            "symbol": ticker,
            "notional": str(notional),
            "side": "buy",
            "type": "market",
            "time_in_force": "day",
        }
        try:
            async with self._client() as client:
                resp = await client.post(f"{self._base_url}/v2/orders", json=payload)
        except httpx.TimeoutException as exc:
            raise AlpacaError("timeout") from exc

        if resp.status_code not in (200, 201):
            raise AlpacaError(f"alpaca returned {resp.status_code}: {resp.text}")

        data = resp.json()
        return OrderResult(order_id=data["id"], status=data.get("status", "accepted"))

    async def place_sell_order(self, ticker: str, qty: float) -> OrderResult:
        payload = {
            "symbol": ticker,
            "qty": str(qty),
            "side": "sell",
            "type": "market",
            "time_in_force": "day",
        }
        try:
            async with self._client() as client:
                resp = await client.post(f"{self._base_url}/v2/orders", json=payload)
        except httpx.TimeoutException as exc:
            raise AlpacaError("timeout") from exc

        if resp.status_code not in (200, 201):
            raise AlpacaError(f"alpaca returned {resp.status_code}: {resp.text}")

        data = resp.json()
        return OrderResult(order_id=data["id"], status=data.get("status", "accepted"))

    async def get_position(self, ticker: str) -> dict | None:
        """Return {"qty": float} for the ticker, or None if no open position."""
        try:
            async with self._client() as client:
                resp = await client.get(f"{self._base_url}/v2/positions/{ticker}")
        except httpx.TimeoutException as exc:
            raise AlpacaError("timeout") from exc

        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise AlpacaError(f"alpaca returned {resp.status_code}: {resp.text}")

        data = resp.json()
        return {"qty": float(data["qty"])}
