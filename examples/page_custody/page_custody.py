"""Custody of ``msgspec.Raw`` slices backed by reused receive pages.

Offline collectors parse inbound JSON out of a fixed-size ``bytearray`` page
that is handed to the next receive once processing finishes.  ``msgspec.Raw``
objects produced by a plain ``msgspec.json.decode(page, ...)`` are *live views*
into that page, so they dangle as soon as the page is overwritten.  This module
keeps durable, reopenable request tickets on top of that:

* a :class:`PageCustodian` is created per physical receive page, tagged with a
  monotonically increasing *generation*;
* ``issue`` registers a request (request emitted), ``confirm`` closes it
  (acknowledgement received) and ``reuse`` rolls the page to the next
  generation (page reassigned) -- the three actions are all journaled against
  the same original page generation;
* short-lived raw borrows are taken from the live page and returned at the end
  of the current processing pass, while anything that must outlive the page is
  backed by a minimal immutable byte copy;
* ``custody_plan`` computes the lower bound of bytes that actually have to be
  copied before the page is handed over, merging nested spans so an inner value
  already covered by an outer subtree is never counted twice, and returns the
  blocking requests when the copy budget cannot hold them;
* ``reopen`` serves a ticket from a new entry point after the page moved on,
  always returning the original bytes at the original offsets.

Confirmations are generation-scoped: an early acknowledgement only releases the
request it was registered against, and a stale acknowledgement arriving after
the ticket number was reused on a newer generation cannot close the new
request.

The module is pure Python on top of the public ``msgspec`` API; a normal
one-shot ``msgspec.json.decode`` call is unchanged when no custodian is used.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable

import msgspec

__all__ = [
    "Span",
    "Ticket",
    "BorrowedRaw",
    "CustodyPlan",
    "CustodyHandover",
    "PageReuseBlocked",
    "merge_spans",
    "union_length",
    "PageCustodian",
    "CollectorEntry",
]


@dataclass(frozen=True, slots=True)
class Span:
    """A half-open ``[start, end)`` byte span on an original page."""

    start: int
    end: int

    def __post_init__(self):
        if self.start < 0 or self.end < self.start:
            raise ValueError(f"invalid span: {self.start}..{self.end}")

    def __len__(self) -> int:
        return self.end - self.start

    def __iter__(self):
        return iter((self.start, self.end))

    def intersects(self, other: "Span") -> bool:
        return self.start < other.end and other.start < self.end

    def contains(self, other: "Span") -> bool:
        return self.start <= other.start and other.end <= self.end


@dataclass(frozen=True, slots=True)
class Ticket:
    """A reopenable request ticket.

    ``ticket_no`` may be reused on a later page generation; ``generation``
    disambiguates which request a confirmation actually belongs to.
    """

    ticket_no: int
    generation: int
    span: Span


@dataclass(frozen=True, slots=True)
class BorrowedRaw:
    """A raw object borrowed for the current processing pass.

    ``raw`` is a live view into the receive page while the page is pinned; it
    must be returned via :meth:`PageCustodian.return_borrow` before the page is
    reused.  Durable access after that goes through a ticket instead.
    """

    ticket_no: int
    generation: int
    span: Span
    raw: msgspec.Raw


@dataclass(frozen=True, slots=True)
class CustodyPlan:
    """Result of a custody lower-bound computation.

    ``spans`` are the disjoint, merged original spans that must stay readable;
    ``copy_bytes`` is the number of bytes in those spans and equals the length
    of the effective immutable ``Raw`` payloads once overlapping coverage is
    merged.  ``blocked`` lists the open requests responsible when the budget is
    exceeded, each with the original span it needs.
    """

    spans: tuple[Span, ...]
    copy_bytes: int
    fits: bool
    blocked: tuple[Ticket, ...] = field(default_factory=tuple)


class PageReuseBlocked(Exception):
    """Raised when a page cannot be handed over within the copy budget."""

    def __init__(self, plan: CustodyPlan):
        self.plan = plan
        blocked = ", ".join(
            f"#{ticket.ticket_no}@g{ticket.generation}:{tuple(ticket.span)}"
            for ticket in plan.blocked
        )
        super().__init__(
            f"need {plan.copy_bytes} immutable bytes for spans "
            f"{[tuple(s) for s in plan.spans]} but the budget is exhausted; "
            f"blocking requests: {blocked}"
        )


def merge_spans(spans: Iterable[Span]) -> list[Span]:
    """Merge overlapping or touching spans into disjoint spans, sorted."""

    ordered = sorted(spans, key=lambda span: (span.start, span.end))
    merged: list[Span] = []
    for span in ordered:
        if merged and span.start <= merged[-1].end:
            last = merged[-1]
            if span.end > last.end:
                merged[-1] = Span(last.start, span.end)
        else:
            merged.append(span)
    return merged


def union_length(spans: Iterable[Span]) -> int:
    """Total covered length after merging, never double-counting overlaps."""

    return sum(len(span) for span in merge_spans(spans))


class _Request:
    """Bookkeeping for one registered request on one page generation."""

    __slots__ = ("ticket_no", "generation", "span", "open", "anchored")

    def __init__(self, ticket_no: int, generation: int, span: Span):
        self.ticket_no = ticket_no
        self.generation = generation
        self.span = span
        self.open = True
        self.anchored: msgspec.Raw | None = None


class PageCustodian:
    """Per-page custody ledger for raw slices of a reused receive page.

    Parameters
    ----------
    page:
        The fixed-size receive ``bytearray`` (or any mutable buffer) holding
        the currently parsed message.
    generation:
        Original page generation; every later page reuse gets a fresh one.
    copy_budget:
        Maximum number of bytes that may be copied into immutable storage when
        handing the page over.  ``None`` means unlimited.
    """

    def __init__(
        self,
        page: bytearray,
        generation: int,
        copy_budget: int | None = None,
    ):
        self.page = page
        self.generation = generation
        self.copy_budget = copy_budget
        self._requests: dict[tuple[int, int], _Request] = {}
        self._borrows: dict[tuple[int, int], BorrowedRaw] = {}
        # Keyed by generation so reused page offsets never collide with the
        # immutable bytes retained for an earlier generation.
        self._anchors: dict[tuple[int, Span], msgspec.Raw] = {}
        self._reused = False

    # ------------------------------------------------------------------ utils

    @staticmethod
    def _key(ticket_no: int, generation: int) -> tuple[int, int]:
        return ticket_no, generation

    def _live_request(self, ticket_no: int, generation: int) -> _Request:
        request = self._requests.get(self._key(ticket_no, generation))
        if request is None:
            raise KeyError(
                f"no request registered for ticket {ticket_no} "
                f"on generation {generation}"
            )
        return request

    def _view(self, span: Span) -> memoryview:
        if span.end > len(self.page):
            raise ValueError(f"span {tuple(span)} exceeds page length")
        return memoryview(self.page)[span.start : span.end]

    def open_tickets(self) -> tuple[Ticket, ...]:
        """Tickets still awaiting confirmation on the current generation.

        Tickets of earlier generations stay in the ledger for generation-scoped
        confirmation and ``reopen``, but are settled by their own handover and
        therefore excluded here.
        """

        return tuple(
            Ticket(req.ticket_no, req.generation, req.span)
            for req in self._requests.values()
            if req.open and req.generation == self.generation
        )

    def outstanding_borrows(self) -> tuple[BorrowedRaw, ...]:
        """Short-term borrows not yet returned."""

        return tuple(self._borrows.values())

    @property
    def handed_over(self) -> bool:
        """Whether this generation's page has already been handed over."""

        return self._reused

    # ------------------------------------------------------------- registering

    def issue(self, ticket_no: int, span: Span) -> Ticket:
        """Register a request emitted for ``span`` on this page generation.

        Reissuing the same ticket number on the same generation is an error;
        reusing a number on a *new* generation is supported and the old ledger
        entry is kept so stale confirmations remain attributable.
        """

        if self._reused:
            raise RuntimeError(
                f"page generation {self.generation} was already handed over"
            )
        key = self._key(ticket_no, self.generation)
        if key in self._requests:
            raise ValueError(
                f"ticket {ticket_no} is already registered on generation "
                f"{self.generation}"
            )
        request = _Request(ticket_no, self.generation, span)
        self._requests[key] = request
        return Ticket(ticket_no, self.generation, span)

    def confirm(self, ticket_no: int, generation: int) -> Ticket | None:
        """Acknowledge a request, scoped to its original generation.

        A confirmation only releases the exact request registered for
        ``(ticket_no, generation)``.  A late confirmation for a generation that
        no longer has an open request (including a number reused on a newer
        generation) is ignored and returns ``None``.
        """

        request = self._requests.get(self._key(ticket_no, generation))
        if request is None or not request.open:
            return None  # stale ack: nothing on this generation to release
        request.open = False
        self._release_redundant_anchors(generation)
        return Ticket(request.ticket_no, request.generation, request.span)

    def _release_redundant_anchors(self, generation: int) -> None:
        """Drop immutable copies no open request of ``generation`` still needs.

        Custody never retains a longer snapshot than currently required: once a
        request is confirmed, every anchor of its generation that no remaining
        open span (exactly or partially) covers is released.
        """

        needed = merge_spans(
            [
                request.span
                for request in self._requests.values()
                if request.open and request.generation == generation
            ]
        )
        for anchor_generation, anchor_span in list(self._anchors):
            if anchor_generation != generation:
                continue
            if not any(anchor_span.intersects(span) for span in needed):
                del self._anchors[(anchor_generation, anchor_span)]
        for request in self._requests.values():
            if (
                request.generation != generation
                or request.open
                or request.anchored is None
            ):
                continue
            if not any(span.contains(request.span) for span in needed):
                request.anchored = None

    # ------------------------------------------------------------- raw access

    def borrow(self, ticket_no: int) -> BorrowedRaw:
        """Lend a live ``Raw`` view for one current processing pass.

        The view reads directly from the receive page and must be returned with
        :meth:`return_borrow` before the page is reused; no bytes are copied.
        """

        request = self._live_request(ticket_no, self.generation)
        if self._reused:
            raise RuntimeError(
                f"generation {self.generation} was handed over; reopen a "
                f"ticket instead of borrowing it"
            )
        if not request.open:
            raise ValueError(
                f"ticket {ticket_no} on generation {self.generation} "
                f"is already confirmed"
            )
        key = self._key(ticket_no, self.generation)
        if key in self._borrows:
            raise ValueError(f"ticket {ticket_no} is already borrowed")
        borrowed = BorrowedRaw(
            ticket_no,
            self.generation,
            request.span,
            msgspec.Raw(self._view(request.span)),
        )
        self._borrows[key] = borrowed
        return borrowed

    def return_borrow(self, ticket_no: int) -> None:
        """Return a short-term borrow; the live view must not be used after."""

        self._borrows.pop(self._key(ticket_no, self.generation), None)

    def anchor(self, ticket_no: int) -> msgspec.Raw:
        """Pin a request's original bytes into immutable storage.

        Only the request's own span is copied.  Anchored bytes stay readable
        through :meth:`reopen` after the page is overwritten or reused.
        """

        request = self._live_request(ticket_no, self.generation)
        if request.anchored is None:
            request.anchored = self._copy_span(self.generation, request.span)
        return request.anchored

    def _copy_span(self, generation: int, span: Span) -> msgspec.Raw:
        # ``bytes(...)`` takes an independent immutable copy; wrapping the
        # bytearray or a memoryview directly would stay a live page view.
        raw = msgspec.Raw(bytes(self._view(span)))
        self._anchors[(generation, span)] = raw
        return raw

    def _stored_bytes(self, generation: int, span: Span) -> msgspec.Raw:
        """Return immutable bytes for ``span`` after a handover.

        The span may be covered by a larger merged anchor (an outer subtree
        retained for another ticket); slice it out at the original relative
        offset so the ticket still gets exactly its own bytes.
        """

        exact = self._anchors.get((generation, span))
        if exact is not None:
            return exact
        for (anchor_generation, merged_span), raw in self._anchors.items():
            if anchor_generation == generation and merged_span.contains(span):
                offset = span.start - merged_span.start
                return msgspec.Raw(bytes(raw)[offset : offset + len(span)])
        raise KeyError(
            f"generation {generation} has no retained bytes covering span {tuple(span)}"
        )

    def reopen(self, ticket_no: int, generation: int | None = None) -> msgspec.Raw:
        """Reopen a ticket from a new entry point, returning original bytes.

        Serves the bytes registered when the request was issued, at the same
        original offsets, regardless of later page rewrites or reuse.  Raises
        ``KeyError`` if the request was confirmed (and therefore released) or
        was never anchored before page handover.
        """

        generation = self.generation if generation is None else generation
        request = self._live_request(ticket_no, generation)
        if not request.open:
            raise KeyError(
                f"ticket {ticket_no} on generation {generation} was confirmed "
                f"and its bytes were released"
            )
        if request.anchored is not None:
            return request.anchored
        if generation == self.generation and not self._reused:
            # Still on the live page: a ticket can be reopened without a copy.
            return msgspec.Raw(self._view(request.span))
        request.anchored = self._stored_bytes(generation, request.span)
        return request.anchored

    # --------------------------------------------------------- custody limits

    def custody_plan(
        self,
        spans: Iterable[Span] | None = None,
        raw_bytes: int | None = None,
    ) -> CustodyPlan:
        """Compute the immutable-byte lower bound for the open requests.

        Given the original page spans still needed (defaults to the spans of
        every open ticket) and the effective valid ``Raw`` byte count
        (``raw_bytes``; defaults to the merged union length), merge nested and
        overlapping spans so covered bytes are counted once.  When the result
        exceeds ``copy_budget`` the returned plan carries the disjoint spans
        that genuinely must be retained and the blocking open requests.
        """

        if spans is None:
            spans = [
                request.span
                for request in self._requests.values()
                if request.open and request.generation == self.generation
            ]
        spans = list(spans)
        merged = merge_spans(spans)
        needed = union_length(spans) if raw_bytes is None else raw_bytes
        budget = self.copy_budget
        fits = budget is None or needed <= budget
        blocked: tuple[Ticket, ...] = ()
        if not fits:
            blocking = [
                Ticket(req.ticket_no, req.generation, req.span)
                for req in self._requests.values()
                if req.open
                and req.generation == self.generation
                and any(req.span.intersects(span) for span in merged)
            ]
            blocked = tuple(sorted(blocking, key=lambda ticket: ticket.ticket_no))
        return CustodyPlan(tuple(merged), needed, fits, blocked)

    # ------------------------------------------------------------- handover

    def handover(self) -> "CustodyHandover":
        """Pin everything still open and hand the page to the next receive.

        Short-term borrows must have been returned first.  Only the merged
        union of open request spans is copied, so a nested value inside an
        already-retained subtree costs nothing extra and disjoint fields are
        counted separately.  Raises :class:`PageReuseBlocked` when the copy
        budget cannot hold the required bytes.
        """

        if self._borrows:
            outstanding = ", ".join(str(ticket_no) for ticket_no, _ in self._borrows)
            raise RuntimeError(
                f"cannot hand over page with outstanding borrows: {outstanding}"
            )
        plan = self.custody_plan()
        if not plan.fits:
            raise PageReuseBlocked(plan)
        for span in plan.spans:
            key = (self.generation, span)
            if key not in self._anchors:
                self._copy_span(self.generation, span)
        # A per-request copy that is strictly inside a retained merged anchor
        # is redundant: drop it and let reopen() slice the merged anchor, so
        # custody never holds more bytes than the union of required spans.
        merged_spans = set(plan.spans)
        for request in self._requests.values():
            if request.generation != self.generation:
                continue
            if not request.open or request.anchored is None:
                continue
            if request.span in merged_spans:
                continue
            redundant_key = (request.generation, request.span)
            if redundant_key in self._anchors:
                del self._anchors[redundant_key]
                request.anchored = None
        # Per-request slices of merged anchors are taken lazily on `reopen`,
        # so a nested value costs no extra custody bytes here.
        self._reused = True
        return CustodyHandover(
            self.generation,
            plan,
            {
                span: raw
                for (gen, span), raw in self._anchors.items()
                if gen == self.generation
            },
        )

    def reuse(self, page: bytearray, generation: int) -> "PageCustodian":
        """Roll the physical page into a new generation.

        Call :meth:`handover` first while the old bytes are still in the page.
        Anchors and tickets of prior generations stay reopenable on the new
        custodian, and a ticket number may be reused safely.
        """

        if not self._reused:
            raise RuntimeError("call handover() before reusing the page")
        if generation <= self.generation:
            raise ValueError(
                f"new generation {generation} must be greater than {self.generation}"
            )
        successor = PageCustodian(page, generation, self.copy_budget)
        successor._requests = self._requests
        successor._anchors = self._anchors
        return successor


