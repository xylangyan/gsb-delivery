#!/usr/bin/env python3
"""Rebuild and check the GSB1109 A/B/C/D worked example.

Equivalent to ``.venv/bin/python -m grib_delivery demo`` but runnable
directly from this directory. All generated volumes, manifests and reports
land in ``../../delivery_output/gsb1109_abcd/``.
"""

import sys
from pathlib import Path

_WORKSPACE_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_WORKSPACE_ROOT))

from grib_delivery.example import run_all  # noqa: E402

if __name__ == "__main__":
    outcomes = run_all(_WORKSPACE_ROOT / "delivery_output" / "gsb1109_abcd")
    failed = [outcome.tag for outcome in outcomes if not outcome.ok]
    for outcome in outcomes:
        print(
            f"{outcome.tag:14s} volumes={outcome.result.plan.volume_count} "
            f"partition={outcome.result.plan.partition_group_ids()} ok={outcome.ok}"
        )
    raise SystemExit(1 if failed else 0)
