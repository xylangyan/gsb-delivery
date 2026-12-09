"""Domain model for the Define-XML batch archive reconciliation desk.

The model is intentionally plain: every object converts to/from JSON-safe
dictionaries so verification probes can construct cases directly in
memory as well as load the canonical JSONL case layout.
"""

from __future__ import annotations

from dataclasses import dataclass, field, asdict, fields
from enum import Enum
from typing import Any, Optional


class ReconcileStatus(str, Enum):
    """Outcome of reconciling the summaries of one measurement."""

    CONFIRMED = "confirmed"
    MULTIPLE_CANDIDATES = "multiple_candidates"
    NO_COMMON_EXPLANATION = "no_common_explanation"


class PresenceKind(str, Enum):
    """How a control/measurement value arrived.

    ``EXPLICIT_BLANK`` is a recorded empty field (an explicit decision to
    leave the item blank); ``ABSENT`` means the item/value was never
    received. The archive must never collapse the two.
    """

    PRESENT = "present"
    EXPLICIT_BLANK = "explicit_blank"
    ABSENT = "absent"


class BatchStatus(str, Enum):
    CONFORMANT = "conformant"
    CONFORMANT_SCOPED = "conformant_scoped"
    NON_CONFORMANT = "non_conformant"


class SignatureVerdictKind(str, Enum):
    VALID = "valid"
    INVALID_DIGEST = "invalid_digest"
    INVALID_SCOPE = "invalid_scope"
    INCOMPLETE = "incomplete"
    SUPERSEDED = "superseded"
    REVOKED = "revoked"


def enum_value(value: Any) -> str:
    return value.value if isinstance(value, Enum) else str(value)


ROW_KEY_ALIASES: dict[str, tuple[str, ...]] = {
    "summary_id": ("summary_id", "summaryId", "row_id", "rowId", "id"),
    "batch_id": ("batch_id", "batchId", "batch"),
    "contract_id": ("contract_id", "contractId", "contract"),
    "item_ref": ("item_ref", "item_oid", "itemOID", "item_oid_ref", "item"),
    "table_oid": ("table_oid", "tableOID", "group_oid", "item_group_oid", "ItemGroupOID", "group"),
    "define_version": ("define_version", "defineVersion", "version"),
    "item_name": ("item_name", "itemName", "variable_name", "name"),
    "measurement_id": ("measurement_id", "measurementId", "measurement", "measure_id"),
    "raw_value": ("raw_value", "rawValue", "raw", "value", "result_value", "result"),
    "presence": ("presence", "value_presence", "presence_kind"),
    "received": ("received", "is_received"),
    "raw_range": ("raw_range", "possible_range", "value_range", "range"),
    "conversion": ("conversion", "conversion_spec", "conversion_relation", "transform"),
    "candidate_step": ("candidate_step", "candidateGrid", "grid_step"),
    "item_kind": ("item_kind", "itemKind", "kind"),
    "subject_id": ("subject_id", "subjectId", "usubjid"),
    "visit": ("visit", "visit_id"),
    "parameter": ("parameter", "param", "test_code"),
}

SIGNATURE_KEY_ALIASES: dict[str, tuple[str, ...]] = {
    "signature_id": ("signature_id", "sig_id", "signatureId", "id"),
    "batch_id": ("batch_id", "batchId", "batch"),
    "signer": ("signer", "signed_by", "signedBy", "signatory"),
    "signed_at": ("signed_at", "signedAt", "timestamp", "time"),
    "signed_seq": ("signed_seq", "seq", "sequence"),
    "scope": ("scope", "coverage"),
    "digest": ("digest", "content_digest", "contentDigest"),
    "digest_alg": ("digest_alg", "digest_algorithm", "alg"),
    "state": ("state", "status"),
    "replaces": ("replaces", "replaces_signature"),
    "note": ("note", "comment"),
}


def normalize_keys(data: dict[str, Any], aliases: dict[str, tuple[str, ...]]) -> dict[str, Any]:
    """Return a copy with accepted alias keys folded onto canonical names."""
    normalized = dict(data)
    for canonical, alternatives in aliases.items():
        if canonical in normalized and normalized[canonical] is not None:
            continue
        for alternative in alternatives:
            if alternative in normalized and normalized[alternative] is not None:
                normalized[canonical] = normalized[alternative]
                break
    return normalized


