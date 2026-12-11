"""
    ulid.compare
    ~~~~~~~~~~~~

    Compatibility entry point for the two-station ULID printing comparison.

    The implementation lives in :mod:`ulid.reconcile`; this module re-exports
    its public API so callers can import the comparison workflow under the
    ``compare`` name.
"""
from .reconcile import *  # noqa: F401,F403
from . import reconcile as _reconcile

__all__ = list(_reconcile.__all__)
