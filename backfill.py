#!/usr/bin/env python3

# backfill.py - top-level entry shim for the reconciliation backfill feature
#
# The implementation lives in stdnum/backfill.py (the installed library
# module).  This file lets a caller at the repository root use
# ``import backfill`` or run ``python backfill.py`` directly.

from stdnum.backfill import (  # noqa: F401
    BackfillError,
    BackfillSpecError,
    BackfillVerificationError,
    Conflict,
    ExampleSheet,
    Receipt,
    RecordSpec,
    SlotReceipt,
    SlotSpec,
    VerifiedRow,
    backfill,
    backfill_batch,
    main,
    reconcile,
    reconcile_batch,
    run_demo,
    stream_checksum,
)

if __name__ == '__main__':
    raise SystemExit(main())
