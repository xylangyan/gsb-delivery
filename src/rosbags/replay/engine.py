# Copyright 2020-2026 Ternaris
# SPDX-License-Identifier: Apache-2.0
"""Replay windows through the real library readers and diagnose divergence.

The engine never trusts timestamp summaries.  Every candidate window is replayed
by reopening the physical volumes with the shipped rosbag readers and pulling
their generators by hand, so the read log records both:

- ``reader_yield``: a record physically handed over by a volume reader, and
- ``deliver``: a record actually committed to the shift output.

Yields without a matching deliver are prefetch-only probes.  Observed messages
are mapped back to their physical occurrence identity so the first divergence
can name shift, channel, source volume and physical occurrence number.

"""

from __future__ import annotations

import heapq
from collections import defaultdict, deque
from pathlib import Path
from typing import TYPE_CHECKING

from rosbags.highlevel.anyreader import AnyReader

from .model import (
    Divergence,
    DivergenceKind,
    Format,
    PrefixDecision,
    ReadEvent,
    ShiftResult,
    WindowResult,
)
from .scanner import hash_payload

if TYPE_CHECKING:
    from collections.abc import Collection, Iterator

    from rosbags.interfaces import Connection

    from .model import Occurrence, Origin, Window

    MessageStream = Iterator[tuple[Connection, int, bytes]]


class CommittedPrefix:
    """A previously handed-in report prefix of physical identities."""

    def __init__(
        self,
        report_id: str,
        shift: str,
        identities: tuple[tuple[str, int], ...],
    ) -> None:
        """Store report id, owning shift and the exact committed output prefix."""
        self.report_id = report_id
        self.shift = shift
        self.identities = identities


def canonical_stream(
    origins: Collection[Origin],
    window: Window,
    shift: str,
) -> tuple[Occurrence, ...]:
    """Build the canonical occurrence stream for one shift of a window.

    Filtering uses actual record timestamps and the shift's visible channels.
    Equal-timestamp occurrences stay distinct and are ordered by the signed
    source-volume order, then by physical occurrence number.

    """
    order_by_origin = {origin.origin_id: origin.order for origin in origins}
    visible = set(window.shift_topics[shift])
    selected = [
        occurrence
        for origin in origins
        for occurrence in origin.occurrences
        if window.start <= occurrence.timestamp < window.stop and occurrence.topic in visible
    ]
    selected.sort(
        key=lambda x: (x.timestamp, order_by_origin[x.origin_id], x.physical_no),
    )
    return tuple(selected)


def identity_lookup(
    origins: Collection[Origin],
) -> dict[str, dict[tuple[str, int, str], deque[Occurrence]]]:
    """Build per-origin multiset queues keyed by topic, timestamp and payload."""
    lookup: dict[str, dict[tuple[str, int, str], deque[Occurrence]]] = {}
    for origin in origins:
        buckets: dict[tuple[str, int, str], deque[Occurrence]] = {}
        for occurrence in origin.occurrences:
            key = (occurrence.topic, occurrence.timestamp, occurrence.payload_sha256)
            buckets.setdefault(key, deque()).append(occurrence)
        lookup[origin.origin_id] = buckets
    return lookup


def identify(
    lookup: dict[str, dict[tuple[str, int, str], deque[Occurrence]]],
    origin_id: str,
    topic: str,
    timestamp: int,
    payload: bytes,
) -> Occurrence:
    """Map an observed reader message back to its physical occurrence."""
    key = (topic, timestamp, hash_payload(payload))
    try:
        return lookup[origin_id][key].popleft()
    except (KeyError, IndexError) as err:
        msg = (
            f'observed message has no matching physical occurrence in origin '
            f'{origin_id!r}: topic={topic!r} timestamp={timestamp}'
        )
        raise LookupError(msg) from err


def _origin_for_connection(
    connection: Connection,
    reader_origins: dict[int, str],
) -> str:
    """Resolve the signed origin id behind a connection's owning reader."""
    return reader_origins[id(connection.owner)]


