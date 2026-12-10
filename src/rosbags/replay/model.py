# Copyright 2020-2026 Ternaris
# SPDX-License-Identifier: Apache-2.0
"""Data model for physical-volume replay diagnostics."""

from __future__ import annotations

from enum import Enum
from typing import NamedTuple


class Format(Enum):
    """Supported on-disk volume formats."""

    ROSBAG1 = 'rosbag1'
    MCAP = 'mcap'


class Occurrence(NamedTuple):
    """One physical message occurrence inside a source volume.

    Two occurrences may share the same record timestamp.  They stay distinct
    because each one carries its volume id and its physical occurrence number,
    which is assigned in on-disk record order.

    """

    origin_id: str
    physical_no: int
    chunk_no: int
    timestamp: int
    topic: str
    offset: int
    payload_sha256: str

    @property
    def identity(self) -> tuple[str, int]:
        """Return the globally unique identity of the occurrence."""
        return (self.origin_id, self.physical_no)


class Origin(NamedTuple):
    """A signed source volume and its physical manifest.

    ``order`` is the signed position of the volume in the agreed source-volume
    sequence.  It disambiguates equal-timestamp occurrences across volumes.

    """

    origin_id: str
    order: int
    path: str
    fmt: Format
    indexed: bool
    size: int
    file_sha256: str
    topics: tuple[str, ...]
    occurrences: tuple[Occurrence, ...]


class Window(NamedTuple):
    """An approved viewing window with per-shift visible channels."""

    name: str
    start: int
    stop: int
    shift_topics: dict[str, tuple[str, ...]]


class DivergenceKind(Enum):
    """Reason why an observed stream diverges from physical truth."""

    ORDER = 'order'
    ERROR = 'error'


class Divergence(NamedTuple):
    """First point where observed output departs from the canonical stream."""

    kind: DivergenceKind
    output_index: int
    shift: str
    expected_origin_id: str
    expected_physical_no: int
    expected_timestamp: int
    expected_topic: str
    observed_origin_id: str | None
    observed_physical_no: int | None
    observed_timestamp: int | None
    observed_topic: str | None
    detail: str


class ReadEvent(NamedTuple):
    """One auditable read against a physical volume."""

    kind: str
    shift: str
    origin_id: str
    physical_no: int | None
    chunk_no: int | None
    offset: int | None
    timestamp: int | None
    topic: str | None
    output_index: int | None
    detail: str


class ShiftResult(NamedTuple):
    """Outcome of replaying one window for one shift."""

    shift: str
    completed: bool
    prefetch_only: bool
    error: str | None
    delivered: tuple[tuple[str, int, int, int, str], ...]
    delivered_count: int
    prefetched_count: int
    divergence: Divergence | None
    events: tuple[ReadEvent, ...]


class WindowResult(NamedTuple):
    """Outcome of replaying one window across all shifts."""

    window: Window
    shift_results: tuple[ShiftResult, ...]
    offered_count: int
    coverage_count: int
    complete_for_all_shifts: bool


class PrefixDecision(NamedTuple):
    """Decision on continuing an existing report or opening a new version."""

    window_name: str
    continuable: bool
    report_id: str | None
    matched_prefix_len: int
    reason: str
