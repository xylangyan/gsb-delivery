"""Task-id compatibility entry point for GSB1109."""

from cangpan import *  # noqa: F401,F403
from cangpan import CangpanSystem, Cangpan, Warehouse, Inventory, create_system  # noqa: F401

__all__ = [name for name in dir() if not name.startswith("_")]
