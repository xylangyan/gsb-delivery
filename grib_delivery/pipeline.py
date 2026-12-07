"""End-to-end delivery pipeline: register -> inventory -> plan -> copy -> verify -> report."""

from __future__ import annotations

import datetime as _dt
import json
import platform
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import eccodes

from . import __version__
from .constraints import family_signature
from .inventory import (
    Batch,
    load_registry,
    registry_to_dict,
    resolve_registry,
)
from .planner import Plan, plan_partition
from .report import render_report
from .timeutils import format_step, iso_utc
from .verify import verify_delivery
from .writer import volume_filename, write_json, write_volume


@dataclass
class DeliveryResult:
    work_dir: Path
    batch: Batch
    plan: Plan
    volume_paths: list[Path]
    verification: dict[str, Any]
    manifest_path: Path
    report_path: Path

    @property
    def passed(self) -> bool:
        return bool(self.verification.get("passed"))


def tool_versions() -> dict[str, str]:
    import cfgrib

    try:
        eccodes_version = str(eccodes.codes_get_api_version())
    except Exception:  # noqa: BLE001
        eccodes_version = getattr(eccodes, "__version__", "unknown")
    return {
        "grib_delivery": __version__,
        "cfgrib": cfgrib.__version__,
        "eccodes": eccodes_version,
        "eccodes_python": getattr(eccodes, "__version__", "unknown"),
        "python": platform.python_version(),
    }


def build_volume_entries(plan: Plan, batch: Batch) -> list[dict[str, Any]]:
    from .verify import group_id_for_message

    volumes: list[dict[str, Any]] = []
    for volume in plan.volumes:
        entries = []
        for order, message in enumerate(volume.messages):
            entries.append(
                {
                    "order": order,
                    "group_id": group_id_for_message(batch.registry, message),
                    "source": message.source_label,
                    "source_file": message.source_name,
                    "original_message_number": message.number,
                    "offset": message.offset,
                    "length": message.length,
                    "sha256": message.sha256,
                    "edition": message.edition,
                    "param_id": message.param_id,
                    "short_name": message.short_name,
                    "grid_type": message.grid_type,
                    "grid_summary": message.grid_summary,
                    "type_of_level": message.type_of_level,
                    "level": message.level,
                    "time_seconds": message.time_s,
                    "time_iso": iso_utc(message.time_s),
                    "step_seconds": message.step_s,
                    "step_hours": message.step_hours,
                    "step_label": format_step(message.step_s),
                    "valid_seconds": message.valid_s,
                    "valid_time_iso": iso_utc(message.valid_s),
                    "native_valid_time_iso": (
                        iso_utc(message.native_valid_s) if message.native_valid_s is not None else None
                    ),
                    "number_of_points": message.number_of_points,
                    "number_of_missing": message.number_of_missing,
                    "all_missing": message.all_missing,
                }
            )
        volumes.append(
            {
                "index": volume.index,
                "file": volume_filename(volume),
                "groups": list(volume.group_ids),
                "group_indices": list(volume.group_indices),
                "message_count": len(volume.messages),
                "axes": {
                    "time_axis_seconds": volume.check.times_sorted,
                    "step_axis_seconds": volume.check.steps_sorted,
                    "time_is_scalar": len(volume.check.times_sorted) == 1,
                    "step_is_scalar": len(volume.check.steps_sorted) == 1,
                    "valid_time_dims": _valid_dims(volume.check),
                },
                "entries": entries,
            }
        )
    return volumes


def _valid_dims(check: Any) -> list[str]:
    time_count = len(check.times_sorted)
    step_count = len(check.steps_sorted)
    if time_count > 1 and step_count > 1:
        return ["time", "step"]
    if time_count > 1:
        return ["time"]
    if step_count > 1:
        return ["step"]
    return []


