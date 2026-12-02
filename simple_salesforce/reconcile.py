"""Versioned, coverage-aware reconciliation of Salesforce customer trees.

The office exports Salesforce customers and their after-sales orders in two
separate page trips.  Each supply-side page carries the fetch interval it read,
the catalog/version it was read from, and the original association scopes it
covers.  Sub-orders can be transferred between customers, so joining the two
exports on a bare customer number duplicates relationships inside one period
and can stitch a tree that never existed.

This module implements the reconciliation rules described by the task:

* Pages are ingested only when they have actually been received
  (``received_at`` / receipt order); supply manifests of not-yet-received
  pages only explain coverage gaps.
* Customer identity is the pair ``(catalog domain, source association
  number)``.  A shared business name - including customer ``12`` present in
  both the old and new domains, or a re-attached object with the same name but
  a different number - never merges identities.
* Absence from a later page is evidence only when that page's covered scopes
  include the order's last association scope.  Absence never proves
  completion: completion requires a positive completed record/event.
* Every confirmed relationship carries ``Provenance`` back to the original
  page version, fetch interval, covered scopes and source association numbers,
  and can be read back from the actual source through a ``SourceReader``.
* Day trees are bitemporal: page intervals bound each binding episode, so a
  late new-catalog page cannot re-attach an order to a new version for a
  historical day.  Published day trees are immutable snapshots.
* The daily single-stream extraction keeps using
  ``Salesforce.query_all_iter`` via :func:`iter_daily_stream_records`.

The module is standard-library only so it can be exercised with the package
test environment without a live Salesforce org.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Set, Tuple, Union

__all__ = [
    "Trip",
    "RelationState",
    "PendingReason",
    "FetchInterval",
    "PageManifest",
    "SourcePage",
    "ReceivedPage",
    "CustomerKey",
    "CustomerEntry",
    "Provenance",
    "BindingObservation",
    "BaselineRecord",
    "CompletionEvidence",
    "BindingRecord",
    "PendingItem",
    "Finding",
    "CoverageAuditEntry",
    "SourceRef",
    "WarehouseRelation",
    "CustomerNode",
    "CustomerTree",
    "OrderReconciliation",
    "ReconciliationReport",
    "Publication",
    "SourceReader",
    "InMemorySourceReader",
    "SalesforceSourceReader",
    "SourceRecordNotFound",
    "ReadBackResult",
    "Reconciler",
    "scope_key",
    "scope_matches",
    "as_date",
    "to_jsonable",
    "report_to_json",
    "iter_daily_stream_records",
    "chunk_records",
    "build_daily_stream_pages",
    "verify_relation_readback",
    "canonical_pages",
    "canonical_inventory",
    "CANONICAL_RECEIVED_AT",
    "CANONICAL_DAY",
    "CANONICAL_HISTORICAL_DAY",
    "build_canonical_reconciler",
    "run_canonical_demo",
    "render_report",
    "main",
]


class Trip(str, Enum):
    """The two export trips plus the independent daily single stream."""

    CUSTOMER_PAGES = "customer_page"
    ORDER_PAGES = "order_page"
    DAILY_STREAM = "daily_stream"


class RelationState(str, Enum):
    """The four confirmable outcomes requested for an affected order."""

    OLD_BINDING = "old_binding"
    NEW_BINDING = "new_binding"
    COMPLETED = "completed"
    PENDING_BACKFILL = "pending_backfill"


class PendingReason(str, Enum):
    AWAITING_PAGE = "awaiting_received_page"
    NO_BINDING_FOR_DAY = "no_binding_for_day"
    CONFLICTING_BINDINGS = "conflicting_bindings"
    CUSTOMER_SOURCE_MISSING = "customer_source_missing"


COMPLETED_STATUSES = frozenset(
    {"completed", "closed", "finished", "done", "完结", "已完结", "已完成", "关闭"}
)

CUSTOMER_NUMBER_FIELDS = (
    "CustomerNumber",
    "CustomerCode",
    "AccountNumber",
    "ParentCustomerNumber",
    "CustomerRef",
    "客户号",
    "关联客户号",
)
CUSTOMER_NAME_FIELDS = (
    "BusinessName",
    "CustomerBusinessName",
    "CustomerName",
    "AccountName",
    "Name",
    "业务名字",
    "客户名称",
    "名称",
)
RECORD_ID_FIELDS = ("Id", "id", "SalesforceId", "RecordId")
ORDER_NUMBER_FIELDS = (
    "OrderNumber",
    "OrderNo",
    "OrderCode",
    "OrderName",
    "WorkOrderNumber",
    "售后单号",
    "工单号",
)
ORDER_KIND_FIELDS = ("OrderKind", "RecordType", "OrderType", "Kind", "类型", "单据类型")
PARENT_NUMBER_FIELDS = (
    "CustomerNumber",
    "CustomerCode",
    "AccountNumber",
    "ParentCustomerNumber",
    "CustomerRef",
    "CustomerIdRef",
    "客户号",
    "关联客户号",
)
PARENT_ID_FIELDS = ("AccountId", "CustomerId", "ParentId", "CustomerRecordId")
PARENT_NAME_FIELDS = (
    "CustomerName",
    "AccountName",
    "CustomerBusinessName",
    "ParentCustomerName",
    "客户业务名",
)
STATUS_FIELDS = ("Status", "OrderStatus", "State", "LifecycleStatus", "状态")
COMPLETED_DATE_FIELDS = (
    "CompletedDate",
    "CompletionDate",
    "ClosedDate",
    "FinishDate",
    "完结日期",
    "完成日期",
)
TRANSFER_DATE_FIELDS = (
    "TransferDate",
    "TransferEffectiveDate",
    "EffectiveDate",
    "TransferredDate",
    "转接日期",
    "转移生效日",
)
EVENT_DATE_FIELDS = (
    "EventDate",
    "BusinessDate",
    "LastModifiedDate",
    "OccurredAt",
    "业务日期",
    "事件日期",
)


def as_date(value: Any) -> Optional[date]:
    """Coerce a date/datetime/ISO string to a ``date``; ``None`` stays ``None``."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        for fmt in ("%Y/%m/%d", "%d/%m/%Y", "%Y%m%d"):
            try:
                return datetime.strptime(text, fmt).date()
            except ValueError:
                continue
    return None


def as_cutoff_key(value: Any) -> str:
    """Normalize a receipt cutoff to a comparable ISO-ish string."""
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat(sep=" ", timespec="seconds")
    if isinstance(value, date):
        return value.isoformat() + " 23:59:59"
    return str(value).strip().replace("T", " ")[:19]


def _first_present(row: Dict[str, Any], fields: Sequence[str]) -> Any:
    for field_name in fields:
        if field_name in row and row[field_name] not in (None, ""):
            return row[field_name]
    return None


def scope_key(domain: str, number: str) -> str:
    """Build the canonical original-association scope key."""
    return f"{domain}::{number}"


def scope_matches(spec: str, domain: str, number: str) -> bool:
    """Match a covered-scope spec against a ``(domain, source number)`` pair.

    Supported specs: exact ``DOMAIN::NUMBER``, domain wildcard
    ``DOMAIN::*``, numeric range ``DOMAIN::1..99`` and the global ``*``/
    ``ALL`` scope.
    """
    spec = (spec or "").strip()
    if spec in ("*", "ALL", "all"):
        return True
    if "::" not in spec:
        return spec == str(number)
    spec_domain, spec_target = spec.split("::", 1)
    if spec_domain != domain:
        return False
    if spec_target in ("*", ""):
        return True
    if ".." in spec_target:
        low_text, high_text = spec_target.split("..", 1)
        try:
            return int(low_text) <= int(str(number)) <= int(high_text)
        except ValueError:
            return False
    return spec_target == str(number)


@dataclass(frozen=True)
class FetchInterval:
    """The per-page fetch interval (watermark/window) supplied by the source."""

    start: Optional[date] = None
    end: Optional[date] = None
    label: str = ""

    def contains(self, day: date) -> bool:
        if self.start is not None and day < self.start:
            return False
        if self.end is not None and day > self.end:
            return False
        return True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "start": self.start.isoformat() if self.start else None,
            "end": self.end.isoformat() if self.end else None,
            "label": self.label,
        }


@dataclass(frozen=True)
class PageManifest:
    """Supply-side metadata for one exported page.

    ``version`` is the catalog/extract version the page was read from,
    ``interval`` is the fetch interval of the page and ``covered_scopes`` are
    the original association ranges covered up to/by this page.
    """

    page_id: str
    trip: str
    version: str
    page_sequence: int
    domain: str
    catalog_phase: str
    interval: FetchInterval
    covered_scopes: Tuple[str, ...] = ()
    supplier: str = "supply-side-export"
    source_object: str = ""
    query: str = ""

    def covers_scope(self, scope: str) -> bool:
        if not self.covered_scopes:
            return False
        domain, _, number = scope.partition("::")
        return any(scope_matches(spec, domain, number) for spec in self.covered_scopes)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "page_id": self.page_id,
            "trip": self.trip,
            "version": self.version,
            "page_sequence": self.page_sequence,
            "domain": self.domain,
            "catalog_phase": self.catalog_phase,
            "interval": self.interval.to_dict(),
            "covered_scopes": list(self.covered_scopes),
            "supplier": self.supplier,
            "source_object": self.source_object,
            "query": self.query,
        }


