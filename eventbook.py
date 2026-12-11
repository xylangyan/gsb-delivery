"""Top-level compatibility shim for the Uproot event register (事件册).

The canonical implementation lives in :mod:`uproot.eventbook`; this module
re-exports its public API so that a workspace-level ``import eventbook`` works
when the working directory is the repository root (for example from a black-box
verifier command). The scenario builders are re-exported as well.
"""

from __future__ import annotations

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parent / "src"
if _SRC.is_dir() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from uproot.eventbook import *  # noqa: E402,F403
from uproot.eventbook import (  # noqa: E402
    Approval,
    Assignment,
    BasketReadTrace,
    CalibrationRegistry,
    CalibrationSeed,
    CalibrationSourceSpec,
    CalRow,
    CellRecord,
    ClaimSpec,
    CompatibilityGraph,
    EventBook,
    EventBookResult,
    EventRegister,
    RegisterResult,
    build_event_book,
    build_event_register,
    create_event_book,
    iter_event_batches,
)
from uproot.eventbook_scenarios import (  # noqa: E402
    BASKET_PROFILES,
    build_route_roll,
    build_small_roll,
    generate_small_roll_files,
    run_all,
)

__all__ = [
    "BASKET_PROFILES",
    "Approval",
    "Assignment",
    "BasketReadTrace",
    "CalRow",
    "CalibrationRegistry",
    "CalibrationSeed",
    "CalibrationSourceSpec",
    "CellRecord",
    "ClaimSpec",
    "CompatibilityGraph",
    "EventBook",
    "EventBookResult",
    "EventRegister",
    "RegisterResult",
    "build_event_book",
    "build_event_register",
    "build_route_roll",
    "build_small_roll",
    "create_event_book",
    "generate_small_roll_files",
    "iter_event_batches",
    "run_all",
]
