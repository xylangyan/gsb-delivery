"""Data models for the segmented inspection list API.

For internal use only.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    "AppliedNote",
    "AuditEntry",
    "CheckItem",
    "ItemAddedReceipt",
    "ListEntry",
    "ListView",
    "NoteEvent",
    "ReceiptResult",
    "ReplayResult",
    "Revision",
    "Segment",
]


@dataclass(frozen=True)
class CheckItem:
    """A single item on the inspection list.

    :param item_id: Stable identifier of the item.
    :param priority: Priority of the item, higher values are shown first.
    :param pending: Whether the item is still a pending todo.
    :param note: The current note of the item, if there is one.

    >>> item = CheckItem("X", 3, True, "check valve")
    >>> item.item_id, item.priority, item.pending, item.note
    ('X', 3, True, 'check valve')
    """

    item_id: str
    """Stable identifier of the item."""

    priority: int = 0
    """Priority of the item, higher values are shown first."""

    pending: bool = True
    """Whether the item is still a pending todo."""

    note: str | None = None
    """The current note of the item, if there is one."""


@dataclass(frozen=True)
class Segment:
    """One segment of the response published for a revision.

    Segment numbers are local to a revision, so different revisions may use the
    same segment number. The body contains only the changes of that revision, not
    a full copy of the list.

    :param version: The revision that published this segment.
    :param number: The segment number within that revision, starting at zero.
    :param body: The JSON-compatible body of the segment.

    >>> segment = Segment(2, 0, {"version": 2, "added": ["Z"]})
    >>> segment.formatted
    {'version': 2, 'added': ['Z']}
    >>> segment.size
    27
    """

    version: int
    """The revision that published this segment."""

    number: int
    """The segment number within that revision, starting at zero."""

    body: Mapping[str, Any]
    """The JSON-compatible body of the segment."""

    @property
    def formatted(self) -> dict[str, Any]:
        """Get the body of the segment as a plain dictionary.

        :returns: A copy of the segment body.

        >>> Segment(1, 0, {"version": 1}).formatted
        {'version': 1}
        """
        return dict(self.body)

    @property
    def size(self) -> int:
        """Get the compact UTF-8 size of the segment body in bytes.

        :returns: The number of bytes sent for this segment.

        >>> Segment(1, 0, {"version": 1}).size
        13
        """
        return len(_dumps(self.body).encode())


def _dumps(value: Any) -> str:
    """Serialize a JSON-compatible value without extra whitespace.

    :param value: The value to serialize.
    :returns: The compact JSON text of the value.
    """
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


@dataclass(frozen=True)
class Revision:
    """A published revision of the inspection list.

    A revision keeps the full order, the pending items, the notes, and the actual
    segments that were published, so that all of them can be inspected later. The
    same revision does not depend on a newer one, and segment numbers are local to
    the revision.

    :param version: The revision number, starting at one.
    :param order: The identifiers of all items in display order.
    :param pending: The identifiers of the pending items in display order.
    :param notes: The notes of the items at the time of publication.
    :param items: The items at the time of publication.
    :param segments: The segments that were actually published.

    >>> revision = Revision(1, ("X", "Y"), ("X", "Y"), {}, {}, ())
    >>> revision.order, revision.pending
    (('X', 'Y'), ('X', 'Y'))
    """

    version: int
    """The revision number, starting at one."""

    order: tuple[str, ...]
    """The identifiers of all items in display order."""

    pending: tuple[str, ...]
    """The identifiers of the pending items in display order."""

    notes: Mapping[str, str]
    """The notes of the items at the time of publication."""

    items: Mapping[str, CheckItem]
    """The items at the time of publication."""

    segments: tuple[Segment, ...]
    """The segments that were actually published."""

    @property
    def responses(self) -> tuple[dict[str, Any], ...]:
        """Get the bodies of the segments that were actually published.

        :returns: The response bodies of this revision.

        >>> Revision(1, (), (), {}, {}, (Segment(1, 0, {"version": 1}),)).responses
        ({'version': 1},)
        """
        return tuple(dict(segment.body) for segment in self.segments)

    @property
    def formatted(self) -> dict[str, Any]:
        """Get the revision as a JSON-compatible dictionary.

        :returns: The revision with its order, pending items, notes and responses.

        >>> Revision(1, ("X",), ("X",), {}, {}, ()).formatted["order"]
        ['X']
        """
        return {
            "version": self.version,
            "order": list(self.order),
            "pending": list(self.pending),
            "notes": dict(self.notes),
            "responses": [dict(segment.body) for segment in self.segments],
        }


@dataclass(frozen=True)
class ListEntry:
    """A single item in a list view.

    :param item_id: Stable identifier of the item.
    :param position: Zero-based position of the item in the list view.
    :param priority: Priority of the item.
    :param pending: Whether the item is still a pending todo.
    :param note: The current note of the item, if there is one.

    >>> ListEntry("X", 0, 0, True, "check").formatted["id"]
    'X'
    """

    item_id: str
    """Stable identifier of the item."""

    position: int
    """Zero-based position of the item in the list view."""

    priority: int
    """Priority of the item."""

    pending: bool
    """Whether the item is still a pending todo."""

    note: str | None
    """The current note of the item, if there is one."""

    @property
    def formatted(self) -> dict[str, Any]:
        """Get the entry as a JSON-compatible dictionary.

        :returns: The entry with its stable id and position.

        >>> ListEntry("X", 2, 5, False, None).formatted["position"]
        2
        """
        return {
            "id": self.item_id,
            "position": self.position,
            "priority": self.priority,
            "pending": self.pending,
            "note": self.note,
        }


@dataclass(frozen=True)
class ListView:
    """The current view of the inspection list.

    :param version: The revision the view was built from.
    :param order: The identifiers of all items in display order.
    :param pending: The identifiers of the pending items in display order.
    :param entries: The items of the view in display order.

    >>> view = ListView(1, ("X",), ("X",), (ListEntry("X", 0, 0, True, None),))
    >>> view.formatted["version"]
    1
    """

    version: int
    """The revision the view was built from."""

    order: tuple[str, ...]
    """The identifiers of all items in display order."""

    pending: tuple[str, ...]
    """The identifiers of the pending items in display order."""

    entries: tuple[ListEntry, ...]
    """The items of the view in display order."""

    @property
    def formatted(self) -> dict[str, Any]:
        """Get the view as a JSON-compatible dictionary.

        :returns: The version, order, pending items and entries of the view.

        >>> ListView(1, ("X",), ("X",), (ListEntry("X", 0, 0, True, None),)).formatted[
        ...     "items"
        ... ][0]["id"]
        'X'
        """
        return {
            "version": self.version,
            "order": list(self.order),
            "pending": list(self.pending),
            "items": [entry.formatted for entry in self.entries],
        }


@dataclass(frozen=True)
class NoteEvent:
    """An incoming note for an item of a published revision.

    A note is addressed by the revision and position it belongs to, so it is
    resolved against that revision, not against the current order. An explicit
    ``item_id`` may be supplied when the sender names the item directly.

    :param event_id: Stable identifier used to deduplicate redelivered events.
    :param revision: The revision the note belongs to.
    :param position: The zero-based position within that revision.
    :param note: The note text.
    :param correction: Whether this event corrects an earlier note.
    :param item_id: An explicit item identifier, instead of resolving the position.

    >>> event = NoteEvent("note-1", revision=1, position=0, note="late note")
    >>> event.revision, event.position, event.correction
    (1, 0, False)
    """

    event_id: str
    """Stable identifier used to deduplicate redelivered events."""

    revision: int
    """The revision the note belongs to."""

    position: int
    """The zero-based position within that revision."""

    note: str
    """The note text."""

    correction: bool = False
    """Whether this event corrects an earlier note."""

    item_id: str | None = None
    """An explicit item identifier, instead of resolving the position."""


@dataclass(frozen=True)
class ItemAddedReceipt:
    """A receipt acknowledging that an item was added in a revision.

    :param receipt_id: Stable identifier used to deduplicate redelivered receipts.
    :param revision: The revision that added the item.
    :param item_id: The identifier of the added item.
    :param priority: The priority of the item, used only when it is still missing.

    >>> receipt = ItemAddedReceipt("receipt-1", revision=3, item_id="Z")
    >>> receipt.item_id
    'Z'
    """

    receipt_id: str
    """Stable identifier used to deduplicate redelivered receipts."""

    revision: int
    """The revision that added the item."""

    item_id: str
    """The identifier of the added item."""

    priority: int = 0
    """The priority of the item, used only when it is still missing."""


@dataclass(frozen=True)
class AppliedNote:
    """A note that was adopted while replaying a reconnect response.

    :param item_id: The item the note was applied to.
    :param note: The adopted note text.
    :param revision: The revision the adopted note belongs to.
    :param position: The position within that revision.
    :param correction: Whether the adopted note is a correction.

    >>> AppliedNote("X", "fixed", 3, 2, True).correction
    True
    """

    item_id: str
    """The item the note was applied to."""

    note: str
    """The adopted note text."""

    revision: int
    """The revision the adopted note belongs to."""

    position: int
    """The position within that revision."""

    correction: bool
    """Whether the adopted note is a correction."""


@dataclass(frozen=True)
class AuditEntry:
    """The audit trail of a single incoming note event.

    :param event_id: The event identifier.
    :param revision: The revision addressed by the event.
    :param position: The position addressed by the event.
    :param item_id: The resolved item, or ``None`` when it could not be resolved.
    :param note: The note text of the event.
    :param duplicate: Whether the event was a duplicate and therefore ignored.
    :param adopted: Whether the event supplied the adopted note.

    >>> AuditEntry("n1", 1, 0, "X", "late", False, False).item_id
    'X'
    """

    event_id: str
    """The event identifier."""

    revision: int
    """The revision addressed by the event."""

    position: int
    """The position addressed by the event."""

    item_id: str | None
    """The resolved item, or ``None`` when it could not be resolved."""

    note: str | None
    """The note text of the event."""

    duplicate: bool
    """Whether the event was a duplicate and therefore ignored."""

    adopted: bool
    """Whether the event supplied the adopted note."""


@dataclass(frozen=True)
class ReceiptResult:
    """The outcome of replaying an item-added receipt.

    :param receipt_id: The receipt identifier.
    :param item_id: The identifier of the received item.
    :param revision: The revision that added the item.
    :param added: Whether the item was still missing and has been added.

    >>> ReceiptResult("r1", "Z", 3, False).added
    False
    """

    receipt_id: str
    """The receipt identifier."""

    item_id: str
    """The identifier of the received item."""

    revision: int
    """The revision that added the item."""

    added: bool
    """Whether the item was still missing and has been added."""


@dataclass(frozen=True)
class ReplayResult:
    """The result of replaying a reconnect response.

    :param version: The current revision after replaying the events.
    :param order: The current display order after replaying the events.
    :param pending: The current pending items after replaying the events.
    :param notes: The current notes after replaying the events.
    :param applied: The notes that were actually adopted.
    :param receipts: The results of the replayed item-added receipts.
    :param audit: The audit trail of all note events.

    >>> result = ReplayResult(1, ("X",), ("X",), {}, (), (), ())
    >>> result.order
    ('X',)
    """

    version: int
    """The current revision after replaying the events."""

    order: tuple[str, ...]
    """The current display order after replaying the events."""

    pending: tuple[str, ...]
    """The current pending items after replaying the events."""

    notes: Mapping[str, str]
    """The current notes after replaying the events."""

    applied: tuple[AppliedNote, ...]
    """The notes that were actually adopted."""

    receipts: tuple[ReceiptResult, ...]
    """The results of the replayed item-added receipts."""

    audit: tuple[AuditEntry, ...]
    """The audit trail of all note events."""

    @property
    def corrections(self) -> tuple[AppliedNote, ...]:
        """Get the correction results of the replay.

        :returns: The adopted notes that are corrections.

        >>> ReplayResult(1, (), (), {}, (), (), ()).corrections
        ()
        """
        return tuple(note for note in self.applied if note.correction)

    @property
    def formatted(self) -> dict[str, Any]:
        """Get the result as a JSON-compatible dictionary.

        :returns: The current version, order, pending items and adopted notes.

        >>> ReplayResult(1, ("X",), ("X",), {}, (), (), ()).formatted["version"]
        1
        """
        return {
            "version": self.version,
            "order": list(self.order),
            "pending": list(self.pending),
            "notes": dict(self.notes),
            "applied": [
                {
                    "id": note.item_id,
                    "note": note.note,
                    "revision": note.revision,
                    "position": note.position,
                    "correction": note.correction,
                }
                for note in self.applied
            ],
        }
