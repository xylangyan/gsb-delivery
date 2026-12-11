"""Alternative import path for the slice-based re-review entry point.

The primary implementation lives in :mod:`validify.slice_review`; this module
re-exports the public API under the ``slice_validation`` name.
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
