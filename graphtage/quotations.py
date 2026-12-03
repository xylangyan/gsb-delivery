"""Pre-quoted Levenshtein distances for label pairs whose pairing has been approved in advance.

:mod:`graphtage.batch_distance` prices whatever pairs a caller hands it. This module sits one level above that: it
only prices pairs that an approval handoff has signed off on, keeps one quotation slot per *distinct* approved pair
no matter how many applications repeat it, and answers every application with its own receipt recording the original
identifiers on both ends and the distance that was quoted.

The vocabulary is that of a pricing desk:

* A :class:`QuotationRequest` is one application, carrying its own request id, the original ids of both labels, and
  the two original strings. Two applications may carry byte-for-byte identical strings; they are still two
  applications and each gets its own :class:`QuotationReceipt`.
* A *quote* is one priced, distinct pair. Identical pairs of the same kind (both :class:`str` or both
  :class:`bytes`) share one quote and therefore pay for one distance computation. A :class:`str` pair and a
  :class:`bytes` pair are never the same quote, even when the bytes are that string's UTF-8 encoding.
* A quotation *slot* holds one active quote. The ledger has a fixed slot limit: a brand-new pair never evicts a
  quote that is still in force. It is deferred until an expiry or a revocation frees a slot, at which point the
  signed result may be reused or the pair may be released and recomputed.
* Approvals arrive on their own thread as signed versions. Each version is captured in an immutable
  :class:`ApprovalSnapshot`, so loading a newer table never dislodges the credentials a previous handoff is still
  holding.

Pairs that have never been approved are never priced: they stay :class:`PendingReview`, and the fact that their two
strings happen to occur in some other approved pair grants them nothing. Pairs that mix :class:`str` with
:class:`bytes` are recorded as :class:`InapplicableRequest` rather than compared.

"""

import threading
import types
from collections.abc import Hashable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from .batch_distance import all_flat
from .levenshtein import levenshtein_distance

StringLike = str | bytes
"""The two kinds of original a label may carry."""

PairKey = tuple[type, StringLike, StringLike]
"""The identity of a distinct pair: the shared kind plus the two directed originals."""

DEFAULT_QUOTE_LIMIT = 8
"""The number of simultaneously active quotes a ledger holds unless one is constructed with another limit."""

ACTIVE = "active"
EXPIRED = "expired"
REVOKED = "revoked"

NOT_APPROVED = "not-approved"
MIXED_TYPES = "mixed-str-and-bytes"
QUOTE_LIMIT = "quote-limit-reached"


@dataclass(frozen=True)
class QuotationRequest:
    """One application to have a pair of originals priced.

    Attributes:
        request_id: The application's own identifier. Re-sending the same id with the same originals is an
            idempotent resend; re-sending it with different originals is a :class:`QuotationConflict`.
        left_id: The original identifier of the left label.
        right_id: The original identifier of the right label.
        left: The original left string, either a :class:`str` or :class:`bytes`.
        right: The original right string.

    """

    request_id: Hashable
    left_id: Hashable
    right_id: Hashable
    left: StringLike
    right: StringLike

    def __post_init__(self):
        if not isinstance(self.left, (str, bytes)):
            raise TypeError(
                f"QuotationRequest.left must be str or bytes, but got {type(self.left).__name__}: {self.left!r}"
            )
        if not isinstance(self.right, (str, bytes)):
            raise TypeError(
                f"QuotationRequest.right must be str or bytes, but got {type(self.right).__name__}: {self.right!r}"
            )

    @property
    def key(self) -> PairKey:
        """The distinct-pair identity this application would be quoted under."""
        return type(self.left), self.left, self.right

    @property
    def same_kind(self) -> bool:
        """Whether both originals are :class:`str` or both :class:`bytes`."""
        return type(self.left) is type(self.right)


def _same_originals(request: QuotationRequest, other: QuotationRequest) -> bool:
    """Returns whether two requests quote the exact same originals."""
    return (
        type(request.left) is type(other.left)
        and type(request.right) is type(other.right)
        and request.left == other.left
        and request.right == other.right
    )


