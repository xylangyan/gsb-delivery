"""Shared level-dictionary mapping for multiple RDS factor columns."""

from __future__ import annotations

from .model import (
    Assignment,
    Candidate,
    ColumnSpec,
    LevelApproval,
    MappingResult,
    MappingUnsatisfiableError,
)
from .rds_reader import read_columns, read_factor_column, reconcile
from .solver import solve_mapping

__all__ = [
    "Assignment",
    "Candidate",
    "ColumnSpec",
    "LevelApproval",
    "MappingResult",
    "MappingUnsatisfiableError",
    "read_columns",
    "read_factor_column",
    "reconcile",
    "solve_mapping",
]
