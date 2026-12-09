"""The signed source register (签册) and official provenance lineage.

The legacy register merged the dotted query ``"a.b"`` and the single-segment
list query ``["a.b"]`` into one source because both normalise to the text
``a.b``.  This register keys every source by ``(style, segments)`` so the two
already-verified queries remain separate, auditable sources even when their
display text is identical.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .model import ProvenanceEvent, SourceRecord
from .paths import PathRef, parse_path


@dataclass
class SourceEntry:
    """Aggregated audit state for one exact ``(style, segments)`` source."""

    source_key: Tuple[str, Tuple[Any, ...]]
    style: str
    segments: Tuple[Any, ...]
    text: str
    records: List[SourceRecord] = field(default_factory=list)
    verified: bool = False
    verifiers: List[str] = field(default_factory=list)

    @property
    def query_count(self) -> int:
        return len(self.records)

    @property
    def seq_numbers(self) -> List[int]:
        return [record.seq for record in self.records]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "source_key": [self.style, list(self.segments)],
            "style": self.style,
            "segments": list(self.segments),
            "text": self.text,
            "query_count": self.query_count,
            "verified": self.verified,
            "verifiers": list(self.verifiers),
            "seq_numbers": list(self.seq_numbers),
        }


class SourceLedger:
    """Records queries as distinct sources and stores object lineage events."""

    def __init__(self, clock: Any = time.time):
        self._clock = clock
        self._seq = 0
        self._event_seq = 0
        self._records: List[SourceRecord] = []
        self._by_source: Dict[Tuple[str, Tuple[Any, ...]], SourceEntry] = {}
        self._events: List[ProvenanceEvent] = []

    # -- query/source recording ------------------------------------------

    def record_query(
        self,
        path: Any,
        *,
        table: Optional[str] = None,
        version: int = 0,
        value: Any = None,
        object_id: Optional[str] = None,
        location: Optional[Dict[str, Any]] = None,
        label: Optional[str] = None,
        verified: bool = False,
        verifier: Optional[str] = None,
        timestamp: Optional[float] = None,
    ) -> SourceRecord:
        ref: PathRef = parse_path(path)
        self._seq += 1
        record = SourceRecord(
            seq=self._seq,
            style=ref.style,
            segments=tuple(ref.segments),
            text=ref.text,
            version=version,
            table=table,
            object_id=object_id,
            value=value,
            location=location,
            timestamp=self._clock() if timestamp is None else timestamp,
            verified=verified,
            verifier=verifier,
            label=label,
        )
        self._records.append(record)

        entry = self._by_source.get(ref.source_key)
        if entry is None:
            entry = SourceEntry(
                source_key=ref.source_key,
                style=ref.style,
                segments=tuple(ref.segments),
                text=ref.text,
            )
            self._by_source[ref.source_key] = entry
        entry.records.append(record)
        if verified:
            entry.verified = True
            if verifier and verifier not in entry.verifiers:
                entry.verifiers.append(verifier)
            record.verified = True
            if verifier:
                record.verifier = verifier
        return record

    def verify_source(
        self,
        path: Any,
        *,
        verifier: Optional[str] = None,
        seq: Optional[int] = None,
    ) -> SourceEntry:
        """Mark the exact source (style + segments) as核对过/verified."""
        ref = parse_path(path)
        entry = self._by_source.get(ref.source_key)
        if entry is None:
            entry = SourceEntry(
                source_key=ref.source_key,
                style=ref.style,
                segments=tuple(ref.segments),
                text=ref.text,
            )
            self._by_source[ref.source_key] = entry
        entry.verified = True
        if verifier and verifier not in entry.verifiers:
            entry.verifiers.append(verifier)
        for record in entry.records:
            if seq is None or record.seq == seq:
                record.verified = True
                if verifier:
                    record.verifier = verifier
        return entry

    def source_of(self, path: Any) -> Optional[SourceEntry]:
        """Return the source entry for the exact path style, never a merged one."""
        ref = parse_path(path)
        return self._by_source.get(ref.source_key)

    def get_source(self, path: Any) -> SourceEntry:
        entry = self.source_of(path)
        if entry is None:
            raise KeyError(f"no recorded source for path {parse_path(path)!r}")
        return entry

    @property
    def records(self) -> List[SourceRecord]:
        return list(self._records)

    @property
    def sources(self) -> List[SourceEntry]:
        return list(self._by_source.values())

    @property
    def source_count(self) -> int:
        return len(self._by_source)

    def query_count(self) -> int:
        return len(self._records)

    def records_for_object(self, object_id: str) -> List[SourceRecord]:
        return [record for record in self._records if record.object_id == object_id]

    # -- official provenance lineage --------------------------------------

    def record_event(
        self,
        event_type: str,
        object_id: str,
        *,
        version: int = 0,
        batch_no: Optional[str] = None,
        from_location: Optional[Dict[str, Any]] = None,
        to_location: Optional[Dict[str, Any]] = None,
        detail: Optional[Dict[str, Any]] = None,
        timestamp: Optional[float] = None,
    ) -> ProvenanceEvent:
        self._event_seq += 1
        event = ProvenanceEvent(
            seq=self._event_seq,
            version=version,
            event_type=event_type,
            object_id=object_id,
            timestamp=self._clock() if timestamp is None else timestamp,
            batch_no=batch_no,
            from_location=from_location,
            to_location=to_location,
            detail=dict(detail or {}),
        )
        self._events.append(event)
        return event

    def lineage(self, object_id: str) -> List[ProvenanceEvent]:
        return [event for event in self._events if event.object_id == object_id]

    def provenance_of(self, object_id: str) -> List[Dict[str, Any]]:
        """Official provenance trail for a stable object identity."""
        return [event.to_dict() for event in self.lineage(object_id)]

    @property
    def events(self) -> List[ProvenanceEvent]:
        return list(self._events)

    def provenance_snapshot(self) -> Dict[str, List[Dict[str, Any]]]:
        snapshot: Dict[str, List[Dict[str, Any]]] = {}
        for event in self._events:
            snapshot.setdefault(event.object_id, []).append(event.to_dict())
        return snapshot

    # -- verb aliases -----------------------------------------------------

    record = record_query
    add_query = record_query
    log_query = record_query
    record_source = record_query
    log = record_query
    verify = verify_source
    source_for = source_of
    get_source_entry = source_of
    get_source = source_of