@dataclass
class SourcePage:
    """One page of raw source rows together with its manifest."""

    manifest: PageManifest
    records: List[Dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class ReceivedPage:
    page: SourcePage
    receipt_seq: int
    received_at: str


@dataclass(frozen=True)
class CustomerKey:
    """Stable customer identity within the export universe.

    The domain (old/new catalog) is part of the key; a business name is an
    attribute and never part of identity.
    """

    domain: str
    number: str

    def __str__(self) -> str:
        return scope_key(self.domain, self.number)


@dataclass(frozen=True)
class CustomerEntry:
    key: CustomerKey
    business_name: str
    salesforce_id: str
    page_id: str
    version: str


@dataclass(frozen=True)
class Provenance:
    """Everything needed to read a relationship back to its original page."""

    page_id: str
    trip: str
    version: str
    page_sequence: int
    domain: str
    catalog_phase: str
    interval: Dict[str, Any]
    covered_scopes: Tuple[str, ...]
    source_record_id: str
    source_object: str
    received_at: str
    receipt_seq: int
    source_association_numbers: Dict[str, str] = field(default_factory=dict)
    query: str = ""

    @classmethod
    def from_observation(
        cls,
        observation: "BindingObservation",
        received_at: str,
        receipt_seq: int,
    ) -> "Provenance":
        manifest = observation.page
        numbers = {
            "order_number": observation.order_number or observation.order_id,
            "order_record_id": observation.source_record_id,
            "customer_domain": observation.parent.domain,
            "customer_number": observation.parent.number,
            "customer_name_seen": observation.parent_name_seen or "",
        }
        if observation.parent_salesforce_id:
            numbers["customer_salesforce_id"] = observation.parent_salesforce_id
        return cls(
            page_id=manifest.page_id,
            trip=manifest.trip,
            version=manifest.version,
            page_sequence=manifest.page_sequence,
            domain=manifest.domain,
            catalog_phase=manifest.catalog_phase,
            interval=manifest.interval.to_dict(),
            covered_scopes=tuple(manifest.covered_scopes),
            source_record_id=observation.source_record_id,
            source_object=manifest.source_object,
            received_at=received_at,
            receipt_seq=receipt_seq,
            source_association_numbers=numbers,
            query=manifest.query,
        )

    def to_dict(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)


@dataclass(frozen=True)
class BindingObservation:
    """One order-to-customer association as seen in one received page row."""

    order_id: str
    order_number: str
    order_kind: str
    parent: CustomerKey
    parent_name_seen: str
    parent_salesforce_id: str
    status: str
    completion_date: Optional[date]
    event_date: Optional[date]
    valid_from: Optional[date]
    valid_to: Optional[date]
    page: PageManifest
    source_record_id: str
    raw: Dict[str, Any] = field(default_factory=dict, compare=False)
    channel: str = "export_page"

    def episode_covers(self, day: date) -> bool:
        start = self.valid_from
        end = self.valid_to
        if start is None:
            start = self.page.interval.start
        if end is None:
            end = self.page.interval.end
        if start is not None and day < start:
            return False
        if end is not None and day > end:
            return False
        return True


@dataclass(frozen=True)
class BaselineRecord:
    """A record from the independent complete sub-channel (daily stream)."""

    order_id: str
    order_number: str
    event_type: str
    status: str
    event_date: Optional[date]
    detail: str
    page: PageManifest
    source_record_id: str
    raw: Dict[str, Any] = field(default_factory=dict, compare=False)


@dataclass(frozen=True)
class CompletionEvidence:
    order_id: str
    completed_date: Optional[date]
    status: str
    provenance: Provenance

    def to_dict(self) -> Dict[str, Any]:
        return {
            "order_id": self.order_id,
            "completed_date": self.completed_date.isoformat()
            if self.completed_date
            else None,
            "status": self.status,
            "provenance": self.provenance.to_dict(),
        }


@dataclass(frozen=True)
class BindingRecord:
    """A confirmed old/new binding episode with full provenance."""

    order_id: str
    order_number: str
    order_kind: str
    customer: CustomerKey
    business_name: str
    state: RelationState
    valid_from: Optional[str]
    valid_to: Optional[str]
    provenance: Provenance
    directory_verified: bool = False
    evidence_role: str = "page"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "order_id": self.order_id,
            "order_number": self.order_number,
            "order_kind": self.order_kind,
            "customer": str(self.customer),
            "customer_domain": self.customer.domain,
            "customer_number": self.customer.number,
            "business_name": self.business_name,
            "state": self.state.value,
            "valid_from": self.valid_from,
            "valid_to": self.valid_to,
            "directory_verified": self.directory_verified,
            "evidence_role": self.evidence_role,
            "provenance": self.provenance.to_dict(),
        }


@dataclass(frozen=True)
class PendingItem:
    order_id: str
    order_number: str
    order_kind: str
    reason: PendingReason
    detail: str
    last_known_binding: Optional[BindingRecord]
    missing_page_ids: Tuple[str, ...]
    uncovered_scopes: Tuple[str, ...]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "order_id": self.order_id,
            "order_number": self.order_number,
            "order_kind": self.order_kind,
            "reason": self.reason.value,
            "detail": self.detail,
            "last_known_binding": self.last_known_binding.to_dict()
            if self.last_known_binding
            else None,
            "missing_page_ids": list(self.missing_page_ids),
            "uncovered_scopes": list(self.uncovered_scopes),
        }


@dataclass(frozen=True)
class Finding:
    code: str
    severity: str
    message: str
    order_id: str = ""
    provenance: Optional[Provenance] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "message": self.message,
            "order_id": self.order_id,
            "provenance": self.provenance.to_dict() if self.provenance else None,
        }


@dataclass(frozen=True)
class CoverageAuditEntry:
    """Why an order was/was not inferable from absence in a later page."""

    order_id: str
    absent_from_page_id: str
    page_version: str
    page_sequence: int
    page_covered_scopes: Tuple[str, ...]
    last_scope: str
    in_scope: bool
    inference: str

    def to_dict(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)


@dataclass(frozen=True)
class SourceRef:
    source_object: str
    record_id: str

    def to_dict(self) -> Dict[str, Any]:
        return {"source_object": self.source_object, "record_id": self.record_id}


@dataclass(frozen=True)
class WarehouseRelation:
    """One relationship eligible for the warehouse, with read-back evidence."""

    relation_id: str
    day: date
    order_id: str
    order_number: str
    order_kind: str
    customer: CustomerKey
    business_name: str
    state: RelationState
    provenance: Provenance
    read_back_ref: SourceRef
    warehouse_eligible: bool = True
    directory_verified: bool = False
    supporting_provenance: Tuple[Provenance, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "relation_id": self.relation_id,
            "day": self.day.isoformat(),
            "order_id": self.order_id,
            "order_number": self.order_number,
            "order_kind": self.order_kind,
            "customer": str(self.customer),
            "customer_domain": self.customer.domain,
            "customer_number": self.customer.number,
            "business_name": self.business_name,
            "state": self.state.value,
            "warehouse_eligible": self.warehouse_eligible,
            "directory_verified": self.directory_verified,
            "provenance": self.provenance.to_dict(),
            "supporting_provenance": [p.to_dict() for p in self.supporting_provenance],
            "read_back_ref": self.read_back_ref.to_dict(),
        }


@dataclass
class CustomerNode:
    customer: CustomerKey
    business_name: str
    salesforce_id: str
    directory_page_id: str
    relations: List[WarehouseRelation] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "customer": str(self.customer),
            "customer_domain": self.customer.domain,
            "customer_number": self.customer.number,
            "business_name": self.business_name,
            "salesforce_id": self.salesforce_id,
            "directory_page_id": self.directory_page_id,
            "relations": [relation.to_dict() for relation in self.relations],
        }


@dataclass
class CustomerTree:
    day: date
    nodes: List[CustomerNode] = field(default_factory=list)

    def relations(self) -> List[WarehouseRelation]:
        return [relation for node in self.nodes for relation in node.relations]

    def node_for(self, key: CustomerKey) -> Optional[CustomerNode]:
        for node in self.nodes:
            if node.customer == key:
                return node
        return None

    def to_dict(self) -> Dict[str, Any]:
        return {"day": self.day.isoformat(), "nodes": [n.to_dict() for n in self.nodes]}


@dataclass
class OrderReconciliation:
    order_id: str
    order_number: str
    order_kind: str
    classification: RelationState
    review_scope: str
    active_relation: Optional[WarehouseRelation] = None
    old_bindings: List[BindingRecord] = field(default_factory=list)
    new_bindings: List[BindingRecord] = field(default_factory=list)
    completion: Optional[CompletionEvidence] = None
    pending: Optional[PendingItem] = None
    findings: List[Finding] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "order_id": self.order_id,
            "order_number": self.order_number,
            "order_kind": self.order_kind,
            "classification": self.classification.value,
            "review_scope": self.review_scope,
            "active_relation": self.active_relation.to_dict()
            if self.active_relation
            else None,
            "old_bindings": [b.to_dict() for b in self.old_bindings],
            "new_bindings": [b.to_dict() for b in self.new_bindings],
            "completion": self.completion.to_dict() if self.completion else None,
            "pending": self.pending.to_dict() if self.pending else None,
            "findings": [f.to_dict() for f in self.findings],
        }


