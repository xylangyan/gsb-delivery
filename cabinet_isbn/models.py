"""Domain models for registrations, lists, grants, tickets and plans."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any


class EntryStatus(str, Enum):
    """Explicit per-entry status of a reopened cabinet list."""

    INVALID_ISBN = "invalid_isbn"
    CABINET_FORMAT_REJECTED = "cabinet_format_rejected"
    MISSING_EVIDENCE = "missing_evidence"
    EDITION_CONFLICT = "edition_conflict"
    READY = "ready"


ENTRY_STATUS_LABELS_ZH = {
    EntryStatus.INVALID_ISBN: "号码格式非法（校验未通过）",
    EntryStatus.CABINET_FORMAT_REJECTED: "号码合法但不符合本柜收号世代",
    EntryStatus.MISSING_EVIDENCE: "缺证（格式合法但发行证据不足）",
    EntryStatus.EDITION_CONFLICT: "书版冲突（同一合法号类登记到多个稳定书版）",
    EntryStatus.READY: "可领（格式合法、证据充分、无书版冲突）",
}


class ConflictKind(str, Enum):
    NUMBER_CONTENTION = "number_contention"
    BATCH_PERMISSION_CONTENTION = "batch_permission_contention"
    EDITION_CONFLICT = "edition_conflict"
    COISSUE_IDENTITY_MISMATCH = "coissue_identity_mismatch"


class TicketOutcomeStatus(str, Enum):
    COMMITTED = "committed"
    REJECTED_ATOMICALLY = "rejected_atomically"
    BLOCKED_NOT_CLAIMABLE = "blocked_not_claimable"
    DEFERRED_CONFLICT = "deferred_conflict"
    ALTERNATIVE_NOT_SELECTED = "alternative_not_selected"
    WITHDRAWN = "withdrawn"
    NOT_COMMITTED = "not_committed"


@dataclass
class IssuanceEvidence:
    """One issuance credential tying a source to a number it issued."""

    evidence_id: str
    source_id: str
    attests_number: str
    issued_at: str
    kind: str = "issuance_record"
    seal: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Registration:
    """One registration record: source, stable edition, cabinet, date, raw number."""

    registration_id: str
    raw_number: str
    source_id: str
    edition_id: str
    cabinet_id: str
    registered_at: str
    publisher_literal: str
    evidence: list[IssuanceEvidence] = field(default_factory=list)
    ticket_id: str | None = None
    withdrawn: bool = False
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        return data


@dataclass
class EditionRecord:
    """A stable real book edition (稳定书版号)."""

    edition_id: str
    title: str
    publisher_literal: str
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class CabinetListEntry:
    """One classified row in a reopened cabinet list."""

    registration_id: str
    cabinet_id: str
    raw_number: str
    compact: str | None
    isbn_generation: str | None
    format_valid: bool
    format_error_code: str | None
    cabinet_format_accepted: bool
    evidence_sufficient: bool
    evidence_matched_ids: list[str]
    evidence_reasons: list[str]
    canonical_key: str | None
    edition_id: str
    source_id: str
    publisher_literal: str
    registered_at: str
    conflict_edition_ids: list[str]
    status: EntryStatus
    status_label_zh: str
    claimable: bool
    ticket_id: str | None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["status"] = self.status.value
        return data


@dataclass
class ListCredential:
    """Version credential for one of the two parallel real lists."""

    credential_id: str
    issuer: str
    algorithm: str
    content_sha256: str
    digest: str
    issued_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class CabinetList:
    """A reopened, versioned and credentialed list for one cabinet."""

    cabinet_id: str
    cabinet_label_zh: str
    list_id: str
    version: str
    revision: int
    generated_at: str
    content_sha256: str
    entries: list[CabinetListEntry]
    status_counts: dict[str, int]
    credential: ListCredential

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": "gsb1109-cabinet-list/v1",
            "cabinet_id": self.cabinet_id,
            "cabinet_label_zh": self.cabinet_label_zh,
            "list_id": self.list_id,
            "version": self.version,
            "revision": self.revision,
            "generated_at": self.generated_at,
            "content_sha256": self.content_sha256,
            "status_counts": self.status_counts,
            "entries": [entry.to_dict() for entry in self.entries],
            "credential": self.credential.to_dict(),
        }


@dataclass
class BatchGrant:
    """An approved cross-library batch authorization (批准批签).

    ``approved_sources`` are the explicit combinable issuing sources
    (可联用来源); ``applicable_editions`` are the stable editions the grant
    covers (适用书版). When ``exclusive_whole_batch`` is set the grant is a
    single whole-batch permission token that can back at most one committed
    ticket in a joint plan.
    """

    grant_id: str
    title: str
    signing_source_id: str
    approved_sources: list[str]
    applicable_editions: list[str]
    scope_libraries: list[str]
    issued_at: str
    status: str = "approved"
    exclusive_whole_batch: bool = False
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class LibraryPolicy:
    """Library-specific source selection policy."""

    library_id: str
    source_selection: str = "fixed"  # "fixed" or "any_approved"
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Ticket:
    """A ticket (票) bundling the complete manifest of one batch list.

    The whole manifest is validated and committed together (按票一起兑现).
    ``choice_group_id`` marks alternative source tickets for one library
    choice; such tickets are never registered as mutual contention.
    """

    ticket_id: str
    grant_id: str
    library_id: str
    registration_ids: list[str]
    created_at: str
    status: str = "approved"
    fulfills_reservation_id: str | None = None
    choice_group_id: str | None = None
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Reservation:
    """A reservation against a stable edition (never against a raw number)."""

    reservation_id: str
    library_id: str
    edition_id: str
    quantity: int = 1
    source_id: str | None = None
    coissue: bool = False
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AllocationUnit:
    """One registered book record assigned to a fulfillment."""

    registration_id: str
    cabinet_id: str
    raw_number: str
    compact: str
    canonical_key: str
    isbn_generation: str
    source_id: str
    edition_id: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Fulfillment:
    """A complete reservation fulfillment (single unit set or co-issue bundle)."""

    reservation_id: str
    library_id: str
    edition_id: str
    kind: str  # "single" | "source_choice" | "coissue"
    ticket_id: str
    grant_id: str
    selected_source_id: str
    coissue_group_id: str | None
    units: list[AllocationUnit]
    complete: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "reservation_id": self.reservation_id,
            "library_id": self.library_id,
            "edition_id": self.edition_id,
            "kind": self.kind,
            "ticket_id": self.ticket_id,
            "grant_id": self.grant_id,
            "selected_source_id": self.selected_source_id,
            "coissue_group_id": self.coissue_group_id,
            "complete": self.complete,
            "units": [unit.to_dict() for unit in self.units],
        }


@dataclass
class ConflictParty:
    ticket_id: str | None
    registration_ids: list[str]
    source_ids: list[str]
    edition_ids: list[str]
    numbers: list[str]
    cabinet_ids: list[str]
    solo_feasible: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ConflictRecord:
    """An actually observed contention / conflict registration."""

    conflict_id: str
    kind: ConflictKind
    resource: str
    detail: str
    parties: list[ConflictParty]
    created_at: str
    disposition: str = "registered"
    winner_ticket_id: str | None = None
    blocked_ticket_ids: list[str] = field(default_factory=list)
    solo_feasible: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "conflict_id": self.conflict_id,
            "kind": self.kind.value if isinstance(self.kind, ConflictKind) else self.kind,
            "resource": self.resource,
            "detail": self.detail,
            "parties": [party.to_dict() for party in self.parties],
            "created_at": self.created_at,
            "disposition": self.disposition,
            "winner_ticket_id": self.winner_ticket_id,
            "blocked_ticket_ids": self.blocked_ticket_ids,
            "solo_feasible": self.solo_feasible,
        }


@dataclass
class TicketOutcome:
    ticket_id: str
    grant_id: str
    status: TicketOutcomeStatus
    valid: bool
    errors: list[str]
    registration_ids: list[str]
    committed_registration_ids: list[str]
    fulfillment_ids: list[str]
    reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "grant_id": self.grant_id,
            "status": self.status.value
            if isinstance(self.status, TicketOutcomeStatus)
            else self.status,
            "valid": self.valid,
            "errors": self.errors,
            "registration_ids": self.registration_ids,
            "committed_registration_ids": self.committed_registration_ids,
            "fulfillment_ids": self.fulfillment_ids,
            "reasons": self.reasons,
        }


@dataclass
class UnfulfilledReservation:
    reservation_id: str
    library_id: str
    edition_id: str
    reason: str
    reason_code: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PlanResult:
    case_id: str
    generated_at: str
    status: str
    lists: dict[str, CabinetList]
    ticket_outcomes: list[TicketOutcome]
    fulfillments: list[Fulfillment]
    unfulfilled: list[UnfulfilledReservation]
    conflicts: list[ConflictRecord]
    metrics: dict[str, Any]
    legacy_comparison: dict[str, Any] | None = None

    def list_summaries(self) -> dict[str, dict[str, Any]]:
        return {
            cabinet_id: {
                "list_id": item.list_id,
                "version": item.version,
                "content_sha256": item.content_sha256,
                "credential": item.credential.to_dict(),
                "status_counts": item.status_counts,
            }
            for cabinet_id, item in self.lists.items()
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": "gsb1109-cabinet-fulfillment-plan/v1",
            "case_id": self.case_id,
            "generated_at": self.generated_at,
            "status": self.status,
            "lists": {key: value.to_dict() for key, value in self.lists.items()},
            "list_summaries": self.list_summaries(),
            "ticket_outcomes": [item.to_dict() for item in self.ticket_outcomes],
            "fulfillments": [item.to_dict() for item in self.fulfillments],
            "unfulfilled_reservations": [item.to_dict() for item in self.unfulfilled],
            "conflicts": [item.to_dict() for item in self.conflicts],
            "metrics": self.metrics,
            "legacy_comparison": self.legacy_comparison,
        }


@dataclass
class WithdrawalResult:
    ticket_id: str
    withdrawn_at: str
    affected_registration_ids: list[str]
    reverted_reservation_ids: list[str]
    released_fulfillment_ids: list[str]
    affected_ticket_ids: list[str]
    untouched_ticket_ids: list[str]
    unrelated_catalog_size: int
    read_counters: dict[str, int]
    unrelated_records_inspected: int
    full_scans: int
    memory_probe: dict[str, Any] | None = None
    plan_after_summary: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
