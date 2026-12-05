"""
Planning of minimal-cost binary supplements for frozen formatted res files.

A formatted (ascii) res file written from double precision in-memory arrays
losses precision. When that file is already handed out ("frozen") and cannot
be rewritten, stations that need exact double precision judgement can instead
be given a small binary (unformatted) supplement file holding the original
values for a few selected records, together with a reading plan stating, per
checked position, whether the value comes from the frozen text file ("text"
port) or from the binary supplement ("binary" port).

This module plans which records to supplement:

* The original double precision material is given as a list of
  ``(keyword, array)`` records in order of appearance, positions are
  addressed by record appearance index and intra-record index. Two records
  with the same keyword and equal values are still distinct positions.
* A handover sheet of :class:`Approval` entries states which segments of the
  original arrays may be supplemented, at what cost, for which stations
  (scope) and whether one supplement may be shared by several read ports.
* Each :class:`Station` has a condition built from exact-value comparisons,
  comparisons between positions, and and/or combinators.
* Coverage is global: a supplemented record yields its original binary value
  to every station, an unsupplemented position yields the value actually read
  from the frozen text. The same original record is never covered differently
  for different stations.

The planner finds the minimum total cost set of approvals such that all
station conditions hold. Ties are broken by preferring approvals listed
earlier in the handover sheet. Planning only ever inspects the checked
positions, so long files with many keywords of which only narrow intervals
are checked do not require materializing the full arrays for each candidate
plan.

On success :func:`issue_supplement` writes the supplement and verifies it by
reopening both the frozen text file and the binary supplement. When the
stations cannot be jointly satisfied, :class:`SupplementConflictError` is raised
and nothing is written - the signed text is never touched.
"""

import operator
from dataclasses import dataclass, field
from os import PathLike
from typing import IO, Any, Dict, List, Optional, Sequence, Set, Tuple, Union

import numpy as np
import numpy.typing as npt

from .format import Format
from .read import lazy_read
from .types import ArrayValue
from .write import write

__all__ = [
    "Position",
    "Compare",
    "And",
    "Or",
    "Approval",
    "Station",
    "PlanEntry",
    "Assignment",
    "SupplementPlan",
    "SupplementConflictError",
    "SupplementVerificationError",
    "VerificationReport",
    "plan_supplement",
    "issue_supplement",
]

_COMPARISONS = {
    "<": operator.lt,
    "<=": operator.le,
    ">": operator.gt,
    ">=": operator.ge,
    "==": operator.eq,
    "!=": operator.ne,
}

Operand = Union["Position", int, float]


@dataclass(frozen=True)
class Position:
    """
    A scalar checked position, addressed by record appearance index
    into the original records and intra-record index.
    """

    record: int
    index: int


class Condition:
    """Base class for station conditions."""

    def positions(self) -> Set[Position]:
        raise NotImplementedError


@dataclass(frozen=True)
class Compare(Condition):
    """
    A comparison leaf. Each side is either a :class:`Position` or a
    literal (exact value). ``op`` is one of ``<``, ``<=``, ``>``, ``>=``,
    ``==``, ``!=``.
    """

    left: Operand
    op: str
    right: Operand

    def __post_init__(self) -> None:
        if self.op not in _COMPARISONS:
            raise ValueError(f"Unknown comparison operator {self.op!r}")

    def positions(self) -> Set[Position]:
        result = set()
        for side in (self.left, self.right):
            if isinstance(side, Position):
                result.add(side)
        return result


@dataclass(frozen=True)
class And(Condition):
    """Conjunction of conditions."""

    terms: Tuple[Condition, ...]

    def positions(self) -> Set[Position]:
        result: Set[Position] = set()
        for term in self.terms:
            result |= term.positions()
        return result


@dataclass(frozen=True)
class Or(Condition):
    """Disjunction of conditions."""

    terms: Tuple[Condition, ...]

    def positions(self) -> Set[Position]:
        result: Set[Position] = set()
        for term in self.terms:
            result |= term.positions()
        return result