@dataclass
class ReconciliationReport:
    day: date
    receipt_cutoff: Optional[str]
    tree: CustomerTree
    old_bindings: List[BindingRecord]
    new_bindings: List[BindingRecord]
    completed: List[CompletionEvidence]
    pending_backfill: List[PendingItem]
    order_results: List[OrderReconciliation]
    findings: List[Finding]
    coverage_audit: List[CoverageAuditEntry]
    baseline_summary: Dict[str, Any]
    source_versions: List[Dict[str, Any]]

    def bucket(self, state: RelationState) -> List[Any]:
        if state is RelationState.OLD_BINDING:
            return self.old_bindings
        if state is RelationState.NEW_BINDING:
            return self.new_bindings
        if state is RelationState.COMPLETED:
            return self.completed
        return self.pending_backfill

    def to_dict(self) -> Dict[str, Any]:
        return {
            "day": self.day.isoformat(),
            "receipt_cutoff": self.receipt_cutoff,
            "tree": self.tree.to_dict(),
            "old_bindings": [b.to_dict() for b in self.old_bindings],
            "new_bindings": [b.to_dict() for b in self.new_bindings],
            "completed": [c.to_dict() for c in self.completed],
            "pending_backfill": [p.to_dict() for p in self.pending_backfill],
            "order_results": [o.to_dict() for o in self.order_results],
            "findings": [f.to_dict() for f in self.findings],
            "coverage_audit": [a.to_dict() for a in self.coverage_audit],
            "baseline_summary": self.baseline_summary,
            "source_versions": self.source_versions,
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(to_jsonable(self.to_dict()), ensure_ascii=False, indent=indent)


@dataclass(frozen=True)
class Publication:
    publication_id: str
    day: date
    published_at: str
    tree: CustomerTree
    relations: Tuple[WarehouseRelation, ...]
    source_versions: Tuple[Dict[str, Any], ...]
    note: str = ""


class SourceRecordNotFound(KeyError):
    """Raised when a source reader cannot read back a referenced record."""


class SourceReader:
    """Protocol for reading the actual source row behind a provenance ref."""

    def read_record(self, ref: SourceRef) -> Dict[str, Any]:
        raise NotImplementedError


class InMemorySourceReader(SourceReader):
    """Source reader backed by the raw rows captured on ingested pages."""

    def __init__(self, records: Optional[Dict[Tuple[str, str], Dict[str, Any]]] = None):
        self._records: Dict[Tuple[str, str], Dict[str, Any]] = dict(records or {})

    @classmethod
    def from_pages(cls, pages: Iterable[SourcePage]) -> "InMemorySourceReader":
        records: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for page in pages:
            object_name = page.manifest.source_object or "SourceRecord"
            for row in page.records:
                record_id = str(_first_present(row, RECORD_ID_FIELDS) or "")
                records[(object_name, record_id)] = row
        return cls(records)

    def add_record(self, source_object: str, record_id: str, row: Dict[str, Any]) -> None:
        self._records[(source_object, record_id)] = row

    def read_record(self, ref: SourceRef) -> Dict[str, Any]:
        try:
            return dict(self._records[(ref.source_object, ref.record_id)])
        except KeyError as exc:
            raise SourceRecordNotFound(
                f"no source row for {ref.source_object}/{ref.record_id}"
            ) from exc


class SalesforceSourceReader(SourceReader):
    """Read-back through a ``simple_salesforce`` client via ``query_all_iter``."""

    def __init__(self, client: Any, fields: str = "Id, Name"):
        self.client = client
        self.fields = fields

    def read_record(self, ref: SourceRef) -> Dict[str, Any]:
        from simple_salesforce.format import format_soql

        soql = format_soql(
            "SELECT {fields} FROM {object_name} WHERE Id = {record_id}".format(
                fields=self.fields,
                object_name=ref.source_object or "Account",
                record_id="{}",
            ),
            ref.record_id,
        )
        rows = list(self.client.query_all_iter(soql))
        if not rows:
            raise SourceRecordNotFound(
                f"Salesforce returned no record for {ref.source_object}/{ref.record_id}"
            )
        return rows[0]


@dataclass(frozen=True)
class ReadBackResult:
    ok: bool
    ref: SourceRef
    record: Dict[str, Any]
    checks: Tuple[Tuple[str, bool, str], ...]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "ref": self.ref.to_dict(),
            "record": to_jsonable(self.record),
            "checks": [{"check": name, "passed": passed, "detail": detail}
                       for name, passed, detail in self.checks],
        }


def to_jsonable(value: Any) -> Any:
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {k: to_jsonable(v) for k, v in dataclasses.asdict(value).items()}
    if isinstance(value, dict):
        return {str(k): to_jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_jsonable(v) for v in value]
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    return value


def report_to_json(report: ReconciliationReport, indent: int = 2) -> str:
    return report.to_json(indent=indent)


def iter_daily_stream_records(
    client: Any, query: str, include_deleted: bool = False, **kwargs: Any
) -> Iterator[Dict[str, Any]]:
    """Lazy daily single-stream extraction using ``query_all_iter``.

    The daily order flow keeps the streaming iterator: records are yielded
    page by page instead of materialising the whole result set.  Any
    duck-typed client exposing ``query_all_iter`` (including the real
    :class:`simple_salesforce.Salesforce`) works.
    """
    return client.query_all_iter(query, include_deleted=include_deleted, **kwargs)


def chunk_records(
    records: Iterable[Dict[str, Any]], chunk_size: int
) -> Iterator[List[Dict[str, Any]]]:
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")
    chunk: List[Dict[str, Any]] = []
    for record in records:
        chunk.append(record)
        if len(chunk) >= chunk_size:
            yield chunk
            chunk = []
    if chunk:
        yield chunk


def build_daily_stream_pages(
    client: Any,
    query: str,
    manifest: PageManifest,
    chunk_size: int = 500,
) -> Iterator[SourcePage]:
    """Consume the daily ``query_all_iter`` stream into manifest-backed pages.

    The supply-side version/interval/coverage metadata stays with the
    manifest; the iterator itself is the unchanged ``query_all_iter`` path.
    """
    stream = iter_daily_stream_records(client, query)
    for index, chunk in enumerate(chunk_records(stream, chunk_size), start=1):
        page_manifest = dataclasses.replace(
            manifest,
            page_id=f"{manifest.page_id}-chunk-{index}",
            page_sequence=manifest.page_sequence + index - 1,
            query=query,
        )
        yield SourcePage(manifest=page_manifest, records=list(chunk))


def verify_relation_readback(
    relation: WarehouseRelation, reader: SourceReader
) -> ReadBackResult:
    """Re-read the originating source row and check the association numbers."""
    record = reader.read_record(relation.read_back_ref)
    numbers = relation.provenance.source_association_numbers
    checks: List[Tuple[str, bool, str]] = []

    record_id = str(_first_present(record, RECORD_ID_FIELDS) or "")
    checks.append(
        (
            "source_record_id",
            record_id == relation.provenance.source_record_id,
            f"record Id {record_id!r} vs provenance "
            f"{relation.provenance.source_record_id!r}",
        )
    )

    order_number = str(_first_present(record, ORDER_NUMBER_FIELDS) or "")
    expected_order = numbers.get("order_number", "")
    if expected_order:
        checks.append(
            (
                "order_number",
                order_number == expected_order or relation.order_id == expected_order,
                f"source order {order_number!r} vs {expected_order!r}",
            )
        )

    parent_number = str(_first_present(record, PARENT_NUMBER_FIELDS) or "")
    checks.append(
        (
            "customer_association_number",
            parent_number == relation.customer.number,
            f"source customer number {parent_number!r} vs binding "
            f"{relation.customer.number!r} in domain {relation.customer.domain!r}",
        )
    )

    return ReadBackResult(
        ok=all(passed for _, passed, _ in checks),
        ref=relation.read_back_ref,
        record=record,
        checks=tuple(checks),
    )


