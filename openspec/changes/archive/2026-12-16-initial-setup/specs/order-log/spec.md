## Purpose

Persists every order attempt and its outcome to PostgreSQL and exposes a paginated read endpoint so operators can audit all executions.

## ADDED Requirements

### Requirement: Persist all order attempts
The system SHALL write an `Order` record to the database for every order attempt, regardless of outcome. Each record SHALL contain: `id`, `ticker`, `action`, `status`, `alpaca_order_id` (nullable), `notional_usd` (for buys) or `qty` (for sells), `sell_percentage` (for sells), `failure_reason` (nullable), `signal_refs`, `decided_at`, `created_at`, `updated_at`.

#### Scenario: Order record created before submission
- **WHEN** an order flow starts
- **THEN** an `Order` row with `status: pending` SHALL exist in the database before the Alpaca API call is made

#### Scenario: Order record updated after fill
- **WHEN** Alpaca confirms a fill
- **THEN** the `Order` row SHALL be updated to `status: filled` and `alpaca_order_id` SHALL be populated

#### Scenario: Order record updated after failure
- **WHEN** an order fails for any reason
- **THEN** the `Order` row SHALL be updated to `status: failed` and `failure_reason` SHALL describe the cause

### Requirement: GET /orders endpoint
The system SHALL expose `GET /orders` returning a paginated JSON list of order records sorted by `created_at` descending. Query params: `ticker` (optional string filter), `status` (optional: `pending`, `filled`, `failed`), `page` (default 1), `page_size` (default 20, max 100).

#### Scenario: List all orders
- **WHEN** `GET /orders` is called with no filters
- **THEN** the response SHALL be `200` with `{"items": [...], "total": N, "page": 1, "page_size": 20}`

#### Scenario: Filter by ticker
- **WHEN** `GET /orders?ticker=AAPL` is called
- **THEN** only orders with `ticker == "AAPL"` SHALL appear in the response

#### Scenario: Filter by status
- **WHEN** `GET /orders?status=failed` is called
- **THEN** only orders with `status == "failed"` SHALL appear in the response

#### Scenario: Page size exceeds maximum
- **WHEN** `GET /orders?page_size=200` is called
- **THEN** the response SHALL return at most 100 items and SHALL NOT return a 4xx error
