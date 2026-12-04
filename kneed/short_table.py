"""Minimal short-table selection for reproducible knee detections.

The full measured table may be much larger than the table that can be deployed
on site.  This module selects a smallest subset of the measured points such
that every receiver reproduces its previously confirmed result when the subset
is passed through :class:`kneed.knee_locator.KneeLocator` with the original
settings.

All receivers use ``curve="concave"``, ``direction="increasing"``,
``interp_method="interp1d"`` and ``online=False``.  Their sensitivity ``S`` is
never changed, and the selected points keep their original ``x`` and ``y``
values.
"""

from dataclasses import dataclass
from typing import Any, Hashable

import numpy as np

from .knee_locator import KneeLocator

AUTO_EXPECTED = object()
"""Sentinel meaning "use the result of the full original table"."""

STATION_KWARGS = {
    "curve": "concave",
    "direction": "increasing",
    "interp_method": "interp1d",
    "online": False,
}


class ShortTableError(ValueError):
    """Raised when the input table or point classification is invalid."""


@dataclass(frozen=True)
class Station:
    """A receiver and the result it must reproduce.

    Parameters
    ----------
    S : float
        Sensitivity passed unchanged to ``KneeLocator``.
    expected : hashable, None, or AUTO_EXPECTED, default AUTO_EXPECTED
        Original id of the confirmed knee, ``None`` for a confirmed no-knee
        result, or :data:`AUTO_EXPECTED` to derive the expectation by running
        the full original table.
    """

    S: float
    expected: Any = AUTO_EXPECTED


@dataclass(frozen=True)
class StationComparison:
    """Expected and actual result for one receiver."""

    S: float
    expected_id: Any
    expected_x: float | None
    actual_id: Any
    actual_x: float | None
    passed: bool
    expectation_source: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "S": float(self.S),
            "expected_id": _plain(self.expected_id),
            "expected_x": _plain(self.expected_x),
            "actual_id": _plain(self.actual_id),
            "actual_x": _plain(self.actual_x),
            "passed": bool(self.passed),
            "expectation_source": self.expectation_source,
        }


@dataclass(frozen=True)
class ShortTableResult:
    """Result of :func:`select_short_table`."""

    status: str
    solvable: bool
    minimum_points: int | None
    selected_ids: tuple[Any, ...] | None
    selected_positions: tuple[int, ...] | None
    capacity: int | None
    fits_capacity: bool | None
    stations: tuple[StationComparison, ...]
    search: dict[str, Any]
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "solvable": bool(self.solvable),
            "minimum_points": self.minimum_points,
            "selected_ids": _plain(self.selected_ids),
            "selected_positions": _plain(self.selected_positions),
            "capacity": self.capacity,
            "fits_capacity": self.fits_capacity,
            "stations": [station.to_dict() for station in self.stations],
            "search": _plain(self.search),
            "message": self.message,
        }


def _plain(value: Any) -> Any:
    if isinstance(value, np.generic):
        return value.item()
    if isinstance(value, np.ndarray):
        return value.tolist()
    if isinstance(value, tuple):
        return [_plain(item) for item in value]
    if isinstance(value, list):
        return [_plain(item) for item in value]
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    return value


def _coerce_station(raw: Any) -> Station:
    if isinstance(raw, Station):
        return raw
    if isinstance(raw, dict):
        if "S" not in raw:
            raise ShortTableError("station mapping needs an 'S' key")
        expected = raw["expected"] if "expected" in raw else AUTO_EXPECTED
        return Station(float(raw["S"]), expected)
    if isinstance(raw, (int, float, np.integer, np.floating)):
        return Station(float(raw))
    if isinstance(raw, (tuple, list)):
        if len(raw) == 1:
            return Station(float(raw[0]))
        if len(raw) == 2:
            return Station(float(raw[0]), raw[1])
    raise ShortTableError("stations must be S values, Station objects, mappings, or pairs")