class Reconciler:
    """Ingest received pages and reconcile versioned customer trees for a day."""

    def __init__(
        self,
        inventory: Optional[Sequence[PageManifest]] = None,
        crosswalks: Optional[Sequence[Dict[str, Any]]] = None,
    ) -> None:
        self.pages: List[ReceivedPage] = []
        self.customer_entries: List[Tuple[CustomerEntry, str, int]] = []
        self.observations: List[Tuple[BindingObservation, str, int]] = []
        self.baseline_records: List[Tuple[BaselineRecord, str, int]] = []
        self.inventory: Dict[str, PageManifest] = {m.page_id: m for m in inventory or ()}
        self.crosswalks: List[Dict[str, Any]] = list(crosswalks or [])
        self.publications: Dict[date, Publication] = {}
        self.revisions: Dict[date, List[Publication]] = {}
        self._receipt_seq = 0

    # ------------------------------------------------------------------ ingest
    def ingest_page(self, page: SourcePage, received_at: Optional[str] = None) -> ReceivedPage:
        """Stamp actual receipt order and normalize the page's rows."""
        self._receipt_seq += 1
        seq = self._receipt_seq
        at = received_at or f"receipt-{seq:04d}"
        received = ReceivedPage(page=page, receipt_seq=seq, received_at=at)
        self.pages.append(received)

        manifest = page.manifest
        if manifest.trip == Trip.CUSTOMER_PAGES.value:
            for row in page.records:
                number = _first_present(row, CUSTOMER_NUMBER_FIELDS)
                if number is None:
                    continue
                entry = CustomerEntry(
                    key=CustomerKey(domain=manifest.domain, number=str(number)),
                    business_name=str(
                        _first_present(row, CUSTOMER_NAME_FIELDS) or ""
                    ),
                    salesforce_id=str(_first_present(row, RECORD_ID_FIELDS) or ""),
                    page_id=manifest.page_id,
                    version=manifest.version,
                )
                self.customer_entries.append((entry, at, seq))
        elif manifest.trip == Trip.ORDER_PAGES.value:
            for row in page.records:
                observation = self._normalize_order_row(row, manifest, channel="export_page")
                if observation is not None:
                    self.observations.append((observation, at, seq))
        elif manifest.trip == Trip.DAILY_STREAM.value:
            for row in page.records:
                self.baseline_records.append(
                    (self._normalize_baseline_row(row, manifest), at, seq)
                )
                observation = self._normalize_order_row(row, manifest, channel="daily_stream")
                if observation is not None and observation.parent is not None:
                    self.observations.append((observation, at, seq))
        else:
            raise ValueError(f"unknown page trip {manifest.trip!r}")
        return received

    def add_inventory_page(self, manifest: PageManifest) -> None:
        """Register a supply-side page manifest that has not been received yet."""
        self.inventory[manifest.page_id] = manifest

    def add_crosswalk(self, crosswalk: Dict[str, Any]) -> None:
        """Register an evidenced domain identity mapping (never name-inferred)."""
        self.crosswalks.append(crosswalk)

    @staticmethod
    def _normalize_order_row(
        row: Dict[str, Any], manifest: PageManifest, channel: str
    ) -> Optional[BindingObservation]:
        order_number = str(_first_present(row, ORDER_NUMBER_FIELDS) or "")
        record_id = str(_first_present(row, RECORD_ID_FIELDS) or order_number)
        if not order_number and not record_id:
            return None
        order_id = order_number or record_id
        parent_number = _first_present(row, PARENT_NUMBER_FIELDS)
        if parent_number is None:
            return None
        parent = CustomerKey(domain=manifest.domain, number=str(parent_number))
        status_value = str(_first_present(row, STATUS_FIELDS) or "")
        completion_date = as_date(_first_present(row, COMPLETED_DATE_FIELDS))
        transfer_date = as_date(_first_present(row, TRANSFER_DATE_FIELDS))
        event_date = as_date(_first_present(row, EVENT_DATE_FIELDS))
        interval_start = manifest.interval.start
        interval_end = manifest.interval.end
        valid_from = transfer_date or interval_start
        valid_to = interval_end
        return BindingObservation(
            order_id=order_id,
            order_number=order_number or order_id,
            order_kind=str(_first_present(row, ORDER_KIND_FIELDS) or "after_sales"),
            parent=parent,
            parent_name_seen=str(_first_present(row, PARENT_NAME_FIELDS) or ""),
            parent_salesforce_id=str(_first_present(row, PARENT_ID_FIELDS) or ""),
            status=status_value,
            completion_date=completion_date,
            event_date=event_date,
            valid_from=valid_from,
            valid_to=valid_to,
            page=manifest,
            source_record_id=record_id,
            raw=dict(row),
            channel=channel,
        )

    @staticmethod
    def _normalize_baseline_row(
        row: Dict[str, Any], manifest: PageManifest
    ) -> BaselineRecord:
        order_number = str(_first_present(row, ORDER_NUMBER_FIELDS) or "")
        record_id = str(_first_present(row, RECORD_ID_FIELDS) or order_number)
        event_type = str(
            row.get("EventType")
            or row.get("event_type")
            or ("status" if _first_present(row, STATUS_FIELDS) else "record")
        )
        return BaselineRecord(
            order_id=order_number or record_id,
            order_number=order_number or record_id,
            event_type=event_type,
            status=str(_first_present(row, STATUS_FIELDS) or ""),
            event_date=as_date(
                _first_present(
                    row,
                    COMPLETED_DATE_FIELDS + TRANSFER_DATE_FIELDS + EVENT_DATE_FIELDS,
                )
            ),
            detail=str(row.get("Detail") or row.get("detail") or ""),
            page=manifest,
            source_record_id=record_id,
            raw=dict(row),
        )

    # ------------------------------------------------------------- visibility
    def _visible_observations(
        self, cutoff_key: str
    ) -> List[Tuple[BindingObservation, str, int]]:
        if not cutoff_key:
            return list(self.observations)
        return [item for item in self.observations if as_cutoff_key(item[1]) <= cutoff_key]

    def _visible_customer_entries(
        self, cutoff_key: str
    ) -> List[Tuple[CustomerEntry, str, int]]:
        if not cutoff_key:
            return list(self.customer_entries)
        return [item for item in self.customer_entries if as_cutoff_key(item[1]) <= cutoff_key]

    def _visible_baseline(
        self, cutoff_key: str
    ) -> List[Tuple[BaselineRecord, str, int]]:
        if not cutoff_key:
            return list(self.baseline_records)
        return [item for item in self.baseline_records if as_cutoff_key(item[1]) <= cutoff_key]

    def _visible_pages(self, cutoff_key: str) -> List[ReceivedPage]:
        if not cutoff_key:
            return list(self.pages)
        return [p for p in self.pages if as_cutoff_key(p.received_at) <= cutoff_key]

    def source_reader(self) -> InMemorySourceReader:
        return InMemorySourceReader.from_pages(rp.page for rp in self.pages)

    # ------------------------------------------------------------ reconciliation
    def reconcile_day(
        self,
        day: date | str,
        receipt_cutoff: Optional[Union[str, datetime, date]] = None,
        affected_scopes: Optional[Sequence[str]] = None,
        review_order_ids: Optional[Sequence[str]] = None,
    ) -> ReconciliationReport:
        target_day = day if isinstance(day, date) else as_date(day)
        if target_day is None:
            raise ValueError(f"unparseable reconciliation day {day!r}")
        cutoff_key = as_cutoff_key(receipt_cutoff) if receipt_cutoff is not None else ""

        visible_obs = self._visible_observations(cutoff_key)
        visible_customers = self._visible_customer_entries(cutoff_key)
        visible_baseline = self._visible_baseline(cutoff_key)
        visible_pages = self._visible_pages(cutoff_key)

        directory = self._build_directory(visible_customers)
        findings: List[Finding] = []
        findings.extend(self._name_collision_findings(directory))

        all_order_ids = self._candidate_order_ids(visible_obs, visible_baseline)
        scope_map: Dict[str, Set[str]] = {}
        for observation, _at, _seq in visible_obs:
            scope_map.setdefault(observation.order_id, set()).add(
                scope_key(observation.parent.domain, observation.parent.number)
            )
        review_set = set(review_order_ids) if review_order_ids is not None else None
        affected_set = set(affected_scopes or ())
        if review_set is not None:
            order_ids = [oid for oid in all_order_ids if oid in review_set]
        elif affected_set:
            order_ids = [
                oid
                for oid in all_order_ids
                if scope_map.get(oid, set()) & affected_set
            ]
        else:
            order_ids = list(all_order_ids)

        coverage_audit = self._audit_absences(visible_obs, visible_pages)

        old_bindings: List[BindingRecord] = []
        new_bindings: List[BindingRecord] = []
        completed: List[CompletionEvidence] = []
        pending: List[PendingItem] = []
        order_results: List[OrderReconciliation] = []
        tree_nodes: Dict[CustomerKey, CustomerNode] = {}

        for order_id in sorted(order_ids):
            obs_for_order = [item for item in visible_obs if item[0].order_id == order_id]
            baseline_for_order = [
                item for item in visible_baseline if item[0].order_id == order_id
            ]
            order_kind = (
                obs_for_order[0][0].order_kind
                if obs_for_order
                else (baseline_for_order[0][0].event_type if baseline_for_order else "order")
            )
            scopes_for_order = scope_map.get(order_id, set())
            is_reviewed = (
                review_set is not None and order_id in review_set
            ) or (not affected_set) or bool(scopes_for_order & affected_set)
            review_scope = "revamp_affected" if is_reviewed else "baseline_only"

            history_old, history_new, history_findings = self._binding_history(
                order_id, obs_for_order, directory
            )
            old_bindings.extend(history_old)
            new_bindings.extend(history_new)

            completion = self._find_completion(
                order_id, target_day, obs_for_order, baseline_for_order
            )

            day_episodes = [
                item for item in obs_for_order if item[0].episode_covers(target_day)
            ]

            result_findings: List[Finding] = list(history_findings)
            if completion is not None:
                completed.append(completion)
                classification = RelationState.COMPLETED
                active_relation = None
                pending_item = None
                result_findings.extend(
                    self._completion_scope_findings(order_id, completion, obs_for_order)
                )
            else:
                active_relation, pending_item, day_findings = self._resolve_day_binding(
                    order_id,
                    order_kind,
                    target_day,
                    day_episodes,
                    obs_for_order,
                    visible_pages,
                    directory,
                    cutoff_key,
                )
                result_findings.extend(day_findings)
                if active_relation is not None:
                    classification = active_relation.state
                    self._attach_tree_node(tree_nodes, active_relation, directory)
                else:
                    classification = RelationState.PENDING_BACKFILL
                    assert pending_item is not None
                    pending.append(pending_item)

            if review_scope == "baseline_only":
                result_findings.append(
                    Finding(
                        code="outside_affected_scope",
                        severity="info",
                        message=(
                            f"order {order_id} is outside the parent-revamp affected "
                            "scopes; covered by the complete daily sub-channel only"
                        ),
                        order_id=order_id,
                    )
                )

            order_results.append(
                OrderReconciliation(
                    order_id=order_id,
                    order_number=obs_for_order[0][0].order_number
                    if obs_for_order
                    else (baseline_for_order[0][0].order_number or order_id),
                    order_kind=order_kind,
                    classification=classification,
                    review_scope=review_scope,
                    active_relation=active_relation,
                    old_bindings=history_old,
                    new_bindings=history_new,
                    completion=completion,
                    pending=pending_item,
                    findings=result_findings,
                )
            )
            findings.extend(result_findings)

        tree = CustomerTree(day=target_day, nodes=list(tree_nodes.values()))
        source_versions = [
            received.page.manifest.to_dict()
            | {"received_at": received.received_at, "receipt_seq": received.receipt_seq}
            for received in visible_pages
        ]
        baseline_summary = self._baseline_summary(visible_baseline, target_day)

        return ReconciliationReport(
            day=target_day,
            receipt_cutoff=(cutoff_key or None),
            tree=tree,
            old_bindings=self._dedupe_bindings(old_bindings),
            new_bindings=self._dedupe_bindings(new_bindings),
            completed=completed,
            pending_backfill=pending,
            order_results=order_results,
            findings=self._dedupe_findings(findings),
            coverage_audit=coverage_audit,
            baseline_summary=baseline_summary,
            source_versions=source_versions,
        )

    # ------------------------------------------------------------- helpers
    def _build_directory(
        self, customer_wrappers: Sequence[Tuple[CustomerEntry, str, int]]
    ) -> Dict[CustomerKey, CustomerEntry]:
        directory: Dict[CustomerKey, CustomerEntry] = {}
        for entry, _at, _seq in customer_wrappers:
            directory.setdefault(entry.key, entry)
        for crosswalk in self.crosswalks:
            source = CustomerKey(
                domain=str(crosswalk["from_domain"]),
                number=str(crosswalk["from_number"]),
            )
            target = CustomerKey(
                domain=str(crosswalk["to_domain"]),
                number=str(crosswalk["to_number"]),
            )
            if source in directory and target not in directory:
                source_entry = directory[source]
                directory[target] = CustomerEntry(
                    key=target,
                    business_name=source_entry.business_name,
                    salesforce_id=str(crosswalk.get("to_salesforce_id", "")),
                    page_id=str(crosswalk.get("page_id", "crosswalk")),
                    version=str(crosswalk.get("version", "crosswalk")),
                )
        return directory

    @staticmethod
    def _name_collision_findings(directory: Dict[CustomerKey, CustomerEntry]) -> List[Finding]:
        by_name: Dict[str, List[CustomerEntry]] = {}
        for entry in directory.values():
            if entry.business_name:
                by_name.setdefault(entry.business_name, []).append(entry)
        findings: List[Finding] = []
        for name, entries in by_name.items():
            distinct_keys = {entry.key for entry in entries}
            if len(distinct_keys) > 1:
                keys = ", ".join(str(key) for key in sorted(distinct_keys, key=str))
                findings.append(
                    Finding(
                        code="same_business_name_distinct_identities",
                        severity="warning",
                        message=(
                            f"business name {name!r} is shared by distinct source "
                            f"identities {keys}; identity stays keyed by domain and "
                            "source association number"
                        ),
                    )
                )
        return findings

    @staticmethod
    def _candidate_order_ids(
        obs: Sequence[Tuple[BindingObservation, str, int]],
        baseline: Sequence[Tuple[BaselineRecord, str, int]],
    ) -> List[str]:
        ids = {item[0].order_id for item in obs}
        ids.update(item[0].order_id for item in baseline)
        return sorted(ids)

    def _binding_history(
        self,
        order_id: str,
        obs_for_order: Sequence[Tuple[BindingObservation, str, int]],
        directory: Dict[CustomerKey, CustomerEntry],
    ) -> Tuple[List[BindingRecord], List[BindingRecord], List[Finding]]:
        old_records: List[BindingRecord] = []
        new_records: List[BindingRecord] = []
        history_findings: List[Finding] = []
        for observation, at, seq in obs_for_order:
            provenance = Provenance.from_observation(observation, at, seq)
            entry = directory.get(observation.parent)
            business_name = (
                entry.business_name if entry else observation.parent_name_seen
            )
            verified = entry is not None
            if not verified and observation.parent_name_seen:
                history_findings.append(
                    Finding(
                        code="customer_directory_page_not_received",
                        severity="info",
                        message=(
                            f"order {order_id} binding {observation.parent} is backed by "
                            "the order page association number; the matching customer "
                            "page version has not been received at this cutoff"
                        ),
                        order_id=order_id,
                        provenance=provenance,
                    )
                )
            state = (
                RelationState.NEW_BINDING
                if observation.page.catalog_phase == "new"
                else RelationState.OLD_BINDING
            )
            record = BindingRecord(
                order_id=order_id,
                order_number=observation.order_number,
                order_kind=observation.order_kind,
                customer=observation.parent,
                business_name=business_name,
                state=state,
                valid_from=(
                    observation.valid_from.isoformat()
                    if observation.valid_from
                    else None
                ),
                valid_to=(
                    observation.valid_to.isoformat()
                    if observation.valid_to
                    else None
                ),
                provenance=provenance,
                directory_verified=verified,
                evidence_role=observation.channel,
            )
            if state is RelationState.NEW_BINDING:
                new_records.append(record)
            else:
                old_records.append(record)
        return old_records, new_records, history_findings

    @staticmethod
    def _find_completion(
        order_id: str,
        day: date,
        obs_for_order: Sequence[Tuple[BindingObservation, str, int]],
        baseline_for_order: Sequence[Tuple[BaselineRecord, str, int]],
    ) -> Optional[CompletionEvidence]:
        candidates: List[Tuple[date, int, Provenance, str, str]] = []
        for observation, at, seq in obs_for_order:
            is_completed_status = (
                observation.status.strip().lower() in COMPLETED_STATUSES
                or observation.status in COMPLETED_STATUSES
            )
            if is_completed_status:
                completed_date = observation.completion_date or observation.event_date
                if completed_date is not None and completed_date <= day:
                    candidates.append(
                        (
                            completed_date,
                            1 if observation.channel == "export_page" else 0,
                            Provenance.from_observation(observation, at, seq),
                            observation.status,
                            observation.source_record_id,
                        )
                    )
        for record, at, seq in baseline_for_order:
            if record.status.strip().lower() in COMPLETED_STATUSES or record.status in COMPLETED_STATUSES:
                completed_date = record.event_date
                if completed_date is not None and completed_date <= day:
                    provenance = Provenance(
                        page_id=record.page.page_id,
                        trip=record.page.trip,
                        version=record.page.version,
                        page_sequence=record.page.page_sequence,
                        domain=record.page.domain,
                        catalog_phase=record.page.catalog_phase,
                        interval=record.page.interval.to_dict(),
                        covered_scopes=tuple(record.page.covered_scopes),
                        source_record_id=record.source_record_id,
                        source_object=record.page.source_object,
                        received_at=at,
                        receipt_seq=seq,
                        source_association_numbers={
                            "order_number": record.order_number,
                            "order_record_id": record.source_record_id,
                        },
                        query=record.page.query,
                    )
                    candidates.append(
                        (completed_date, 0, provenance, record.status, record.source_record_id)
                    )
        if not candidates:
            return None
        candidates.sort(key=lambda item: (item[0], item[1]))
        completed_date, _rank, provenance, status, _record_id = candidates[-1]
        return CompletionEvidence(
            order_id=order_id,
            completed_date=completed_date,
            status=status,
            provenance=provenance,
        )

    def _completion_scope_findings(
        self,
        order_id: str,
        completion: CompletionEvidence,
        obs_for_order: Sequence[Tuple[BindingObservation, str, int]],
    ) -> List[Finding]:
        findings: List[Finding] = [
            Finding(
                code="confirmed_completion",
                severity="info",
                message=(
                    f"order {order_id} is confirmed completed on "
                    f"{completion.completed_date.isoformat() if completion.completed_date else '?'} "
                    f"({completion.status}) by page {completion.provenance.page_id} "
                    f"version {completion.provenance.version}; leaving the old catalog is "
                    "explained by completion, not by transfer"
                ),
                order_id=order_id,
                provenance=completion.provenance,
            )
        ]
        return findings

    def _resolve_day_binding(
        self,
        order_id: str,
        order_kind: str,
        day: date,
        day_episodes: Sequence[Tuple[BindingObservation, str, int]],
        obs_for_order: Sequence[Tuple[BindingObservation, str, int]],
        visible_pages: Sequence[ReceivedPage],
        directory: Dict[CustomerKey, CustomerEntry],
        cutoff_key: str,
    ) -> Tuple[Optional[WarehouseRelation], Optional[PendingItem], List[Finding]]:
        findings: List[Finding] = []
        if not day_episodes:
            pending = self._build_pending(
                order_id, order_kind, day, obs_for_order, visible_pages, cutoff_key
            )
            return None, pending, findings

        distinct_parents = {episode[0].parent for episode in day_episodes}
        if len(distinct_parents) > 1:
            detail = (
                "overlapping day-valid observations point to distinct customers: "
                + ", ".join(
                    str(key) for key in sorted(distinct_parents, key=str)
                )
            )
            pending = PendingItem(
                order_id=order_id,
                order_number=obs_for_order[0][0].order_number,
                order_kind=order_kind,
                reason=PendingReason.CONFLICTING_BINDINGS,
                detail=detail,
                last_known_binding=None,
                missing_page_ids=(),
                uncovered_scopes=tuple(sorted(
                    scope_key(o[0].parent.domain, o[0].parent.number)
                    for o in obs_for_order
                )),
            )
            findings.append(
                Finding(
                    code="conflicting_day_bindings",
                    severity="error",
                    message=detail + "; no relationship is published for this day",
                    order_id=order_id,
                )
            )
            return None, pending, findings

        observation, at, seq = sorted(
            day_episodes, key=lambda item: (item[0].page.page_sequence, item[2])
        )[-1]
        provenance = Provenance.from_observation(observation, at, seq)
        entry = directory.get(observation.parent)
        business_name = entry.business_name if entry else observation.parent_name_seen
        state = (
            RelationState.NEW_BINDING
            if observation.page.catalog_phase == "new"
            else RelationState.OLD_BINDING
        )
        relation = WarehouseRelation(
            relation_id=(
                f"REL-{day.isoformat()}-{order_id}-"
                f"{observation.parent.domain}-{observation.parent.number}"
            ),
            day=day,
            order_id=order_id,
            order_number=observation.order_number,
            order_kind=order_kind,
            customer=observation.parent,
            business_name=business_name,
            state=state,
            provenance=provenance,
            read_back_ref=SourceRef(
                source_object=observation.page.source_object or "AfterSalesOrder",
                record_id=observation.source_record_id,
            ),
            warehouse_eligible=True,
            directory_verified=entry is not None,
        )
        return relation, None, findings

    def _build_pending(
        self,
        order_id: str,
        order_kind: str,
        day: date,
        obs_for_order: Sequence[Tuple[BindingObservation, str, int]],
        visible_pages: Sequence[ReceivedPage],
        cutoff_key: str,
    ) -> PendingItem:
        last_obs, last_at, last_seq = max(
            obs_for_order,
            key=lambda item: (item[0].page.page_sequence, item[2]),
        ) if obs_for_order else (None, "", 0)
        last_binding: Optional[BindingRecord] = None
        last_scope = ""
        if last_obs is not None:
            last_provenance = Provenance.from_observation(last_obs, last_at, last_seq)
            last_state = (
                RelationState.NEW_BINDING
                if last_obs.page.catalog_phase == "new"
                else RelationState.OLD_BINDING
            )
            last_binding = BindingRecord(
                order_id=order_id,
                order_number=last_obs.order_number,
                order_kind=order_kind,
                customer=last_obs.parent,
                business_name=last_obs.parent_name_seen,
                state=last_state,
                valid_from=last_obs.valid_from.isoformat() if last_obs.valid_from else None,
                valid_to=last_obs.valid_to.isoformat() if last_obs.valid_to else None,
                provenance=last_provenance,
            )
            last_scope = scope_key(last_obs.parent.domain, last_obs.parent.number)

        missing_page_ids: List[str] = []
        uncovered_scopes: List[str] = []
        received_page_ids = {rp.page.manifest.page_id for rp in visible_pages}
        for manifest in self.inventory.values():
            if manifest.trip != Trip.ORDER_PAGES.value:
                continue
            if manifest.page_id in received_page_ids:
                continue
            missing_page_ids.append(manifest.page_id)
            uncovered_scopes.extend(manifest.covered_scopes)

        if cutoff_key:
            for rp in self.pages:
                manifest = rp.page.manifest
                if manifest.trip != Trip.ORDER_PAGES.value:
                    continue
                if (
                    as_cutoff_key(rp.received_at) > cutoff_key
                    and manifest.page_id not in missing_page_ids
                ):
                    missing_page_ids.append(manifest.page_id)
                    uncovered_scopes.extend(manifest.covered_scopes)

        reason = (
            PendingReason.AWAITING_PAGE
            if missing_page_ids
            else PendingReason.NO_BINDING_FOR_DAY
        )
        detail = (
            f"no binding episode covers {day.isoformat()} for order {order_id}; "
            f"last known binding {last_scope or 'none'} ended at "
            f"{last_binding.valid_to if last_binding else '?'}; "
            + (
                "covering order page(s) not actually received: "
                + ", ".join(missing_page_ids)
                if missing_page_ids
                else "no received page supplies a current association"
            )
        )
        return PendingItem(
            order_id=order_id,
            order_number=(last_obs.order_number if last_obs else order_id),
            order_kind=order_kind,
            reason=reason,
            detail=detail,
            last_known_binding=last_binding,
            missing_page_ids=tuple(dict.fromkeys(missing_page_ids)),
            uncovered_scopes=tuple(dict.fromkeys(uncovered_scopes)),
        )

    def _audit_absences(
        self,
        visible_obs: Sequence[Tuple[BindingObservation, str, int]],
        visible_pages: Sequence[ReceivedPage],
    ) -> List[CoverageAuditEntry]:
        order_scope_before: Dict[str, str] = {}
        observation_scopes_by_page: Dict[str, Dict[str, str]] = {}
        for observation, _at, _seq in visible_obs:
            page_id = observation.page.page_id
            observation_scopes_by_page.setdefault(page_id, {})[
                observation.order_id
            ] = scope_key(observation.parent.domain, observation.parent.number)

        audits: List[CoverageAuditEntry] = []
        order_pages = sorted(
            (rp for rp in visible_pages if rp.page.manifest.trip == Trip.ORDER_PAGES.value),
            key=lambda rp: (rp.page.manifest.page_sequence, rp.receipt_seq),
        )
        for received in order_pages:
            manifest = received.page.manifest
            page_order_ids = {
                str(
                    _first_present(row, ORDER_NUMBER_FIELDS)
                    or _first_present(row, RECORD_ID_FIELDS)
                )
                for row in received.page.records
            }
            for order_id, last_scope in sorted(order_scope_before.items()):
                if order_id in page_order_ids:
                    continue
                in_scope = manifest.covers_scope(last_scope)
                if in_scope:
                    inference = (
                        "in-scope absence: the page covers the order's last association "
                        "scope; departure is real but still requires positive completion "
                        "or transfer evidence"
                    )
                else:
                    inference = (
                        "out-of-scope absence: this page's covered scopes do not include "
                        f"{last_scope}; not seeing the order here carries no ending evidence"
                    )
                audits.append(
                    CoverageAuditEntry(
                        order_id=order_id,
                        absent_from_page_id=manifest.page_id,
                        page_version=manifest.version,
                        page_sequence=manifest.page_sequence,
                        page_covered_scopes=tuple(manifest.covered_scopes),
                        last_scope=last_scope,
                        in_scope=in_scope,
                        inference=inference,
                    )
                )
            for order_id, scope in observation_scopes_by_page.get(manifest.page_id, {}).items():
                order_scope_before[order_id] = scope
        return audits

    @staticmethod
    def _attach_tree_node(
        nodes: Dict[CustomerKey, CustomerNode],
        relation: WarehouseRelation,
        directory: Dict[CustomerKey, CustomerEntry],
    ) -> None:
        node = nodes.get(relation.customer)
        if node is None:
            entry = directory.get(relation.customer)
            fallback_sf_id = relation.provenance.source_association_numbers.get(
                "customer_salesforce_id", ""
            )
            node = CustomerNode(
                customer=relation.customer,
                business_name=relation.business_name,
                salesforce_id=entry.salesforce_id if entry else fallback_sf_id,
                directory_page_id=entry.page_id
                if entry
                else relation.provenance.page_id,
            )
            nodes[relation.customer] = node
        node.relations.append(relation)

    @staticmethod
    def _baseline_summary(
        baseline: Sequence[Tuple[BaselineRecord, str, int]], day: date
    ) -> Dict[str, Any]:
        orders = {item[0].order_id for item in baseline}
        statuses: Dict[str, int] = {}
        for record, _at, _seq in baseline:
            if record.event_date is None or record.event_date <= day:
                statuses[record.status or record.event_type] = (
                    statuses.get(record.status or record.event_type, 0) + 1
                )
        return {
            "channel": Trip.DAILY_STREAM.value,
            "complete_through": day.isoformat(),
            "baseline_order_count": len(orders),
            "event_rows": len(baseline),
            "status_counts": statuses,
        }

    @staticmethod
    def _dedupe_bindings(records: List[BindingRecord]) -> List[BindingRecord]:
        seen = set()
        result = []
        for record in records:
            key = (
                record.order_id,
                str(record.customer),
                record.state,
                record.provenance.page_id,
                record.provenance.source_record_id,
            )
            if key in seen:
                continue
            seen.add(key)
            result.append(record)
        return sorted(result, key=lambda r: (r.order_id, r.state.value, str(r.customer)))

    @staticmethod
    def _dedupe_findings(findings: List[Finding]) -> List[Finding]:
        seen = set()
        result = []
        for finding in findings:
            key = (finding.code, finding.order_id, finding.message)
            if key in seen:
                continue
            seen.add(key)
            result.append(finding)
        return result

    # ------------------------------------------------------------ publications
    def publish_day(
        self,
        day: date | str,
        receipt_cutoff: Optional[Union[str, datetime, date]] = None,
        note: str = "",
    ) -> Publication:
        """Freeze the reconciled day tree as an immutable warehouse publication."""
        target_day = day if isinstance(day, date) else as_date(day)
        assert target_day is not None
        if target_day in self.publications:
            return self.publications[target_day]
        report = self.reconcile_day(target_day, receipt_cutoff=receipt_cutoff)
        published_at = (
            as_cutoff_key(receipt_cutoff)
            or datetime.now().isoformat(sep=" ", timespec="seconds")
        )
        publication = Publication(
            publication_id=f"PUB-{target_day.isoformat()}",
            day=target_day,
            published_at=published_at,
            tree=report.tree,
            relations=tuple(report.tree.relations()),
            source_versions=tuple(report.source_versions),
            note=note,
        )
        self.publications[target_day] = publication
        return publication

    def publish_revision(
        self,
        day: date | str,
        receipt_cutoff: Optional[Union[str, datetime, date]] = None,
        note: str = "",
    ) -> Publication:
        """Publish a new revision while keeping the original publication intact."""
        target_day = day if isinstance(day, date) else as_date(day)
        assert target_day is not None
        report = self.reconcile_day(target_day, receipt_cutoff=receipt_cutoff)
        prior = self.publications.get(target_day)
        revision_number = len(self.revisions.setdefault(target_day, [])) + 1
        publication = Publication(
            publication_id=f"PUB-{target_day.isoformat()}-R{revision_number + 1}",
            day=target_day,
            published_at=datetime.now().isoformat(sep=" ", timespec="seconds"),
            tree=report.tree,
            relations=tuple(report.tree.relations()),
            source_versions=tuple(report.source_versions),
            note=note or f"revision of {prior.publication_id if prior else 'none'}",
        )
        self.revisions[target_day].append(publication)
        return publication

    def published_tree(self, day: date | str) -> Optional[CustomerTree]:
        target_day = day if isinstance(day, date) else as_date(day)
        assert target_day is not None
        publication = self.publications.get(target_day)
        return publication.tree if publication else None

    def tree_for_day(
        self,
        day: date | str,
        receipt_cutoff: Optional[Union[str, datetime, date]] = None,
        affected_scopes: Optional[Sequence[str]] = None,
        review_order_ids: Optional[Sequence[str]] = None,
    ) -> CustomerTree:
        """Query the customer tree for a business day.

        A previously published tree is returned frozen unless an explicit
        receipt cutoff is requested; late pages ingested afterwards never
        rewrite a published historical day.
        """
        target_day = day if isinstance(day, date) else as_date(day)
        assert target_day is not None
        if receipt_cutoff is None and target_day in self.publications:
            return self.publications[target_day].tree
        return self.reconcile_day(
            target_day,
            receipt_cutoff=receipt_cutoff,
            affected_scopes=affected_scopes,
            review_order_ids=review_order_ids,
        ).tree


