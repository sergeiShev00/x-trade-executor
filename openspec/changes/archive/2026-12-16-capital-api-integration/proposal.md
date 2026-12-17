## Why

The audit behind `contracts/capital-api.md` (AD-014) showed that x-trade-executor cannot move money or positions
correctly today:

- **F1** — `CapitalClient` calls `GET /positions/{t}/cap-check`, `POST /positions/{t}/deduct|credit`, which never
  existed in x-account-management (AM). Every buy fails as `cap_check_unavailable`; deduct/credit would 404.
- **F7** — buys are notional (fractional shares) but sells `floor()` the quantity, so selling a fractional
  position always fails with `qty_zero`.
- **F8** — transport errors (`httpx.ConnectError`) are not caught (infinite requeue, no order row); the sell path
  loses the record when `get_position` fails; credit is computed as `qty * notional / 100`; deduct uses the
  configured notional instead of the fill; any 2xx from Alpaca (incl. `accepted`) is recorded as `filled`;
  money and quantity are `Float`; the exclusive, non-durable queue loses decisions during restarts.

AM has implemented and deployed its side (`trade-reservations`, PR #14, migration `0002_trade_reservations`).
The executor is the next step in the contract's merge order.

## What Changes

- **BREAKING (internal)**: replace the three non-existent AM calls with the reservation → settlement protocol:
  `POST /api/v1/reservations` (with `Idempotency-Key = orders.id`) before any broker order,
  `POST /api/v1/reservations/{id}/settlement` with the real Alpaca fill after a terminal broker status, and
  `GET /api/v1/reservations/{id}` for recovery.
- Alpaca orders carry `client_order_id = orders.id`; ambiguous submissions (timeout / connection error / 5xx) are
  resolved by looking the order up by `client_order_id`.
- New background **order reconciler**: polls Alpaca for submitted orders, settles terminal ones in AM, retries
  failed settlements with backoff, and recovers orders that were mid-flight when the process stopped.
- `orders` becomes a persisted state machine: new `decision_key` (UNIQUE) for idempotent consumption of
  `decision.made`, an internal `phase`, reservation / broker / fill columns; `filled` is set **only** from an
  Alpaca terminal status, never optimistically.
- Sells: quantity = `min(AM reserved_qty, Alpaca qty_available)`, fractional to 9 dp, no `floor()`.
- All money and quantity values are `Decimal` in code and `Numeric` in the DB (`Numeric(18,8)` money / price,
  `Numeric(20,9)` quantity). Alembic migration converts the existing `Float` columns.
- `httpx.TransportError` (covers connect errors and timeouts) is caught in both HTTP clients and mapped to a
  defined transient path per call; no transport error escapes the consumer.
- Consumer moves from an exclusive server-named queue to the durable quorum queue
  `x-trade-executor.decision.made` (`x-delivery-limit: 5`, DLX `decision.made.dlx` →
  `x-trade-executor.decision.made.dlq`), `prefetch_count = 1`, plus a stale-decision guard.
- Handles AM `409 fill_exceeds_position` / `fill_exceeds_reservation` / `already_settled` /
  `404 reservation_not_found` on settlement by flagging the order `reconciliation_required` (no endless retry).
- **Response shape change** of `GET /orders`: `notional_usd`, `qty` become decimal strings; new statuses
  `partially_filled`, `canceled`; additive fields (fill data, reservation id, phase, reconciliation flag);
  new optional `decision_key` query filter.

## Capabilities

### New Capabilities

- `order-reconciliation`: background polling of Alpaca order status, settlement retries, and crash recovery of
  orders left mid-flight.

### Modified Capabilities

- `capital-sync`: cap-check / deduct / credit replaced by reservation before the broker and settlement with the
  real fill after it; retry and idempotency rules for every AM call; settlement conflict handling.
- `order-execution`: `client_order_id`, ambiguous-submission resolution, fractional sells with
  `min(reserved, broker)` quantity, no optimistic `filled`, Decimal arithmetic.
- `decision-consumer`: durable quorum queue + DLQ, `prefetch = 1`, idempotent consumption by `decision_key`,
  stale-decision guard, ack only after the order reached a hand-off point.
- `order-log`: persisted state machine, Numeric columns, new statuses and fields on `GET /orders`.

## Impact

- **Code**: `app/services/capital_client.py` (rewritten), `app/services/alpaca_client.py`,
  `app/services/order_executor.py` (rewritten as a phase-driven state machine), `app/services/consumer.py`,
  new `app/services/order_reconciler.py`, `app/workers.py`, `app/models/order.py`, `app/routes/orders.py`,
  `app/config.py`.
- **DB**: Alembic migration `0002_capital_api_integration` on `orders` (Float → Numeric, new columns, UNIQUE
  `decision_key`, backfill of existing rows).
- **Broker topology**: new durable quorum queue, DLX and DLQ in the shared RabbitMQ. The old exclusive queue
  disappears with the old process. No x-shared-infra change.
- **Config**: new env vars (`DECISION_MAX_AGE_MINUTES`, `ORDER_POLL_SECONDS`, `SETTLEMENT_MAX_ATTEMPTS`,
  `RECOVERY_STALE_MINUTES`, …); `ORDER_NOTIONAL_USD` parsed as Decimal.
- **Downstream**: x-trade-dashboard reads `GET /orders`. Its `Order` type already expects `notional_usd` / `qty`
  as strings; the new statuses `partially_filled` / `canceled` are handled by the follow-up dashboard change
  `order-status-and-reserved-cash` (contract merge order step 4).
- **Dependency / merge order**: requires x-account-management `trade-reservations` (PR #14) merged and deployed —
  done 2026-12-16. Archiving this executor's `initial-setup` change (so the deltas here have main specs to apply
  to) is a separate follow-up and MUST happen before this change is archived.
- **Out of scope**: x-news-ingest `decision_id` field (contract section 6, separate change — the executor
  already supports it when present), dashboard changes, removal of AM legacy endpoints, order cancellation,
  live trading.