@dataclass(frozen=True)
class QuotationReceipt:
    """The priced answer to one approved application.

    Every application gets its own receipt, even when it shares a quote with an earlier one.

    Attributes:
        request_id: The application this receipt answers.
        left_id: The original identifier of the left label, copied from the request.
        right_id: The original identifier of the right label, copied from the request.
        left: The original left string that was compared.
        right: The original right string that was compared.
        distance: The Levenshtein distance between the originals.
        quote_id: The quote slot that holds the priced pair, shared by every application of the same distinct pair.
        batch_id: The pricing batch in which this receipt was issued.

    """

    request_id: Hashable
    left_id: Hashable
    right_id: Hashable
    left: StringLike
    right: StringLike
    distance: int
    quote_id: int
    batch_id: int


@dataclass(frozen=True)
class _UnpricedApplication:
    """Shared fields for the categories that never reach a distance computation."""

    request_id: Hashable
    left_id: Hashable
    right_id: Hashable
    left: StringLike
    right: StringLike
    reason: str


@dataclass(frozen=True)
class PendingReview(_UnpricedApplication):
    """An application whose pairing has never been approved, so it waits and occupies no quote slot."""


@dataclass(frozen=True)
class InapplicableRequest(_UnpricedApplication):
    """An application whose sides mix :class:`str` and :class:`bytes`, so no batch reading applies to it."""


@dataclass(frozen=True)
class DeferredQuote(_UnpricedApplication):
    """An approved application that could not open a slot because the quote limit was already full."""


@dataclass(frozen=True)
class QuotationFailure:
    """An approved application whose distance could not be computed.

    A failure never occupies a quote slot and never enters the formal receipt table for its batch. It remains
    queryable in the batch history, and it is retried only through :meth:`QuotationLedger.retry_failures`, which
    re-reads the permissions currently in force.

    """

    request_id: Hashable
    left_id: Hashable
    right_id: Hashable
    left: StringLike
    right: StringLike
    error: str
    batch_id: int


@dataclass(frozen=True)
class QuotationConflict:
    """An application reusing a request id with different originals than the first one did.

    The incoming application is refused and nothing about the earlier request changes.

    """

    request_id: Hashable
    existing: QuotationRequest
    incoming_left: StringLike
    incoming_right: StringLike


@dataclass(frozen=True)
class QuoteRecord:
    """The public, immutable view of one quote slot.

    Attributes:
        quote_id: The slot's identifier within its ledger.
        left: The original left string held by the quote.
        right: The original right string held by the quote.
        distance: The quoted distance.
        status: One of :data:`ACTIVE`, :data:`EXPIRED`, or :data:`REVOKED`.
        request_ids: Every request id currently relying on this quote.
        batch_id: The batch that opened the slot.
        reused_from: The quote id whose signed distance this one was re-signed from, if any.

    """

    quote_id: int
    left: StringLike
    right: StringLike
    distance: int | None
    status: str
    request_ids: tuple[Hashable, ...]
    batch_id: int | None
    reused_from: int | None = None


@dataclass(frozen=True)
class QuotationBatchResult:
    """Everything that happened while processing one pricing batch, kept apart by category.

    Attributes:
        batch_id: The batch's identifier within its ledger.
        version: The approval version that was in force while the batch ran.
        receipts: The applications that were priced.
        pending: The applications still awaiting approval.
        inapplicable: The applications that mix :class:`str` with :class:`bytes`.
        deferred: The approved applications waiting for a quote slot to free.
        failures: The applications whose distance computation failed.
        conflicts: The applications that reused an id with different originals.

    """

    batch_id: int
    version: int
    receipts: tuple[QuotationReceipt, ...] = ()
    pending: tuple[PendingReview, ...] = ()
    inapplicable: tuple[InapplicableRequest, ...] = ()
    deferred: tuple[DeferredQuote, ...] = ()
    failures: tuple[QuotationFailure, ...] = ()
    conflicts: tuple[QuotationConflict, ...] = ()


