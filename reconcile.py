# -*- coding: utf-8 -*-
"""
Top-level convenience entry point for the warehouse reconciliation engine.

The canonical implementation lives in :mod:`edn_format.reconcile` (core,
standard-library only) and :mod:`edn_format.edn_source` (EDN source tracing
and case loading).  This module re-exports the public API so that scripts and
tests can simply ``import reconcile`` from the repository root.
"""
from __future__ import absolute_import

from edn_format.reconcile import (  # noqa: F401
    Admission,
    Case,
    ConflictReport,
    CoreMember,
    DataIssue,
    DatePrecision,
    DateSpan,
    DayDomain,
    InvalidPreciseDate,
    QueryResult,
    Receipt,
    ReconciliationReport,
    ScopeFilter,
    Sign,
    SignCheck,
    SourceLocation,
    WorkOrder,
    Witness,
    item_possible_segments,
    parse_precise_date,
    reconcile_case,
    reconcile_edn,
    reconcile_edn_file,
    render_text,
    report_to_jsonable,
    verify_witness,
    work_order_bounds,
)
from edn_format.edn_source import (  # noqa: F401
    load_case_dir,
    load_case_file,
    load_case_paths,
    load_case_text,
    extract_inst_literals,
)

__all__ = [
    "Admission", "Case", "ConflictReport", "CoreMember", "DataIssue",
    "DatePrecision", "DateSpan", "DayDomain", "InvalidPreciseDate",
    "QueryResult", "Receipt", "ReconciliationReport", "ScopeFilter", "Sign",
    "SignCheck", "SourceLocation", "WorkOrder", "Witness",
    "item_possible_segments", "parse_precise_date", "reconcile_case",
    "reconcile_edn", "reconcile_edn_file", "render_text",
    "report_to_jsonable", "verify_witness", "work_order_bounds",
    "load_case_dir", "load_case_file", "load_case_paths", "load_case_text",
    "extract_inst_literals",
]
