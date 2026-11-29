"""Calibration-aware review of paired anomaly events.

This module provides an entry point to cross-check two anomaly segments
reported by multiple probes against a calibration sheet, before the paired
record is accepted.

Each probe reports anomaly events as time intervals in its own clock (log
time). A calibration sheet bounds the clock offset of every probe relative
to a reference clock, and may also bound the offset difference between any
pair of probes. Reference time equals log time plus offset. A single offset
per probe is used within a shift, i.e. the same calibration assignment must
explain both segments.

A candidate record consists of two segments of a fixed duration (default:
10 minutes), where the second segment starts a fixed time difference (gap)
after the first one. Both segments must lie inside the shift, and every
probe must report anomaly throughout both segments in reference time. All
time intervals follow the half-open convention: the start is included and
the end is excluded. Adjacent intervals without gap can be joined.

All computations are carried out with integer nanoseconds, so a single
feasible start instant is never missed due to rounding or point sampling.

"""

from itertools import product
from typing import Any, Dict, List, Optional, Tuple, Union

import pandas as pd

STATUS_OK = "ok"
"""Status: at least one feasible start of the first segment exists."""

STATUS_CALIBRATION_INFEASIBLE = "calibration_infeasible"
"""Status: the calibration sheet itself admits no offset assignment."""

STATUS_NO_FEASIBLE_START = "no_feasible_start"
"""Status: calibration is consistent, but no start of the first segment
works."""

_ZERO_NODE = 0
_START_NODE = 1

_Event = Union[Tuple[pd.Timestamp, pd.Timestamp], pd.Timestamp]


class _Component:
    """A maximal group of anomaly intervals of one probe that are connected
    (overlapping or exactly adjacent) in log time."""

    __slots__ = ("start_ns", "end_ns", "events")

    def __init__(
        self, start_ns: int, end_ns: int, events: List[_Event]
    ) -> None:
        self.start_ns = start_ns
        self.end_ns = end_ns
        self.events = events


def _timestamp_to_ns(value: Any, name: str) -> int:
    if not isinstance(value, pd.Timestamp):
        raise TypeError(
            "Argument `{}` must be a pandas Timestamp.".format(name)
        )
    return int(value.value)


def _timedelta_to_ns(value: Any, name: str) -> int:
    if not isinstance(value, pd.Timedelta):
        raise TypeError(
            "Argument `{}` must be a pandas Timedelta.".format(name)
        )
    return int(value.value)


def _optional_timedelta_to_ns(value: Any, name: str) -> Optional[int]:
    if value is None:
        return None
    return _timedelta_to_ns(value, name)


def _normalize_events(
    events: Dict[str, List[_Event]],
) -> Dict[str, List[Tuple[int, int, _Event]]]:
    if not isinstance(events, dict):
        raise TypeError("Argument `events` must be a dict.")
    if len(events) == 0:
        raise ValueError("Argument `events` must contain at least one probe.")
    normalized = {}
    for probe, event_list in events.items():
        if not isinstance(probe, str):
            raise TypeError("Every probe name in `events` must be a string.")
        if not isinstance(event_list, list):
            raise TypeError(
                "Event list of probe '{}' must be a list.".format(probe)
            )
        intervals = []
        for event in event_list:
            if isinstance(event, pd.Timestamp):
                intervals.append((int(event.value), int(event.value), event))
            elif (
                isinstance(event, tuple)
                and (len(event) == 2)
                and isinstance(event[0], pd.Timestamp)
                and isinstance(event[1], pd.Timestamp)
            ):
                start_ns = int(event[0].value)
                end_ns = int(event[1].value)
                if start_ns > end_ns:
                    raise ValueError(
                        "Event of probe '{}' starts after it ends.".format(
                            probe
                        )
                    )
                intervals.append((start_ns, end_ns, event))
            else:
                raise TypeError(
                    "Every event of probe '{}' must be a pandas Timestamp, "
                    "or a 2-tuple of Timestamps.".format(probe)
                )
        intervals.sort(key=lambda item: (item[0], item[1]))
        normalized[probe] = intervals
    return normalized


