"""Tests for DecisionConsumer message handling and retry logic."""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.consumer import DecisionConsumer


def _make_message(body: bytes) -> MagicMock:
    msg = AsyncMock()
    msg.body = body
    return msg


def _valid_body(action: str = "buy", sell_pct: int = 0) -> bytes:
    return json.dumps(
        {
            "action": action,
            "ticker": "AAPL",
            "sell_percentage": sell_pct,
            "decided_at": "2026-12-10T12:00:00+00:00",
            "signal_refs": ["ref-1"],
            "trigger": "conviction",
        }
    ).encode()


class TestHandleMessage:
    async def test_valid_buy_routes_to_execute_buy(self) -> None:
        consumer = DecisionConsumer("amqp://localhost/")
        msg = _make_message(_valid_body("buy"))

        with (
            patch("app.services.consumer.execute_buy", new_callable=AsyncMock) as mock_buy,
            patch("app.services.consumer.AsyncSessionLocal"),
        ):
            mock_buy.return_value = MagicMock(status="filled")
            await consumer._handle(msg)

        mock_buy.assert_awaited_once()
        msg.ack.assert_awaited_once()

    async def test_valid_average_down_routes_to_execute_buy(self) -> None:
        consumer = DecisionConsumer("amqp://localhost/")
        msg = _make_message(_valid_body("average_down"))

        with (
            patch("app.services.consumer.execute_buy", new_callable=AsyncMock) as mock_buy,
            patch("app.services.consumer.AsyncSessionLocal"),
        ):
            mock_buy.return_value = MagicMock(status="filled")
            await consumer._handle(msg)

        mock_buy.assert_awaited_once()

    async def test_valid_sell_routes_to_execute_sell(self) -> None:
        consumer = DecisionConsumer("amqp://localhost/")
        msg = _make_message(_valid_body("sell", sell_pct=50))

        with (
            patch("app.services.consumer.execute_sell", new_callable=AsyncMock) as mock_sell,
            patch("app.services.consumer.AsyncSessionLocal"),
        ):
            mock_sell.return_value = MagicMock(status="filled")
            await consumer._handle(msg)

        mock_sell.assert_awaited_once()
        msg.ack.assert_awaited_once()

    async def test_invalid_json_nacks_without_requeue(self) -> None:
        consumer = DecisionConsumer("amqp://localhost/")
        msg = _make_message(b"not json <<<")
        await consumer._handle(msg)
        msg.nack.assert_awaited_once_with(requeue=False)

    async def test_missing_field_nacks_without_requeue(self) -> None:
        consumer = DecisionConsumer("amqp://localhost/")
        body = json.dumps({"action": "buy", "ticker": "AAPL"}).encode()
        msg = _make_message(body)
        await consumer._handle(msg)
        msg.nack.assert_awaited_once_with(requeue=False)

    async def test_unknown_action_nacks_without_requeue(self) -> None:
        consumer = DecisionConsumer("amqp://localhost/")
        body = json.dumps(
            {
                "action": "hold",
                "ticker": "AAPL",
                "sell_percentage": 0,
                "decided_at": "2026-12-10T12:00:00+00:00",
                "signal_refs": [],
            }
        ).encode()
        msg = _make_message(body)
        await consumer._handle(msg)
        msg.nack.assert_awaited_once_with(requeue=False)


class TestConnectRetry:
    async def test_retries_and_raises_after_max_attempts(self) -> None:
        consumer = DecisionConsumer("amqp://localhost/")

        with (
            patch(
                "app.services.consumer.aio_pika.connect_robust",
                side_effect=Exception("connection refused"),
            ),
            patch("app.services.consumer.asyncio.sleep", new_callable=AsyncMock),
        ):
            with pytest.raises(RuntimeError, match="Failed to connect"):
                await consumer.connect()

    async def test_succeeds_on_second_attempt(self) -> None:
        consumer = DecisionConsumer("amqp://localhost/")
        conn = AsyncMock()
        channel = AsyncMock()
        exchange = AsyncMock()
        queue = AsyncMock()
        conn.channel.return_value = channel
        channel.declare_exchange.return_value = exchange
        channel.declare_queue.return_value = queue

        call_count = 0

        async def _connect_robust(url: str) -> AsyncMock:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise Exception("first attempt fails")
            return conn

        with (
            patch("app.services.consumer.aio_pika.connect_robust", side_effect=_connect_robust),
            patch("app.services.consumer.asyncio.sleep", new_callable=AsyncMock),
        ):
            await consumer.connect()

        assert call_count == 2
