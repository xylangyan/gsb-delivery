"""
Archived, identity-pinned pagination subscriptions.

The plain :meth:`pyairtable.Table.iterate` generator walks pages with a local
offset and has no memory of what was already received.  When several readers
subscribe to the same query they each re-request every page, and a page number
returned by the service is only meaningful together with the exact signed
request and the source version it was served from.

This module models the archive gateway described by the subscription contract:

* :class:`ApprovedQuery` is the originally authorised query, including the
  literal view, filter, projection and authority.  Its canonical identity
  changes whenever any of those permissions change.
* :class:`SignedRequest` is the concrete request that was actually signed for a
  particular page, with a deterministic request identity.
* :class:`PageReceipt` carries the source-version receipt, the stable request
  identity, the page key and the number of records actually received.
* :class:`RevocationReceipt` records an explicitly revoked original record;
  a column that is simply absent from a sparse projection is not a revocation.
* :class:`PageArchive` stores confirmed pages under
  ``(query identity, source version, page number)`` and coalesces concurrent
  fetches of the same signed request, so identical subscriptions share pages
  without ever borrowing across filters, projections, authorities or versions.
* :class:`Subscription` is a resumable reader that preserves the true receive
  range across retries, temporary rejections and disconnect/reconnect, and
  reports an explicit pending remainder when the source version advances
  mid-stream.

The transport is abstracted by the :class:`ArchiveGateway` protocol.  A
table-driven :class:`InMemoryArchiveGateway` is provided for tests and for
local simulations; any object implementing ``sign_request`` and ``fetch`` (or
even a plain callable) can be used as a gateway.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any, Protocol, runtime_checkable

import requests

__all__ = [
    "ApprovedQuery",
    "ArchiveGateway",
    "ArchiveSubscription",
    "ArchivedPage",
    "ArchivedRecord",
    "CallableGateway",
    "ConfirmedPage",
    "DeliveryEvent",
    "Gateway",
    "GatewayDisconnected",
    "GatewayError",
    "GatewayPage",
    "InMemoryArchiveGateway",
    "PageArchive",
    "PageRecord",
    "PageReceipt",
    "PageSubscription",
    "PendingReason",
    "PendingState",
    "QueryIdentity",
    "ReceiveRange",
    "RecordRevocation",
    "RecordStatus",
    "RetryExhausted",
    "RetryPolicy",
    "RevocationReceipt",
    "ScriptedPage",
    "SignedRequest",
    "SourceVersionReceipt",
    "Subscription",
    "SubscriptionPendingError",
    "SubscriptionReport",
    "SubscriptionStatus",
    "TemporaryGatewayError",
    "TemporaryRejection",
    "VersionReceipt",
    "build_signed_request",
    "read_subscription",
]


# ---------------------------------------------------------------------------
# Enumerations
# ---------------------------------------------------------------------------


class RecordStatus(str, Enum):
    """Lifecycle status of an archived record."""

    ACTIVE = "active"
    REVOKED = "revoked"


class SubscriptionStatus(str, Enum):
    """Lifecycle status of a :class:`Subscription`."""

    NOT_STARTED = "not_started"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    PENDING_VERSION = "pending_version"
    FAILED = "failed"


#: Short alias for the explicit "remainder not settled" status.
PENDING = SubscriptionStatus.PENDING_VERSION


class PendingReason(str, Enum):
    """Why a subscription's remainder is explicitly pending."""

    VERSION_ADVANCED = "source_version_advanced"
    DELIVERY_FAILED = "delivery_failed"
    DISCONNECTED = "disconnected"


# ---------------------------------------------------------------------------
# Canonical identity helpers
# ---------------------------------------------------------------------------


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )


def _fingerprint(value: Any, *, prefix: str = "") -> str:
    digest = hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()
    return f"{prefix}{digest}" if prefix else digest


def _string(value: Any) -> str | None:
    if value is None:
        return None
    return str(value)


def _normalize_fields(value: Any) -> tuple[str, ...] | None:
    if value is None:
        return None
    if isinstance(value, str):
        return (value,)
    return tuple(str(item) for item in value)


def _normalize_sort(value: Any) -> tuple[tuple[str, str], ...] | None:
    if value is None:
        return None
    if isinstance(value, str):
        items: list[Any] = [value]
    else:
        items = list(value)
    normalized: list[tuple[str, str]] = []
    for item in items:
        if isinstance(item, str):
            if item.startswith("-"):
                normalized.append((item[1:], "desc"))
            else:
                normalized.append((item, "asc"))
        elif isinstance(item, Mapping):
            field_name = str(item.get("field") or item.get("field_name") or "")
            direction = str(item.get("direction") or "asc").lower()
            if direction in ("1", "ascending"):
                direction = "asc"
            elif direction in ("-1", "descending"):
                direction = "desc"
            normalized.append((field_name, direction))
        elif isinstance(item, (tuple, list)) and len(item) == 2:
            normalized.append((str(item[0]), str(item[1]).lower()))
        else:
            raise TypeError(f"Cannot normalize sort entry: {item!r}")
    return tuple(normalized)


def _jsonable(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(item) for item in value]
    return str(value)


