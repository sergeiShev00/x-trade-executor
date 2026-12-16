"""In-process end to end: decision.made message -> consumer -> reservation -> Alpaca -> reconciler
-> settlement -> GET /orders. AM and Alpaca are fakes behind httpx.MockTransport; DB is *_test.
"""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

from app.services.consumer import DecisionConsumer
from tests.fakes import FakeAccountManagement, FakeAlpaca, make_reconciler


def _message(**fields: object) -> AsyncMock:
    body = {
        "action": "buy",
        "ticker": "NVDA",
        "sell_percentage": 0,
        "reasoning": "strong news",
        "trigger": "conviction",
        "signal_refs": ["news-1"],
        "decided_at": (datetime.now(UTC) - timedelta(minutes=1)).isoformat(),
    }
    body.update(fields)
    msg = AsyncMock()
    msg.body = json.dumps(body).encode()
    return msg


async def test_buy_round_trip(sessions, api) -> None:
    am, alpaca = FakeAccountManagement(), FakeAlpaca()
    executor, reconciler = make_reconciler(sessions, am, alpaca)
    consumer = DecisionConsumer("amqp://unused/", executor)

    msg = _message(decision_id="e2e-buy-1")
    await consumer._handle(msg)
    msg.ack.assert_awaited_once()

    pending = (await api.get("/orders", params={"decision_key": "e2e-buy-1"})).json()["items"]
    assert pending[0]["status"] == "pending" and pending[0]["phase"] == "submitted"

    alpaca.fill(alpaca.only_order()["id"], "0.712345678", "140.37")
    await reconciler.run_once()

    [item] = (await api.get("/orders", params={"decision_key": "e2e-buy-1"})).json()["items"]
    assert item["status"] == "filled"
    assert item["phase"] == "settled"
    assert item["notional_usd"] == "100.00000000"
    assert item["filled_qty"] == "0.712345678"
    assert item["filled_avg_price"] == "140.37000000"
    assert item["filled_notional"] == "99.99196282"
    assert item["reservation_id"] in am.reservations
    assert am.reservations[item["reservation_id"]]["settlement"]["amount"] == "-99.99196282"


async def test_fractional_sell_round_trip(sessions, api) -> None:
    am, alpaca = FakeAccountManagement(), FakeAlpaca()
    alpaca.add_position("NVDA", "0.712345678")
    executor, reconciler = make_reconciler(sessions, am, alpaca)
    consumer = DecisionConsumer("amqp://unused/", executor)

    msg = _message(action="sell", sell_percentage=50, decision_id="e2e-sell-1")
    await consumer._handle(msg)
    msg.ack.assert_awaited_once()

    alpaca.fill(alpaca.only_order()["id"], "0.356172839", "155.5")
    await reconciler.run_once()

    [item] = (await api.get("/orders", params={"decision_key": "e2e-sell-1"})).json()["items"]
    assert item["status"] == "filled"
    assert item["qty"] == "0.356172839"
    assert item["reserved_qty"] == "0.356172839"
    # Credit = AM's filled_qty x avg price, not computed by the executor.
    assert item["filled_notional"] == "55.38487646"
    assert alpaca.submitted_bodies()[0]["qty"] == "0.356172839"


async def test_duplicate_delivery_creates_one_order(sessions, api) -> None:
    am, alpaca = FakeAccountManagement(), FakeAlpaca()
    executor, _ = make_reconciler(sessions, am, alpaca)
    consumer = DecisionConsumer("amqp://unused/", executor)

    first, second = _message(decision_id="dup"), _message(decision_id="dup")
    await consumer._handle(first)
    await consumer._handle(second)
    first.ack.assert_awaited_once()
    second.ack.assert_awaited_once()

    body = (await api.get("/orders", params={"decision_key": "dup"})).json()
    assert body["total"] == 1
    assert len(am.calls("reserve")) == 1
    assert len(alpaca.calls("submit")) == 1


async def test_stale_decision_round_trip(sessions, api) -> None:
    am, alpaca = FakeAccountManagement(), FakeAlpaca()
    executor, _ = make_reconciler(sessions, am, alpaca)
    msg = _message(
        decision_id="stale-1",
        decided_at=(datetime.now(UTC) - timedelta(hours=2)).isoformat(),
    )
    await DecisionConsumer("amqp://unused/", executor)._handle(msg)
    msg.ack.assert_awaited_once()
    [item] = (await api.get("/orders", params={"decision_key": "stale-1"})).json()["items"]
    assert (item["status"], item["failure_reason"], item["phase"]) == (
        "failed",
        "decision_stale",
        "closed",
    )
    assert am.requests == [] and alpaca.requests == []