def _build_components(
    intervals: List[Tuple[int, int, _Event]]
) -> List[_Component]:
    components = []  # type: List[_Component]
    for start_ns, end_ns, event in intervals:
        if components and (start_ns <= components[-1].end_ns):
            components[-1].end_ns = max(components[-1].end_ns, end_ns)
            components[-1].events.append(event)
        else:
            components.append(_Component(start_ns, end_ns, [event]))
    return components


def _shortest_paths(
    num_nodes: int, edges: List[Tuple[int, int, int]]
) -> Optional[List[List[Optional[int]]]]:
    """All-pairs shortest paths (Floyd-Warshall) for a system of difference
    constraints.

    Every edge (u, v, w) represents the constraint x[v] - x[u] <= w. Return
    None if the system is infeasible (a negative cycle exists).

    """
    dist = [
        [0 if i == j else None for j in range(num_nodes)]
        for i in range(num_nodes)
    ]  # type: List[List[Optional[int]]]
    for u, v, w in edges:
        current = dist[u][v]
        if (current is None) or (w < current):
            dist[u][v] = w
    for k in range(num_nodes):
        row_k = dist[k]
        for i in range(num_nodes):
            d_ik = dist[i][k]
            if d_ik is None:
                continue
            row_i = dist[i]
            for j in range(num_nodes):
                d_kj = row_k[j]
                if d_kj is None:
                    continue
                candidate = d_ik + d_kj
                d_ij = row_i[j]
                if (d_ij is None) or (candidate < d_ij):
                    row_i[j] = candidate
    for i in range(num_nodes):
        diagonal = dist[i][i]
        if (diagonal is not None) and (diagonal < 0):
            return None
    return dist


def _feasible_solution(
    num_nodes: int, edges: List[Tuple[int, int, int]]
) -> Optional[List[int]]:
    """Find a feasible solution of a system of difference constraints.

    Every edge (u, v, w) represents the constraint x[v] - x[u] <= w. Return
    None if the system is infeasible (a negative cycle exists).

    """
    # Bellman-Ford from a virtual source connected to every node with a
    # zero-weight edge.
    dist = [0] * num_nodes
    for _ in range(num_nodes):
        updated = False
        for u, v, w in edges:
            if dist[v] > dist[u] + w:
                dist[v] = dist[u] + w
                updated = True
        if not updated:
            return dist
    return None


def _start_time_range(
    dist: List[List[Optional[int]]]
) -> Tuple[int, int]:
    """Feasible range of the first segment's start time, as (lower, upper)
    bounds included at both ends, from all-pairs shortest paths."""
    lower = dist[_START_NODE][_ZERO_NODE]
    upper = dist[_ZERO_NODE][_START_NODE]
    if (lower is None) or (upper is None):  # pragma: no cover
        raise RuntimeError("Start time is not bounded by the constraints.")
    return -lower, upper


def _merge_intervals(
    intervals: List[Tuple[int, int]]
) -> List[Tuple[int, int]]:
    """Merge closed integer intervals that overlap or are exactly adjacent."""
    merged = []  # type: List[List[int]]
    for lo, hi in sorted(intervals):
        if merged and (lo <= merged[-1][1] + 1):
            merged[-1][1] = max(merged[-1][1], hi)
        else:
            merged.append([lo, hi])
    return [(lo, hi) for lo, hi in merged]


def _subtract_intervals(
    base: Tuple[int, int], excluded: List[Tuple[int, int]]
) -> List[Tuple[int, int]]:
    """Subtract merged closed integer intervals from a base interval."""
    remaining = []
    current = base[0]
    for lo, hi in excluded:
        if hi < current:
            continue
        if lo > base[1]:
            break
        if lo > current:
            remaining.append((current, lo - 1))
        current = max(current, hi + 1)
        if current > base[1]:
            break
    if current <= base[1]:
        remaining.append((current, base[1]))
    return remaining


