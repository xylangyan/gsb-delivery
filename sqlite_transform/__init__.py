"""sqlite-transform package.

The warehouse relocation engine is imported lazily so that running
``python -m sqlite_transform.warehouse`` and importing the legacy CLI stay
lightweight.
"""

__version__ = "1.2.1"

_WAREHOUSE_EXPORTS = {
    "Approval",
    "ApprovalBlocked",
    "ApprovalError",
    "BlockedReport",
    "Conflict",
    "ConstraintViolationError",
    "Coordinate",
    "DuplicateTargetError",
    "InvalidApprovalError",
    "Plan",
    "PlannedStep",
    "Precedence",
    "Receipt",
    "Slot",
    "WaitEdge",
    "WarehouseEngine",
    "WarehouseError",
    "apply_approval",
    "create_database",
    "warehouse_main",
    "multi_field_write",
    "plan_approval",
    "prompt_spec",
    "query_item_versions",
    "run_work_orders",
    "submit_approval",
    "Warehouse",
    "LocationManager",
    "RelocationPlanner",
    "ApprovalEngine",
    "TicketTracker",
    "relocate",
    "move_items",
    "submit_order",
    "apply_order",
    "execute_approval",
    "run_approval",
    "publish_approval",
    "plan_relocation",
    "query_by_item",
    "get_item_versions",
    "find_blocked_report",
}

__all__ = sorted(_WAREHOUSE_EXPORTS) + ["__version__"]


def __getattr__(name):
    if name in _WAREHOUSE_EXPORTS:
        from . import warehouse as _warehouse

        if name == "warehouse_main":
            return _warehouse.main
        return getattr(_warehouse, name)
    raise AttributeError("module {!r} has no attribute {!r}".format(__name__, name))
