"""Domain model for the north/south GraphQL inspection patrol scenario.

The scenario models two GraphQL subscription streams (one per region),
inspection events made of a persisted header plus missing detail rows,
idempotent recovery after a north connection loss, per-subscription
cancellation receipts and receipt-derived in-flight accounting.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any

NORTH = "north"
SOUTH = "south"

ZONE_LABELS: dict[str, str] = {NORTH: "北区", SOUTH: "南区"}

#: Every event belongs to exactly one of the two GraphQL subscriptions.
EVENT_SUBSCRIPTION: dict[str, str] = {
    "N0": NORTH,
    "N1": NORTH,
    "S1": SOUTH,
    "S2": SOUTH,
}

#: Global upper bound of simultaneously outstanding (in-flight) events.
MAX_PENDING_EVENTS = 2


class ReceiptKind(str, Enum):
    """Kinds of audit receipts emitted by the patrol coordinator."""

    START = "start"
    END = "end"
    DEDUP = "dedup"
    REREAD = "reread"
    CANCELLATION = "cancellation"
    SUBSCRIPTION_OPEN = "subscription_open"
    SUBSCRIPTION_CLOSE = "subscription_close"


class EpisodeOutcome(str, Enum):
    """Terminal outcome of one processing episode of an event."""

    CONFIRMED = "confirmed"
    INTERRUPTED = "interrupted"
    CANCELLED = "cancelled"
    FAILED = "failed"


class ConfirmationStatus(str, Enum):
    """Confirmation result attached to an event processing attempt."""

    STORED = "stored"
    CONFIRMED_RECOVERED = "confirmed_recovered"
    DUPLICATE_REPLAY = "duplicate_replay"
    REREAD = "reread"


class ConnectionLost(RuntimeError):
    """Raised when a GraphQL subscription connection is dropped."""

    def __init__(self, subscription_id: str, detail: str = "") -> None:
        self.subscription_id = subscription_id
        message = f"GraphQL subscription '{subscription_id}' connection lost"
        if detail:
            message = f"{message}: {detail}"
        super().__init__(message)


@dataclass(frozen=True)
class InspectionHeader:
    """The header (表头) of an inspection report."""

    event_id: str
    title: str
    columns: tuple[str, ...]


@dataclass(frozen=True)
class DetailRow:
    """One detail row (明细) of an inspection report."""

    sequence: int
    values: tuple[str, ...]


@dataclass
class StoredInspection:
    """A fully confirmed inspection record held by the durable archive."""

    event_id: str
    subscription_id: str
    header: InspectionHeader
    rows: list[DetailRow]
    confirmed_seq: int
    confirmation_status: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "subscription_id": self.subscription_id,
            "zone": ZONE_LABELS.get(self.subscription_id, self.subscription_id),
            "confirmation_status": self.confirmation_status,
            "confirmed_seq": self.confirmed_seq,
            "header": {
                "event_id": self.header.event_id,
                "title": self.header.title,
                "columns": list(self.header.columns),
            },
            "rows": [
                {"sequence": row.sequence, "values": list(row.values)}
                for row in self.rows
            ],
        }


@dataclass(frozen=True)
class StreamEnvelope:
    """One payload pushed by a simulated GraphQL subscription channel."""

    subscription_id: str
    event_id: str
    replay: bool = False


@dataclass
class Receipt:
    """An ordered audit receipt.

    Start/end receipts reference the same ``event_id``/``episode`` pair and
    their sequence coordinates define the in-flight interval used for the
    real peak calculation.
    """

    seq: int
    kind: str
    subscription_id: str | None = None
    zone: str | None = None
    event_id: str | None = None
    episode: int | None = None
    outcome: str | None = None
    phase: str | None = None
    in_flight: int | None = None
    reason: str | None = None
    generation: int | None = None
    affected: list[str] = field(default_factory=list)
    note: str | None = None
    monotonic_ns: int | None = None
    elapsed_s: float | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        return {key: value for key, value in data.items() if value is not None}


@dataclass
class Confirmation:
    """The per-event confirmation result reported to the caller/upstream."""

    event_id: str
    subscription_id: str
    status: str
    persisted: bool
    episode: int
    seq: int
    rows: int = 0
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