@dataclass(frozen=True)
class ApprovalSnapshot:
    """An immutable view of the credentials signed under one approval version.

    The mappings are copies taken under the ledger lock, so a later approval, revocation, or slot eviction never
    mutates a snapshot an earlier handoff is still preparing its table from.

    Attributes:
        version: The approval version this snapshot was taken at.
        batch_id: The pricing batch tied to the version, or :const:`None` when approvals were applied on their own.
        approved_requests: Each approved request id mapped to the request as signed.
        request_status: Each request id mapped to :data:`ACTIVE`, :data:`EXPIRED`, or :data:`REVOKED`.
        active_quotes: Each active pair key mapped to its quote record.
        receipts: The latest receipt issued under each request id.

    """

    version: int
    batch_id: int | None
    approved_requests: Mapping[Hashable, QuotationRequest]
    request_status: Mapping[Hashable, str]
    active_quotes: Mapping[PairKey, QuoteRecord]
    receipts: Mapping[Hashable, QuotationReceipt]


@dataclass
class _QuoteEntry:
    """The mutable ledger state behind one distinct pair."""

    quote_id: int
    key: PairKey
    left: StringLike
    right: StringLike
    distance: int | None
    status: str
    sequence: int
    batch_id: int | None
    reused_from: int | None = None
    request_ids: set[Hashable] = field(default_factory=set)

    def record(self) -> QuoteRecord:
        """Projects the entry into its immutable public view."""
        return QuoteRecord(
            quote_id=self.quote_id,
            left=self.left,
            right=self.right,
            distance=self.distance,
            status=self.status,
            request_ids=tuple(sorted(self.request_ids, key=repr)),
            batch_id=self.batch_id,
            reused_from=self.reused_from,
        )


