"""Pytest bootstrap: make the workspace root importable for the local package.

The repository's editable install only maps the ``stdnum`` package; the
``cabinet_isbn`` domain package lives at the workspace root. This conftest is
loaded by pytest regardless of invocation directory and keeps
``import cabinet_isbn`` working in ``tests/``.
"""

import sys
from pathlib import Path

WORKSPACE_ROOT = Path(__file__).resolve().parent
if str(WORKSPACE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_ROOT))