@dataclass(frozen=True)
class Approval:
    """
    One entry of the handover sheet: permission to supplement the
    half-open interval ``[start, stop)`` of the original record ``record``.

    :param record: Appearance index of the original record.
    :param start: First covered intra-record index.
    :param stop: One past the last covered intra-record index.
    :param cost: Cost of supplementing this segment.
    :param stations: Approval scope: names of the stations this supplement
        may serve, or None for all stations. An approval outside the scope
        of every station needing its positions is never selected. Coverage
        itself is global: once a record is supplemented every station sees
        the binary value.
    :param shared: Whether one supplement may be shared by several read
        ports. If True the cost is paid once no matter how many in-scope
        stations use it; if False the cost is paid per using in-scope
        station.
    """

    record: int
    start: int
    stop: int
    cost: float
    stations: Optional[frozenset] = None
    shared: bool = True


@dataclass(frozen=True)
class Station:
    """A work station with a condition that must hold."""

    name: str
    condition: Condition


@dataclass(frozen=True)
class PlanEntry:
    """
    An approved supplemented segment of the joint plan.

    ``occurrence`` is the 0-based occurrence number of the keyword within
    the supplement file, so each entry can be found again by reopening that
    one receiving entry. ``record`` is the appearance index into the
    original records.
    """

    keyword: str
    occurrence: int
    record: int
    start: int
    stop: int
    cost: float
    port: str = "binary"
    source: str = "supplement"


@dataclass(frozen=True)
class Assignment:
    """
    The reading instruction for one checked position of one station:
    which port (``"text"`` or ``"binary"``) and which source volume
    (``"frozen"`` or ``"supplement"``) the value is taken from, with the
    keyword occurrence number within that source volume.
    """

    station: str
    position: Position
    keyword: str
    occurrence: int
    port: str
    source: str
    value: Any


@dataclass(frozen=True)
class VerificationReport:
    """Result of reopening the frozen text and the binary supplement."""

    station_results: Dict[str, bool]
    checked_assignments: int


class SupplementConflictError(Exception):
    """
    Raised when the stations cannot be jointly satisfied by any selection
    of the granted approvals. The signed text is left untouched.

    :ivar stations: Names of a minimal jointly infeasible set of stations.
    :ivar individual_plans: For each conflicting station its cheapest
        individual plan (list of approval indices), or None if that station
        cannot be satisfied even on its own.
    """

    def __init__(
        self,
        stations: Sequence[str],
        individual_plans: Dict[str, Optional[List[int]]],
    ) -> None:
        self.stations = list(stations)
        self.individual_plans = individual_plans
        details = ", ".join(
            f"{name} (alone: "
            + (
                "impossible"
                if individual_plans[name] is None
                else f"approvals {individual_plans[name]}"
            )
            + ")"
            for name in self.stations
        )
        super().__init__(
            f"Stations cannot be jointly satisfied by the granted approvals: {details}"
        )


class SupplementVerificationError(Exception):
    """Raised when reopening the frozen text or the supplement disagrees
    with the plan."""


