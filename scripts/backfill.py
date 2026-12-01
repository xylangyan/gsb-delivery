#!/usr/bin/env python3

# backfill.py - command line entry point for reconciliation-only backfill
#
# This is a thin wrapper around stdnum.backfill so the entry point can be
# invoked directly from a source checkout without installing the package.

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from stdnum.backfill import main  # noqa: E402

if __name__ == '__main__':
    raise SystemExit(main())