# ---------------------------------------------------------------------------
# The approved query and the signed request
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ApprovedQuery:
    """
    The originally authorised query for a subscription.

    Two queries are the same subscription key only when every dimension that
    can change the served page is identical: the literal view, the filter
    (``filterByFormula``), the projected fields (the granted projection),
    sorting, page size and the authority/principal under which the query was
    approved.  A view name that happens to be spelled the same does not make
    two queries equal when their filter or projection grants differ.
    """

    view: str | None = None
    filter: str | None = None
    fields: tuple[str, ...] | None = None
    sort: tuple[tuple[str, str], ...] | None = None
    page_size: int | None = None
    authority: str | None = None
    table: str | None = None
    extra: tuple[tuple[str, Any], ...] = ()

    @classmethod
    def from_options(
        cls,
        options: Mapping[str, Any] | None = None,
        *,
        authority: str | None = None,
        table: str | None = None,
        **overrides: Any,
    ) -> ApprovedQuery:
        """
        Build an approved query from pyairtable ``Table.iterate`` options.

        The pyairtable option names ``formula`` and ``fields`` are accepted in
        addition to the canonical ``filter`` and ``fields`` names.
        """
        data: dict[str, Any] = dict(options or {})
        data.update(overrides)

        filter_expression = data.get("filter", data.get("formula"))
        page_size = data.get("page_size")
        if page_size is not None:
            page_size = int(page_size)
        authority_value = authority or data.get("authority") or data.get("principal")
        table_value = table or data.get("table")

        known_keys = {
            "view",
            "filter",
            "formula",
            "fields",
            "sort",
            "page_size",
            "authority",
            "principal",
            "scope",
            "table",
        }
        extra = tuple(
            (str(key), _jsonable(value))
            for key, value in sorted(data.items())
            if key not in known_keys
        )

        return cls(
            view=_string(data.get("view")),
            filter=_string(filter_expression),
            fields=_normalize_fields(data.get("fields")),
            sort=_normalize_sort(data.get("sort")),
            page_size=page_size,
            authority=_string(authority_value),
            table=_string(table_value),
            extra=extra,
        )

    @classmethod
    def coerce(cls, value: ApprovedQuery | Mapping[str, Any]) -> ApprovedQuery:
        """Coerce an :class:`ApprovedQuery` or a mapping of options."""
        if isinstance(value, ApprovedQuery):
            return value
        if isinstance(value, Mapping):
            return cls.from_options(value)
        raise TypeError(
            "ApprovedQuery requires an ApprovedQuery or a mapping of options, "
            f"got {type(value).__name__!r}"
        )

    def canonical_payload(self) -> dict[str, Any]:
        """Return the plain JSON-serializable identity payload."""
        return {
            "table": self.table,
            "view": self.view,
            "filter": self.filter,
            "fields": list(self.fields) if self.fields is not None else None,
            "sort": (
                [list(pair) for pair in self.sort] if self.sort is not None else None
            ),
            "page_size": self.page_size,
            "authority": self.authority,
            "extra": [[key, _jsonable(value)] for key, value in self.extra],
        }

    @property
    def query_id(self) -> str:
        """Stable identity of the approved query (and all of its grants)."""
        return _fingerprint(self.canonical_payload(), prefix="q_")

    @property
    def short_query_id(self) -> str:
        """A short, log-friendly form of :attr:`query_id`."""
        return self.query_id[2:14]


@dataclass(frozen=True)
class SignedRequest:
    """
    A concrete request that was actually signed for one page.

    The :attr:`request_id` is a deterministic fingerprint of the full signed
    request, including the page ordinal and pagination cursor.  It is the
    request identity echoed by the archive gateway's page receipt.
    """

    query: ApprovedQuery
    page_number: int
    cursor: str | None = None
    method: str = "GET"
    path: str | None = None
    params: tuple[tuple[str, str], ...] = ()
    request_id: str = ""
    signature: str | None = None

    @property
    def page_key(self) -> str:
        """Stable within-query page key: the cursor when present."""
        return self.cursor or f"page-{self.page_number}"


def build_signed_request(
    query: ApprovedQuery,
    page_number: int,
    cursor: str | None = None,
    *,
    method: str = "GET",
    path: str | None = None,
    params: Mapping[str, Any] | None = None,
) -> SignedRequest:
    """Build the deterministic :class:`SignedRequest` for a page position."""
    request_params: list[tuple[str, str]] = []
    if query.table is not None:
        request_params.append(("table", query.table))
    if query.view is not None:
        request_params.append(("view", query.view))
    if query.filter is not None:
        request_params.append(("filter", query.filter))
    if query.authority is not None:
        request_params.append(("authority", query.authority))
    for field_name in query.fields or ():
        request_params.append(("fields", field_name))
    for field_name, direction in query.sort or ():
        request_params.append(("sort", f"{field_name}:{direction}"))
    if query.page_size is not None:
        request_params.append(("page_size", str(query.page_size)))
    for key, value in query.extra:
        request_params.append((str(key), str(_jsonable(value))))
    if cursor is not None:
        request_params.append(("cursor", cursor))
    request_params.append(("page", str(page_number)))
    if params:
        request_params.extend(
            (str(key), str(_jsonable(value))) for key, value in params.items()
        )

    identity_payload = {
        "method": method.upper(),
        "path": path or "",
        "query": query.canonical_payload(),
        "page_number": page_number,
        "cursor": cursor,
        "params": request_params,
    }
    request_id = _fingerprint(identity_payload, prefix="req_")
    signature = "sig_" + hashlib.sha256(request_id.encode("utf-8")).hexdigest()[:32]
    return SignedRequest(
        query=query,
        page_number=page_number,
        cursor=cursor,
        method=method.upper(),
        path=path,
        params=tuple(request_params),
        request_id=request_id,
        signature=signature,
    )


# ---------------------------------------------------------------------------
# Receipts and archived payloads
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SourceVersionReceipt:
    """Receipt identifying the source version a page was served from."""

    version: str
    receipt_id: str | None = None
    request_id: str | None = None
    observed_at: str | None = None


@dataclass(frozen=True)
class RevocationReceipt:
    """
    Explicit revocation of an original stable record number.

    A sparse projection may simply omit a column; that omission never produces
    a revocation receipt.  Only an explicit gateway/business revocation is
    represented here.
    """

    record_id: str
    source_version: str | None = None
    request_id: str | None = None
    reason: str | None = None
    revoked_at: str | None = None


@dataclass(frozen=True)
class PageReceipt:
    """The archive gateway's receipt for one actually served page."""

    request_id: str
    source_version: str | None
    page_number: int
    page_key: str
    received_count: int
    requested_page_size: int | None = None
    next_cursor: str | None = None
    has_next: bool = False
    revoked_record_ids: tuple[str, ...] = ()
    version_receipt_id: str | None = None

    @property
    def actual_count(self) -> int:
        """Alias for :attr:`received_count` (the per-page actually received)."""
        return self.received_count


