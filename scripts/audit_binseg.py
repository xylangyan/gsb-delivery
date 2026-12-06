#!/usr/bin/env python3
"""Offline archive-review entry for the legacy Binseg condition report.

Runs the fixed hand-checkable worked example
``[0, 0, 10, 0, 0]`` with ``min_size=1``, ``jump=1`` and integer penalties
``0..50`` when invoked without arguments::

    python scripts/audit_binseg.py

The same entry forwards all arguments to ``ruptures.audit``, e.g.::

    python scripts/audit_binseg.py review --signal 0,0,10,0,0 \
        --min-size 1 --jump 1 --pen-low 0 --pen-high 50 --check
    python scripts/audit_binseg.py query --signal 0,0,10,0,0 --pen 20 --json
"""

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if _SRC.is_dir() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from ruptures.audit import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
