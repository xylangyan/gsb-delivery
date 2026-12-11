"""Segmented inspection list service.

The service publishes the inspection list as numbered revisions. Items on the list
are ordered by their pending state first, then by descending priority, and finally
by the order in which they were added. Each revision records its own order, its
pending items, its notes, its items, and the segments that were actually
published, so that every published revision can be inspected again later.

Notes and item-added receipts may be redelivered after a disconnect. They are
resolved against the revision and position they belong to, never against the
current order, and are deduplicated by their stable event identifier. A correction
may only replace a note of the same item, and replacing a note never moves the
item. Stale notes for an older revision are ignored once a newer note has been
adopted.

Only the changes of a revision are published, not a full copy of the list. A
revision that only corrects a single note therefore sends a response of a few
dozen bytes, even when the list itself has ten thousand items.

For internal use only.

>>> service = InspectionListService()
>>> _ = service.add_item("X")
>>> _ = service.add_item("Y")
>>> revision = service.publish()
>>> revision.formatted["order"]
['X', 'Y']
>>> revision.formatted["pending"]
['X', 'Y']
>>> revision.segments[0].formatted["version"]
1
"""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any

from .models import (
    AppliedNote,
    AuditEntry,
    CheckItem,
    ItemAddedReceipt,
    ListEntry,
    ListView,
    NoteEvent,
    ReceiptResult,
    ReplayResult,
    Revision,
    Segment,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterable

__all__ = ["MAX_SEGMENT_BYTES", "InspectionListService"]

MAX_SEGMENT_BYTES = 4096
"""The maximum total number of bytes a client receives for one revision's segments."""

_PAGE_SIZE = 64


class InspectionListService:
    """Publish and maintain the segmented inspection list.

    The service is self-contained and dependency free. It can be used directly by
    a server that has to refresh a long inspection list, replay a reconnect
    response, or audit how the current list was reached.

    >>> service = InspectionListService()
    >>> _ = service.add_item("A")
    >>> service.publish().version
    1
    """

    __slots__ = (
        "_items",
        "_notes",
        "_revisions",
        "_seen_events",
        "_seen_receipts",
        "_sequence",
        "_subscribers",
    )

    _items: dict[str, tuple[CheckItem, int]]
    _notes: dict[str, tuple[str, int, int, bool]]
    _revisions: list[Revision]
    _seen_events: set[str]
    _seen_receipts: set[str]
    _sequence: int
    _subscribers: list[asyncio.Queue[dict[str, Any]]]

    def __init__(self) -> None:
        """Initialize an empty inspection list.

        >>> InspectionListService().current.version
        0
        """
        self._items = {}
        self._notes = {}
        self._revisions = []
        self._seen_events = set()
        self._seen_receipts = set()
        self._sequence = 0
        self._subscribers = []

    @property
    def revisions(self) -> tuple[Revision, ...]:
        """Get all published revisions in publication order.

        :returns: The published revisions.

        >>> service = InspectionListService()
        >>> _ = service.add_item("X")
        >>> _ = service.publish()
        >>> [revision.version for revision in service.revisions]
        [1]
        """
        return tuple(self._revisions)

    @property
    def current(self) -> Revision:
        """Get the current revision.

        Before the first publication this is an empty revision with version zero,
        so that a client can always open the list.

        :returns: The latest published revision, or an empty one.

        >>> InspectionListService().current.order
        ()
        """
        if self._revisions:
            return self._revisions[-1]
        return Revision(0, (), (), {}, {}, ())

    def add_item(
        self,
        item_id: str,
        priority: int = 0,
        pending: bool = True,
        note: str | None = None,
    ) -> CheckItem:
        """Add an item to the working list.

        Adding an item does not publish a revision by itself. Items added later are
        sorted after older items of the same pending state and priority.

        :param item_id: Stable identifier of the item.
        :param priority: Priority of the item, higher values are shown first.
        :param pending: Whether the item is a pending todo.
        :param note: The initial note of the item.
        :returns: The added item.

        >>> service = InspectionListService()
        >>> service.add_item("X", priority=2).item_id
        'X'
        """
        item = CheckItem(item_id, priority, pending, note)
        self._items[item_id] = (item, self._sequence)
        self._sequence += 1
        if note is not None:
            self._notes[item_id] = (note, 0, 0, False)
        return item

    def set_pending(self, item_id: str, pending: bool) -> CheckItem:
        """Change the pending state of an item.

        :param item_id: Stable identifier of the item.
        :param pending: Whether the item is still a pending todo.
        :returns: The updated item.
        :raises KeyError: If the item does not exist.

        >>> service = InspectionListService()
        >>> _ = service.add_item("X")
        >>> service.set_pending("X", False).pending
        False
        """
        item, sequence = self._items[item_id]
        updated = CheckItem(item.item_id, item.priority, pending, item.note)
        self._items[item_id] = (updated, sequence)
        return updated

    def remove_item(self, item_id: str) -> None:
        """Remove an item from the working list.

        :param item_id: Stable identifier of the item.

        >>> service = InspectionListService()
        >>> _ = service.add_item("X")
        >>> service.remove_item("X")
        >>> service.order
        ()
        """
        self._items.pop(item_id, None)
        self._notes.pop(item_id, None)

    @property
    def order(self) -> tuple[str, ...]:
        """Get the current display order of all items.

        :returns: The identifiers of the items in display order.

        >>> service = InspectionListService()
        >>> _ = service.add_item("Y")
        >>> _ = service.add_item("X")
        >>> service.order
        ('Y', 'X')
        """
        return tuple(item.item_id for item in self._sorted_items())

    @property
    def pending(self) -> tuple[str, ...]:
        """Get the current pending items in display order.

        :returns: The identifiers of the pending items.

        >>> service = InspectionListService()
        >>> _ = service.add_item("X", pending=False)
        >>> _ = service.add_item("Y")
        >>> service.pending
        ('Y',)
        """
        return tuple(item.item_id for item in self._sorted_items() if item.pending)

    def _sorted_items(self) -> list[CheckItem]:
        """Get the working items in display order.

        Pending items come first, then items are ordered by descending priority,
        and items with the same state and priority keep their insertion order.

        :returns: The sorted working items.
        """
        indexed = sorted(
            self._items.values(),
            key=lambda entry: (not entry[0].pending, -entry[0].priority, entry[1]),
        )
        return [item for item, _sequence in indexed]

    def _note_of(self, item_id: str) -> str | None:
        """Get the current note of an item.

        :param item_id: The identifier of the item.
        :returns: The note text, or ``None`` if there is none.
        """
        state = self._notes.get(item_id)
        return state[0] if state is not None else None

    def _notes_snapshot(self) -> dict[str, str]:
        """Get the current notes of all items.

        :returns: The current notes by item identifier.
        """
        return {item_id: state[0] for item_id, state in self._notes.items() if state[0]}

    def _entry(self, item: CheckItem, position: int) -> ListEntry:
        """Build the view entry for an item.

        :param item: The item to convert.
        :param position: The zero-based position of the item.
        :returns: The view entry of the item.
        """
        return ListEntry(
            item.item_id,
            position,
            item.priority,
            item.pending,
            self._note_of(item.item_id),
        )

    def publish(self) -> Revision:
        """Publish the working list as a new revision.

        The first revision publishes the whole list in pages. Later revisions
        publish only the changes: items that were added, removed, or changed their
        pending state and priority, plus the notes that changed and the order or
        pending items when they actually changed. Each revision records the
        segments that were actually published.

        :returns: The published revision.

        >>> service = InspectionListService()
        >>> _ = service.add_item("X")
        >>> service.publish().version
        1
        """
        version = len(self._revisions) + 1
        previous = self.current
        order = self.order
        pending = self.pending
        notes = self._notes_snapshot()
        items = {item.item_id: item for item, _sequence in self._items.values()}
        if version == 1:
            segments = self._publish_initial(version)
        else:
            segments = self._publish_changes(
                version, previous, order, pending, notes, items
            )
        revision = Revision(version, order, pending, notes, items, tuple(segments))
        self._revisions.append(revision)
        self._notify(revision)
        return revision

    def _publish_initial(self, version: int) -> list[Segment]:
        """Publish the initial revision with the full list in pages.

        The items are published in display order with their absolute positions, so
        the client can reconstruct the whole list by concatenating the pages.

        :param version: The revision number.
        :returns: The published segments.
        """
        entries = [
            self._entry(item, position)
            for position, item in enumerate(self._sorted_items())
        ]
        segments: list[Segment] = []
        offset = 0
        number = 0
        while offset < len(entries) or number == 0:
            chunk = self._fit_page(entries, offset)
            body: dict[str, Any] = {
                "version": version,
                "segment": number,
                "items": [entry.formatted for entry in chunk],
                "done": offset + len(chunk) >= len(entries),
            }
            segments.append(Segment(version, number, body))
            offset += len(chunk)
            number += 1
            if not chunk:
                break
        return segments

    def _fit_page(self, entries: list[ListEntry], offset: int) -> list[ListEntry]:
        """Get the largest page starting at the given offset that fits a segment.

        :param entries: All entries in display order.
        :param offset: The offset of the first entry of the page.
        :returns: The entries that fit into one segment.
        """
        remaining = entries[offset:]
        size = min(len(remaining), _PAGE_SIZE)
        while size > 1:
            body = {"items": [entry.formatted for entry in remaining[:size]]}
            if _encoded_size(body) <= MAX_SEGMENT_BYTES:
                break
            size //= 2
        return remaining[:size]

    def _publish_changes(
        self,
        version: int,
        previous: Revision,
        order: tuple[str, ...],
        pending: tuple[str, ...],
        notes: dict[str, str],
        items: dict[str, CheckItem],
    ) -> list[Segment]:
        """Publish only the changes of a revision.

        :param version: The revision number.
        :param previous: The previously published revision.
        :param order: The display order of all items.
        :param pending: The pending items in display order.
        :param notes: The current notes.
        :param items: The current items.
        :returns: The published segments.
        """
        previous_items = previous.items
        previous_positions = {
            item_id: index for index, item_id in enumerate(previous.order)
        }
        added = [item_id for item_id in items if item_id not in previous_items]
        removed = [item_id for item_id in previous_items if item_id not in items]
        changed = [
            item_id
            for item_id, item in items.items()
            if item_id in previous_items
            and (
                item.pending != previous_items[item_id].pending
                or item.priority != previous_items[item_id].priority
            )
        ]
        positions = {item_id: index for index, item_id in enumerate(order)}
        moved = [
            item_id
            for item_id in items
            if item_id in previous_items
            and positions[item_id] != previous_positions.get(item_id)
        ]
        changed_entries = [
            self._entry(items[item_id], positions[item_id]).formatted
            for item_id in dict.fromkeys([*added, *changed, *moved])
        ]
        changed_notes = {
            item_id: note
            for item_id, note in notes.items()
            if previous.notes.get(item_id) != note
        }
        delta: dict[str, Any] = {"version": version}
        if added:
            delta["added"] = added
        if removed:
            delta["removed"] = removed
        if changed:
            delta["changed"] = changed
        if changed_entries:
            delta["items"] = changed_entries
        if changed_notes:
            delta["notes"] = changed_notes
        if order != previous.order or removed:
            delta["order"] = list(order)
        if pending != previous.pending:
            delta["pending"] = list(pending)
        delta["done"] = True
        return self._segment_delta(version, delta)

    def _segment_delta(self, version: int, delta: dict[str, Any]) -> list[Segment]:
        """Split a delta into segments that each fit the response size limit.

        :param version: The revision number.
        :param delta: The delta of the revision.
        :returns: The published segments.
        """
        if _encoded_size(delta) <= MAX_SEGMENT_BYTES:
            return [Segment(version, 0, delta)]
        parts: list[Segment] = []
        items = delta.get("items", [])
        size = max(1, len(items) // 2) if items else 1
        offset = 0
        number = 0
        while offset < len(items) or number == 0:
            part = dict(delta)
            if items:
                part["items"] = items[offset : offset + size]
                part["done"] = offset + size >= len(items)
            part["segment"] = number
            parts.append(Segment(version, number, part))
            offset += size
            number += 1
            if not items:
                break
        return parts

    def _notify(self, revision: Revision) -> None:
        """Notify all independent subscribers about a published revision.

        :param revision: The published revision.
        """
        message = {
            "version": revision.version,
            "order": list(revision.order),
            "pending": list(revision.pending),
            "segments": [segment.formatted for segment in revision.segments],
        }
        for queue in self._subscribers:
            queue.put_nowait(message)

    def subscribe(self) -> AsyncIterator[dict[str, Any]]:
        """Subscribe to published revisions.

        Every subscription has its own queue, so one subscription keeps receiving
        its own results when other work, such as a note correction or a redelivery
        of an old segment, is happening at the same time. Revisions published before
        the subscription are not replayed.

        :returns: An asynchronous iterator of published revision messages.

        >>> import asyncio
        >>> service = InspectionListService()
        >>> async def listen():
        ...     subscription = service.subscribe()
        ...     _ = service.add_item("X")
        ...     _ = service.publish()
        ...     message = await subscription.__anext__()
        ...     await subscription.aclose()
        ...     return message["version"]
        >>> asyncio.run(listen())
        1
        """
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._subscribers.append(queue)

        async def messages() -> AsyncIterator[dict[str, Any]]:
            try:
                while True:
                    yield await queue.get()
            finally:
                if queue in self._subscribers:
                    self._subscribers.remove(queue)

        return messages()

    def view(self, version: int | None = None) -> ListView:
        """Get the list view of a revision.

        The view can be reopened at any time and still be traced back to the
        revision and the items it contains.

        :param version: An optional revision to build the view for. Defaults to the
            current revision.
        :returns: The list view for the requested revision.
        :raises ValueError: If the revision has not been published.

        >>> service = InspectionListService()
        >>> _ = service.add_item("X")
        >>> _ = service.publish()
        >>> service.view().formatted["order"]
        ['X']
        """
        revision = self.current if version is None else self._get_revision(version)
        entries = tuple(
            ListEntry(
                item_id,
                position,
                revision.items[item_id].priority if item_id in revision.items else 0,
                item_id in revision.pending,
                revision.notes.get(item_id),
            )
            for position, item_id in enumerate(revision.order)
        )
        return ListView(revision.version, revision.order, revision.pending, entries)

    def open_list(self) -> dict[str, Any]:
        """Open the current list.

        The returned response carries the current version and the items of the
        current revision, so that a client that reconnects can trace every item
        back to the revision it belongs to.

        :returns: The current list as a JSON-compatible dictionary.

        >>> service = InspectionListService()
        >>> _ = service.add_item("X")
        >>> _ = service.publish()
        >>> service.open_list()["version"]
        1
        """
        view = self.view()
        return {
            "version": view.version,
            "order": list(view.order),
            "pending": list(view.pending),
            "items": [entry.formatted for entry in view.entries],
        }

    def _get_revision(self, version: int) -> Revision:
        """Get a published revision by its version.

        :param version: The revision number.
        :returns: The published revision.
        :raises ValueError: If the revision has not been published.
        """
        if 1 <= version <= len(self._revisions):
            return self._revisions[version - 1]
        msg = f"Unknown revision: {version}."
        raise ValueError(msg)

    def resolve_position(self, version: int, position: int) -> str | None:
        """Resolve the item at a position of a published revision.

        Different revisions may use the same segment number, and the same position
        may refer to different items in different revisions. The resolution is
        always done against the addressed revision.

        :param version: The revision the position belongs to.
        :param position: The zero-based position within that revision.
        :returns: The identifier of the item, or ``None`` if there is none.

        >>> service = InspectionListService()
        >>> _ = service.add_item("X")
        >>> _ = service.publish()
        >>> _ = service.add_item("Z", priority=9)
        >>> _ = service.publish()
        >>> service.resolve_position(1, 0), service.resolve_position(2, 0)
        ('X', 'Z')
        """
        revision = self._get_revision(version)
        if 0 <= position < len(revision.order):
            return revision.order[position]
        return None

    def inspect_response(self, version: int) -> ListView:
        """Rebuild the list view by replaying the responses up to a revision.

        The view is reconstructed only from the segments that were actually
        published, applied in revision order like a client that reconnects and
        replays every segment it received. This proves that the current list, its
        version, and all of its items can be traced back from the real API
        responses.

        :param version: The last revision whose responses shall be replayed.
        :returns: The list view reconstructed from the responses.
        :raises ValueError: If the revision has not been published.

        >>> service = InspectionListService()
        >>> _ = service.add_item("X")
        >>> _ = service.publish()
        >>> service.inspect_response(1).formatted["version"]
        1
        """
        revision = self._get_revision(version)
        responses = [
            response
            for published in self._revisions[: revision.version]
            for response in published.responses
        ]
        return _view_from_responses(revision.version, responses)

    def apply_note(self, event: NoteEvent) -> AppliedNote | None:
        """Apply a single note event to the current list.

        Duplicate events are ignored. A note is resolved against the revision it
        belongs to. A regular note never replaces a newer correction, and a
        correction is only adopted once per item.

        :param event: The note event to apply.
        :returns: The adopted note, or ``None`` if the event was ignored.

        >>> service = InspectionListService()
        >>> _ = service.add_item("X")
        >>> _ = service.publish()
        >>> event = NoteEvent("n1", revision=1, position=0, note="late")
        >>> service.apply_note(event).note
        'late'
        """
        if event.event_id in self._seen_events:
            return None
        self._seen_events.add(event.event_id)
        return self._adopt_note(event)

    def _adopt_note(self, event: NoteEvent) -> AppliedNote | None:
        """Resolve and adopt a note event that has not been seen before.

        :param event: The note event to adopt.
        :returns: The adopted note, or ``None`` if the event was ignored.
        """
        item_id = event.item_id or self.resolve_position(event.revision, event.position)
        if item_id is None or item_id not in self._items:
            return None
        if not self._is_note_newer(event, item_id):
            return None
        self._notes[item_id] = (
            event.note,
            event.revision,
            event.position,
            event.correction,
        )
        return AppliedNote(
            item_id, event.note, event.revision, event.position, event.correction
        )

    def _is_note_newer(self, event: NoteEvent, item_id: str) -> bool:
        """Check whether a note event may replace the note of an item.

        A correction replaces a regular note and a correction of an older
        revision, but not a correction of the same revision that was adopted
        first. A regular note of a newer revision replaces a regular note of an
        older revision, but never replaces a correction.

        :param event: The note event to check.
        :param item_id: The item the event was resolved to.
        :returns: Whether the event may be adopted.
        """
        state = self._notes.get(item_id)
        if state is None:
            return True
        _note, revision, _position, correction = state
        if event.correction:
            return not correction or event.revision > revision
        return not correction and event.revision >= revision

    def replay(
        self,
        notes: Iterable[NoteEvent] = (),
        receipts: Iterable[ItemAddedReceipt] = (),
    ) -> ReplayResult:
        """Replay a reconnect response and return the current list.

        The note events may mix original notes, their duplicates, item-added
        receipts, and corrections of different revisions. Each event is resolved
        against its own revision, duplicates are ignored, and only one note per
        item is adopted. Replaying the same response again does not change the
        current list.

        :param notes: The note events of the reconnect response.
        :param receipts: The item-added receipts of the reconnect response.
        :returns: The current list and the audit trail of the replay.

        >>> service = InspectionListService()
        >>> _ = service.add_item("X")
        >>> _ = service.publish()
        >>> service.replay([NoteEvent("n1", 1, 0, "late")]).notes
        {'X': 'late'}
        """
        audit: list[AuditEntry] = []
        applied: list[AppliedNote] = []
        receipt_results: list[ReceiptResult] = []
        for receipt in receipts:
            added = False
            if receipt.receipt_id not in self._seen_receipts:
                self._seen_receipts.add(receipt.receipt_id)
                if receipt.item_id not in self._items:
                    self.add_item(receipt.item_id, priority=receipt.priority)
                    added = True
            receipt_results.append(
                ReceiptResult(
                    receipt.receipt_id, receipt.item_id, receipt.revision, added
                )
            )
        for event in notes:
            duplicate = event.event_id in self._seen_events
            item_id = event.item_id or self.resolve_position(
                event.revision, event.position
            )
            if item_id is not None and item_id not in self._items:
                item_id = None
            adopted_note = None if duplicate else self._adopt_note(event)
            if not duplicate:
                self._seen_events.add(event.event_id)
            audit.append(
                AuditEntry(
                    event.event_id,
                    event.revision,
                    event.position,
                    item_id,
                    event.note,
                    duplicate,
                    adopted_note is not None,
                )
            )
            if adopted_note is not None:
                applied.append(adopted_note)
        return ReplayResult(
            self.current.version,
            self.order,
            self.pending,
            self._notes_snapshot(),
            tuple(applied),
            tuple(receipt_results),
            tuple(audit),
        )

    def revision_bytes(self, revision: Revision | None = None) -> int:
        """Get the total UTF-8 size of the segments of a revision.

        :param revision: The revision to measure. Defaults to the current revision.
        :returns: The total number of bytes of the segment bodies.

        >>> service = InspectionListService()
        >>> _ = service.add_item("X")
        >>> service.revision_bytes(service.publish()) > 0
        True
        """
        target = self.current if revision is None else revision
        return sum(segment.size for segment in target.segments)


def _encoded_size(body: Any) -> int:
    """Get the compact encoded size of a JSON-compatible value.

    :param body: The value to measure.
    :returns: The size of the value in bytes.
    """
    return len(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode())


def _view_from_responses(version: int, responses: Iterable[dict[str, Any]]) -> ListView:
    """Rebuild a list view from the segment responses of a revision.

    Only the actually published segments are used. An initial revision carries
    its items in pages, while a change revision carries the changed entries with
    their absolute positions. Entries are merged by position, so the view keeps
    the display order of the revision even when a reconnect response mixed
    segments of different revisions.

    :param version: The revision the responses belong to.
    :param responses: The bodies of the segments of that revision.
    :returns: The list view reconstructed from the responses.
    """
    entries: dict[int, dict[str, Any]] = {}
    latest_order: list[str] = []
    has_order = False
    for response in responses:
        if "order" in response:
            has_order = True
            latest_order = list(response["order"])
        notes = response.get("notes", {})
        for item in response.get("items", ()):
            entry = dict(item)
            entries[entry["position"]] = entry
        for entry in entries.values():
            if entry["id"] in notes:
                entry["note"] = notes[entry["id"]]
    if has_order:
        positions = {item_id: position for position, item_id in enumerate(latest_order)}
        ordered = [
            entries[positions[item_id]]
            for item_id in latest_order
            if positions[item_id] in entries
            and entries[positions[item_id]]["id"] == item_id
        ]
        item_ids = [entry["id"] for entry in ordered]
    else:
        ordered = [entries[position] for position in sorted(entries)]
        item_ids = [entry["id"] for entry in ordered]
    pending = tuple(entry["id"] for entry in ordered if entry.get("pending", False))
    view_entries = tuple(
        ListEntry(
            entry["id"],
            entry["position"],
            entry["priority"],
            entry["pending"],
            entry.get("note"),
        )
        for entry in ordered
    )
    return ListView(version, tuple(item_ids), pending, view_entries)