@dataclass(frozen=True)
class GatewayPage:
    """A page returned by an :class:`ArchiveGateway`."""

    records: tuple[dict[str, Any], ...]
    receipt: PageReceipt
    revocations: tuple[RevocationReceipt, ...] = ()
    version_receipt: SourceVersionReceipt | None = None


@dataclass(frozen=True)
class ArchivedPage:
    """A confirmed page stored in a :class:`PageArchive`."""

    receipt: PageReceipt
    records: tuple[dict[str, Any], ...]
    revocations: tuple[RevocationReceipt, ...] = ()
    version_receipt: SourceVersionReceipt | None = None

    @property
    def request_id(self) -> str:
        return self.receipt.request_id

    @property
    def source_version(self) -> str | None:
        return self.receipt.source_version

    @property
    def page_number(self) -> int:
        return self.receipt.page_number

    @property
    def page_key(self) -> str:
        return self.receipt.page_key

    @property
    def next_cursor(self) -> str | None:
        return self.receipt.next_cursor

    def to_records(
        self,
        projection: tuple[str, ...] | None = None,
    ) -> list[ArchivedRecord]:
        """Project the raw page records into provenance-bearing records."""
        return [
            ArchivedRecord.from_raw(raw_record, page=self, projection=projection)
            for raw_record in self.records
        ]


@dataclass(frozen=True)
class ArchivedRecord:
    """
    A record with its true projection and source-page provenance.

    ``fields`` contains exactly the columns present in the served page; columns
    excluded by the projection or omitted sparsely stay absent.  A revoked
    record is represented separately with :attr:`revocation` set and
    :attr:`status` equal to :data:`RecordStatus.REVOKED`.
    """

    record_id: str
    fields: dict[str, Any]
    page_key: str
    page_number: int
    source_version: str | None
    request_id: str
    status: RecordStatus = RecordStatus.ACTIVE
    revocation: RevocationReceipt | None = None

    @property
    def stable_record_id(self) -> str:
        """The stable record number (``rec...`` in Airtable-style services)."""
        return self.record_id

    @property
    def is_revoked(self) -> bool:
        return self.status is RecordStatus.REVOKED or self.revocation is not None

    @property
    def is_active(self) -> bool:
        return not self.is_revoked

    def has_column(self, column: str) -> bool:
        """Return whether ``column`` was actually present in this record."""
        return column in self.fields

    def missing_columns(
        self,
        projection: Iterable[str] | None = None,
    ) -> tuple[str, ...]:
        """
        Return projected columns absent from the received sparse fields.

        These are projection/sparsity gaps, not business revocations; use
        :attr:`is_revoked` to detect the latter.
        """
        if projection is None:
            return ()
        return tuple(column for column in projection if column not in self.fields)

    @classmethod
    def from_raw(
        cls,
        raw_record: Mapping[str, Any],
        *,
        page: ArchivedPage,
        projection: tuple[str, ...] | None = None,
    ) -> ArchivedRecord:
        record_id = str(
            raw_record.get("id")
            or raw_record.get("record_id")
            or raw_record.get("recordId")
            or ""
        )
        raw_fields = raw_record.get("fields")
        fields = dict(raw_fields) if isinstance(raw_fields, Mapping) else {}
        return cls(
            record_id=record_id,
            fields=fields,
            page_key=page.page_key,
            page_number=page.page_number,
            source_version=page.source_version,
            request_id=page.request_id,
            status=RecordStatus.ACTIVE,
        )

    @classmethod
    def from_revocation(
        cls,
        revocation: RevocationReceipt,
        *,
        page: ArchivedPage,
    ) -> ArchivedRecord:
        return cls(
            record_id=revocation.record_id,
            fields={},
            page_key=page.page_key,
            page_number=page.page_number,
            source_version=revocation.source_version or page.source_version,
            request_id=revocation.request_id or page.request_id,
            status=RecordStatus.REVOKED,
            revocation=revocation,
        )


# ---------------------------------------------------------------------------
# Range, pending state, events and report
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ReceiveRange:
    """The true range actually received and confirmed for a subscription."""

    query_id: str
    source_version: str | None
    first_page: int | None
    last_page: int | None
    page_count: int
    record_count: int
    received_counts: tuple[int, ...]
    request_ids: tuple[str, ...]

    @property
    def is_empty(self) -> bool:
        return self.page_count == 0


@dataclass(frozen=True)
class PendingState:
    """Explicit description of the part of a subscription not settled."""

    reason: str
    detail: str = ""
    pinned_version: str | None = None
    observed_version: str | None = None
    next_page_number: int = 0
    next_cursor: str | None = None


@dataclass(frozen=True)
class DeliveryEvent:
    """An auditable retry, reconnect or explicit version transition."""

    kind: str
    request_id: str = ""
    attempt: int = 0
    error: str | None = None
    retry_after: float | None = None


@dataclass(frozen=True)
class RetryPolicy:
    """Retry behaviour for temporary gateway failures."""

    max_attempts: int = 4
    base_delay: float = 0.0
    multiplier: float = 2.0
    max_delay: float = 30.0
    sleep: Callable[[float], None] | None = None
    retryable_statuses: frozenset[int] = field(
        default_factory=lambda: frozenset({429, 500, 502, 503, 504})
    )

    def delay_for(self, attempt: int) -> float:
        if self.base_delay <= 0:
            return 0.0
        delay = self.base_delay * (self.multiplier ** max(0, attempt - 1))
        return min(self.max_delay, delay)

    def wait(self, delay: float) -> None:
        if delay <= 0:
            return
        sleeper = self.sleep or time.sleep
        sleeper(delay)


