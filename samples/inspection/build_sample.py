#!/usr/bin/env python3
"""Build the city-inspection switchable-KML sample and run its readback checks.

Usage::

    .venv/bin/python samples/inspection/build_sample.py
    python3 samples/inspection/build_sample.py [--out DIR] [--verify-only]

The generated artifacts land in ``samples/inspection/output/``:

* ``inspection_S1-DAY-20261207.kml`` — day shift (overview + two east revisions
  with a rollback time segment),
* ``inspection_S2-NIGHT-20261207.kml`` — night shift (overview only),
* ``*.manifest.json`` — planned tiles/landmarks with source provenance,
* ``images/*.png`` — placeholder authorized source images,
* ``readback_report.txt`` — the local viewport/time readback verdict.
"""

from __future__ import annotations

import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[1]
for path in (str(REPO_ROOT), str(SCRIPT_DIR)):
    if path not in sys.path:
        sys.path.insert(0, path)

import scenario  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(scenario.main())