@dataclass
class SupplementPlan:
    """
    A joint supplement plan: the approved segments to put into the binary
    supplement and the per-station reading instructions.
    """

    entries: Tuple[PlanEntry, ...]
    assignments: Tuple[Assignment, ...]
    total_cost: float
    _original_records: List[Tuple[str, npt.NDArray[Any]]] = field(repr=False)
    _patched_records: Tuple[int, ...] = field(repr=False)
    _station_conditions: Tuple[Tuple[str, Condition], ...] = field(
        default=(), repr=False
    )

    def write_supplement(self, filelike: Union[str, PathLike, IO[Any]]) -> None:
        """
        Write the binary (unformatted) supplement containing, for each
        supplemented record and in original appearance order, the original
        record keyword and full original array. The frozen text file is
        never opened for writing.
        """
        contents = [
            (self._original_records[record][0], self._original_records[record][1])
            for record in self._patched_records
        ]
        write(filelike, contents, fileformat=Format.UNFORMATTED)

    def verify(
        self,
        frozen_file: Union[str, PathLike, IO[Any]],
        supplement_file: Optional[Union[str, PathLike, IO[Any]]] = None,
    ) -> VerificationReport:
        """
        Reopen the frozen text file through the native formatted entry and
        the supplement through the binary entry, and check that every
        assignment is found at its stated keyword occurrence and that all
        station conditions hold with the reread values.

        :raises SupplementVerificationError: On any mismatch.
        """
        if any(assignment.port == "binary" for assignment in self.assignments):
            if supplement_file is None:
                raise SupplementVerificationError(
                    "Plan has binary assignments but no supplement file was given"
                )
            binary = _index_by_occurrence(supplement_file, Format.UNFORMATTED)
        else:
            binary = {}
        text = _index_by_occurrence(frozen_file, Format.FORMATTED)

        fetched: Dict[Tuple[str, Position], Any] = {}
        for assignment in self.assignments:
            source = text if assignment.port == "text" else binary
            key = (assignment.keyword, assignment.occurrence)
            if key not in source:
                raise SupplementVerificationError(
                    f"Could not find keyword {assignment.keyword!r} occurrence "
                    f"{assignment.occurrence} in the {assignment.source} volume"
                )
            value = source[key][assignment.position.index]  # type: ignore[index]
            if value != assignment.value:
                raise SupplementVerificationError(
                    f"Rereading {assignment.keyword!r} occurrence "
                    f"{assignment.occurrence} index {assignment.position.index} "
                    f"from the {assignment.source} volume gave {value!r}, "
                    f"expected {assignment.value!r}"
                )
            fetched[(assignment.station, assignment.position)] = value

        results = {}
        for station_name, condition in self._station_conditions:
            results[station_name] = _evaluate(
                condition,
                lambda pos, name=station_name: fetched[(name, pos)],
            )
        failed = [name for name, ok in results.items() if not ok]
        if failed:
            raise SupplementVerificationError(
                f"Station conditions no longer hold when rereading: {failed}"
            )
        return VerificationReport(results, len(self.assignments))


def _index_by_occurrence(
    filelike: Union[str, PathLike, IO[Any]], fileformat: Format
) -> Dict[Tuple[str, int], ArrayValue]:
    """Read a res file into a map of (keyword, occurrence number) to array."""
    result: Dict[Tuple[str, int], ArrayValue] = {}
    counts: Dict[str, int] = {}
    for entry in lazy_read(filelike, fileformat):
        keyword = entry.read_keyword()
        occurrence = counts.get(keyword, 0)
        counts[keyword] = occurrence + 1
        result[(keyword, occurrence)] = entry.read_array()
    return result


def _evaluate(condition: Condition, value_of) -> bool:
    if isinstance(condition, Compare):
        left = (
            value_of(condition.left)
            if isinstance(condition.left, Position)
            else condition.left
        )
        right = (
            value_of(condition.right)
            if isinstance(condition.right, Position)
            else condition.right
        )
        return bool(_COMPARISONS[condition.op](left, right))
    if isinstance(condition, And):
        return all(_evaluate(term, value_of) for term in condition.terms)
    if isinstance(condition, Or):
        return any(_evaluate(term, value_of) for term in condition.terms)
    raise TypeError(f"Unknown condition {condition!r}")


class _FrozenValues:
    """
    Lazily provides the values actually read from the frozen text file.
    Only the arrays of the records that are asked for are kept, so long
    files of which only narrow intervals are checked are not materialized.
    """

    def __init__(
        self,
        frozen_file: Union[str, PathLike, IO[Any]],
        needed_records: Set[int],
        expected_keywords: Sequence[str],
    ) -> None:
        self._arrays: Dict[int, ArrayValue] = {}
        if not needed_records:
            return
        for record_index, entry in enumerate(lazy_read(frozen_file, Format.FORMATTED)):
            if record_index not in needed_records:
                continue
            keyword = entry.read_keyword()
            if keyword != expected_keywords[record_index].ljust(8):
                raise ValueError(
                    f"Frozen record {record_index} has keyword {keyword!r}, "
                    f"expected {expected_keywords[record_index]!r} from the "
                    "original records"
                )
            self._arrays[record_index] = entry.read_array()

    def value(self, position: Position) -> Any:
        return self._arrays[position.record][position.index]  # type: ignore[index]


