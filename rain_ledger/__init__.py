"""rain_ledger — exact two-calendar rainfall settlement ledger.

Implements the approved noleap monthly-report caliber with cftime 360_day
source rows aligned by month-relative proportional position, roster priority
merge, versioned editions (signed base + corrections), and lazy periodic
long-archive expansion.

Quick start::

    from rain_ledger import Date, QueryWindow, Roster, SourceRecord, StaticTable, Version, settle

See ``RAIN_LEDGER.md`` for the full semantics and ``python -m rain_ledger.demo``
for the worked samples from the specification.
"""

from .calendars import (
    CAL_360,
    CAL_NOLEAP,
    Date,
    coord_to_date,
    date_coord,
    format_coord,
    map_coord,
    month_length,
    normalize_calendar,
    split_at_month_boundaries,
    window_month_labels,
)
from .engine import SettlementReport, UsageLine, settle
from .model import (
    Correction,
    QueryWindow,
    Roster,
    SourceRecord,
    StaticTable,
    Version,
    as_fraction,
)
from .repeats import RepeatCatalog, RepeatSpec, TemplateItem

__all__ = [
    "CAL_360",
    "CAL_NOLEAP",
    "Date",
    "coord_to_date",
    "date_coord",
    "format_coord",
    "map_coord",
    "month_length",
    "normalize_calendar",
    "split_at_month_boundaries",
    "window_month_labels",
    "SettlementReport",
    "UsageLine",
    "settle",
    "Correction",
    "QueryWindow",
    "Roster",
    "SourceRecord",
    "StaticTable",
    "Version",
    "as_fraction",
    "RepeatCatalog",
    "RepeatSpec",
    "TemplateItem",
]

__version__ = "1.0.0"
