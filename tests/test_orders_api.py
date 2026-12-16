"""GET /orders against the *_test DB (real app, real session dependency)."""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.models.order import Order


async def _add(sessions, **fields) -> Order:
    now = datetime.now(UTC)
    values = {
        "id": uuid.uuid4(),
        "decision_key": f"k-{uuid.uuid4()}",
        "ticker": "AAPL",
        "action": "buy",
        "status": "pending",
        "phase": "received",
        "notional_usd": Decimal("100"),
        "signal_refs": ["ref-1"],
        "decided_at": now,
        "created_at": now,
        "updated_at": now,
    }
    values.update(fields)
    order = Order(**values)
    async with sessions() as session:
        async with session.begin():
            session.add(order)
    return order


async def test_empty(api) -> None:
    resp = await api.get("/orders")
    assert resp.status_code == 200
    assert resp.json() == {"items": [], "total": 0, "page": 1, "page_size": 20}


async def test_decimals_are_strings(api, sessions) -> None:
    await _add(
        sessions,
        phase="settled",
        status="filled",
        broker_status="filled",
        filled_qty=Decimal("0.712345678"),
        filled_avg_price=Decimal("140.37"),
        filled_notional=Decimal("99.99196282"),
        filled_at=datetime(2026, 12, 16, 14, 31, 5, tzinfo=UTC),
        reservation_id=uuid.uuid4(),
    )
    [item] = (await api.get("/orders")).json()["items"]
    assert item["notional_usd"] == "100.00000000"
    assert item["filled_qty"] == "0.712345678"
    assert item["filled_avg_price"] == "140.37000000"
    assert item["filled_notional"] == "99.99196282"
    assert item["qty"] is None
    assert item["filled_at"] == "2026-12-16T14:31:05+00:00"
    assert item["status"] == "filled"
    assert item["phase"] == "settled"
    for field in (
        "decision_key",
        "reservation_id",
        "reserved_qty",
        "broker_status",
        "failure_detail",
        "settlement_attempts",
        "updated_at",
    ):
        assert field in item


async def test_filters(api, sessions) -> None:
    target = await _add(sessions, decision_key="dk-1", ticker="NVDA")
    await _add(sessions, phase="reconciliation_required", status="filled", broker_status="filled")
    await _add(sessions, phase="settled", status="partially_filled", ticker="MSFT")

    body = (await api.get("/orders", params={"decision_key": "dk-1"})).json()
    assert body["total"] == 1 and body["items"][0]["id"] == str(target.id)

    body = (await api.get("/orders", params={"decision_key": "missing"})).json()
    assert body == {"items": [], "total": 0, "page": 1, "page_size": 20}

    body = (await api.get("/orders", params={"phase": "reconciliation_required"})).json()
    assert body["total"] == 1
    assert body["items"][0]["phase"] == "reconciliation_required"

    body = (await api.get("/orders", params={"status": "partially_filled"})).json()
    assert [i["ticker"] for i in body["items"]] == ["MSFT"]

    body = (await api.get("/orders", params={"ticker": "nvda"})).json()
    assert [i["ticker"] for i in body["items"]] == ["NVDA"]


async def test_sorted_newest_first_and_paginated(api, sessions) -> None:
    base = datetime.now(UTC)
    for i in range(3):
        await _add(sessions, decision_key=f"p-{i}", created_at=base + timedelta(seconds=i))
    body = (await api.get("/orders", params={"page_size": 2})).json()
    assert [i["decision_key"] for i in body["items"]] == ["p-2", "p-1"]
    assert body["total"] == 3
    body = (await api.get("/orders", params={"page": 2, "page_size": 2})).json()
    assert [i["decision_key"] for i in body["items"]] == ["p-0"]


async def test_page_size_capped(api) -> None:
    resp = await api.get("/orders", params={"page_size": 200})
    assert resp.status_code == 200
    assert resp.json()["page_size"] == 100
