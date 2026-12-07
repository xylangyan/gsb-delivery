"""Pytest bootstrap for the GSB1109 delivery package.

The cfgrib checkout is installed editable, but the task's ``grib_delivery``
package lives at the repository root; make that root importable under both
``python -m pytest`` and the console ``pytest`` entry point.
"""

import sys
from pathlib import Path

_REPOSITORY_ROOT = Path(__file__).resolve().parent
if str(_REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPOSITORY_ROOT))
