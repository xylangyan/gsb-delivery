"""Single-pass review of nested DAP sequences with bounded byte retention.

This subpackage is intentionally self-contained and read-only with respect to
the pydap protocol handlers. It reuses :class:`~pydap.handlers.lib.IterData`
as the shape of a local, single-shot source and adds:

* :mod:`pydap.review.streaming` -- the one-pass ledger shared by two views,
  field-scoped retention, a live source-byte budget and per-view release;
* :mod:`pydap.review.batching` -- upstream batch planning for long archives,
  using the known view conditions and maximum field lengths.
"""

from pydap.review.batching import BatchRequest, UpstreamPlanner
from pydap.review.streaming import (
    BudgetExceeded,
    HeldRecord,
    ParentSpec,
    RetainedField,
    StreamLedger,
    ViewSpec,
    byte_size,
    build_nested_template,
    make_streaming_source,
    run_review,
)

__all__ = [
    "BatchRequest",
    "BudgetExceeded",
    "HeldRecord",
    "ParentSpec",
    "RetainedField",
    "StreamLedger",
    "UpstreamPlanner",
    "ViewSpec",
    "byte_size",
    "build_nested_template",
    "make_streaming_source",
    "run_review",
]
