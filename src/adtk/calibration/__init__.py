"""Module for calibration-aware review of paired anomaly events.

Given anomaly events reported by multiple probes, a shift window, the start
time difference between two segments, and a calibration sheet of clock
offsets, this module finds all start times of the first segment for which
both segments are fully covered by anomaly events of every probe in
reference time.

"""
from ._calibration import (
    STATUS_CALIBRATION_INFEASIBLE,
    STATUS_NO_FEASIBLE_START,
    STATUS_OK,
    PairedEventReview,
    review_paired_events,
)

__all__ = [
    "review_paired_events",
    "PairedEventReview",
    "STATUS_OK",
    "STATUS_CALIBRATION_INFEASIBLE",
    "STATUS_NO_FEASIBLE_START",
]
