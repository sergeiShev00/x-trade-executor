"""Validation of decision.made payloads and decision identity (design D2)."""

import hashlib
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

BUY_ACTIONS = frozenset({"buy", "average_down"})
ACTIONS = BUY_ACTIONS | {"sell"}
TICKER_RE = re.compile(r"^[A-Z0-9.\-]{1,16}$")
REQUIRED_FIELDS = ("action", "ticker", "sell_percentage", "decided_at", "signal_refs")
MAX_DECISION_ID_LEN = 100


class InvalidDecisionError(Exception):
    """The message can never be processed; it is dead-lettered."""


@dataclass(frozen=True)
class Decision:
    action: str
    ticker: str
    decided_at: datetime  # timezone-aware UTC
    sell_percentage: int | None  # sells only
    signal_refs: list[str]
    decision_id: str | None = None

    @property
    def is_sell(self) -> bool:
        return self.action == "sell"

    @property
    def decision_key(self) -> str:
        return compute_decision_key(self.action, self.ticker, self.decided_at, self.decision_id)


def to_utc(value: datetime) -> datetime:
    """Naive datetimes are interpreted as UTC."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def compute_decision_key(
    action: str, ticker: str, decided_at: datetime, decision_id: str | None = None
) -> str:
    if decision_id:
        return decision_id
    raw = f"{action}|{ticker.upper()}|{to_utc(decided_at).isoformat()}"
    return hashlib.sha256(raw.encode()).hexdigest()


def parse_decision(body: Any) -> Decision:
    if not isinstance(body, dict):
        raise InvalidDecisionError("payload is not a JSON object")

    missing = [f for f in REQUIRED_FIELDS if f not in body]
    if missing:
        raise InvalidDecisionError(f"missing fields: {missing}")

    action = body["action"]
    if action not in ACTIONS:
        raise InvalidDecisionError(f"unknown action: {action!r}")

    ticker = body["ticker"]
    if not isinstance(ticker, str) or not TICKER_RE.fullmatch(ticker.upper()):
        raise InvalidDecisionError(f"invalid ticker: {ticker!r}")
    ticker = ticker.upper()

    decided_raw = body["decided_at"]
    if not isinstance(decided_raw, str):
        raise InvalidDecisionError("decided_at must be an ISO 8601 string")
    try:
        decided_at = to_utc(datetime.fromisoformat(decided_raw))
    except ValueError as exc:
        raise InvalidDecisionError(f"invalid decided_at: {decided_raw!r}") from exc

    pct = body["sell_percentage"]
    if action == "sell":
        if isinstance(pct, bool) or not isinstance(pct, int) or not 1 <= pct <= 100:
            raise InvalidDecisionError(
                f"sell_percentage must be an integer 1-100 for a sell, got {pct!r}"
            )
        sell_percentage: int | None = pct
    else:
        sell_percentage = None

    refs = body["signal_refs"]
    if refs is None:
        refs = []
    if not isinstance(refs, list):
        raise InvalidDecisionError("signal_refs must be a list")

    decision_id = body.get("decision_id")
    if decision_id is not None:
        if (
            not isinstance(decision_id, str)
            or not decision_id
            or len(decision_id) > MAX_DECISION_ID_LEN
        ):
            raise InvalidDecisionError("decision_id must be a non-empty string of <= 100 chars")

    return Decision(
        action=action,
        ticker=ticker,
        decided_at=decided_at,
        sell_percentage=sell_percentage,
        signal_refs=[str(r) for r in refs],
        decision_id=decision_id,
    )
