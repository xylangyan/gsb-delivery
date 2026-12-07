#!/usr/bin/env python3
"""Top-level entry point for the GSB1109 GRIB volume delivery planner.

Usage:
    .venv/bin/python run_gsb1109.py demo
    .venv/bin/python run_gsb1109.py run --registry <groups.json> --output <dir>
    .venv/bin/python run_gsb1109.py verify --manifest <delivery_manifest.json>
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from grib_delivery.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
