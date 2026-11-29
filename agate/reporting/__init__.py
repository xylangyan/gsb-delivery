"""
Versioned, compressed archives and traceable percentile daily reports.

This subpackage supports daily reports built on :class:`.Percentiles`:

* :class:`.ArchiveStore` keeps two archives (a master and a backup) as
  compressed segments and issues immutable versions under mapping and
  correction orders.
* :class:`.DailyReport` and :class:`.ReportRegistry` publish and re-open
  reports, including reports that can no longer be traced to source records.
* :class:`.PercentileResult` and :class:`.Origin` record exactly which
  original indices and revisions a percentile was taken from.
"""

from agate.reporting.archive import (
    ArchiveStore,
    Correction,
    DEFAULT_READ_LIMIT,
    MappingEntry,
    MAX_SEGMENTS_PER_ORDER,
    ReadLimitExceeded,
    Segment,
    Version,
)
from agate.reporting.provenance import Origin, PercentileResult
from agate.reporting.reports import (
    DailyReport,
    ReportRegistry,
    Traceability,
    percentile_report_for_table,
)

__all__ = [
    'ArchiveStore',
    'Correction',
    'DEFAULT_READ_LIMIT',
    'DailyReport',
    'MappingEntry',
    'MAX_SEGMENTS_PER_ORDER',
    'Origin',
    'PercentileResult',
    'ReadLimitExceeded',
    'ReportRegistry',
    'Segment',
    'Traceability',
    'Version',
    'percentile_report_for_table',
]
