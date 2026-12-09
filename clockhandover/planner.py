"""Ticket-governed planning: reference reconciliation, preserve-number
conflicts, phandle allocation and local countersign closure."""

from __future__ import annotations

from collections import OrderedDict
from typing import Any, Iterable

from .model import (
    ApprovalTicket,
    Countersign,
    HandoverPackage,
    ReferenceItem,
    WorkOrder,
    canonical_json,
    load_countersigns,
    load_tickets,
    now_iso,
    read_json,
)
from .orders import verify_work_order
from .treeaccess import AccessMeter, TreeAccess


class PlanNotReady(RuntimeError):
    """Raised when a plan cannot be materialized (conflict/blocked/invalid)."""

    def __init__(self, plan: dict[str, Any]):
        self.plan = plan
        super().__init__(
            f"plan status is '{plan.get('status')}'; "
            f"conflicts={len(plan.get('conflicts', []))} "
            f"blockers={len(plan.get('blockers', []))} "
            f"issues={len(plan.get('issues', []))}"
        )


def _as_countersign(value: Countersign | dict[str, Any]) -> Countersign:
    if isinstance(value, Countersign):
        return value
    return Countersign.from_dict(value)


def _load_branch_orders(package: HandoverPackage) -> list[tuple[Any, WorkOrder]]:
    pairs: list[tuple[Any, WorkOrder]] = []
    for branch in package.branches:
        order = WorkOrder.from_dict(read_json(package.order_path(branch)))
        pairs.append((branch, order))
    return pairs


