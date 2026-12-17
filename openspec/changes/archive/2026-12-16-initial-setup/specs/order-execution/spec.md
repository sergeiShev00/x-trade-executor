## Purpose

Places market orders on the Alpaca paper trading API and maps trade decisions to correctly sized buy or sell orders.

## ADDED Requirements

### Requirement: Buy-side order placement
For `buy` and `average_down` actions the system SHALL place a fractional market buy order on Alpaca using a fixed notional amount defined by `ORDER_NOTIONAL_USD` (env var, default `100`).

#### Scenario: Successful buy order
- **WHEN** the buy-side flow is triggered for a ticker and capital is available
- **THEN** a market order is submitted to Alpaca with `side: buy`, `type: market`, `notional: ORDER_NOTIONAL_USD`

#### Scenario: Alpaca rejects the order
- **WHEN** Alpaca returns a non-2xx response
- **THEN** the order SHALL be recorded with status `failed`, the error response body SHALL be logged, and capital SHALL NOT be deducted

### Requirement: Sell-side order placement
For `sell` actions the system SHALL query the current Alpaca position for the ticker, calculate `qty = floor(position_qty * sell_percentage / 100)`, and place a fractional market sell order for that quantity. If `qty` rounds to zero the order SHALL be skipped and logged as `failed` with reason `qty_zero`.

#### Scenario: Successful sell order
- **WHEN** the sell-side flow is triggered and the position has sufficient quantity
- **THEN** a market order is submitted to Alpaca with `side: sell`, `type: market`, the calculated `qty`

#### Scenario: Position not found on Alpaca
- **WHEN** Alpaca returns 404 for the position lookup
- **THEN** the order SHALL be recorded as `failed` with reason `no_position` and capital SHALL NOT be credited

#### Scenario: Calculated qty rounds to zero
- **WHEN** `floor(position_qty * sell_percentage / 100)` equals zero
- **THEN** no order is submitted; the order record is saved as `failed` with reason `qty_zero`

### Requirement: Order status lifecycle
Every order attempt SHALL be persisted before submission (`pending`) and updated to `filled` or `failed` after the Alpaca response is received. Status MUST NOT be left as `pending` indefinitely — a submission timeout of 10 seconds SHALL apply.

#### Scenario: Order fills successfully
- **WHEN** Alpaca accepts the order and returns a filled status
- **THEN** the order record status is updated to `filled`

#### Scenario: Submission times out
- **WHEN** the Alpaca API does not respond within 10 seconds
- **THEN** the order is recorded as `failed` with reason `timeout`
