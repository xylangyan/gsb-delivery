#!/usr/bin/env python3
"""Standalone entry point for the filelock batch-release local acceptance sample.

Usage:
    .venv/bin/python run_batch_acceptance.py [--root DIR]

Exits non-zero if any acceptance check fails.  The sample builds real A/B/C
lock files, a symlink alias for A, an approved alias manifest, immutable
release versions, an atomic release pointer and a work-order ledger inside the
given root (or a fresh temp directory).
"""

from __future__ import annotations

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parent / "src"
if _SRC.is_dir() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from samples.batch_release.scenarios import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
