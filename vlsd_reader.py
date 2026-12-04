"""Top-level compatibility shim for the MDF4 VLSD audit pickup path."""
from mdfreader.vlsd_pickup import *  # noqa: F401,F403
from mdfreader.vlsd_pickup import __all__ as _CORE_ALL

__all__ = list(_CORE_ALL)