def _validate_inputs(
    x: Any, y: Any, ids: Any
) -> tuple[np.ndarray, np.ndarray, tuple[Hashable, ...]]:
    x_arr = np.asarray(x, dtype=float)
    y_arr = np.asarray(y, dtype=float)
    if x_arr.ndim != 1 or y_arr.ndim != 1:
        raise ShortTableError("x and y must be one-dimensional")
    if len(x_arr) != len(y_arr):
        raise ShortTableError("x and y must be the same length")
    if len(x_arr) < 2:
        raise ShortTableError("at least two points are required")
    if not np.all(np.isfinite(x_arr)) or not np.all(np.isfinite(y_arr)):
        raise ShortTableError("x and y must be finite")
    if not np.all(np.diff(x_arr) > 0):
        raise ShortTableError("x must be strictly increasing")
    if not np.all(np.diff(y_arr) >= 0):
        raise ShortTableError("y must be non-decreasing")
    if y_arr[0] == y_arr[-1]:
        raise ShortTableError("the first and last y values must differ")

    if ids is None:
        id_tuple: tuple[Hashable, ...] = tuple(range(len(x_arr)))
    else:
        id_tuple = tuple(ids)
        if len(id_tuple) != len(x_arr):
            raise ShortTableError("ids must have the same length as x and y")
    if len(set(id_tuple)) != len(id_tuple):
        raise ShortTableError("ids must be unique")
    for point_id in id_tuple:
        if not isinstance(point_id, Hashable):
            raise ShortTableError("ids must be hashable")
    return x_arr, y_arr, id_tuple


def _positions_from_ids(
    values: Any,
    id_to_position: dict[Hashable, int],
    x_arr: np.ndarray,
    argument: str,
) -> set[int]:
    if values is None:
        return set()
    positions: set[int] = set()
    for value in values:
        if isinstance(value, Hashable) and value in id_to_position:
            position = id_to_position[value]
        else:
            matches = np.flatnonzero(x_arr == value)
            if matches.size != 1:
                raise ShortTableError(
                    f"{argument} value {value!r} is neither an original id nor an original x"
                )
            position = int(matches[0])
        positions.add(position)
    return positions


def _full_table_expectation(
    x_arr: np.ndarray,
    y_arr: np.ndarray,
    ids: tuple[Hashable, ...],
    sensitivity: float,
) -> tuple[Any, float | None]:
    locator = KneeLocator(x_arr, y_arr, S=sensitivity, **STATION_KWARGS)
    if locator.knee is None:
        return None, None
    matches = np.flatnonzero(x_arr == locator.knee)
    if matches.size != 1:
        raise ShortTableError("the full table produced a knee outside its own x values")
    position = int(matches[0])
    return ids[position], float(x_arr[position])


def _resolve_stations(
    raw_stations: Any,
    x_arr: np.ndarray,
    y_arr: np.ndarray,
    ids: tuple[Hashable, ...],
    id_to_position: dict[Hashable, int],
) -> list[dict[str, Any]]:
    resolved: list[dict[str, Any]] = []
    for raw in raw_stations:
        station = _coerce_station(raw)
        if station.expected is AUTO_EXPECTED:
            expected_id, expected_x = _full_table_expectation(
                x_arr, y_arr, ids, station.S
            )
            source = "full_table"
        else:
            expected_id = station.expected
            expected_x = None
            source = "provided"
            if expected_id is not None:
                if isinstance(expected_id, Hashable) and expected_id in id_to_position:
                    expected_x = float(x_arr[id_to_position[expected_id]])
                else:
                    matches = np.flatnonzero(x_arr == expected_id)
                    if matches.size == 1:
                        expected_x = float(x_arr[int(matches[0])])
                        expected_id = ids[int(matches[0])]
                if expected_x is None:
                    raise ShortTableError(
                        f"station S={station.S} expects unknown original point {expected_id!r}"
                    )
        resolved.append(
            {
                "S": float(station.S),
                "expected_id": expected_id,
                "expected_x": expected_x,
                "source": source,
            }
        )
    return resolved