@dataclass(frozen=True, slots=True)
class CustodyHandover:
    """Record of a page handover: generation, retained spans and anchors."""

    generation: int
    plan: CustodyPlan
    anchors: dict[Span, msgspec.Raw]


class CollectorEntry:
    """Thin collector-side entry point wiring decode, requests and custody.

    This is the optional custody entry point for a collector: it owns the
    fixed-size page, decodes one JSON message with ``msgspec`` while keeping
    the page pinned, and exposes the ledger for issuing tickets, taking raw
    borrows and deciding when the page may be recycled (and which immutable
    byte ranges must replace it).
    """

    def __init__(self, page_size: int = 1 << 16, copy_budget: int | None = None):
        self.page = bytearray(page_size)
        self._generation = -1
        self._message_len = 0
        self._copy_budget = copy_budget
        self.custodian: PageCustodian | None = None

    def load(self, message: bytes) -> PageCustodian:
        """Copy ``message`` into the page and open the next generation.

        If the previous generation was not handed over yet, an automatic
        :meth:`PageCustodian.handover` runs before the page is overwritten, so
        an over-budget set of open tickets (or an outstanding borrow) raises
        instead of silently corrupting pending material.  Prior tickets stay
        reopenable through the returned custodian.
        """

        if len(message) > len(self.page):
            raise ValueError("message does not fit in the receive page")
        if self.custodian is not None and not self.custodian.handed_over:
            self.custodian.handover()
        self._generation += 1
        self._message_len = len(message)
        self.page[: self._message_len] = message
        if self.custodian is None:
            self.custodian = PageCustodian(
                self.page, self._generation, self._copy_budget
            )
        else:
            self.custodian = self.custodian.reuse(self.page, self._generation)
        return self.custodian

    def decode(self, type=None):
        """One-shot ``msgspec.json.decode`` over the pinned page contents."""

        if self.custodian is None:
            raise RuntimeError("call load() before decode()")
        view = memoryview(self.page)[: self._message_len]
        return msgspec.json.decode(view, type=type)

    def handover(self) -> CustodyHandover:
        if self.custodian is None:
            raise RuntimeError("no active generation")
        return self.custodian.handover()

    def next_generation(self) -> PageCustodian:
        """Reassign the same physical page and return the new custodian."""

        if self.custodian is None:
            raise RuntimeError("no active generation")
        successor = self.custodian.reuse(self.page, self._generation + 1)
        self._generation += 1
        self.custodian = successor
        return successor
