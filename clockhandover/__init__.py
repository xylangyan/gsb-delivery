"""Clock handover work-order engine.

Implements ticket-governed phandle preservation and transfer of clock
references between independent DTB source trees and a receive tree.
"""

from .model import (
    ApprovalTicket,
    Countersign,
    HandoverPackage,
    PackageLoadError,
    ReferenceItem,
    WorkOrder,
    canonical_json,
    load_countersigns,
    load_orders,
    load_package,
    load_tickets,
    now_iso,
    sha256_bytes,
    sha256_file,
    write_json,
)
from .treeaccess import AccessMeter, TreeAccess, clone_subtree
from .orders import build_work_order, verify_work_order, render_order_table
from .planner import PlanNotReady, compute_local_closure, plan_package
from .transfer import materialize, seal_manifest
from .verify import verify_product
from .fixtures import build_scenario, make_receive_fdt, make_source_a_fdt, make_source_b_fdt
from .demo import run_demo

__version__ = "1.0.0"

__all__ = [
    "ApprovalTicket",
    "Countersign",
    "HandoverPackage",
    "PackageLoadError",
    "ReferenceItem",
    "WorkOrder",
    "canonical_json",
    "load_countersigns",
    "load_orders",
    "load_package",
    "load_tickets",
    "now_iso",
    "sha256_bytes",
    "sha256_file",
    "write_json",
    "AccessMeter",
    "TreeAccess",
    "clone_subtree",
    "build_work_order",
    "verify_work_order",
    "render_order_table",
    "PlanNotReady",
    "compute_local_closure",
    "plan_package",
    "materialize",
    "seal_manifest",
    "verify_product",
    "build_scenario",
    "make_receive_fdt",
    "make_source_a_fdt",
    "make_source_b_fdt",
    "run_demo",
]