def plan_package(
    package: HandoverPackage,
    extra_countersigns: Iterable[Countersign | dict[str, Any]] | None = None,
    meter: AccessMeter | None = None,
) -> dict[str, Any]:
    """Build the transfer plan for one handover package.

    Returns a JSON-serializable plan dict with status ``ready``, ``conflict``,
    ``blocked`` or ``invalid``.
    """
    meter = meter or AccessMeter()
    branch_orders = _load_branch_orders(package)
    orders = [order for _, order in branch_orders]
    order_by_id = {order.work_order_id: order for order in orders}
    order_index = {
        order.work_order_id: index for index, (_, order) in enumerate(branch_orders)
    }
    branch_by_order = {
        order.work_order_id: branch for branch, order in branch_orders
    }
    mount_by_tree = {
        branch.tree_id: branch.mount.rstrip("/") for branch, _ in branch_orders
    }

    tickets = load_tickets(package)
    countersigns = load_countersigns(package)
    if extra_countersigns:
        countersigns.extend(_as_countersign(cs) for cs in extra_countersigns)

    issues: list[dict[str, Any]] = []
    order_checks: list[dict[str, Any]] = []

    for branch, order in branch_orders:
        source_path = package.source_path(order.tree_id)
        mismatches = verify_work_order(source_path, order, meter=meter)
        order_checks.append({
            "work_order_id": order.work_order_id,
            "source_dtb": order.source_dtb,
            "item_count": len(order.items),
            "mismatch_count": len(mismatches),
            "mismatches": mismatches,
        })
        for mismatch in mismatches:
            issues.append({
                "kind": "work_order_dtb_mismatch",
                "work_order_id": order.work_order_id,
                "mismatch_kind": mismatch.get("kind"),
                **{key: value for key, value in mismatch.items() if key != "kind"},
            })

    tickets_by_id: dict[str, ApprovalTicket] = {}
    for ticket in tickets:
        if ticket.ticket_id in tickets_by_id:
            issues.append({"kind": "duplicate_ticket", "ticket_id": ticket.ticket_id})
        tickets_by_id[ticket.ticket_id] = ticket
        order = order_by_id.get(ticket.work_order_id)
        if order is None:
            issues.append({
                "kind": "ticket_unknown_work_order",
                "ticket_id": ticket.ticket_id,
                "work_order_id": ticket.work_order_id,
            })
            continue
        if order.tree_id != ticket.tree_id:
            issues.append({
                "kind": "ticket_tree_mismatch",
                "ticket_id": ticket.ticket_id,
                "ticket_tree": ticket.tree_id,
                "order_tree": order.tree_id,
            })
        for item_id in ticket.authorized_item_ids:
            item = order.item_by_id(item_id)
            if item is None:
                issues.append({
                    "kind": "ticket_unknown_item",
                    "ticket_id": ticket.ticket_id,
                    "item_id": item_id,
                })
            elif item.provider_identity != ticket.provider_identity:
                issues.append({
                    "kind": "ticket_item_provider_mismatch",
                    "ticket_id": ticket.ticket_id,
                    "item_id": item_id,
                    "ticket_provider": ticket.provider_identity,
                    "item_provider": item.provider_identity,
                })
        if ticket.preserve_phandle not in ticket.allowed_phandles:
            issues.append({
                "kind": "ticket_preserve_not_allowed",
                "ticket_id": ticket.ticket_id,
                "preserve_phandle": ticket.preserve_phandle,
                "allowed_phandles": ticket.allowed_phandles,
            })

    cs_by_ticket: dict[str, list[Countersign]] = OrderedDict()
    for countersign in countersigns:
        cs_by_ticket.setdefault(countersign.ticket_id, []).append(countersign)
        ticket = tickets_by_id.get(countersign.ticket_id)
        if ticket is None:
            issues.append({
                "kind": "countersign_unknown_ticket",
                "countersign_id": countersign.countersign_id,
                "ticket_id": countersign.ticket_id,
            })
            continue
        order = order_by_id.get(ticket.work_order_id)
        if order is None:
            continue
        for item_id in countersign.scope_item_ids:
            item = order.item_by_id(item_id)
            if item is None:
                issues.append({
                    "kind": "countersign_unknown_item",
                    "countersign_id": countersign.countersign_id,
                    "item_id": item_id,
                })
            elif item.provider_identity != ticket.provider_identity:
                issues.append({
                    "kind": "countersign_scope_provider_mismatch",
                    "countersign_id": countersign.countersign_id,
                    "item_id": item_id,
                    "ticket_provider": ticket.provider_identity,
                    "item_provider": item.provider_identity,
                })

    effective_allowed: dict[str, list[int]] = {}
    effective_scope: dict[str, set[str]] = {}
    cs_ids_by_ticket: dict[str, list[str]] = {}
    for ticket in tickets:
        allowed = list(ticket.allowed_phandles)
        scope = set(ticket.authorized_item_ids)
        cs_ids: list[str] = []
        for countersign in cs_by_ticket.get(ticket.ticket_id, []):
            allowed.extend(countersign.add_allowed_phandles)
            scope.update(countersign.scope_item_ids)
            cs_ids.append(countersign.countersign_id)
        effective_allowed[ticket.ticket_id] = sorted(set(allowed))
        effective_scope[ticket.ticket_id] = scope
        cs_ids_by_ticket[ticket.ticket_id] = cs_ids

    item_authority: dict[str, list[str]] = {
        item.item_id: [] for order in orders for item in order.items
    }
    for ticket in tickets:
        for item_id in effective_scope.get(ticket.ticket_id, set()):
            if item_id in item_authority:
                item_authority[item_id].append(ticket.ticket_id)

    groups: OrderedDict[str, dict[str, Any]] = OrderedDict()
    for order_index_value, order in enumerate(orders):
        for item in order.items:
            identity = item.provider_identity
            if identity is None:
                issues.append({
                    "kind": "unresolved_reference",
                    "work_order_id": order.work_order_id,
                    "item_id": item.item_id,
                    "consumer_source_path": item.consumer_source_path,
                    "property": item.property,
                    "cell_position": item.cell_position,
                    "phandle": item.phandle,
                })
                continue
            if identity not in groups:
                groups[identity] = {
                    "provider_identity": identity,
                    "tree_id": item.tree_id,
                    "source_dtb": item.source_dtb,
                    "source_dtb_path": str(package.source_path(item.tree_id)),
                    "provider_source_path": item.source_node_path,
                    "source_phandle": item.phandle,
                    "provider_param_cells": item.provider_param_cells,
                    "item_ids": [],
                    "consumer_paths": [],
                    "work_order_ids": set(),
                    "branch_ids": set(),
                    "ticket_ids": [],
                    "countersign_ids": [],
                    "preserve_phandle": None,
                    "allowed_numbers": [],
                }
            group = groups[identity]
            group["item_ids"].append(item.item_id)
            group["consumer_paths"].append(item.consumer_source_path)
            group["work_order_ids"].add(order.work_order_id)
            group["branch_ids"].add(branch_by_order[order.work_order_id].branch_id)

    for identity, group in groups.items():
        authority_tickets = sorted({
            ticket_id
            for item_id in group["item_ids"]
            for ticket_id in item_authority.get(item_id, [])
        })
        group["ticket_ids"] = authority_tickets
        if not authority_tickets:
            issues.append({
                "kind": "provider_without_approval",
                "provider_identity": identity,
                "item_ids": list(group["item_ids"]),
            })
            continue
        preserve_values = {
            tickets_by_id[ticket_id].preserve_phandle for ticket_id in authority_tickets
            if ticket_id in tickets_by_id
        }
        if len(preserve_values) > 1:
            issues.append({
                "kind": "ticket_preserve_conflict_within_provider",
                "provider_identity": identity,
                "preserve_values": sorted(preserve_values),
            })
        group["preserve_phandle"] = (
            next(iter(preserve_values)) if preserve_values else None
        )
        allowed: set[int] = set()
        for ticket_id in authority_tickets:
            allowed.update(effective_allowed.get(ticket_id, []))
        group["allowed_numbers"] = sorted(allowed)
        group["countersign_ids"] = sorted({
            cs_id
            for ticket_id in authority_tickets
            for cs_id in cs_ids_by_ticket.get(ticket_id, [])
        })

    for order in orders:
        for item in order.items:
            if item.item_id not in item_authority or not item_authority[item.item_id]:
                if item.provider_identity is not None:
                    issues.append({
                        "kind": "item_not_authorized",
                        "work_order_id": order.work_order_id,
                        "item_id": item.item_id,
                        "source_node_path": item.source_node_path,
                        "property": item.property,
                        "cell_position": item.cell_position,
                    })

    receive_access = TreeAccess.from_dtb(
        package.receive_path, meter=meter, label="receive"
    )
    receive_phandle_index = receive_access.build_phandle_index()
    locks = package.load_locks()
    locked_paths = set(locks["locked_node_paths"])
    locked_phandles = set(locks["locked_phandles"])
    occupancy: dict[int, dict[str, Any]] = {}
    for value, path in receive_phandle_index.items():
        occupancy[value] = {
            "receive_path": path,
            "phandle": value,
            "locked": path in locked_paths or value in locked_phandles,
        }

    conflicts = _detect_preserve_conflicts(groups, tickets_by_id, orders)

    # Group order is first-appearance order while walking branches and items,
    # which makes phandle allocation deterministic across reruns.
    ordered_groups = list(groups.values())
    used_numbers: set[int] = set(receive_phandle_index.keys())
    blockers: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    for group in ordered_groups:
        preserve = group["preserve_phandle"]
        allowed = group["allowed_numbers"]
        candidates: list[int] = []
        if preserve is not None and preserve in allowed:
            candidates.append(preserve)
        candidates.extend(number for number in sorted(allowed) if number not in candidates)
        chosen = next((number for number in candidates if number not in used_numbers), None)
        group["candidate_numbers"] = candidates
        if chosen is None:
            group["assigned_phandle"] = None
            group["assignment_kind"] = None
            occupant = occupancy.get(preserve) if preserve is not None else None
            if occupant is not None:
                blockers.append({
                    "kind": "number_occupied",
                    "requested_phandle": preserve,
                    "provider_identity": group["provider_identity"],
                    "source_dtb": group["source_dtb"],
                    "provider_source_path": group["provider_source_path"],
                    "ticket_ids": group["ticket_ids"],
                    "allowed_numbers": allowed,
                    "occupant": occupant,
                    "rule": (
                        "未锁的接收节点已有同号时，出件仅使用本批准允许的位置和编号；"
                        "不得改写既有接收节点或授权范围外的引用单元"
                    ),
                })
            else:
                blockers.append({
                    "kind": "no_available_approved_number",
                    "requested_phandle": preserve,
                    "provider_identity": group["provider_identity"],
                    "allowed_numbers": allowed,
                    "occupied_numbers": sorted(used_numbers),
                })
            continue
        used_numbers.add(chosen)
        group["assigned_phandle"] = chosen
        group["assignment_kind"] = (
            "preserved" if chosen == preserve else "approved_fallback"
        )
        group["number_authority_ticket_ids"] = [
            ticket_id for ticket_id in group["ticket_ids"]
            if chosen in effective_allowed.get(ticket_id, [])
        ]
        if group["assignment_kind"] == "approved_fallback":
            warnings.append({
                "kind": "preserve_number_unavailable_use_approved_alternative",
                "provider_identity": group["provider_identity"],
                "preserve_phandle": preserve,
                "assigned_phandle": chosen,
                "countersign_ids": group.get("countersign_ids", []),
            })

    unresolved_conflict_ids = {
        conflict["conflict_id"]
        for conflict in conflicts
        if any(
            groups.get(side["provider_identity"], {}).get("assigned_phandle") is None
            for side in conflict["sides"]
        )
    }
    for conflict in conflicts:
        conflict["resolved"] = conflict["conflict_id"] not in unresolved_conflict_ids
        if conflict["resolved"]:
            conflict["resolution"] = [
                {
                    "provider_identity": side["provider_identity"],
                    "assigned_phandle": groups[side["provider_identity"]]["assigned_phandle"],
                    "assignment_kind": groups[side["provider_identity"]]["assignment_kind"],
                    "countersign_ids": groups[side["provider_identity"]].get(
                        "countersign_ids", []
                    ),
                }
                for side in conflict["sides"]
            ]

    rewrites = _build_rewrites(
        branch_orders, groups, mount_by_tree, item_authority,
    )
    path_map = _build_path_map(groups, branch_orders, mount_by_tree)

    if issues:
        status = "invalid"
    elif any(group["assigned_phandle"] is None for group in groups.values()):
        failed_identities = {
            group["provider_identity"]
            for group in groups.values()
            if group["assigned_phandle"] is None
        }
        collision_failure = any(
            conflict["conflict_id"] in unresolved_conflict_ids
            and any(side["provider_identity"] in failed_identities
                    for side in conflict["sides"])
            for conflict in conflicts
        )
        status = "conflict" if collision_failure else "blocked"
    else:
        status = "ready"

    # A non-ready plan authorizes no writes: the projected cell edits stay
    # internal to the allocation trace, while the top-level rewrite set is
    # empty so no consumer can mistake a conflict/blocked plan for an issue.
    authorized_rewrites = rewrites if status == "ready" else []

    plan = {
        "schema": "gsb1109-clock-transfer-plan/v1",
        "case_id": package.case_id,
        "generated_at": now_iso(),
        "status": status,
        "receive_dtb": str(package.receive_path),
        "receive_phandle_occupancy": list(occupancy.values()),
        "assignments": [_public_group(group) for group in ordered_groups],
        "rewrites": authorized_rewrites,
        "projected_rewrites": rewrites,
        "path_map": path_map,
        "conflicts": conflicts,
        "blockers": blockers,
        "issues": issues,
        "warnings": warnings,
        "order_checks": order_checks,
        "access": meter.summary(),
        "counts": {
            "work_orders": len(orders),
            "reference_items": sum(len(order.items) for order in orders),
            "provider_groups": len(groups),
            "rewrites": len(authorized_rewrites),
            "projected_rewrites": len(rewrites),
            "conflicts": len(conflicts),
            "blockers": len(blockers),
            "issues": len(issues),
        },
    }
    return plan


