# -*- coding: utf-8 -*-
"""Compatibility entry point for the sealed-break inspection ledger.

The canonical implementation lives in :mod:`jenkspy.audit`; this module
re-exports the same public API under the ``inspection`` naming.
"""
from .audit import *  # noqa: F401,F403
from . import audit as _audit

__all__ = list(getattr(_audit, "__all__", []))
