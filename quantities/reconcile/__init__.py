"""Versioned reconciliation engine for volume flow-meter readings.

This subpackage reconciles flow-meter readings registered in different
volume units.  The true (actual) volume of a reading differs from the
indicated volume by two signed, volume-dimensioned contributions:

* a *correction* shared by every reading covered by the same calibration
  ticket (the ticket declares the allowed interval and the meters /
  readings it actually covers), and
* an individual *deviation* granted to that reading alone.

Calibration tickets and total tickets are versioned.  Requests return
exact, independently reachable lower and upper endpoints; every endpoint
carries a full reading-by-reading witness that simultaneously satisfies
every applicable calibration and total ticket.

The arithmetic is exact (rational) so correlated corrections cancel
exactly in differences instead of producing the over-wide intervals
obtained when jointly calibrated meters are treated as independent.
"""

from .engine import ReconciliationEngine
from .model import (
    CalibrationTicket,
    Reading,
    Status,
    TotalTicket,
)
from .store import VersionedStore

__all__ = [
    "ReconciliationEngine",
    "VersionedStore",
    "CalibrationTicket",
    "TotalTicket",
    "Reading",
    "Status",
]
