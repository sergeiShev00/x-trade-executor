# decision-consumer Specification

## Purpose
Subscribes to the `decision.made` RabbitMQ exchange and routes incoming trade decisions to the appropriate handler based on the action field.

## Requirements

### Requirement: Subscribe to decision.made exchange
On startup the service SHALL declare the durable `decision.made` fanout exchange, the durable fanout dead-letter
exchange `decision.made.dlx`, the quorum queue `x-trade-executor.decision.made.dlq` bound to the DLX, and the
quorum queue `x-trade-executor.decision.made` (not exclusive, not auto-delete) with arguments
`x-delivery-limit: 5` and `x-dead-letter-exchange: decision.made.dlx`, bound to `decision.made`. It SHALL consume
with manual acknowledgement and `prefetch_count = 1`. Messages published while the service is stopped SHALL remain
in the queue and be processed after restart.

#### Scenario: Successful connection on startup
- **WHEN** the service starts and RabbitMQ is reachable
- **THEN** the queue `x-trade-executor.decision.made` exists as a quorum queue bound to `decision.made` with one consumer and prefetch 1

#### Scenario: Decision published during a restart
- **WHEN** a `decision.made` message is published while the executor is stopped
- **THEN** it is processed after the executor starts again

#### Scenario: RabbitMQ unavailable at startup
- **WHEN** RabbitMQ is not reachable at startup
- **THEN** the service SHALL log the error and retry with exponential backoff; the HTTP server and the order reconciler SHALL still start and `/health` SHALL respond

#### Scenario: Poison message
- **WHEN** processing a valid message raises an unhandled exception on every attempt (e.g. the executor database is down)
- **THEN** the message is requeued and, after 5 deliveries, dead-lettered to `x-trade-executor.decision.made.dlq` instead of looping forever

### Requirement: Deserialise and validate event payload
The consumer SHALL parse each message as JSON and validate: `action` is one of `buy`, `average_down`, `sell`;
`ticker` (upper-cased) matches `^[A-Z0-9.\-]{1,16}$`; `decided_at` is an ISO 8601 timestamp (naive values are
interpreted as UTC); `signal_refs` is present; `sell_percentage` is present and, for `sell`, an integer from 1 to
100; optional `decision_id`, when present, is a non-empty string of at most 100 characters. Invalid messages SHALL
be rejected without requeue (`nack(requeue=False)`), which routes them to the dead-letter queue, and an ERROR
SHALL be logged. No order SHALL be created for an invalid message.

#### Scenario: Valid event received
- **WHEN** a well-formed `decision.made` message arrives
- **THEN** the consumer routes it to the order-execution flow without error

#### Scenario: Malformed JSON received
- **WHEN** a message body cannot be parsed as JSON
- **THEN** the message is nacked without requeue, lands in `x-trade-executor.decision.made.dlq`, an ERROR is logged, and no order is created

#### Scenario: Missing required field
- **WHEN** a JSON message is missing `action` or `ticker`
- **THEN** the message is nacked without requeue and dead-lettered, and an ERROR is logged

#### Scenario: Fractional sell percentage
- **WHEN** a `sell` message has `sell_percentage = 33.5`
- **THEN** the message is dead-lettered and no order is created

### Requirement: Route by action
The consumer SHALL route events to the correct flow: `buy` and `average_down` to the buy-side flow; `sell` to the
sell-side flow. Unknown action values SHALL be dead-lettered.

#### Scenario: buy action routed correctly
- **WHEN** an event with `action: "buy"` arrives
- **THEN** the buy-side order-execution flow is triggered for that ticker

#### Scenario: sell action routed correctly
- **WHEN** an event with `action: "sell"` arrives
- **THEN** the sell-side order-execution flow is triggered with the event's `sell_percentage`

#### Scenario: Unknown action dead-lettered
- **WHEN** an event with an unrecognised action value arrives
- **THEN** the message is nacked without requeue, dead-lettered, and a warning is logged

### Requirement: Idempotent decision consumption
Each decision SHALL be identified by a `decision_key`: the event's `decision_id` when present, otherwise the
SHA-256 hex digest of `"<action>|<TICKER>|<decided_at normalized to UTC ISO 8601>"`. `decision_key` SHALL be
unique across orders. Processing a message SHALL first insert the order row with phase `received` unless a row
with the same `decision_key` exists, then continue from the row's stored phase. A redelivered or duplicated
decision SHALL never create a second order row, reservation or broker order.

#### Scenario: Duplicate delivery after completion
- **WHEN** a decision whose order is already in a terminal phase is delivered again
- **THEN** the message is acked and no AM or Alpaca call is made

#### Scenario: Redelivery after a crash mid-flight
- **WHEN** the executor crashed after the order reached phase `reserved` and the message is redelivered
- **THEN** processing resumes at the Alpaca submission with the stored reservation, without a second reservation

#### Scenario: Same timestamp, different decision ids
- **WHEN** two messages carry identical `action`, `ticker`, `decided_at` but different `decision_id`
- **THEN** two separate orders are created

#### Scenario: Hash key without decision id
- **WHEN** two messages without `decision_id` carry `decided_at` values `2026-12-16T14:00:00+01:00` and `2026-12-16T13:00:00Z` for the same action and ticker
- **THEN** they map to the same `decision_key` and only one order exists

### Requirement: Stale decision guard
If an order is in phase `received` and `now − decided_at` exceeds `DECISION_MAX_AGE_MINUTES` (default 60), the
system SHALL NOT reserve or trade; the order SHALL end `failed / decision_stale`, phase `closed`, and the message
SHALL be acked. Orders past phase `received` SHALL NOT be subject to this guard.

#### Scenario: Old decision
- **WHEN** a decision with `decided_at` two hours in the past arrives
- **THEN** the order ends `failed / decision_stale` and no AM or Alpaca call is made

### Requirement: Acknowledge only at a hand-off point
The consumer SHALL acknowledge a valid message only after its order reached phase `submitted`, a terminal phase,
or remained in phase `submitting` after an unresolved order lookup. Transport errors from AM or Alpaca SHALL be
handled inside the flow and SHALL NOT cause a requeue. Any other unhandled exception SHALL cause
`nack(requeue=True)`.

#### Scenario: AM unreachable does not requeue
- **WHEN** AM is unreachable for all reservation attempts
- **THEN** the order ends `failed / account_management_unavailable` and the message is acked, not requeued

#### Scenario: Executor database down
- **WHEN** inserting the order row raises a database connection error
- **THEN** the message is nacked with requeue
