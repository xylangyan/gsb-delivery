"""Root pytest bootstrap: make the workspace root and ``src`` importable.

The package itself lives at the workspace root (``cangpan/``) and pydash is
installed editable from ``src/``.  This conftest keeps imports working when a
verifier collects tests from another directory or invokes pytest with an
explicit path.  It defines no fixtures and no hooks beyond path setup.
"""

from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent
for _path in (str(_ROOT), str(_ROOT / "src")):
    if _path not in sys.path:
        sys.path.insert(0, _path)
