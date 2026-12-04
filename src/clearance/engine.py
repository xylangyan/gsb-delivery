"""Loan-clearance engine built on strict pycountry field semantics.

Domain mapping of the business rules onto pycountry:

* A "desk" (检索台 / 数字仓) queries a fixed set of ISO 639 fields.
  The old desk only queries ``alpha_2``; the new warehouse queries
  ``alpha_3`` and ``bibliographic``.
* An "approval card" is signed on exactly one official field
  (``alpha_2``, ``alpha_3`` or ``bibliographic``).  Identification is
  performed with :meth:`Database.get` on that exact field only.  The
  fuzzy :meth:`Database.lookup` helper must never be used, because it
  would happily turn an unsupported value (e.g. ``alpha_3='ger'``) into
  a valid record.
* A card resolves to exactly one language record, whose ``alpha_3`` is
  its identity.  ``de`` / ``deu`` / ``ger`` are three official fields of
  the same record ``deu``.
* A macrolanguage substitute (e.g. generic ``zho`` covering a ``cmn``
  book) is only allowed when the card explicitly carries macro
  authorization *and* the work order explicitly declares the
  macrolanguage edge.  The book's original precise language is always
  preserved on the manifest.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

import pycountry

FIELD_ALPHA_2 = "alpha_2"
FIELD_ALPHA_3 = "alpha_3"
FIELD_BIBLIOGRAPHIC = "bibliographic"
KNOWN_FIELDS = (FIELD_ALPHA_2, FIELD_ALPHA_3, FIELD_BIBLIOGRAPHIC)


class UnknownCardField(ValueError):
    """Raised when a card names a field that pycountry does not index."""


class InvalidCard(ValueError):
    """Raised when a card cannot be validated against an exact field."""


def exact_record(card_field: str, card_value: str):
    """Resolve a card through one exact pycountry field.

    Only ``Database.get(field=value)`` is used.  The fuzzy ``lookup()``
    path is intentionally unavailable here so that an unsupported value
    is never promoted to a valid record.

    Returns the language record or ``None`` when the field is known but
    holds no record with that exact value.  Raises ``UnknownCardField``
    when the field itself is not an indexed pycountry attribute.
    """
    if card_field not in KNOWN_FIELDS:
        raise UnknownCardField(card_field)
    try:
        return pycountry.languages.get(**{card_field: card_value})
    except KeyError as exc:  # pragma: no cover - defensive, guarded above
        raise UnknownCardField(card_field) from exc


def record_identity(record) -> str:
    """Return the stable identity (``alpha_3``) of a language record."""
    return record.alpha_3


def record_field_value(record, card_field: str) -> Optional[str]:
    """Return a record's exact value for a field, or ``None``.

    A desk accepts a card only when the record backing the card actually
    carries a value in one of the desk's queried fields.
    """
    return getattr(record, card_field, None)


@dataclass(frozen=True)
class Desk:
    """A delivery cabinet with a fixed set of queried fields."""

    desk_id: str
    label: str
    queried_fields: tuple[str, ...]

    def accepts(self, record) -> bool:
        return any(
            record_field_value(record, queried) is not None
            for queried in self.queried_fields
        )


OLD_DESK = Desk(
    desk_id="old_retrieval_desk",
    label="旧检索台 alpha_2 清册",
    queried_fields=(FIELD_ALPHA_2,),
)
NEW_DESK = Desk(
    desk_id="digital_warehouse",
    label="数字仓 alpha_3/bibliographic 清册",
    queried_fields=(FIELD_ALPHA_3, FIELD_BIBLIOGRAPHIC),
)


@dataclass(frozen=True)
class Card:
    """An original approval card signed on one exact field.

    ``quota`` is the number of distinct books the card may be lent to
    under the work order.  ``macro_allowed`` is the explicit on-card
    authorization for macrolanguage substitution; it defaults to off
    and must never be inferred.  ``eligible_requesters`` restricts who
    may draw the card (``None`` means anybody may draw it).
    """

    card_id: str
    card_field: str
    card_value: str
    quota: int
    macro_allowed: bool = False
    eligible_requesters: Optional[frozenset[str]] = None
    origin: str = "work_order"
    note: str = ""

    def record(self):
        record = exact_record(self.card_field, self.card_value)
        if record is None:
            raise InvalidCard(
                f"{self.card_id}: no exact record for "
                f"{self.card_field}={self.card_value!r}"
            )
        return record

    def available_to(self, requester: str) -> bool:
        return (
            self.eligible_requesters is None
            or requester in self.eligible_requesters
        )


@dataclass(frozen=True)
class Book:
    """A book request pinned to one pycountry language record.

    ``exact_field`` / ``exact_value`` record the book's original precise
    language attribute; they are preserved verbatim on every manifest.
    """

    book_id: str
    requester: str
    record_alpha_3: str
    exact_field: str
    exact_value: str
    title: str = ""


@dataclass(frozen=True)
class Leg:
    """One desk-specific delivery leg of a book."""

    desk_id: str
    card_id: str
    macro_substitute: bool


@dataclass(frozen=True)
class Assignment:
    """A complete two-manifest delivery using one original card."""

    book_id: str
    card_id: str
    macro_substitute: bool
    legs: tuple[Leg, ...]


@dataclass
class Undeliverable:
    book_id: str
    reasons: list[str]
    candidate_cards: list[str] = field(default_factory=list)


@dataclass
class ManifestEntry:
    desk_id: str
    book_id: str
    requester: str
    record_alpha_3: str
    record_name: str
    record_scope: str
    card_record_alpha_3: str
    original_field: str
    original_value: str
    card_id: str
    card_field: str
    card_value: str
    macro_substitute: bool
    preserved_language: str

    def as_dict(self) -> dict:
        return {
            "desk_id": self.desk_id,
            "book_id": self.book_id,
            "requester": self.requester,
            "record_alpha_3": self.record_alpha_3,
            "record_name": self.record_name,
            "record_scope": self.record_scope,
            "card_record_alpha_3": self.card_record_alpha_3,
            "original_field": self.original_field,
            "original_value": self.original_value,
            "card_id": self.card_id,
            "card_field": self.card_field,
            "card_value": self.card_value,
            "macro_substitute": self.macro_substitute,
            "preserved_language": self.preserved_language,
        }


@dataclass
class Solution:
    run_label: str
    assignments: list[Assignment]
    undeliverable: list[Undeliverable]
    delivered_count: int
    macro_count: int
    total_solutions: int
    optimal_cost_witnesses: list[dict[str, str]]
    invalid_cards: list[str]
    manifests: dict[str, list[ManifestEntry]]

    def manifest(self, desk: Desk) -> list[ManifestEntry]:
        return self.manifests[desk.desk_id]


class WorkOrder:
    """A batch of book requests, cards and explicit macro edges."""

    def __init__(
        self,
        books: list[Book],
        cards: list[Card],
        macro_edges: Optional[dict[str, set[str]]] = None,
        desks: tuple[Desk, ...] = (OLD_DESK, NEW_DESK),
    ) -> None:
        self.books = list(books)
        self.cards = list(cards)
        self.macro_edges = macro_edges or {}
        self.desks = desks
        self.audit_events: list[str] = []

    def validate_books(self) -> list[str]:
        """Every book's exact field must resolve to its pinned record."""
        errors: list[str] = []
        for book in self.books:
            record = exact_record(book.exact_field, book.exact_value)
            if record is None:
                errors.append(
                    f"{book.book_id}: {book.exact_field}="
                    f"{book.exact_value!r} has no exact record"
                )
            elif record.alpha_3 != book.record_alpha_3:
                errors.append(
                    f"{book.book_id}: pins {book.record_alpha_3} but the "
                    f"exact field resolves to {record.alpha_3}"
                )
        return errors

    def issue_card(self, card: Card) -> None:
        """Supplementary issuance of an additional approval card."""
        self.cards.append(card)
        self.audit_events.append(
            f"issue_card {card.card_id} field={card.card_field} "
            f"value={card.card_value!r} quota={card.quota} "
            f"macro_allowed={card.macro_allowed}"
        )

    def revoke_quota(self, card_id: str, amount: int = 1) -> None:
        """Revoke one or more lending quotas from an existing card."""
        for index, candidate in enumerate(self.cards):
            if candidate.card_id != card_id:
                continue
            remaining = max(0, candidate.quota - amount)
            self.cards[index] = Card(
                card_id=candidate.card_id,
                card_field=candidate.card_field,
                card_value=candidate.card_value,
                quota=remaining,
                macro_allowed=candidate.macro_allowed,
                eligible_requesters=candidate.eligible_requesters,
                origin=candidate.origin,
                note=candidate.note,
            )
            self.audit_events.append(
                f"revoke_quota {card_id} amount={amount} "
                f"remaining={remaining}"
            )
            return
        raise KeyError(f"unknown card: {card_id}")

    def _macro_edge_exists(self, macro_alpha_3: str, book_alpha_3: str) -> bool:
        return book_alpha_3 in self.macro_edges.get(macro_alpha_3, set())

    def _leg_for(
        self, book: Book, card: Card, resolved, desk: Desk
    ) -> Optional[Leg]:
        card_identity = record_identity(resolved)
        if card_identity == book.record_alpha_3:
            macro = False
        elif card.macro_allowed and self._macro_edge_exists(
            card_identity, book.record_alpha_3
        ):
            macro = True
        else:
            return None
        if not desk.accepts(resolved):
            return None
        return Leg(
            desk_id=desk.desk_id,
            card_id=card.card_id,
            macro_substitute=macro,
        )

    def _assignment_options(
        self, book: Book
    ) -> tuple[list[Assignment], list[str], list[str]]:
        """Return feasible same-card assignments and rejection detail."""
        options: list[Assignment] = []
        seen_cards: list[str] = []
        blockers: list[str] = []
        for card in self.cards:
            if not card.available_to(book.requester):
                continue
            seen_cards.append(card.card_id)
            try:
                resolved = card.record()
            except InvalidCard:
                blockers.append(
                    f"{card.card_id}: exact field validation failed"
                )
                continue
            legs = tuple(
                leg
                for desk in self.desks
                if (leg := self._leg_for(book, card, resolved, desk))
                is not None
            )
            if len(legs) != len(self.desks):
                card_identity = record_identity(resolved)
                if card_identity != book.record_alpha_3:
                    blockers.append(
                        f"{card.card_id}: macrolanguage substitution not "
                        f"authorized for {book.record_alpha_3}"
                    )
                else:
                    blockers.append(
                        f"{card.card_id}: record lacks a field licensed "
                        f"by one desk"
                    )
                continue
            macro = any(leg.macro_substitute for leg in legs)
            options.append(
                Assignment(
                    book_id=book.book_id,
                    card_id=card.card_id,
                    macro_substitute=macro,
                    legs=legs,
                )
            )
        return options, seen_cards, blockers

    def _structural_reasons(
        self, book: Book, blockers: list[str], seen_cards: list[str]
    ) -> list[str]:
        if not seen_cards:
            return ["no card eligible for this requester"]
        reasons = list(blockers)
        if not reasons:
            reasons.append("all eligible cards exhausted by quota")
        return reasons

    def solve(self, run_label: str = "run", witness_cap: int = 5) -> Solution:
        valid_cards: dict[str, Card] = {}
        invalid_cards: list[str] = []
        for card in self.cards:
            try:
                card.record()
            except InvalidCard:
                invalid_cards.append(card.card_id)
                continue
            valid_cards[card.card_id] = card

        per_book: list[tuple[Book, list[Assignment], list[str], list[str]]] = []
        for book in self.books:
            options, seen_cards, blockers = self._assignment_options(book)
            per_book.append((book, options, seen_cards, blockers))

        solutions: list[list[Optional[Assignment]]] = []

        def enumerate_solutions(
            index: int, chosen: list[Optional[Assignment]]
        ) -> None:
            if index == len(per_book):
                solutions.append(list(chosen))
                return
            _, options, _, _ = per_book[index]
            for assignment in options:
                chosen.append(assignment)
                enumerate_solutions(index + 1, chosen)
                chosen.pop()
            chosen.append(None)  # this book may be left undelivered
            enumerate_solutions(index + 1, chosen)
            chosen.pop()

        enumerate_solutions(0, [])

        def cost(candidate: list[Optional[Assignment]]):
            delivered = sum(1 for item in candidate if item is not None)
            macro = sum(
                1
                for item in candidate
                if item is not None and item.macro_substitute
            )
            return -delivered, macro

        def quota_violated(candidate: list[Optional[Assignment]]) -> bool:
            used: dict[str, int] = {}
            for item in candidate:
                if item is None:
                    continue
                used[item.card_id] = used.get(item.card_id, 0) + 1
            return any(
                used[card_id] > valid_cards[card_id].quota
                for card_id in used
            )

        feasible = [
            candidate
            for candidate in solutions
            if not quota_violated(candidate)
        ]

        # Deterministic tie-break only: the work order's optimization
        # criteria are (1) maximize delivered books and (2) minimize
        # macrolanguage substitutions.  Anything still tied is reported
        # through optimal_cost_witnesses.  To make the printed solution
        # reproducible we protect the most constrained requesters first
        # (a requester holding fewer valid cards has no fallback), then
        # the books with fewer feasible cards, and within a book prefer
        # non-macro delivery over macro delivery over non-delivery.
        option_counts = {
            book.book_id: len(options) for book, options, _, _ in per_book
        }
        requester_alternatives: dict[str, int] = {}
        for book, *_ in per_book:
            if book.requester in requester_alternatives:
                continue
            requester_alternatives[book.requester] = sum(
                1
                for card in valid_cards.values()
                if card.available_to(book.requester)
            )
        constrained_order = sorted(
            (book.book_id for book, *_ in per_book),
            key=lambda book_id: (
                requester_alternatives[
                    next(
                        book.requester
                        for book, *_ in per_book
                        if book.book_id == book_id
                    )
                ],
                option_counts[book_id],
                book_id,
            ),
        )
        index_by_book = {
            book.book_id: position
            for position, (book, *_) in enumerate(per_book)
        }

        def tie_break(candidate: list[Optional[Assignment]]):
            key: tuple = ()
            for book_id in constrained_order:
                item = candidate[index_by_book[book_id]]
                if item is None:
                    state, card = 2, ""
                elif item.macro_substitute:
                    state, card = 1, item.card_id
                else:
                    state, card = 0, item.card_id
                key += (state, card)
            return key

        feasible.sort(
            key=lambda candidate: (cost(candidate), tie_break(candidate))
        )
        best = feasible[0]
        best_cost = cost(best)
        seen_witness_keys: set[tuple] = set()
        witnesses: list[dict[str, str]] = []
        for candidate in feasible:
            if cost(candidate) != best_cost:
                continue
            mapping = {
                item.book_id: item.card_id
                for item in candidate
                if item is not None
            }
            key = tuple(sorted(mapping.items()))
            if key in seen_witness_keys:
                continue
            seen_witness_keys.add(key)
            witnesses.append(mapping)
            if len(witnesses) >= witness_cap:
                break

        assignments = [item for item in best if item is not None]
        delivered_books = {item.book_id for item in assignments}
        used_by_card: dict[str, list[str]] = {}
        for item in assignments:
            used_by_card.setdefault(item.card_id, []).append(item.book_id)
        undeliverable: list[Undeliverable] = []
        for book, options, seen_cards, blockers in per_book:
            if book.book_id in delivered_books:
                continue
            reasons: list[str] = []
            for assignment in options:
                card = valid_cards[assignment.card_id]
                if card.quota == 0:
                    reasons.append(
                        f"{card.card_id}: lending quota is zero "
                        "(revoked or exhausted)"
                    )
                else:
                    reasons.append(
                        f"{card.card_id}: quota of {card.quota} exhausted "
                        f"in the optimal allocation; used by "
                        f"{used_by_card.get(card.card_id, [])}"
                    )
            if not options:
                reasons = self._structural_reasons(book, blockers, seen_cards)
            else:
                reasons.extend(blockers)
            undeliverable.append(
                Undeliverable(
                    book_id=book.book_id,
                    reasons=reasons,
                    candidate_cards=[
                        assignment.card_id for assignment in options
                    ],
                )
            )

        manifests = {
            desk.desk_id: self._build_manifest(desk, assignments)
            for desk in self.desks
        }
        return Solution(
            run_label=run_label,
            assignments=assignments,
            undeliverable=undeliverable,
            delivered_count=len(assignments),
            macro_count=sum(
                1
                for item in assignments
                if item.macro_substitute
            ),
            total_solutions=len(feasible),
            optimal_cost_witnesses=witnesses,
            invalid_cards=invalid_cards,
            manifests=manifests,
        )

    def _build_manifest(
        self, desk: Desk, assignments: list[Assignment]
    ) -> list[ManifestEntry]:
        entries: list[ManifestEntry] = []
        for assignment in sorted(assignments, key=lambda item: item.book_id):
            book = next(
                candidate
                for candidate in self.books
                if candidate.book_id == assignment.book_id
            )
            card = next(
                candidate
                for candidate in self.cards
                if candidate.card_id == assignment.card_id
            )
            card_record = card.record()
            book_record = pycountry.languages.get(
                alpha_3=book.record_alpha_3
            )
            leg = next(
                item
                for item in assignment.legs
                if item.desk_id == desk.desk_id
            )
            entries.append(
                ManifestEntry(
                    desk_id=desk.desk_id,
                    book_id=book.book_id,
                    requester=book.requester,
                    record_alpha_3=book.record_alpha_3,
                    record_name=book_record.name,
                    record_scope=book_record.scope,
                    card_record_alpha_3=card_record.alpha_3,
                    original_field=book.exact_field,
                    original_value=book.exact_value,
                    card_id=card.card_id,
                    card_field=card.card_field,
                    card_value=card.card_value,
                    macro_substitute=leg.macro_substitute,
                    preserved_language=(
                        f"{book.exact_field}={book.exact_value}"
                    ),
                )
            )
        return entries
