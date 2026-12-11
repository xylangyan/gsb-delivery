#!/usr/bin/env python3
"""Entry point for the GSB1109-PERSONAL-62510 receiving scenario.

Runs the full TTP receiving-template scenario (multi-field joins with
per-field separators, swapped-order template equivalence, duplicate remark
first-wins, embedded check subgroup with attribution, stamp-gated publication
and exactly-once acceptance receipts) and prints a JSON report.

Exit code 0 means every stated invariant holds.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from receiving.scenario import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
