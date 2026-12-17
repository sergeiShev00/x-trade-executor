## 0. Prerequisites

- [x] 0.1 Confirm x-account-management `trade-reservations` is deployed on the stack — verify: `curl -s -o /dev/null -w '%{http_code}' -X POST localhost:8001/api/v1/reservations -H 'Content-Type: application/json' -d '{}'` returns `422` (route exists, header missing)
- [x] 0.2 Create the test database `x_trade_executor_test` in the shared Postgres and add `TEST_DATABASE_URL` to `.env.example` — verify: `docker exec trade-postgres psql -U postgres -lqt` lists `x_trade_executor_test`

## 1. Config and data model

- [x] 1.1 `app/config.py`: `order_notional_usd: Decimal` (validator `>= 1`, ≤ 2 dp), `decision_max_age_minutes=60`, `order_poll_seconds=15`, `settlement_max_attempts=20`, `recovery_stale_minutes=15`, `reconciler_batch_size=50`, `test_database_url`; update `.env.example` — verify: unit test that `ORDER_NOTIONAL_USD=0.5` and `=100.123` raise a validation error and `=100` loads as `Decimal("100")`
- [x] 1.2 `app/models/order.py`: Numeric columns, new columns from design D13, `phase` / `status` constants, CHECK constraints, UNIQUE `decision_key`, tz-aware timestamp defaults — verify: `uv run --directory <repo> python -c "import app.models.order"` succeeds and no `Float` remains in the model
- [x] 1.3 Alembic migration `0002_capital_api_integration` (revises `0001`): add columns nullable → backfill existing rows (`decision_key = 'legacy:' || id`, `phase = 'legacy'`) → `SET NOT NULL` → UNIQUE / CHECK / index; `notional_usd`, `qty` Float → Numeric; downgrade reverses — verify: on a `pg_dump` copy of the stack DB restored into `x_trade_executor_test`: `alembic upgrade head`, `alembic downgrade 0001`, `alembic upgrade head` all succeed and the 146 legacy rows have `phase = legacy`
- [x] 1.4 DB test fixtures in `tests/conftest.py`: engine on `TEST_DATABASE_URL` (refuse any DB name not ending in `_test`), schema created per session, tables truncated per test; DB tests skip when `TEST_DATABASE_URL` is unset — verify: `uv run --directory <repo> pytest tests -q` passes with and without `TEST_DATABASE_URL`

## 2. Decimal helpers

- [x] 2.1 `app/services/decimals.py`: `money8` (HALF_EVEN 8 dp), `qty9` (ROUND_DOWN 9 dp), `to_str` (plain notation, no exponent), JSON parsing with `parse_float=Decimal` — verify: unit tests `money8(Decimal("140.123456789")) == Decimal("140.12345679")`, `qty9(Decimal("0.7123456789")) == Decimal("0.712345678")`, `to_str(Decimal("1E+2")) == "100"`

## 3. Capital client (x-account-management)

- [x] 3.1 Rewrite `app/services/capital_client.py`: `create_reservation(order_id, side, ticker, notional_usd | sell_fraction)`, `settle(reservation_id, SettlementBody)`, `get_reservation(reservation_id)`; base path `/api/v1`, `Idempotency-Key` header, side-specific fields only, decimals as strings, 10 s timeout; typed results (`Reserved`, `Rejected(code, detail)`, `Transient`, `ContractError`); catches `httpx.TransportError` — verify: unit tests with `httpx.MockTransport` for 201, 200 replay, each 409 code, 503 `price_unavailable`, 500, 422, `ConnectError`, `ReadTimeout`
- [x] 3.2 Reservation retry (3 retries, 0.5/1/2 s, same key and body) — verify: unit test with a transport failing twice then returning 201 asserts 3 requests with identical `Idempotency-Key` and body; test with 4 failures returns `Transient` (sleep patched)
- [x] 3.3 Settlement response mapping: 200 (incl. `Idempotent-Replayed`) → `Settled(amount)`; 409 / 404 / 422 → `SettlementConflict(code, body)`; 5xx / transport → `Transient` — verify: unit tests per case, incl. `fill_exceeds_position` and `amount "-99.99196282"` for `0.712345678 × 140.37`

## 4. Alpaca client

- [x] 4.1 `app/services/alpaca_client.py`: `submit_order(client_order_id, symbol, side, notional | qty)` with `time_in_force=day` and decimals as strings; `get_order(id)`; `get_order_by_client_id(client_order_id)`; `get_position(ticker)` returning `qty_available` as Decimal; results typed as `Placed(order)`, `Rejected(status, body)`, `Ambiguous`, `RateLimited`, `NotFound`, `Transient`; catches `httpx.TransportError`; logs full error bodies — verify: unit tests with `httpx.MockTransport` for each outcome incl. 5xx → `Ambiguous`, 429 → `RateLimited`, `ConnectError` → `Ambiguous` on submit / `Transient` on reads
- [x] 4.2 `AlpacaOrder` parsing: status, `filled_qty`, `filled_avg_price`, `filled_at`, `updated_at` as Decimal / aware datetimes; `is_terminal`; settlement mapping per design D6 (`filled_at` fallback chain, 8 dp price) — verify: unit tests for filled, canceled-with-partial-fill and null `filled_at`, expired with 0 fill, price with 9 dp

