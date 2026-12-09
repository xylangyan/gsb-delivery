"""Materialize a ready plan into the receive DTB plus signed manifest."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pyfdt.pyfdt import FdtPropertyWords

from .model import (
    SCHEMA_PRODUCT,
    canonical_json,
    now_iso,
    sha256_bytes,
    sha256_file,
    write_json,
)
from .planner import PlanNotReady
from .treeaccess import AccessMeter, TreeAccess, attach_clone_at


def materialize(
    package: Any,
    plan: dict[str, Any],
    out_dir: str | Path,
    meter: AccessMeter | None = None,
) -> dict[str, Any]:
    """Copy approved providers/consumers into the receive tree and rewrite
    only the authorized phandle cells, then write DTB/DTS/manifest."""
    if plan.get("status") != "ready":
        raise PlanNotReady(plan)

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    meter = meter or AccessMeter()

    plan_path = write_json(out / "plan.json", plan)

    target = TreeAccess.from_dtb(package.receive_path, meter=meter, label="receive-out")
    source_cache: dict[str, TreeAccess] = {}

    def source_access(tree_id: str) -> TreeAccess:
        if tree_id not in source_cache:
            source_cache[tree_id] = TreeAccess.from_dtb(
                package.source_path(tree_id), meter=meter, label=tree_id
            )
        return source_cache[tree_id]

    for entry in plan.get("path_map", []):
        source = source_access(entry["tree_id"]).resolve(entry["source_path"])
        if source is None:
            raise ValueError(
                f"source path vanished during materialization: "
                f"{entry['tree_id']}:{entry['source_path']}"
            )
        attach_clone_at(target.fdt, source, entry["receive_path"], meter=meter)

    for assignment in plan["assignments"]:
        provider_node = target.resolve(assignment["receive_provider_path"])
        if provider_node is None:
            raise ValueError(
                f"migrated provider missing: {assignment['receive_provider_path']}"
            )
        target.set_words(provider_node, "phandle", [int(assignment["assigned_phandle"])])

    for rewrite in plan["rewrites"]:
        consumer_node = target.resolve(rewrite["receive_consumer_path"])
        if consumer_node is None:
            raise ValueError(
                f"migrated consumer missing: {rewrite['receive_consumer_path']}"
            )
        prop = target.get_property(consumer_node, rewrite["property"])
        if not isinstance(prop, FdtPropertyWords):
            raise ValueError(
                f"reference property '{rewrite['property']}' is not a word array at "
                f"{rewrite['receive_consumer_path']}"
            )
        words = list(prop.words)
        position = int(rewrite["cell_position"])
        if words[position] != rewrite["old_phandle"]:
            raise ValueError(
                f"cell at {rewrite['receive_consumer_path']}:"
                f"{rewrite['property']}[{position}] is {words[position]}, "
                f"expected source phandle {rewrite['old_phandle']}"
            )
        words[position] = int(rewrite["new_phandle"])
        target.set_words(consumer_node, rewrite["property"], words)

    dtb_bytes = target.to_dtb_bytes()
    dtb_name = "receive.handover.dtb"
    dts_name = "receive.handover.dts"
    dtb_path = out / dtb_name
    dts_path = out / dts_name
    dtb_path.write_bytes(dtb_bytes)
    dts_path.write_text(target.fdt.to_dts(), encoding="utf-8")

    manifest = {
        "schema": SCHEMA_PRODUCT,
        "case_id": plan.get("case_id", package.case_id),
        "product_id": None,
        "created_at": now_iso(),
        "input_receive": {
            "path": str(package.receive_path),
            "sha256": sha256_file(package.receive_path),
        },
        "output_dtb": {
            "path": dtb_name,
            "sha256": sha256_bytes(dtb_bytes),
            "bytes": len(dtb_bytes),
        },
        "output_dts": {"path": dts_name},
        "plan_file": {"path": "plan.json", "sha256": sha256_file(plan_path)},
        "plan_status": plan["status"],
        "assignments": plan["assignments"],
        "rewrites": plan["rewrites"],
        "path_map": plan["path_map"],
        "conflicts": plan.get("conflicts", []),
        "warnings": plan.get("warnings", []),
        "approvals": _approval_summary(plan),
        "traceability": {
            "source_to_receive": [
                {
                    "tree_id": entry["tree_id"],
                    "source_dtb": entry["source_dtb"],
                    "source_path": entry["source_path"],
                    "receive_path": entry["receive_path"],
                    "kind": entry["kind"],
                }
                for entry in plan["path_map"]
            ],
            "reference_mapping": [
                {
                    "item_id": rewrite["item_id"],
                    "work_order_id": rewrite["work_order_id"],
                    "source_node_path": rewrite["source_node_path"],
                    "property": rewrite["property"],
                    "cell_position": rewrite["cell_position"],
                    "source_phandle": rewrite["old_phandle"],
                    "receive_provider_path": rewrite["receive_provider_path"],
                    "receive_consumer_path": rewrite["receive_consumer_path"],
                    "receive_phandle": rewrite["new_phandle"],
                    "provider_param_cells": rewrite["provider_param_cells"],
                    "param_values_preserved": rewrite["param_values_preserved"],
                    "authorized_by_ticket_ids": rewrite["authorized_by_ticket_ids"],
                    "countersign_ids": rewrite["countersign_ids"],
                }
                for rewrite in plan["rewrites"]
            ],
        },
        "seal": None,
        "access": meter.summary(),
    }
    manifest_path = write_json(out / "manifest.json", manifest)
    return {
        "out_dir": out,
        "dtb_path": dtb_path,
        "dts_path": dts_path,
        "manifest_path": manifest_path,
        "manifest": manifest,
        "dtb_sha256": manifest["output_dtb"]["sha256"],
        "access": meter.summary(),
    }


def _approval_summary(plan: dict[str, Any]) -> list[dict[str, Any]]:
    seen: dict[str, dict[str, Any]] = {}
    for assignment in plan.get("assignments", []):
        for ticket_id in assignment.get("ticket_ids", []):
            seen.setdefault(ticket_id, {
                "ticket_id": ticket_id,
                "provider_identity": assignment["provider_identity"],
                "preserve_phandle": assignment["preserve_phandle"],
                "assigned_phandle": assignment["assigned_phandle"],
                "countersign_ids": list(assignment.get("countersign_ids", [])),
            })
    return list(seen.values())


def seal_manifest(manifest_path: str | Path, signer: str = "clock-approval-board") -> dict[str, Any]:
    """Attach a content seal to a product manifest (signing)."""
    manifest_path = Path(manifest_path)
    with open(manifest_path, "r", encoding="utf-8") as handle:
        manifest = json.load(handle)
    unsigned = {key: value for key, value in manifest.items() if key != "seal"}
    digest = sha256_bytes(canonical_json(unsigned))
    manifest["seal"] = {
        "signer": signer,
        "signed_at": now_iso(),
        "algorithm": "sha256-canonical-json",
        "digest": digest,
        "output_dtb_sha256": manifest["output_dtb"]["sha256"],
    }
    write_json(manifest_path, manifest)
    return manifest
