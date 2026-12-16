## Context

Implements the x-trade-executor part of `contracts/capital-api.md` (v1, approved 2026-12-16) — section 4 and
audit findings F1, F7, F8 — and DECISIONS.md AD-014. x-account-management (AM) implemented its side in
`trade-reservations` (PR #14, deployed 2026-12-16). Where AM's deployed behaviour deviates from the contract
(AM `openspec/changes/archive/2026-12-16-trade-reservations/design.md`, "Contract gaps resolved here"), this
change targets **what AM actually implements** (see D14).

Current executor state (`initial-setup`, not yet archived):

- `CapitalClient` calls `/positions/{t}/cap-check|deduct|credit` — none exist. All 146 orders in the stack DB are
  `failed / cap_check_unavailable`.
- `execute_buy` / `execute_sell` mark `filled` on any Alpaca 2xx; sells `floor()` the qty; credit is
  `qty * notional / 100`; only `httpx.TimeoutException` is caught.
- `orders.notional_usd`, `orders.qty` are `Float`; duplicate detection is `(ticker, action, decided_at, filled)`.
- Consumer: `declare_queue(exclusive=True)` bound to the `decision.made` fanout exchange; `nack(requeue=True)` on
  any exception (infinite loop for a poison message); `nack(requeue=False)` drops the message (no DLX).
- Tests mock the DB session (`AsyncMock`); there is no `x_trade_executor_test` database yet.

## Goals / Non-Goals

**Goals**

- Every broker order is preceded by an AM reservation and followed by exactly one AM settlement carrying the real
  Alpaca fill.
- Idempotent end to end: a redelivered decision, a retried HTTP call or a restart never creates a second
  reservation, a second broker order or a second ledger entry.
- `filled` / `partially_filled` / `canceled` come only from an Alpaca terminal status.
- Orders in flight survive a process restart and are driven to a terminal phase.
- No `float` for money or quantity anywhere (code, DB, JSON).
- No decision lost during an executor restart; no poison message loops forever.

**Non-Goals**

- Cancelling or replacing broker orders (orders are `time_in_force=day`; Alpaca expires them).
- Automatic repair of `reconciliation_required` orders (flag + ERROR log; a human resolves them).
- Multiple executor replicas (single instance; see D9).
- x-news-ingest `decision_id` (separate change; supported here when present), dashboard changes, AM legacy
  endpoint removal, archiving `initial-setup` (separate follow-up, must precede archiving this change).
- Changing the RabbitMQ startup-connection behaviour (5 attempts with backoff, then consumer disabled) — the
  durable queue now keeps messages until the consumer is back.

## Decisions

### D1. Order state machine: internal `phase` + public `status`

**Decision:** Two columns. `phase` drives processing and recovery; `status` is the public outcome shown by
`GET /orders` and the dashboard.

| `phase` | Meaning | Terminal |
|---|---|---|
| `received` | Row inserted for the decision; nothing external done yet | no |
| `reserved` | AM reservation `held`; `reservation_id` (and `reserved_qty` for sells) stored | no |
| `submitting` | About to send the Alpaca order (persisted **before** the POST) — outcome may be unknown | no |
| `submitted` | Alpaca accepted the order; `alpaca_order_id` stored; reconciler tracks it | no |
| `settling` | Broker outcome final and persisted (`filled_qty`, `filled_avg_price`, `filled_at`, `broker_status`); AM settlement pending | no |
| `settled` | AM settlement returned `200` | yes |
| `closed` | Ended before any reservation was held (stale decision, AM rejection, AM unavailable) | yes |
| `reconciliation_required` | AM refused or never accepted a settlement for a known broker outcome; needs a human | yes |
| `legacy` | Rows created before this change (backfill only; never processed) | yes |

Transitions:

```
received ──► closed                       stale decision, AM 409/422/503, AM unreachable after retries
received ──► reserved                     AM 201 (or 200 replay with status held)
reserved ──► submitting                   sell: after broker qty is known; buy: immediately
reserved ──► settling                     sell: no / zero Alpaca position, or Alpaca unreachable → release (filled 0)
submitting ► submitted                    Alpaca 2xx (non-terminal status) or lookup by client_order_id found it
submitting ► settling                     Alpaca 2xx already terminal, Alpaca definitive 4xx (rejected),
                                          lookup 404 (not_placed)
submitted ─► settling                     reconciler sees filled / canceled / expired / rejected
settling ──► settled                      AM settlement 200
settling ──► reconciliation_required      AM 409 / 404 / 422 on settlement, or SETTLEMENT_MAX_ATTEMPTS exhausted
{received, reserved, submitting} ► (recovery, D8)
```

`status` mapping:

| Situation | `status` |
|---|---|
| any non-terminal phase | `pending` |
| `closed` | `failed` (+ `failure_reason`) |
| `settled` / `reconciliation_required`, broker `filled` | `filled` |
| same, `filled_qty > 0` and broker status not `filled` | `partially_filled` |
| same, `filled_qty = 0`, broker `canceled` / `expired` | `canceled` |
| same, `filled_qty = 0`, broker `rejected` / `not_placed` | `failed` (+ `failure_reason`) |

A buy is notional, so "fully filled" is defined by the Alpaca status `filled`, not by comparing quantities.

**Why:** the contract requires resuming from the stored step; a single `status` column cannot express "Alpaca
filled, AM not yet settled" without breaking the rule that `filled` follows the settled ledger. Keeping `status`
broker-truthful for `reconciliation_required` rows shows the operator what actually happened at the broker.

**Alternative considered:** one combined status enum (`reserved`, `submitted`, …) exposed publicly — leaks
internals to the dashboard and breaks its status union on every internal change.

### D2. Decision identity and idempotent consumption

**Decision:** `decision_key` = `decision.made.decision_id` when present (non-empty string, ≤ 100 chars), else
`sha256("<action>|<TICKER>|<decided_at as UTC isoformat>")` hex. A naive `decided_at` is interpreted as UTC.
First DB action for each message: `INSERT … ON CONFLICT (decision_key) DO NOTHING`, commit, then load the row and
continue from its `phase`. A row already in a terminal phase → ack, nothing else. `orders.id` (UUID, generated at
insert) is used as AM `Idempotency-Key`, AM `client_ref` and Alpaca `client_order_id`.

**Why:** contract 4.1. One UUID per decision makes every external call idempotent with the same key.

**Alternative considered:** the old `(ticker, action, decided_at, status=filled)` check — races, ignores
non-filled rows, and re-buys after a failed attempt.

### D3. Phase transitions are compare-and-set

**Decision:** every transition is `UPDATE orders SET phase=:new, … WHERE id=:id AND phase=:expected` in its own
short transaction. Zero rows updated → another worker advanced the row; the current worker reloads and stops.
No DB transaction or row lock is held across an HTTP call.

**Why:** consumer and reconciler run in the same process and may touch the same row during recovery; CAS is enough
for a single instance and never blocks on network I/O.

**Alternative considered:** `SELECT … FOR UPDATE` around each step — holds a DB lock for up to the HTTP timeout.

### D4. Call sequence

Buy / `average_down`:

1. Insert / load row (D2). Stale guard: `phase=received` and `now − decided_at > DECISION_MAX_AGE_MINUTES` (60)
   → `closed / failed / decision_stale`, ack.
2. `POST /api/v1/reservations` `{"side":"buy","ticker","notional_usd":"<ORDER_NOTIONAL_USD>","client_ref":"<orders.id>"}`,
   header `Idempotency-Key: <orders.id>` → `reserved`.
3. `submitting`, then `POST /v2/orders` `{"symbol","notional":"<ORDER_NOTIONAL_USD>","side":"buy","type":"market",
   "time_in_force":"day","client_order_id":"<orders.id>"}`.
4. Response non-terminal (`new`, `accepted`, `pending_new`, `partially_filled`, …) → `submitted`, ack.
   Response terminal → `settling` and settle inline.
5. Reconciler (D7) polls → terminal → `settling` → `POST /api/v1/reservations/{id}/settlement` → `settled`.

Sell:

1. As buy step 1.
2. `POST /api/v1/reservations` `{"side":"sell","ticker","sell_fraction":"<sell_percentage/100>","client_ref"}` →
   `reserved`, store `reserved_qty`.
3. `GET /v2/positions/{ticker}`; `qty = min(reserved_qty, qty_available)` quantized `ROUND_DOWN` to 9 dp.
   `404` or `qty <= 0` → release (settle `filled_qty "0"`, `broker_status "not_placed"`), `failed /
   no_broker_position`, WARNING `ledger_broker_mismatch`. If `reserved_qty != qty_available` (but `qty > 0`) →
   WARNING `ledger_broker_mismatch`, continue.
4. `submitting`, `POST /v2/orders` with `"qty":"<qty>"` (string, no `floor`), `client_order_id`; then as buy 4–5.
   Credit = AM settlement of the real `filled_qty × filled_avg_price`.

Messages are acked once the row reaches `submitted` or a terminal phase, or stays in `submitting` with an
unresolved lookup (recovery owns it, D8).

**Why:** contract 4.2 / 4.3. `qty_available` (not `qty`) excludes shares already held by another open sell
order, so the executor never sends a sell Alpaca would reject for insufficient qty.

**Alternative considered:** Alpaca `qty` — a concurrent open sell would make the second order fail at the broker.

### D5. Retry and idempotency per call

All HTTP clients catch `httpx.TransportError` (superclass of `ConnectError`, `ReadError`, all
`TimeoutException`s) and map it to the transient path. No transport error escapes to the consumer.

| Call | Transient = | Retry | Idempotency | Exhausted / permanent |
|---|---|---|---|---|
| AM `POST /reservations` | transport error, `5xx` except `503 price_unavailable` | inline 3 retries, 0.5 / 1 / 2 s | same `Idempotency-Key` + same body (AM replays `200` + `Idempotent-Replayed`) | exhausted → `closed / account_management_unavailable`; `409 <code>` → `closed / <code>`; `503 price_unavailable` → `closed / price_unavailable`; `422` → `closed / account_management_contract_error` (ERROR, body in `failure_detail`) |
| AM `POST /reservations/{id}/settlement` | transport error, any `5xx` | reconciler, backoff `min(ORDER_POLL_SECONDS × 2^(n−1), 900 s)`, max `SETTLEMENT_MAX_ATTEMPTS` (20 ≈ 3.6 h) | natural key = reservation id; body rebuilt from persisted columns so retries are byte-equivalent (AM replays `200`) | exhausted → `reconciliation_required / account_management_unavailable`; `409` / `404` / `422` → `reconciliation_required / <detail.error>` (D10) |
| Alpaca `POST /v2/orders` | transport error or `5xx` = **ambiguous**; `429` = not processed | ambiguous → lookup (next row); `429` → inline 3 retries 0.5 / 1 / 2 s with the same `client_order_id` | `client_order_id = orders.id` | other `4xx` → settle `0` / `rejected`, `failed / broker_rejected`, status + full body logged and stored in `failure_detail`; `429` exhausted → settle `0` / `not_placed`, `failed / broker_unavailable` |
| Alpaca `GET /v2/orders:by_client_order_id` | transport error, `5xx`, `429` | inline 3 retries 0.5 / 1 / 2 s | read | found → `submitted` (or `settling` if terminal); `404` → settle `0` / `not_placed`, `failed / broker_unavailable`; exhausted → stay `submitting`, ack; recovery resolves it (D8) |
| Alpaca `GET /v2/positions/{t}` | transport error, `5xx`, `429` | inline 3 retries 0.5 / 1 / 2 s | read | `404` → `no_broker_position`; exhausted → settle `0` / `not_placed`, `failed / broker_unavailable` |
| Alpaca `GET /v2/orders/{id}` (reconciler) | any error | next reconciler tick; no counter | read | — |

Timeouts: AM client 10 s total (AM may fetch Alpaca prices inside its ledger lock, 5 s client timeout there);
Alpaca client 10 s (unchanged).

An exhausted reservation call may still have created a held reservation in AM (timeout after commit — AM commits
before responding, AM D10). That hold is not released by the executor; it expires after AM's TTL (72 h) as
accepted by the contract (4.2 step 1).

**Why:** contract 1.1 / 4.2; reservation replay with the same key is safe because AM stores the hash and
rejections are re-evaluated. Settlement must never be dropped (a fill is a fact), so it is retried in the
background rather than inline.

**Alternative considered:** retrying the Alpaca `POST` blindly on timeout — relies on Alpaca's duplicate
`client_order_id` rejection as the only safety net and turns that rejection into a misleading `broker_rejected`.

### D6. Mapping an Alpaca order to a settlement body

- `filled_qty` = Alpaca `filled_qty` as `Decimal`; more than 9 dp → `ROUND_DOWN` to 9 dp + WARNING (never
  observed; AM rejects > 9 dp with `422`).
- `avg_fill_price` = Alpaca `filled_avg_price` quantized to 8 dp `ROUND_HALF_EVEN` (AM rejects > 8 dp); `null`
  when `filled_qty = 0`.
- `filled_at` = Alpaca `filled_at`, else the order's `updated_at`, else `now()` (UTC) — AM requires `filled_at`
  when `filled_qty > 0`, and Alpaca leaves `filled_at` null for a partially filled order that was then
  canceled / expired.
- `broker_status` = Alpaca status (`filled`, `canceled`, `expired`, `rejected`) or `not_placed`; `broker` =
  `"alpaca"` always sent explicitly; `broker_order_id` = Alpaca `id` or `null`.
- These values are written to the row on the transition to `settling`; every settlement attempt rebuilds the
  body from the row, so the AM `settlement_hash` is identical across retries.
- On success the row stores `filled_notional = |settlement.amount|` as returned by AM.

Alpaca terminal statuses: `filled`, `canceled`, `expired`, `rejected`. Everything else (`new`, `accepted`,
`pending_new`, `partially_filled`, `done_for_day`, `pending_cancel`, `replaced`, `stopped`, `suspended`,
`calculated`, …) is non-terminal; `replaced` additionally logs a WARNING (the executor never replaces orders).

**Why:** AM field limits (D14) and settlement idempotency.

### D7. Order reconciler (background task)

**Decision:** one asyncio task `OrderReconciler`, started in the FastAPI lifespan independently of RabbitMQ
(starts even when the consumer is disabled). It runs once at startup, then every `ORDER_POLL_SECONDS` (15):

1. **Poll:** rows with `phase=submitted` → `GET /v2/orders/{alpaca_order_id}`; terminal → `settling` (D6) →
   settle.
2. **Settle:** rows with `phase=settling` and `next_settlement_at <= now` (or null) → settlement call;
   transient failure → `settlement_attempts += 1`, `next_settlement_at` per D5 backoff.
3. **Recover:** D8.

Each row is processed independently; an error on one row is logged and does not stop the loop. Rows are
processed oldest `updated_at` first, at most `RECONCILER_BATCH_SIZE` (50) per phase per tick.

**Why:** contract 4.2 step 3 ("background poller"). A single loop keeps one place for all retries.

**Alternative considered:** Alpaca trade-update websocket stream — lower latency, but needs reconnect/replay
logic and still requires polling as a fallback after restarts; over-engineered at this volume.

### D8. Crash recovery

The durable queue redelivers an unacked message after a restart, and processing resumes from the stored phase
(D2). Recovery covers rows whose message will **not** come back (acked with an unresolved lookup, or
dead-lettered after the delivery limit): rows in `received`, `reserved` or `submitting` whose `updated_at` is
older than `RECOVERY_STALE_MINUTES` (15).

| Stale phase | Recovery action | Result |
|---|---|---|
| `received` | Replay `POST /reservations` with the same key and body. `201` / `200` (held) → release it (settle `0` / `not_placed`). `409` / `503` → nothing held. | `settled` or `closed`, `failed / recovery_abandoned` |
| `reserved` | Release the reservation (settle `0` / `not_placed`). | `settled`, `failed / recovery_abandoned` |
| `submitting` | Lookup by `client_order_id`. Found → `submitted` (normal tracking; the order lives on). `404` → release, `failed / recovery_abandoned`. Transient → retry next tick. | `submitted` or `settled` |
| `submitted`, `settling` | Already owned by the reconciler (D7). | — |

Recovery **never places a new broker order**: a decision that stalled for 15+ minutes is abandoned, not executed
late.

**Why:** guarantees no reservation stays held and no broker order is left untracked after a crash, without
re-trading stale news.

**Alternative considered:** resume the full flow from the stored phase in the reconciler — could place an order
up to `DECISION_MAX_AGE_MINUTES` late and duplicates the consumer logic.

### D9. Concurrency

Single executor instance, `prefetch_count = 1` (serial message processing). The reconciler runs concurrently in
the same process; CAS transitions (D3) and the 15-minute recovery threshold keep it off rows the consumer is
working on. AM serializes its own ledger mutations with an advisory lock, so concurrent reservations from the
consumer and settlements from the reconciler are safe on the AM side.

**Alternative considered:** `SELECT … FOR UPDATE SKIP LOCKED` row claiming for multi-replica — not needed for one
instance; revisit if the executor is ever scaled out.

### D10. Settlement conflicts → `reconciliation_required`

| AM response on settlement | Meaning | Action |
|---|---|---|
| `409 fill_exceeds_position` (AM gap 1: open lots no longer cover a sell fill) | Broker sold shares AM does not have | `reconciliation_required`, `failure_reason = fill_exceeds_position`, ERROR log with `ticker`, `filled_qty`, `open_qty`, `alpaca_order_id`, `reservation_id` |
| `409 fill_exceeds_reservation` | Should be impossible (`qty ≤ reserved_qty`, D4) | same, reason `fill_exceeds_reservation` |
| `409 already_settled` | Reservation settled with a different body | same, reason `already_settled`; best-effort `GET /reservations/{id}` and log AM's stored settlement |
| `404 reservation_not_found` | Reservation id unknown to AM | same, reason `reservation_not_found` |
| `422` | Executor sent an invalid body (bug) | same, reason `account_management_contract_error`, body in `failure_detail` |

These are permanent (`4xx`, contract 1.1): retrying the same body can never succeed. The order's `status`
still reflects the broker outcome (D1).

**Why:** the task requires explicit handling of `fill_exceeds_position`; the fill happened at the broker, so the
order must not be shown as `failed`, but AM's ledger is now known to be wrong for this ticker.

**Alternative considered:** retry with `filled_qty = open_qty` — would silently record a different trade than the
broker executed.

### D11. Queue topology

| Item | Value |
|---|---|
| Exchange | `decision.made`, fanout, durable (declared identically to the publisher) |
| Consumer queue | `x-trade-executor.decision.made`, `x-queue-type: quorum`, not exclusive, not auto-delete |
| Queue args | `x-delivery-limit: 5`, `x-dead-letter-exchange: decision.made.dlx` |
| DLX | `decision.made.dlx`, fanout, durable |
| DLQ | `x-trade-executor.decision.made.dlq`, quorum, no TTL, bound to the DLX |
| Prefetch | `basic_qos(prefetch_count=1)` |

Ack / nack:

- Invalid message (bad JSON, missing / invalid field, unknown action) → `nack(requeue=False)` → DLQ, ERROR log, no
  order row.
- Processed (any outcome reaching a hand-off point, D4) → `ack`.
- Unhandled exception (e.g. executor DB down) → `nack(requeue=True)`; after 5 deliveries RabbitMQ dead-letters it.

The old exclusive server-named queue disappears when the old process stops. Messages published between the old
process stopping and the new one declaring the durable queue are lost once (deployment gap, see Migration Plan).

**Why:** contract 4.4, same pattern as `contracts/forecast-created.md` A.1.

### D12. Decimal everywhere

- Config: `ORDER_NOTIONAL_USD: Decimal` (default `100`), validated `>= 1` and ≤ 2 fractional digits (Alpaca notional
  limits); invalid → startup error.
- JSON from Alpaca and AM parsed with `json.loads(…, parse_float=Decimal)`; decimal strings converted with
  `Decimal(str)`; requests send decimal **strings** (contract 1.2).
- `sell_fraction = Decimal(sell_percentage) / 100` (≤ 2 dp, within AM's 4 dp limit).
- DB: money / price `Numeric(18,8)`, quantity `Numeric(20,9)`; SQLAlchemy `Mapped[Decimal]` with
  `asdecimal=True`.
- `GET /orders` serializes Decimal columns as strings; `null` stays `null`.

### D13. Data model and migration `0002_capital_api_integration`

`orders` changes:

| Column | Change |
|---|---|
| `notional_usd` | `Float` → `NUMERIC(18,8)` (`USING notional_usd::numeric(18,8)`) |
| `qty` | `Float` → `NUMERIC(20,9)` |
| `decision_key` | new `VARCHAR(100) NOT NULL`, UNIQUE |
| `phase` | new `VARCHAR(32) NOT NULL`, CHECK in D1 values, index |
| `reservation_id` | new `UUID NULL` |
| `reserved_qty` | new `NUMERIC(20,9) NULL` |
| `broker_status` | new `VARCHAR(32) NULL` |
| `filled_qty` | new `NUMERIC(20,9) NULL` |
| `filled_avg_price` | new `NUMERIC(18,8) NULL` |
| `filled_notional` | new `NUMERIC(18,8) NULL` |
| `filled_at` | new `TIMESTAMPTZ NULL` |
| `failure_detail` | new `TEXT NULL` (truncated to 4000 chars) |
| `settlement_attempts` | new `INTEGER NOT NULL DEFAULT 0` |
| `next_settlement_at` | new `TIMESTAMPTZ NULL` |
| `status` | CHECK in `pending`, `filled`, `partially_filled`, `canceled`, `failed` |

Backfill of existing rows (146, all `failed / cap_check_unavailable`): `decision_key = 'legacy:' || id`,
`phase = 'legacy'`. Steps: add columns nullable → backfill → `SET NOT NULL` → constraints / indexes; type changes
in place. Downgrade reverses (Numeric → Float is lossy for 9-dp quantities; acceptable for dev).

`created_at` / `updated_at` defaults switch from naive `datetime.utcnow` to timezone-aware UTC.

### D14. AM deviations from the contract that shape this design

| AM behaviour (AM design gap #) | Effect here |
|---|---|
| Settlement may return `409 fill_exceeds_position` (gap 1) | D10 |
| `expired` is an additive boolean, status stays `held` (gap 2) | The executor never relies on `status == "expired"`; an expired held reservation is still settled normally |
| A side-specific field present on the other side → `422` (gap 3) | Requests omit `sell_fraction` on buys and `notional_usd` on sells (never send them as `null`) |
| `sell_fraction` ≤ 4 dp (gap 4) | `sell_percentage` must be an integer 1–100 (consumer validation, D11) |
| Released settlement returns `amount "0.00000000"` and null ids (gap 7) | `filled_notional` stored as `0` for zero fills |
| `purchased_at` / `executed_at` = `filled_at` (gap 8) | `filled_at` fallback chain (D6) so AM always gets a real timestamp |
| Contract example arithmetic wrong (gap 10) | Tests use `0.712345678 × 140.37 → amount "-99.99196282"` |
| `broker` defaults to `alpaca`, `broker_status` required (gap 12) | Both always sent |
| `avg_fill_price` ≤ 8 dp, `filled_at` must be timezone-aware (AM spec) | Quantization and UTC formatting (D6) |
| Mutating endpoints commit before responding (AM D10) | A `2xx` means committed; a timeout may still have committed → replay with the same key (D5) |
| Replays: reservation `200` (not `201`), settlement `200`, both with `Idempotent-Replayed: true` | Client treats `200` and `201` alike; the header is only logged |

Gaps 5, 6, 9, 11 (withdrawals, exposure endpoint, legacy endpoints, error body of legacy calls) do not affect the
executor.

### D15. `GET /orders` shape

Existing fields kept; `notional_usd`, `qty` become strings. Added: `decision_key`, `phase`, `reservation_id`,
`reserved_qty`, `broker_status`, `filled_qty`, `filled_avg_price`, `filled_notional`, `filled_at`,
`failure_detail`, `settlement_attempts`, `updated_at`. New optional filters `decision_key` and `phase` (needed by
Bruno E2E to find the order created for a published decision, and by operators to list
`reconciliation_required` rows).

### D16. Bruno E2E publishes through the RabbitMQ management API

The executor has no write endpoint. E2E scenarios publish `decision.made` messages via the RabbitMQ management
HTTP API (`POST /api/exchanges/%2F/decision.made/publish`, guest/guest on the local stack), wait, and assert on
`GET /orders?decision_key=…`. Only deterministic paths that do not place real Alpaca orders run in E2E: stale
decision, sell with no AM position, duplicate delivery, invalid message → DLQ. A real paper-order round trip is a
manual Bruno request (market hours dependent).

**Alternative considered:** a test-only HTTP endpoint that injects decisions — adds a production attack surface.

## Risks / Trade-offs

- [Orphan held reservation after an exhausted reserve call] → expires after AM TTL (72 h); at most one
  `ORDER_NOTIONAL_USD` per incident; contract-accepted.
- [`reconciliation_required` needs manual work] → ERROR log + filterable via `GET /orders?phase=…`; no automatic
  correction by design.
- [Deployment gap: decisions published while no queue exists are dropped once] → deploy outside market hours;
  after this change the durable queue removes the gap for good.
- [Settlement backoff caps at ~3.6 h] → an AM outage longer than that flags orders for reconciliation instead of
  retrying forever.
- [Single-instance assumption] → documented (D9).

## Migration Plan

1. Prerequisite: AM `trade-reservations` deployed (done 2026-12-16).
2. Merge; rebuild only `x-trade-executor`; the container runs `alembic upgrade head` (`0002`) before uvicorn.
3. On start the consumer declares the quorum queue, DLX and DLQ; the reconciler starts.
4. Verify: `/health` 200, `GET /orders` returns strings for decimals, RabbitMQ UI shows
   `x-trade-executor.decision.made` (quorum) with one consumer, Bruno E2E green.

Rollback: redeploy the previous image after `alembic downgrade 0001`; delete the quorum queue, DLX and DLQ in the
RabbitMQ UI (the old code declares an exclusive queue and would otherwise leave the durable one accumulating
messages).

## Implementation Notes (2026-12-16)

- **Non-blocking RabbitMQ connect.** The consumer keeps the same 5 connection attempts with backoff, then
  disables itself, but now connects in a background task. Before, `lifespan` awaited the connect, so a
  broker outage delayed the HTTP server and (with this change) the reconciler by ~30 s. The spec requires
  both to start when RabbitMQ is unreachable.
- **Migrations at container start.** The executor Dockerfile did not copy `alembic/` or run migrations
  (unlike AM). It now runs `alembic upgrade head && exec uvicorn …`, as the Migration Plan assumes.
- **Unknown Alpaca order on poll** (`GET /v2/orders/{id}` → 404 for a `submitted` order) is logged as
  ERROR and retried on the next tick. This should never happen; a human decides what to do.

## Resolved Decisions (approved by the user 2026-12-16)

All decisions below were proposed in this design and **approved by the user on 2026-12-16** as written.

1. **Approved.** Recovery abandons stalled decisions instead of executing them late (D8).
2. **Approved.** `reconciliation_required` rows show the broker outcome as `status` (e.g. `filled`), not
   `failed` (D1, D10).
3. **Approved.** Settlement retry backoff up to 15 min, 20 attempts ≈ 3.6 h total (contract says 20 attempts at
   the poll interval ≈ 5 min) (D5).
4. **Approved.** Alpaca `429` on order submission is retried 3 times inline, then the decision fails with
   `broker_unavailable` (D5).
5. **Approved.** Sell quantity uses Alpaca `qty_available`, not `qty` (D4).
6. **Approved.** A held reservation possibly created by an exhausted reservation call is not released by the
   executor; it expires via AM's 72 h TTL (D5).
7. **Approved.** Legacy rows get `phase = legacy` and `decision_key = legacy:<id>` (D13). `GET /orders` gains
   `decision_key` / `phase` filters (D15); Bruno E2E covers only deterministic paths (no real Alpaca orders) and
   publishes through the RabbitMQ management API (D16).
8. **Approved.** `ORDER_NOTIONAL_USD` is validated at startup: Decimal `>= 1`, at most 2 fractional digits (D12).
9. **Approved.** A dedicated test database `x_trade_executor_test` is created in the shared Postgres; DB tests
   run only against `*_test` databases via `TEST_DATABASE_URL` (tasks 0.2, 1.4).

## Open Questions

None.