def row_batch_id(row: dict[str, Any]) -> str:
    for key in ("batch_id", "batchId", "batch"):
        if row.get(key) is not None:
            return str(row[key])
    return ""


def row_identity(row: dict[str, Any], ordinal: Optional[int] = None) -> str:
    for key in ("row_id", "rowId", "summary_id", "summaryId", "id"):
        if row.get(key) is not None:
            return str(row[key])
    return str(ordinal if ordinal is not None else "")


@dataclass
class ClauseRef:
    """A checkable pointer into the source Define-XML contract.

    ``locator`` combines the contract file, an optional source line found
    by scanning the XML text and an OID/XPath-style path so a reviewer can
    open the exact clause (ItemDef, MethodDef expression, Origin document
    page reference or RangeCheck).
    """

    document: str
    define_version: str = ""
    item_group_oid: str = ""
    item_oid: str = ""
    tag: str = "ItemDef"
    element_path: str = ""
    source_line: Optional[int] = None
    method_oid: str = ""
    expression_context: str = ""
    expression: str = ""
    leaf_href: str = ""
    pages: str = ""
    detail: str = ""

    @property
    def locator(self) -> str:
        location = self.document
        if self.source_line:
            location = f"{location}:{self.source_line}"
        if self.element_path:
            location = f"{location} {self.element_path}"
        return location

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["locator"] = self.locator
        return data


@dataclass
class RangeConstraint:
    comparator: str
    item_oid: str = ""
    values: list[str] = field(default_factory=list)
    where_clause_oid: str = ""
    source_line: Optional[int] = None
    document: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ContractItem:
    """One actual ItemRef occurrence resolved to its ItemDef definition."""

    contract_id: str
    define_version: str
    document: str
    group_oid: str
    group_name: str
    item_ref_line: Optional[int]
    item_oid: str
    name: str
    data_type: str = "text"
    length: Optional[int] = None
    significant_digits: Optional[int] = None
    sas_field_name: str = ""
    order_number: Optional[int] = None
    mandatory: str = ""
    method_oid: str = ""
    item_def_line: Optional[int] = None
    origin_types: list[str] = field(default_factory=list)
    clauses: list[ClauseRef] = field(default_factory=list)
    ranges: list[RangeConstraint] = field(default_factory=list)
    aliases: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["clauses"] = [clause.to_dict() if isinstance(clause, ClauseRef) else clause for clause in self.clauses]
        data["ranges"] = [rng.to_dict() if isinstance(rng, RangeConstraint) else rng for rng in self.ranges]
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ContractItem":
        clause_fields = {field.name for field in fields(ClauseRef)}
        range_fields = {field.name for field in fields(RangeConstraint)}
        clauses = [
            clause if isinstance(clause, ClauseRef)
            else ClauseRef(**{key: value for key, value in clause.items() if key in clause_fields})
            for clause in data.get("clauses", [])
        ]
        ranges = [
            rng if isinstance(rng, RangeConstraint)
            else RangeConstraint(**{key: value for key, value in rng.items() if key in range_fields})
            for rng in data.get("ranges", [])
        ]
        known = {field.name for field in fields(cls)}
        kwargs = {key: value for key, value in data.items() if key in known}
        kwargs["clauses"] = clauses
        kwargs["ranges"] = ranges
        kwargs.setdefault("contract_id", str(data.get("contract_id", "C")))
        kwargs.setdefault("define_version", str(data.get("define_version", "")))
        kwargs.setdefault("document", str(data.get("document", "")))
        kwargs.setdefault("group_oid", str(data.get("group_oid", "")))
        kwargs.setdefault("group_name", str(data.get("group_name", "")))
        kwargs.setdefault("item_ref_line", data.get("item_ref_line"))
        kwargs.setdefault("item_oid", str(data.get("item_oid", "")))
        kwargs.setdefault("name", str(data.get("name", data.get("item_oid", ""))))
        return cls(**kwargs)


@dataclass
class MethodDefInfo:
    oid: str
    name: str
    source_line: Optional[int]
    expressions: list[dict[str, str]] = field(default_factory=list)
    clauses: list[ClauseRef] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "oid": self.oid,
            "name": self.name,
            "source_line": self.source_line,
            "expressions": self.expressions,
            "clauses": [c.to_dict() for c in self.clauses],
        }