# ---------------------------------------------------------------------------
# Canonical scenario encoding every clause of the task brief
# ---------------------------------------------------------------------------

CANONICAL_DAY = date(2026, 11, 20)
CANONICAL_HISTORICAL_DAY = date(2026, 11, 14)

SAME_BUSINESS_NAME = "恒泰设备"

_OLD_INTERVAL = FetchInterval(
    start=date(2026, 11, 1), end=date(2026, 11, 17), label="2026-11-01..2026-11-17"
)
_NEW_INTERVAL = FetchInterval(
    start=date(2026, 11, 18), end=date(2026, 11, 20), label="2026-11-18..2026-11-20"
)

CANONICAL_RECEIVED_AT: Dict[str, str] = {
    "CUST-OLD-P1": "2026-11-11T09:00:00",
    "ORD-OLD-P1": "2026-11-18T07:30:00",
    "ORD-OLD-P2": "2026-11-18T07:35:00",
    "DAILY-ORD-2026-11-20": "2026-11-20T07:00:00",
    "ORD-NEW-P1": "2026-11-20T12:00:00",
    "ORD-NEW-P2": "2026-11-21T09:00:00",
    "CUST-NEW-P1": "2026-11-22T10:00:00",
}

CANONICAL_CUTOFF_PRE_BACKFILL = "2026-11-20T18:00:00"
CANONICAL_CUTOFF_ORDER_PAGE_LATE = "2026-11-21T10:00:00"
CANONICAL_CUTOFF_HISTORICAL_PUBLISH = "2026-11-18T08:00:00"