## 5. Order state machine (consumer path)

- [x] 5.1 `app/services/order_repo.py`: `insert_or_get(decision)` (`ON CONFLICT (decision_key) DO NOTHING`), `transition(id, expected_phase, new_phase, **fields)` as compare-and-set returning bool — verify: DB tests: second insert with same key returns the existing row; CAS with a wrong expected phase updates 0 rows
- [x] 5.2 `decision_key` computation (decision_id or sha256 of `action|TICKER|decided_at UTC iso`, naive → UTC) — verify: unit tests incl. `+01:00` vs `Z` equivalence and decision_id precedence
- [x] 5.3 Rewrite `app/services/order_executor.py` as `process_decision(decision)` resuming from the stored phase: stale guard, reserve, buy submit, sell position + `min(reserved_qty, qty_available)`, ambiguous-submission lookup, inline settlement for terminal responses, release paths (`not_placed` / `rejected`) — verify: DB tests with fake clients for: buy happy path to `submitted`; buy filled inline → `settled/filled`; each AM 409 → `closed`; 503 price_unavailable; AM unreachable → `account_management_unavailable`; Alpaca 4xx → release + `broker_rejected`; timeout + lookup found → `submitted`; timeout + lookup 404 → release; lookup unavailable → stays `submitting`; sell fractional qty; sell broker < reserved (warning); sell 404 position → `no_broker_position`; stale decision; redelivery in phase `reserved` places the order without a second reservation; duplicate of a terminal order makes no external call
- [x] 5.4 Status derivation (design D1 table) in one function — verify: parametrized unit test over all phase / broker_status / filled_qty combinations

## 6. Order reconciler

- [x] 6.1 `app/services/order_reconciler.py`: poll `submitted`, settle `settling` with backoff `min(poll × 2^(n−1), 900)` and max attempts, per-row error isolation, batch size — verify: DB tests: submitted → filled → settled; non-terminal stays; Alpaca error stays; settlement transient increments attempts and sets `next_settlement_at`; 20th failure → `reconciliation_required`; settlement 409 `fill_exceeds_position` → `reconciliation_required` with `status = filled`; `already_settled` triggers a `get_reservation` call; one row raising does not block another
- [x] 6.2 Crash recovery (design D8) for stale `received` / `reserved` / `submitting` rows; never submits an order — verify: DB tests for each phase incl. replay returning `200` held → released; fresh rows (< 15 min) untouched; the fake Alpaca client asserts `submit_order` is never called by recovery
- [x] 6.3 `app/workers.py`: `ReconcilerWorker` started in the lifespan before / independently of the consumer, cancelled on shutdown — verify: `tests/test_health.py` still passes with RabbitMQ unreachable and a test asserts the reconciler task is running

## 7. Consumer and queue topology

- [x] 7.1 `app/services/consumer.py`: declare `decision.made` (fanout, durable), `decision.made.dlx`, quorum DLQ, quorum queue with `x-delivery-limit: 5` + DLX, bind, `set_qos(prefetch_count=1)` — verify: unit test with mocked aio-pika asserts exact queue names and arguments; manual: RabbitMQ UI shows both quorum queues after start
- [x] 7.2 Payload validation (action enum, ticker pattern, ISO `decided_at`, integer `sell_percentage` 1–100 for sells, optional `decision_id`) → `nack(requeue=False)`; valid → `process_decision`; ack at hand-off; unhandled exception → `nack(requeue=True)` — verify: unit tests for malformed JSON, missing field, fractional `sell_percentage`, unknown action, DB error → requeue, AM transport error → ack

## 8. Orders API

- [x] 8.1 `app/routes/orders.py`: new fields, decimals as strings, timestamps UTC ISO, `phase` and `decision_key` filters — verify: tests: `notional_usd == "100.00000000"`, `filled_qty == "0.712345678"`, `decision_key` filter returns one item, `phase=reconciliation_required` filter, `page_size=200` capped to 100

## 9. Cleanup

- [x] 9.1 Remove the old `cap_check` / `deduct` / `credit` code, `_is_duplicate`, `math.floor` and every `float` money path; update existing tests accordingly — verify: `grep -rn "cap-check\|/deduct\|/credit\|float(" app/` returns nothing relevant and `uv run --directory <repo> pytest -q` passes
- [x] 9.2 `uv run --directory <repo> ruff check . && ruff format --check .` clean — verify: exit code 0

