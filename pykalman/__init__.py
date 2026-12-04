"""Python implementations of Kalman Filters and Kalman Smoothers.

Inference methods for state-space estimation in continuous spaces.
"""

__version__ = "0.11.2"

from .split import (
    Boundary,
    Reel,
    SplitReelEMResult,
    WorkOrder,
    em_split_reels,
    make_work_order,
    smooth_split_reels,
)
from .standard import KalmanFilter
from .unscented import AdditiveUnscentedKalmanFilter, UnscentedKalmanFilter

__all__ = [
    "KalmanFilter",
    "AdditiveUnscentedKalmanFilter",
    "UnscentedKalmanFilter",
    "Reel",
    "Boundary",
    "WorkOrder",
    "SplitReelEMResult",
    "make_work_order",
    "smooth_split_reels",
    "em_split_reels",
    "datasets",
    "sqrt",
]