class PairedEventReview:
    """Result of reviewing paired anomaly events against a calibration sheet.

    Attributes
    ----------
    status: str
        One of "ok", "calibration_infeasible", or "no_feasible_start".

        - "calibration_infeasible": the calibration sheet itself admits no
          offset assignment;
        - "no_feasible_start": the calibration sheet is consistent, but no
          start time of the first segment works;
        - "ok": at least one feasible start time exists.

    feasible_ranges: list of 2-tuples of pandas Timestamps
        All ranges of the first segment's start time (in reference time)
        for which at least one calibration assignment passes. Both ends of
        every range are included.

    confirmable_ranges: list of 2-tuples of pandas Timestamps
        All ranges of the first segment's start time (in reference time)
        for which every calibration assignment allowed by the sheet passes.
        Both ends of every range are included.

    """

    def __init__(
        self,
        status: str,
        feasible_ranges: List[Tuple[pd.Timestamp, pd.Timestamp]],
        confirmable_ranges: List[Tuple[pd.Timestamp, pd.Timestamp]],
        gap: pd.Timedelta,
        duration: pd.Timedelta,
        combos: Optional[List[Dict[str, Any]]] = None,
        num_nodes: int = 0,
        probe_nodes: Optional[Dict[str, int]] = None,
        event_probes: Optional[List[str]] = None,
    ) -> None:
        self.status = status
        self.feasible_ranges = feasible_ranges
        self.confirmable_ranges = confirmable_ranges
        self.gap = gap
        self.duration = duration
        self._combos = combos if combos is not None else []
        self._num_nodes = num_nodes
        self._probe_nodes = probe_nodes if probe_nodes is not None else {}
        self._event_probes = (
            event_probes if event_probes is not None else []
        )
        self._gap_ns = int(gap.value)
        self._duration_ns = int(duration.value)

    def __repr__(self) -> str:
        return (
            "PairedEventReview(status={!r}, feasible_ranges={!r}, "
            "confirmable_ranges={!r})"
        ).format(self.status, self.feasible_ranges, self.confirmable_ranges)

    def witness(self, start: pd.Timestamp) -> Dict[str, Any]:
        """Provide a concrete certificate for a feasible start time.

        Parameters
        ----------
        start: pandas Timestamp
            A start time of the first segment (in reference time) that
            belongs to one of the feasible ranges.

        Returns
        -------
        dict
            A certificate with the following keys:

            - "start": the given start time of the first segment;
            - "offsets": a dict mapping every probe to a pandas Timedelta,
              a concrete offset assignment that satisfies the calibration
              sheet and covers both segments;
            - "segments": a list of two dicts (one per segment), each with
              keys "start" and "end" (the segment window in reference time,
              end exclusive) and "events" (a dict mapping every probe to
              the original events, in log time, that jointly cover this
              segment).

        Raises
        ------
        ValueError
            If `start` is not a feasible start time.

        """
        start_ns = _timestamp_to_ns(start, "start")
        for combo in self._combos:
            if combo["lo"] <= start_ns <= combo["hi"]:
                edges = combo["edges"] + [
                    (_ZERO_NODE, _START_NODE, start_ns),
                    (_START_NODE, _ZERO_NODE, -start_ns),
                ]
                solution = _feasible_solution(self._num_nodes, edges)
                if solution is None:  # pragma: no cover - cannot happen
                    continue
                zero = solution[_ZERO_NODE]
                offsets = {
                    probe: pd.Timedelta(solution[node] - zero)
                    for probe, node in self._probe_nodes.items()
                }
                segments = []
                for segment_index, delta in enumerate(
                    (0, self._gap_ns)
                ):
                    segment_start_ns = start_ns + delta
                    segments.append(
                        {
                            "start": pd.Timestamp(segment_start_ns),
                            "end": pd.Timestamp(
                                segment_start_ns + self._duration_ns
                            ),
                            "events": {
                                probe: list(
                                    combo["choices"][probe][segment_index]
                                    .events
                                )
                                for probe in self._event_probes
                            },
                        }
                    )
                return {
                    "start": start,
                    "offsets": offsets,
                    "segments": segments,
                }
        raise ValueError(
            "The given start time is not feasible: it does not belong to "
            "any feasible range."
        )