def _group_paths(origins: Collection[Origin]) -> list[tuple[Format, list[Path]]]:
    groups: dict[Format, list[Path]] = defaultdict(list)
    for origin in origins:
        groups[origin.fmt].append(Path(origin.path))
    return sorted(groups.items(), key=lambda item: item[0].value)


def _open_reader(
    origins: Collection[Origin],
    paths: list[Path],
    visible: set[str],
) -> tuple[AnyReader, list[Connection], dict[int, str]]:
    """Open one AnyReader and resolve its visible connections and owners."""
    origin_by_path = {origin.path: origin.origin_id for origin in origins}
    reader = AnyReader(paths)
    reader.open()
    reader_origins: dict[int, str] = {}
    for sub in reader.readers:
        origin_id = origin_by_path[str(sub.path)]
        reader_origins[id(sub)] = origin_id
        storage = getattr(sub, 'storage', None)
        if storage is not None:
            reader_origins[id(storage)] = origin_id
    connections = [c for c in reader.connections if c.topic in visible]
    return reader, connections, reader_origins


def _regression_error(
    current_origin: str,
    current_occurrence: Occurrence,
    current_topic: str,
    current_timestamp: int,
    previous_timestamp: int | None,
    previous_identity: tuple[str, int] | None,
) -> RuntimeError | None:
    """Build a time-regression error, or return None when order is valid."""
    if previous_timestamp is None or current_timestamp >= previous_timestamp:
        return None
    return RuntimeError(
        f'time regression at {current_origin} physical '
        f'{current_occurrence.physical_no} topic {current_topic!r}: '
        f'{current_timestamp} < previous {previous_timestamp} '
        f'({previous_identity})',
    )


def _drain_stream(
    merged: MessageStream,
    owner_map: dict[int, str],
    lookup: dict[str, dict[tuple[str, int, str], deque[Occurrence]]],
    shift: str,
    events: list[ReadEvent],
    delivered: list[tuple[str, int, int, int, str]],
    *,
    prefetch_only: bool,
    prefetch_budget: int | None,
) -> int:
    """Pull every record from a merged stream, separating prefetch from delivery.

    Read events are appended to the shared ``events`` list and delivered
    identities to ``delivered``, so both survive a mid-stream reader error and
    remain available for auditing.

    """
    previous_timestamp: int | None = None
    previous_identity: tuple[str, int] | None = None
    prefetched = 0
    output_index = 0
    while True:
        try:
            connection, timestamp, payload = next(merged)
        except StopIteration:
            return prefetched
        origin_id = _origin_for_connection(connection, owner_map)
        occurrence = identify(lookup, origin_id, connection.topic, timestamp, payload)
        prefetched += 1
        events.append(
            ReadEvent(
                'reader_yield',
                shift,
                origin_id,
                occurrence.physical_no,
                occurrence.chunk_no,
                occurrence.offset,
                timestamp,
                connection.topic,
                output_index,
                'prefetch' if prefetch_only else 'candidate',
            ),
        )
        regression = _regression_error(
            origin_id,
            occurrence,
            connection.topic,
            timestamp,
            previous_timestamp,
            previous_identity,
        )
        if regression is not None:
            raise regression
        previous_timestamp = timestamp
        previous_identity = occurrence.identity
        if prefetch_only:
            if prefetch_budget is not None and prefetched >= prefetch_budget:
                return prefetched
            continue
        delivered.append(
            (origin_id, occurrence.physical_no, timestamp, output_index, connection.topic),
        )
        events.append(
            ReadEvent(
                'deliver',
                shift,
                origin_id,
                occurrence.physical_no,
                occurrence.chunk_no,
                occurrence.offset,
                timestamp,
                connection.topic,
                output_index,
                'committed',
            ),
        )
        output_index += 1


