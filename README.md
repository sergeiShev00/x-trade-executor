# x-trade-executor

Consumes `decision.made` events from x-news-ingest, executes them as Alpaca **paper** orders and records
the real broker outcome in x-account-management (AM) through the reservation → settlement contract
(`Trade_Bot/contracts/capital-api.md`, AD-014). Port `8003`.

## Flow

```
decision.made ──► consumer ──► order row (phase received, unique decision_key)
                                  │
                                  ├─ stale (> DECISION_MAX_AGE_MINUTES)? ──► closed / failed decision_stale
                                  ▼
               POST AM /api/v1/reservations (Idempotency-Key = order id)  ──► 409/503/422 ──► closed / failed
                                  │ 201 held
                                  ▼  phase reserved
          sell only: GET Alpaca /v2/positions/{t}; qty = min(reserved_qty, qty_available) (9 dp, no floor)
                                  ▼  phase submitting
               POST Alpaca /v2/orders (client_order_id = order id, time_in_force day)
                 ├─ accepted / new …        ──► phase submitted (message acked)
                 ├─ already terminal        ──► phase settling ──► settle inline
                 ├─ 4xx / 429 x4            ──► release reservation (filled_qty 0) ──► failed
                 └─ timeout / 5xx           ──► lookup by client_order_id (found → submitted, 404 → release)
                                  ▼
       order reconciler (every ORDER_POLL_SECONDS): GET Alpaca /v2/orders/{id}
                 terminal (filled / canceled / expired / rejected) ──► phase settling
                                  ▼
       POST AM /api/v1/reservations/{id}/settlement with the real fill ──► phase settled
```

The executor never computes capital amounts: AM books `filled_qty × avg_fill_price`.
`filled` / `partially_filled` / `canceled` come only from an Alpaca terminal status.

## Phases and statuses

| `phase` | Meaning |
|---|---|
| `received` | Row inserted for the decision, nothing external done |
| `reserved` | AM reservation held (`reservation_id`, `reserved_qty` for sells) |
| `submitting` | Alpaca order about to be / being submitted — outcome may be unknown |
| `submitted` | Alpaca accepted the order; the reconciler tracks it |
| `settling` | Broker outcome persisted; AM settlement pending (retried with backoff) |
| `settled` | AM settlement returned 200 (terminal) |
| `closed` | Ended before any reservation was held (terminal) |
| `reconciliation_required` | AM refused / never accepted the settlement — needs a human (terminal) |
| `legacy` | Rows created before `capital-api-integration` (terminal, never processed) |

Public `status`: `pending` (any non-terminal phase), `filled`, `partially_filled`, `canceled`, `failed`
(`failure_reason` explains: `decision_stale`, `exposure_cap_breached`, `insufficient_funds`,
`no_open_position`, `qty_too_small`, `price_unavailable`, `account_management_unavailable`,
`account_management_contract_error`, `broker_rejected`, `broker_unavailable`, `no_broker_position`,
`recovery_abandoned`, …).

## Retries and recovery

- AM reservation: transport error / 5xx (except `503 price_unavailable`) → 3 inline retries (0.5 / 1 / 2 s)
  with the same `Idempotency-Key` and body. A reservation possibly created by an exhausted call expires after
  AM's TTL (72 h).
- AM settlement: transport error / 5xx → retried by the reconciler with backoff
  `min(ORDER_POLL_SECONDS × 2^(n−1), 900 s)`, at most `SETTLEMENT_MAX_ATTEMPTS`; then
  `reconciliation_required`. Any 4xx → `reconciliation_required` immediately.
- Alpaca submission: transport error / 5xx are **ambiguous** → lookup by `client_order_id`, never a blind
  resubmit; 429 → 3 inline retries.
- Crash recovery: orders stuck in `received` / `reserved` / `submitting` longer than `RECOVERY_STALE_MINUTES`
  are abandoned (reservation released) or, if the Alpaca order exists, tracked normally. Recovery never
  places a new broker order.

## Queue topology

| Item | Value |
|---|---|
| Exchange | `decision.made` (fanout, durable) |
| Queue | `x-trade-executor.decision.made` — quorum, `x-delivery-limit: 5`, `x-dead-letter-exchange: decision.made.dlx` |
| DLX / DLQ | `decision.made.dlx` (fanout, durable) → `x-trade-executor.decision.made.dlq` (quorum) |
| Consumer | manual ack, `prefetch_count = 1` |

