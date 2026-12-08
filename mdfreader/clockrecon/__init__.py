"""Clock-segment aware MDF inspection reconciliation.

This subpackage reconstructs the true within-tolerance intervals of two MDF
inspection rounds from the *originally signed clock segments* rather than from
a naive plot of local clock seconds.  It provides:

* :class:`~mdfreader.clockrecon.mdf_window.WindowedMDF` -- bounded-memory,
  windowed re-reading of real MDF4 volumes via ``pread``;
* :mod:`mdfreader.clockrecon.ledger` -- signed clock-segment ledger, reset
  anchoring and supersession (late calibration, local re-sign);
* :mod:`mdfreader.clockrecon.compare` -- segmented comparison, interval
  classification, report-claim evaluation and old-report replay;
* :mod:`mdfreader.clockrecon.caseio` -- tolerant discovery/loading of a case
  directory (MDF volumes + old/new reports + segment/withdrawal manifests);
* :mod:`mdfreader.clockrecon.reference_case` -- a deterministic reference case
  exercising every trap described in the GSB1109-PERSONAL-62345 brief.

The public entry point for command line use is
``python -m mdfreader.clockrecon.cli`` (or ``tools/clock_reconcile.py``).
"""

from .model import (
    REASON_BATCH_SWITCH,
    REASON_BOUNDARY,
    REASON_INCOMPARABLE_INVALID,
    REASON_INCOMPARABLE_MISSING,
    REASON_INCOMPARABLE_UNANCHORED,
    REASON_WITHDRAWN,
    Tolerance,
)
from .mdf_window import GroupLayout, WindowedMDF
from .ledger import SegmentLedger, build_ledger
from .compare import reconcile_case, replay_report, evaluate_claims
from .caseio import load_case_dir, CaseBundle
from .reference_case import build_reference_case, EXPECTED_REFERENCE

__all__ = [
    "REASON_BATCH_SWITCH",
    "REASON_BOUNDARY",
    "REASON_INCOMPARABLE_INVALID",
    "REASON_INCOMPARABLE_MISSING",
    "REASON_INCOMPARABLE_UNANCHORED",
    "REASON_WITHDRAWN",
    "Tolerance",
    "GroupLayout",
    "WindowedMDF",
    "SegmentLedger",
    "build_ledger",
    "reconcile_case",
    "replay_report",
    "evaluate_claims",
    "load_case_dir",
    "CaseBundle",
    "build_reference_case",
    "EXPECTED_REFERENCE",
]

__version__ = "1.0.0"
