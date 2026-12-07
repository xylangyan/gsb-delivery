"""Alias module for :mod:`configupdater.organize`.

The offline organizing entry point lives in :mod:`configupdater.organize`; this
module re-exports its public API under the plural-less ``organizer`` name for
callers that prefer that import path.
"""

from __future__ import annotations

from .organize import (
    Anchor,
    Diagnostic,
    Expectation,
    MovableBlock,
    MoveRecord,
    Observation,
    OrganizeError,
    Organizer,
    OrganizeResult,
    ReaderSpec,
    Socket,
    StepReport,
    StepSpec,
    Ticket,
    TicketReport,
    WorkOrder,
    main,
    organize,
    organize_ini,
    organize_work_order,
)

__all__ = [
    "Anchor",
    "Diagnostic",
    "Expectation",
    "MovableBlock",
    "MoveRecord",
    "Observation",
    "OrganizeError",
    "OrganizeResult",
    "Organizer",
    "ReaderSpec",
    "Socket",
    "StepReport",
    "StepSpec",
    "Ticket",
    "TicketReport",
    "WorkOrder",
    "main",
    "organize",
    "organize_ini",
    "organize_work_order",
]