@dataclass(frozen=True)
class SubscriptionReport:
    """
    The complete readable outcome of a subscription drain.

    Exposes the original approved query, the pinned source version and every
    actual confirmed page, together with provenance-bearing records, explicit
    revocations, the true receive range and any explicit pending remainder.
    """

    name: str
    query: ApprovedQuery
    query_id: str
    status: SubscriptionStatus
    source_version: str | None
    pages: tuple[ArchivedPage, ...]
    records: tuple[ArchivedRecord, ...]
    revoked_records: tuple[ArchivedRecord, ...]
    revocations: tuple[RevocationReceipt, ...]
    received_range: ReceiveRange
    pending: PendingState | None
    events: tuple[DeliveryEvent, ...]
    request_ids: tuple[str, ...]
    archive_request_count: int
    last_error: BaseException | None = None

    @property
    def is_complete(self) -> bool:
        return self.status is SubscriptionStatus.COMPLETED

    @property
    def is_pending(self) -> bool:
        return self.status is SubscriptionStatus.PENDING_VERSION

    @property
    def page_versions(self) -> tuple[str | None, ...]:
        return tuple(page.source_version for page in self.pages)

    def record_map(self) -> dict[str, ArchivedRecord]:
        return {record.record_id: record for record in self.records}

    def get_record(self, record_id: str) -> ArchivedRecord | None:
        return self.record_map().get(record_id)


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class SubscriptionError(Exception):
    """Base class for subscription and archive errors."""


class GatewayError(SubscriptionError):
    """The archive gateway could not satisfy a signed request."""