class QuotationLedger:
    """Prices approved label pairs, one quote per distinct pair, with bounded slots and versioned handoffs.

    The ledger is safe to use from the thread that prices batches and the thread that delivers approval versions:
    every operation takes the same re-entrant lock, and all shared state that leaves the ledger does so as an
    immutable snapshot or tuple.

    Args:
        quote_limit: The maximum number of quotes that may be active at once. A new pair beyond the limit is
            deferred rather than evicting an in-force quote.

    """

    def __init__(self, *, quote_limit: int = DEFAULT_QUOTE_LIMIT):
        if quote_limit < 1:
            raise ValueError(f"quote_limit must be at least 1, but got {quote_limit}")
        self._lock = threading.RLock()
        self._quote_limit = quote_limit
        self._requests: dict[Hashable, QuotationRequest] = {}
        self._id_status: dict[Hashable, str] = {}
        self._quotes: dict[PairKey, _QuoteEntry] = {}
        self._active: set[PairKey] = set()
        self._latest_receipt: dict[Hashable, QuotationReceipt] = {}
        self._receipt_log: list[QuotationReceipt] = []
        self._pending: dict[Hashable, PendingReview] = {}
        self._failures: dict[Hashable, QuotationFailure] = {}
        self._conflicts: dict[Hashable, QuotationConflict] = {}
        self._deferred: dict[Hashable, DeferredQuote] = {}
        self._inapplicable: dict[Hashable, InapplicableRequest] = {}
        self._snapshots: dict[int, ApprovalSnapshot] = {}
        self._history: dict[int, QuotationBatchResult] = {}
        self._version = 0
        self._batch = 0
        self._quote_seq = 0

    @property
    def quote_limit(self) -> int:
        """The number of simultaneously active quotes this ledger allows."""
        return self._quote_limit

    @property
    def active_quote_count(self) -> int:
        """The number of distinct, in-force quoted pairs, which is what the fee allowance is counted against."""
        with self._lock:
            return len(self._active)

    def apply_approvals(
        self,
        approvals: Iterable[QuotationRequest] = (),
        *,
        revocations: Iterable[Hashable] = (),
        version: int | None = None,
    ) -> ApprovalSnapshot:
        """Signs a new approval version into the ledger and returns the snapshot taken at that version.

        Args:
            approvals: The requests whose pairings this version approves. A request id that already exists with the
                same originals is idempotent; one with different originals records a conflict and is not signed.
            revocations: Request ids whose pair permission this version withdraws. Withdrawing frees the pair's
                quote slot only when no other approved request still holds that same pair; receipts already issued
                stay queryable regardless.
            version: An explicit version number, for approvals delivered out of order. When omitted, the ledger
                assigns the next integer. Reusing a version number is an error.

        Returns:
            ApprovalSnapshot: The immutable credentials in force immediately after this version was applied.

        Raises:
            ValueError: If ``version`` was already used, or a revocation names an unknown request id.

        """
        with self._lock:
            signed_version = self._open_version(version)
            for request in approvals:
                self._register_approval(request)
            for request_id in revocations:
                self._withdraw(request_id, REVOKED)
            snapshot = self._snapshot(signed_version, None)
            self._snapshots[signed_version] = snapshot
            return snapshot

    def quote_batch(
        self,
        requests: Sequence[QuotationRequest],
        *,
        approvals: Iterable[QuotationRequest] = (),
        revocations: Iterable[Hashable] = (),
        backend: str | None = None,
    ) -> QuotationBatchResult:
        """Applies one approval version and then prices a batch of applications against it.

        Approved applications whose pair already has an active quote reuse it. Approved applications for a new
        distinct pair open a slot, share one native batch distance computation with the other new pairs, and each
        still receive their own receipt. Unapproved applications stay pending, mixed-type applications are marked
        inapplicable, and pairs that would exceed the slot limit are deferred without touching any existing quote.

        Args:
            requests: The applications to process.
            approvals: Approvals to sign before processing, as in :meth:`apply_approvals`.
            revocations: Request ids to revoke before processing.
            backend: The batch distance backend name to pass to :func:`graphtage.batch_distance.all_flat`.

        Returns:
            QuotationBatchResult: The categorized outcome, also stored and retrievable by its batch id.

        """
        with self._lock:
            signed_approvals = list(approvals)
            signed_revocations = list(revocations)
            if signed_approvals or signed_revocations:
                signed_version = self._open_version(None)
                for request in signed_approvals:
                    self._register_approval(request)
                for request_id in signed_revocations:
                    self._withdraw(request_id, REVOKED)
                self._snapshots[signed_version] = self._snapshot(signed_version, None)
            else:
                # A pricing batch with no new credentials runs under the version already in force.
                signed_version = self._version
            self._batch += 1
            result = self._process(list(requests), self._batch, signed_version, backend)
            self._history[self._batch] = result
            return result

    def request_review(self, request: QuotationRequest) -> PendingReview | None:
        """Submits an application that has not been approved.

        It is recorded as pending, never computed, and occupies no slot. Submitting the same id with different
        originals records a conflict and returns :const:`None`, leaving the earlier application untouched.

        Args:
            request: The application to hold for review.

        Returns:
            Optional[PendingReview]: The pending record, or :const:`None` when the id conflicts with an earlier one.

        """
        with self._lock:
            if self._conflict_for(request) is not None:
                self._conflicts[request.request_id] = self._conflict_for(request)
                return None
            pending = PendingReview(
                request.request_id, request.left_id, request.right_id, request.left, request.right, NOT_APPROVED
            )
            self._pending[request.request_id] = pending
            return pending

    def expire(self, request_ids: Iterable[Hashable]) -> None:
        """Marks the pair permissions held by the given request ids as expired, freeing their quote slots.

        Expiry, like revocation, never removes an issued receipt or a historical batch record. An expired pair that
        is approved again later is re-signed from the held distance when a slot is free, rather than recomputed.

        Args:
            request_ids: The request ids whose permissions expire.

        Raises:
            ValueError: If any id is unknown.

        """
        with self._lock:
            for request_id in request_ids:
                self._withdraw(request_id, EXPIRED)

    def retry_failures(self, *, backend: str | None = None) -> QuotationBatchResult:
        """Retries applications whose distance computation failed, under the permissions currently in force.

        The latest signed approvals are re-read first: a failure whose request id has since been revoked or expired
        is dropped and not retried, while failures still holding permission go through the normal pricing path.
        Historical failure records stay in their original batch tables.

        Args:
            backend: The batch distance backend name to use for any new computation.

        Returns:
            QuotationBatchResult: The outcome of the retry batch.

        """
        with self._lock:
            candidates = []
            for request_id, _failure in tuple(self._failures.items()):
                if request_id in self._id_status:
                    self._failures.pop(request_id, None)
                    continue
                candidates.append(self._requests[request_id])
            return self._retry(candidates, backend)

    def retry_deferred(self, *, backend: str | None = None) -> QuotationBatchResult:
        """Reprices applications that were deferred at the quote limit, now that a slot may have freed.

        Applications whose permission was withdrawn while they waited are dropped rather than retried.

        Args:
            backend: The batch distance backend name to use for any new computation.

        Returns:
            QuotationBatchResult: The outcome of the retry batch.

        """
        with self._lock:
            candidates = []
            for request_id, _deferred in tuple(self._deferred.items()):
                request = self._requests.get(request_id)
                if request is None or request_id in self._id_status:
                    self._deferred.pop(request_id, None)
                    continue
                candidates.append(request)
            return self._retry(candidates, backend)

    def receipt(self, request_id: Hashable) -> QuotationReceipt:
        """Returns the latest receipt issued for a request id.

        Raises:
            KeyError: If no receipt has ever been issued for the id.

        """
        with self._lock:
            return self._latest_receipt[request_id]

    def receipt_issues(self, request_id: Hashable) -> tuple[QuotationReceipt, ...]:
        """Returns every receipt ever issued for a request id, in issue order."""
        with self._lock:
            return tuple(receipt for receipt in self._receipt_log if receipt.request_id == request_id)

    def request(self, request_id: Hashable) -> QuotationRequest:
        """Returns the request as originally signed under an id.

        Raises:
            KeyError: If the id was never approved.

        """
        with self._lock:
            return self._requests[request_id]

    def quote_for(self, left: StringLike, right: StringLike) -> QuoteRecord | None:
        """Returns the active quote for a pair, or :const:`None` if none is in force.

        Only an exact match on kind and both originals counts: seeing each string in some other pair grants nothing.

        """
        with self._lock:
            entry = self._quotes.get((type(left), left, right))
            if entry is None or entry.status != ACTIVE:
                return None
            return entry.record()

    def quotes(self) -> tuple[QuoteRecord, ...]:
        """Returns every active quote, in the order its slot was opened."""
        with self._lock:
            active = sorted(self._active, key=lambda key: self._quotes[key].sequence)
            return tuple(self._quotes[key].record() for key in active)

    def pending_reviews(self) -> tuple[PendingReview, ...]:
        """Returns the applications still waiting for approval."""
        with self._lock:
            return tuple(self._pending.values())

    def failures(self) -> tuple[QuotationFailure, ...]:
        """Returns the failed applications that have not since been priced successfully or withdrawn."""
        with self._lock:
            return tuple(self._failures.values())

    def conflicts(self) -> tuple[QuotationConflict, ...]:
        """Returns every conflict recorded against a reused request id."""
        with self._lock:
            return tuple(self._conflicts.values())

    def inapplicable_requests(self) -> tuple[InapplicableRequest, ...]:
        """Returns every mixed-type application the ledger declined."""
        with self._lock:
            return tuple(self._inapplicable.values())

    def deferred_quotes(self) -> tuple[DeferredQuote, ...]:
        """Returns the approved applications still waiting for a quote slot."""
        with self._lock:
            return tuple(self._deferred.values())

    def batch(self, batch_id: int) -> QuotationBatchResult:
        """Returns a previously issued batch table, which keeps every category it was issued with.

        Raises:
            KeyError: If the batch id is unknown.

        """
        with self._lock:
            return self._history[batch_id]

    def batch_ids(self) -> tuple[int, ...]:
        """Returns the ids of every batch table still on record, in issue order."""
        with self._lock:
            return tuple(sorted(self._history))

    def snapshot(self, version: int) -> ApprovalSnapshot:
        """Returns the immutable credentials snapshot taken when an approval version was signed.

        Raises:
            KeyError: If the version is unknown.

        """
        with self._lock:
            return self._snapshots[version]

    def versions(self) -> tuple[int, ...]:
        """Returns the signed approval versions held by the ledger, in version order."""
        with self._lock:
            return tuple(sorted(self._snapshots))

    def _open_version(self, version: int | None) -> int:
        """Assigns or validates the next approval version number."""
        if version is None:
            self._version += 1
            return self._version
        if version in self._snapshots:
            raise ValueError(f"Approval version {version!r} has already been signed")
        self._version = max(self._version, version)
        return version

    def _register_approval(self, request: QuotationRequest) -> bool:
        """Signs one approved request, returning whether it was newly registered.

        A resend under the same id and originals reactivates an id that had lapsed. Different originals under a
        known id become a conflict instead and change nothing.

        """
        if self._conflict_for(request) is not None:
            self._conflicts[request.request_id] = self._conflict_for(request)
            return False
        if request.request_id in self._requests:
            self._id_status.pop(request.request_id, None)
            self._failures.pop(request.request_id, None)
            return False
        self._requests[request.request_id] = request
        self._id_status.pop(request.request_id, None)
        self._failures.pop(request.request_id, None)
        self._pending.pop(request.request_id, None)
        return True

    def _conflict_for(self, request: QuotationRequest) -> QuotationConflict | None:
        """Builds the conflict for an id that was first signed with different originals."""
        known = self._requests.get(request.request_id)
        if known is not None and not _same_originals(known, request):
            return QuotationConflict(request.request_id, known, request.left, request.right)
        pending = self._pending.get(request.request_id)
        if pending is not None and (pending.left, pending.right) != (request.left, request.right):
            existing = QuotationRequest(
                pending.request_id, pending.left_id, pending.right_id, pending.left, pending.right
            )
            return QuotationConflict(request.request_id, existing, request.left, request.right)
        return None

    def _withdraw(self, request_id: Hashable, status: str) -> None:
        """Revokes or expires one request id's permission, freeing its pair slot when it was the last holder."""
        request = self._requests.get(request_id)
        if request is None:
            raise ValueError(f"Cannot {status.lower()} an unknown request id {request_id!r}")
        self._id_status[request_id] = status
        entry = self._quotes.get(request.key)
        if entry is None:
            return
        entry.request_ids.discard(request_id)
        still_held = any(
            candidate.key == request.key and candidate_id not in self._id_status
            for candidate_id, candidate in self._requests.items()
        )
        if not still_held and entry.status == ACTIVE:
            entry.status = status
            self._active.discard(request.key)

    def _process(
        self,
        requests: Sequence[QuotationRequest],
        batch_id: int,
        version: int,
        backend: str | None,
    ) -> QuotationBatchResult:
        """Classifies every application and prices the ones that hold an active permission and a free slot."""
        receipts: list[QuotationReceipt] = []
        pending: list[PendingReview] = []
        inapplicable: list[InapplicableRequest] = []
        deferred: list[DeferredQuote] = []
        failures: list[QuotationFailure] = []
        conflicts: list[QuotationConflict] = []
        fresh: dict[PairKey, QuotationRequest] = {}
        followers: list[QuotationRequest] = []
        planned: list[tuple[QuotationRequest, _QuoteEntry]] = []
        opening = 0
        seen: set[Hashable] = set()
        for request in requests:
            if request.request_id in seen:
                # An idempotent resend already answered in this batch produces no second entry.
                continue
            seen.add(request.request_id)
            conflict = self._conflict_for(request)
            if conflict is not None:
                self._conflicts[request.request_id] = conflict
                conflicts.append(conflict)
                continue
            if request.request_id not in self._requests or request.request_id in self._id_status:
                record = PendingReview(
                    request.request_id,
                    request.left_id,
                    request.right_id,
                    request.left,
                    request.right,
                    NOT_APPROVED,
                )
                self._pending[request.request_id] = record
                pending.append(record)
                continue
            if not request.same_kind:
                record = InapplicableRequest(
                    request.request_id,
                    request.left_id,
                    request.right_id,
                    request.left,
                    request.right,
                    MIXED_TYPES,
                )
                self._inapplicable[request.request_id] = record
                inapplicable.append(record)
                continue
            key = request.key
            entry = self._quotes.get(key)
            existing_receipt = self._latest_receipt.get(request.request_id)
            if (
                existing_receipt is not None
                and entry is not None
                and entry.status == ACTIVE
                and (existing_receipt.left, existing_receipt.right) == (request.left, request.right)
            ):
                # An idempotent resend while its quote is still in force: answer with the receipt already signed.
                receipts.append(existing_receipt)
                continue
            if entry is not None and entry.status == ACTIVE:
                planned.append((request, entry))
                continue
            if key in fresh:
                followers.append(request)
                continue
            if len(self._active) + opening >= self._quote_limit:
                record = DeferredQuote(
                    request.request_id,
                    request.left_id,
                    request.right_id,
                    request.left,
                    request.right,
                    QUOTE_LIMIT,
                )
                self._deferred[request.request_id] = record
                deferred.append(record)
                continue
            opening += 1
            if entry is not None and entry.distance is not None:
                # The pair was signed once, then lapsed: re-sign from the held result without recomputing.
                planned.append((request, self._resign(entry, request, batch_id)))
            else:
                fresh[key] = request
        distances, failed_messages = self._price_fresh(fresh, backend, batch_id)
        failed_keys = set(failed_messages)
        for request in [*fresh.values(), *followers]:
            if request.key in failed_keys:
                failures.append(self._record_failure(request, failed_messages[request.key], batch_id))
                continue
            entry = self._quotes.get(request.key)
            if entry is None:
                entry = self._open_entry(request, distances[request.key], batch_id, None)
            planned.append((request, entry))
        for request, entry in planned:
            receipts.append(self._issue_receipt(request, entry, batch_id))
        return QuotationBatchResult(
            batch_id=batch_id,
            version=version,
            receipts=tuple(receipts),
            pending=tuple(pending),
            inapplicable=tuple(inapplicable),
            deferred=tuple(deferred),
            failures=tuple(failures),
            conflicts=tuple(conflicts),
        )

    def _retry(self, candidates: Sequence[QuotationRequest], backend: str | None) -> QuotationBatchResult:
        """Runs the normal pricing path for a retry batch and records its table."""
        self._batch += 1
        batch_id = self._batch
        for request in candidates:
            self._failures.pop(request.request_id, None)
            self._deferred.pop(request.request_id, None)
        result = self._process(candidates, batch_id, self._version, backend)
        self._history[batch_id] = result
        return result

    def _price_fresh(
        self,
        fresh: dict[PairKey, QuotationRequest],
        backend: str | None,
        batch_id: int,
    ) -> tuple[dict[PairKey, int], dict[PairKey, str]]:
        """Computes the distances of every new distinct pair in one native batch, isolating any pair that fails.

        A failure in the shared batch falls back to pricing the pairs one at a time, so one pair's broken
        computation neither occupies a slot nor keeps the other applications of the batch from being acknowledged.

        Args:
            fresh: The distinct pairs opening a slot in the current batch.
            backend: The batch distance backend name to pass through.
            batch_id: The batch whose failures the returned messages are attributed to.

        Returns:
            Tuple[Dict[PairKey, int], Dict[PairKey, str]]: The distances that computed successfully, and one
            message per pair whose computation failed.

        """
        if not fresh:
            return {}, {}
        ordered = list(fresh.values())
        try:
            values = self._native_distances([(request.left, request.right) for request in ordered], backend)
            return (
                {request.key: distance for request, distance in zip(ordered, values, strict=True)},
                {},
            )
        except Exception as batch_error:
            batch_message = str(batch_error)
        distances: dict[PairKey, int] = {}
        failed: dict[PairKey, str] = {}
        for request in ordered:
            try:
                distances[request.key] = levenshtein_distance(request.left, request.right)
            except Exception as error:
                failed[request.key] = str(error) or batch_message
        return distances, failed

    def _native_distances(self, pairs: Sequence[tuple[StringLike, StringLike]], backend: str | None) -> list[int]:
        """Prices same-kind pairs through the registered native batch distance entry point."""
        lefts = [left for left, _ in pairs]
        rights = [right for _, right in pairs]
        return [int(value) for value in all_flat(lefts, rights, backend=backend)]

    def _record_failure(self, request: QuotationRequest, message: str, batch_id: int) -> QuotationFailure:
        """Files a failed application without opening a quote slot."""
        failure = QuotationFailure(
            request.request_id,
            request.left_id,
            request.right_id,
            request.left,
            request.right,
            message,
            batch_id,
        )
        self._failures[request.request_id] = failure
        self._deferred.pop(request.request_id, None)
        return failure

    def _open_entry(
        self,
        request: QuotationRequest,
        distance: int,
        batch_id: int,
        reused_from: int | None,
    ) -> _QuoteEntry:
        """Opens an active quote slot for a distinct pair."""
        self._quote_seq += 1
        entry = _QuoteEntry(
            quote_id=self._quote_seq,
            key=request.key,
            left=request.left,
            right=request.right,
            distance=distance,
            status=ACTIVE,
            sequence=self._quote_seq,
            batch_id=batch_id,
            reused_from=reused_from,
        )
        self._quotes[request.key] = entry
        self._active.add(request.key)
        return entry

    def _resign(self, lapsed: _QuoteEntry, request: QuotationRequest, batch_id: int) -> _QuoteEntry:
        """Re-signs a lapsed pair from its held distance, reusing the signed result instead of recomputing."""
        return self._open_entry(request, int(lapsed.distance), batch_id, lapsed.quote_id)

    def _issue_receipt(
        self,
        request: QuotationRequest,
        entry: _QuoteEntry,
        batch_id: int,
    ) -> QuotationReceipt:
        """Issues one receipt for one application, recording the original ids and which quote answered it."""
        entry.request_ids.add(request.request_id)
        self._failures.pop(request.request_id, None)
        self._pending.pop(request.request_id, None)
        self._deferred.pop(request.request_id, None)
        receipt = QuotationReceipt(
            request_id=request.request_id,
            left_id=request.left_id,
            right_id=request.right_id,
            left=request.left,
            right=request.right,
            distance=int(entry.distance),
            quote_id=entry.quote_id,
            batch_id=batch_id,
        )
        self._latest_receipt[request.request_id] = receipt
        self._receipt_log.append(receipt)
        return receipt

    def _snapshot(self, version: int, batch_id: int | None) -> ApprovalSnapshot:
        """Takes an immutable copy of the credentials currently in force."""
        return ApprovalSnapshot(
            version=version,
            batch_id=batch_id,
            approved_requests=types.MappingProxyType(dict(self._requests)),
            request_status=types.MappingProxyType(dict(self._id_status)),
            active_quotes=types.MappingProxyType({key: self._quotes[key].record() for key in set(self._active)}),
            receipts=types.MappingProxyType(dict(self._latest_receipt)),
        )
