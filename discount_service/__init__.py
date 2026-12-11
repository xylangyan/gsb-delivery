"""Approved-discount inventory service.

Serves one consistent, versioned view of approved discounts from an Excel
workbook to two kinds of clients:

- web clients asking for formatted display values inside narrow windows
  (e.g. C3:D3 or C4:D4), and
- settlement clients asking for the underlying numbers.

Merged ranges resolve to their anchor even when the anchor sits outside the
requested window; truly blank cells are reported distinctly. Approvals are
published atomically as new file versions; rejected approvals never publish.
"""

from .store import DiscountStore, Version
from .approvals import ApprovalRejected

__all__ = ["DiscountStore", "Version", "ApprovalRejected"]

__version__ = "1.0.0"
