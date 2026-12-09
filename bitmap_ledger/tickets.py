"""
Approval tickets ("审批单").

A ticket is the only way an approved change enters the ledger.  It carries
the *original* value the approver saw for every position it touches.  A
ticket is accepted as a whole or not at all: if even one entry's original
value does not match the current bitmap, the entire ticket is rejected and
no other entry may be treated as approved.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

CORRECTION = "correction"
APPEND = "append"
VALID_KINDS = (CORRECTION, APPEND)


class TicketError(ValueError):
    pass


class TicketRejected(TicketError):
    """Raised when at least one entry fails to match the current bitmap."""

    def __init__(self, ticket_id: str, mismatches: list[dict[str, Any]]):
        self.ticket_id = ticket_id
        self.mismatches = mismatches
        detail = "; ".join(
            "entry %s position %d: original %r != current %r"
            % (m["entry"], m["position"], m["original"], m["current"])
            for m in mismatches
        )
        super().__init__("ticket %s rejected (%d mismatch(es)): %s"
                         % (ticket_id, len(mismatches), detail))


def canonical_bytes(ticket: dict[str, Any]) -> bytes:
    return json.dumps(ticket, sort_keys=True, separators=(",", ":")).encode()


def ticket_hash(ticket: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_bytes(ticket)).hexdigest()


@dataclass
class Ticket:
    ticket_id: str
    kind: str
    entries: list[dict[str, Any]] = field(default_factory=list)
    segment: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Ticket":
        if not isinstance(data, dict):
            raise TicketError("ticket must be a JSON object")
        ticket_id = data.get("ticket_id")
        if not isinstance(ticket_id, str) or not ticket_id:
            raise TicketError("ticket requires a non-empty 'ticket_id'")
        kind = data.get("kind")
        if kind not in VALID_KINDS:
            raise TicketError("ticket kind must be one of %r" % (VALID_KINDS,))

        if kind == CORRECTION:
            entries = _parse_correction_entries(data)
            segment = None
        else:
            entries = []
            segment = _parse_append_segment(data)

        return cls(ticket_id, kind, entries, segment, data)

    @classmethod
    def from_file(cls, path: str) -> "Ticket":
        with open(path, "rb") as fh:
            data = json.loads(fh.read())
        return cls.from_dict(data)

    @property
    def digest(self) -> str:
        return ticket_hash(self.raw)


def _bit(value: Any, what: str) -> int:
    if value not in (0, 1):
        raise TicketError("%s must be 0 or 1, got %r" % (what, value))
    return int(value)


def _parse_correction_entries(data: dict[str, Any]) -> list[dict[str, Any]]:
    raw_entries = data.get("entries")
    if not isinstance(raw_entries, list) or not raw_entries:
        raise TicketError("correction ticket requires a non-empty 'entries'")
    entries = []
    seen_positions: set[int] = set()
    for index, item in enumerate(raw_entries):
        if not isinstance(item, dict):
            raise TicketError("entry #%d must be an object" % index)
        entry_id = str(item.get("id", "e%d" % index))
        position = item.get("position")
        if not isinstance(position, int) or isinstance(position, bool) \
                or position < 0:
            raise TicketError("entry %s needs a non-negative integer position"
                              % entry_id)
        if position in seen_positions:
            raise TicketError("entry %s repeats position %d"
                              % (entry_id, position))
        seen_positions.add(position)
        original = _bit(item.get("original"), "entry %s original" % entry_id)
        new = _bit(item.get("new"), "entry %s new" % entry_id)
        entries.append({"id": entry_id, "position": position,
                        "original": original, "new": new})
    return entries


def _parse_append_segment(data: dict[str, Any]) -> str:
    segment = data.get("segment")
    if not isinstance(segment, str) or not segment \
            or any(ch not in "01" for ch in segment):
        raise TicketError("append ticket requires a non-empty 'segment' "
                          "string of 0/1")
    return segment