def canonical_inventory() -> List[PageManifest]:
    """Supply-side page manifests, including pages not yet received."""
    return [
        PageManifest(
            page_id="ORD-NEW-P3",
            trip=Trip.ORDER_PAGES.value,
            version="ORDER-CAT-NEW-v2",
            page_sequence=5,
            domain="NEW",
            catalog_phase="new",
            interval=_NEW_INTERVAL,
            covered_scopes=("NEW::99",),
            source_object="AfterSalesOrder",
        ),
    ]


def canonical_pages() -> List[SourcePage]:
    """Build the two export trips plus the complete daily sub-channel."""
    customer_old = PageManifest(
        page_id="CUST-OLD-P1",
        trip=Trip.CUSTOMER_PAGES.value,
        version="CUST-CAT-OLD-v1",
        page_sequence=1,
        domain="OLD",
        catalog_phase="old",
        interval=_OLD_INTERVAL,
        covered_scopes=("OLD::12", "OLD::13"),
        source_object="Account",
    )
    order_old_c12 = PageManifest(
        page_id="ORD-OLD-P1",
        trip=Trip.ORDER_PAGES.value,
        version="ORDER-CAT-OLD-v1",
        page_sequence=1,
        domain="OLD",
        catalog_phase="old",
        interval=_OLD_INTERVAL,
        covered_scopes=("OLD::12",),
        source_object="AfterSalesOrder",
    )
    order_old_c13 = PageManifest(
        page_id="ORD-OLD-P2",
        trip=Trip.ORDER_PAGES.value,
        version="ORDER-CAT-OLD-v1",
        page_sequence=2,
        domain="OLD",
        catalog_phase="old",
        interval=_OLD_INTERVAL,
        covered_scopes=("OLD::13",),
        source_object="AfterSalesOrder",
    )
    daily = PageManifest(
        page_id="DAILY-ORD-2026-11-20",
        trip=Trip.DAILY_STREAM.value,
        version="daily-query-all-iter@2026-11-20",
        page_sequence=1,
        domain="DAILY",
        catalog_phase="stream",
        interval=FetchInterval(
            start=CANONICAL_DAY, end=CANONICAL_DAY, label="2026-11-20 daily"
        ),
        covered_scopes=("*",),
        source_object="AfterSalesOrderEvent",
        query=(
            "SELECT Id, OrderNumber, OrderKind, Status, CompletedDate, "
            "TransferDate, LastModifiedDate FROM AfterSalesOrder__c "
            "WHERE LastModifiedDate <= 2026-11-20T23:59:59Z"
        ),
    )
    order_new_c12 = PageManifest(
        page_id="ORD-NEW-P1",
        trip=Trip.ORDER_PAGES.value,
        version="ORDER-CAT-NEW-v2",
        page_sequence=3,
        domain="NEW",
        catalog_phase="new",
        interval=_NEW_INTERVAL,
        covered_scopes=("NEW::12",),
        source_object="AfterSalesOrder",
    )
    order_new_c47 = PageManifest(
        page_id="ORD-NEW-P2",
        trip=Trip.ORDER_PAGES.value,
        version="ORDER-CAT-NEW-v2",
        page_sequence=4,
        domain="NEW",
        catalog_phase="new",
        interval=_NEW_INTERVAL,
        covered_scopes=("NEW::47",),
        source_object="AfterSalesOrder",
    )
    customer_new = PageManifest(
        page_id="CUST-NEW-P1",
        trip=Trip.CUSTOMER_PAGES.value,
        version="CUST-CAT-NEW-v2",
        page_sequence=1,
        domain="NEW",
        catalog_phase="new",
        interval=_NEW_INTERVAL,
        covered_scopes=("NEW::12", "NEW::47", "NEW::99"),
        source_object="Account",
    )

    return [
        SourcePage(
            manifest=customer_old,
            records=[
                {
                    "Id": "001A00000000012",
                    "CustomerNumber": "12",
                    "Name": SAME_BUSINESS_NAME,
                },
                {"Id": "001A00000000013", "CustomerNumber": "13", "Name": "北方机电"},
                {"Id": "001A00000000010", "CustomerNumber": "10", "Name": "城西设备"},
            ],
        ),
        SourcePage(
            manifest=order_old_c12,
            records=[
                {
                    "Id": "a0W-MNT-001",
                    "OrderNumber": "MNT-2026-001",
                    "OrderKind": "Maintenance",
                    "Status": "Completed",
                    "CompletedDate": "2026-11-16",
                    "CustomerNumber": "12",
                    "CustomerName": SAME_BUSINESS_NAME,
                    "AccountId": "001A00000000012",
                },
                {
                    "Id": "a0W-MNT-002",
                    "OrderNumber": "MNT-2026-002",
                    "OrderKind": "Maintenance",
                    "Status": "Active",
                    "LastModifiedDate": "2026-11-17T18:00:00",
                    "CustomerNumber": "12",
                    "CustomerName": SAME_BUSINESS_NAME,
                    "AccountId": "001A00000000012",
                },
            ],
        ),
        SourcePage(
            manifest=order_old_c13,
            records=[
                {
                    "Id": "a0W-MNT-003",
                    "OrderNumber": "MNT-2026-003",
                    "OrderKind": "Maintenance",
                    "Status": "Active",
                    "LastModifiedDate": "2026-11-17T19:00:00",
                    "CustomerNumber": "13",
                    "CustomerName": "北方机电",
                    "AccountId": "001A00000000013",
                }
            ],
        ),
        SourcePage(
            manifest=daily,
            records=[
                {
                    "Id": "a0E-EVT-001",
                    "OrderNumber": "MNT-2026-001",
                    "OrderKind": "Maintenance",
                    "EventType": "status",
                    "Status": "Completed",
                    "CompletedDate": "2026-11-16",
                    "LastModifiedDate": "2026-11-16T10:00:00",
                    "Detail": "maintenance order completed and left active old catalog",
                },
                {
                    "Id": "a0E-EVT-002",
                    "OrderNumber": "MNT-2026-002",
                    "OrderKind": "Maintenance",
                    "EventType": "transfer",
                    "Status": "Active",
                    "TransferDate": "2026-11-18",
                    "LastModifiedDate": "2026-11-20T06:00:00",
                    "Detail": "transferred during parent customer revamp",
                },
                {
                    "Id": "a0E-EVT-003",
                    "OrderNumber": "MNT-2026-003",
                    "OrderKind": "Maintenance",
                    "EventType": "status",
                    "Status": "Open",
                    "LastModifiedDate": "2026-11-20T05:30:00",
                    "Detail": "still open; new-catalog association page pending",
                },
                {
                    "Id": "a0E-EVT-004",
                    "OrderNumber": "AS-2026-0009",
                    "OrderKind": "AfterSales",
                    "EventType": "status",
                    "Status": "Active",
                    "LastModifiedDate": "2026-11-20T05:00:00",
                    "Detail": "unaffected channel order",
                },
            ],
        ),
        SourcePage(
            manifest=order_new_c12,
            records=[
                {
                    "Id": "a0W-NEW-0121",
                    "OrderNumber": "AS-2026-0121",
                    "OrderKind": "AfterSales",
                    "Status": "Active",
                    "TransferDate": "2026-11-18",
                    "CustomerNumber": "12",
                    "CustomerName": SAME_BUSINESS_NAME,
                    "AccountId": "001B00000000012",
                }
            ],
        ),
        SourcePage(
            manifest=order_new_c47,
            records=[
                {
                    "Id": "a0W-MNT-002",
                    "OrderNumber": "MNT-2026-002",
                    "OrderKind": "Maintenance",
                    "Status": "Active",
                    "TransferDate": "2026-11-18",
                    "LastModifiedDate": "2026-11-21T08:30:00",
                    "CustomerNumber": "47",
                    "CustomerName": SAME_BUSINESS_NAME,
                    "AccountId": "001B00000000047",
                }
            ],
        ),
        SourcePage(
            manifest=customer_new,
            records=[
                {"Id": "001B00000000012", "CustomerNumber": "12", "Name": SAME_BUSINESS_NAME},
                {"Id": "001B00000000047", "CustomerNumber": "47", "Name": SAME_BUSINESS_NAME},
                {"Id": "001B00000000099", "CustomerNumber": "99", "Name": "南方配套"},
            ],
        ),
    ]


