"""Compatibility module for batch excerpt selection.

The implementation lives in :mod:`pyunormalize.excerpt`; this module re-exports
the same public objects for callers that use a plural module name.
"""

from pyunormalize.excerpt import (
    Excerpt,
    ExcerptAssignment,
    ExcerptConflict,
    ExcerptError,
    ExcerptResult,
    NoUsableExcerpt,
    batch_excerpt,
    batch_excerpts,
    batch_segments,
    excerpt_batch,
    extract_excerpts,
    extract_segments,
    select_excerpt,
    select_excerpt_batch,
    select_excerpts,
    select_segments,
    verify,
)

__all__ = (
    "Excerpt",
    "ExcerptAssignment",
    "ExcerptConflict",
    "ExcerptError",
    "ExcerptResult",
    "NoUsableExcerpt",
    "batch_excerpt",
    "batch_excerpts",
    "batch_segments",
    "excerpt_batch",
    "extract_excerpts",
    "extract_segments",
    "select_excerpt",
    "select_excerpt_batch",
    "select_excerpts",
    "select_segments",
    "verify",
)
