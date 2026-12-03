"""Warranty archive module alias.

The canonical implementation is :mod:`extruct.warranty`; this module re-exports
its public surface for callers that prefer the ``warranty_archive`` name.
"""

from extruct.warranty import *  # noqa: F401,F403
from extruct.warranty import (  # noqa: F401
    ArchiveView,
    ChangeReceipt,
    WarrantyLedger,
    build_archive,
    diff_archives,
)
