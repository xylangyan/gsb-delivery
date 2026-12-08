#!/usr/bin/env python3
"""Standalone entry point for MDF clock-segment reconciliation.

Thin wrapper around ``mdfreader.clockrecon.cli`` so the tool can be invoked
directly from a checkout without installing the package::

    python tools/clock_reconcile.py make-reference examples/clock-reconcile
    python tools/clock_reconcile.py reconcile /path/to/case --out result/
    python tools/clock_reconcile.py inspect roll.mf4
    python tools/clock_reconcile.py bench --records 8000000
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mdfreader.clockrecon.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
