"""Provisional field sign-off for incomplete JSON streams.

A receiving desk may hold a JSON response that is still fragmenting: the upstream
peer can cut a chunk in the middle of a backslash escape, a structural bracket, or
a multibyte character. This module never treats such a prefix as final. It combines:

- the already received, authentic bytes (the *checkpoint*),
- a finite plan of continuation tickets, each offering an original byte fragment,
  the next append position, and an optional terminal marker,

and answers, for named field paths, which values are safe to sign before the
complete document arrives.

Two repair entry points are kept strictly separate:

- :func:`json_repair.repair_json` with ``stream_stable=True`` produces the
  provisional preview displayed at the desk. Previews are never signed.
- Every still-legal completion is frozen through a plain, one-shot
  :func:`json_repair.repair_json` call (the same entry point used for the
  repository's approved repaired documents). Only values shared by every frozen
  completion can be signed.

Continuation tickets carry dispatch identifiers. The same identifier always names
the same fragment/position/terminal choice, even when it appears in several
chains. Ticket fragments are possibilities only: until they are actually received
through :meth:`StreamSignOff.advance`, nothing is appended to the authentic prefix.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from typing import Any, Literal

from .json_repair import repair_json
from .utils.constants import MISSING_VALUE, JSONReturnType

PathElement = str | int
JsonPath = tuple[PathElement, ...]
PathCategory = Literal["present", "missing", "type_error"]
SignOffStatus = Literal["signed", "string_prefix", "conflict", "error", "indeterminate"]

# Path resolution categories, mirroring how the frozen repair entry would respond.
PATH_PRESENT: PathCategory = "present"
PATH_MISSING: PathCategory = "missing"
PATH_TYPE_ERROR: PathCategory = "type_error"

# Sign-off statuses.
STATUS_SIGNED: SignOffStatus = "signed"
STATUS_STRING_PREFIX: SignOffStatus = "string_prefix"
STATUS_CONFLICT: SignOffStatus = "conflict"
STATUS_ERROR: SignOffStatus = "error"
STATUS_INDETERMINATE: SignOffStatus = "indeterminate"


def _decode(text: str | bytes) -> str:
    """Decode a byte fragment as UTF-8; only complete UTF-8 pieces are in scope."""
    if isinstance(text, bytes):
        try:
            return text.decode("utf-8")
        except UnicodeDecodeError as exc:
            msg = "Only complete UTF-8 checkpoints and fragments are supported."
            raise ValueError(msg) from exc
    return text


@dataclass(frozen=True)
class ContinuationTicket:
    """A possible original-byte continuation at a checkpoint.

    Args:
        dispatch_id: Identifier of this dispatch. Reusing an identifier always
            binds the same fragment, position and terminal flag.
        fragment: The original byte fragment that would be appended.
        position: Character offset at which the fragment is appended.
        terminal: Whether the stream may legally end after this fragment.
    """

    dispatch_id: str
    fragment: str
    position: int
    terminal: bool = False

    def __post_init__(self) -> None:
        if self.position < 0:
            msg = "Continuation positions cannot be negative."
            raise ValueError(msg)


@dataclass(frozen=True)
class Completion:
    """One fully assembled, frozen completion of the stream."""

    dispatch_chain: tuple[str, ...]
    document: str
    valid_json: bool


@dataclass(frozen=True)
class Witness:
    """What the frozen repair entry reports for one path on one completion."""

    dispatch_chain: tuple[str, ...]
    position: int
    category: PathCategory
    value: Any
    valid_json: bool


@dataclass
class FieldSignOff:
    """The signable verdict for one named field path."""

    path: JsonPath
    preview_category: PathCategory
    preview_value: Any
    status: SignOffStatus
    signed_value: Any = MISSING_VALUE
    unconfirmed_suffix: bool = False
    witnesses: tuple[Witness, ...] = ()
    conflict_witness: Witness | None = None
    reopen_dispatch_ids: frozenset[str] = frozenset()
    note: str = ""

    @property
    def signed(self) -> bool:
        """Whether anything at all can be signed for this path."""
        return self.status in (STATUS_SIGNED, STATUS_STRING_PREFIX)


@dataclass
class SignOffReport:
    """The full field sheet for a checkpoint."""

    checkpoint: int
    preview: JSONReturnType
    completions: tuple[Completion, ...]
    fields: tuple[FieldSignOff, ...]
    available_dispatch_ids: frozenset[str] = frozenset()
    unreachable_dispatch_ids: frozenset[str] = frozenset()

    def for_path(self, path: Sequence[PathElement] | JsonPath) -> FieldSignOff:
        """Return the sign-off record for a previously queried path."""
        target = tuple(path)
        for field_sign_off in self.fields:
            if field_sign_off.path == target:
                return field_sign_off
        msg = f"Path {target!r} was not included in this sign-off report."
        raise KeyError(msg)


def stream_preview(received: str | bytes) -> JSONReturnType:
    """Return the provisional ``stream_stable`` repair value for a prefix.

    The preview is display-only: it must never be used to issue an irreversible
    sign-off, because later fragments can still change it.
    """
    return repair_json(_decode(received), return_objects=True, stream_stable=True)


def _resolve(root: Any, path: JsonPath) -> tuple[PathCategory, Any]:
    """Resolve a path on a repaired root, classifying failures by entry response."""
    current = root
    for element in path:
        if isinstance(current, dict):
            if element in current:
                current = current[element]
            else:
                return PATH_MISSING, MISSING_VALUE
        elif isinstance(current, list):
            if isinstance(element, int) and not isinstance(element, bool) and 0 <= element < len(current):
                current = current[element]
            elif isinstance(element, int) and not isinstance(element, bool):
                return PATH_MISSING, MISSING_VALUE
            else:
                return PATH_TYPE_ERROR, MISSING_VALUE
        else:
            return PATH_TYPE_ERROR, MISSING_VALUE
    return PATH_PRESENT, current


def _same_json_value(left: Any, right: Any) -> bool:
    """Equality that keeps JSON types apart (``True`` is not ``1``)."""
    if isinstance(left, bool) or isinstance(right, bool):
        return isinstance(left, bool) and isinstance(right, bool) and bool(left == right)
    if type(left) is not type(right):
        return False
    return bool(left == right)


def _common_codepoint_prefix(values: Sequence[str]) -> str:
    shortest = min(len(value) for value in values)
    index = 0
    while index < shortest and all(value[index] == values[0][index] for value in values):
        index += 1
    return values[0][:index]


class StreamSignOff:
    """Evolve a stream checkpoint and derive provisional field sign-offs."""

    def __init__(
        self,
        received: str | bytes,
        tickets: Iterable[ContinuationTicket] = (),
        sealed: bool = False,
    ) -> None:
        self._received = _decode(received)
        self._tickets: dict[str, ContinuationTicket] = {}
        for ticket in tickets:
            self._add_ticket(ticket)
        # A sealed checkpoint is a declared stream endpoint: the received text is
        # itself the authentic complete document and no ticket can extend it.
        self._sealed = sealed
        self._completion_cache: tuple[Completion, ...] | None = None
        self._repair_cache: dict[str, JSONReturnType] = {}

    @property
    def received(self) -> str:
        """The authentic text held at the current checkpoint."""
        return self._received

    @property
    def checkpoint(self) -> int:
        """The character offset immediately after the received text."""
        return len(self._received)

    @property
    def sealed(self) -> bool:
        """Whether the checkpoint is a declared, terminal stream endpoint."""
        return self._sealed

    def _add_ticket(self, ticket: ContinuationTicket) -> None:
        existing = self._tickets.get(ticket.dispatch_id)
        if existing is not None and (
            existing.fragment != ticket.fragment
            or existing.position != ticket.position
            or existing.terminal != ticket.terminal
        ):
            msg = f"Dispatch {ticket.dispatch_id!r} is already bound to another fragment, position or terminal flag."
            raise ValueError(msg)
        self._tickets[ticket.dispatch_id] = ticket

    def _enumerate_completions(self) -> tuple[Completion, ...]:
        if self._completion_cache is not None:
            return self._completion_cache

        if self._sealed:
            self._completion_cache = (self._make_completion((), self._received),)
            return self._completion_cache
        by_position: dict[int, list[ContinuationTicket]] = {}
        for ticket in self._tickets.values():
            by_position.setdefault(ticket.position, []).append(ticket)

        chains: list[tuple[ContinuationTicket, ...]] = []

        def walk(position: int, chain: tuple[ContinuationTicket, ...], seen_positions: frozenset[int]) -> None:
            for ticket in by_position.get(position, ()):
                next_position = position + len(ticket.fragment)
                next_chain = (*chain, ticket)
                if ticket.terminal:
                    chains.append(next_chain)
                    continue
                if next_position in seen_positions:
                    # Cyclic ticket plans can never terminate; cut the branch.
                    continue
                walk(next_position, next_chain, seen_positions | {next_position})

        walk(self.checkpoint, (), frozenset({self.checkpoint}))

        completions: list[Completion] = []
        seen_documents: set[str] = set()
        for chain in chains:
            document = self._received + "".join(ticket.fragment for ticket in chain)
            if document in seen_documents:
                continue
            seen_documents.add(document)
            completions.append(self._make_completion(tuple(ticket.dispatch_id for ticket in chain), document))
        self._completion_cache = tuple(completions)
        return self._completion_cache

    def _make_completion(self, dispatch_chain: tuple[str, ...], document: str) -> Completion:
        try:
            json.loads(document)
            valid_json = True
        except (json.JSONDecodeError, TypeError, ValueError):
            valid_json = False
        return Completion(dispatch_chain=dispatch_chain, document=document, valid_json=valid_json)

    def _frozen_repair(self, document: str) -> JSONReturnType:
        # Frozen documents are shared across paths; repair each assembled
        # document once and reuse the parsed root for every witness.
        if document not in self._repair_cache:
            self._repair_cache[document] = repair_json(document, return_objects=True)
        return self._repair_cache[document]

    def _witness(self, completion: Completion, path: JsonPath) -> Witness:
        root = self._frozen_repair(completion.document)
        category, value = _resolve(root, path)
        return Witness(
            dispatch_chain=completion.dispatch_chain,
            position=len(completion.document),
            category=category,
            value=value,
            valid_json=completion.valid_json,
        )

    def _reachable_dispatch_ids(self, completions: Sequence[Completion]) -> frozenset[str]:
        reachable: set[str] = set()
        for completion in completions:
            reachable.update(completion.dispatch_chain)
        # Tickets offered at the current frontier but not yet part of a finished
        # chain are still reachable continuation choices.
        for ticket in self._tickets.values():
            if ticket.position == self.checkpoint:
                reachable.add(ticket.dispatch_id)
        return frozenset(reachable)

    def sign_off(self, paths: Iterable[Sequence[PathElement] | JsonPath]) -> SignOffReport:
        """Build the provisional field sheet for the named paths."""
        normalized_paths = [tuple(path) for path in paths]
        completions = self._enumerate_completions()
        preview = stream_preview(self._received)
        reachable = self._reachable_dispatch_ids(completions)
        unreachable = frozenset(self._tickets) - reachable

        field_sign_offs: list[FieldSignOff] = []
        for path in normalized_paths:
            preview_category, preview_value = _resolve(preview, path)
            if not completions:
                field_sign_offs.append(
                    FieldSignOff(
                        path=path,
                        preview_category=preview_category,
                        preview_value=preview_value,
                        status=STATUS_INDETERMINATE,
                        note="No terminal completion is reachable from the current plan.",
                    )
                )
                continue
            witnesses = tuple(self._witness(completion, path) for completion in completions)
            field_sign_offs.append(self._classify(path, preview_category, preview_value, witnesses))

        return SignOffReport(
            checkpoint=self.checkpoint,
            preview=preview,
            completions=completions,
            fields=tuple(field_sign_offs),
            available_dispatch_ids=reachable,
            unreachable_dispatch_ids=unreachable,
        )

    def _classify(
        self,
        path: JsonPath,
        preview_category: PathCategory,
        preview_value: Any,
        witnesses: Sequence[Witness],
    ) -> FieldSignOff:
        first = witnesses[0]
        reopen_ids = frozenset(dispatch_id for witness in witnesses for dispatch_id in witness.dispatch_chain)
        base = FieldSignOff(
            path=path,
            preview_category=preview_category,
            preview_value=preview_value,
            status=STATUS_CONFLICT,
            witnesses=tuple(witnesses),
            reopen_dispatch_ids=reopen_ids,
            note="Distinct real completions prove different responses at this path.",
        )

        if not all(witness.category == first.category for witness in witnesses):
            return replace(base, conflict_witness=self._first_conflict(first, witnesses))
        if first.category == PATH_MISSING:
            # A uniformly absent field is a signable absence, kept distinct from
            # an explicit null and from the empty string.
            return replace(
                base,
                status=STATUS_SIGNED,
                signed_value=MISSING_VALUE,
                note="Every completion leaves this path absent.",
            )
        if first.category == PATH_TYPE_ERROR:
            return replace(
                base,
                status=STATUS_ERROR,
                note="Every completion responds 'type_error' at this path.",
            )
        if all(_same_json_value(witness.value, first.value) for witness in witnesses):
            return replace(
                base,
                status=STATUS_SIGNED,
                signed_value=first.value,
                note="Every completion repairs to the same complete value.",
            )
        if all(isinstance(witness.value, str) for witness in witnesses):
            prefix = _common_codepoint_prefix([witness.value for witness in witnesses])
            if prefix:
                return replace(
                    base,
                    status=STATUS_STRING_PREFIX,
                    signed_value=prefix,
                    unconfirmed_suffix=True,
                    note="Only the shared codepoint prefix is confirmed; the suffix is not.",
                )
        return replace(base, conflict_witness=self._first_conflict(first, witnesses))

    @staticmethod
    def _first_conflict(reference: Witness, witnesses: Sequence[Witness]) -> Witness | None:
        return next((witness for witness in witnesses[1:] if not StreamSignOff._agrees(reference, witness)), None)

    @staticmethod
    def _agrees(reference: Witness, other: Witness) -> bool:
        if reference.category != other.category:
            return False
        if reference.category != PATH_PRESENT:
            return True
        return _same_json_value(reference.value, other.value)

    def advance(self, fragment: str | bytes, dispatch_id: str) -> StreamSignOff:
        """Narrow the plan after an authentic fragment actually arrives.

        The fragment must match the bound ticket exactly and be appendable at the
        current checkpoint. Tickets that the new prefix overtakes or that become
        unreachable are dropped; the old checkpoint object stays available, so a
        previously proven sign-off can be reopened and compared.
        """
        ticket = self._tickets.get(dispatch_id)
        if ticket is None:
            msg = f"Unknown dispatch {dispatch_id!r}."
            raise ValueError(msg)
        text = _decode(fragment)
        if text != ticket.fragment:
            msg = f"Received fragment does not match dispatch {dispatch_id!r}."
            raise ValueError(msg)
        if ticket.position != self.checkpoint:
            msg = (
                f"Dispatch {dispatch_id!r} appends at position {ticket.position} "
                f"but the checkpoint is {self.checkpoint}."
            )
            raise ValueError(msg)
        new_received = self._received + text
        new_checkpoint = len(new_received)
        remaining = [
            candidate
            for candidate in self._tickets.values()
            if candidate.dispatch_id != dispatch_id and candidate.position >= new_checkpoint
        ]
        return StreamSignOff(new_received, remaining, sealed=ticket.terminal)


def sign_off(
    received: str | bytes,
    paths: Iterable[Sequence[PathElement] | JsonPath],
    tickets: Iterable[ContinuationTicket] = (),
) -> SignOffReport:
    """Convenience wrapper building a :class:`StreamSignOff` and signing paths."""
    return StreamSignOff(received, tickets).sign_off(paths)