def _expected_position(
    expected_id: Any, id_to_position: dict[Hashable, int], x_arr: np.ndarray
) -> int | None:
    if expected_id is None:
        return None
    if isinstance(expected_id, Hashable) and expected_id in id_to_position:
        return id_to_position[expected_id]
    matches = np.flatnonzero(x_arr == expected_id)
    if matches.size != 1:
        raise ShortTableError(f"unknown expected original point {expected_id!r}")
    return int(matches[0])


def _detection_state(x_arr: np.ndarray, y_arr: np.ndarray) -> np.ndarray:
    x_normalized = (x_arr - x_arr.min()) / (x_arr.max() - x_arr.min())
    y_normalized = (y_arr - y_arr.min()) / (y_arr.max() - y_arr.min())
    return y_normalized - x_normalized


def _better_mask(candidate_mask: int, incumbent_mask: int) -> bool:
    if candidate_mask == incumbent_mask:
        return False
    differing = candidate_mask ^ incumbent_mask
    lowest = differing & -differing
    return bool(candidate_mask & lowest)


def _solve_for_count(
    d: np.ndarray,
    anchors: tuple[int, ...],
    candidates: tuple[int, ...],
    forced_candidates: frozenset[int],
    expected_positions: tuple[int | None, ...],
    sensitivities: tuple[float, ...],
    total_points: int,
) -> tuple[int | None, int]:
    anchor_set = set(anchors)
    candidate_set = set(candidates)
    allowed = tuple(sorted(anchor_set | candidate_set))
    candidate_rank = {position: rank for rank, position in enumerate(candidates)}
    optional_count = total_points - len(anchors)
    if optional_count < 0 or optional_count > len(candidates):
        return None, 0

    remaining_candidates = [0] * (len(allowed) + 1)
    for index in range(len(allowed) - 1, -1, -1):
        remaining_candidates[index] = remaining_candidates[index + 1] + (
            1 if allowed[index] in candidate_set else 0
        )

    station_count = len(sensitivities)
    explicit_mask = sum(
        1 << index
        for index, target in enumerate(expected_positions)
        if target is not None
    )
    empty_mask = sum(
        1 << index
        for index, target in enumerate(expected_positions)
        if target is None
    )
    offset = [sensitivity / float(total_points - 1) for sensitivity in sensitivities]

    initial_state = (-1, allowed[0], False, -1, 0)
    states: dict[tuple[int, ...], int] = {(0,) + initial_state: 0}
    peak_states = 1
    final_position = allowed[-1]

    for order_index, position in enumerate(allowed):
        if order_index == 0:
            continue
        is_candidate = position in candidate_set
        remaining_after = remaining_candidates[order_index]

        new_states: dict[tuple[int, ...], int] = {}
        for key, candidate_mask in states.items():
            selected_count = key[0]
            p2, last, active, lastmax, done = key[1:]
            if selected_count + remaining_after < optional_count:
                continue

            if position in forced_candidates or not is_candidate:
                take_choices = (True,)
            elif selected_count < optional_count:
                take_choices = (True, False)
            else:
                take_choices = (False,)

            for take_point in take_choices:
                if not take_point:
                    old_mask = new_states.get(key)
                    if old_mask is None or _better_mask(candidate_mask, old_mask):
                        new_states[key] = candidate_mask
                    continue

                new_count = selected_count + (1 if is_candidate else 0)
                if new_count > optional_count:
                    continue

                dl = d[last]
                di = d[position]
                if p2 == -1:
                    local_max = dl >= di
                    local_min = dl <= di
                else:
                    dp2 = d[p2]
                    local_max = dl >= dp2 and dl >= di
                    local_min = dl <= dp2 and dl <= di

                new_active = active
                new_lastmax = lastmax
                if lastmax == -1:
                    if local_max:
                        new_active = True
                        new_lastmax = last
                    if local_min:
                        new_active = False
                else:
                    if local_max:
                        new_active = True
                        new_lastmax = last
                    if local_min:
                        new_active = False

                new_done = done
                dead = False
                if new_active:
                    threshold_base = d[new_lastmax]
                    for station_index in range(station_count):
                        bit = 1 << station_index
                        if new_done & bit:
                            continue
                        if di < threshold_base - offset[station_index]:
                            target = expected_positions[station_index]
                            if target is None or target != new_lastmax:
                                dead = True
                                break
                            new_done |= bit
                if dead:
                    continue

                state = (
                    new_count,
                    last,
                    position,
                    new_active,
                    new_lastmax,
                    new_done,
                )
                merged_mask = candidate_mask
                if is_candidate:
                    merged_mask |= 1 << candidate_rank[position]
                old_mask = new_states.get(state)
                if old_mask is None or _better_mask(merged_mask, old_mask):
                    new_states[state] = merged_mask

        states = new_states
        peak_states = max(peak_states, len(states))
        if not states:
            return None, peak_states

    best_mask: int | None = None
    for key, candidate_mask in states.items():
        selected_count, p2, last, active, lastmax, done = key
        if selected_count != optional_count or last != final_position:
            continue
        if done & explicit_mask != explicit_mask:
            continue
        if done & empty_mask:
            continue
        if best_mask is None or _better_mask(candidate_mask, best_mask):
            best_mask = candidate_mask
    return best_mask, peak_states


