"""Top-level compatibility entry point for the warehouse relocation engine.

The canonical implementation lives in :mod:`sqlite_transform.warehouse`; this
module re-exports its complete public API so black-box checks can import
either ``warehouse`` or ``sqlite_transform.warehouse``.
"""

from sqlite_transform import warehouse as _core
from sqlite_transform.warehouse import *  # noqa: F401,F403

__all__ = list(_core.__all__)

for _exported_name in _core.__all__:
    globals()[_exported_name] = getattr(_core, _exported_name)
