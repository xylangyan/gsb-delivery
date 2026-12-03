"""Offline sign-off (核签) view for a ClickHouse Native ``Nullable(Time64(9))`` column.

The package adds an offline certification layer beside the unchanged default
driver reading.  It preserves the true nanosecond ticks and the Nullable bitmap
for every original row, records the exact format each grading machine can
produce, verifies scale-9 write-back, and applies per (version, block, physical
row, machine, format) signing licenses.
"""

from time64_signoff.core import (
    DAY_TICKS,
    MACHINE_CLOCK,
    MACHINE_DURATION,
    CertView,
    LicenseLedger,
    RowRecord,
    Time64Codec,
    audit_rows,
    load_ledger_json,
)

__version__ = "1.0.0"

__all__ = [
    "DAY_TICKS",
    "MACHINE_CLOCK",
    "MACHINE_DURATION",
    "CertView",
    "LicenseLedger",
    "RowRecord",
    "Time64Codec",
    "audit_rows",
    "load_ledger_json",
]
