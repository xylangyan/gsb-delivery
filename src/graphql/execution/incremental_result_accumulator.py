"""Accumulate incremental execution results on the client.

This module re-exports the accumulator from
:mod:`graphql.execution.incremental.incremental_result_accumulator`.
"""

from __future__ import annotations

from .incremental.incremental_result_accumulator import (
    IncrementalResultAccumulator,
    IncrementalResultEvent,
    accumulate_incremental_results,
)

__all__ = [
    "IncrementalResultAccumulator",
    "IncrementalResultEvent",
    "accumulate_incremental_results",
]
