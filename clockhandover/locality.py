"""Empirical locality probe: local countersign access must not grow with
unrelated tree branches."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .model import Countersign, load_orders, load_package, now_iso
from .planner import compute_local_closure
from .treeaccess import AccessMeter
from .fixtures import build_solo_a_package


def growth_probe(work_dir: str | Path,
                 sizes: tuple[int, ...] = (10, 200, 4000)) -> dict[str, Any]:
    work = Path(work_dir)
    work.mkdir(parents=True, exist_ok=True)
    runs: list[dict[str, Any]] = []
    for size in sizes:
        pkg_dir = work / f"solo-a-unrelated-{size}"
        build_solo_a_package(pkg_dir, unrelated_nodes=size)
        package = load_package(pkg_dir)
        order = load_orders(package)[0]
        countersign = Countersign(
            countersign_id=f"CS-GROWTH-{size}",
            ticket_id="TICKET-A",
            scope_item_ids=[item.item_id for item in order.items],
            add_allowed_phandles=[18],
            signer="locality-probe",
            signed_at=now_iso(),
            reason="measure access against unrelated branch growth",
        )
        meter = AccessMeter()
        closure = compute_local_closure(package, countersign, meter=meter)
        entered = closure["access"]["entered_paths"]
        runs.append({
            "unrelated_node_count": size,
            "child_inspections": closure["access"]["child_inspections"],
            "event_count": closure["access"]["event_count"],
            "resolved_path_count": closure["access"]["resolved_path_count"],
            "entered_path_count": len(entered),
            "entered_paths": entered,
            "touched_unrelated_paths": [
                path for path in entered if path.startswith("/unrelated")
            ],
            "affected_branch_ids": closure["affected_branch_ids"],
            "affected_item_count": len(closure["affected_item_ids"]),
            "shared_expansion_item_ids": closure["shared_clock_expansion_item_ids"],
        })
    base = runs[0]
    invariant = all(
        run["child_inspections"] == base["child_inspections"]
        and run["event_count"] == base["event_count"]
        and run["entered_path_count"] == base["entered_path_count"]
        and not run["touched_unrelated_paths"]
        for run in runs
    )
    return {
        "schema": "gsb1109-locality-growth-probe/v1",
        "sizes": list(sizes),
        "runs": runs,
        "access_independent_of_unrelated_growth": invariant,
        "rule": (
            "局部补签判断只解析真实牵连闭包内的路径；未关联树枝从 N 增长到 M "
            "不改变 child_inspections/event_count/entered_paths"
        ),
    }
