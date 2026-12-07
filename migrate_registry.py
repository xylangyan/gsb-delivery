#!/usr/bin/env python3
"""Root-level entry point for the registry migration tool.

Allows invoking the CLI without installing the package or changing
``PYTHONPATH``::

    .venv/bin/python migrate_registry.py build \\
        --archive data/small_sheet.jsonl \\
        --revision data/revision_withdraw_a.json \\
        --outdir deliverables

The module-style invocation ``python -m registry_migration`` from the
workspace root is equivalent.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from registry_migration.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