def _build_rewrites(
    branch_orders: list[tuple[Any, WorkOrder]],
    groups: dict[str, dict[str, Any]],
    mount_by_tree: dict[str, str],
    item_authority: dict[str, list[str]],
) -> list[dict[str, Any]]:
    rewrites: list[dict[str, Any]] = []
    for branch, order in branch_orders:
        mount = branch.mount.rstrip("/")
        for item in order.items:
            group = groups.get(item.provider_identity or "")
            if group is None or group.get("assigned_phandle") is None:
                continue
            rewrites.append({
                "item_id": item.item_id,
                "work_order_id": order.work_order_id,
                "branch_id": branch.branch_id,
                "tree_id": item.tree_id,
                "consumer_source_path": item.consumer_source_path,
                "receive_consumer_path": _receive_path(mount, item.consumer_source_path),
                "source_node_path": item.source_node_path,
                "provider_identity": item.provider_identity,
                "receive_provider_path": _receive_path(mount, item.source_node_path),
                "property": item.property,
                "cell_position": item.cell_position,
                "entry_index": item.entry_index,
                "old_phandle": item.phandle,
                "new_phandle": group["assigned_phandle"],
                "param_values_preserved": list(item.param_values),
                "provider_param_cells": item.provider_param_cells,
                "authorized_by_ticket_ids": list(item_authority.get(item.item_id, [])),
                "countersign_ids": list(group.get("countersign_ids", [])),
            })
    return rewrites