def _selected_positions(
    candidates: tuple[int, ...], candidate_mask: int, anchors: tuple[int, ...]
) -> tuple[int, ...]:
    chosen = {
        candidates[rank]
        for rank in range(len(candidates))
        if (candidate_mask >> rank) & 1
    }
    return tuple(sorted(set(anchors) | chosen))


def _compare_stations(
    x_arr: np.ndarray,
    y_arr: np.ndarray,
    ids: tuple[Hashable, ...],
    positions: tuple[int, ...],
    resolved_stations: list[dict[str, Any]],
) -> tuple[StationComparison, ...]:
    selected_x = x_arr[list(positions)]
    selected_y = y_arr[list(positions)]
    comparisons: list[StationComparison] = []
    for station in resolved_stations:
        locator = KneeLocator(
            selected_x, selected_y, S=station["S"], **STATION_KWARGS
        )
        if locator.knee is None:
            actual_id = None
            actual_x = None
        else:
            matches = np.flatnonzero(selected_x == locator.knee)
            if matches.size != 1:
                raise ShortTableError(
                    "the short table produced a knee outside its x values"
                )
            actual_id = ids[positions[int(matches[0])]]
            actual_x = float(locator.knee)
        comparisons.append(
            StationComparison(
                S=float(station["S"]),
                expected_id=station["expected_id"],
                expected_x=station["expected_x"],
                actual_id=actual_id,
                actual_x=actual_x,
                passed=station["expected_id"] == actual_id,
                expectation_source=station["source"],
            )
        )
    return tuple(comparisons)


def _classify_points(
    x_arr: np.ndarray,
    ids: tuple[Hashable, ...],
    anchors: Any,
    candidates: Any,
    id_to_position: dict[Hashable, int],
) -> tuple[tuple[int, ...], tuple[int, ...]]:
    anchor_positions = {0, len(x_arr) - 1}
    anchor_positions |= _positions_from_ids(anchors, id_to_position, x_arr, "anchors")
    if candidates is None:
        candidate_positions = set(range(len(x_arr))) - anchor_positions
    else:
        candidate_positions = _positions_from_ids(
            candidates, id_to_position, x_arr, "candidates"
        )
        candidate_positions -= anchor_positions
    return tuple(sorted(anchor_positions)), tuple(sorted(candidate_positions))


def select_short_table_from_points(
    points,
    stations,
    *,
    capacity=None,
    cross_check=False,
):
    """Select a minimal short table from point records.

    Each point record is a mapping with ``x``, ``y``, and ``id`` keys, plus an
    optional ``role`` of ``"anchor"`` or ``"candidate"``.  Points without a
    role are forbidden from the short table unless no candidate list is given,
    in which case every non-anchor point is selectable.  This is a convenient
    input form for measured sweeps where the original occurrence ids matter.
    """

    points = list(points)
    if not points:
        raise ShortTableError("at least two point records are required")
    x = [point["x"] for point in points]
    y = [point["y"] for point in points]
    ids = [point["id"] for point in points]
    anchors = []
    candidates = []
    seen_role = False
    for point in points:
        role = point.get("role")
        if role == "anchor":
            anchors.append(point["id"])
            seen_role = True
        elif role == "candidate":
            candidates.append(point["id"])
            seen_role = True
        elif role is not None:
            raise ShortTableError("point role must be 'anchor' or 'candidate'")
    candidate_list = candidates if seen_role else None
    return select_short_table(
        x,
        y,
        stations,
        anchors=anchors,
        candidates=candidate_list,
        ids=ids,
        capacity=capacity,
        cross_check=cross_check,
    )


