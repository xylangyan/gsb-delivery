"""Compatibility entry point for the Cangpan warehouse system.

The canonical implementation lives in the :mod:`cangpan` package; this module
re-exports the full public API so callers using the conventional
``warehouse`` module name work unchanged.
"""

from cangpan import *  # noqa: F401,F403
from cangpan import (  # noqa: F401
    CangpanSystem,
    Cangpan,
    Warehouse,
    WarehouseSystem,
    WarehouseDisk,
    Inventory,
    InventorySystem,
    InventoryRegistry,
    InventoryLedger,
    create_system,
    build_warehouse,
    load_inventory,
    VersionedCatalog,
    SourceLedger,
    SignLedger,
    ReferenceRegistry,
    MoveRegistry,
    ReportBook,
    read,
    get,
    parse_path,
    PathRef,
    MoveState,
    ReferenceState,
    ObjectState,
)

__all__ = [name for name in dir() if not name.startswith("_")]
