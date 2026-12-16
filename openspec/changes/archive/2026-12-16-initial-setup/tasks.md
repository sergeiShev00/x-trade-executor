## 1. Config and Database

- [x] 1.1 Add `pydantic-settings` and `asyncpg` to dependencies; add `Settings` to `app/config.py` with fields: `app_port`, `database_url`, `rabbitmq_url`, `account_management_url`, `alpaca_api_key`, `alpaca_secret_key`, `alpaca_base_url`, `order_notional_usd` (default 100) — verify `Settings()` loads from `.env` without error
- [x] 1.2 Add async SQLAlchemy engine and `AsyncSessionLocal` to `app/database.py`; add `get_db` dependency — verify import succeeds
- [x] 1.3 Create `app/models/base.py` with `Base = DeclarativeBase()`; create `app/models/order.py` with `Order` model (fields from spec: id, ticker, action, status, alpaca_order_id, notional_usd, qty, sell_percentage, failure_reason, signal_refs, decided_at, created_at, updated_at) — verify model imports without error
- [x] 1.4 Create Alembic migration `0001_initial_setup.py` that creates the `orders` table — verify `alembic upgrade head` runs cleanly against a local PostgreSQL instance

## 2. Alpaca Client

- [x] 2.1 Create `app/services/alpaca_client.py` with `AlpacaClient(base_url, api_key, secret_key, transport=None)`: `async place_buy_order(ticker, notional)` and `async place_sell_order(ticker, qty)` using `httpx.AsyncClient` with 10s timeout; map Alpaca response to `{"order_id": str, "status": str}` — verify unit tests with mock transport: happy path returns order_id; non-2xx raises `AlpacaError`; timeout raises `AlpacaError`
- [x] 2.2 Add `async get_position(ticker)` to `AlpacaClient` returning `{"qty": float}`; return `None` on 404 — verify unit test: happy path returns qty; 404 returns None

## 3. Capital Client

- [x] 3.1 Create `app/services/capital_client.py` with `CapitalClient(base_url, transport=None)`: `async cap_check(ticker) -> bool` (returns `at_cap`), `async deduct(ticker, amount)`, `async credit(ticker, amount)` — all using `httpx.AsyncClient` with 5s timeout — verify unit tests: cap_check returns True when `at_cap=true`; deduct/credit return on 2xx; non-2xx or timeout raises `CapitalClientError`

## 4. Order Executor

- [x] 4.1 Create `app/services/order_executor.py` with `execute_buy(ticker, action, event, db)`: cap check → abort with `cap_reached` if at cap → insert `Order(pending)` → call `alpaca_client.place_buy_order` → update to `filled` + `alpaca_client_deduct` or `failed` + reason — verify unit tests covering: cap_reached path, Alpaca error path, successful fill + deduct
- [x] 4.2 Add `execute_sell(ticker, sell_percentage, event, db)` to `order_executor.py`: get Alpaca position → calculate qty → abort with `no_position` or `qty_zero` if needed → insert `Order(pending)` → call `alpaca_client.place_sell_order` → update to `filled` + credit or `failed` + reason — verify unit tests covering: no_position, qty_zero, successful fill + credit, Alpaca error
- [x] 4.3 Add duplicate detection: before submitting to Alpaca, check for an existing `Order` row with matching `(ticker, decided_at, action)` and `status=filled`; if found, ack and skip — verify unit test: duplicate event does not create a second Alpaca call

## 5. RabbitMQ Consumer

- [x] 5.1 Create `app/services/consumer.py` with `DecisionConsumer(rabbitmq_url)`: connects to `decision.made` fanout exchange, deserialises message JSON, validates required fields, routes to `execute_buy` or `execute_sell`, acks on success, nacks without requeue on validation error or unknown action — verify unit tests: valid buy message routes to execute_buy; missing field nacks; unknown action nacks
- [x] 5.2 Add startup retry with exponential backoff (max 5 attempts, starting 2s) to `DecisionConsumer.connect()` — verify unit test: connect retries on `aio_pika.AMQPConnectionError` and raises after max attempts

## 6. FastAPI App and Workers

- [x] 6.1 Create `app/workers.py` with `ConsumerWorker` that wraps `DecisionConsumer` in an `asyncio.Task`; expose `start()` and `stop()` — verify service starts and `/health` responds even when RabbitMQ is unreachable
- [x] 6.2 Update `app/main.py` lifespan to start `ConsumerWorker` and connect publisher; add `GET /health` returning `{"status": "ok"}` — verify `test_health.py` passes

## 7. Orders API

- [x] 7.1 Create `app/routes/orders.py` with `GET /orders`: query params `ticker`, `status`, `page` (default 1), `page_size` (default 20, max 100); return `{"items": [...], "total": N, "page": P, "page_size": S}` sorted by `created_at` desc — verify unit tests: no-filter returns all; ticker filter; status filter; page_size capped at 100
- [x] 7.2 Register the orders router in `app/main.py` — verify `GET /orders` returns 200 with empty list on fresh DB

## 8. Environment and Bruno

- [x] 8.1 Update `.env.example` with all new vars: `ALPACA_API_KEY`, `ALPACA_SECRET_KEY`, `ALPACA_BASE_URL` (paper trading URL), `ORDER_NOTIONAL_USD` — verify service starts cleanly from the example
- [x] 8.2 Add `bruno/orders.bru` for `GET {{baseUrl}}/orders` — verify request executes against a running local server
- [x] 8.3 Add `bruno/e2e/02-orders-empty.bru` asserting `res.status == 200` and `res.body.items` is an array — verify `bru run bruno/e2e/` exits 0