def build_canonical_reconciler(
    received_page_ids: Optional[Sequence[str]] = None,
    include_inventory: bool = True,
) -> Reconciler:
    """Build the canonical scenario reconciler.

    ``received_page_ids`` restricts ingestion to the pages whose actual receipt
    is part of the chosen stage; ``None`` ingests every page that has a
    canonical receipt timestamp (the not-yet-received ``ORD-NEW-P3`` exists
    only as supply inventory).
    """
    reconciler = Reconciler(
        inventory=canonical_inventory() if include_inventory else None
    )
    if received_page_ids is not None:
        allowed = set(received_page_ids)
    else:
        allowed = set(CANONICAL_RECEIVED_AT)
    for page in canonical_pages():
        page_id = page.manifest.page_id
        if page_id in allowed:
            reconciler.ingest_page(page, received_at=CANONICAL_RECEIVED_AT[page_id])
    return reconciler


AFFECTED_SCOPES = ("OLD::12", "OLD::13", "NEW::12", "NEW::47", "NEW::99")
AFFECTED_MAINTENANCE_IDS = ("MNT-2026-001", "MNT-2026-002", "MNT-2026-003")
AFFECTED_ORDER_IDS = AFFECTED_MAINTENANCE_IDS + ("AS-2026-0121",)


