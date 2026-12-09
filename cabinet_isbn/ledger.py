"""Indexed independent inventory (独立清册).

The ledger keeps every registration in a primary dict and maintains explicit
secondary indexes (cabinet, edition, source, ticket, ISBN identity class).
Partial operations such as ticket withdrawal traverse only the ticket closure
through those indexes; there is deliberately no full-catalog scan on that path.

``ReadCounters`` makes the actual read volume observable for the locality
probe (50,000 unrelated bibliographic records must not grow withdrawal reads).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from cabinet_isbn.models import Registration
from cabinet_isbn.numbers import inspect_number


@dataclass
class UnrelatedBibliographicRecord:
    """A bibliographic record unrelated to any ticket in a scenario."""

    record_id: str
    title: str
    raw_isbn: str

    def to_dict(self) -> dict:
        return {
            "record_id": self.record_id,
            "title": self.title,
            "raw_isbn": self.raw_isbn,
        }


@dataclass
class ReadCounters:
    point_reads: int = 0
    index_lookups: int = 0
    scans: int = 0
    records_inspected: int = 0
    unrelated_inspected: int = 0

    def reset(self) -> None:
        self.point_reads = 0
        self.index_lookups = 0
        self.scans = 0
        self.records_inspected = 0
        self.unrelated_inspected = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "point_reads": self.point_reads,
            "index_lookups": self.index_lookups,
            "scans": self.scans,
            "records_inspected": self.records_inspected,
            "unrelated_inspected": self.unrelated_inspected,
        }


class InventoryLedger:
    """Primary store plus indexes for registrations and unrelated records."""

    def __init__(self) -> None:
        self.revision = 0
        self.registrations: dict[str, Registration] = {}
        self.unrelated_catalog: dict[str, UnrelatedBibliographicRecord] = {}
        self.counters = ReadCounters()
        self._by_cabinet: dict[str, list[str]] = {}
        self._by_edition: dict[str, list[str]] = {}
        self._by_source: dict[str, list[str]] = {}
        self._by_ticket: dict[str, list[str]] = {}
        self._class_regs: dict[str, list[str]] = {}
        self._class_editions: dict[str, set[str]] = {}
        self._inspections: dict[str, object] = {}

    # -- mutation ---------------------------------------------------------

    def add_registration(self, registration: Registration) -> None:
        if registration.registration_id in self.registrations:
            raise ValueError(
                f"duplicate registration id: {registration.registration_id}"
            )
        self.registrations[registration.registration_id] = registration
        inspection = inspect_number(registration.raw_number)
        self._inspections[registration.registration_id] = inspection
        self._index_add(self._by_cabinet, registration.cabinet_id, registration.registration_id)
        self._index_add(self._by_edition, registration.edition_id, registration.registration_id)
        self._index_add(self._by_source, registration.source_id, registration.registration_id)
        if registration.ticket_id:
            self._index_add(self._by_ticket, registration.ticket_id, registration.registration_id)
        if inspection.valid and inspection.canonical_key:
            key = inspection.canonical_key
            self._index_add(self._class_regs, key, registration.registration_id)
            self._class_editions.setdefault(key, set()).add(registration.edition_id)
        self.revision += 1

    def attach_ticket(self, ticket_id: str, registration_ids: list[str]) -> None:
        """Bind a ticket manifest to its registrations (ticket index)."""
        self._by_ticket[ticket_id] = list(registration_ids)
        for registration_id in registration_ids:
            registration = self.registrations[registration_id]
            registration.ticket_id = ticket_id

    def add_unrelated_record(self, record: UnrelatedBibliographicRecord) -> None:
        self.unrelated_catalog[record.record_id] = record

    @staticmethod
    def _index_add(index: dict[str, list[str]], key: str, value: str) -> None:
        index.setdefault(key, []).append(value)

    # -- reads ------------------------------------------------------------

    def get(self, registration_id: str) -> Registration:
        self.counters.point_reads += 1
        return self.registrations[registration_id]

    def inspection(self, registration_id: str):
        return self._inspections[registration_id]

    def registration_ids_for_cabinet(self, cabinet_id: str) -> list[str]:
        self.counters.index_lookups += 1
        ids = list(self._by_cabinet.get(cabinet_id, ()))
        self.counters.records_inspected += len(ids)
        return ids

    def registration_ids_for_edition(self, edition_id: str) -> list[str]:
        self.counters.index_lookups += 1
        ids = list(self._by_edition.get(edition_id, ()))
        self.counters.records_inspected += len(ids)
        return ids

    def registration_ids_for_ticket(self, ticket_id: str) -> list[str]:
        """Ticket closure via the ticket index (O(manifest size), no scan)."""
        self.counters.index_lookups += 1
        ids = list(self._by_ticket.get(ticket_id, ()))
        self.counters.records_inspected += len(ids)
        return ids

    def registrations_for_ticket(self, ticket_id: str) -> list[Registration]:
        return [self.get(rid) for rid in self.registration_ids_for_ticket(ticket_id)]

    def edition_ids_for_number_class(self, canonical_key: str) -> frozenset[str]:
        self.counters.index_lookups += 1
        return frozenset(self._class_editions.get(canonical_key, ()))

    def registration_ids_for_number_class(self, canonical_key: str) -> list[str]:
        self.counters.index_lookups += 1
        ids = list(self._class_regs.get(canonical_key, ()))
        self.counters.records_inspected += len(ids)
        return ids

    def all_registrations(self) -> list[Registration]:
        """Full scan; only used by bulk reopening, never by withdrawal."""
        self.counters.scans += 1
        items = list(self.registrations.values())
        self.counters.records_inspected += len(items)
        return items

    def count(self) -> int:
        return len(self.registrations)

    def unrelated_count(self) -> int:
        return len(self.unrelated_catalog)
