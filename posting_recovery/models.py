from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping, Optional, Sequence, Tuple

BATCH_HEADER = "BATCH_HEADER"
DETAIL_LINE = "DETAIL_LINE"

ABSENT = "ABSENT"
COMPLETE = "COMPLETE"

ORIGIN_INITIAL = "INITIAL"
ORIGIN_RECOVERY = "RECOVERY"

STATUS_COMMITTED = "COMMITTED"

RECOVERY_SUBMITTED = "SUBMITTED"
RECOVERY_EXISTING_COMMITTED = "EXISTING_COMMITTED"
RECOVERY_RACE_EXISTING = "RACE_EXISTING"

PENDING_VERIFICATION = "PENDING_VERIFICATION"
PRIMARY_CONFIRMED_COMMITTED = "PRIMARY_CONFIRMED_COMMITTED"
PRIMARY_CONFIRMED_ABSENT = "PRIMARY_CONFIRMED_ABSENT"
REPLICA_INCONSISTENT = "REPLICA_INCONSISTENT"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def as_utc_datetime(value: datetime | str) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def canonical_payload_digest(
    request_key: str,
    batch_no: str,
    details: Sequence[DetailLine],
    batch_quantity: int,
) -> str:
    payload = [
        request_key,
        batch_no,
        batch_quantity,
        [[detail.line_no, detail.item_code, detail.quantity] for detail in details],
    ]
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class DetailLine:
    line_no: int
    item_code: str
    quantity: int

    def __post_init__(self) -> None:
        if not isinstance(self.line_no, int) or self.line_no < 1:
            raise ValueError("detail line_no must be a positive integer")
        if not self.item_code or not self.item_code.strip():
            raise ValueError("detail item_code must not be empty")
        if not isinstance(self.quantity, int) or self.quantity <= 0:
            raise ValueError("detail quantity must be a positive integer")


@dataclass(frozen=True)
class BatchPostingRequest:
    request_key: str
    batch_no: str
    details: Sequence[DetailLine]
    batch_quantity: Optional[int] = None

    def __post_init__(self) -> None:
        if not self.request_key or not self.request_key.strip():
            raise ValueError("request_key must not be empty")
        if not self.batch_no or not self.batch_no.strip():
            raise ValueError("batch_no must not be empty")
        details = tuple(self.details)
        if not details:
            raise ValueError("a posting must contain at least one detail line")
        line_numbers = [detail.line_no for detail in details]
        if len(set(line_numbers)) != len(line_numbers):
            raise ValueError("detail line numbers must be unique")
        if self.batch_quantity is None:
            batch_quantity = sum(detail.quantity for detail in details)
        else:
            if not isinstance(self.batch_quantity, int) or self.batch_quantity <= 0:
                raise ValueError("batch_quantity must be a positive integer")
            batch_quantity = self.batch_quantity
        object.__setattr__(self, "request_key", self.request_key.strip())
        object.__setattr__(self, "batch_no", self.batch_no.strip())
        object.__setattr__(self, "details", details)
        object.__setattr__(self, "batch_quantity", batch_quantity)

    @property
    def detail_count(self) -> int:
        return len(self.details)

    @property
    def fact_count(self) -> int:
        return self.detail_count + 1

    @property
    def payload_digest(self) -> str:
        return canonical_payload_digest(
            self.request_key,
            self.batch_no,
            self.details,
            self.batch_quantity,
        )

    def matches_receipt_digest(self, payload_digest: str) -> bool:
        return self.payload_digest == payload_digest


@dataclass(frozen=True)
class SubmissionReceipt:
    request_key: str
    batch_no: str
    payload_digest: str
    detail_count: int
    total_quantity: int
    fact_count: int
    origin: str
    status: str
    created_at: datetime
    committed_at: datetime

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "SubmissionReceipt":
        return cls(
            request_key=row["request_key"],
            batch_no=row["batch_no"],
            payload_digest=row["payload_digest"],
            detail_count=int(row["detail_count"]),
            total_quantity=int(row["total_quantity"]),
            fact_count=int(row["fact_count"]),
            origin=row["origin"],
            status=row["status"],
            created_at=as_utc_datetime(row["created_at"]),
            committed_at=as_utc_datetime(row["committed_at"]),
        )


@dataclass(frozen=True)
class BatchHeaderRecord:
    request_key: str
    batch_no: str
    total_quantity: int
    created_at: datetime

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "BatchHeaderRecord":
        return cls(
            request_key=row["request_key"],
            batch_no=row["batch_no"],
            total_quantity=int(row["total_quantity"]),
            created_at=as_utc_datetime(row["created_at"]),
        )


