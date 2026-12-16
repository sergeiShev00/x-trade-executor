## ADDED Requirements

### Requirement: Reserve capital before every broker order
Before placing any Alpaca order the system SHALL create a reservation in x-account-management with
`POST /api/v1/reservations`, header `Idempotency-Key` set to the order's `id`, and a body containing only the
fields of its side, all decimals as JSON strings:

- `buy` / `average_down`: `{"side": "buy", "ticker", "notional_usd": "<ORDER_NOTIONAL_USD>", "client_ref": "<order id>"}`
- `sell`: `{"side": "sell", "ticker", "sell_fraction": "<sell_percentage / 100>", "client_ref": "<order id>"}`

A `201`, or a `200` replay whose reservation `status` is `held`, SHALL store `reservation_id` (and `reserved_qty`
for sells) and move the order to phase `reserved`. No Alpaca call SHALL be made without a held reservation.

#### Scenario: Buy reservation created
- **WHEN** a `buy` decision for `NVDA` is processed and AM returns `201` with `id = R1`, `reserved_cash = "100.00000000"`
- **THEN** the order stores `reservation_id = R1`, phase `reserved`, and the Alpaca order is placed next

#### Scenario: Sell reservation stores the reserved quantity
- **WHEN** a `sell` decision with `sell_percentage = 50` is processed and AM returns `201` with `reserved_qty = "0.356172839"`
- **THEN** the request carried `sell_fraction = "0.5"` and no `notional_usd` field, and the order stores `reserved_qty = 0.356172839`

#### Scenario: Cap breached
- **WHEN** AM returns `409` with `detail.error = "exposure_cap_breached"`
- **THEN** no Alpaca order is placed and the order ends `status = failed`, `failure_reason = exposure_cap_breached`, phase `closed`

#### Scenario: Insufficient funds
- **WHEN** AM returns `409` with `detail.error = "insufficient_funds"`
- **THEN** the order ends `failed / insufficient_funds`, phase `closed`

#### Scenario: No position to sell in AM
- **WHEN** AM returns `409` with `detail.error` `no_open_position` or `qty_too_small` for a sell
- **THEN** the order ends `failed` with that code as `failure_reason`, phase `closed`

#### Scenario: Price unavailable in AM
- **WHEN** AM returns `503` with `detail.error = "price_unavailable"`
- **THEN** the call is not retried and the order ends `failed / price_unavailable`, phase `closed`

#### Scenario: Validation error from AM
- **WHEN** AM returns `422`
- **THEN** the order ends `failed / account_management_contract_error`, the response body is stored in `failure_detail`, and an ERROR is logged

### Requirement: Account-management reservation retry policy
Transport errors (any `httpx.TransportError`, including connection errors and timeouts) and `5xx` responses other
than `503 price_unavailable` on `POST /api/v1/reservations` SHALL be retried inline 3 times (after 0.5 s, 1 s and
2 s) with the same `Idempotency-Key` and the same body. If every attempt fails the order SHALL end
`failed / account_management_unavailable`, phase `closed`, and the message SHALL be acknowledged. A transport
error SHALL never propagate out of the client as an unhandled exception.

#### Scenario: Connection refused then success
- **WHEN** the first reservation attempt raises `httpx.ConnectError` and the second returns `201`
- **THEN** both attempts carry the same `Idempotency-Key` and the order proceeds with the reservation from the second attempt

#### Scenario: Timeout after AM committed
- **WHEN** the first attempt times out after AM stored the reservation and the retry returns `200` with header `Idempotent-Replayed: true` and `status = held`
- **THEN** the replayed reservation is used and only one reservation exists in AM

#### Scenario: AM unreachable
- **WHEN** all 4 attempts fail with transport errors or `500`
- **THEN** the order ends `failed / account_management_unavailable`, no Alpaca order is placed, and the message is acked

### Requirement: Settle the reservation with the real broker outcome
When the Alpaca order reaches a terminal status (`filled`, `canceled`, `expired`, `rejected`), or when the order was
never placed after a reservation was held, the system SHALL call
`POST /api/v1/reservations/{reservation_id}/settlement` with:

- `filled_qty`: Alpaca's cumulative `filled_qty` (string, ≤ 9 dp), `"0"` when nothing was filled or the order was not placed
- `avg_fill_price`: Alpaca's `filled_avg_price` rounded half-even to 8 dp (string), `null` when `filled_qty` is 0
- `broker`: `"alpaca"`
- `broker_order_id`: the Alpaca order id, `null` when not placed
- `broker_status`: the Alpaca terminal status, or `not_placed`
- `filled_at`: Alpaca `filled_at`, else the Alpaca order's `updated_at`, else the current time; UTC ISO 8601; `null` when `filled_qty` is 0

The settlement values SHALL be persisted on the order before the first attempt and every retry SHALL send the same
values. On `200` the order SHALL move to phase `settled`, store `filled_notional` = absolute value of the returned
`settlement.amount`, and set the final `status` (see order-log). The executor SHALL NOT compute capital amounts
itself; the ledger amount is AM's `filled_qty × avg_fill_price`.