def build_subset_report(plan: Plan, group_count: int) -> list[dict[str, Any]]:
    subsets = []
    for mask, check in sorted(plan.subset_checks.items()):
        groups = [plan.group_ids[i] for i in range(group_count) if mask & (1 << i)]
        subsets.append(
            {
                "mask": mask,
                "binary": format(mask, f"0{group_count}b"),
                "groups": groups,
                "message_count": len(check.messages),
                "ok": check.ok,
                "violation_kinds": check.violation_kinds(),
                "violations": [violation.as_dict() for violation in check.violations],
                "time_axis": [iso_utc(t) for t in check.times_sorted],
                "step_axis": [format_step(s) for s in check.steps_sorted],
                "phantom_cells": [
                    {"time": iso_utc(t), "step": format_step(s)} for t, s in check.phantom_cells
                ],
            }
        )
    return subsets


def build_manifest(
    batch: Batch,
    plan: Plan,
    volume_paths: list[Path],
    verification: dict[str, Any],
) -> dict[str, Any]:
    first = batch.all_messages[0] if batch.all_messages else None
    family = None
    if first is not None:
        signature = family_signature(first)
        family = {
            "signature": list(signature),
            "param_id": first.param_id,
            "short_name": first.short_name,
            "grid_type": first.grid_type,
            "grid_md5": first.grid_md5,
            "grid_summary": first.grid_summary,
            "type_of_level": first.type_of_level,
            "level": first.level,
            "step_type": first.step_type,
        }

    sources = []
    for label, infos in batch.source_infos.items():
        sources.append(
            {
                "label": label,
                "path": str((batch.registry.registry_path.parent / label).resolve())
                if batch.registry.registry_path
                else label,
                "message_count": len(infos),
                "messages": [
                    {
                        "number": info.number,
                        "offset": info.offset,
                        "length": info.length,
                        "sha256": info.sha256,
                        "time_seconds": info.time_s,
                        "step_seconds": info.step_s,
                        "valid_seconds": info.valid_s,
                        "all_missing": info.all_missing,
                    }
                    for info in infos
                ],
            }
        )

    group_count = len(plan.group_ids)
    manifest = {
        "batch_id": plan.batch_id,
        "created_at": _dt.datetime.now().replace(microsecond=0).isoformat(),
        "tool": tool_versions(),
        "family": family,
        "registry": registry_to_dict(batch.registry),
        "sources": sources,
        "planning": {
            "solver": "exact-memoized-anchor-set-partition",
            "group_count": group_count,
            "minimum_volume_count": plan.volume_count,
            "partition": plan.partition_group_ids(),
            "all_subsets_evaluated": plan.all_subsets_evaluated,
            "subset_checks": build_subset_report(plan, group_count),
        },
        "volumes": build_volume_entries(plan, batch),
        "verification": verification,
    }
    return manifest


def run_delivery(
    *,
    registry_path: str | Path | None = None,
    registry: Any = None,
    output_dir: str | Path,
    manifest_name: str = "delivery_manifest.json",
    report_name: str = "DELIVERY_REPORT.md",
) -> DeliveryResult:
    if registry is None:
        if registry_path is None:
            raise ValueError("either registry_path or registry must be provided")
        registry = load_registry(registry_path)

    work_dir = Path(output_dir).resolve()
    work_dir.mkdir(parents=True, exist_ok=True)

    batch = resolve_registry(registry)
    plan = plan_partition(batch)

    volume_paths = [write_volume(volume, work_dir) for volume in plan.volumes]
    verification = verify_delivery(plan, volume_paths, batch)

    manifest = build_manifest(batch, plan, volume_paths, verification)
    manifest_path = write_json(work_dir / manifest_name, manifest)
    write_json(work_dir / "verification.json", verification)

    report_path = work_dir / report_name
    report_path.write_text(render_report(manifest), encoding="utf-8")

    return DeliveryResult(
        work_dir=work_dir,
        batch=batch,
        plan=plan,
        volume_paths=volume_paths,
        verification=verification,
        manifest_path=manifest_path,
        report_path=report_path,
    )


def load_manifest(path: str | Path) -> dict[str, Any]:
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)
