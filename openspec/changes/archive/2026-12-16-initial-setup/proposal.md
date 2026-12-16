## Why

x-news-ingest publishes `decision.made` events to RabbitMQ but nothing consumes them — without an executor the trading pipeline is a dead end. x-trade-executor closes that gap by turning decisions into real (paper) orders and keeping a full audit trail of every execution.

## What Changes

- New service `x-trade-executor` (port 8003) subscribes to the `decision.made` RabbitMQ exchange
- Receives `buy`, `sell`, `average_down` actions and routes them to Alpaca paper trading API
- Before every buy/average_down: checks portfolio cap with x-account-management; deducts capital after fill
- After every sell: credits capital back to x-account-management
- Persists every order attempt to PostgreSQL (`orders` table) with lifecycle status: `pending → filled | failed`
- Exposes `GET /health` and `GET /orders` (paginated, filterable by ticker and status)

## Capabilities

### New Capabilities

- `decision-consumer`: Subscribes to `decision.made` (fanout, durable), deserialises the event, and routes to the correct handler
- `order-execution`: Places market orders on Alpaca paper trading API; maps buy/average_down to buy-side orders and sell to sell-side orders using `sell_percentage` to calculate qty
- `order-log`: Persists every order attempt and its final status to the `orders` DB table; exposed via `GET /orders`
- `capital-sync`: Calls x-account-management synchronously to check cap before buys and to deduct/credit capital after fills

### Modified Capabilities

*(none — this is a new service)*

## Impact

- **New dependency on RabbitMQ**: consumes `decision.made` fanout exchange published by x-news-ingest
- **New dependency on Alpaca API**: requires `ALPACA_API_KEY` and `ALPACA_SECRET_KEY` env vars; paper trading base URL
- **New synchronous dependency on x-account-management** (port 8001): cap check and capital mutation calls are in the critical path of every order
- **New PostgreSQL database**: `x_trade_executor` — isolated, no shared schemas