def _public_group(group: dict[str, Any]) -> dict[str, Any]:
    return {
        "provider_identity": group["provider_identity"],
        "tree_id": group["tree_id"],
        "source_dtb": group["source_dtb"],
        "provider_source_path": group["provider_source_path"],
        "receive_provider_path": group.get("receive_provider_path"),
        "source_phandle": group["source_phandle"],
        "preserve_phandle": group["preserve_phandle"],
        "assigned_phandle": group["assigned_phandle"],
        "assignment_kind": group["assignment_kind"],
        "allowed_numbers": group["allowed_numbers"],
        "candidate_numbers": group["candidate_numbers"],
        "ticket_ids": group["ticket_ids"],
        "countersign_ids": group.get("countersign_ids", []),
        "number_authority_ticket_ids": group.get("number_authority_ticket_ids", []),
        "provider_param_cells": group["provider_param_cells"],
        "item_ids": list(group["item_ids"]),
        "consumer_source_paths": list(group["consumer_paths"]),
        "work_order_ids": sorted(group["work_order_ids"]),
        "branch_ids": sorted(group["branch_ids"]),
    }


def _detect_preserve_conflicts(
    groups: dict[str, dict[str, Any]],
    tickets_by_id: dict[str, ApprovalTicket],
    orders: list[WorkOrder],
) -> list[dict[str, Any]]:
    conflicts: list[dict[str, Any]] = []
    by_preserve: dict[int, list[dict[str, Any]]] = {}
    for group in groups.values():
        preserve = group["preserve_phandle"]
        if preserve is None or not group["ticket_ids"]:
            continue
        by_preserve.setdefault(preserve, []).append(group)
    for number, contesting in sorted(by_preserve.items()):
        if len(contesting) < 2:
            continue
        sides = []
        for group in sorted(contesting, key=lambda item: item["provider_identity"]):
            ticket_id = group["ticket_ids"][0]
            ticket = tickets_by_id.get(ticket_id)
            order = next(
                (order for order in orders if order.work_order_id in group["work_order_ids"]),
                None,
            )
            item_records = []
            if order is not None:
                for item_id in group["item_ids"]:
                    item = order.item_by_id(item_id)
                    if item is not None:
                        item_records.append({
                            "item_id": item.item_id,
                            "consumer_source_path": item.consumer_source_path,
                            "property": item.property,
                            "cell_position": item.cell_position,
                            "entry_index": item.entry_index,
                            "provider_param_cells": item.provider_param_cells,
                            "param_values": list(item.param_values),
                        })
            sides.append({
                "provider_identity": group["provider_identity"],
                "tree_id": group["tree_id"],
                "source_dtb": group["source_dtb"],
                "source_dtb_path": group["source_dtb_path"],
                "provider_source_path": group["provider_source_path"],
                "source_clock_node": group["provider_source_path"],
                "source_phandle": group["source_phandle"],
                "provider_param_cells": group["provider_param_cells"],
                "work_order_id": order.work_order_id if order else None,
                "work_order_source_dtb": order.source_dtb if order else group["source_dtb"],
                "reference_items": item_records,
                "ticket": {
                    "ticket_id": ticket.ticket_id if ticket else ticket_id,
                    "status": ticket.status if ticket else "unknown",
                    "signer": ticket.signer if ticket else None,
                    "signed_at": ticket.signed_at if ticket else "",
                    "preserve_phandle": ticket.preserve_phandle if ticket else number,
                    "allowed_phandles": list(ticket.allowed_phandles) if ticket else [],
                    "authorized_item_ids": list(ticket.authorized_item_ids) if ticket else [],
                    "note": ticket.note if ticket else "",
                },
            })
        conflicts.append({
            "conflict_id": f"PC-{number}",
            "kind": "preserve_phandle_collision",
            "requested_phandle": number,
            "message": (
                f"两座来自不同 DTB 的真实时钟节点各自持有独立批准票，"
                f"都要求在接收树保 phandle {number}；同一接收树内 phandle 必须唯一，"
                "两个不同提供者不能借同一个号。"
            ),
            "sides": sides,
        })
    return conflicts


