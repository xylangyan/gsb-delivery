"""Convenience entry module re-exporting the warehouse relocation engine.

Canonical implementation: :mod:`sqlite_transform.warehouse`.
"""

from sqlite_transform import warehouse as _core
from sqlite_transform.warehouse import *  # noqa: F401,F403

__all__ = list(_core.__all__)

for _exported_name in _core.__all__:
    globals()[_exported_name] = getattr(_core, _exported_name)

if __name__ == "__main__":
    raise SystemExit(_core.main())
