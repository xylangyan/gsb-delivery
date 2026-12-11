"""Ensure the workspace root is importable for task-specific tests.

The TTP checkout is the code under test and the ``receiving`` reference
package lives at the workspace root; inserting it here makes both importable
regardless of the interpreter or the directory pytest was launched from.
"""

import sys
from pathlib import Path

WORKSPACE_ROOT = Path(__file__).resolve().parents[1]
if str(WORKSPACE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_ROOT))
