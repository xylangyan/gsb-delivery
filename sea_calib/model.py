"""Domain model for the sea-survey calibration board selection."""

from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction
from typing import Iterable

from .geometry import BBox, Point, fr


@dataclass(frozen=True)
class Segment:
    """Straight survey leg parameterised by station distance ``s`` in [0, length].

    For the demonstration leg from (0, 0) to (10, 0) the station equals the
    Cartesian x coordinate, so the requested switch positions 2.6 and 7.4
    are directly station values.
    """

    p0: Point
    p1: Point
    length: Fraction

    @classmethod
    def from_points(cls, p0: Iterable[object], p1: Iterable[object]) -> "Segment":
        a = (fr(p0[0]), fr(p0[1]))  # type: ignore[index]
        b = (fr(p1[0]), fr(p1[1]))  # type: ignore[index]
        dx = b[0] - a[0]
        dy = b[1] - a[1]
        length_squared = dx * dx + dy * dy
        numerator = length_squared.numerator
        denominator = length_squared.denominator
        root_num = _isqrt_exact(numerator)
        root_den = _isqrt_exact(denominator)
        if root_num is None or root_den is None:
            raise ValueError(
                "segment length must be an exact rational square for the "
                "Fraction-based sweep; got "
                f"{length_squared!s}"
            )
        return cls(a, b, Fraction(root_num, root_den))

    def point_at(self, station: object) -> Point:
        s = fr(station)
        if s < 0 or s > self.length:
            raise ValueError(f"station {s} outside [0, {self.length}]")
        ratio = s / self.length
        return (
            self.p0[0] + (self.p1[0] - self.p0[0]) * ratio,
            self.p0[1] + (self.p1[1] - self.p0[1]) * ratio,
        )

    def unit_direction(self) -> Point:
        return (
            (self.p1[0] - self.p0[0]) / self.length,
            (self.p1[1] - self.p0[1]) / self.length,
        )

    @property
    def domain(self) -> tuple[Fraction, Fraction]:
        return (Fraction(0), self.length)


def _isqrt_exact(value: int) -> int | None:
    root = int(value**0.5)
    while (root + 1) * (root + 1) <= value:
        root += 1
    while root * root > value:
        root -= 1
    return root if root * root == value else None


@dataclass(frozen=True)
class Approval:
    """Approved station interval with explicit endpoint inclusion."""

    start: Fraction
    end: Fraction
    start_inclusive: bool = True
    end_inclusive: bool = True

    def __post_init__(self) -> None:
        if self.start > self.end:
            raise ValueError("approval start must not exceed end")

    @classmethod
    def parse(cls, data: dict) -> "Approval":
        return cls(
            fr(data["start"]),
            fr(data["end"]),
            bool(data.get("start_inclusive", True)),
            bool(data.get("end_inclusive", True)),
        )

    def contains(self, station: object) -> bool:
        s = fr(station)
        if s < self.start or s > self.end:
            return False
        if s == self.start and not self.start_inclusive:
            return False
        if s == self.end and not self.end_inclusive:
            return False
        return True

    def contains_interior(self, station: object) -> bool:
        s = fr(station)
        return self.start < s < self.end

    def as_dict(self) -> dict:
        return {
            "start": str(self.start),
            "end": str(self.end),
            "start_inclusive": self.start_inclusive,
            "end_inclusive": self.end_inclusive,
        }


@dataclass(frozen=True)
class BoardRecord:
    """One board as known to the directory/manifest.

    ``local_id`` is the R-tree entry id (the local board number stored in
    the index). ``orig_id`` is the board's original calibration number,
    which is both the cold-store object key and the tie-break ordering key.
    """

    local_id: int
    orig_id: int
    bbox: BBox
    approval: Approval
    role: str = ""
    cold_key: str | None = None

    def cold_object_name(self) -> str:
        return self.cold_key or f"{self.orig_id}.json"

    def bbox_list(self) -> list[str]:
        return [str(value) for value in self.bbox]

    def as_dict(self) -> dict:
        return {
            "local_id": self.local_id,
            "orig_id": self.orig_id,
            "role": self.role,
            "bbox": self.bbox_list(),
            "approval": self.approval.as_dict(),
            "cold": self.cold_object_name(),
        }


@dataclass
class SurveySpec:
    profile: str
    segment: Segment
    boards: list[BoardRecord] = field(default_factory=list)
    unreadable_orig_ids: tuple[int, ...] = ()

    def board_by_orig(self, orig_id: int) -> BoardRecord:
        for board in self.boards:
            if board.orig_id == orig_id:
                return board
        raise KeyError(orig_id)

    def board_by_local(self, local_id: int) -> BoardRecord:
        for board in self.boards:
            if board.local_id == local_id:
                return board
        raise KeyError(local_id)
