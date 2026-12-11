"""Revision-aware reconciliation ledger for source-date corrections.

Public entry points:

* :func:`parse_source_date` / :class:`DateProvenance` -- keep SQL NULL and the
  MySQL zero date as distinct source states;
* :class:`ReconciliationEngine` -- receipt-backed, restart-safe ingestion and
  official-ledger projection;
* :class:`LedgerStore` -- durable SQLite history, receipts and checkpoints;
* :func:`run_canonical_scenario` -- the A/B/C acceptance scenario.

Run the built-in scenario with ``python -m revision_ledger scenario``.
"""

from .dates import (
    ZERO_DATE,
    ZERO_DATETIME,
    DateProvenance,
    SourceDate,
    business_day_of,
    is_mysql_zero_date,
    parse_source_date,
)
from .engine import (
    LegacyCleanseResult,
    PageIngestResult,
    ReconciliationEngine,
    RunReport,
    legacy_cleanse,
    legacy_forward_cursor_skips_earlier_correction,
)
from .model import OfficialItem, Page, ReadReceipt, ResumePosition, SourceRevision
from .scenario import TASK_ID, run_canonical_scenario
from .source import ReadInterrupted, ScriptedSource, SourceReader, paginate_revisions
from .store import LedgerStore

__version__ = "1.0.0"

__all__ = [
    "ZERO_DATE",
    "ZERO_DATETIME",
    "DateProvenance",
    "SourceDate",
    "business_day_of",
    "is_mysql_zero_date",
    "parse_source_date",
    "LegacyCleanseResult",
    "PageIngestResult",
    "ReconciliationEngine",
    "RunReport",
    "legacy_cleanse",
    "legacy_forward_cursor_skips_earlier_correction",
    "OfficialItem",
    "Page",
    "ReadReceipt",
    "ResumePosition",
    "SourceRevision",
    "TASK_ID",
    "run_canonical_scenario",
    "ReadInterrupted",
    "ScriptedSource",
    "SourceReader",
    "paginate_revisions",
    "LedgerStore",
    "__version__",
]