def replay_shift(
    origins: Collection[Origin],
    window: Window,
    shift: str,
    *,
    prefetch_only: bool = False,
    prefetch_budget: int | None = None,
) -> ShiftResult:
    """Replay one shift of a window through real readers.

    A prefetch-only probe pulls records from the physical readers but commits
    nothing, which models an abandoned preview.  All other runs deliver every
    record the readers yield until exhaustion or an error.  Volumes of
    different on-disk formats are read through separate readers and merged by
    record timestamp exactly like a unified reader.

    """
    events: list[ReadEvent] = []
    delivered: list[tuple[str, int, int, int, str]] = []
    visible = set(window.shift_topics[shift])
    lookup = identity_lookup(origins)
    prefetched = 0
    output_index = 0
    error: Exception | None = None

    events.append(
        ReadEvent(
            'window_open',
            shift,
            '',
            None,
            None,
            None,
            None,
            None,
            None,
            f'start={window.start} stop={window.stop} '
            f'visible={sorted(visible)} prefetch_only={prefetch_only}',
        ),
    )

    readers: list[AnyReader] = []
    try:
        generators: list[MessageStream] = []
        owner_map: dict[int, str] = {}
        for _fmt, paths in _group_paths(origins):
            reader, connections, reader_origins = _open_reader(origins, paths, visible)
            # An empty connection collection means "no filter" to AnyReader, so
            # a format group without visible channels must not be read at all.
            if not connections:
                reader.close()
                continue
            generator = reader.messages(
                connections=connections,
                start=window.start,
                stop=window.stop,
            )
            readers.append(reader)
            generators.append(generator)
            owner_map.update(reader_origins)
        merged = heapq.merge(*generators, key=lambda message: message[1])
        prefetched = _drain_stream(
            merged,
            owner_map,
            lookup,
            shift,
            events,
            delivered,
            prefetch_only=prefetch_only,
            prefetch_budget=prefetch_budget,
        )
        output_index = len(delivered)
    except Exception as caught:  # noqa: BLE001
        error = caught
        output_index = len(delivered)
        last_timestamp = next(
            (event.timestamp for event in reversed(events) if event.timestamp is not None),
            None,
        )
        events.append(
            ReadEvent(
                'reader_error',
                shift,
                '',
                None,
                None,
                None,
                last_timestamp,
                None,
                output_index,
                f'{type(caught).__name__}: {caught}',
            ),
        )
    finally:
        for reader in readers:
            reader.close()

    canonical = canonical_stream(origins, window, shift)
    divergence = _evaluate_divergence(
        canonical,
        tuple(delivered),
        shift,
        error,
        prefetch_only=prefetch_only,
    )

    return ShiftResult(
        shift=shift,
        completed=error is None,
        prefetch_only=prefetch_only,
        error=None if error is None else str(error),
        delivered=tuple(delivered),
        delivered_count=len(delivered),
        prefetched_count=prefetched if prefetch_only else 0,
        divergence=divergence,
        events=tuple(events),
    )


def _evaluate_divergence(
    canonical: tuple[Occurrence, ...],
    delivered: tuple[tuple[str, int, int, int, str], ...],
    shift: str,
    error: Exception | None,
    *,
    prefetch_only: bool,
) -> Divergence | None:
    """Locate the first departure of observed output from canonical truth."""
    if prefetch_only:
        return None

    for index, observed in enumerate(delivered):
        if index >= len(canonical):
            return Divergence(
                DivergenceKind.ORDER,
                index,
                shift,
                '',
                -1,
                -1,
                '',
                observed[0],
                observed[1],
                observed[2],
                observed[4],
                'observed output contains records outside the canonical stream',
            )
        expected = canonical[index]
        observed_identity = (observed[0], observed[1])
        if observed_identity != expected.identity:
            return Divergence(
                DivergenceKind.ORDER,
                index,
                shift,
                expected.origin_id,
                expected.physical_no,
                expected.timestamp,
                expected.topic,
                observed[0],
                observed[1],
                observed[2],
                observed[4],
                'observed output order deviates from the canonical '
                '(timestamp, signed volume order, physical number) stream',
            )

    if error is not None:
        index = len(delivered)
        next_expected: Occurrence | None = canonical[index] if index < len(canonical) else None
        return Divergence(
            DivergenceKind.ERROR,
            index,
            shift,
            next_expected.origin_id if next_expected else '',
            next_expected.physical_no if next_expected else -1,
            next_expected.timestamp if next_expected else -1,
            next_expected.topic if next_expected else '',
            None,
            None,
            None,
            None,
            f'reader failed after {index} delivered records: {error}',
        )
    return None


