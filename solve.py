#!/usr/bin/env python3
"""Convenience entry point for the GSB1109-PERSONAL-59933 spot-check task.

Runs the full canonical scenario (A/B small sample products for the two
reading programs, source ledgers, signed-prefix handoff acceptance, pending
records and the long-file cache demo) and writes every artifact under
``deliverables/``.

Usage:
    python solve.py [--out DIR]
    python -m spotcheck build --sheet deliverables/sample/review_sheet.json --reader jia
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from spotcheck.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:] or ["demo"]))