def _exhaustive_minimum(
    x_arr: np.ndarray,
    y_arr: np.ndarray,
    ids: tuple[Hashable, ...],
    anchors: tuple[int, ...],
    candidates: tuple[int, ...],
    resolved_stations: list[dict[str, Any]],
) -> tuple[int, tuple[int, ...]] | None:
    import itertools

    anchor_set = set(anchors)
    for total_points in range(
        max(2, len(anchors)), len(anchors) + len(candidates) + 1
    ):
        need = total_points - len(anchors)
        for chosen in itertools.combinations(range(len(candidates)), need):
            positions = tuple(
                sorted(anchor_set | {candidates[index] for index in chosen})
            )
            comparisons = _compare_stations(
                x_arr, y_arr, ids, positions, resolved_stations
            )
            if all(comparison.passed for comparison in comparisons):
                return total_points, positions
    return None


def select_short_table(
    x: Any,
    y: Any,
    stations: Any,
    *,
    anchors: Any = None,
    candidates: Any = None,
    ids: Any = None,
    capacity: int | None = None,
    cross_check: bool = False,
) -> ShortTableResult:
    """Select a globally minimal short table reproducible by every receiver.

    Parameters
    ----------
    x, y : array-like
        Full measured table.  ``x`` must be strictly increasing.  ``y`` must be
        non-decreasing with different first and last values.
    stations : iterable
        Receivers.  Each item may be an ``S`` number, a :class:`Station`, a
        mapping with ``S`` and optional ``expected``, or an ``(S, expected)``
        pair.  ``expected`` is an original id, ``None`` for a confirmed empty
        result, or omitted to derive it from the full table.
    anchors : iterable, optional
        Original ids (or original x values) that must be retained.  The first
        and last points are always anchors.
    candidates : iterable, optional
        Original ids (or original x values) that may be retained or deleted.
        If omitted, every non-anchor point may be retained.  If supplied,
        other non-anchor points are forbidden from the short table.
    ids : iterable, optional
        Original occurrence ids, one per measured point.  Defaults to
        positions.
    capacity : int, optional
        On-site point capacity.  If the true minimum is larger, the minimum
        table and its passing witness are still returned with status
        ``"capacity_exceeded"``; no drifting substitute table is invented.
    cross_check : bool, default False
        Exhaustively enumerate candidate sets when there are at most 18
        candidates and compare the result with the dynamic-programming
        optimum.

    Returns
    -------
    ShortTableResult
    """

    if capacity is not None and capacity < 0:
        raise ShortTableError("capacity must be non-negative")

    x_arr, y_arr, id_tuple = _validate_inputs(x, y, ids)
    id_to_position = {point_id: position for position, point_id in enumerate(id_tuple)}
    resolved_stations = _resolve_stations(
        stations, x_arr, y_arr, id_tuple, id_to_position
    )
    if not resolved_stations:
        raise ShortTableError("at least one receiver station is required")

    expected_positions: list[int | None] = []
    for station in resolved_stations:
        position = _expected_position(station["expected_id"], id_to_position, x_arr)
        if position is not None and position == len(x_arr) - 1:
            raise ShortTableError(
                f"station S={station['S']} expects the final point, which "
                "offline concave increasing detection cannot return"
            )
        expected_positions.append(position)

    anchor_positions, candidate_positions = _classify_points(
        x_arr, id_tuple, anchors, candidates, id_to_position
    )
    anchor_set = set(anchor_positions)
    candidate_set = set(candidate_positions)
    forced_candidates = {
        position
        for position in expected_positions
        if position is not None and position not in anchor_set
    }
    forbidden_targets = [
        position
        for position in expected_positions
        if position is not None
        and position not in anchor_set
        and position not in candidate_set
    ]
    if forbidden_targets:
        target_text = ", ".join(str(id_tuple[pos]) for pos in forbidden_targets)
        return ShortTableResult(
            status="unsatisfiable",
            solvable=False,
            minimum_points=None,
            selected_ids=None,
            selected_positions=None,
            capacity=capacity,
            fits_capacity=False if capacity is not None else None,
            stations=(),
            search={
                "algorithm": "exact_state_dynamic_programming",
                "exact": True,
                "subsets_enumerated": False,
                "forbidden_expected_targets": target_text,
            },
            message=(
                "no short table can reproduce the confirmed result because "
                "the expected target is neither an anchor nor a selectable point"
            ),
        )

    d = _detection_state(x_arr, y_arr)
    point_count = len(x_arr)
    sensitivities = tuple(float(station["S"]) for station in resolved_stations)
    lower_bound = len(anchor_positions) + len(forced_candidates)
    upper_bound = len(anchor_positions) + len(candidate_positions)

    minimum_mask: int | None = None
    minimum_count: int | None = None
    state_peak = 0
    attempted: list[int] = []
    for total_points in range(max(2, lower_bound), upper_bound + 1):
        attempted.append(total_points)
        mask, peak = _solve_for_count(
            d,
            anchor_positions,
            candidate_positions,
            frozenset(forced_candidates),
            tuple(expected_positions),
            sensitivities,
            total_points,
        )
        state_peak = max(state_peak, peak)
        if mask is not None:
            minimum_mask = mask
            minimum_count = total_points
            break

    search_metadata: dict[str, Any] = {
        "algorithm": "exact_state_dynamic_programming",
        "exact": True,
        "subsets_enumerated": False,
        "anchor_points": len(anchor_positions),
        "candidate_points": len(candidate_positions),
        "forbidden_points": point_count - len(anchor_positions) - len(candidate_positions),
        "forced_candidate_points": len(forced_candidates),
        "state_peak": state_peak,
        "sizes_attempted": attempted,
    }

    if minimum_mask is None:
        return ShortTableResult(
            status="unsatisfiable",
            solvable=False,
            minimum_points=None,
            selected_ids=None,
            selected_positions=None,
            capacity=capacity,
            fits_capacity=False if capacity is not None else None,
            stations=(),
            search=search_metadata,
            message=(
                "no subset of the anchors and selectable points reproduces all "
                "confirmed results"
            ),
        )

    selected = _selected_positions(candidate_positions, minimum_mask, anchor_positions)
    comparisons = _compare_stations(x_arr, y_arr, id_tuple, selected, resolved_stations)
    if not all(comparison.passed for comparison in comparisons):
        raise AssertionError(
            "internal search result failed the library-level verification; "
            "this indicates a numerical threshold edge case"
        )

    fits_capacity = True if capacity is None else minimum_count <= capacity
    status = "ok" if fits_capacity else "capacity_exceeded"
    message = (
        "minimal short table reproduces every confirmed result"
        if fits_capacity
        else (
            "the true minimum exceeds the on-site capacity; the minimum table "
            "and its passing witness are returned, not a drifting substitute"
        )
    )
    search_metadata["verification"] = "original KneeLocator re-run on the short table"
    search_metadata["capacity"] = capacity

    if cross_check:
        if len(candidate_positions) > 18:
            search_metadata["cross_check"] = "skipped: more than 18 candidates"
        else:
            exhaustive = _exhaustive_minimum(
                x_arr,
                y_arr,
                id_tuple,
                anchor_positions,
                candidate_positions,
                resolved_stations,
            )
            if exhaustive is None or exhaustive[0] != minimum_count:
                raise AssertionError(
                    "dynamic programming and exhaustive search disagree on the minimum"
                )
            search_metadata["cross_check"] = "passed"

    return ShortTableResult(
        status=status,
        solvable=True,
        minimum_points=minimum_count,
        selected_ids=tuple(id_tuple[position] for position in selected),
        selected_positions=selected,
        capacity=capacity,
        fits_capacity=fits_capacity,
        stations=comparisons,
        search=search_metadata,
        message=message,
    )


