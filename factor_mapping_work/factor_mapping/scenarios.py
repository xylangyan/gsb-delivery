"""Concrete scenarios for the two three-tier columns and their variants.

The narrative columns are both ordered factors:

* ``col1`` has old levels ``S < M < L``.
* ``col2`` has old levels ``small < Large < Medium`` (the stored order is
  the approval order, not the natural English size order).

``S`` and ``small`` are pre-approved only to ``s``. ``col1``'s ``M``/``L``
are restricted to ``m``/``l``. ``col2``'s ``Large``/``Medium`` may reuse
``l``/``m`` for free or introduce the paid aliases ``l2``/``m2``.

Every scenario writes short frozen RDS fixtures through :mod:`factory` and
returns their paths together with the approval table. Tests and the report
only read the frozen files through :mod:`rds_reader`, so nothing about the
in-memory construction leaks into the solver.
"""

from __future__ import annotations

from pathlib import Path

from .factory import write_factor_rds
from .model import Candidate, LevelApproval

FIXTURE_DIR = Path(__file__).resolve().parent.parent / "fixtures"

COL1 = "col1"
COL2 = "col2"
COL3 = "col3"
COL4 = "col4"

ALIAS_FEE = 5
CHEAP_L2_FEE = 1


def build_fixtures() -> dict[str, Path]:
    """Write every frozen RDS fixture and return their paths."""
    FIXTURE_DIR.mkdir(parents=True, exist_ok=True)
    paths: dict[str, Path] = {}

    short_col1 = ["S", "M", None, "L", "S", "M", "L", "L"]
    paths[f"{COL1}_short"] = _write(
        f"{COL1}_short.rds",
        short_col1,
        ["S", "M", "L"],
        ordered=True,
    )

    long_col1 = (
        ["S"] * 8000 + ["M"] * 8000 + [None] * 100 + ["L"] * 7900
    )
    paths[f"{COL1}_long"] = _write(
        f"{COL1}_long.rds",
        long_col1,
        ["S", "M", "L"],
        ordered=True,
    )

    paths[COL2] = _write(
        f"{COL2}.rds",
        ["small", "Large", None, "small", "Medium", "Medium", "Large"],
        ["small", "Large", "Medium"],
        ordered=True,
    )

    # col3a: xl never occurs and does not block any split.
    paths[f"{COL3}_open"] = _write(
        f"{COL3}_open.rds",
        ["xs", "s", "m", None, "l", "s"],
        ["xs", "s", "m", "l", "xl"],
        ordered=True,
    )

    # col3b: l2 and xl never occur; its m -> l2 ordering edge blocks the
    # otherwise cheap plan of sending col2's Large to l2.
    paths[f"{COL3}_blocking"] = _write(
        f"{COL3}_blocking.rds",
        ["xs", "m", None, "m", "xs"],
        ["xs", "m", "l2", "xl"],
        ordered=True,
    )

    # Unordered column reusing display strings S/M as independent levels.
    paths[COL4] = _write(
        f"{COL4}.rds",
        ["S", None, "M", "S", "M"],
        ["S", "M"],
        ordered=False,
    )
    return paths


def _write(
    filename: str,
    values: list[str | None],
    levels: list[str],
    *,
    ordered: bool,
) -> Path:
    path = FIXTURE_DIR / filename
    write_factor_rds(path, values, levels, ordered=ordered)
    return path


def _approval(
    column: str,
    level: str,
    candidates: list[tuple[str, int]],
) -> LevelApproval:
    return LevelApproval(
        column=column,
        original_level=level,
        candidates=tuple(
            Candidate(new_level=name, fee=fee) for name, fee in candidates
        ),
    )


def base_approvals(
    *,
    l2_fee: int = ALIAS_FEE,
    m2_fee: int = ALIAS_FEE,
    allow_l2: bool = True,
    allow_m2: bool = True,
) -> list[LevelApproval]:
    """Approval table for the two narrative columns.

    Keyword flags model later signed orders that force shared items.
    """
    large_candidates = [("l", 0)]
    if allow_l2:
        large_candidates.append(("l2", l2_fee))
    medium_candidates = [("m", 0)]
    if allow_m2:
        medium_candidates.append(("m2", m2_fee))

    return [
        _approval(COL1, "S", [("s", 0)]),
        _approval(COL1, "M", [("m", 0)]),
        _approval(COL1, "L", [("l", 0)]),
        _approval(COL2, "small", [("s", 0)]),
        _approval(COL2, "Large", large_candidates),
        _approval(COL2, "Medium", medium_candidates),
    ]


def open_col3_approvals() -> list[LevelApproval]:
    """Free catalog for the non-blocking five-level ordered column."""
    return [
        _approval(COL3, level, [(level, 0)])
        for level in ("xs", "s", "m", "l", "xl")
    ]


def blocking_col3_approvals() -> list[LevelApproval]:
    """Catalog for the ordered column whose unseen l2 level blocks a split."""
    return [
        _approval(COL3, "xs", [("xs", 0)]),
        _approval(COL3, "m", [("m", 0)]),
        _approval(COL3, "l2", [("l2", 0)]),
        _approval(COL3, "xl", [("xl", 0)]),
    ]


def unordered_col4_approvals() -> list[LevelApproval]:
    """Same display strings as col1, but independent original levels."""
    return [
        _approval(COL4, "S", [("s2", 0)]),
        _approval(COL4, "M", [("m2", 0)]),
    ]


SCENARIOS = (
    "A_free_tiers",
    "B_cheap_l2",
    "C_large_forced_shared",
    "D_both_forced_shared",
    "E_unseen_blocks_cheap_split",
    "F_unordered_column",
)