def _receive_path(mount: str, source_path: str) -> str:
    return mount.rstrip("/") + source_path


def _build_path_map(
    groups: dict[str, dict[str, Any]],
    branch_orders: list[tuple[Any, WorkOrder]],
    mount_by_tree: dict[str, str],
) -> list[dict[str, Any]]:
    path_map: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for group in groups.values():
        mount = mount_by_tree.get(group["tree_id"], "")
        receive_path = _receive_path(mount, group["provider_source_path"])
        group["receive_provider_path"] = receive_path
        key = ("provider", group["provider_identity"])
        if key not in seen:
            seen.add(key)
            path_map.append({
                "kind": "provider",
                "tree_id": group["tree_id"],
                "source_dtb": group["source_dtb"],
                "source_path": group["provider_source_path"],
                "receive_path": receive_path,
                "provider_identity": group["provider_identity"],
                "assigned_phandle": group["assigned_phandle"],
            })
    for branch, order in branch_orders:
        mount = branch.mount.rstrip("/")
        for item in order.items:
            key = ("consumer", item.consumer_source_path, order.work_order_id)
            if key in seen:
                continue
            seen.add(key)
            path_map.append({
                "kind": "consumer",
                "tree_id": item.tree_id,
                "source_dtb": item.source_dtb,
                "source_path": item.consumer_source_path,
                "receive_path": _receive_path(mount, item.consumer_source_path),
                "work_order_id": order.work_order_id,
                "branch_id": branch.branch_id,
            })
    return path_map


