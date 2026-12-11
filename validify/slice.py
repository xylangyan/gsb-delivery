"""Short alias module for the slice-based re-review API.

The implementation lives in :mod:`validify.slice_review`; this module provides
the shorter ``validify.slice`` import path.
"""

from .slice_review import (
    SliceCredential,
    SliceReviewError,
    reopen_receipt,
    review_batch,
    review_cut,
    review_cuts,
    review_slice,
    review_slices,
    validate_cut,
    validate_slice,
)

__all__ = [
    "SliceCredential",
    "SliceReviewError",
    "reopen_receipt",
    "review_batch",
    "review_cut",
    "review_cuts",
    "review_slice",
    "review_slices",
    "validate_cut",
    "validate_slice",
]
