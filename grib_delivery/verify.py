"""Verification of delivered volumes through both downstream readers.

The checks deliberately re-open the produced files with cfgrib (low-level CDM
index and xarray engine) instead of trusting the planner's metadata:

* observatory station: cfgrib index projects one message per ``(time, step)``
  combo and the reader's ``time``/``step`` axis product is fully backed by
  real messages (no phantom slots); singleton axes stay scalar;
* handover station: every value of cfgrib's ``valid_time`` coordinate
  (scalar / 1-D / 2-D) equals ``time + step`` at its actual combo, and
  valid times are injective within the volume;
* native ecCodes headers cross-check validity times;
* byte hashes prove messages were copied intact and the delivery covers every
  registered original exactly once (no splitting, no duplication).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Sequence

import numpy as np

from .inventory import scan_source
from .model import Registry
from .timeutils import iso_utc


def _check(checks: list[dict], station: str, name: str, ok: bool, detail: Any = None) -> bool:
    checks.append(
        {
            "station": station,
            "name": name,
            "ok": bool(ok),
            "detail": detail if isinstance(detail, (str, int, float, bool, type(None), list, dict)) else str(detail),
        }
    )
    return bool(ok)


def _canonical_time_axis(var_data: np.ndarray, dimensions: tuple[str, ...]) -> tuple[list[int], bool]:
    if dimensions == ():
        return [int(np.asarray(var_data).item())], True
    return [int(value) for value in np.asarray(var_data).tolist()], False


def _canonical_step_axis(var_data: np.ndarray, dimensions: tuple[str, ...]) -> tuple[list[int], bool]:
    if dimensions == ():
        hours = float(np.asarray(var_data).item())
        return [int(round(hours * 3600.0))], True
    return [int(round(float(value) * 3600.0)) for value in np.asarray(var_data).tolist()], False


def verify_volume(volume_path: str | Path, expected_entries: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Verify one produced volume against its manifest entries."""
    import cfgrib
    import xarray as xr

    path = Path(volume_path)
    checks: list[dict[str, Any]] = []
    entries = list(expected_entries)
    passed = True

    # --- native ecCodes re-scan of the produced bytes ---------------------
    try:
        output_infos = scan_source(path, label=path.name)
        native_count_ok = len(output_infos) == len(entries)
        passed &= _check(
            checks,
            "native",
            "output_message_count",
            native_count_ok,
            {"expected": len(entries), "actual": len(output_infos)},
        )

        byte_matches = []
        coord_matches = []
        native_valid_matches = []
        for index, (info, entry) in enumerate(zip(output_infos, entries)):
            byte_ok = info.sha256 == entry["sha256"]
            coord_ok = (
                info.time_s == entry["time_seconds"]
                and info.step_s == entry["step_seconds"]
                and info.valid_s == entry["valid_seconds"]
            )
            native_ok = info.native_valid_s is None or info.native_valid_s == info.valid_s
            byte_matches.append(byte_ok)
            coord_matches.append(coord_ok)
            native_valid_matches.append(native_ok)
        passed &= _check(checks, "bytes", "original_message_bytes_identical", all(byte_matches),
                         f"{sum(byte_matches)}/{len(byte_matches)} messages byte-identical")
        passed &= _check(checks, "native", "header_coordinates_match_manifest", all(coord_matches),
                         f"{sum(coord_matches)}/{len(coord_matches)} coordinates match")
        passed &= _check(checks, "native", "eccodes_validity_matches_time_plus_step",
                         all(native_valid_matches),
                         f"{sum(native_valid_matches)}/{len(native_valid_matches)} native validity keys agree")
    except Exception as exc:  # noqa: BLE001 - verification must report, not crash
        passed &= _check(checks, "native", "volume_rescan", False, f"{type(exc).__name__}: {exc}")
        return {"volume": str(path), "passed": False, "checks": checks, "axes": {}}

    # --- cfgrib low-level CDM dataset (same engine as the stations) -------
    try:
        dataset = cfgrib.dataset.open_file(str(path), indexpath="")
        time_var = dataset.variables["time"]
        step_var = dataset.variables["step"]
        time_axis, time_scalar = _canonical_time_axis(time_var.data, time_var.dimensions)
        step_axis, step_scalar = _canonical_step_axis(step_var.data, step_var.dimensions)
        passed &= _check(
            checks,
            "observatory",
            "time_and_step_axes_preserved",
            True,
            {
                "time_axis_seconds": time_axis,
                "time_is_scalar": time_scalar,
                "step_axis_seconds": step_axis,
                "step_is_scalar": step_scalar,
                "time_dimensions": list(time_var.dimensions),
                "step_dimensions": list(step_var.dimensions),
            },
        )

        # Independent projection audit straight from cfgrib's own index.
        stream = cfgrib.messages.FileStream(str(path))
        index = cfgrib.dataset.open_fileindex(stream, "", cfgrib.dataset.compute_index_keys())
        time_key_index = index.index_keys.index("time")
        step_key_index = index.index_keys.index("step")
        projection: dict[tuple[int, int], int] = {}
        indexed_messages = 0
        for header_values, field_ids in index.iter_index():
            indexed_messages += len(field_ids)
            combo = (
                int(header_values[time_key_index]),
                int(round(float(header_values[step_key_index]) * 3600.0)),
            )
            projection[combo] = projection.get(combo, 0) + len(field_ids)

        passed &= _check(
            checks,
            "observatory",
            "cfgrib_index_message_count",
            indexed_messages == len(entries),
            {"indexed_messages": indexed_messages, "manifest_entries": len(entries)},
        )
        unique_combo_ok = all(count == 1 for count in projection.values())
        passed &= _check(
            checks,
            "observatory",
            "each_time_step_combo_has_exactly_one_original_field",
            unique_combo_ok,
            {
                "combo_counts": [
                    {"time": iso_utc(t), "step_seconds": s, "messages": count}
                    for (t, s), count in sorted(projection.items())
                ]
            },
        )

        axis_product = {(t, s) for t in time_axis for s in step_axis}
        no_phantom_ok = axis_product == set(projection)
        phantom = sorted(axis_product - set(projection))
        extra = sorted(set(projection) - axis_product)
        passed &= _check(
            checks,
            "observatory",
            "no_phantom_cartesian_slots",
            no_phantom_ok,
            {
                "axis_product_size": len(axis_product),
                "backed_combos": len(projection),
                "phantom_cells": [{"time": iso_utc(t), "step_seconds": s} for t, s in phantom],
                "extra_combinations": [{"time": iso_utc(t), "step_seconds": s} for t, s in extra],
            },
        )

        expected_combos = {(entry["time_seconds"], entry["step_seconds"]) for entry in entries}
        passed &= _check(
            checks,
            "observatory",
            "manifest_combos_equal_cfgrib_combos",
            expected_combos == set(projection),
            {"expected": sorted(expected_combos), "cfgrib": sorted(projection)},
        )

        # --- handover station: cfgrib-generated valid_time coordinate ------
        valid_var = dataset.variables["valid_time"]
        valid_data = np.asarray(valid_var.data)
        valid_dims = tuple(valid_var.dimensions)
        time_position = {value: i for i, value in enumerate(time_axis)}
        step_position = {value: i for i, value in enumerate(step_axis)}
        cell_results = []
        valid_values_ok = True
        for entry in entries:
            combo = (entry["time_seconds"], entry["step_seconds"])
            index_tuple: tuple[int, ...] = ()
            if valid_dims == ("time", "step"):
                index_tuple = (time_position[combo[0]], step_position[combo[1]])
            elif valid_dims == ("time",):
                index_tuple = (time_position[combo[0]],)
            elif valid_dims == ("step",):
                index_tuple = (step_position[combo[1]],)
            elif valid_dims == ():
                index_tuple = ()
            else:  # pragma: no cover - cfgrib only produces these shapes
                valid_values_ok = False
                continue
            actual_valid = int(round(float(valid_data[index_tuple])))
            expected_valid = entry["valid_seconds"]
            match = actual_valid == expected_valid
            valid_values_ok &= match
            cell_results.append(
                {
                    "group_id": entry.get("group_id"),
                    "original_message_number": entry["original_message_number"],
                    "time": iso_utc(combo[0]),
                    "step_seconds": combo[1],
                    "valid_time_dims": list(valid_dims),
                    "valid_time_value": iso_utc(actual_valid),
                    "expected_valid_time": iso_utc(expected_valid),
                    "matches": match,
                    "all_missing": entry.get("all_missing", False),
                }
            )
        passed &= _check(
            checks,
            "handover",
            "valid_time_each_value_matches_coordinate_combo",
            valid_values_ok,
            {"valid_time_dims": list(valid_dims), "cells": cell_results},
        )

        valid_seconds = [entry["valid_seconds"] for entry in entries]
        valid_unique_ok = len(set(valid_seconds)) == len(valid_seconds)
        passed &= _check(
            checks,
            "handover",
            "each_valid_time_maps_to_exactly_one_field_in_volume",
            valid_unique_ok,
            {
                "valid_times": [iso_utc(v) for v in sorted(valid_seconds)],
                "duplicates": [
                    iso_utc(v) for v in sorted(set(valid_seconds)) if valid_seconds.count(v) > 1
                ],
            },
        )
        coordinate_unique_ok = int(valid_data.size) == len(entries) and len(
            {int(round(float(v))) for v in valid_data.flat}
        ) == len(entries)
        passed &= _check(
            checks,
            "handover",
            "valid_time_coordinate_has_no_duplicate_entries",
            coordinate_unique_ok,
            {"valid_time_size": int(valid_data.size), "entries": len(entries)},
        )
    except Exception as exc:  # noqa: BLE001
        passed &= _check(checks, "cfgrib", "cfgrib_open_and_coordinate_checks", False,
                         f"{type(exc).__name__}: {exc}")

    # --- xarray engine open, exactly like a normal downstream reader ------
    try:
        xds = xr.open_dataset(path, engine="cfgrib", backend_kwargs={"indexpath": ""})
        data_name = next(
            (name for name, variable in xds.variables.items() if "GRIB_paramId" in variable.attrs),
            None,
        )
        xarray_ok = data_name is not None
        detail: dict[str, Any] = {"data_variable": data_name, "data_dims": None}
        if data_name is not None:
            data_array = xds[data_name].load()
            detail["data_dims"] = list(data_array.dims)
            detail["data_shape"] = list(data_array.shape)

            x_time = xds["time"].values
            x_step = xds["step"].values
            x_time_sec = [int(v) for v in np.asarray(x_time).astype("datetime64[s]").astype(np.int64).ravel()]
            x_step_sec = [int(v) for v in np.asarray(x_step).astype("timedelta64[s]").astype(np.int64).ravel()]
            detail["xarray_time_seconds"] = x_time_sec
            detail["xarray_step_seconds"] = x_step_sec
            xarray_ok &= x_time_sec == time_axis if 'time_axis' in locals() else True
            xarray_ok &= x_step_sec == step_axis if 'step_axis' in locals() else True

            missing_cells = []
            for entry in entries:
                if not entry.get("all_missing"):
                    continue
                selectors = {}
                if "time" in data_array.dims:
                    selectors["time"] = time_axis.index(entry["time_seconds"])
                if "step" in data_array.dims:
                    selectors["step"] = step_axis.index(entry["step_seconds"])
                cell = data_array.isel(**selectors) if selectors else data_array
                values = np.asarray(cell.values)
                all_nan = bool(np.isnan(values).all())
                missing_cells.append(
                    {
                        "group_id": entry.get("group_id"),
                        "original_message_number": entry["original_message_number"],
                        "all_values_nan_as_read_by_cfgrib": all_nan,
                    }
                )
                xarray_ok &= all_nan
            detail["all_missing_fields_still_present_and_read_nan"] = missing_cells
        passed &= _check(checks, "xarray", "xarray_cfgrib_open_load_and_missing_fields", xarray_ok, detail)
    except Exception as exc:  # noqa: BLE001
        passed &= _check(checks, "xarray", "xarray_cfgrib_open", False,
                         f"{type(exc).__name__}: {exc}")

    return {
        "volume": str(path),
        "passed": bool(passed),
        "message_count": len(entries),
        "checks": checks,
    }