@dataclass
class DefineContract:
    contract_id: str
    path: str
    define_version: str
    namespace_uri: str = ""
    file_oid: str = ""
    mdv_oid: str = ""
    items: list[ContractItem] = field(default_factory=list)
    methods: dict[str, MethodDefInfo] = field(default_factory=dict)
    leaves: dict[str, dict[str, str]] = field(default_factory=dict)
    ranges: list[RangeConstraint] = field(default_factory=list)
    name_collisions: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "contract_id": self.contract_id,
            "path": self.path,
            "define_version": self.define_version,
            "namespace_uri": self.namespace_uri,
            "file_oid": self.file_oid,
            "mdv_oid": self.mdv_oid,
            "items": [item.to_dict() for item in self.items],
            "methods": {oid: method.to_dict() for oid, method in self.methods.items()},
            "leaves": self.leaves,
            "ranges": [rng.to_dict() for rng in self.ranges],
            "name_collisions": self.name_collisions,
        }


@dataclass
class Conversion:
    """An approved linear relation ``canonical = factor * raw + offset``."""

    conversion_id: str
    factor: str = "1"
    offset: str = "0"
    approved: bool = True
    rounding_places: Optional[int] = None
    method_oid: str = ""
    clause: Optional[ClauseRef] = None
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        data = {
            "conversion_id": self.conversion_id,
            "kind": "linear",
            "factor": self.factor,
            "offset": self.offset,
            "approved": self.approved,
            "rounding_places": self.rounding_places,
            "method_oid": self.method_oid,
            "note": self.note,
        }
        if self.clause is not None:
            data["clause"] = self.clause.to_dict()
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Conversion":
        clause_data = data.get("clause")
        clause = ClauseRef(**clause_data) if isinstance(clause_data, dict) and clause_data else None
        return cls(
            conversion_id=str(data.get("conversion_id", "")),
            factor=str(data.get("factor", "1")),
            offset=str(data.get("offset", "0")),
            approved=bool(data.get("approved", True)),
            rounding_places=data.get("rounding_places"),
            method_oid=str(data.get("method_oid", "") or ""),
            clause=clause,
            note=str(data.get("note", "") or ""),
        )


@dataclass
class SummaryRecord:
    """One summary row from one Define-XML contract in a measurement batch."""

    summary_id: str
    batch_id: str
    contract_id: str
    item_ref: str
    raw_value: Any = None
    measurement_id: Optional[str] = None
    define_version: str = ""
    table_oid: str = ""
    item_name: str = ""
    item_kind: str = "measurement"
    subject_id: str = ""
    visit: str = ""
    parameter: str = ""
    presence: str = ""
    received: Optional[bool] = None
    raw_range: Optional[list[str]] = None
    conversion: Optional[dict[str, Any]] = None
    candidate_step: Optional[str] = None
    seq: Optional[int] = None
    row_id: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SummaryRecord":
        data = normalize_keys(data, ROW_KEY_ALIASES)
        known = {f.name for f in fields(cls)}
        kwargs: dict[str, Any] = {}
        extra: dict[str, Any] = {}
        for key, value in data.items():
            if key in known:
                kwargs[key] = value
            else:
                extra[key] = value
        kwargs["extra"] = extra
        if not kwargs.get("summary_id"):
            kwargs["summary_id"] = str(data.get("row_id") or data.get("id") or "")
        if not kwargs.get("row_id"):
            kwargs["row_id"] = str(data.get("row_id") or kwargs.get("summary_id") or "")
        return cls(**kwargs)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("extra", None)
        data.update(self.extra)
        return data


