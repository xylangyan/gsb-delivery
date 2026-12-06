"""Alias entry point for the offline Binseg report review.

The implementation lives in :mod:`ruptures.audit`; this module provides the
short ``ruptures.review`` import path used by the archive review workflow::

    from ruptures.review import review_binseg, AuditSheet

    report = review_binseg([0, 0, 10, 0, 0], 0, 50, min_size=1, jump=1)
    print(report.intervals.pass_intervals)   # [(0, 13), (40, 50)]
    print(report.intervals.fail_intervals)   # [(14, 39)]
"""

from ruptures.audit import (
    CANONICAL_JUMP,
    CANONICAL_MIN_SIZE,
    CANONICAL_PEN_HIGH,
    CANONICAL_PEN_LOW,
    CANONICAL_SIGNAL,
    AuditReport,
    AuditSheet,
    BinsegChain,
    Candidate,
    ChainStep,
    DynpCheck,
    IntInterval,
    IntervalReport,
    PenaltyVerdict,
    RoundingReport,
    Witness,
    as_integer_samples,
    compute_breakpoint_costs,
    enumerate_partitions_by_k,
    exact_segment_cost,
    grid_cuts,
    main,
    parse_signal_text,
    record_binseg_chain,
    render_text_report,
    review_binseg,
)

__all__ = [
    "CANONICAL_JUMP",
    "CANONICAL_MIN_SIZE",
    "CANONICAL_PEN_HIGH",
    "CANONICAL_PEN_LOW",
    "CANONICAL_SIGNAL",
    "AuditReport",
    "AuditSheet",
    "BinsegChain",
    "Candidate",
    "ChainStep",
    "DynpCheck",
    "IntInterval",
    "IntervalReport",
    "PenaltyVerdict",
    "RoundingReport",
    "Witness",
    "as_integer_samples",
    "compute_breakpoint_costs",
    "enumerate_partitions_by_k",
    "exact_segment_cost",
    "grid_cuts",
    "main",
    "parse_signal_text",
    "record_binseg_chain",
    "render_text_report",
    "review_binseg",
]