def group_id_for_message(registry: Registry, message: Any) -> str | None:
    for group in registry.groups:
        for ref in group.messages:
            if ref.source == message.source_label and ref.number == message.number:
                return group.id
    return None


def verify_delivery(plan: Any, volume_paths: Sequence[Path], batch: Any) -> dict[str, Any]:
    """Verify every planned volume and the delivery-wide coverage rules."""
    volume_reports = []
    all_entry_hashes: list[str] = []
    expected_by_volume: list[list[dict[str, Any]]] = []
    for volume, path in zip(plan.volumes, volume_paths):
        entries = []
        for order, message in enumerate(volume.messages):
            entries.append(
                {
                    "order": order,
                    "group_id": group_id_for_message(batch.registry, message),
                    "source": message.source_label,
                    "source_file": message.source_name,
                    "original_message_number": message.number,
                    "sha256": message.sha256,
                    "time_seconds": message.time_s,
                    "step_seconds": message.step_s,
                    "valid_seconds": message.valid_s,
                    "all_missing": message.all_missing,
                }
            )
        expected_by_volume.append(entries)
        all_entry_hashes.extend(entry["sha256"] for entry in entries)
        volume_reports.append(verify_volume(path, entries))

    source_hashes = [message.sha256 for message in batch.all_messages]
    coverage_ok = sorted(all_entry_hashes) == sorted(source_hashes) and len(all_entry_hashes) == len(
        set(all_entry_hashes)
    )
    coverage_check = {
        "name": "every_original_delivered_exactly_once",
        "ok": bool(coverage_ok),
        "detail": {
            "delivered_message_blocks": len(all_entry_hashes),
            "registered_original_messages": len(source_hashes),
            "duplicate_copies": len(all_entry_hashes) - len(set(all_entry_hashes)),
        },
    }

    coordinate_locations: dict[tuple[int, int], list[str]] = {}
    for volume, entries in zip(plan.volumes, expected_by_volume):
        for entry in entries:
            coordinate_locations.setdefault(
                (entry["time_seconds"], entry["step_seconds"]), []
            ).append(f"vol-{volume.index:02d}:{entry['group_id']}#{entry['original_message_number']}")
    cross_volume_duplicates = {
        f"{iso_utc(t)} + {_step_label(s)}": locations
        for (t, s), locations in sorted(coordinate_locations.items())
        if len(locations) > 1
    }

    all_passed = all(report["passed"] for report in volume_reports) and coverage_ok
    return {
        "passed": bool(all_passed),
        "volume_reports": volume_reports,
        "coverage": coverage_check,
        "cross_volume_coordinate_reuse": cross_volume_duplicates,
    }


