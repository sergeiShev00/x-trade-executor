## Context

See proposal.md — Why. The service runs alongside x-news-ingest, sharing the same RabbitMQ instance. It has no synchronous callers — all triggers arrive via RabbitMQ. x-account-management (port 8001) and Alpaca paper trading are the only outbound HTTP dependencies.

## Goals / Non-Goals

**Goals:**
- Reliable at-least-once processing of `decision.made` events
- Full order audit trail in PostgreSQL
- Clean separation of consumer, execution, and capital-sync concerns
- Testable without a live RabbitMQ or Alpaca connection

**Non-Goals:**
- Live (non-paper) trading — Alpaca paper trading only
- Order cancellation or modification after submission
- Position tracking (owned by x-account-management)
- Retry logic for failed orders (each decision event is processed once)

## Decisions

### 1. aio-pika for RabbitMQ, manual ack

**Decision:** Use `aio-pika` with `auto_ack=False`. Ack only after the order record is persisted and all downstream calls complete (or fail gracefully).

**Why:** Guarantees that a crash between receiving and persisting does not silently lose the event. The tradeoff is that a crash after Alpaca submission but before ack causes a duplicate — mitigated by writing the `Order` row as `pending` before the Alpaca call; on redelivery the duplicate is detected by `alpaca_order_id` already set.

**Alternative considered:** Auto-ack — simpler but loses events on crash.

### 2. Synchronous Alpaca HTTP via httpx

**Decision:** Use `httpx.AsyncClient` for Alpaca calls with a 10-second timeout. No async Alpaca SDK — the REST API is simple enough that a thin wrapper is cleaner.

**Why:** Keeps dependencies minimal; Alpaca's paper trading endpoint is stable and low-latency.

**Alternative considered:** `alpaca-trade-api` SDK — adds a dependency that bundles stream and data APIs we don't need.

### 3. Order record written before Alpaca call

**Decision:** INSERT the `Order` row with `status: pending` before calling Alpaca. Update to `filled` or `failed` after the response.

**Why:** Ensures every attempted order is visible in the audit log even if the process crashes mid-flight. Prevents silent data loss.

### 4. Capital sync is best-effort after fill

**Decision:** If the deduct/credit call to x-account-management fails after a confirmed Alpaca fill, log a reconciliation warning but do not roll back or retry the fill.

**Why:** Rolling back a filled order is impossible (Alpaca has already executed it). Retrying the capital sync indefinitely would require a saga or outbox pattern — over-engineered for the current scale. A monitoring alert on reconciliation warnings is sufficient.

**Alternative considered:** Outbox pattern — correct but significantly more complex; deferred until volume justifies it.

### 5. Module layout

```
app/
  config.py          — Settings (pydantic-settings)
  database.py        — async SQLAlchemy engine + session
  main.py            — FastAPI app + lifespan (connects consumer + publisher)
  models/
    order.py         — Order ORM model
  routes/
    orders.py        — GET /orders
  services/
    consumer.py      — aio-pika subscriber + message routing
    order_executor.py — buy/sell flow orchestration
    alpaca_client.py — thin httpx wrapper for Alpaca paper API
    capital_client.py — httpx wrapper for x-account-management
  workers.py         — background task startup (consumer loop)
```

## Risks / Trade-offs

**Duplicate order on redelivery** → Mitigated: check if an `Order` row with the same `(ticker, decided_at, action)` already exists in `filled` state before submitting to Alpaca. If found, ack and skip.

**Alpaca paper trading rate limits** → Low risk at current scale (one decision per news event). No throttling needed now.

**x-account-management cap-check in critical path** → If it's slow, order latency suffers. 5-second timeout applied; on timeout the order is aborted (safe default). Latency is acceptable given this is paper trading.

**sell_percentage precision loss** → `floor(qty * pct / 100)` can round to zero for small positions. The `qty_zero` failure path handles this explicitly.

## Migration Plan

1. Deploy x-account-management with `/positions/{ticker}/cap-check`, `/deduct`, `/credit` endpoints live
2. Run Alembic migration (`0001_initial_setup`) to create `orders` table
3. Set env vars: `ALPACA_API_KEY`, `ALPACA_SECRET_KEY`, `ALPACA_BASE_URL` (paper), `RABBITMQ_URL`, `DATABASE_URL`, `ACCOUNT_MANAGEMENT_URL`
4. Start service — consumer begins draining any queued `decision.made` messages

Rollback: stop the service; queued messages remain in RabbitMQ and will be reprocessed when the service restarts.