def _keyword_occurrences(keywords: Sequence[str]) -> List[int]:
    """0-based occurrence number of each record among its keyword."""
    counts: Dict[str, int] = {}
    occurrences = []
    for keyword in keywords:
        occurrences.append(counts.get(keyword, 0))
        counts[keyword] = occurrences[-1] + 1
    return occurrences


def _covers(approval: Approval, position: Position) -> bool:
    return (
        approval.record == position.record
        and approval.start <= position.index < approval.stop
    )


def _solve(
    candidates: List[int],
    approvals: Sequence[Approval],
    stations: Sequence[Station],
    value_of,
) -> Optional[List[int]]:
    """
    Depth first search over the candidate approvals in sheet order,
    include-branch first. Returns the minimum cost selection, ties broken
    by preferring approvals earlier in the sheet, or None if no selection
    satisfies all stations.
    """
    best: List[Optional[List[int]]] = [None]
    best_cost = [float("inf")]

    def search(i: int, chosen: List[int], cost: float) -> None:
        if cost >= best_cost[0]:
            return
        if all(_evaluate(station.condition, value_of(chosen)) for station in stations):
            best[0] = list(chosen)
            best_cost[0] = cost
            return
        if i >= len(candidates):
            return
        approval_index = candidates[i]
        chosen.append(approval_index)
        search(i + 1, chosen, cost + approvals[approval_index].cost)
        chosen.pop()
        search(i + 1, chosen, cost)

    search(0, [], 0.0)
    return best[0]


def plan_supplement(
    frozen_file: Union[str, PathLike, IO[Any]],
    original_records: Sequence[Tuple[str, Any]],
    approvals: Sequence[Approval],
    stations: Sequence[Station],
) -> SupplementPlan:
    """
    Find the minimum total cost joint supplement satisfying all stations.

    :param frozen_file: The signed formatted res file. It is only read,
        never written.
    :param original_records: The original double precision material as
        ``(keyword, array)`` records in order of appearance.
    :param approvals: The handover sheet of supplement permissions, in
        sheet order.
    :param stations: The stations whose conditions must hold. Stations
        that can keep the pure text results simply are not listed.
    :returns: The joint :class:`SupplementPlan`.
    :raises SupplementConflictError: If the stations cannot be jointly
        satisfied. Nothing is written in that case.
    """
    originals: List[Tuple[str, npt.NDArray[Any]]] = []
    for keyword, array in original_records:
        if len(keyword) > 8:
            raise ValueError(f"Keyword {keyword!r} is longer than 8 characters")
        originals.append((keyword.ljust(8), np.asarray(array)))
    keywords = [kw for kw, _ in originals]

    referenced: Dict[str, Set[Position]] = {
        station.name: station.condition.positions() for station in stations
    }
    all_positions = set().union(*referenced.values()) if referenced else set()
    for position in all_positions:
        if not 0 <= position.record < len(originals):
            raise ValueError(f"Position {position} refers to unknown record")
        if not 0 <= position.index < len(originals[position.record][1]):
            raise ValueError(
                f"Position {position} is out of range for record "
                f"{position.record} of length {len(originals[position.record][1])}"
            )

    frozen = _FrozenValues(frozen_file, {pos.record for pos in all_positions}, keywords)

    # Effective cost of an approval: paid once if the supplement may be
    # shared by several read ports, otherwise per using in-scope station.
    def users_of(approval: Approval) -> Set[str]:
        return {
            station.name
            for station in stations
            if (approval.stations is None or station.name in approval.stations)
            and any(_covers(approval, pos) for pos in referenced[station.name])
        }

    # Usable approvals in sheet order, each with its sheet index and
    # effective cost.
    usable: List[Tuple[int, Approval]] = []
    for sheet_index, approval in enumerate(approvals):
        users = users_of(approval)
        if not users:
            continue
        cost = approval.cost if approval.shared else approval.cost * len(users)
        usable.append(
            (
                sheet_index,
                Approval(
                    approval.record,
                    approval.start,
                    approval.stop,
                    cost,
                    approval.stations,
                    approval.shared,
                ),
            )
        )
    usable_approvals = [approval for _, approval in usable]
    usable_indices = list(range(len(usable)))

    def patched_value(selection: List[int]):
        chosen = [usable_approvals[i] for i in selection]

        def value_of(position: Position) -> Any:
            if any(_covers(approval, position) for approval in chosen):
                return originals[position.record][1][position.index]
            return frozen.value(position)

        return value_of

    selection = _solve(usable_indices, usable_approvals, stations, patched_value)
    if selection is None:
        _raise_conflict(
            usable_indices, usable_approvals, stations, patched_value, usable
        )

    assert selection is not None
    chosen_approvals = [usable_approvals[i] for i in selection]

    # Supplemented records in original appearance order; occurrence numbers
    # are within the supplement file so entries can be found by reopening
    # that one receiving entry.
    patched_records = tuple(sorted({a.record for a in chosen_approvals}))
    supplement_occurrences: Dict[int, int] = {}
    counts: Dict[str, int] = {}
    for record in patched_records:
        keyword = keywords[record]
        supplement_occurrences[record] = counts.get(keyword, 0)
        counts[keyword] = supplement_occurrences[record] + 1

    entries = tuple(
        PlanEntry(
            keyword=keywords[approval.record],
            occurrence=supplement_occurrences[approval.record],
            record=approval.record,
            start=approval.start,
            stop=approval.stop,
            cost=approval.cost,
        )
        for approval in chosen_approvals
    )

    text_occurrences = _keyword_occurrences(keywords)
    assignments = []
    for station in stations:
        for position in sorted(
            referenced[station.name], key=lambda p: (p.record, p.index)
        ):
            patched = any(_covers(a, position) for a in chosen_approvals)
            if patched:
                assignments.append(
                    Assignment(
                        station=station.name,
                        position=position,
                        keyword=keywords[position.record],
                        occurrence=supplement_occurrences[position.record],
                        port="binary",
                        source="supplement",
                        value=originals[position.record][1][position.index],
                    )
                )
            else:
                assignments.append(
                    Assignment(
                        station=station.name,
                        position=position,
                        keyword=keywords[position.record],
                        occurrence=text_occurrences[position.record],
                        port="text",
                        source="frozen",
                        value=frozen.value(position),
                    )
                )

    plan = SupplementPlan(
        entries=entries,
        assignments=tuple(assignments),
        total_cost=sum(a.cost for a in chosen_approvals),
        _original_records=originals,
        _patched_records=patched_records,
        _station_conditions=tuple(
            (station.name, station.condition) for station in stations
        ),
    )
    return plan


