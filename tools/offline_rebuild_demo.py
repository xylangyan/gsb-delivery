#!/usr/bin/env python3
"""Run the GSB1109 offline reconstruction short-example walkthrough.

The walkthrough builds the brief's three-seat CC type-6 scenario, prints the
per-seat feasible raw-code intervals before/after the float review spot
check, emits the (0, 1, 2) witness with the shared offset, and re-pairs the
delivered codes through mdfreader's native type-6 converter while checking
position, validity and reset handling.

Usage:
    python tools/offline_rebuild_demo.py
    python -m mdfreader.offline_rebuild --demo
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mdfreader.offline_rebuild import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main(["--demo"]))
