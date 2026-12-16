"""DecisionConsumer: queue topology, validation, ack / nack (aio-pika mocked)."""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import aio_pika
import pytest
from sqlalchemy.exc import OperationalError

from app.services.consumer import (
    DLQ_NAME,
    DLX_NAME,
    EXCHANGE_NAME,
    QUEUE_NAME,
    DecisionConsumer,
)
from app.services.decision import Decision
from app.services.order_executor import OrderExecutor


def _message(body: bytes) -> AsyncMock:
    msg = AsyncMock()
    msg.body = body
    return msg


def _body(**overrides: object) -> bytes:
    body = {
        "action": "buy",
        "ticker": "AAPL",
        "sell_percentage": 0,
        "decided_at": "2026-12-16T12:00:00+00:00",
        "signal_refs": ["ref-1"],
        "trigger": "conviction",
        "reasoning": "x",
    }
    body.update(overrides)
    return json.dumps(body).encode()


def _executor() -> AsyncMock:
    executor = AsyncMock(spec=OrderExecutor)
    executor.process_decision.return_value = MagicMock(id="o", phase="submitted", status="pending")
    return executor


class TestHandle:
    @pytest.mark.parametrize("action", ["buy", "average_down"])
    async def test_buy_routed_and_acked(self, action: str) -> None:
        executor = _executor()
        msg = _message(_body(action=action))
        await DecisionConsumer("amqp://x/", executor)._handle(msg)
        decision: Decision = executor.process_decision.await_args.args[0]
        assert decision.action == action
        assert decision.ticker == "AAPL"
        msg.ack.assert_awaited_once()
        msg.nack.assert_not_awaited()

    async def test_sell_routed_with_percentage(self) -> None:
        executor = _executor()
        msg = _message(_body(action="sell", sell_percentage=50))
        await DecisionConsumer("amqp://x/", executor)._handle(msg)
        decision: Decision = executor.process_decision.await_args.args[0]
        assert decision.sell_percentage == 50
        msg.ack.assert_awaited_once()

    @pytest.mark.parametrize(
        "raw",
        [
            b"not json <<<",
            b"\xff\xfe",
            json.dumps({"action": "buy", "ticker": "AAPL"}).encode(),
            _body(action="sell", sell_percentage=33.5),
            _body(action="hold"),
        ],
        ids=["malformed", "not-utf8", "missing-field", "fractional-pct", "unknown-action"],
    )
    async def test_invalid_dead_lettered(self, raw: bytes) -> None:
        executor = _executor()
        msg = _message(raw)
        await DecisionConsumer("amqp://x/", executor)._handle(msg)
        msg.nack.assert_awaited_once_with(requeue=False)
        msg.ack.assert_not_awaited()
        executor.process_decision.assert_not_awaited()

    async def test_db_error_requeues(self) -> None:
        executor = _executor()
        executor.process_decision.side_effect = OperationalError("insert", {}, Exception("down"))
        msg = _message(_body())
        await DecisionConsumer("amqp://x/", executor)._handle(msg)
        msg.nack.assert_awaited_once_with(requeue=True)
        msg.ack.assert_not_awaited()

    async def test_am_transport_error_is_acked(self) -> None:
        """AM transport errors are handled inside the flow: the executor returns normally."""
        executor = _executor()
        executor.process_decision.return_value = MagicMock(
            id="o", phase="closed", status="failed", failure_reason="account_management_unavailable"
        )
        msg = _message(_body())
        await DecisionConsumer("amqp://x/", executor)._handle(msg)
        msg.ack.assert_awaited_once()
        msg.nack.assert_not_awaited()


class TestTopology:
    async def test_declares_quorum_queue_dlx_and_dlq(self) -> None:
        connection = AsyncMock()
        channel = AsyncMock()
        connection.channel.return_value = channel
        exchange, dlx = AsyncMock(name="exchange"), AsyncMock(name="dlx")
        queue, dlq = AsyncMock(name="queue"), AsyncMock(name="dlq")
        channel.declare_exchange.side_effect = [exchange, dlx]
        channel.declare_queue.side_effect = [dlq, queue]

        consumer = DecisionConsumer("amqp://x/", _executor())
        with patch(
            "app.services.consumer.aio_pika.connect_robust", AsyncMock(return_value=connection)
        ):
            await consumer.connect()

        channel.set_qos.assert_awaited_once_with(prefetch_count=1)
        assert channel.declare_exchange.await_args_list[0].args == (
            EXCHANGE_NAME,
            aio_pika.ExchangeType.FANOUT,
        )
        assert channel.declare_exchange.await_args_list[0].kwargs == {"durable": True}
        assert channel.declare_exchange.await_args_list[1].args == (
            DLX_NAME,
            aio_pika.ExchangeType.FANOUT,
        )
        dlq_call, queue_call = channel.declare_queue.await_args_list
        assert dlq_call.args == (DLQ_NAME,)
        assert dlq_call.kwargs == {"durable": True, "arguments": {"x-queue-type": "quorum"}}
        assert queue_call.args == (QUEUE_NAME,)
        assert queue_call.kwargs == {
            "durable": True,
            "arguments": {
                "x-queue-type": "quorum",
                "x-delivery-limit": 5,
                "x-dead-letter-exchange": "decision.made.dlx",
            },
        }
        assert QUEUE_NAME == "x-trade-executor.decision.made"
        assert DLQ_NAME == "x-trade-executor.decision.made.dlq"
        dlq.bind.assert_awaited_once_with(dlx)
        queue.bind.assert_awaited_once_with(exchange)
        queue.consume.assert_awaited_once_with(consumer._handle, no_ack=False)


class TestConnectRetry:
    async def test_retries_and_raises_after_max_attempts(self) -> None:
        consumer = DecisionConsumer("amqp://x/", _executor())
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
        consumer = DecisionConsumer("amqp://x/", _executor())
        conn = AsyncMock()
        calls = 0

        async def _connect(url: str) -> AsyncMock:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise Exception("first attempt fails")
            return conn

        with (
            patch("app.services.consumer.aio_pika.connect_robust", side_effect=_connect),
            patch("app.services.consumer.asyncio.sleep", new_callable=AsyncMock),
        ):
            await consumer.connect()
        assert calls == 2
