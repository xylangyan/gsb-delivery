"""Local reconciliation entry point for legacy BSON receipt archives.

Public API:

* :class:`~reconcile.model.CaseBundle` / :class:`~reconcile.model.Ticket`
  plain-data model;
* :func:`~reconcile.engine.solve` -- pure evidence-driven enumeration;
* :class:`~reconcile.archive.LongArchive` -- range-registered long archive;
* :func:`~reconcile.report.render_result` /
  :func:`~reconcile.report.render_statement_with_tickets` -- reports;
* :func:`~reconcile.cli.main` -- ``python -m reconcile`` entry.
"""
from .archive import LongArchive, load_case_file, load_evidence_file
from .book import EvidenceBook, load_evidence
from .engine import ReconciliationResult, World, solve, solve_many
from .model import (
    ATTRIBUTION,
    POINT_INTERVAL,
    RECEIPT_INTERVAL,
    CaseBundle,
    Device,
    Point,
    Receipt,
    Ticket,
    point_ref,
    parse_point_ref,
)
from .report import render_result, render_statement_with_tickets
from .timebase import bson_utc_ms, corrected_bson_ms

__all__ = [
    "LongArchive",
    "load_case_file",
    "load_evidence_file",
    "EvidenceBook",
    "load_evidence",
    "ReconciliationResult",
    "World",
    "solve",
    "solve_many",
    "CaseBundle",
    "Device",
    "Point",
    "Receipt",
    "Ticket",
    "ATTRIBUTION",
    "POINT_INTERVAL",
    "RECEIPT_INTERVAL",
    "point_ref",
    "parse_point_ref",
    "render_result",
    "render_statement_with_tickets",
    "bson_utc_ms",
    "corrected_bson_ms",
]

__version__ = "1.0.0"
