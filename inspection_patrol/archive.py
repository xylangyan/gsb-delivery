"""Durable-ish idempotent archive for inspection headers and records.

The archive is the authority that makes recovery safe:

* a persisted header (N1) is never requested from the upstream again;
* a confirmed event (N0 replayed after reconnect) is stored exactly once;
* already confirmed south records (S2) can be re-read directly instead of
  being re-executed because an unrelated north connection reopened.
"""

from __future__ import annotations

from typing import Any

from .model import DetailRow, InspectionHeader, StoredInspection


class IdempotentArchive:
    """In-memory archive with an explicit append-only write log."""

    def __init__(self) -> None:
        self.headers: dict[str, InspectionHeader] = {}
        self.records: dict[str, StoredInspection] = {}
        self.write_log: list[dict[str, Any]] = []

    def save_header(
        self, header: InspectionHeader, *, source: str = "upstream"
    ) -> bool:
        """Persist a header once; returns whether a new write happened."""
        if header.event_id in self.headers:
            return False
        self.headers[header.event_id] = header
        self.write_log.append(
            {"kind": "header", "event_id": header.event_id, "source": source}
        )
        return True

    def has_header(self, event_id: str) -> bool:
        return event_id in self.headers

    def get_header(self, event_id: str) -> InspectionHeader:
        return self.headers[event_id]

    def is_confirmed(self, event_id: str) -> bool:
        return event_id in self.records

    def store_confirmed(
        self,
        *,
        event_id: str,
        subscription_id: str,
        header: InspectionHeader,
        rows: list[DetailRow],
        confirmed_seq: int,
        confirmation_status: str,
    ) -> tuple[StoredInspection, bool]:
        """Store a confirmed inspection exactly once.

        Repeated confirmation of the same event returns the existing record
        with ``created=False`` and never appends a second record write.
        """
        existing = self.records.get(event_id)
        if existing is not None:
            return existing, False
        record = StoredInspection(
            event_id=event_id,
            subscription_id=subscription_id,
            header=header,
            rows=list(rows),
            confirmed_seq=confirmed_seq,
            confirmation_status=confirmation_status,
        )
        self.records[event_id] = record
        self.write_log.append(
            {
                "kind": "record",
                "event_id": event_id,
                "subscription_id": subscription_id,
                "row_count": len(rows),
                "status": confirmation_status,
            }
        )
        return record, True

    def reread(self, event_id: str) -> StoredInspection | None:
        """Read a confirmed record straight from the archive."""
        return self.records.get(event_id)

    def record_write_count(self, event_id: str) -> int:
        return sum(
            1
            for entry in self.write_log
            if entry.get("kind") == "record" and entry.get("event_id") == event_id
        )

    def snapshot(self) -> dict[str, Any]:
        return {
            "headers": {
                event_id: {
                    "event_id": header.event_id,
                    "title": header.title,
                    "columns": list(header.columns),
                }
                for event_id, header in self.headers.items()
            },
            "records": {
                event_id: record.to_dict() for event_id, record in self.records.items()
            },
            "write_log": list(self.write_log),
        }