def render_report(report: ReconciliationReport) -> str:
    """Render a concise Chinese walkthrough of a reconciliation report."""
    lines: List[str] = []
    cutoff = report.receipt_cutoff or "全部已接收页"
    lines.append(f"核对日 {report.day.isoformat()}（接收截止 {cutoff}）")
    lines.append(f"基线子通道：{report.baseline_summary.get('baseline_order_count')} 单，"
                 f"完整至 {report.baseline_summary.get('complete_through')}")

    lines.append("\n[客户树 · 当日可入仓关系]")
    if not report.tree.nodes:
        lines.append("  （无满足覆盖与来源关联号要求的关系）")
    for node in report.tree.nodes:
        lines.append(
            f"  客户 {node.customer} 《{node.business_name}》 "
            f"({node.salesforce_id or 'Id 未核验'}) 来源页 {node.directory_page_id}"
        )
        for relation in node.relations:
            prov = relation.provenance
            lines.append(
                f"    - [{relation.state.value}] {relation.order_number} "
                f"({relation.order_kind}) -> {relation.customer}；"
                f"原页 {prov.page_id} / {prov.version} / 序{prov.page_sequence}；"
                f"取数区间 {prov.interval.get('label') or prov.interval}；"
                f"覆盖范围 {','.join(prov.covered_scopes)}；"
                f"来源记录 {prov.source_record_id}；接收 {prov.received_at}"
            )

    lines.append("\n[旧绑定确认]")
    for binding in report.old_bindings:
        lines.append(
            f"  {binding.order_number} -> {binding.customer} 《{binding.business_name}》"
            f" 有效期 {binding.valid_from}..{binding.valid_to}；"
            f"证据页 {binding.provenance.page_id}/{binding.provenance.version}"
        )

    lines.append("\n[新绑定确认]")
    for binding in report.new_bindings:
        lines.append(
            f"  {binding.order_number} -> {binding.customer} 《{binding.business_name}》"
            f" 有效期 {binding.valid_from}..{binding.valid_to}；"
            f"证据页 {binding.provenance.page_id}/{binding.provenance.version}"
        )

    lines.append("\n[确已完结]")
    for completion in report.completed:
        lines.append(
            f"  {completion.order_id} 完结日 {completion.completed_date} "
            f"状态 {completion.status}；证据页 "
            f"{completion.provenance.page_id}/{completion.provenance.version} "
            f"记录 {completion.provenance.source_record_id}"
        )

    lines.append("\n[仍待补]")
    for pending_item in report.pending_backfill:
        lines.append(
            f"  {pending_item.order_number} 原因 {pending_item.reason.value}："
            f"{pending_item.detail}"
        )

    lines.append("\n[后页缺席覆盖审计]")
    for audit in report.coverage_audit:
        verdict = "在范围内" if audit.in_scope else "范围外(不作结束依据)"
        lines.append(
            f"  {audit.order_id} 未见于 {audit.absent_from_page_id}"
            f"（覆盖 {','.join(audit.page_covered_scopes)}），"
            f"末次范围 {audit.last_scope} => {verdict}"
        )

    if report.findings:
        lines.append("\n[核对提示]")
        for finding in report.findings:
            lines.append(f"  - [{finding.severity}] {finding.code}: {finding.message}")
    return "\n".join(lines)


def run_canonical_demo() -> Dict[str, Any]:
    """Run the staged canonical walkthrough and return all stage reports."""
    pre = build_canonical_reconciler()
    report_pre = pre.reconcile_day(
        CANONICAL_DAY,
        receipt_cutoff=CANONICAL_CUTOFF_PRE_BACKFILL,
        affected_scopes=AFFECTED_SCOPES,
        review_order_ids=AFFECTED_ORDER_IDS,
    )

    mid = build_canonical_reconciler()
    report_mid = mid.reconcile_day(
        CANONICAL_DAY,
        receipt_cutoff=CANONICAL_CUTOFF_ORDER_PAGE_LATE,
        affected_scopes=AFFECTED_SCOPES,
        review_order_ids=AFFECTED_ORDER_IDS,
    )

    final = build_canonical_reconciler()
    historical = build_canonical_reconciler(
        received_page_ids=["CUST-OLD-P1", "ORD-OLD-P1", "ORD-OLD-P2"]
    )
    publication = historical.publish_day(
        CANONICAL_HISTORICAL_DAY,
        receipt_cutoff=CANONICAL_CUTOFF_HISTORICAL_PUBLISH,
        note="office publication before the late new-catalog pages",
    )
    for page in canonical_pages():
        if page.manifest.page_id not in ("CUST-OLD-P1", "ORD-OLD-P1", "ORD-OLD-P2"):
            at = CANONICAL_RECEIVED_AT.get(page.manifest.page_id)
            if at:
                historical.ingest_page(page, received_at=at)
    report_hist_fresh = historical.reconcile_day(CANONICAL_HISTORICAL_DAY)
    report_final = final.reconcile_day(
        CANONICAL_DAY,
        affected_scopes=AFFECTED_SCOPES,
        review_order_ids=AFFECTED_ORDER_IDS,
    )

    reader = final.source_reader()
    readbacks = [
        verify_relation_readback(relation, reader).to_dict()
        for relation in report_final.tree.relations()
    ]

    return {
        "pre_backfill_cutoff": CANONICAL_CUTOFF_PRE_BACKFILL,
        "mid_cutoff": CANONICAL_CUTOFF_ORDER_PAGE_LATE,
        "report_pre": report_pre.to_dict(),
        "report_mid": report_mid.to_dict(),
        "report_final": report_final.to_dict(),
        "historical_day": CANONICAL_HISTORICAL_DAY.isoformat(),
        "published_historical_tree": publication.tree.to_dict(),
        "historical_fresh_reconcile": report_hist_fresh.to_dict(),
        "readbacks": readbacks,
        "rendered_pre": render_report(report_pre),
        "rendered_mid": render_report(report_mid),
        "rendered_final": render_report(report_final),
        "published_historical_text": render_tree_only(publication.tree),
        "readback_results": [rb for rb in readbacks],
    }


def render_tree_only(tree: CustomerTree) -> str:
    lines: List[str] = []
    for node in tree.nodes:
        lines.append(
            f"  客户 {node.customer} 《{node.business_name}》 "
            f"({node.salesforce_id or 'Id 未核验'}) 来源页 {node.directory_page_id}"
        )
        for relation in node.relations:
            prov = relation.provenance
            lines.append(
                f"    - [{relation.state.value}] {relation.order_number} "
                f"({relation.order_kind}) -> {relation.customer}；"
                f"原页 {prov.page_id} / {prov.version}；"
                f"取数区间 {prov.interval.get('label') or prov.interval}；"
                f"覆盖范围 {','.join(prov.covered_scopes)}；来源记录 {prov.source_record_id}"
            )
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Versioned coverage-aware Salesforce customer-tree reconciliation"
    )
    parser.add_argument(
        "command",
        nargs="?",
        default="demo",
        choices=("demo", "json"),
        help="demo prints the Chinese walkthrough; json prints the final report JSON",
    )
    args = parser.parse_args(argv)
    demo = run_canonical_demo()
    if args.command == "json":
        print(json.dumps(demo["report_final"], ensure_ascii=False, indent=2, default=str))
        return 0
    print("=" * 78)
    print("阶段一：回补前（客户新页与新订单后页均未到齐，按实际接收事件核对 2026-11-20）")
    print("=" * 78)
    print(demo["rendered_pre"])
    print("\n" + "=" * 78)
    print("阶段二：新目录订单页 ORD-NEW-P2 到达（客户新页仍迟到）")
    print("=" * 78)
    print(demo["rendered_mid"])
    print("\n" + "=" * 78)
    print("阶段三：回补后最终核对 2026-11-20（ORD-NEW-P3 仍未接收 => MNT-2026-003 待补）")
    print("=" * 78)
    print(demo["rendered_final"])
    print("\n" + "=" * 78)
    print("历史日 2026-11-14：已发布树保持旧绑定，晚来的新客户页不回挂新版")
    print("=" * 78)
    print(demo["published_historical_text"])
    print("\n读回校验：")
    for readback in demo["readbacks"]:
        print(f"  {'OK' if readback['ok'] else 'FAIL'} {readback['ref']}")
        for check in readback["checks"]:
            print(f"      - {check['check']}: {check['passed']} ({check['detail']})")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