@dataclass(frozen=True)
class PostingFact:
    request_key: str
    fact_id: str
    fact_type: str
    sequence: int
    batch_no: str
    data: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PostingSnapshot:
    receipt: SubmissionReceipt
    header: BatchHeaderRecord
    details: Tuple[DetailLine, ...]

    @property
    def request_key(self) -> str:
        return self.receipt.request_key

    @property
    def fact_count(self) -> int:
        return 1 + len(self.details)

    def validate_complete(self) -> None:
        expected = self.receipt.fact_count
        if self.receipt.request_key != self.header.request_key:
            raise ValueError("receipt and header request keys differ")
        if self.receipt.batch_no != self.header.batch_no:
            raise ValueError("receipt and header batch numbers differ")
        if len(self.details) != self.receipt.detail_count:
            raise ValueError("detail count does not match receipt")
        if self.fact_count != expected:
            raise ValueError("fact count does not match receipt")
        line_numbers = [detail.line_no for detail in self.details]
        if line_numbers != sorted(line_numbers):
            raise ValueError("detail lines are not ordered")

    def facts(self) -> Tuple[PostingFact, ...]:
        self.validate_complete()
        header_fact = PostingFact(
            request_key=self.request_key,
            fact_id=f"{self.request_key}:header",
            fact_type=BATCH_HEADER,
            sequence=0,
            batch_no=self.receipt.batch_no,
            data={
                "batch_no": self.header.batch_no,
                "total_quantity": self.header.total_quantity,
                "created_at": self.header.created_at.isoformat(),
            },
        )
        detail_facts = tuple(
            PostingFact(
                request_key=self.request_key,
                fact_id=f"{self.request_key}:detail:{detail.line_no}",
                fact_type=DETAIL_LINE,
                sequence=detail.line_no,
                batch_no=self.receipt.batch_no,
                data={
                    "line_no": detail.line_no,
                    "item_code": detail.item_code,
                    "quantity": detail.quantity,
                },
            )
            for detail in self.details
        )
        return (header_fact,) + detail_facts


@dataclass(frozen=True)
class PostingQueryResult:
    request_key: str
    status: str
    receipt: Optional[SubmissionReceipt]
    facts: Tuple[PostingFact, ...]

    @property
    def fact_count(self) -> int:
        return len(self.facts)

    @property
    def complete(self) -> bool:
        return self.status == COMPLETE


@dataclass(frozen=True)
class RecoveryEvent:
    event_id: str
    request_key: str
    actor: str
    outcome: str
    detail: Optional[str]
    created_at: datetime

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "RecoveryEvent":
        return cls(
            event_id=row["event_id"],
            request_key=row["request_key"],
            actor=row["actor"],
            outcome=row["outcome"],
            detail=row.get("detail"),
            created_at=as_utc_datetime(row["created_at"]),
        )


@dataclass(frozen=True)
class RecoveryOutcome:
    request_key: str
    receipt: SubmissionReceipt
    created: bool
    outcome: str
    event: RecoveryEvent
    facts: Tuple[PostingFact, ...]

    @property
    def fact_count(self) -> int:
        return len(self.facts)


@dataclass(frozen=True)
class RecoveryStatistics:
    recovery_calls: int
    effective_submissions: int
    existing_receipt_returns: int
    race_existing_returns: int
    recovery_receipt_count: int
    outcomes: Mapping[str, int]

    def as_dict(self) -> Mapping[str, Any]:
        return {
            "recovery_calls": self.recovery_calls,
            "effective_submissions": self.effective_submissions,
            "existing_receipt_returns": self.existing_receipt_returns,
            "race_existing_returns": self.race_existing_returns,
            "recovery_receipt_count": self.recovery_receipt_count,
            "outcomes": dict(self.outcomes),
        }


@dataclass(frozen=True)
class ReplicaObservation:
    observation_id: str
    replica_id: str
    request_key: str
    observed_fact_count: int
    saw_posting: bool
    lagging: bool
    observed_summary: Optional[str]
    observed_at: datetime
    verification_status: str
    verified_at: Optional[datetime]
    primary_fact_count: Optional[int]
    verification_detail: Optional[str]

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "ReplicaObservation":
        verified_at = row.get("verified_at")
        return cls(
            observation_id=row["observation_id"],
            replica_id=row["replica_id"],
            request_key=row["request_key"],
            observed_fact_count=int(row["observed_fact_count"]),
            saw_posting=bool(row["saw_posting"]),
            lagging=bool(row["lagging"]),
            observed_summary=row.get("observed_summary"),
            observed_at=as_utc_datetime(row["observed_at"]),
            verification_status=row["verification_status"],
            verified_at=as_utc_datetime(verified_at) if verified_at else None,
            primary_fact_count=(
                int(row["primary_fact_count"])
                if row.get("primary_fact_count") is not None
                else None
            ),
            verification_detail=row.get("verification_detail"),
        )

    @property
    def pending_verification(self) -> bool:
        return self.verification_status == PENDING_VERIFICATION
