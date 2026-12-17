# order-log Specification

## Purpose
Persists every order attempt and its outcome to PostgreSQL and exposes a paginated read endpoint so operators can audit all executions.

## Requirements

### Requirement: Persist all order attempts
The system SHALL write an `Order` record for every valid decision before any external call, regardless of outcome.
Each record SHALL contain: `id`, `decision_key` (unique), `ticker`, `action`, `status`, `phase`, `alpaca_order_id`
(nullable), `notional_usd` (buys), `qty` (sells: submitted quantity), `sell_percentage` (sells), `reservation_id`,
`reserved_qty`, `broker_status`, `filled_qty`, `filled_avg_price`, `filled_notional`, `filled_at`,
`failure_reason`, `failure_detail`, `settlement_attempts`, `signal_refs`, `decided_at`, `created_at`,
`updated_at` (all nullable unless stated otherwise). Money and price columns SHALL be `NUMERIC(18,8)` and quantity
columns `NUMERIC(20,9)`. `status` SHALL be one of `pending`, `filled`, `partially_filled`, `canceled`, `failed`
and SHALL be derived as follows: any non-terminal phase → `pending`; ended before a reservation was held →
`failed`; after a broker outcome → `filled` if the Alpaca status is `filled`, `partially_filled` if
`filled_qty > 0` otherwise, `canceled` if `filled_qty = 0` and the Alpaca status is `canceled` or `expired`,
`failed` if the order was rejected or never placed.

#### Scenario: Order record created before submission
- **WHEN** a valid decision is consumed
- **THEN** an `Order` row with `status: pending`, phase `received` and its `decision_key` exists before AM or Alpaca is called

#### Scenario: Order record updated after fill
- **WHEN** Alpaca reports the order `filled` and AM accepts the settlement
- **THEN** the row has `status: filled`, `alpaca_order_id`, `filled_qty`, `filled_avg_price`, `filled_notional`, `filled_at` populated

#### Scenario: Order record updated after failure
- **WHEN** an order fails for any reason
- **THEN** the row has `status: failed` and `failure_reason` describes the cause

#### Scenario: Accepted is not filled
- **WHEN** Alpaca has accepted the order but not yet filled it
- **THEN** the row has `status: pending`

### Requirement: GET /orders endpoint
The system SHALL expose `GET /orders` returning a paginated JSON list of order records sorted by `created_at`
descending. Query params: `ticker` (optional), `status` (optional: `pending`, `filled`, `partially_filled`,
`canceled`, `failed`), `phase` (optional), `decision_key` (optional, exact match), `page` (default 1),
`page_size` (default 20, max 100). Each item SHALL contain `id`, `decision_key`, `ticker`, `action`, `status`,
`phase`, `alpaca_order_id`, `notional_usd`, `qty`, `sell_percentage`, `reservation_id`, `reserved_qty`,
`broker_status`, `filled_qty`, `filled_avg_price`, `filled_notional`, `filled_at`, `failure_reason`,
`failure_detail`, `settlement_attempts`, `signal_refs`, `decided_at`, `created_at`, `updated_at`. Money, price and
quantity fields SHALL be JSON strings (or `null`); timestamps ISO 8601 UTC.

#### Scenario: List all orders
- **WHEN** `GET /orders` is called with no filters
- **THEN** the response is `200` with `{"items": [...], "total": N, "page": 1, "page_size": 20}`

#### Scenario: Decimals are strings
- **WHEN** an order with `notional_usd = 100` and `filled_qty = 0.712345678` is listed
- **THEN** the item contains `"notional_usd": "100.00000000"` and `"filled_qty": "0.712345678"`

#### Scenario: Filter by ticker
- **WHEN** `GET /orders?ticker=AAPL` is called
- **THEN** only orders with `ticker == "AAPL"` appear in the response

#### Scenario: Filter by status
- **WHEN** `GET /orders?status=partially_filled` is called
- **THEN** only orders with `status == "partially_filled"` appear in the response

#### Scenario: Filter by decision key
- **WHEN** `GET /orders?decision_key=K` is called
- **THEN** the response contains the single order for decision K, or an empty list

#### Scenario: Filter by phase
- **WHEN** `GET /orders?phase=reconciliation_required` is called
- **THEN** only orders needing reconciliation appear in the response

#### Scenario: Page size exceeds maximum
- **WHEN** `GET /orders?page_size=200` is called
- **THEN** the response returns at most 100 items and does not return a 4xx error
