## Purpose

Keeps x-account-management in sync with every order outcome by checking portfolio exposure before buys and mutating capital balances after fills.

## ADDED Requirements

### Requirement: Portfolio cap check before buy
Before placing any buy or average_down order the system SHALL call `GET /positions/{ticker}/cap-check` on x-account-management. If `at_cap` is `true` the order SHALL be aborted and recorded as `failed` with reason `cap_reached`.

#### Scenario: Position below cap — order proceeds
- **WHEN** x-account-management returns `{"at_cap": false}` for the ticker
- **THEN** the buy flow continues to order placement

#### Scenario: Position at cap — order aborted
- **WHEN** x-account-management returns `{"at_cap": true}` for the ticker
- **THEN** no order is submitted; the order record is saved as `failed` with reason `cap_reached`

#### Scenario: x-account-management unreachable
- **WHEN** the cap-check HTTP call times out or returns a 5xx error
- **THEN** the order SHALL be aborted and recorded as `failed` with reason `cap_check_unavailable`; the error SHALL be logged

### Requirement: Capital deduction after buy fill
After a buy or average_down order is confirmed as `filled` the system SHALL call `POST /positions/{ticker}/deduct` with the actual fill amount. If the deduct call fails the order status SHALL remain `filled` but the failure SHALL be logged as a reconciliation warning (capital sync is best-effort after fill).

#### Scenario: Successful deduction
- **WHEN** a buy order fills and the deduct call returns 2xx
- **THEN** the order record is updated to `filled` and no warning is logged

#### Scenario: Deduct call fails after fill
- **WHEN** a buy order fills but the deduct call returns non-2xx or times out
- **THEN** the order remains `filled`; a reconciliation warning is logged with ticker, amount, and alpaca_order_id

### Requirement: Capital credit after sell fill
After a sell order is confirmed as `filled` the system SHALL call `POST /positions/{ticker}/credit` with the fill amount. Failure handling follows the same best-effort pattern as deduction.

#### Scenario: Successful credit
- **WHEN** a sell order fills and the credit call returns 2xx
- **THEN** the order record is updated to `filled` and no warning is logged

#### Scenario: Credit call fails after fill
- **WHEN** a sell order fills but the credit call returns non-2xx or times out
- **THEN** the order remains `filled`; a reconciliation warning is logged with ticker, amount, and alpaca_order_id
