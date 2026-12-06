"""Data models for physical-trace attribution against signed station receipts."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional


MANIFEST_SCHEMA = "gsb-trace-attribution/manifest/v1"
RECEIPT_SCHEMA = "gsb-trace-attribution/receipt/v1"
RECONCILIATION_SCHEMA = "gsb-trace-attribution/reconciliation/v1"


@dataclass(frozen=True)
class ConditionKey:
    """A trace-header key used by a station condition.

    ``field_name`` names a field of the frozen Segpy ``TraceHeaderRev1``
    layout (e.g. ``inline_number``).  When ``field_name`` is ``None`` the
    key addresses a raw zero-based half-open byte slice inside the 240 byte
    trace header (``byte_start``/``byte_end``), interpreted as a big-endian
    signed integer whose width is the slice length.
    """

    label: str
    field_name: Optional[str]
    byte_start: Optional[int] = None
    byte_end: Optional[int] = None
    endian: str = ">"

    @property
    def is_byte_slice(self) -> bool:
        return self.field_name is None


@dataclass(frozen=True)
class Station:
    """One signed station on one voyage receipt, in receipt order."""

    global_index: int
    voyage_id: str
    voyage_name: str
    station_index: int
    station_id: str
    station_name: str
    conditions: tuple[tuple[ConditionKey, tuple[Any, ...]], ...]
    ranges: tuple[tuple[int, int], ...]
    required: bool


@dataclass(frozen=True)
class Voyage:
    voyage_id: str
    voyage_name: str
    stations: tuple[Station, ...]


@dataclass(frozen=True)
class Receipt:
    schema: str
    volume_hint: Optional[str]
    voyages: tuple[Voyage, ...]
    stations_flat: tuple[Station, ...]

    @property
    def voyage_ids(self) -> tuple[str, ...]:
        return tuple(voyage.voyage_id for voyage in self.voyages)


@dataclass
class TraceInfo:
    """Compact per-physical-trace record derived from a header-only scan.

    No sample body is read while building this record.
    """

    ordinal: int
    header_offset: int
    sample_count: int
    samples_offset: int
    sample_byte_length: int
    key_values: dict[str, Any] = field(default_factory=dict)


@dataclass
class VolumeIndex:
    path: str
    file_size: int
    num_traces: int
    endian: str
    revision_raw: int
    sample_format_code: int
    sample_type: str
    bytes_per_sample: int
    scan_end_offset: int
    trailing_bytes: int
    traces: list[TraceInfo]
    key_ordinals: dict[tuple[str, Any], list[int]]


@dataclass(frozen=True)
class Claim:
    station: Station
    trace: TraceInfo
    candidate_count: int
    matched: dict[str, dict[str, Any]]


@dataclass(frozen=True)
class Choice:
    global_index: int
    trace_number: Optional[int]


@dataclass
class CandidateBlocker:
    trace_number: int
    blockers: list[dict[str, Any]]


@dataclass
class DeadEndEvidence:
    voyage_id: str
    voyage_name: str
    station_id: str
    station_name: str
    station_global_index: int
    candidate_count: int
    prefix: list[dict[str, Any]]
    candidates: list[dict[str, Any]]
    empty_domain: bool


@dataclass
class SolveResult:
    feasible: bool
    choices: dict[int, int]
    skipped_optional: list[int]
    mandatory_total: int
    mandatory_signed: int
    optional_total: int
    optional_signed: int
    domains: dict[int, list[int]]
    independent_early: dict[str, Any]
    dead_end: Optional[DeadEndEvidence]
    empty_domain_stations: list[dict[str, Any]]
    skipped_reasons: dict[int, dict[str, Any]]
