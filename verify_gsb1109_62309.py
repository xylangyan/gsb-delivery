#!/usr/bin/env python3
"""Top-level entry point for the GSB1109-PERSONAL-62309 acceptance scenario.

Forwards all arguments to
``acceptance/gsb1109_62309/run_acceptance.py``. Example::

    .venv/bin/python verify_gsb1109_62309.py --keep --work /tmp/gsb62309
"""

from __future__ import annotations

import runpy
import sys
from pathlib import Path

ACCEPTANCE = (
    Path(__file__).resolve().parent
    / "acceptance"
    / "gsb1109_62309"
    / "run_acceptance.py"
)

if __name__ == "__main__":
    sys.argv[0] = str(ACCEPTANCE)
    runpy.run_path(str(ACCEPTANCE), run_name="__main__")
