"""Joint scheduling for two pavilions that keep memorial days on both the
Gregorian and Hebrew calendars.

The subpackage turns incoming commemoration tickets into one task book that
both pavilions can execute.  It is built on top of :mod:`pyluach.dates` so the
original memorial day can always be shown in either calendar, including the
Adar/Adar II resolution in leap years.

Contents
--------
* :class:`MemorialDay`
* :class:`BoundaryTransition`
* :class:`OperatingWindow`
* :class:`Closure` and :class:`ClosureTicket`
* :class:`Permit`
* :class:`VisitRequest`
* :class:`LedgerVersion`
* :class:`PavilionRegistry`
* :class:`JointScheduler`, :class:`Assignment`, :class:`ScheduleBook`
"""

from pyluach.scheduling.records import (
    MemorialDay,
    BoundaryTransition,
    OperatingWindow,
    Closure,
    ClosureTicket,
    Permit,
    VisitRequest,
    LedgerVersion,
)
from pyluach.scheduling.registry import PavilionRegistry
from pyluach.scheduling.scheduler import (
    Assignment,
    ScheduleBook,
    JointScheduler,
)

__all__ = [
    'MemorialDay',
    'BoundaryTransition',
    'OperatingWindow',
    'Closure',
    'ClosureTicket',
    'Permit',
    'VisitRequest',
    'LedgerVersion',
    'PavilionRegistry',
    'Assignment',
    'ScheduleBook',
    'JointScheduler',
]
