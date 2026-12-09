"""Top-level alias for :mod:`pyformlang.label_issuance`.

The implementation lives inside the pyformlang package; this shim makes the
same API importable as a standalone ``label_issuance`` package from the
workspace root (which is on ``sys.path`` for the project virtualenv and for
pytest).
"""

import sys as _sys

import pyformlang.label_issuance as _implementation

_sys.modules[__name__] = _implementation