Invalid messages (bad JSON, missing / invalid fields, unknown action, fractional `sell_percentage`) are
nacked without requeue → DLQ. Unhandled errors (e.g. executor DB down) are requeued; after 5 deliveries
RabbitMQ dead-letters them. Decisions published while the executor is down wait in the durable queue.

## Configuration

| Env var | Default | Notes |
|---|---|---|
| `DATABASE_URL` | — | executor DB |
| `RABBITMQ_URL` | `amqp://guest:guest@localhost/` | |
| `ACCOUNT_MANAGEMENT_URL` | `http://localhost:8001` | AM base URL (the client adds `/api/v1`) |
| `ALPACA_API_KEY`, `ALPACA_SECRET_KEY`, `ALPACA_BASE_URL` | paper API | |
| `ORDER_NOTIONAL_USD` | `100` | decimal `>= 1`, at most 2 fractional digits, else startup fails |
| `DECISION_MAX_AGE_MINUTES` | `60` | stale decision guard |
| `ORDER_POLL_SECONDS` | `15` | reconciler tick |
| `SETTLEMENT_MAX_ATTEMPTS` | `20` | ≈ 3.6 h with the capped backoff |
| `RECOVERY_STALE_MINUTES` | `15` | crash recovery threshold |
| `RECONCILER_BATCH_SIZE` | `50` | orders per phase per tick |
| `TEST_DATABASE_URL` | — | tests only; DB name must end with `_test` |

Migrations run at container start (`alembic upgrade head` before uvicorn).

## Reconciliation procedure (`reconciliation_required`)

1. List them: `GET /orders?phase=reconciliation_required` (Bruno: *Orders Needing Reconciliation*).
2. Read `failure_reason`, `failure_detail` (AM response body) and the ERROR log line `reconciliation_required`
   (ticker, reservation id, Alpaca order id, fill data). `status` shows what really happened at the broker.
3. Compare with the broker (`GET /v2/orders/{alpaca_order_id}` on Alpaca) and AM
   (`GET /api/v1/reservations/{reservation_id}`):
   - `account_management_unavailable` — AM was down for all attempts: once AM is back, post the settlement
     manually with the stored fill values (same body → AM accepts or replays it).
   - `fill_exceeds_position` / `fill_exceeds_reservation` — AM's ledger does not match the broker for the
     ticker: correct the AM ledger, then settle or release the reservation.
   - `already_settled` / `reservation_not_found` — AM already holds a different outcome / no reservation:
     reconcile AM against the Alpaca order by hand.
4. The executor never retries a `reconciliation_required` order; it only records the outcome.

## Tests

```bash
# create the test DB once (shared stack Postgres)
docker exec trade-postgres psql -U postgres -c "CREATE DATABASE x_trade_executor_test"
TEST_DATABASE_URL=postgresql://postgres:postgres@localhost:5432/x_trade_executor_test uv run pytest
```

DB tests are skipped without `TEST_DATABASE_URL`; the suite refuses any database whose name does not end
with `_test`. Alpaca and AM are faked with `httpx.MockTransport` — tests never place real orders.

## Bruno

- `bruno/` contains the manual GUI collection (`rabbitmq/publish-decision-*.bru` publish a decision
  through the RabbitMQ management API and **place a real paper order** — run during market hours).
- `bruno/e2e/` contains the E2E scenarios, which run with the CLI only. They publish `decision.made`
  messages through the RabbitMQ management API and only cover deterministic paths that never place an
  Alpaca order (sell without AM position, stale decision, duplicate delivery, invalid message → DLQ).

Environments use Bruno's native `.bru` format. The Bruno CLI cannot read YAML environments.
Only the `*.bru.example` templates are committed. Copy them to create your local environments,
which are gitignored:

```bash
cp bruno/environments/dev.bru.example bruno/environments/dev.bru
cp bruno/e2e/environments/e2e.bru.example bruno/e2e/environments/e2e.bru
```

To run the E2E scenarios against a service running on `localhost:8003`:

```bash
cd bruno/e2e
bru run --env e2e
```