def review_paired_events(
    events: Dict[str, List[_Event]],
    shift: Tuple[pd.Timestamp, pd.Timestamp],
    gap: pd.Timedelta,
    calibration: Dict[str, Any],
    duration: pd.Timedelta = pd.Timedelta(minutes=10),
) -> PairedEventReview:
    """Review paired anomaly events of multiple probes against a calibration
    sheet.

    Parameters
    ----------
    events: dict
        Anomaly events of every probe, as a dict mapping a probe name to a
        list of events. Every event is a 2-tuple of pandas Timestamps
        representing a time interval in the probe's own clock (log time),
        or a single pandas Timestamp representing an instantaneous event.
        Intervals follow the half-open convention: the start is included
        and the end is excluded. Adjacent intervals without gap are joined
        before coverage is checked.

    shift: 2-tuple of pandas Timestamps
        Time window of the shift, as (start, end) with end excluded. Both
        segments must lie inside this window in reference time.

    gap: pandas Timedelta
        Difference between the start times of the two segments: the second
        segment starts `gap` after the first one (in reference time).

    calibration: dict
        Calibration sheet, as a dict with two optional keys:

        - "offsets": a dict mapping a probe name to a 2-tuple
          (lower, upper) of pandas Timedelta, the bounds of the probe's
          clock offset relative to the reference clock. Either bound may
          be None (unbounded). A probe not mentioned here is assumed
          synchronized with the reference clock (offset exactly zero);
        - "offset_diffs": a list of 4-tuples (probe1, probe2, lower,
          upper) bounding the offset difference
          (offset of probe1) - (offset of probe2) within [lower, upper],
          where lower and upper are pandas Timedelta or None.

        Reference time equals log time plus offset. A single offset per
        probe is used within the shift: the same assignment must explain
        both segments.

    duration: pandas Timedelta, optional
        Duration of every segment. A segment starting at time t covers
        [t, t + duration). Default: 10 minutes.

    Returns
    -------
    PairedEventReview
        Review result. Its attribute `status` distinguishes an inconsistent
        calibration sheet ("calibration_infeasible") from a consistent
        sheet under which no paired start time exists ("no_feasible_start").
        Attributes `feasible_ranges` and `confirmable_ranges` list all
        start times of the first segment for which at least one,
        respectively every, calibration assignment passes. Method `witness`
        provides a concrete offset assignment and the original events for a
        given feasible start time.

    """
    normalized_events = _normalize_events(events)
    components = {
        probe: _build_components(intervals)
        for probe, intervals in normalized_events.items()
    }

    if (
        not isinstance(shift, tuple)
        or (len(shift) != 2)
        or not isinstance(shift[0], pd.Timestamp)
        or not isinstance(shift[1], pd.Timestamp)
    ):
        raise TypeError(
            "Argument `shift` must be a 2-tuple of pandas Timestamps."
        )
    shift_start_ns = int(shift[0].value)
    shift_end_ns = int(shift[1].value)
    if shift_start_ns >= shift_end_ns:
        raise ValueError("Argument `shift` must start before it ends.")

    gap_ns = _timedelta_to_ns(gap, "gap")
    duration_ns = _timedelta_to_ns(duration, "duration")
    if duration_ns <= 0:
        raise ValueError("Argument `duration` must be positive.")

    if not isinstance(calibration, dict):
        raise TypeError("Argument `calibration` must be a dict.")
    unknown_keys = set(calibration.keys()) - {"offsets", "offset_diffs"}
    if unknown_keys:
        raise ValueError(
            "Argument `calibration` contains unknown keys: {}.".format(
                sorted(unknown_keys)
            )
        )
    offset_bounds = calibration.get("offsets", {})
    if not isinstance(offset_bounds, dict):
        raise TypeError('Calibration entry "offsets" must be a dict.')
    parsed_offset_bounds = (
        {}
    )  # type: Dict[str, Tuple[Optional[int], Optional[int]]]
    for probe, bounds in offset_bounds.items():
        if not isinstance(probe, str):
            raise TypeError(
                'Every probe name in calibration "offsets" must be a '
                "string."
            )
        if (
            not isinstance(bounds, tuple)
            or (len(bounds) != 2)
        ):
            raise TypeError(
                'Calibration "offsets" of probe {!r} must be a 2-tuple '
                "(lower, upper).".format(probe)
            )
        parsed_offset_bounds[probe] = (
            _optional_timedelta_to_ns(
                bounds[0], 'offset lower bound of probe "{}"'.format(probe)
            ),
            _optional_timedelta_to_ns(
                bounds[1], 'offset upper bound of probe "{}"'.format(probe)
            ),
        )
    offset_diffs = calibration.get("offset_diffs", [])
    if not isinstance(offset_diffs, list):
        raise TypeError('Calibration entry "offset_diffs" must be a list.')
    parsed_offset_diffs = (
        []
    )  # type: List[Tuple[str, str, Optional[int], Optional[int]]]
    for item in offset_diffs:
        if (
            not isinstance(item, tuple)
            or (len(item) != 4)
            or not isinstance(item[0], str)
            or not isinstance(item[1], str)
        ):
            raise TypeError(
                'Every entry of calibration "offset_diffs" must be a '
                "4-tuple (probe1, probe2, lower, upper)."
            )
        parsed_offset_diffs.append(
            (
                item[0],
                item[1],
                _optional_timedelta_to_ns(
                    item[2],
                    'offset difference lower bound of "{}"-"{}"'.format(
                        item[0], item[1]
                    ),
                ),
                _optional_timedelta_to_ns(
                    item[3],
                    'offset difference upper bound of "{}"-"{}"'.format(
                        item[0], item[1]
                    ),
                ),
            )
        )

    probes = sorted(
        set(normalized_events.keys())
        | set(parsed_offset_bounds.keys())
        | {probe for item in parsed_offset_diffs for probe in item[:2]}
    )
    probe_nodes = {probe: 2 + i for i, probe in enumerate(probes)}
    num_nodes = 2 + len(probes)

    # Calibration constraints only (used to check the sheet itself).
    calibration_edges = []  # type: List[Tuple[int, int, int]]
    for probe, (lower, upper) in parsed_offset_bounds.items():
        node = probe_nodes[probe]
        if lower is not None:
            calibration_edges.append((node, _ZERO_NODE, -lower))
        if upper is not None:
            calibration_edges.append((_ZERO_NODE, node, upper))
    for probe in normalized_events:
        if probe not in parsed_offset_bounds:
            # A probe absent from the sheet is synchronized with the
            # reference clock.
            node = probe_nodes[probe]
            calibration_edges.append((node, _ZERO_NODE, 0))
            calibration_edges.append((_ZERO_NODE, node, 0))
    for probe1, probe2, lower, upper in parsed_offset_diffs:
        node1 = probe_nodes[probe1]
        node2 = probe_nodes[probe2]
        if lower is not None:
            calibration_edges.append((node1, node2, -lower))
        if upper is not None:
            calibration_edges.append((node2, node1, upper))

    if _shortest_paths(num_nodes, calibration_edges) is None:
        return PairedEventReview(
            status=STATUS_CALIBRATION_INFEASIBLE,
            feasible_ranges=[],
            confirmable_ranges=[],
            gap=gap,
            duration=duration,
        )

    # Both segments must lie inside the shift.
    shift_lo = max(shift_start_ns, shift_start_ns - gap_ns)
    shift_hi = min(
        shift_end_ns - duration_ns, shift_end_ns - gap_ns - duration_ns
    )
    shift_edges = [
        (_START_NODE, _ZERO_NODE, -shift_lo),
        (_ZERO_NODE, _START_NODE, shift_hi),
    ]
    base_edges = calibration_edges + shift_edges

    event_probes = sorted(normalized_events.keys())
    deltas = (0, gap_ns)

    def coverage_edges(
        probe: str, component: _Component, delta: int
    ) -> List[Tuple[int, int, int]]:
        node = probe_nodes[probe]
        return [
            # offset >= start + delta + duration - component.end
            (node, _START_NODE, component.end_ns - delta - duration_ns),
            # offset <= start + delta - component.start
            (_START_NODE, node, delta - component.start_ns),
        ]

    # Feasible starts: enumerate every choice of one covering component per
    # probe and per segment, and solve the resulting difference constraints.
    combos = []
    feasible_intervals = []  # type: List[Tuple[int, int]]
    choice_lists = [
        [(comp1, comp2) for comp1 in components[probe] for comp2 in
         components[probe]]
        for probe in event_probes
    ]
    if all(choice_lists):
        for combination in product(*choice_lists):
            edges = list(base_edges)
            choices = {}
            for probe, (comp1, comp2) in zip(event_probes, combination):
                edges.extend(coverage_edges(probe, comp1, deltas[0]))
                edges.extend(coverage_edges(probe, comp2, deltas[1]))
                choices[probe] = (comp1, comp2)
            dist = _shortest_paths(num_nodes, edges)
            if dist is None:
                continue
            lo, hi = _start_time_range(dist)
            feasible_intervals.append((lo, hi))
            combos.append(
                {"lo": lo, "hi": hi, "edges": edges, "choices": choices}
            )
    feasible_intervals = _merge_intervals(feasible_intervals)

    # Confirmable starts: a start is NOT confirmable if some calibration
    # assignment leaves a segment of some probe uncovered. For a given
    # probe and segment, coverage depends on (offset - start) only, through
    # a fixed union of closed intervals; its complement is a fixed union of
    # open rays and open intervals, each of which is a difference
    # constraint.
    bad_intervals = []  # type: List[Tuple[int, int]]
    for probe in event_probes:
        node = probe_nodes[probe]
        for delta in deltas:
            covered = _merge_intervals(
                [
                    (
                        delta + duration_ns - component.end_ns,
                        delta - component.start_ns,
                    )
                    for component in components[probe]
                    if component.end_ns - component.start_ns >= duration_ns
                ]
            )
            pieces = []  # type: List[List[Tuple[int, int, int]]]
            if not covered:
                pieces.append([])
            else:
                # offset - start <= covered[0][0] - 1
                pieces.append(
                    [(_START_NODE, node, covered[0][0] - 1)]
                )
                # offset - start >= covered[-1][1] + 1
                pieces.append(
                    [(node, _START_NODE, -covered[-1][1] - 1)]
                )
                for (_, hi), (lo2, _) in zip(covered, covered[1:]):
                    # hi < offset - start < lo2
                    pieces.append(
                        [
                            (node, _START_NODE, -(hi + 1)),
                            (_START_NODE, node, lo2 - 1),
                        ]
                    )
            for piece in pieces:
                dist = _shortest_paths(num_nodes, base_edges + piece)
                if dist is None:
                    continue
                bad_intervals.append(_start_time_range(dist))
    bad_intervals = _merge_intervals(bad_intervals)
    if shift_lo <= shift_hi:
        confirmable_intervals = _subtract_intervals(
            (shift_lo, shift_hi), bad_intervals
        )
    else:
        confirmable_intervals = []

    if not feasible_intervals:
        status = STATUS_NO_FEASIBLE_START
    else:
        status = STATUS_OK

    return PairedEventReview(
        status=status,
        feasible_ranges=[
            (pd.Timestamp(lo), pd.Timestamp(hi))
            for lo, hi in feasible_intervals
        ],
        confirmable_ranges=[
            (pd.Timestamp(lo), pd.Timestamp(hi))
            for lo, hi in confirmable_intervals
        ],
        gap=gap,
        duration=duration,
        combos=combos,
        num_nodes=num_nodes,
        probe_nodes=probe_nodes,
        event_probes=event_probes,
    )
