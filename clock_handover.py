#!/usr/bin/env python3
"""Entry point for the GSB1109-PERSONAL-62384 clock handover engine.

Examples:
    python clock_handover.py demo --workdir scenario/clock-handover
    python clock_handover.py gen-fixtures --dir /tmp/clock-pkg
    python clock_handover.py list-orders --package scenario/clock-handover/package-main
    python clock_handover.py plan --package scenario/clock-handover/package-main
    python clock_handover.py apply --package scenario/clock-handover/package-main \
        --out-dir scenario/clock-handover/out-main
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from clockhandover.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
