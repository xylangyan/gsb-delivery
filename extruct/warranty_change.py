"""Warranty change-order module alias.

The canonical implementation is :mod:`extruct.warranty`.
"""

from extruct.warranty import *  # noqa: F401,F403
from extruct.warranty import (  # noqa: F401
    ChangeReceipt,
    ChangeSet,
    WarrantyLedger,
    diff_archives,
)