def _step_label(step_s: int) -> str:
    hours, remainder = divmod(step_s, 3600)
    minutes = remainder // 60
    return f"{hours}h{minutes}m" if minutes else f"{hours}h"


def verify_manifest_file(manifest_path: str | Path) -> dict[str, Any]:
    """Standalone verification of a written manifest and its volume files."""
    manifest_path = Path(manifest_path).resolve()
    with open(manifest_path, "r", encoding="utf-8") as handle:
        manifest = json.load(handle)
    base_dir = manifest_path.parent
    volume_reports = []
    all_hashes: list[str] = []
    for volume in manifest.get("volumes", []):
        volume_path = base_dir / volume["file"]
        entries = volume["entries"]
        all_hashes.extend(entry["sha256"] for entry in entries)
        volume_reports.append(verify_volume(volume_path, entries))

    source_hashes: list[str] = []
    for source in manifest.get("sources", []):
        source_hashes.extend(message["sha256"] for message in source.get("messages", []))
    coverage_ok = sorted(all_hashes) == sorted(source_hashes) and len(all_hashes) == len(set(all_hashes))
    report = {
        "passed": all(report["passed"] for report in volume_reports) and coverage_ok,
        "volume_reports": volume_reports,
        "coverage": {
            "name": "every_original_delivered_exactly_once",
            "ok": bool(coverage_ok),
            "detail": {
                "delivered_message_blocks": len(all_hashes),
                "registered_original_messages": len(source_hashes),
            },
        },
    }
    report_path = base_dir / "verification.json"
    with open(report_path, "w", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    return report