def evaluate_window(
    origins: Collection[Origin],
    window: Window,
    *,
    prefetch_shifts: Collection[str] = (),
    prefetch_budget: int | None = None,
) -> WindowResult:
    """Replay every shift of a window and aggregate coverage and completeness."""
    results = [
        replay_shift(
            origins,
            window,
            shift,
            prefetch_only=shift in prefetch_shifts,
            prefetch_budget=prefetch_budget,
        )
        for shift in window.shift_topics
    ]

    offered = {
        occurrence.identity
        for shift in window.shift_topics
        for occurrence in canonical_stream(origins, window, shift)
    }
    covered = {(entry[0], entry[1]) for result in results for entry in result.delivered}
    complete = all(
        result.completed and result.divergence is None
        for result in results
        if not result.prefetch_only
    )

    return WindowResult(
        window=window,
        shift_results=tuple(results),
        offered_count=len(offered),
        coverage_count=len(covered),
        complete_for_all_shifts=complete,
    )


def continuation_decision(
    origins: Collection[Origin],
    window: Window,
    prefix: CommittedPrefix,
) -> PrefixDecision:
    """Decide whether a new window keeps an exact prefix commitment.

    The new window is continuable for a report only when that shift's canonical
    stream opens with every previously committed identity in the exact output
    order.  Earlier records or a different occurrence at a shared timestamp
    break the promise and require a new report version; the old report stays
    reopenable and is never modified.

    """
    canonical = canonical_stream(origins, window, prefix.shift)
    canonical_identities = [occurrence.identity for occurrence in canonical]

    matched = 0
    for committed, actual in zip(prefix.identities, canonical_identities, strict=False):
        if committed != actual:
            reason = (
                f'prefix breaks at position {matched}: committed {committed} '
                f'but new window yields {actual}'
            )
            return PrefixDecision(
                window_name=window.name,
                continuable=False,
                report_id=prefix.report_id,
                matched_prefix_len=matched,
                reason=reason,
            )
        matched += 1

    if len(prefix.identities) > len(canonical_identities):
        reason = (
            f'new window only provides {len(canonical_identities)} records, '
            f'fewer than the {len(prefix.identities)} committed prefix records'
        )
        return PrefixDecision(
            window_name=window.name,
            continuable=False,
            report_id=prefix.report_id,
            matched_prefix_len=len(canonical_identities),
            reason=reason,
        )

    reason = f'exact prefix of {matched} records preserved'
    return PrefixDecision(
        window_name=window.name,
        continuable=True,
        report_id=prefix.report_id,
        matched_prefix_len=matched,
        reason=reason,
    )


def select_windows(
    origins: Collection[Origin],
    windows: Collection[Window],
    *,
    prefetch_rules: Collection[tuple[str, Collection[str], int | None]] = (),
) -> tuple[list[WindowResult], list[WindowResult]]:
    """Rank windows usable completely by every shift, maximizing coverage.

    ``prefetch_rules`` holds ``(window_name, prefetch_shifts, budget)`` triples
    marking shifts whose preview only prefetches and never delivers.

    """
    rules = {name: (tuple(shifts), budget) for name, shifts, budget in prefetch_rules}
    results = [
        evaluate_window(
            origins,
            window,
            prefetch_shifts=rules.get(window.name, ((), None))[0],
            prefetch_budget=rules.get(window.name, ((), None))[1],
        )
        for window in windows
    ]
    usable = [result for result in results if result.complete_for_all_shifts]
    usable.sort(key=lambda r: (-r.coverage_count, -r.offered_count, r.window.name))
    return usable, results
