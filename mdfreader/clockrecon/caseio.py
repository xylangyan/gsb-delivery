"""Discovery and loading of a reconciliation case directory.

A case directory may contain any of:

* one or more real MDF volumes (``.mf4``/``.mdf``/``.mfx``);
* ``inspection_old*.json`` / ``inspection_new*.json`` -- the two inspection
  reports, each possibly embedding the clock-segment ledger it was signed
  against and its claimed intervals;
* ``clock_segments*.json`` -- the authoritative current signed segment
  registry (restart legs, late calibration, local re-signs);
* ``withdrawals*.json`` -- administrative withdrawal/retraction ranges;
* ``case_manifest.json`` -- explicit volume/window/tolerance wiring.

The loader is intentionally tolerant of field aliases so the same engine can
be driven by the benchmark fixtures and by ad-hoc report exports.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .ledger import SegmentLedger, build_ledger
from .model import Tolerance

MDF_SUFFIXES = {".mf4", ".mdf", ".mfx", ".mfxz", ".dat"}
REPORT_SUFFIXES = {".json"}


@dataclass
class VolumeRef:
    volume_id: str
    path: str
    batch_id: str | None = None
    size_bytes: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "volume_id": self.volume_id,
            "path": self.path,
            "batch_id": self.batch_id,
            "size_bytes": self.size_bytes,
        }


@dataclass
class CaseBundle:
    case_dir: str
    volumes: list[VolumeRef] = field(default_factory=list)
    manifest: dict[str, Any] = field(default_factory=dict)
    current_ledger: SegmentLedger = field(default_factory=lambda: SegmentLedger(view="current"))
    old_report: dict[str, Any] | None = None
    new_report: dict[str, Any] | None = None
    withdrawals: list[dict[str, Any]] = field(default_factory=list)
    windows: list[dict[str, Any]] = field(default_factory=list)
    tolerance: Tolerance = field(default_factory=Tolerance)
    found_files: list[str] = field(default_factory=list)

    def volume(self, volume_id: str | None) -> VolumeRef | None:
        if volume_id is None:
            return self.volumes[0] if self.volumes else None
        for vol in self.volumes:
            if vol.volume_id == volume_id:
                return vol
        for vol in self.volumes:
            if os.path.basename(vol.path) == volume_id:
                return vol
        return None

    def to_summary(self) -> dict[str, Any]:
        return {
            "case_dir": self.case_dir,
            "volumes": [v.to_dict() for v in self.volumes],
            "tolerance": self.tolerance.to_dict(),
            "window_count": len(self.windows),
            "segment_count": len(self.current_ledger.segments),
            "withdrawal_count": len(self.withdrawals),
            "has_old_report": self.old_report is not None,
            "has_new_report": self.new_report is not None,
            "found_files": self.found_files,
        }


def _read_json(path: Path) -> Any:
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def _resolve(base_dir: Path, value: str) -> str:
    candidate = Path(value)
    if not candidate.is_absolute():
        candidate = base_dir / candidate
    return str(candidate.resolve())


def _extract_tolerance(payload: Any, default: Tolerance = Tolerance()) -> Tolerance:
    if isinstance(payload, dict):
        tol = payload.get("tolerance")
        if isinstance(tol, dict):
            value = tol.get("value_s", tol.get("value", tol.get("seconds")))
            unit = str(tol.get("unit", "s")).lower()
            if value is not None:
                value = float(value)
                if unit in ("ms", "millisecond", "milliseconds"):
                    value /= 1000.0
                return Tolerance(value_s=value, inclusive=bool(tol.get("inclusive", True)))
        for key in ("tolerance_s", "tol_s", "tolerance_seconds", "tolerance"):
            if key in payload and isinstance(payload[key], (int, float)):
                return Tolerance(value_s=float(payload[key]), inclusive=True)
    return default


def _classify_json(path: Path, payload: Any) -> str:
    name = path.name.lower()
    if "withdraw" in name or "retract" in name or "撤回" in path.name:
        return "withdrawals"
    if "segment" in name or "ledger" in name or "钟段" in path.name:
        return "segments"
    if "manifest" in name or name in ("case.json", "case_manifest.json"):
        return "manifest"
    if "old" in name and "report" in name:
        return "old_report"
    if "new" in name and "report" in name:
        return "new_report"
    if "report" in name or "巡检" in path.name or "inspection" in name:
        if isinstance(payload, dict):
            round_value = str(payload.get("round", payload.get("report_round", ""))).lower()
            if round_value in ("old", "previous", "v1", "旧", "old_round"):
                return "old_report"
            if round_value in ("new", "current", "v2", "新", "new_round"):
                return "new_report"
        return "report"
    return "other_json"


def load_case_dir(case_dir: str | os.PathLike[str]) -> CaseBundle:
    """Load a case directory (or a single manifest JSON file)."""
    root = Path(case_dir).resolve()
    if root.is_file() and root.suffix.lower() == ".json":
        return _load_manifest_file(root)
    if not root.is_dir():
        raise FileNotFoundError(f"case directory not found: {case_dir}")

    bundle = CaseBundle(case_dir=str(root))
    json_payloads: list[tuple[Path, Any, str]] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = str(path.relative_to(root))
        if any(part in (".git", "__pycache__", ".venv", "out", "output") for part in path.parts):
            continue
        suffix = path.suffix.lower()
        if suffix in MDF_SUFFIXES:
            volume_id = path.stem
            bundle.volumes.append(
                VolumeRef(
                    volume_id=volume_id,
                    path=str(path),
                    batch_id=None,
                    size_bytes=path.stat().st_size,
                )
            )
            bundle.found_files.append(rel)
        elif suffix in REPORT_SUFFIXES:
            try:
                payload = _read_json(path)
            except (json.JSONDecodeError, OSError):
                continue
            kind = _classify_json(path, payload)
            json_payloads.append((path, payload, kind))
            bundle.found_files.append(rel)

    manifests: list[dict[str, Any]] = []
    segment_payloads: list[Any] = []
    for path, payload, kind in json_payloads:
        base = path.parent
        if kind == "manifest":
            manifests.append(payload if isinstance(payload, dict) else {})
        elif kind == "segments":
            segment_payloads.append(payload)
        elif kind == "withdrawals":
            bundle.withdrawals.extend(_extract_withdrawals(payload))
        elif kind == "old_report":
            bundle.old_report = payload
        elif kind == "new_report":
            bundle.new_report = payload
        elif kind == "report":
            if bundle.old_report is None:
                bundle.old_report = payload
            elif bundle.new_report is None:
                bundle.new_report = payload

    # Explicit manifest wires volumes/windows/tolerance/inline artifacts.
    manifest: dict[str, Any] = {}
    for candidate in manifests:
        manifest.update(candidate)
    bundle.manifest = manifest
    base_dir = root

    for vol_spec in manifest.get("volumes", []) or []:
        if isinstance(vol_spec, str):
            vol_spec = {"path": vol_spec}
        path_value = vol_spec.get("path") or vol_spec.get("file")
        if not path_value:
            continue
        resolved = _resolve(base_dir, str(path_value))
        if not os.path.exists(resolved):
            continue
        volume_id = str(vol_spec.get("volume_id") or Path(resolved).stem)
        batch_id = vol_spec.get("batch_id")
        existing = next(
            (vol for vol in bundle.volumes if os.path.realpath(vol.path) == os.path.realpath(resolved)),
            None,
        )
        if existing is not None:
            existing.volume_id = volume_id
            if batch_id is not None:
                existing.batch_id = batch_id
            existing.size_bytes = os.path.getsize(resolved)
        else:
            bundle.volumes.append(
                VolumeRef(
                    volume_id=volume_id,
                    path=resolved,
                    batch_id=batch_id,
                    size_bytes=os.path.getsize(resolved),
                )
            )

    if manifest.get("tolerance_s") is not None or isinstance(manifest.get("tolerance"), dict):
        bundle.tolerance = _extract_tolerance(manifest, bundle.tolerance)
    elif bundle.new_report:
        bundle.tolerance = _extract_tolerance(bundle.new_report, bundle.tolerance)
    elif bundle.old_report:
        bundle.tolerance = _extract_tolerance(bundle.old_report, bundle.tolerance)

    bundle.windows = _extract_windows(manifest)
    if not bundle.windows:
        for report in (bundle.new_report, bundle.old_report):
            if report and report.get("review_windows"):
                bundle.windows = _extract_windows(report)
                if bundle.windows:
                    break

    if manifest.get("withdrawals"):
        bundle.withdrawals.extend(_extract_withdrawals(manifest["withdrawals"]))
    if manifest.get("withdrawal_file"):
        wpath = Path(_resolve(base_dir, str(manifest["withdrawal_file"])))
        if wpath.exists():
            bundle.withdrawals.extend(_extract_withdrawals(_read_json(wpath)))

    if segment_payloads:
        bundle.current_ledger = build_ledger(segment_payloads[-1], view="current")
    elif manifest.get("segments") or manifest.get("clock_segments"):
        bundle.current_ledger = build_ledger(
            manifest.get("segments") or manifest.get("clock_segments"), view="current"
        )
    elif bundle.new_report and (
        bundle.new_report.get("segment_ledger")
        or bundle.new_report.get("segments")
        or bundle.new_report.get("clock_segments")
    ):
        bundle.current_ledger = build_ledger(bundle.new_report, view="current")

    # Deduplicate volumes by resolved path.
    seen: set[str] = set()
    unique_volumes: list[VolumeRef] = []
    for vol in bundle.volumes:
        key = os.path.realpath(vol.path)
        if key in seen:
            continue
        seen.add(key)
        unique_volumes.append(vol)
    bundle.volumes = unique_volumes
    return bundle


def _load_manifest_file(path: Path) -> CaseBundle:
    payload = _read_json(path)
    bundle = CaseBundle(case_dir=str(path.parent))
    bundle.manifest = payload if isinstance(payload, dict) else {}
    base_dir = path.parent
    for vol_spec in bundle.manifest.get("volumes", []) or []:
        if isinstance(vol_spec, str):
            vol_spec = {"path": vol_spec}
        resolved = _resolve(base_dir, str(vol_spec.get("path") or vol_spec.get("file")))
        bundle.volumes.append(
            VolumeRef(
                volume_id=str(vol_spec.get("volume_id") or Path(resolved).stem),
                path=resolved,
                batch_id=vol_spec.get("batch_id"),
                size_bytes=os.path.getsize(resolved) if os.path.exists(resolved) else 0,
            )
        )
    bundle.tolerance = _extract_tolerance(bundle.manifest, bundle.tolerance)
    bundle.windows = _extract_windows(bundle.manifest)
    bundle.current_ledger = build_ledger(
        bundle.manifest.get("segments") or bundle.manifest.get("clock_segments") or [],
        view="current",
    )
    if bundle.manifest.get("old_report"):
        old = bundle.manifest["old_report"]
        bundle.old_report = old if isinstance(old, dict) else _read_json(Path(_resolve(base_dir, str(old))))
    if bundle.manifest.get("new_report"):
        new = bundle.manifest["new_report"]
        bundle.new_report = new if isinstance(new, dict) else _read_json(Path(_resolve(base_dir, str(new))))
    if bundle.manifest.get("withdrawals"):
        bundle.withdrawals.extend(_extract_withdrawals(bundle.manifest["withdrawals"]))
    return bundle


def _extract_withdrawals(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, dict):
        for key in ("withdrawals", "withdrawn_ranges", "retractions", "ranges"):
            if key in payload:
                return _extract_withdrawals(payload[key])
        if "start_s" in payload or "start" in payload:
            return [_normalize_range(payload, "withdrawn_sampling")]
        return []
    if isinstance(payload, list):
        return [
            _normalize_range(item, "withdrawn_sampling")
            for item in payload
            if isinstance(item, dict)
        ]
    return []


def _normalize_range(item: dict[str, Any], default_reason: str) -> dict[str, Any]:
    start = item.get("start_s", item.get("start", item.get("begin_s", item.get("from_s"))))
    end = item.get("end_s", item.get("end", item.get("finish_s", item.get("to_s"))))
    return {
        "start_s": float(start) if start is not None else None,
        "end_s": float(end) if end is not None else None,
        "record_start": item.get("record_start"),
        "record_end": item.get("record_end"),
        "volume_id": item.get("volume_id"),
        "reason": item.get("reason", default_reason),
        "source": item.get("source") or item.get("manifest") or "withdrawal_manifest",
        "withdrawn_at": item.get("withdrawn_at"),
        "signed_by": item.get("signed_by"),
    }


def _extract_windows(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, dict):
        raw_windows = payload.get("windows") or payload.get("review_windows") or []
    elif isinstance(payload, list):
        raw_windows = payload
    else:
        return []
    windows: list[dict[str, Any]] = []
    for index, item in enumerate(raw_windows):
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            windows.append(
                {
                    "window_id": f"W{index + 1}",
                    "start_s": float(item[0]),
                    "end_s": float(item[1]),
                    "volume_id": item[2] if len(item) > 2 else None,
                }
            )
        elif isinstance(item, dict):
            start = item.get("start_s", item.get("start", item.get("begin_s")))
            end = item.get("end_s", item.get("end", item.get("finish_s")))
            if start is None or end is None:
                continue
            windows.append(
                {
                    "window_id": str(item.get("window_id") or item.get("id") or f"W{index + 1}"),
                    "start_s": float(start),
                    "end_s": float(end),
                    "volume_id": item.get("volume_id"),
                    "group": item.get("group"),
                    "label": item.get("label"),
                }
            )
    return windows
