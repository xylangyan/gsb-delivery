"""The two real receiving endpoints, both built on :class:`FormParser`.

Both receivers consume a rebuilt sub-table through the library's real streaming
engine, so callback kinds and ordering are the parser's genuine behaviour rather
than a re-implementation.

* :class:`LegacyReceiver` keeps every ``on_field`` / ``on_file`` callback per name
  and hands out the first or last same-kind callback, like the legacy machine.
* :class:`IndexedReceiver` numbers every actual callback occurrence for a name
  (fields and files alike) and hands out the nth one, like the newer machine.

A part with ``filename=""`` produces a real ``on_file`` callback with an empty
body; it is recorded as a file event (never collapsed into a field) but it is not
an actual-file candidate for legacy first/last file selection.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from .archive_parts import RECEIVER_INDEXED, RECEIVER_LEGACY, Part, build_message
from .multipart import Field, File, FormParser

if TYPE_CHECKING:
    from collections.abc import Sequence

    from .archive_parts import PartKind, ReceiverId


@dataclass(frozen=True)
class CallbackEvent:
    """One genuine parser callback, tied back to its original part.

    Attributes:
        kind: ``"field"`` for an ``on_field`` callback, ``"file"`` for ``on_file``.
        name: form field name from Content-Disposition.
        filename: filename parameter for file callbacks (``b""`` is possible),
            otherwise ``None``.
        body: bytes the parser delivered as the part body.
        source: the original :class:`Part` this event came from, preserving its
            original occurrence number and byte location.
    """

    kind: PartKind
    name: bytes
    filename: bytes | None
    body: bytes
    source: Part


def _parse(table: Sequence[Part], boundary: bytes) -> list[CallbackEvent]:
    """Run a real FormParser over the table and log its callbacks in firing order."""
    message = build_message(table, boundary)
    events: list[CallbackEvent] = []
    table_parts = list(table)
    cursor = {"index": 0}

    def take(kind: PartKind, name: bytes, filename: bytes | None, body: bytes) -> None:
        source = table_parts[cursor["index"]]
        cursor["index"] += 1
        events.append(CallbackEvent(kind=kind, name=name, filename=filename, body=body, source=source))

    def on_field(field: Field) -> None:
        take("field", field.field_name or b"", None, field.value or b"")

    def on_file(file: File) -> None:
        stream = file.file_object
        stream.seek(0)
        body = stream.read()
        file.close()
        take("file", file.field_name or b"", file.file_name, body)

    parser = FormParser("multipart/form-data", on_field, on_file, boundary=boundary)
    parser.write(message)
    parser.finalize()
    if cursor["index"] != len(table_parts):
        raise RuntimeError("Parser produced %d callbacks for %d table parts" % (cursor["index"], len(table_parts)))
    return events


class _BaseReceiver:
    receiver_id: ReceiverId

    def __init__(self, table: Sequence[Part], boundary: bytes) -> None:
        self.boundary = boundary
        self.events = _parse(table, boundary)

    def events_for(self, name: bytes) -> list[CallbackEvent]:
        return [event for event in self.events if event.name == name]

    @property
    def callback_kinds(self) -> list[tuple[PartKind, bytes]]:
        return [(event.kind, event.name) for event in self.events]


class LegacyReceiver(_BaseReceiver):
    """First/last same-kind callback selection, driven by real on_field/on_file."""

    receiver_id = RECEIVER_LEGACY

    def pick(self, name: bytes, kind: PartKind, position: str) -> CallbackEvent | None:
        if position not in ("first", "last"):
            raise ValueError("position must be 'first' or 'last', not %r" % position)
        if kind == "file":
            # filename="" still fired on_file, but is not an actual file candidate.
            candidates = [event for event in self.events_for(name) if event.kind == "file" and event.filename]
        else:
            candidates = [event for event in self.events_for(name) if event.kind == "field"]
        if not candidates:
            return None
        return candidates[0] if position == "first" else candidates[-1]


class IndexedReceiver(_BaseReceiver):
    """Same-name ordinal selection over every genuine callback occurrence."""

    receiver_id = RECEIVER_INDEXED

    def pick(self, name: bytes, ordinal: int) -> CallbackEvent | None:
        candidates = self.events_for(name)
        if ordinal < 1 or ordinal > len(candidates):
            return None
        return candidates[ordinal - 1]