## 10. Tests (summary gate)

- [x] 10.1 Happy path end-to-end in-process: buy decision → reservation → Alpaca accepted → reconciler sees filled → settlement → `GET /orders` shows `filled` with string decimals; same for a fractional sell — verify: `uv run --directory <repo> pytest tests/test_flow_e2e.py -q` passes against `x_trade_executor_test`
- [x] 10.2 Key error cases covered (cap breach, AM down, Alpaca reject, ambiguous submit, `fill_exceeds_position`, crash recovery, duplicate delivery, stale decision) — verify: `uv run --directory <repo> pytest -q` passes; each case above maps to at least one named test

## 11. Bruno collection

- [x] 11.1 Update `bruno/orders.bru` (docs: new statuses / fields) and add `bruno/orders-by-decision-key.bru`, `bruno/orders-reconciliation-required.bru` (`?phase=reconciliation_required`) — verify: each request returns 200 against the local stack
- [x] 11.2 Add `bruno/rabbitmq/publish-decision-buy.bru` and `publish-decision-sell.bru` (RabbitMQ management API publish to `decision.made`, generated `decision_id`) for manual paper-order round trips; add `rabbitmqMgmtUrl`, `rabbitmqUser`, `rabbitmqPassword` to `bruno/environments/dev.bru.example` — verify: publishing a buy during market hours yields an order that reaches `filled` in `GET /orders?decision_key=…`

## 12. Bruno E2E

- [x] 12.1 Add RabbitMQ management vars to `bruno/e2e/environments/e2e.bru.example` — verify: file contains `rabbitmqMgmtUrl`, `rabbitmqUser`, `rabbitmqPassword`
- [x] 12.2 `bruno/e2e/03-decision-sell-no-position.bru`: publish a sell for a ticker AM has no position in (unique `decision_id`), wait, assert `GET /orders?decision_key=…` → `status failed`, `failure_reason no_open_position`, `phase closed` — verify: `bru run --env e2e` in `bruno/e2e` passes
- [x] 12.3 `bruno/e2e/04-decision-stale.bru`: `decided_at` 2 h ago → `failed / decision_stale` — verify: `bru run --env e2e` passes
- [x] 12.4 `bruno/e2e/05-decision-duplicate.bru`: publish the same `decision_id` twice → `total == 1` — verify: `bru run --env e2e` passes
- [x] 12.5 `bruno/e2e/06-decision-invalid-dlq.bru`: read DLQ depth via `GET /api/queues/%2F/x-trade-executor.decision.made.dlq`, publish malformed JSON, assert depth + 1 — verify: `bru run --env e2e` passes
- [x] 12.6 Update `02-orders-empty.bru` assertions to tolerate a non-empty stack DB (items is an array, decimals are strings or null) — verify: `bru run --env e2e` passes on the stack

## 13. Docs and deploy

- [x] 13.1 README: flow (reserve → submit → reconcile → settle), phases / statuses, env vars, queue topology, reconciliation procedure for `reconciliation_required` — verify: README sections present
- [x] 13.2 PR text states "Requires x-account-management PR #14 (trade-reservations) merged and deployed — done 2026-12-16"; after merge rebuild only `x-trade-executor` — verify: `/health` 200, `alembic current` = `0002`, RabbitMQ UI shows `x-trade-executor.decision.made` (quorum, 1 consumer), `bru run --env e2e` green
- [x] 13.3 (Verified 2026-12-16 on the local stack: migration 0001 -> 0002 applied at container start, `/health` 200, quorum queue with 1 consumer + quorum DLQ present, `bru run --env e2e` 17/17. Optional paper round trip not run.) Post-deploy verification on the stack (done by the user after merge): rebuild only `x-trade-executor`; `/health` 200; `alembic current` = `0002`; RabbitMQ UI shows `x-trade-executor.decision.made` (quorum, 1 consumer) and the DLQ; recreate local `bruno/e2e/environments/e2e.bru` from the template and run `bru run --env e2e`; optionally a market-hours paper round trip with `bruno/rabbitmq/publish-decision-buy.bru` (task 11.2 verify)

## Verification notes (2026-12-16, before merge)

- 1.3: migration verified on a `pg_dump` copy of the stack DB restored into `x_trade_executor_test`:
  upgrade → downgrade 0001 → upgrade all succeeded, 146 rows `phase = legacy`, `alembic check` clean.
- 7.1, 11.1, 12.x: verified against a local instance of this branch (port 8013) using the test DB, a
  temporary RabbitMQ vhost (deleted afterwards) and an unreachable Alpaca URL: queues declared as quorum
  with the expected arguments and one consumer; `bru run` E2E 17/17 green; manual order requests 200.
  Not run against the stack container (deploy happens after merge, 13.3).
- 11.2: the publish requests place real paper orders and create AM reservations, so they were not executed;
  the market-hours round trip is part of 13.3.