def _raise_conflict(
    usable_indices: List[int],
    usable_approvals: List[Approval],
    stations: Sequence[Station],
    value_of,
    usable: List[Tuple[int, Approval]],
) -> None:
    # Minimal jointly infeasible set of stations by greedy deletion.
    remaining = list(stations)
    for station in list(remaining):
        trial = [s for s in remaining if s is not station]
        if trial and _solve(usable_indices, usable_approvals, trial, value_of) is None:
            remaining = trial
    individual: Dict[str, Optional[List[int]]] = {}
    for station in remaining:
        selection = _solve(usable_indices, usable_approvals, [station], value_of)
        individual[station.name] = (
            None if selection is None else [usable[i][0] for i in selection]
        )
    raise SupplementConflictError([s.name for s in remaining], individual)


def issue_supplement(
    frozen_file: Union[str, PathLike, IO[Any]],
    original_records: Sequence[Tuple[str, Any]],
    approvals: Sequence[Approval],
    stations: Sequence[Station],
    supplement_file: Union[str, PathLike, IO[Any]],
) -> SupplementPlan:
    """
    Plan, write and verify the joint binary supplement.

    The frozen text file is only ever read. If the stations cannot be
    jointly satisfied, :class:`SupplementConflictError` is raised and nothing
    is written.
    """
    plan = plan_supplement(frozen_file, original_records, approvals, stations)
    if plan.entries:
        plan.write_supplement(supplement_file)
        plan.verify(frozen_file, supplement_file)
    else:
        plan.verify(frozen_file)
    return plan
