import logging

import httpx

logger = logging.getLogger(__name__)

TIMEOUT = 5.0


class CapitalClientError(Exception):
    pass


class CapitalClient:
    def __init__(
        self,
        base_url: str,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._transport = transport

    def _client(self) -> httpx.AsyncClient:
        kwargs: dict = {"timeout": TIMEOUT}
        if self._transport is not None:
            kwargs["transport"] = self._transport
        return httpx.AsyncClient(**kwargs)

    async def cap_check(self, ticker: str) -> bool:
        """Return True if position is at the 10% portfolio cap."""
        try:
            async with self._client() as client:
                resp = await client.get(f"{self._base_url}/positions/{ticker}/cap-check")
        except httpx.TimeoutException as exc:
            raise CapitalClientError("timeout on cap-check") from exc

        if resp.status_code != 200:
            raise CapitalClientError(f"cap-check returned {resp.status_code}")

        return bool(resp.json().get("at_cap", False))

    async def deduct(self, ticker: str, amount: float) -> None:
        try:
            async with self._client() as client:
                resp = await client.post(
                    f"{self._base_url}/positions/{ticker}/deduct", json={"amount": amount}
                )
        except httpx.TimeoutException as exc:
            raise CapitalClientError("timeout on deduct") from exc

        if resp.status_code not in (200, 204):
            raise CapitalClientError(f"deduct returned {resp.status_code}")

    async def credit(self, ticker: str, amount: float) -> None:
        try:
            async with self._client() as client:
                resp = await client.post(
                    f"{self._base_url}/positions/{ticker}/credit", json={"amount": amount}
                )
        except httpx.TimeoutException as exc:
            raise CapitalClientError("timeout on credit") from exc

        if resp.status_code not in (200, 204):
            raise CapitalClientError(f"credit returned {resp.status_code}")