class TemporaryGatewayError(GatewayError):
    """A failure that is safe to retry with the same signed request."""

    def __init__(self, message: str = "", *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class TemporaryRejection(TemporaryGatewayError):
    """The gateway temporarily rejected the request (e.g. HTTP 429/503)."""

    def __init__(
        self,
        status_code: int = 429,
        message: str | None = None,
        *,
        retry_after: float | None = None,
    ) -> None:
        self.status_code = status_code
        super().__init__(
            message or f"Archive gateway temporarily rejected request ({status_code})",
            retry_after=retry_after,
        )


class GatewayDisconnected(TemporaryGatewayError):
    """The connection to the archive gateway was lost."""


class RetryExhausted(GatewayError):
    """All retry attempts for one page were consumed."""

    def __init__(self, attempts: int, last_error: BaseException) -> None:
        self.attempts = attempts
        self.last_error = last_error
        super().__init__(
            f"Page request failed after {attempts} attempts: {last_error!r}"
        )


class SubscriptionPendingError(SubscriptionError):
    """Raised by :meth:`Subscription.next_page` when a remainder is pending."""

    def __init__(self, pending: PendingState) -> None:
        self.pending = pending
        super().__init__(f"Subscription remainder is pending: {pending.reason}")


def _retry_after_seconds(response: requests.Response) -> float | None:
    value = response.headers.get("Retry-After")
    if value is None:
        return None
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return None


def classify_temporary_error(
    error: BaseException,
    policy: RetryPolicy,
) -> tuple[bool, float | None]:
    """Return ``(is_retryable, retry_after_seconds)`` for a gateway error."""
    if isinstance(error, TemporaryGatewayError):
        return True, error.retry_after
    if isinstance(error, requests.HTTPError):
        response = error.response
        if response is not None and response.status_code in policy.retryable_statuses:
            return True, _retry_after_seconds(response)
    if isinstance(error, (requests.ConnectionError, requests.Timeout)):
        return True, None
    return False, None


# ---------------------------------------------------------------------------
# Gateway protocol and adapters
# ---------------------------------------------------------------------------


@runtime_checkable
class ArchiveGateway(Protocol):
    """
    Protocol implemented by the archive gateway.

    ``sign_request`` derives the actual signed request for a page position;
    ``fetch`` returns the archived page with its identity and version
    receipts.  A gateway may additionally expose ``reconnect``.
    """

    def sign_request(
        self,
        query: ApprovedQuery,
        *,
        page_number: int,
        cursor: str | None = None,
    ) -> SignedRequest: ...

    def fetch(self, request: SignedRequest) -> GatewayPage: ...


def _parse_revocation(
    data: Mapping[str, Any],
    *,
    default_version: str | None,
    request_id: str,
) -> RevocationReceipt:
    record_id = str(
        data.get("record_id")
        or data.get("recordId")
        or data.get("id")
        or data.get("original_record_id")
        or ""
    )
    return RevocationReceipt(
        record_id=record_id,
        source_version=_string(data.get("source_version") or data.get("version"))
        or default_version,
        request_id=_string(data.get("request_id")) or request_id,
        reason=_string(data.get("reason") or data.get("message")),
        revoked_at=_string(data.get("revoked_at") or data.get("revokedAt")),
    )


def gateway_page_from_mapping(
    data: Mapping[str, Any],
    request: SignedRequest,
) -> GatewayPage:
    """
    Normalise a plain mapping response into a :class:`GatewayPage`.

    Accepts the archive envelope (``receipt``/``source_version``/
    ``revoked_records``) as well as a raw Airtable-style list response
    (``records`` plus ``offset``), synthesising receipts from what is present.
    """
    raw_records = data.get("records") or []
    records = tuple(dict(record) for record in raw_records)

    receipt_data = data.get("receipt")
    receipt_mapping = receipt_data if isinstance(receipt_data, Mapping) else {}

    source_version = _string(
        receipt_mapping.get("source_version")
        or data.get("source_version")
        or data.get("version")
    )
    next_cursor = _string(
        receipt_mapping.get("next_cursor")
        or receipt_mapping.get("offset")
        or data.get("next_cursor")
        or data.get("offset")
    )
    revoked_raw = (
        receipt_mapping.get("revoked_records")
        or data.get("revoked_records")
        or data.get("revocations")
        or ()
    )
    revocations = tuple(
        (
            item
            if isinstance(item, RevocationReceipt)
            else _parse_revocation(
                item,
                default_version=source_version,
                request_id=request.request_id,
            )
        )
        for item in revoked_raw
    )
    revoked_ids = tuple(
        receipt_mapping.get("revoked_record_ids")
        or (revocation.record_id for revocation in revocations)
    )

    received_count = receipt_mapping.get("received_count")
    if received_count is None:
        received_count = data.get("received_count", len(records))
    page_number = int(
        receipt_mapping.get("page_number", data.get("page_number", request.page_number))
    )
    page_key = (
        _string(
            receipt_mapping.get("page_key") or data.get("page_key") or request.page_key
        )
        or request.page_key
    )
    has_next = bool(
        receipt_mapping.get("has_next", data.get("has_next", next_cursor is not None))
    )

    receipt = PageReceipt(
        request_id=_string(receipt_mapping.get("request_id") or data.get("request_id"))
        or request.request_id,
        source_version=source_version,
        page_number=page_number,
        page_key=page_key,
        received_count=int(received_count),
        requested_page_size=(
            int(receipt_mapping["requested_page_size"])
            if receipt_mapping.get("requested_page_size") is not None
            else None
        ),
        next_cursor=next_cursor,
        has_next=has_next,
        revoked_record_ids=tuple(str(record_id) for record_id in revoked_ids),
        version_receipt_id=_string(receipt_mapping.get("version_receipt_id")),
    )

    version_receipt = None
    version_receipt_data = data.get("version_receipt")
    if isinstance(version_receipt_data, Mapping):
        version_receipt = SourceVersionReceipt(
            version=str(version_receipt_data.get("version") or source_version or ""),
            receipt_id=_string(version_receipt_data.get("receipt_id")),
            request_id=_string(version_receipt_data.get("request_id")),
            observed_at=_string(version_receipt_data.get("observed_at")),
        )
    elif source_version is not None:
        version_receipt = SourceVersionReceipt(
            version=source_version,
            request_id=receipt.request_id,
        )

    return GatewayPage(
        records=records,
        receipt=receipt,
        revocations=revocations,
        version_receipt=version_receipt,
    )


class CallableGateway:
    """Adapt a plain callable ``(SignedRequest) -> mapping | GatewayPage``."""

    def __init__(
        self,
        handler: Callable[[SignedRequest], Mapping[str, Any] | GatewayPage],
    ) -> None:
        self._handler = handler

    def sign_request(
        self,
        query: ApprovedQuery,
        *,
        page_number: int,
        cursor: str | None = None,
    ) -> SignedRequest:
        return build_signed_request(query, page_number, cursor)

    def fetch(self, request: SignedRequest) -> GatewayPage:
        result = self._handler(request)
        if isinstance(result, GatewayPage):
            return result
        return gateway_page_from_mapping(result, request)


# ---------------------------------------------------------------------------
# Table-driven in-memory archive gateway
# ---------------------------------------------------------------------------


@dataclass
class ScriptedPage:
    """One scripted page in :class:`InMemoryArchiveGateway`."""

    records: list[dict[str, Any]]
    version: str = "v1"
    next_cursor: str | None = None
    revocations: tuple[RevocationReceipt, ...] = ()
    received_count: int | None = None
    has_next: bool | None = None

    def to_gateway_page(self, request: SignedRequest) -> GatewayPage:
        revocations = tuple(
            replace(
                revocation,
                source_version=revocation.source_version or self.version,
                request_id=revocation.request_id or request.request_id,
            )
            for revocation in self.revocations
        )
        next_cursor = self.next_cursor
        receipt = PageReceipt(
            request_id=request.request_id,
            source_version=self.version,
            page_number=request.page_number,
            page_key=request.cursor or f"page-{request.page_number}",
            received_count=(
                self.received_count
                if self.received_count is not None
                else len(self.records)
            ),
            requested_page_size=request.query.page_size,
            next_cursor=next_cursor,
            has_next=(
                self.has_next if self.has_next is not None else next_cursor is not None
            ),
            revoked_record_ids=tuple(
                revocation.record_id for revocation in revocations
            ),
        )
        return GatewayPage(
            records=tuple(dict(record) for record in self.records),
            receipt=receipt,
            revocations=revocations,
            version_receipt=SourceVersionReceipt(
                version=self.version,
                request_id=request.request_id,
            ),
        )


class InMemoryArchiveGateway:
    """
    Deterministic in-memory archive gateway for tests and simulations.

    Pages are registered per approved query as an ordered script.  Each
    :class:`ScriptedPage` declares the source version it was served from, so a
    script can reproduce a mid-stream version advance.  Fault queues keyed by
    ``(query id, page number)`` raise scripted exceptions on successive fetch
    attempts; the ``connected`` flag reproduces disconnect/reconnect.
    """

    def __init__(self) -> None:
        self._pages: dict[str, list[ScriptedPage]] = {}
        self._queries: dict[str, ApprovedQuery] = {}
        self.faults: dict[tuple[str, int], deque[BaseException]] = {}
        self.call_log: list[SignedRequest] = []
        self.connected: bool = True
        self.sign_count: int = 0

    def register(
        self,
        query: ApprovedQuery | Mapping[str, Any],
        pages: list[ScriptedPage],
    ) -> ApprovedQuery:
        approved = ApprovedQuery.coerce(query)
        self._queries[approved.query_id] = approved
        self._pages[approved.query_id] = list(pages)
        return approved

    def add_pages(
        self,
        query: ApprovedQuery | Mapping[str, Any],
        pages: list[ScriptedPage],
    ) -> ApprovedQuery:
        approved = ApprovedQuery.coerce(query)
        self._queries.setdefault(approved.query_id, approved)
        self._pages.setdefault(approved.query_id, []).extend(pages)
        return approved

    def add_fault(
        self,
        query: ApprovedQuery | Mapping[str, Any] | str,
        page_number: int,
        *exceptions: BaseException,
    ) -> None:
        if isinstance(query, str):
            query_id = query
        else:
            query_id = ApprovedQuery.coerce(query).query_id
        self.faults.setdefault((query_id, page_number), deque()).extend(exceptions)

    def disconnect(self) -> None:
        self.connected = False

    def reconnect(self) -> None:
        self.connected = True

    def sign_request(
        self,
        query: ApprovedQuery,
        *,
        page_number: int,
        cursor: str | None = None,
    ) -> SignedRequest:
        self.sign_count += 1
        return build_signed_request(query, page_number, cursor)

    def fetch(self, request: SignedRequest) -> GatewayPage:
        self.call_log.append(request)
        if not self.connected:
            raise GatewayDisconnected(
                "Archive gateway connection is closed",
            )

        query_id = request.query.query_id
        pages = self._pages.get(query_id)
        if pages is None:
            raise GatewayError(f"No archived pages registered for query {query_id}")

        fault_queue = self.faults.get((query_id, request.page_number))
        if fault_queue:
            raise fault_queue.popleft()

        if request.page_number >= len(pages):
            raise GatewayError(
                f"Page {request.page_number} is beyond the registered "
                f"{len(pages)} page(s) for query {query_id}"
            )
        return pages[request.page_number].to_gateway_page(request)

    @property
    def request_count(self) -> int:
        """Number of times the gateway actually performed a fetch."""
        return len(self.call_log)

    def request_ids(self) -> tuple[str, ...]:
        return tuple(request.request_id for request in self.call_log)


# ---------------------------------------------------------------------------
# Shared page archive with single-flight coalescing
# ---------------------------------------------------------------------------

PageCacheKey = tuple[str, str, int]


class PageArchive:
    """
    Thread-safe store of confirmed pages shared by subscriptions.

    Pages are keyed by ``(query identity, source version, page number)``; the
    signed-request identity is a secondary key used for retries and
    concurrent coalescing.  A fetch of one request id is single-flighted:
    concurrent readers share one gateway call and one archived page.
    """

    def __init__(self, *, name: str = "archive") -> None:
        self.name = name
        self._versioned: dict[PageCacheKey, ArchivedPage] = {}
        self._by_request: dict[str, PageCacheKey] = {}
        self._inflight: dict[str, threading.Event] = {}
        self._errors: dict[str, BaseException] = {}
        self._lock = threading.RLock()
        self.fetch_log: list[SignedRequest] = []

    @staticmethod
    def cache_key(
        query_id: str,
        source_version: str | None,
        page_number: int,
    ) -> PageCacheKey:
        return (query_id, source_version or "", page_number)

    def get_page(
        self,
        query_id: str,
        source_version: str | None,
        page_number: int,
    ) -> ArchivedPage | None:
        return self._versioned.get(
            self.cache_key(query_id, source_version, page_number)
        )

    def get_request_page(self, request_id: str) -> ArchivedPage | None:
        key = self._by_request.get(request_id)
        return self._versioned[key] if key is not None else None

    def cache_page(self, page: ArchivedPage, request: SignedRequest) -> None:
        with self._lock:
            key = self.cache_key(
                request.query.query_id,
                page.source_version,
                page.page_number,
            )
            self._versioned[key] = page
            self._by_request[request.request_id] = key
            self._errors.pop(request.request_id, None)

    def fetch_page(
        self,
        request: SignedRequest,
        gateway: ArchiveGateway,
    ) -> ArchivedPage:
        """
        Return the archived page for ``request``, fetching it once on miss.

        Concurrent callers for the same request coalesce onto the leader's
        gateway call.  A failed fetch is not cached and can be retried.
        """
        with self._lock:
            key = self._by_request.get(request.request_id)
            if key is not None:
                return self._versioned[key]
            inflight_event = self._inflight.get(request.request_id)
            if inflight_event is not None:
                leader = False
                completion_event = inflight_event
            else:
                leader = True
                completion_event = threading.Event()
                self._inflight[request.request_id] = completion_event

        if not leader:
            completion_event.wait()
            with self._lock:
                error = self._errors.get(request.request_id)
                if error is not None:
                    raise error
                key = self._by_request[request.request_id]
                return self._versioned[key]

        try:
            response = gateway.fetch(request)
            archived = ArchivedPage(
                receipt=response.receipt,
                records=response.records,
                revocations=response.revocations,
                version_receipt=response.version_receipt,
            )
        except BaseException as error:  # noqa: BLE001 - propagated to waiters
            with self._lock:
                self._errors[request.request_id] = error
                self._inflight.pop(request.request_id, None)
                completion_event.set()
            raise

        with self._lock:
            cache_key = self.cache_key(
                request.query.query_id,
                archived.source_version,
                archived.page_number,
            )
            self._versioned[cache_key] = archived
            self._by_request[request.request_id] = cache_key
            self._errors.pop(request.request_id, None)
            self._inflight.pop(request.request_id, None)
            self.fetch_log.append(request)
            completion_event.set()
        return archived

    def pages(self) -> tuple[ArchivedPage, ...]:
        with self._lock:
            return tuple(self._versioned.values())

    @property
    def fetch_count(self) -> int:
        return len(self.fetch_log)

    def __len__(self) -> int:
        with self._lock:
            return len(self._versioned)


# ---------------------------------------------------------------------------
# Subscription
# ---------------------------------------------------------------------------


class Subscription:
    """
    A resumable paginated subscription for one :class:`ApprovedQuery`.

    The subscription pins the source version of its first confirmed page and
    validates every later receipt against that pin.  Confirmed pages are held
    in the shared :class:`PageArchive` and in this subscription's ordered
    range; retries re-send the identical :class:`SignedRequest`, and
    disconnect/reconnect resumes from the last confirmed cursor without
    re-reading the received range.
    """

    def __init__(
        self,
        query: ApprovedQuery | Mapping[str, Any],
        gateway: (
            ArchiveGateway | Callable[[SignedRequest], Mapping[str, Any] | GatewayPage]
        ),
        archive: PageArchive | None = None,
        *,
        retry_policy: RetryPolicy | None = None,
        name: str | None = None,
        pin_version: str | None = None,
    ) -> None:
        self.query = ApprovedQuery.coerce(query)
        if callable(gateway) and not hasattr(gateway, "fetch"):
            self.gateway: ArchiveGateway = CallableGateway(gateway)
        else:
            self.gateway = gateway  # type: ignore[assignment]
        if archive is None:
            archive = PageArchive(name=f"archive-{self.query.short_query_id}")
        self.archive = archive
        self.retry_policy = retry_policy or RetryPolicy()
        self.name = name or f"subscription:{self.query.short_query_id}"
        self.pin_version = pin_version
        self.status: SubscriptionStatus = SubscriptionStatus.NOT_STARTED
        self.pinned_version: str | None = pin_version
        self.pending: PendingState | None = None
        self.last_error: BaseException | None = None
        self.events: list[DeliveryEvent] = []
        self._pages: list[ArchivedPage] = []
        self._cursor: str | None = None
        self._next_page_number = 0
        self._last_request_id = ""

    # -- readable state ----------------------------------------------------

    @property
    def source_version(self) -> str | None:
        """The source version this subscription is currently pinned to."""
        return self.pinned_version

    @property
    def pages(self) -> tuple[ArchivedPage, ...]:
        """Confirmed pages in receive order (the true received range)."""
        return tuple(self._pages)

    @property
    def receipts(self) -> tuple[PageReceipt, ...]:
        return tuple(page.receipt for page in self._pages)

    @property
    def records(self) -> tuple[ArchivedRecord, ...]:
        """Active records with their true projection and source-page proof."""
        return tuple(
            archived
            for page in self._pages
            for archived in page.to_records(self.query.fields)
        )

    @property
    def revoked_records(self) -> tuple[ArchivedRecord, ...]:
        return tuple(
            ArchivedRecord.from_revocation(revocation, page=page)
            for page in self._pages
            for revocation in page.revocations
        )

    @property
    def revocations(self) -> tuple[RevocationReceipt, ...]:
        return tuple(
            revocation for page in self._pages for revocation in page.revocations
        )

    @property
    def request_ids(self) -> tuple[str, ...]:
        return tuple(page.request_id for page in self._pages)

    @property
    def received_range(self) -> ReceiveRange:
        counts = tuple(page.receipt.received_count for page in self._pages)
        request_ids = self.request_ids
        first_page: int | None
        last_page: int | None
        if self._pages:
            first_page = self._pages[0].page_number
            last_page = self._pages[-1].page_number
            source_version = self._pages[-1].source_version or self.pinned_version
        else:
            first_page = None
            last_page = None
            source_version = self.pinned_version
        return ReceiveRange(
            query_id=self.query.query_id,
            source_version=source_version,
            first_page=first_page,
            last_page=last_page,
            page_count=len(self._pages),
            record_count=sum(counts),
            received_counts=counts,
            request_ids=request_ids,
        )

    # -- request construction and fetching ---------------------------------

    def _sign_next_request(self) -> SignedRequest:
        signer = getattr(self.gateway, "sign_request", None)
        request: SignedRequest
        if callable(signer):
            request = signer(
                self.query,
                page_number=self._next_page_number,
                cursor=self._cursor,
            )
        else:
            request = build_signed_request(
                self.query,
                self._next_page_number,
                self._cursor,
            )
        self._last_request_id = request.request_id
        return request

    def _acquire_page(self, request: SignedRequest) -> ArchivedPage:
        if self.pinned_version is not None:
            cached = self.archive.get_page(
                self.query.query_id,
                self.pinned_version,
                self._next_page_number,
            )
            if cached is not None:
                return cached
        cached = self.archive.get_request_page(request.request_id)
        if cached is not None:
            return cached
        return self._fetch_with_retry(request)

    def _fetch_with_retry(self, request: SignedRequest) -> ArchivedPage:
        policy = self.retry_policy
        attempt = 0
        while True:
            attempt += 1
            try:
                return self.archive.fetch_page(request, self.gateway)
            except Exception as error:  # noqa: BLE001 - classified below
                retryable, retry_after = classify_temporary_error(error, policy)
                if not retryable or attempt >= policy.max_attempts:
                    self.events.append(
                        DeliveryEvent(
                            kind="failed",
                            request_id=request.request_id,
                            attempt=attempt,
                            error=repr(error),
                            retry_after=retry_after,
                        )
                    )
                    if isinstance(error, TemporaryGatewayError):
                        raise RetryExhausted(attempt, error) from error
                    raise
                self.events.append(
                    DeliveryEvent(
                        kind="retry",
                        request_id=request.request_id,
                        attempt=attempt,
                        error=repr(error),
                        retry_after=retry_after,
                    )
                )
                delay = policy.delay_for(attempt)
                if retry_after is not None:
                    delay = max(delay, retry_after)
                policy.wait(delay)

    # -- progression -------------------------------------------------------

    def _mark_pending_version(
        self,
        page: ArchivedPage,
        *,
        observed_version: str | None,
    ) -> SubscriptionPendingError:
        pending = PendingState(
            reason=PendingReason.VERSION_ADVANCED.value,
            detail=(
                f"Subscription is pinned to source version "
                f"{self.pinned_version!r}, but page {page.page_number} was "
                f"served from {observed_version!r}; only the new version's "
                "remaining pages are available."
            ),
            pinned_version=self.pinned_version,
            observed_version=observed_version,
            next_page_number=self._next_page_number,
            next_cursor=self._cursor,
        )
        self.pending = pending
        self.status = SubscriptionStatus.PENDING_VERSION
        return SubscriptionPendingError(pending)

    def next_page(self) -> ArchivedPage:
        """
        Return the next confirmed page.

        Raises :class:`StopIteration` when the query range is fully read and
        :class:`SubscriptionPendingError` when the remainder is explicitly
        pending (for example after a source-version advance).  Gateway failures
        after retries are recorded on the subscription and re-raised.
        """
        if self.status is SubscriptionStatus.COMPLETED:
            raise StopIteration("Subscription has completed")
        if self.status is SubscriptionStatus.PENDING_VERSION:
            assert self.pending is not None
            raise SubscriptionPendingError(self.pending)

        request = self._sign_next_request()
        try:
            page = self._acquire_page(request)
        except Exception as error:
            self.status = SubscriptionStatus.FAILED
            self.last_error = error
            raise

        observed_version = page.source_version
        if self.pinned_version is None:
            self.pinned_version = observed_version
        elif observed_version is not None and observed_version != self.pinned_version:
            raise self._mark_pending_version(page, observed_version=observed_version)

        self._pages.append(page)
        self.pending = None
        self.last_error = None
        self._cursor = page.next_cursor
        self._next_page_number += 1
        if not page.receipt.has_next or page.next_cursor is None:
            self.status = SubscriptionStatus.COMPLETED
        else:
            self.status = SubscriptionStatus.IN_PROGRESS
        return page

    def iter_pages(self) -> Iterator[ArchivedPage]:
        """Yield confirmed pages until completion or an explicit pending state."""
        while True:
            try:
                yield self.next_page()
            except StopIteration:
                return
            except SubscriptionPendingError:
                return

    def reconnect(self) -> Subscription:
        """Notify a gateway that the connection has been re-established."""
        reconnect = getattr(self.gateway, "reconnect", None)
        if callable(reconnect):
            reconnect()
        self.events.append(
            DeliveryEvent(kind="reconnect", request_id=self._last_request_id)
        )
        return self

    def resume(self, version: str | None = None) -> SubscriptionReport:
        """
        Continue reading after a failure or a pending version transition.

        With ``version=None`` a pending version transition is NOT silently
        crossed: the current pending report is returned so the remainder stays
        explicitly pending.  Pass ``version`` to explicitly re-pin to a new
        source version and continue from the same page position.
        """
        if version is not None and (
            self.status is SubscriptionStatus.PENDING_VERSION
            or self.pinned_version != version
        ):
            previous_version = self.pinned_version
            self.pinned_version = version
            self.pin_version = version
            self.pending = None
            self.status = (
                SubscriptionStatus.IN_PROGRESS
                if self._pages
                else SubscriptionStatus.NOT_STARTED
            )
            self.events.append(
                DeliveryEvent(
                    kind="version_switch",
                    request_id=self._last_request_id,
                    error=f"{previous_version!r} -> {version!r}",
                )
            )
        elif self.status is SubscriptionStatus.PENDING_VERSION:
            return self.report()
        elif self.status is SubscriptionStatus.COMPLETED:
            return self.report()
        elif self.status is SubscriptionStatus.FAILED:
            self.last_error = None
            self.status = (
                SubscriptionStatus.IN_PROGRESS
                if self._pages
                else SubscriptionStatus.NOT_STARTED
            )
            self.events.append(
                DeliveryEvent(
                    kind="resume",
                    request_id=self._last_request_id,
                )
            )
        return self.read_all()

    def read_all(self) -> SubscriptionReport:
        """Drain the subscription and return a :class:`SubscriptionReport`."""
        while self.status not in (
            SubscriptionStatus.COMPLETED,
            SubscriptionStatus.PENDING_VERSION,
            SubscriptionStatus.FAILED,
        ):
            try:
                self.next_page()
            except SubscriptionPendingError:
                break
            except Exception as error:  # noqa: BLE001 - reported below
                if self.status is not SubscriptionStatus.FAILED:
                    self.status = SubscriptionStatus.FAILED
                    self.last_error = error
                break
        return self.report()

    def report(self) -> SubscriptionReport:
        """Build the current report without performing any new request."""
        range_info = self.received_range
        return SubscriptionReport(
            name=self.name,
            query=self.query,
            query_id=self.query.query_id,
            status=self.status,
            source_version=self.pinned_version,
            pages=self.pages,
            records=self.records,
            revoked_records=self.revoked_records,
            revocations=self.revocations,
            received_range=range_info,
            pending=self.pending,
            events=tuple(self.events),
            request_ids=self.request_ids,
            archive_request_count=self.archive.fetch_count,
            last_error=self.last_error,
        )

    def __iter__(self) -> Iterator[ArchivedPage]:
        return self.iter_pages()

    def __repr__(self) -> str:
        return (
            f"<Subscription {self.name} status={self.status.value} "
            f"pages={len(self._pages)} version={self.pinned_version!r}>"
        )


def read_subscription(
    query: ApprovedQuery | Mapping[str, Any],
    gateway: (
        ArchiveGateway | Callable[[SignedRequest], Mapping[str, Any] | GatewayPage]
    ),
    *,
    archive: PageArchive | None = None,
    retry_policy: RetryPolicy | None = None,
    name: str | None = None,
    pin_version: str | None = None,
) -> SubscriptionReport:
    """Create a :class:`Subscription` and drain it in one call."""
    return Subscription(
        query,
        gateway,
        archive=archive,
        retry_policy=retry_policy,
        name=name,
        pin_version=pin_version,
    ).read_all()


# ---------------------------------------------------------------------------
# Vocabulary aliases
# ---------------------------------------------------------------------------

#: The paginated subscription reader, under the "page subscription" name.
PageSubscription = Subscription

#: The same reader under the archive-subscription vocabulary.
ArchiveSubscription = Subscription

#: A confirmed page stored by the archive.
ConfirmedPage = ArchivedPage

#: A provenance-bearing record archived from a source page.
PageRecord = ArchivedRecord

#: The source-version receipt carried by a page.
VersionReceipt = SourceVersionReceipt

#: An explicit revocation receipt for an original stable record.
RecordRevocation = RevocationReceipt

#: The canonical identity of the originally approved query.
QueryIdentity = ApprovedQuery

#: The gateway protocol, under the shorter gateway vocabulary.
Gateway = ArchiveGateway
