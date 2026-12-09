"""Read-only metering over a local archive of RADIUS accounting packets.

The archive is treated as accepted, read-only evidence.  A NAS counts
``Acct-Input-Octets``/``Acct-Output-Octets`` (and the matching Gigawords
attributes) in fixed-width counters, so three physically different events can
all look like "the counter did not grow" to a naive report:

* a counter wraparound (the low bits roll over while the session and its
  generation stay the same),
* a retransmitted accounting packet (the same counter value arrives more than
  once), and
* a session generation change / handover (a new generation starts a fresh
  counter).

This module never collapses those cases into one number.  For every signed
continuous interval of the same device, session and direction it derives the
range of growth still compatible with the evidence:

* packets carrying both the high and the low counter parts pin the exact
  growth,
* packets carrying only the low parts pin a modular minimum and leave the
  number of wraparounds open, bounded by the per-interval maximum growth that
  was signed for the interval,
* facility witnesses sign overlapping ``[lower, upper]`` bounds over spans of
  records.  All intervals share one feasible assignment, so two intervals that
  each allow a wraparound on their own can still have no growth in common under
  the same witness.

Internally each stream (device, session, direction) is turned into difference
constraints over prefix counter values: a signed interval or witness only
states ``lower <= P_end - P_start <= upper``.  Longest-path analysis (exact
integer Bellman-Ford) decides feasibility, finds positive cycles as real
conflicts, and returns the tightest common-feasible endpoints.  A missing
upper bound simply leaves the longest path unreachable, i.e. no finite upper
bound, instead of inventing one.

Everything is versioned: material arriving later only adds constraints to the
continuous stream it belongs to, and a signed list can be reopened for any
earlier version.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from typing import Optional

__all__ = [
    "INPUT",
    "OUTPUT",
    "Reading",
    "Segment",
    "FacilityWitness",
    "IntervalResult",
    "EndpointCredential",
    "Conflict",
    "MeteringReport",
    "MeteringArchive",
    "OPTIMAL",
    "INFEASIBLE",
    "UNBOUNDED",
    "PENDING",
]

INPUT = "in"
OUTPUT = "out"

OPTIMAL = "optimal"
INFEASIBLE = "infeasible"
UNBOUNDED = "unbounded"
PENDING = "pending"

_REASON_MISSING = "missing-record"
_REASON_GENERATION = "generation-change"
_REASON_CONFLICT = "conflict"
_REASON_UNBOUNDED = "no-finite-upper-bound"

_PENDING_CONFLICTS = frozenset(
    {"generation-change", "missing-witness-record"}
)


@dataclass(frozen=True)
class Reading:
    """One archived accounting packet observation.

    ``low`` is the low-width counter value (Acct-*-Octets).  ``high`` is the
    optional high part (Acct-*-Gigawords); ``None`` means the original packet
    did not carry it, in which case ``counter_width`` is the signed width of
    the low counter.  ``generation`` identifies the session generation; a
    handover starts a new generation with a fresh counter.  ``order`` orders
    observations of the same device/session/direction on the wire.
    """

    record_id: str
    device: str
    session: str
    direction: str
    low: int
    high: Optional[int] = None
    generation: int = 0
    counter_width: int = 32
    order: int = 0
    source: Optional[str] = None
    version: int = 1

    def __post_init__(self) -> None:
        if self.counter_width <= 0:
            raise ValueError("counter_width must be positive")
        modulus = 1 << self.counter_width
        if not 0 <= self.low < modulus:
            raise ValueError(
                f"low counter {self.low} does not fit {self.counter_width} bits"
            )
        if self.high is not None and self.high < 0:
            raise ValueError("high counter must not be negative")

    @property
    def modulus(self) -> int:
        return 1 << self.counter_width

    @property
    def value(self) -> Optional[int]:
        """Full counter value, or ``None`` when only the low part is known."""
        if self.high is None:
            return None
        return self.high * self.modulus + self.low

    @property
    def key(self) -> tuple[str, str, str]:
        return self.device, self.session, self.direction


@dataclass(frozen=True)
class Segment:
    """A signed continuous interval between two received records.

    Interval growth is only supported when both endpoint records of the same
    device, session and direction are present.  ``max_growth`` is the largest
    growth the site signed as attainable for this interval; ``None`` leaves it
    without a finite upper bound.
    """

    segment_id: str
    device: str
    session: str
    direction: str
    first_record: str
    last_record: str
    max_growth: Optional[int] = None
    version: int = 1

    def __post_init__(self) -> None:
        if self.max_growth is not None and self.max_growth < 0:
            raise ValueError("max_growth must not be negative")

    @property
    def key(self) -> tuple[str, str, str]:
        return self.device, self.session, self.direction


@dataclass(frozen=True)
class FacilityWitness:
    """A shared-facility paper witness over a contiguous span of records.

    It signs that the combined real growth of the continuous intervals inside
    the span lies between ``lower`` and ``upper`` (inclusive).  ``upper`` of
    ``None`` means the witness does not provide a finite upper bound.
    Witness spans may overlap.
    """

    witness_id: str
    device: str
    session: str
    direction: str
    start_record: str
    end_record: str
    lower: int = 0
    upper: Optional[int] = None
    version: int = 1

    def __post_init__(self) -> None:
        if self.lower < 0:
            raise ValueError("lower bound must not be negative")
        if self.upper is not None and self.upper < self.lower:
            raise ValueError("upper bound must be at least the lower bound")

    @property
    def key(self) -> tuple[str, str, str]:
        return self.device, self.session, self.direction


@dataclass(frozen=True)
class IntervalResult:
    """The per-interval entry of a metering list."""

    segment_id: str
    device: str
    session: str
    direction: str
    first_record: str
    last_record: str
    min_growth: Optional[int]
    max_growth: Optional[int]
    bounded: bool
    feasible: bool
    reasons: tuple[str, ...] = ()
    witness_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class EndpointCredential:
    """A common-feasible credential for one endpoint of a witness range.

    ``assignment`` maps every segment id of the stream to the growth values of
    one assignment that satisfies every signed bound at once and reaches
    ``value`` for the witness sum.  ``value`` is ``None`` when the endpoint has
    no finite bound.  ``evidence`` names the tight packet intervals and paper
    witnesses behind the assignment.
    """

    witness_id: str
    endpoint: str
    value: Optional[int]
    bounded: bool
    feasible: bool
    assignment: dict[str, int] = field(default_factory=dict)
    evidence: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class Conflict:
    """A direct contradiction between packets, generations or signed paper."""

    kind: str
    message: str
    record_ids: tuple[str, ...] = ()
    segment_ids: tuple[str, ...] = ()
    witness_ids: tuple[str, ...] = ()
    generations: tuple[int, ...] = ()
    origins: tuple[str, ...] = ()


@dataclass(frozen=True)
class MeteringReport:
    version: int
    status: str
    bounded: bool
    segments: tuple[IntervalResult, ...]
    endpoint_credentials: tuple[EndpointCredential, ...]
    conflicts: tuple[Conflict, ...]
    missing_records: tuple[str, ...]
    generation_breaks: tuple[tuple[str, str, int, int], ...]
    retransmits: tuple[tuple[str, str], ...]
    zero_growth: tuple[str, ...]

    def to_dict(self) -> dict:
        return asdict(self)

    def save(self, path: str) -> None:
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(self.to_dict(), handle, indent=2, sort_keys=True)


class _InfeasibleStream(Exception):
    def __init__(self, origins: list[tuple]) -> None:
        super().__init__("positive cycle in signed growth constraints")
        self.origins = origins


class _StreamGraph:
    """Difference constraints ``P_v - P_u >= weight`` for one stream.

    Nodes are positions of the ordered readings; ``P`` is the cumulative real
    growth prefix at that position.  An edge ``u -> v`` with weight ``w`` means
    ``P_v - P_u >= w``.  Upper bounds appear as negated reverse edges.
    """

    def __init__(self, stream_key: tuple[str, str, str], size: int) -> None:
        self.stream_key = stream_key
        self.nodes = list(range(size))
        self.edges: list[tuple[int, int, int, tuple]] = []
        self._longest_cache: dict[int, dict[int, Optional[int]]] = {}
        self.infeasible: Optional[_InfeasibleStream] = None

    def add_lower(self, u: int, v: int, bound: int, origin: tuple) -> None:
        self.edges.append((u, v, bound, origin))

    def add_upper(self, u: int, v: int, bound: int, origin: tuple) -> None:
        self.edges.append((v, u, -bound, origin))

    @staticmethod
    def _relax(
        distances: dict[int, Optional[int]],
        edges: list[tuple[int, int, int, tuple]],
        predecessor: Optional[dict[int, tuple[int, tuple]]] = None,
    ) -> bool:
        changed = False
        for u, v, weight, origin in edges:
            if distances[u] is None:
                continue
            candidate = distances[u] + weight
            if distances[v] is None or candidate > distances[v]:
                distances[v] = candidate
                if predecessor is not None:
                    predecessor[v] = (u, origin)
                changed = True
        return changed

    def _cycle_from_violation(
        self,
        distances: dict[int, int],
        predecessor: dict[int, tuple[int, tuple]],
    ) -> _InfeasibleStream:
        violating = None
        for u, v, _weight, origin in self.edges:
            if distances[u] + _weight > distances[v]:
                violating = (u, origin)
                break
        assert violating is not None
        node = violating[0]
        for _ in self.nodes:
            node = predecessor[node][0]
        cycle_origins = []
        start = node
        while True:
            _previous, origin = predecessor[node]
            if origin not in cycle_origins:
                cycle_origins.append(origin)
            node = _previous
            if node == start:
                break
        return _InfeasibleStream(cycle_origins)

    def check_feasibility(self) -> Optional[_InfeasibleStream]:
        if self.infeasible is not None:
            return self.infeasible
        distances = {node: 0 for node in self.nodes}
        predecessor: dict[int, tuple[int, tuple]] = {}
        for _ in self.nodes:
            if not self._relax(distances, self.edges, predecessor):
                return None
        self.infeasible = self._cycle_from_violation(distances, predecessor)
        return self.infeasible

    def longest_paths(self, source: int) -> dict[int, Optional[int]]:
        if source in self._longest_cache:
            return self._longest_cache[source]
        distances = {node: None for node in self.nodes}
        distances[source] = 0
        for _ in self.nodes:
            if not self._relax(distances, self.edges):
                self._longest_cache[source] = distances
                return distances
        raise RuntimeError("longest path called on an infeasible graph")

    def labels_for_equality(
        self, u: int, v: int, difference: int
    ) -> dict[int, int]:
        """Feasible prefix labels with ``P_v - P_u == difference``.

        The equality is added as a pair of tight difference constraints; the
        longest-path bounds guarantee the extended system stays feasible, so
        the all-zero relaxation settles on feasible integer labels.
        """
        tight_origin = ("tight", f"{u}->{v}")
        extra_edges = self.edges + [
            (u, v, difference, tight_origin),
            (v, u, -difference, tight_origin),
        ]
        labels = {node: 0 for node in self.nodes}
        for _ in range(len(self.nodes) + 1):
            if not self._relax(labels, extra_edges):
                return labels
        raise RuntimeError("tight equality made a feasible graph infeasible")


class MeteringArchive:
    """Holds the read-only evidence and produces signed metering lists."""

    def __init__(self) -> None:
        self._readings: dict[str, Reading] = {}
        self._segments: dict[str, Segment] = {}
        self._witnesses: dict[str, FacilityWitness] = {}
        self._reports: dict[int, MeteringReport] = {}

    def add_reading(self, reading: Reading) -> None:
        if reading.record_id in self._readings:
            raise ValueError(f"duplicate record id {reading.record_id}")
        self._readings[reading.record_id] = reading
        self._invalidate_from(reading.version)

    def add_segment(self, segment: Segment) -> None:
        if segment.segment_id in self._segments:
            raise ValueError(f"duplicate segment id {segment.segment_id}")
        self._segments[segment.segment_id] = segment
        self._invalidate_from(segment.version)

    def add_witness(self, witness: FacilityWitness) -> None:
        if witness.witness_id in self._witnesses:
            raise ValueError(f"duplicate witness id {witness.witness_id}")
        self._witnesses[witness.witness_id] = witness
        self._invalidate_from(witness.version)

    def _invalidate_from(self, version: int) -> None:
        # New material only changes the versions it belongs to; signed lists
        # for older versions stay intact and can still be reopened.
        for cached in tuple(self._reports):
            if cached >= version:
                del self._reports[cached]

    @property
    def latest_version(self) -> int:
        versions = [1]
        versions.extend(item.version for item in self._readings.values())
        versions.extend(item.version for item in self._segments.values())
        versions.extend(item.version for item in self._witnesses.values())
        return max(versions)

    def _streams_at(
        self, version: int
    ) -> dict[tuple, list[Reading]]:
        streams: dict[tuple, list[Reading]] = {}
        for reading in self._readings.values():
            if reading.version > version:
                continue
            streams.setdefault(reading.key, []).append(reading)
        for observations in streams.values():
            observations.sort(key=lambda item: (item.order, item.record_id))
        return streams

    def report(self, version: Optional[int] = None) -> MeteringReport:
        if version is None:
            version = self.latest_version
        if version not in self._reports:
            self._reports[version] = self._build_report(version)
        return self._reports[version]

    def save_report(self, path: str, version: Optional[int] = None) -> None:
        self.report(version).save(path)

    def _build_report(self, version: int) -> MeteringReport:
        streams = self._streams_at(version)
        positions: dict[str, tuple[tuple, int]] = {}
        for key, observations in streams.items():
            for index, reading in enumerate(observations):
                positions[reading.record_id] = (key, index)

        retransmits, generation_breaks = self._retransmits_and_breaks(streams)

        graphs: dict[tuple, _StreamGraph] = {
            key: _StreamGraph(key, len(observations))
            for key, observations in streams.items()
        }
        stream_segments: dict[tuple, list[str]] = {
            key: [] for key in streams
        }
        stream_witnesses: dict[tuple, list[str]] = {
            key: [] for key in streams
        }

        conflicts: list[Conflict] = []
        missing: set[str] = set()
        segment_meta: dict[str, tuple[tuple, int, int]] = {}
        interval_results: dict[str, IntervalResult] = {}

        for segment in sorted(self._segments.values(), key=lambda item: item.segment_id):
            if segment.version > version:
                continue
            stream_segments.setdefault(segment.key, []).append(segment.segment_id)
            result = self._add_segment(
                segment, streams, positions, graphs, missing, conflicts,
                segment_meta,
            )
            interval_results[segment.segment_id] = result

        witness_meta: dict[str, tuple[tuple, int, int]] = {}
        for witness in sorted(
            self._witnesses.values(), key=lambda item: item.witness_id
        ):
            if witness.version > version:
                continue
            stream_witnesses.setdefault(witness.key, []).append(
                witness.witness_id
            )
            self._add_witness(
                witness, streams, positions, graphs, missing, conflicts,
                witness_meta,
            )

        infeasible_streams: set[tuple] = set()
        for key, graph in graphs.items():
            failure = graph.check_feasibility()
            if failure is None:
                continue
            infeasible_streams.add(key)
            conflicts.append(self._cycle_conflict(failure, key))

        credentials: list[EndpointCredential] = []
        any_unbounded = False

        for key, graph in graphs.items():
            if key in infeasible_streams:
                for segment_id in stream_segments.get(key, ()):
                    interval_results[segment_id] = self._mark_infeasible(
                        interval_results[segment_id], _REASON_CONFLICT
                    )
                for witness_id in stream_witnesses.get(key, ()):
                    credentials.append(
                        EndpointCredential(
                            witness_id=witness_id,
                            endpoint="both",
                            value=None,
                            bounded=False,
                            feasible=False,
                            reasons=(_REASON_CONFLICT,),
                        )
                    )
                continue
            for segment_id in stream_segments.get(key, ()):
                result = interval_results[segment_id]
                if not result.feasible:
                    continue
                _, first_node, last_node = segment_meta[segment_id]
                covering = tuple(
                    witness_id
                    for witness_id in stream_witnesses.get(key, ())
                    if witness_id in witness_meta
                    and witness_meta[witness_id][1] <= first_node
                    and last_node <= witness_meta[witness_id][2]
                )
                tightened = self._interval_extremes(
                    graph, result, first_node, last_node, covering,
                )
                interval_results[segment_id] = tightened
                if tightened.max_growth is None:
                    any_unbounded = True
            for witness_id in stream_witnesses.get(key, ()):
                _, start_node, end_node = witness_meta[witness_id]
                credentials.extend(
                    self._witness_credentials(
                        self._witnesses[witness_id],
                        graph,
                        start_node,
                        end_node,
                        segment_meta,
                        interval_results,
                        stream_segments.get(key, ()),
                    )
                )

        for result in interval_results.values():
            if result.feasible and result.max_growth is None:
                any_unbounded = True
        for credential in credentials:
            if credential.feasible and not credential.bounded:
                any_unbounded = True

        hard_conflict = infeasible_streams or any(
            conflict.kind not in _PENDING_CONFLICTS for conflict in conflicts
        )
        pending = any(
            reason in {_REASON_MISSING, _REASON_GENERATION}
            for result in interval_results.values()
            for reason in result.reasons
        ) or any(
            conflict.kind in _PENDING_CONFLICTS for conflict in conflicts
        )

        if hard_conflict:
            status = INFEASIBLE
        elif pending:
            status = PENDING
        elif any_unbounded:
            status = UNBOUNDED
        else:
            status = OPTIMAL

        zero_growth = tuple(
            sorted(
                segment_id
                for segment_id, result in interval_results.items()
                if result.feasible
                and result.min_growth == 0
                and result.max_growth == 0
            )
        )

        return MeteringReport(
            version=version,
            status=status,
            bounded=status == OPTIMAL,
            segments=tuple(
                interval_results[name]
                for name in sorted(interval_results)
            ),
            endpoint_credentials=tuple(credentials),
            conflicts=tuple(conflicts),
            missing_records=tuple(sorted(missing)),
            generation_breaks=tuple(generation_breaks),
            retransmits=tuple(retransmits),
            zero_growth=zero_growth,
        )

    @staticmethod
    def _span_generation_break(
        observations: list[Reading], start_node: int, end_node: int
    ) -> Optional[tuple[Reading, Reading]]:
        for index in range(start_node, end_node):
            earlier = observations[index]
            later = observations[index + 1]
            if earlier.generation != later.generation:
                return earlier, later
        return None

    def _add_segment(
        self,
        segment: Segment,
        streams: dict[tuple, list[Reading]],
        positions: dict[str, tuple[tuple, int]],
        graphs: dict[tuple, _StreamGraph],
        missing: set[str],
        conflicts: list[Conflict],
        segment_meta: dict[str, tuple[tuple, int, int]],
    ) -> IntervalResult:
        references = (segment.first_record, segment.last_record)
        absent = [name for name in references if name not in positions]
        if absent:
            missing.update(absent)
            return self._pending_interval(segment, _REASON_MISSING)

        key, first_node = positions[segment.first_record]
        endpoint_key, last_node = positions[segment.last_record]
        if key != segment.key or endpoint_key != segment.key:
            conflicts.append(
                Conflict(
                    kind="segment-key-mismatch",
                    message=(
                        f"segment {segment.segment_id} endpoints do not belong "
                        "to its device, session and direction"
                    ),
                    record_ids=references,
                    segment_ids=(segment.segment_id,),
                )
            )
            return self._pending_interval(segment, _REASON_CONFLICT)

        observations = streams[key]
        first = observations[first_node]
        last = observations[last_node]
        if first_node > last_node:
            conflicts.append(
                Conflict(
                    kind="reversed-segment-span",
                    message=(
                        f"segment {segment.segment_id} first record comes after "
                        "its last record"
                    ),
                    record_ids=references,
                    segment_ids=(segment.segment_id,),
                )
            )
            return self._pending_interval(segment, _REASON_CONFLICT)

        span_break = self._span_generation_break(
            observations, first_node, last_node
        )
        if span_break is not None:
            earlier, later = span_break
            conflicts.append(
                Conflict(
                    kind="generation-change",
                    message=(
                        f"segment {segment.segment_id} contains a session "
                        f"generation change {earlier.generation} -> "
                        f"{later.generation} between {earlier.record_id} "
                        f"and {later.record_id}"
                    ),
                    record_ids=(earlier.record_id, later.record_id),
                    segment_ids=(segment.segment_id,),
                    generations=(earlier.generation, later.generation),
                )
            )
            return self._pending_interval(segment, _REASON_GENERATION)

        if first.counter_width != last.counter_width:
            conflicts.append(
                Conflict(
                    kind="counter-width-mismatch",
                    message=(
                        f"segment {segment.segment_id} mixes counter widths "
                        f"{first.counter_width} and {last.counter_width}"
                    ),
                    record_ids=references,
                    segment_ids=(segment.segment_id,),
                )
            )
            return self._pending_interval(segment, _REASON_CONFLICT)

        graph = graphs[key]
        origin = (
            "segment",
            segment.segment_id,
            segment.first_record,
            segment.last_record,
        )
        if first.value is not None and last.value is not None:
            exact = last.value - first.value
            if exact < 0:
                conflicts.append(
                    Conflict(
                        kind="counter-decrease",
                        message=(
                            f"segment {segment.segment_id} full counters "
                            f"decreased by {-exact}"
                        ),
                        record_ids=references,
                        segment_ids=(segment.segment_id,),
                    )
                )
                return self._pending_interval(segment, _REASON_CONFLICT)
            if (
                segment.max_growth is not None
                and exact > segment.max_growth
            ):
                conflicts.append(
                    Conflict(
                        kind="signed-maximum-exceeded",
                        message=(
                            f"segment {segment.segment_id} exact growth {exact} "
                            f"exceeds signed maximum {segment.max_growth}"
                        ),
                        record_ids=references,
                        segment_ids=(segment.segment_id,),
                    )
                )
                return self._pending_interval(segment, _REASON_CONFLICT)
            lower = upper = exact
        else:
            lower = (last.low - first.low) % first.modulus
            upper = segment.max_growth

        if upper is not None and lower > upper:
            conflicts.append(
                Conflict(
                    kind="signed-maximum-exceeded",
                    message=(
                        f"segment {segment.segment_id} needs at least {lower} "
                        f"bytes but signs at most {upper}"
                    ),
                    record_ids=references,
                    segment_ids=(segment.segment_id,),
                )
            )
            return self._pending_interval(segment, _REASON_CONFLICT)

        graph.add_lower(first_node, last_node, lower, origin)
        if upper is not None:
            graph.add_upper(first_node, last_node, upper, origin)
        segment_meta[segment.segment_id] = (key, first_node, last_node)
        return IntervalResult(
            segment_id=segment.segment_id,
            device=segment.device,
            session=segment.session,
            direction=segment.direction,
            first_record=segment.first_record,
            last_record=segment.last_record,
            min_growth=lower,
            max_growth=upper,
            bounded=upper is not None,
            feasible=True,
            reasons=() if upper is not None else (_REASON_UNBOUNDED,),
        )

    def _add_witness(
        self,
        witness: FacilityWitness,
        streams: dict[tuple, list[Reading]],
        positions: dict[str, tuple[tuple, int]],
        graphs: dict[tuple, _StreamGraph],
        missing: set[str],
        conflicts: list[Conflict],
        witness_meta: dict[str, tuple[tuple, int, int]],
    ) -> None:
        references = (witness.start_record, witness.end_record)
        absent = [name for name in references if name not in positions]
        if absent:
            missing.update(absent)
            conflicts.append(
                Conflict(
                    kind="missing-witness-record",
                    message=(
                        f"witness {witness.witness_id} references missing "
                        f"record {absent[0]}"
                    ),
                    record_ids=tuple(absent),
                    witness_ids=(witness.witness_id,),
                )
            )
            return

        key, start_node = positions[witness.start_record]
        endpoint_key, end_node = positions[witness.end_record]
        if key != witness.key or endpoint_key != witness.key:
            conflicts.append(
                Conflict(
                    kind="witness-key-mismatch",
                    message=(
                        f"witness {witness.witness_id} records do not belong to "
                        "its device, session and direction"
                    ),
                    record_ids=references,
                    witness_ids=(witness.witness_id,),
                )
            )
            return

        observations = streams[key]
        if start_node > end_node:
            conflicts.append(
                Conflict(
                    kind="reversed-witness-span",
                    message=(
                        f"witness {witness.witness_id} start record comes after "
                        "its end record"
                    ),
                    record_ids=references,
                    witness_ids=(witness.witness_id,),
                )
            )
            return
        span_break = self._span_generation_break(
            observations, start_node, end_node
        )
        if span_break is not None:
            earlier, later = span_break
            conflicts.append(
                Conflict(
                    kind="generation-change",
                    message=(
                        f"witness {witness.witness_id} spans a session "
                        f"generation change {earlier.generation} -> "
                        f"{later.generation} between {earlier.record_id} "
                        f"and {later.record_id}"
                    ),
                    record_ids=(earlier.record_id, later.record_id),
                    witness_ids=(witness.witness_id,),
                    generations=(earlier.generation, later.generation),
                )
            )
            return

        graph = graphs[key]
        origin = (
            "witness",
            witness.witness_id,
            witness.start_record,
            witness.end_record,
        )
        graph.add_lower(start_node, end_node, witness.lower, origin)
        if witness.upper is not None:
            graph.add_upper(start_node, end_node, witness.upper, origin)
        witness_meta[witness.witness_id] = (key, start_node, end_node)

    def _interval_extremes(
        self,
        graph: _StreamGraph,
        result: IntervalResult,
        first_node: int,
        last_node: int,
        witness_ids: tuple[str, ...],
    ) -> IntervalResult:
        longest = graph.longest_paths(first_node)
        minimum = longest[last_node]
        reverse = graph.longest_paths(last_node)
        if reverse[first_node] is None:
            maximum = None
            bounded = False
            reasons = (_REASON_UNBOUNDED,)
        else:
            maximum = -reverse[first_node]
            bounded = True
            reasons = ()
        return IntervalResult(
            segment_id=result.segment_id,
            device=result.device,
            session=result.session,
            direction=result.direction,
            first_record=result.first_record,
            last_record=result.last_record,
            min_growth=minimum,
            max_growth=maximum,
            bounded=bounded,
            feasible=True,
            reasons=reasons,
            witness_ids=tuple(sorted(witness_ids)),
        )

    def _witness_credentials(
        self,
        witness: FacilityWitness,
        graph: _StreamGraph,
        start_node: int,
        end_node: int,
        segment_meta: dict[str, tuple[tuple, int, int]],
        interval_results: dict[str, IntervalResult],
        stream_segment_ids: tuple[str, ...],
    ) -> list[EndpointCredential]:
        credentials = []
        # For the lower endpoint maximize P_end - P_start via the longest path
        # starting at P_start; for the upper endpoint maximize the reverse.
        endpoints = (
            ("lower", start_node, end_node, 1),
            ("upper", end_node, start_node, -1),
        )
        for endpoint, source, target, sign in endpoints:
            longest = graph.longest_paths(source)
            distance = longest[target]
            if distance is None:
                # An unreachable reverse path means no signed material limits
                # the upper endpoint; the lower endpoint always has a path.
                credentials.append(
                    EndpointCredential(
                        witness_id=witness.witness_id,
                        endpoint=endpoint,
                        value=None,
                        bounded=False,
                        feasible=True,
                        reasons=(_REASON_UNBOUNDED,),
                    )
                )
                continue
            difference = sign * distance
            labels = graph.labels_for_equality(
                start_node, end_node, difference
            )
            assignment = {
                segment_id: labels[last_node] - labels[first_node]
                for segment_id in stream_segment_ids
                for _, first_node, last_node in [
                    segment_meta[segment_id]
                ]
                if interval_results[segment_id].feasible
            }
            evidence = self._tight_evidence(
                witness,
                labels,
                segment_meta,
                interval_results,
                stream_segment_ids,
            )
            credentials.append(
                EndpointCredential(
                    witness_id=witness.witness_id,
                    endpoint=endpoint,
                    value=labels[end_node] - labels[start_node],
                    bounded=True,
                    feasible=True,
                    assignment=assignment,
                    evidence=tuple(evidence),
                )
            )
        return credentials

    def _tight_evidence(
        self,
        witness: FacilityWitness,
        labels: dict[int, int],
        segment_meta: dict[str, tuple[tuple, int, int]],
        interval_results: dict[str, IntervalResult],
        stream_segment_ids: tuple[str, ...],
    ) -> list[str]:
        evidence = [f"witness:{witness.witness_id}"]
        for segment_id in stream_segment_ids:
            result = interval_results[segment_id]
            if not result.feasible:
                continue
            _, first_node, last_node = segment_meta[segment_id]
            value = labels[last_node] - labels[first_node]
            if value == result.min_growth:
                evidence.append(
                    f"segment:{segment_id}:lower:"
                    f"{result.first_record}->{result.last_record}"
                )
            if (
                result.max_growth is not None
                and value == result.max_growth
            ):
                evidence.append(
                    f"segment:{segment_id}:upper:"
                    f"{result.first_record}->{result.last_record}"
                )
        return evidence

    def _cycle_conflict(
        self,
        failure: _InfeasibleStream,
        key: tuple,
    ) -> Conflict:
        segment_ids = []
        witness_ids = []
        record_ids = []
        for kind, identifier, first_record, last_record in failure.origins:
            record_ids.extend((first_record, last_record))
            if kind == "segment":
                segment_ids.append(identifier)
            elif kind == "witness":
                witness_ids.append(identifier)
        device, session, direction = key
        return Conflict(
            kind="no-common-growth",
            message=(
                f"the signed packets and paper witnesses of device {device} "
                f"session {session} direction {direction} contradict each "
                "other; no common feasible growth exists"
            ),
            record_ids=tuple(dict.fromkeys(record_ids)),
            segment_ids=tuple(segment_ids),
            witness_ids=tuple(witness_ids),
            origins=tuple(
                f"{kind}:{identifier}" for kind, identifier, _, _ in failure.origins
            ),
        )

    def _pending_interval(
        self, segment: Segment, reason: str
    ) -> IntervalResult:
        return IntervalResult(
            segment_id=segment.segment_id,
            device=segment.device,
            session=segment.session,
            direction=segment.direction,
            first_record=segment.first_record,
            last_record=segment.last_record,
            min_growth=None,
            max_growth=None,
            bounded=False,
            feasible=False,
            reasons=(reason,),
        )

    def _mark_infeasible(
        self, result: IntervalResult, reason: str
    ) -> IntervalResult:
        return IntervalResult(
            segment_id=result.segment_id,
            device=result.device,
            session=result.session,
            direction=result.direction,
            first_record=result.first_record,
            last_record=result.last_record,
            min_growth=None,
            max_growth=None,
            bounded=False,
            feasible=False,
            reasons=(reason,),
            witness_ids=result.witness_ids,
        )

    def _retransmits_and_breaks(
        self,
        streams: dict[tuple, list[Reading]],
    ) -> tuple[
        tuple[tuple[str, str], ...],
        tuple[tuple[str, str, int, int], ...],
    ]:
        retransmits = []
        breaks = []
        for observations in streams.values():
            for previous, current in zip(observations, observations[1:]):
                if previous.generation != current.generation:
                    breaks.append(
                        (
                            previous.record_id,
                            current.record_id,
                            previous.generation,
                            current.generation,
                        )
                    )
                elif (
                    previous.low == current.low
                    and previous.high == current.high
                    and previous.counter_width == current.counter_width
                ):
                    retransmits.append(
                        (previous.record_id, current.record_id)
                    )
        return tuple(retransmits), tuple(breaks)