def verify_short_table(
    x: Any,
    y: Any,
    selected_ids: Any,
    stations: Any,
    *,
    ids: Any = None,
) -> tuple[StationComparison, ...]:
    """Re-run the original library on a selected short table.

    Parameters
    ----------
    x, y : array-like
        Full original measured table.
    selected_ids : iterable
        Original ids of the points kept in the short table.
    stations : iterable
        Receivers, in any form accepted by :func:`select_short_table`.
    ids : iterable, optional
        Original ids for every point in ``x`` and ``y``.  Defaults to their
        positions.

    Returns
    -------
    tuple of StationComparison
    """

    x_arr, y_arr, id_tuple = _validate_inputs(x, y, ids)
    id_to_position = {point_id: position for position, point_id in enumerate(id_tuple)}
    resolved_stations = _resolve_stations(
        stations, x_arr, y_arr, id_tuple, id_to_position
    )
    selected_positions = tuple(
        sorted(_positions_from_ids(selected_ids, id_to_position, x_arr, "selected_ids"))
    )
    if len(selected_positions) < 2:
        raise ShortTableError("selected_ids must contain at least two points")
    return _compare_stations(x_arr, y_arr, id_tuple, selected_positions, resolved_stations)


def exhaustive_short_table(
    x: Any,
    y: Any,
    stations: Any,
    *,
    anchors: Any = None,
    candidates: Any = None,
    ids: Any = None,
    max_candidates: int = 18,
) -> tuple[int | None, tuple[Any, ...] | None]:
    """Independent brute-force reference for small candidate sets.

    This helper deliberately re-runs :class:`KneeLocator` for every candidate
    subset.  It is intended for cross-checking small acceptance cases, not for
    large shift tables.
    """

    x_arr, y_arr, id_tuple = _validate_inputs(x, y, ids)
    id_to_position = {point_id: position for position, point_id in enumerate(id_tuple)}
    resolved_stations = _resolve_stations(
        stations, x_arr, y_arr, id_tuple, id_to_position
    )
    anchor_positions, candidate_positions = _classify_points(
        x_arr, id_tuple, anchors, candidates, id_to_position
    )
    if len(candidate_positions) > max_candidates:
        raise ShortTableError(
            f"exhaustive search limited to {max_candidates} candidates"
        )
    result = _exhaustive_minimum(
        x_arr,
        y_arr,
        id_tuple,
        anchor_positions,
        candidate_positions,
        resolved_stations,
    )
    if result is None:
        return None, None
    total_points, positions = result
    return total_points, tuple(id_tuple[position] for position in positions)


def main(argv: Any = None) -> int:
    import argparse
    import json
    import sys

    parser = argparse.ArgumentParser(
        description=(
            "Select a globally minimal short table that reproduces all "
            "confirmed KneeLocator results."
        )
    )
    parser.add_argument("input", help="JSON input path, or - for stdin")
    parser.add_argument(
        "--cross-check", action="store_true", help="brute-force small cases"
    )
    parser.add_argument("--indent", type=int, default=2, help="JSON indent")
    args = parser.parse_args(argv)

    if args.input == "-":
        payload = json.load(sys.stdin)
    else:
        with open(args.input, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    if "x" not in payload or "y" not in payload or "stations" not in payload:
        parser.error("input needs x, y, and stations")
    result = select_short_table(
        payload["x"],
        payload["y"],
        payload["stations"],
        anchors=payload.get("anchors"),
        candidates=payload.get("candidates"),
        ids=payload.get("ids"),
        capacity=payload.get("capacity"),
        cross_check=args.cross_check,
    )
    json.dump(result.to_dict(), sys.stdout, ensure_ascii=False, indent=args.indent)
    sys.stdout.write("\n")
    return 0 if result.solvable and result.fits_capacity else 2


if __name__ == "__main__":
    raise SystemExit(main())
