"""Domain model for the shared level-dictionary mapping problem.

The quality warehouse keeps several RDS factor columns. Each column has its
own original levels (with the ``ordered`` flag) and an approval table that
lists, for every ``(column, original level)`` pair, the finite catalogue of
new dictionary items that original level is allowed to use, together with
the fee charged for picking that alias.

The solver only ever sees the compressed column description (levels,
ordered flag, which levels actually occur, NA count, length). Long factors
that repeat the same code in long runs are therefore never expanded into
individual rows while a mapping is planned.
"""

from __future__ import annotations

from dataclasses import dataclass


class MappingUnsatisfiableError(Exception):
    """Raised when no mapping satisfies every hard constraint."""


@dataclass(frozen=True)
class Candidate:
    """One approved alias for an original level.

    Attributes:
        new_level: Name of the item in the shared new dictionary.
        fee: Fee charged when this alias is selected.
    """

    new_level: str
    fee: int


@dataclass(frozen=True)
class LevelApproval:
    """Approved candidate list for one ``(column, original level)``.

    Candidate order is the original approval order. It is preserved because,
    after cost, equal-price solutions are ranked by it.
    """

    column: str
    original_level: str
    candidates: tuple[Candidate, ...]


@dataclass(frozen=True)
class ColumnSpec:
    """Compressed description of one factor column read from a frozen RDS.

    Attributes:
        name: Column name.
        ordered: The R ``ordered`` attribute of the original factor.
        levels: Every old level, including levels that never occur.
        observed: Old levels that appear at least once in the values.
        na_count: Number of NA values; NAs never occupy a category item.
        length: Original vector length, kept for reconciliation only.
    """

    name: str
    ordered: bool
    levels: tuple[str, ...]
    observed: frozenset[str]
    na_count: int
    length: int

    @property
    def unseen(self) -> tuple[str, ...]:
        """Levels that must be kept although they never occur."""
        return tuple(
            level for level in self.levels if level not in self.observed
        )


@dataclass(frozen=True)
class Assignment:
    """Final mapping record for one original level."""

    column: str
    original_level: str
    new_level: str
    fee: int
    candidate_index: int
    observed: bool


@dataclass(frozen=True)
class MappingResult:
    """Optimal mapping plus the actual shared dictionary it induces."""

    assignments: tuple[Assignment, ...]
    mapping: dict[str, dict[str, str]]
    dictionary: tuple[str, ...]
    positions: dict[str, int]
    ordering_edges: tuple[tuple[str, str], ...]
    total_fee: int

    def fee_lines(self) -> tuple[tuple[str, str, str, int], ...]:
        """Fee detail as ``(column, original level, new level, fee)``."""
        return tuple(
            (a.column, a.original_level, a.new_level, a.fee)
            for a in self.assignments
            if a.fee > 0
        )
