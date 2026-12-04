#!/usr/bin/env python3
"""Regenerate all GSB1109-PERSONAL-60032 dispatch artifacts.

Usage:
    .venv/bin/python run_dispatch.py
    python3 run_dispatch.py   # uses stdlib zoneinfo + pyluach from src/

The script inserts ``src/`` on ``sys.path`` so the bundled pyluach snapshot
and the ``dispatch`` package are importable regardless of the active env.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from dispatch.pipeline import build_pipeline  # noqa: E402


def main() -> int:
    result = build_pipeline()
    sched = result["schedule"]
    print(f"[ok] ledger {result['ledger_id']}")
    print(f"[ok] Q1 Hebrew range queries + Tisha/Esther native fast_day checks")
    print(f"[ok] Q2 UTC/timezone open-range queries")
    print(f"[ok] {len(sched)} executable appointments:")
    for appt in sched:
        print(
            f"     - {appt['appointment_id']}: {appt['order_label']} "
            f"{appt['start_utc']} -> {appt['end_utc']} "
            f"({appt['sender']['site_id']} -> {appt['receiver']['site_id']}, "
            f"courier {appt['courier_id']})"
        )
    conflicts = result["whole_batch_courier_conflicts"]
    print(f"[ok] whole-batch courier conflicts: {len(conflicts)}")
    print(f"[ok] report: {ROOT / 'outputs' / 'DISPATCH_REPORT.md'}")
    return 0 if not conflicts else 1


if __name__ == "__main__":
    raise SystemExit(main())
