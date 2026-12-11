#!/usr/bin/env python3
"""Thin repository-root entry point for the inspection patrol scenario.

The implementation lives in :mod:`inspection_patrol.cli`; this script
keeps the documented direct invocation working:

    .venv/bin/python run_inspection_scenario.py [--output REPORT.json]
                                                 [--no-load]
"""

from __future__ import annotations

from inspection_patrol.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
