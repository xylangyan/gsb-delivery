#!/usr/bin/env python3
"""Root entry point for the croparchive toolkit.

Runs the package CLI with the workspace root on ``sys.path`` so it works
without installation::

    python crop_archive.py demo --out examples/demo_run
    python crop_archive.py build --audit audit.json --out delivery/v1
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from croparchive.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