#### Scenario: Full buy fill settled
- **WHEN** the Alpaca order for reservation R1 becomes `filled` with `filled_qty = "0.712345678"`, `filled_avg_price = "140.37"`
- **THEN** settlement is sent with `filled_qty = "0.712345678"`, `avg_fill_price = "140.37000000"`, `broker_status = "filled"`, and on AM's `200` with `amount = "-99.99196282"` the order stores `filled_notional = 99.99196282`, `status = filled`, phase `settled`

#### Scenario: Partial fill then canceled
- **WHEN** the Alpaca order ends `canceled` with `filled_qty = "0.3"`, `filled_avg_price = "150"`, `filled_at = null`, `updated_at = "2026-12-16T20:00:00Z"`
- **THEN** settlement is sent with `filled_qty = "0.3"`, `avg_fill_price = "150.00000000"`, `filled_at = "2026-12-16T20:00:00Z"`, `broker_status = "canceled"`, and the order ends `status = partially_filled`

#### Scenario: Zero fill releases the reservation
- **WHEN** the Alpaca order ends `expired` with `filled_qty = "0"`
- **THEN** settlement is sent with `filled_qty = "0"`, `avg_fill_price = null`, `filled_at = null`, and the order ends `status = canceled`

#### Scenario: Price with more than 8 decimals
- **WHEN** Alpaca reports `filled_avg_price = "140.123456789"`
- **THEN** settlement sends `avg_fill_price = "140.12345679"`

#### Scenario: Sell fill credits real proceeds
- **WHEN** a sell order fills `filled_qty = "1"` at `filled_avg_price = "155.5"`
- **THEN** settlement sends exactly those values and the executor does not compute or send any credit amount

### Requirement: Settlement retry policy
Transport errors and `5xx` responses on settlement SHALL NOT fail the order. The order SHALL stay in phase
`settling`, `settlement_attempts` SHALL be incremented, and the next attempt SHALL be scheduled after
`min(ORDER_POLL_SECONDS × 2^(attempts − 1), 900)` seconds. After `SETTLEMENT_MAX_ATTEMPTS` (default 20) failed
attempts the order SHALL move to phase `reconciliation_required` with `failure_reason =
account_management_unavailable` and an ERROR log `reconciliation_required`; no further attempts are made. A
`200` with header `Idempotent-Replayed: true` SHALL be treated as success.

#### Scenario: AM down during settlement
- **WHEN** the settlement call raises `httpx.ReadTimeout`
- **THEN** the order stays `settling` with `settlement_attempts = 1` and a later reconciler tick retries with the same body

#### Scenario: Replayed settlement
- **WHEN** a retry returns `200` with `Idempotent-Replayed: true`
- **THEN** the order moves to `settled` exactly as for a first-time `200`

#### Scenario: Attempts exhausted
- **WHEN** the 20th settlement attempt fails with a transport error
- **THEN** the order moves to `reconciliation_required` with `failure_reason = account_management_unavailable` and an ERROR is logged

### Requirement: Settlement conflicts require reconciliation
A `4xx` response to a settlement SHALL be treated as permanent and SHALL NOT be retried. The order SHALL move to
phase `reconciliation_required`, `failure_reason` SHALL be set to `detail.error` (`fill_exceeds_position`,
`fill_exceeds_reservation`, `already_settled`, `reservation_not_found`) or `account_management_contract_error`
for `422`, the response body SHALL be stored in `failure_detail`, and an ERROR log `reconciliation_required`
SHALL include ticker, reservation id, Alpaca order id and fill data. The order `status` SHALL still reflect the
broker outcome.

#### Scenario: Fill exceeds AM position
- **WHEN** a sell filled `filled_qty = "2"` and AM answers `409` with `detail.error = "fill_exceeds_position"`, `open_qty = "1.5"`
- **THEN** the order ends phase `reconciliation_required`, `status = filled`, `failure_reason = fill_exceeds_position`, and no further settlement attempt is made

#### Scenario: Already settled with a different body
- **WHEN** AM answers `409 already_settled`
- **THEN** the order ends `reconciliation_required / already_settled` and AM's stored reservation is fetched with `GET /api/v1/reservations/{id}` and logged (best effort)

#### Scenario: Unknown reservation
- **WHEN** AM answers `404 reservation_not_found`
- **THEN** the order ends `reconciliation_required / reservation_not_found`

## REMOVED Requirements

### Requirement: Portfolio cap check before buy
**Reason**: `GET /positions/{ticker}/cap-check` does not exist in x-account-management (audit F1). The binding cap
check is now part of the reservation (`409 exposure_cap_breached`).
**Migration**: Use "Reserve capital before every broker order".

### Requirement: Capital deduction after buy fill
**Reason**: `POST /positions/{ticker}/deduct` does not exist; the deduction used the configured notional instead
of the fill and was best-effort (audit F1, F8).
**Migration**: Use "Settle the reservation with the real broker outcome"; AM debits `filled_qty × avg_fill_price`.

### Requirement: Capital credit after sell fill
**Reason**: `POST /positions/{ticker}/credit` does not exist; the credit was `qty × notional / 100` (audit F1, F8).
**Migration**: Use "Settle the reservation with the real broker outcome"; AM credits the real sale proceeds.