def compute_local_closure(
    package: HandoverPackage,
    countersign: Countersign | dict[str, Any],
    meter: AccessMeter | None = None,
) -> dict[str, Any]:
    """Compute the truly implicated valid scope of one local countersign.

    The closure is seeded from the countersigned ticket's provider and then
    expanded through work-order reference identity to every item sharing that
    real clock (including co-consumers on other branches).  Only the named
    source paths are resolved; unrelated tree branches are never entered.
    """
    meter = meter or AccessMeter()
    cs = _as_countersign(countersign)
    branch_orders = _load_branch_orders(package)
    orders = [order for _, order in branch_orders]
    tickets = load_tickets(package)
    ticket = next((item for item in tickets if item.ticket_id == cs.ticket_id), None)
    if ticket is None:
        raise ValueError(f"countersign references unknown ticket '{cs.ticket_id}'")

    seed_identities = {ticket.provider_identity}
    seed_item_ids = set(ticket.authorized_item_ids) | set(cs.scope_item_ids)

    closure_items: list[ReferenceItem] = []
    for order in orders:
        for item in order.items:
            if item.provider_identity in seed_identities:
                closure_items.append(item)

    closure_item_ids = [item.item_id for item in closure_items]
    closure_order_ids = sorted({item.work_order_id for item in closure_items})
    order_to_branch = {
        order.work_order_id: branch.branch_id for branch, order in branch_orders
    }
    affected_branch_ids = sorted({
        order_to_branch[order_id] for order_id in closure_order_ids
        if order_id in order_to_branch
    })
    shared_expansion = sorted(set(closure_item_ids) - seed_item_ids)
    invalid_items = [
        item.item_id for item in closure_items if not item.resolved
    ]
    valid_branch_ids = [
        branch_id for branch_id in affected_branch_ids
        if not any(
            item.work_order_id
            for item in closure_items
            if order_to_branch.get(item.work_order_id) == branch_id
            and not item.resolved
        )
    ]

    access_cache: dict[str, TreeAccess] = {}
    touched_paths: list[dict[str, str]] = []
    for item in closure_items:
        if item.tree_id not in access_cache:
            access_cache[item.tree_id] = TreeAccess.from_dtb(
                package.source_path(item.tree_id), meter=meter,
                label=item.tree_id,
            )
        access = access_cache[item.tree_id]
        if item.source_node_path:
            provider_node = access.resolve(item.source_node_path)
            touched_paths.append({
                "tree_id": item.tree_id,
                "role": "provider",
                "path": item.source_node_path,
                "found": str(provider_node is not None),
            })
        consumer_node = access.resolve(item.consumer_source_path)
        touched_paths.append({
            "tree_id": item.tree_id,
            "role": "consumer",
            "path": item.consumer_source_path,
            "found": str(consumer_node is not None),
        })

    return {
        "schema": "gsb1109-local-countersign-closure/v1",
        "countersign_id": cs.countersign_id,
        "ticket_id": cs.ticket_id,
        "seed_provider_identities": sorted(seed_identities),
        "seed_item_ids": sorted(seed_item_ids),
        "affected_item_ids": closure_item_ids,
        "affected_order_ids": closure_order_ids,
        "affected_branch_ids": affected_branch_ids,
        "affected_valid_branch_ids": valid_branch_ids,
        "shared_clock_expansion_item_ids": shared_expansion,
        "invalid_item_ids": invalid_items,
        "scope_rule": (
            "局部补签只影响真实牵连的有效分支；共用同一真实时钟的其它引用"
            "随提供者一并纳入，未关联的其它树枝不进入本次判断的访问集合"
        ),
        "touched_paths": touched_paths,
        "access": meter.summary(),
    }


def plan_digest(plan: dict[str, Any]) -> str:
    from .model import sha256_bytes
    return sha256_bytes(canonical_json(plan))
