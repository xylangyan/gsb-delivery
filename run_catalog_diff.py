#!/usr/bin/env python3
"""Run the tiny catalog batch differential scenario (GSB1109-PERSONAL-60171).

This is a convenience wrapper around ``validify.diff_catalog.demo``. It runs the
five-step XML comparison through the offline differential entry point, checks the
acceptance expectations and writes ``validify/diff_catalog/sample_diff_report.json``.

Usage from the repository root::

    .venv/bin/python run_catalog_diff.py
"""

from validify.diff_catalog.demo import run_demo

if __name__ == "__main__":
    raise SystemExit(run_demo())
