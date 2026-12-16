## Purpose

Subscribes to the `decision.made` RabbitMQ exchange and routes incoming trade decisions to the appropriate handler based on the action field.

## ADDED Requirements

### Requirement: Subscribe to decision.made exchange
The service SHALL connect to the `decision.made` fanout exchange on startup and consume messages durably (auto-ack disabled, messages requeued on processing error).

#### Scenario: Successful connection on startup
- **WHEN** the service starts and RabbitMQ is reachable
- **THEN** the consumer binds to the `decision.made` exchange and begins receiving messages

#### Scenario: RabbitMQ unavailable at startup
- **WHEN** RabbitMQ is not reachable at startup
- **THEN** the service SHALL log the error and retry with exponential backoff; the HTTP server SHALL still start and respond to `/health`

### Requirement: Deserialise and validate event payload
The consumer SHALL parse each message as JSON and validate that `action`, `ticker`, `sell_percentage`, `decided_at`, and `signal_refs` are present. Invalid messages SHALL be dead-lettered (nack without requeue) and logged.

#### Scenario: Valid event received
- **WHEN** a well-formed `decision.made` message arrives
- **THEN** the consumer routes it to the order-execution handler without error

#### Scenario: Malformed JSON received
- **WHEN** a message body cannot be parsed as JSON
- **THEN** the message SHALL be nacked without requeue and an error SHALL be logged; no order SHALL be created

#### Scenario: Missing required field
- **WHEN** a JSON message is missing `action` or `ticker`
- **THEN** the message SHALL be nacked without requeue and an error SHALL be logged

### Requirement: Route by action
The consumer SHALL route events to the correct handler: `buy` and `average_down` to the buy-side flow; `sell` to the sell-side flow. Unknown action values SHALL be dead-lettered.

#### Scenario: buy action routed correctly
- **WHEN** an event with `action: "buy"` arrives
- **THEN** the buy-side order-execution flow is triggered for that ticker

#### Scenario: sell action routed correctly
- **WHEN** an event with `action: "sell"` arrives
- **THEN** the sell-side order-execution flow is triggered with the event's `sell_percentage`

#### Scenario: Unknown action dead-lettered
- **WHEN** an event with an unrecognised action value arrives
- **THEN** the message SHALL be nacked without requeue and a warning SHALL be logged
