"""Solver for the archived weather-roll selection puzzle.

A roll is a sequence of records in archive order.  Each record belongs to a
physical volume; a volume merged from several original paper tapes may admit
only a few calendars, and every record in one volume must be explained by the
same original calendar.  A record is usable under a calendar only when that
calendar actually contains its written day.

Two keys are compared independently:

* the old station uses the written year/month/day numbers;
* the new station converts the written instant to a proleptic_gregorian date.

A shared dispatch list must be strictly increasing under both keys, so two
records with the same unified day are incompatible.  We select the list of
maximum total score, breaking ties by the lexicographically earliest position
sequence and then by each volume's candidate registration order.

Calendar assignment is global: the same volume may not use different calendars
in different output segments.  Segment queries therefore reuse the assignment
and the cached day conversions established by the full dispatch instead of
reopening every candidate calendar.
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import product
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import cftime

CALENDARS = ("standard", "julian", "proleptic_gregorian")


@dataclass(frozen=True)
class Record:
    position: int
    volume: str
    year: int
    month: int
    day: int
    score: int

    @property
    def written(self) -> Tuple[int, int, int]:
        return (self.year, self.month, self.day)


@dataclass(frozen=True)
class Volume:
    name: str
    candidates: Tuple[str, ...]

    def __post_init__(self):
        if not self.candidates:
            raise ValueError(f"volume {self.name!r} has no calendar candidate")
        for calendar in self.candidates:
            if calendar not in CALENDARS:
                raise ValueError(f"unsupported calendar {calendar!r}")


@dataclass
class Result:
    score: int
    positions: Tuple[int, ...]
    calendars: Dict[str, str]
    decoded: Dict[int, Tuple[int, int, int]]
    records: Tuple[Record, ...]
    retained: Tuple[Record, ...]
    candidate_indices: Dict[str, int]


def _convert(record: Record, calendar: str) -> Optional[Tuple[int, int, int]]:
    """The proleptic_gregorian (y, m, d) of a written record, or None."""
    try:
        stamp = cftime.datetime(
            record.year, record.month, record.day, calendar=calendar
        )
    except ValueError:
        return None
    converted = stamp.change_calendar("proleptic_gregorian")
    return (converted.year, converted.month, converted.day)


def _strictly_increasing(values: Sequence[Tuple[int, ...]]) -> bool:
    return all(a < b for a, b in zip(values, values[1:]))


def _better(score: int, sequence: Tuple[int, ...], rival: Tuple[int, Tuple[int, ...]]) -> bool:
    """True when (score, sequence) beats rival by score, then earliest sequence."""
    rival_score, rival_sequence = rival
    if score != rival_score:
        return score > rival_score
    return sequence < rival_sequence


def _weighted_chain(
    records: Sequence[Record],
    new_keys: Dict[int, Tuple[int, int, int]],
) -> Tuple[int, Tuple[int, ...]]:
    """Best-score, lexicographically earliest subsequence increasing in both keys.

    ``records`` must already be in archive order and every record must have a
    ``new_keys`` entry.
    """
    best: List[Optional[Tuple[int, Tuple[int, ...]]]] = [None] * len(records)
    champion: Optional[Tuple[int, Tuple[int, ...]]] = None

    for i, record in enumerate(records):
        current = (record.score, (record.position,))
        for j in range(i):
            previous = best[j]
            if previous is None:
                continue
            earlier = records[j]
            if not (
                earlier.written < record.written
                and new_keys[earlier.position] < new_keys[record.position]
            ):
                continue
            if _better(
                previous[0] + record.score,
                previous[1] + (record.position,),
                current,
            ):
                current = (
                    previous[0] + record.score,
                    previous[1] + (record.position,),
                )
        best[i] = current
        if champion is None or _better(current[0], current[1], champion):
            champion = current

    return champion if champion is not None else (0, ())


class Archive:
    """An archive of records and the volumes they came from."""

    def __init__(self, records: Iterable[Record], volumes: Iterable[Volume]):
        self.records = tuple(records)
        self.volumes = tuple(volumes)

        positions = [record.position for record in self.records]
        if len(set(positions)) != len(positions):
            raise ValueError("positions must be unique")
        if positions != sorted(positions):
            raise ValueError("records must be supplied in archive order")

        self._by_volume: Dict[str, List[Record]] = {}
        for record in self.records:
            self._by_volume.setdefault(record.volume, []).append(record)
        declared = {volume.name for volume in self.volumes}
        undeclared = set(self._by_volume) - declared
        if undeclared:
            raise ValueError(f"undeclared volumes: {sorted(undeclared)}")

        self._volume_order = [volume for volume in self.volumes if volume.name in self._by_volume]
        self._record_by_position = {record.position: record for record in self.records}

        self._conversion_cache: Dict[Tuple[int, str], Optional[Tuple[int, int, int]]] = {}
        self._candidate_cache: Dict[str, Tuple[str, ...]] = {}
        self._calendars: Optional[Dict[str, str]] = None
        self._candidate_indices: Optional[Dict[str, int]] = None
        self._result: Optional[Result] = None

    # -- calendar candidates -------------------------------------------------
    def candidates_for(self, volume: str) -> Tuple[str, ...]:
        """Calendars that explain every written day in the volume."""
        if volume not in self._candidate_cache:
            declaration = next(v for v in self.volumes if v.name == volume)
            usable = tuple(
                calendar
                for calendar in declaration.candidates
                if all(
                    self.converted(record.position, calendar) is not None
                    for record in self._by_volume[volume]
                )
            )
            if not usable:
                raise ValueError(f"no calendar candidate explains volume {volume!r}")
            self._candidate_cache[volume] = usable
        return self._candidate_cache[volume]

    # -- cached conversion ---------------------------------------------------
    def converted(self, position: int, calendar: str) -> Optional[Tuple[int, int, int]]:
        """proleptic_gregorian day for one record under one calendar (cached)."""
        key = (position, calendar)
        if key not in self._conversion_cache:
            self._conversion_cache[key] = _convert(self._record_by_position[position], calendar)
        return self._conversion_cache[key]

    # -- global dispatch -----------------------------------------------------
    def solve(self) -> Result:
        if self._result is not None:
            return self._result

        best_key = None
        best_score = 0
        best_positions: Tuple[int, ...] = ()
        best_indices: Tuple[int, ...] = ()
        best_calendars: Dict[str, str] = {}

        # Enumerate only candidate calendars of volumes that actually occur;
        # conversions outside the current volume/calendar pair are never
        # recomputed for a candidate set.
        options = [self.candidates_for(volume.name) for volume in self._volume_order]
        for indices in product(*[range(len(option)) for option in options]):
            calendars = {
                volume.name: option[index]
                for volume, option, index in zip(self._volume_order, options, indices)
            }
            new_keys = {
                record.position: self.converted(record.position, calendars[record.volume])
                for record in self.records
            }
            score, positions = _weighted_chain(self.records, new_keys)
            # Ranking: most score, then earliest position sequence, then
            # earliest candidate registration order.
            key = (-score, positions, indices)
            if best_key is None or key < best_key:
                best_key = key
                best_score, best_positions, best_indices, best_calendars = (
                    score,
                    positions,
                    indices,
                    calendars,
                )

        self._calendars = best_calendars
        self._candidate_indices = {
            volume.name: index
            for volume, index in zip(self._volume_order, best_indices)
        }
        new_keys = {
            record.position: self.converted(record.position, self._calendars[record.volume])
            for record in self.records
        }
        retained = tuple(record for record in self.records if record.position in best_positions)
        assert _strictly_increasing([record.written for record in retained])
        assert _strictly_increasing([new_keys[record.position] for record in retained])

        self._result = Result(
            score=best_score,
            positions=best_positions,
            calendars=dict(self._calendars),
            decoded=new_keys,
            records=self.records,
            retained=retained,
            candidate_indices=dict(self._candidate_indices),
        )
        return self._result

    # -- repeated segment queries -------------------------------------------
    def query(self, positions: Iterable[int]) -> Result:
        """Dispatch restricted to a segment, reusing the global calendars.

        The volume calendars are those fixed by :meth:`solve`; conversions
        already cached are not recomputed.  This keeps a volume from switching
        calendars between output segments.
        """
        result = self.solve()
        wanted = sorted(set(positions))
        unknown = set(wanted) - set(self._record_by_position)
        if unknown:
            raise ValueError(f"unknown positions: {sorted(unknown)}")

        segment = tuple(self._record_by_position[position] for position in wanted)
        new_keys = {
            record.position: result.decoded[record.position] for record in segment
        }
        score, selected = _weighted_chain(segment, new_keys)
        retained = tuple(record for record in segment if record.position in selected)
        return Result(
            score=score,
            positions=selected,
            calendars=dict(result.calendars),
            decoded={record.position: new_keys[record.position] for record in segment},
            records=segment,
            retained=retained,
            candidate_indices=dict(result.candidate_indices),
        )


def _fmt(key: Optional[Tuple[int, int, int]]) -> str:
    if key is None:
        return "unavailable"
    year, month, day = key
    return f"{year:04d}-{month:02d}-{day:02d}"


def _blockers(result: Result) -> Dict[int, List[str]]:
    """For each unretained record, the adjacent retained records blocking it."""
    retained = result.retained
    blocked: Dict[int, List[str]] = {}
    for record in result.records:
        if record.position in result.positions:
            continue
        notes: List[str] = []
        before = [r for r in retained if r.position < record.position]
        after = [r for r in retained if r.position > record.position]
        predecessor = before[-1] if before else None
        successor = after[0] if after else None
        for neighbour, side in ((predecessor, "predecessor"), (successor, "successor")):
            if neighbour is None:
                continue
            if side == "predecessor":
                old_ok = neighbour.written < record.written
                new_ok = result.decoded[neighbour.position] < result.decoded[record.position]
            else:
                old_ok = record.written < neighbour.written
                new_ok = result.decoded[record.position] < result.decoded[neighbour.position]
            keys = [name for name, ok in (("old", old_ok), ("new", new_ok)) if not ok]
            if keys:
                notes.append(f"#{neighbour.position} vol {neighbour.volume} ({'/'.join(keys)} key)")
        blocked[record.position] = notes
    return blocked


def report(result: Result) -> str:
    lines = [
        "dispatch list: " + ", ".join(str(p) for p in result.positions),
        f"total score: {result.score}",
        "selected calendars:",
    ]
    for volume in result.calendars:
        lines.append(f"  volume {volume}: {result.calendars[volume]}")

    lines.append("retained records (written -> proleptic_gregorian):")
    for record in result.retained:
        lines.append(
            f"  #{record.position} vol {record.volume}: {_fmt(record.written)}"
            f" -> {_fmt(result.decoded[record.position])}  [{record.score}]"
        )

    dropped = [record for record in result.records if record.position not in result.positions]
    if dropped:
        lines.append("unretained records (still queryable):")
        blocked = _blockers(result)
        for record in dropped:
            lines.append(
                f"  #{record.position} vol {record.volume}: written {_fmt(record.written)}"
                f" -> {_fmt(result.decoded[record.position])}"
                f" under {result.calendars[record.volume]}"
            )
            lines.append(
                "    blocked by: "
                + (", ".join(blocked[record.position]) or "nothing")
            )
    return "\n".join(lines)


def short_roll() -> Tuple[List[Record], List[Volume]]:
    records = [
        Record(1, "A", 1582, 10, 4, 7),
        Record(2, "B", 1582, 10, 10, 5),
        Record(3, "D", 1582, 10, 3, 6),
        Record(4, "C", 1582, 10, 15, 1),
    ]
    volumes = [
        Volume("A", ("standard",)),
        Volume("B", ("proleptic_gregorian",)),
        Volume("D", ("julian",)),
        Volume("C", ("standard",)),
    ]
    return records, volumes


def interleaved_roll() -> Tuple[List[Record], List[Volume]]:
    records = [
        Record(1, "V14", 1582, 9, 1, 8),
        Record(2, "V2", 1582, 9, 4, 2),
        Record(3, "V3", 1582, 9, 5, 2),
        Record(4, "V14", 1582, 9, 6, 8),
    ]
    volumes = [
        Volume("V14", ("proleptic_gregorian", "julian")),
        Volume("V2", ("proleptic_gregorian",)),
        Volume("V3", ("julian",)),
    ]
    return records, volumes


if __name__ == "__main__":
    print("SHORT ROLL")
    print(report(Archive(*short_roll()).solve()))
    print()
    print("INTERLEAVED ROLL")
    print(report(Archive(*interleaved_roll()).solve()))
