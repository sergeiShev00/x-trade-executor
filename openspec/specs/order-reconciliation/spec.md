# order-reconciliation Specification

## Purpose
Drives every order that left the consumer to a terminal state: tracks Alpaca order status until a terminal outcome,
retries settlements in x-account-management, and recovers orders that were mid-flight when the process stopped.

## Requirements

### Requirement: Background order reconciler
The service SHALL run an order reconciler in the background, started with the application independently of
RabbitMQ availability. It SHALL run once at startup and then every `ORDER_POLL_SECONDS` (default 15). An error
while handling one order SHALL be logged and SHALL NOT stop the reconciler or the handling of other orders.

#### Scenario: Reconciler runs without RabbitMQ
- **WHEN** the service starts while RabbitMQ is unreachable
- **THEN** the reconciler still runs and settles orders that are already submitted

#### Scenario: One bad order does not block others
- **WHEN** handling order A raises an unexpected error and order B is ready to settle in the same tick
- **THEN** the error for A is logged and B is settled

### Requirement: Poll submitted orders
For each order in phase `submitted` the reconciler SHALL fetch the Alpaca order by `alpaca_order_id`. On a terminal
status (`filled`, `canceled`, `expired`, `rejected`) it SHALL persist the fill data (`filled_qty`,
`filled_avg_price`, `filled_at`, `broker_status`), move the order to phase `settling` and attempt the settlement.
On a non-terminal status (including `partially_filled`) or any error fetching the order it SHALL leave the order
unchanged until the next tick.

#### Scenario: Order fills between ticks
- **WHEN** an order in phase `submitted` is reported `filled` by Alpaca
- **THEN** the order is settled in AM and ends `status = filled`, phase `settled`

#### Scenario: Still partially filled
- **WHEN** Alpaca reports `partially_filled`
- **THEN** no settlement is sent and the order stays `submitted`

#### Scenario: Alpaca unreachable while polling
- **WHEN** fetching the Alpaca order raises a transport error
- **THEN** the order stays `submitted` and is polled again on the next tick

### Requirement: Retry pending settlements
For each order in phase `settling` whose next attempt time has passed, the reconciler SHALL attempt the settlement
following the capital-sync settlement retry policy, using the persisted settlement values.

#### Scenario: Settlement retried after AM recovers
- **WHEN** an order is `settling` with `settlement_attempts = 3` and AM is reachable again at the next scheduled attempt
- **THEN** the settlement succeeds and the order ends `settled`

### Requirement: Crash recovery of stalled orders
Orders in phase `received`, `reserved` or `submitting` whose `updated_at` is older than `RECOVERY_STALE_MINUTES`
(default 15) SHALL be recovered by the reconciler without ever placing a new broker order:

- `received`: replay the reservation request with the same `Idempotency-Key` and body; if a held reservation is
  returned, release it (settlement `filled_qty "0"`, `broker_status "not_placed"`); if AM rejects it, nothing is
  held. The order ends `failed / recovery_abandoned`.
- `reserved`: release the reservation; the order ends `failed / recovery_abandoned`.
- `submitting`: look the order up by `client_order_id`; found → store it and move to `submitted` (tracked
  normally); `404` → release the reservation and end `failed / recovery_abandoned`; transient error → retry on
  the next tick.

#### Scenario: Crash after reservation, message dead-lettered
- **GIVEN** an order in phase `reserved` not updated for 20 minutes
- **WHEN** the reconciler runs
- **THEN** the reservation is released in AM and the order ends `failed / recovery_abandoned`; no Alpaca order is placed

#### Scenario: Crash during submission, order exists at Alpaca
- **GIVEN** an order in phase `submitting` not updated for 20 minutes, and Alpaca has an order with its `client_order_id`
- **WHEN** the reconciler runs
- **THEN** the order moves to `submitted` with that `alpaca_order_id` and is settled once Alpaca reports a terminal status

#### Scenario: Crash during submission, order never reached Alpaca
- **GIVEN** an order in phase `submitting` not updated for 20 minutes, and the lookup returns `404`
- **WHEN** the reconciler runs
- **THEN** the reservation is released and the order ends `failed / recovery_abandoned`

#### Scenario: Crash before the reservation response was stored
- **GIVEN** an order in phase `received` not updated for 20 minutes, and AM holds a reservation created with its id as key
- **WHEN** the reconciler runs
- **THEN** the replay returns that reservation (`200`, `Idempotent-Replayed: true`), it is released, and the order ends `failed / recovery_abandoned`

#### Scenario: Fresh in-flight order is left alone
- **GIVEN** an order in phase `reserved` updated 1 minute ago
- **WHEN** the reconciler runs
- **THEN** the order is not touched

### Requirement: Safe concurrent transitions
Every phase transition SHALL only apply if the order is still in the expected phase; if another worker has already
moved the order, the transition SHALL be skipped without side effects. No database transaction SHALL stay open
across a call to Alpaca or x-account-management.

#### Scenario: Consumer and reconciler race
- **WHEN** the consumer moves an order from `submitting` to `submitted` while recovery tries to move the same order
- **THEN** only one transition is applied and the other worker stops processing that order
