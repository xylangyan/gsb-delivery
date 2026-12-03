"""GSB-1109 archive solver: announcement selection and effective calendars.

The package implements the replay rules from the GSB1109 hotline-closure
archive task:

* original holidays keep their own ids and a fixed makeup order;
* candidate announcements either insert one temporary closure before makeup
  computation or cancel one holiday's makeup while keeping the original day;
* a single announcement is adopted atomically across every region it applies
  to;
* makeup slots are resolved with the holidays library's original
  ``ObservedHolidayBase._get_next_workday`` rule against the custom source
  calendar, and an already occupied workday is never reused;
* the answer is the minimum-cardinality announcement set explaining every
  signed check; ties are resolved by the earliest announcement id order.
"""

from .model import (
    Announcement,
    Check,
    Instance,
    Region,
    Holiday,
    normalize_instance,
)
from .replay import LedgerEntry, RegionReplay, replay_region
from .solver import SolveResult, solve_instance, diagnose_conflicts

__all__ = [
    "Announcement",
    "Check",
    "Instance",
    "Region",
    "Holiday",
    "normalize_instance",
    "LedgerEntry",
    "RegionReplay",
    "replay_region",
    "SolveResult",
    "solve_instance",
    "diagnose_conflicts",
]