@dataclass
class SignatureRecord:
    """An append-only batch sign-off (批签) record."""

    signature_id: str
    batch_id: str
    signer: str
    signed_at: str = ""
    signed_seq: Optional[int] = None
    scope: dict[str, Any] = field(default_factory=dict)
    digest: str = ""
    digest_alg: str = "sha256"
    state: str = "active"
    replaces: str = ""
    note: str = ""
    source_line: Optional[int] = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SignatureRecord":
        data = normalize_keys(data, SIGNATURE_KEY_ALIASES)
        return cls(
            signature_id=str(data.get("signature_id") or data.get("sig_id") or ""),
            batch_id=str(data.get("batch_id") or ""),
            signer=str(data.get("signer") or data.get("signed_by") or ""),
            signed_at=str(data.get("signed_at") or data.get("timestamp") or ""),
            signed_seq=data.get("signed_seq") if data.get("signed_seq") is not None else data.get("seq"),
            scope=dict(data.get("scope") or {}),
            digest=str(data.get("digest") or data.get("content_digest") or ""),
            digest_alg=str(data.get("digest_alg") or "sha256"),
            state=str(data.get("state") or "active"),
            replaces=str(data.get("replaces") or ""),
            note=str(data.get("note") or ""),
            source_line=data.get("source_line"),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ArchiveEntry:
    """One warehouse out-value with its real numeric type and source clause."""

    entry_id: str
    batch_id: str
    summary_id: str
    contract_id: str
    define_version: str
    table_oid: str
    item_ref: str
    item_name: str
    item_kind: str
    presence: str
    data_type: str
    numeric_type: Optional[str]
    value: Any
    value_exact: Optional[str]
    raw_value: Any
    raw_presence: str
    conversion: Optional[dict[str, Any]]
    raw_range: Optional[list[str]]
    clause: dict[str, Any]
    clauses: list[dict[str, Any]]
    measurement_id: Optional[str]
    resolution_status: str
    candidates: list[dict[str, Any]] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    signature_id: str = ""
    signature_scope: dict[str, Any] = field(default_factory=dict)
    batch_conformant: Optional[bool] = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class MeasurementResolution:
    measurement_id: str
    batch_id: str
    status: str
    common_value: Any = None
    common_value_exact: Optional[str] = None
    numeric_type: Optional[str] = None
    candidates: list[dict[str, Any]] = field(default_factory=list)
    summaries: list[dict[str, Any]] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    entry_ids: list[str] = field(default_factory=list)
    candidate_step: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SignatureVerdict:
    signature_id: str
    batch_id: str
    kind: str
    valid: bool
    reason: str = ""
    covered_rows: int = 0
    expected_digest: str = ""
    actual_digest: str = ""
    scope: dict[str, Any] = field(default_factory=dict)
    signed_at: str = ""
    state: str = "active"
    replaces: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class BatchVerdict:
    batch_id: str
    row_count: int
    status: str = ""
    effective_signature_id: str = ""
    covering_signature_ids: list[str] = field(default_factory=list)
    reviewable_signature_ids: list[str] = field(default_factory=list)
    uncovered_row_ids: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    signatures: list[dict[str, Any]] = field(default_factory=list)
    row_signature_map: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RunStats:
    rows_seen: int = 0
    rows_processed: int = 0
    batches: int = 0
    measurements: int = 0
    entries_written: int = 0
    signatures_checked: int = 0
    bytes_read: int = 0
    row_bytes_read: int = 0
    contract_bytes_read: int = 0
    ledger_bytes_read: int = 0
    cache_bytes_read: int = 0
    reads: int = 0
    peak_tracemalloc_bytes: int = 0
    max_rss_bytes: int = 0
    elapsed_seconds: float = 0.0
    mode: str = "full"
    targeted_batches: list[str] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ReconcileReport:
    entries: list[ArchiveEntry] = field(default_factory=list)
    resolutions: list[MeasurementResolution] = field(default_factory=list)
    batches: list[BatchVerdict] = field(default_factory=list)
    contracts: list[DefineContract] = field(default_factory=list)
    stats: RunStats = field(default_factory=RunStats)
    issues: list[dict[str, Any]] = field(default_factory=list)

    def status_counts(self) -> dict[str, int]:
        counts = {status.value: 0 for status in ReconcileStatus}
        for resolution in self.resolutions:
            counts[resolution.status] = counts.get(resolution.status, 0) + 1
        return counts

    def batch_status_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for batch in self.batches:
            counts[batch.status] = counts.get(batch.status, 0) + 1
        return counts

    def to_dict(self) -> dict[str, Any]:
        return {
            "status_counts": self.status_counts(),
            "batch_status_counts": self.batch_status_counts(),
            "stats": self.stats.to_dict(),
            "entries": [entry.to_dict() for entry in self.entries],
            "resolutions": [resolution.to_dict() for resolution in self.resolutions],
            "batches": [batch.to_dict() for batch in self.batches],
            "contracts": [contract.to_dict() for contract in self.contracts],
            "issues": self.issues,
        }
