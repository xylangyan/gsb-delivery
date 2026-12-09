"""Compatibility entry point (``stock`` / 库存) re-exporting Cangpan."""

from cangpan import *  # noqa: F401,F403
from cangpan import CangpanSystem, Inventory, Warehouse, read, get  # noqa: F401

__all__ = [name for name in dir() if not name.startswith("_")]
