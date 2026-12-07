"""Incremental correction entry point for DoubleRollingAggregate daily reports.

This is a convenience alias module for :mod:`adtk.daily_report`; the
implementation lives there and only depends on pandas/numpy.
"""

from .daily_report import (  # noqa: F401
    BatchUpdate,
    CorrectionDoubleRollingAggregate,
    DailyDoubleRollingReport,
    DoubleRollingCorrectionTracker,
    DoubleRollingIncrementalReport,
    IncrementalDoubleRollingAggregate,
    IncrementalDoubleRollingDailyReport,
    WindowSourceReport,
    coerce_report_time,
    coerce_report_value,
    reference_double_rolling_diff,
    reference_double_rolling_sides,
)

__all__ = [
    "BatchUpdate",
    "WindowSourceReport",
    "IncrementalDoubleRollingDailyReport",
    "IncrementalDoubleRollingAggregate",
    "DoubleRollingCorrectionTracker",
    "DoubleRollingIncrementalReport",
    "CorrectionDoubleRollingAggregate",
    "DailyDoubleRollingReport",
    "reference_double_rolling_diff",
    "reference_double_rolling_sides",
    "coerce_report_time",
    "coerce_report_value",
]
