# order-execution Specification

## Purpose
Places market orders on the Alpaca paper trading API and maps trade decisions to correctly sized buy or sell orders.

## Requirements

### Requirement: Buy-side order placement
For `buy` and `average_down` actions, after a held reservation exists, the system SHALL persist phase `submitting`
and then place a market buy order on Alpaca with `side: buy`, `type: market`, `time_in_force: day`,
`notional: ORDER_NOTIONAL_USD` as a decimal string, and `client_order_id` equal to the order's `id`.
`ORDER_NOTIONAL_USD` (env var, default `100`) SHALL be a decimal `>= 1` with at most 2 fractional digits; any
other value SHALL prevent startup.

#### Scenario: Successful buy order
- **WHEN** the buy-side flow runs for a ticker with a held reservation
- **THEN** a market order is submitted to Alpaca with `side: buy`, `type: market`, `notional: "100"` (string) and `client_order_id` = the order id, and the order stores `alpaca_order_id` and `broker_status`

#### Scenario: Alpaca rejects the order
- **WHEN** Alpaca returns a `4xx` other than `429`
- **THEN** the response status and full body are logged and stored in `failure_detail`, the reservation is released by a settlement with `filled_qty = "0"`, `broker_status = "rejected"`, and the order ends `failed / broker_rejected`

#### Scenario: Alpaca rate limit
- **WHEN** Alpaca returns `429` on order submission three retries in a row
- **THEN** the reservation is released with `broker_status = "not_placed"` and the order ends `failed / broker_unavailable`

#### Scenario: Invalid notional configuration
- **WHEN** `ORDER_NOTIONAL_USD = "0.5"` or `"100.123"`
- **THEN** the service fails to start with a configuration error

### Requirement: Sell-side order placement
For `sell` actions, after a held sell reservation with `reserved_qty` exists, the system SHALL query the Alpaca
position for the ticker and compute `qty = min(reserved_qty, qty_available)` as a Decimal truncated to 9
fractional digits (no rounding to whole shares). It SHALL place a market sell order with `qty` as a decimal string,
`time_in_force: day` and `client_order_id` equal to the order's `id`. If Alpaca has no position (`404`) or `qty`
is not positive, no order SHALL be placed, the reservation SHALL be released (`filled_qty "0"`,
`broker_status "not_placed"`), the order SHALL end `failed / no_broker_position`, and a WARNING
`ledger_broker_mismatch` SHALL be logged. If `reserved_qty` differs from `qty_available` but `qty > 0`, the order
SHALL proceed and the same WARNING SHALL be logged. If the position lookup fails transiently after 3 retries, the
reservation SHALL be released and the order SHALL end `failed / broker_unavailable`.

#### Scenario: Successful sell order
- **WHEN** `reserved_qty = 0.356172839` and Alpaca `qty_available = "0.712345678"`
- **THEN** a fractional market sell order is submitted with `qty: "0.356172839"`

#### Scenario: Calculated qty rounds to zero
- **WHEN** Alpaca returns the position with `qty_available = "0"`, so `min(reserved_qty, qty_available)` is not positive
- **THEN** no order is submitted, the reservation is released, the order ends `failed / no_broker_position`, and a WARNING `ledger_broker_mismatch` is logged

#### Scenario: Broker holds less than AM reserved
- **WHEN** `reserved_qty = 1.0` and Alpaca `qty_available = "0.8"`
- **THEN** a sell order is submitted with `qty: "0.8"` and a WARNING `ledger_broker_mismatch` is logged

#### Scenario: Position not found on Alpaca
- **WHEN** Alpaca returns `404` for the position lookup
- **THEN** no order is submitted, the reservation is released, and the order ends `failed / no_broker_position`

#### Scenario: Position lookup unavailable
- **WHEN** the position lookup raises transport errors on all 4 attempts
- **THEN** no order is submitted, the reservation is released, and the order ends `failed / broker_unavailable`

### Requirement: Order status lifecycle
Every decision SHALL have an order row before any external call. The order SHALL be marked `filled`,
`partially_filled` or `canceled` only on the basis of an Alpaca terminal order status (`filled`, `canceled`,
`expired`, `rejected`), never because Alpaca accepted the order. If the submission response already carries a
terminal status the order SHALL be settled immediately; otherwise it SHALL move to phase `submitted` with
`status = pending` and be tracked by the order reconciler.

#### Scenario: Order accepted but not yet filled
- **WHEN** Alpaca answers the submission with `201` and `status: "accepted"`
- **THEN** the order is phase `submitted`, `status = pending`, and no settlement is sent yet

#### Scenario: Order fills successfully
- **WHEN** the order reconciler sees Alpaca report a submitted order as `filled`
- **THEN** the settlement is sent and on success the order is `status = filled`

#### Scenario: Submission times out
- **WHEN** the Alpaca order submission times out
- **THEN** the order is NOT marked `failed` immediately; it is resolved by looking the order up by `client_order_id` (see "Ambiguous submission resolution")

#### Scenario: Order filled in the submission response
- **WHEN** Alpaca answers the submission with `status: "filled"`, `filled_qty`, `filled_avg_price`
- **THEN** the settlement is sent immediately and on success the order is `status = filled`

### Requirement: Ambiguous submission resolution
If the Alpaca order submission raises a transport error (including timeouts) or returns `5xx`, the system SHALL NOT
resubmit blindly. It SHALL look the order up with `GET /v2/orders:by_client_order_id?client_order_id=<order id>`
(retrying transport errors, `5xx` and `429` up to 3 times after 0.5 s, 1 s, 2 s). Found → treat as placed
(store `alpaca_order_id`, continue as a normal submission). `404` → treat as not placed: release the reservation
(`broker_status "not_placed"`) and end `failed / broker_unavailable`. Lookup still failing → leave the order in
phase `submitting`, acknowledge the message, and let crash recovery resolve it.

#### Scenario: Timeout but the order exists
- **WHEN** the submission times out and the lookup by `client_order_id` returns the order with `status: "new"`
- **THEN** the order stores that `alpaca_order_id`, moves to `submitted`, and exactly one Alpaca order exists

#### Scenario: Timeout and the order does not exist
- **WHEN** the submission times out and the lookup returns `404`
- **THEN** the reservation is released and the order ends `failed / broker_unavailable`

#### Scenario: Lookup unavailable
- **WHEN** the submission and all lookup attempts fail with transport errors
- **THEN** the order stays in phase `submitting`, the message is acked, and no settlement is sent yet

### Requirement: Decimal arithmetic for money and quantity
All money, price and quantity values SHALL be handled as Decimal from parsing to persistence; they SHALL NOT pass
through binary floating point. Requests to Alpaca and x-account-management SHALL send them as JSON strings.
Responses from both SHALL be parsed without converting numbers to float.

#### Scenario: Quantity keeps 9 decimals
- **WHEN** Alpaca reports `filled_qty = "0.712345678"`
- **THEN** the stored `filled_qty` and the settlement `filled_qty` are exactly `0.712345678`

#### Scenario: JSON number in an Alpaca response
- **WHEN** an Alpaca response contains a numeric (non-string) price `140.37`
- **THEN** it is parsed as `Decimal("140.37")`, not as a float
