"""Header-only GRIB inventory and group-registry resolution.

Only message headers are decoded (plus byte ranges for provenance hashes).
Field values are never touched while scheduling volumes.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import eccodes

from .model import GroupSpec, MessageInfo, MessageRef, Registry
from .timeutils import grib_ref_time_s, grib_step_s, grib_valid_native_s

_GRID_SUMMARY_KEYS = (
    "gridType",
    "Nx",
    "Ny",
    "Ni",
    "Nj",
    "N",
    "iDirectionIncrementInDegrees",
    "jDirectionIncrementInDegrees",
    "longitudeOfFirstGridPointInDegrees",
    "latitudeOfFirstGridPointInDegrees",
    "longitudeOfLastGridPointInDegrees",
    "latitudeOfLastGridPointInDegrees",
    "DxInMetres",
    "DyInMetres",
    "angleOfRotationInDegrees",
)


def _safe_get(gid: int, key: str, default: Any = None) -> Any:
    try:
        return eccodes.codes_get(gid, key)
    except eccodes.KeyValueNotFoundError:
        return default
    except eccodes.GribInternalError:
        return default


def _as_int(value: Any) -> Optional[int]:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _get_int(gid: int, key: str, default: Optional[int] = None) -> Optional[int]:
    """Read an integer key the same way cfgrib's ``key:int`` spec does.

    Some eccodes keys (notably ``endStep`` for a zero minute step) are returned
    as unit-suffixed strings unless an explicit integer type is requested.
    """
    try:
        return int(eccodes.codes_get(gid, key, int))
    except Exception:  # noqa: BLE001 - fall back to a plain read and coercion
        return _as_int(_safe_get(gid, key, default))


def hash_file_range(path: Path, offset: int, length: int) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        handle.seek(offset)
        remaining = length
        while remaining > 0:
            chunk = handle.read(min(1 << 20, remaining))
            if not chunk:
                raise IOError(f"short read while hashing {path} at offset {offset}")
            digest.update(chunk)
            remaining -= len(chunk)
    return digest.hexdigest()


def read_message_block(path: Path, offset: int, length: int) -> bytes:
    with open(path, "rb") as handle:
        handle.seek(offset)
        block = handle.read(length)
    if len(block) != length:
        raise IOError(f"short read for message at {path}:{offset}")
    if block[:4] != b"GRIB":
        raise IOError(f"bytes at {path}:{offset} do not start with GRIB magic")
    return block


def copy_message_block(info: MessageInfo, output_handle: Any) -> str:
    """Copy one original message's exact bytes to ``output_handle``.

    Returns the sha256 of the copied block, which must equal
    ``info.sha256`` for a byte-identical copy.
    """
    block = read_message_block(info.source_path, info.offset, info.length)
    output_handle.write(block)
    return hashlib.sha256(block).hexdigest()


def _grid_summary(gid: int, grid_type: str) -> str:
    parts: list[str] = [grid_type]
    for key in _GRID_SUMMARY_KEYS[1:]:
        value = _safe_get(gid, key)
        if value is not None and key in ("Nx", "Ny", "Ni", "Nj", "N"):
            parts.append(f"{key}={int(value)}")
        elif value is not None and "Increment" in key:
            parts.append(f"{key}={float(value):g}")
        elif value is not None and "GridPoint" in key:
            parts.append(f"{key}={float(value):g}")
        elif value is not None and key in ("DxInMetres", "DyInMetres", "angleOfRotationInDegrees"):
            parts.append(f"{key}={float(value):g}")
    return " ".join(parts)


def scan_source(path: str | Path, label: Optional[str] = None) -> list[MessageInfo]:
    """Scan every complete GRIB message in ``path`` using native ecCodes.

    The returned ``number`` is the 1-based ordinal of the message inside the
    source file -- the "原消息号" used in the handover manifest.
    """
    source_path = Path(path).resolve()
    if not source_path.is_file():
        raise FileNotFoundError(f"GRIB source not found: {source_path}")
    source_label = label if label is not None else source_path.name
    infos: list[MessageInfo] = []
    with open(source_path, "rb") as handle:
        ordinal = 0
        while True:
            gid = eccodes.codes_grib_new_from_file(handle)
            if gid is None:
                break
            ordinal += 1
            try:
                info = _read_message_handle(
                    gid, source_path=source_path, source_label=source_label, ordinal=ordinal
                )
            finally:
                eccodes.codes_release(gid)
            infos.append(info)
    if not infos:
        raise ValueError(f"no GRIB messages found in source file: {source_path}")
    return infos


def _read_message_handle(
    gid: int, *, source_path: Path, source_label: str, ordinal: int
) -> MessageInfo:
    offset = _get_int(gid, "offset", 0) or 0
    length = _get_int(gid, "totalLength")
    if not length or length <= 0:
        raise ValueError(f"cannot determine length of message #{ordinal} in {source_path}")

    data_date = _get_int(gid, "dataDate")
    data_time = _get_int(gid, "dataTime", 0) or 0
    end_step = _get_int(gid, "endStep")
    step_units = _get_int(gid, "stepUnits", 1)
    if data_date is None or end_step is None or step_units is None:
        raise ValueError(
            f"message #{ordinal} in {source_path} lacks normal forecast time keys "
            "(dataDate/dataTime/endStep/stepUnits)"
        )

    time_s = grib_ref_time_s(data_date, data_time)
    step_s, step_hours = grib_step_s(end_step, step_units)
    valid_s = time_s + step_s

    native_valid_s: Optional[int] = None
    validity_date = _get_int(gid, "validityDate")
    validity_time = _get_int(gid, "validityTime")
    if validity_date is not None and validity_time is not None:
        try:
            native_valid_s = grib_valid_native_s(validity_date, validity_time)
        except Exception:
            native_valid_s = None

    number_of_points = _get_int(gid, "numberOfDataPoints")
    number_of_missing = _get_int(gid, "numberOfMissing")
    all_missing = bool(
        number_of_points
        and number_of_missing is not None
        and number_of_missing >= number_of_points
    )

    grid_type = str(_safe_get(gid, "gridType", "unknown"))
    grid_md5 = _safe_get(gid, "md5GridSection")
    if grid_md5 is not None:
        grid_md5 = str(grid_md5)

    level_value = _safe_get(gid, "level", 0)
    try:
        level = float(level_value)
    except (TypeError, ValueError):
        level = 0.0

    return MessageInfo(
        source_path=source_path,
        source_label=source_label,
        source_name=source_path.name,
        number=ordinal,
        offset=offset,
        length=length,
        sha256=hash_file_range(source_path, offset, length),
        edition=_get_int(gid, "edition", 0) or 0,
        param_id=_get_int(gid, "paramId", -1) or -1,
        short_name=str(_safe_get(gid, "shortName", "unknown")),
        long_name=str(_safe_get(gid, "name", "")),
        grid_type=grid_type,
        grid_md5=grid_md5,
        grid_summary=_grid_summary(gid, grid_type),
        type_of_level=str(_safe_get(gid, "typeOfLevel", "unknown")),
        level=level,
        data_date=data_date,
        data_time=data_time,
        end_step=end_step,
        step_units=step_units,
        step_type=_safe_get(gid, "stepType") and str(_safe_get(gid, "stepType")),
        time_s=time_s,
        step_s=step_s,
        step_hours=step_hours,
        valid_s=valid_s,
        native_valid_s=native_valid_s,
        number_of_points=number_of_points,
        number_of_missing=number_of_missing,
        all_missing=all_missing,
    )


def registry_from_dict(data: dict[str, Any], base_dir: Path) -> Registry:
    batch_id = str(data.get("batch_id", "unnamed-batch"))
    groups: list[GroupSpec] = []
    for group_data in data.get("groups", []):
        group_id = str(group_data["id"])
        default_source = group_data.get("source")
        refs: list[MessageRef] = []
        for item in group_data.get("messages", []):
            if isinstance(item, int):
                if default_source is None:
                    raise ValueError(f"group {group_id!r}: numeric message entries need a group 'source'")
                refs.append(MessageRef(source=str(default_source), number=int(item)))
            elif isinstance(item, dict):
                source = item.get("source", default_source)
                number = item.get("number")
                if source is None or number is None:
                    raise ValueError(f"group {group_id!r}: message entry needs source and number: {item!r}")
                refs.append(MessageRef(source=str(source), number=int(number)))
            else:
                raise ValueError(f"group {group_id!r}: unsupported message entry {item!r}")
        if not refs:
            raise ValueError(f"group {group_id!r} has no messages")
        groups.append(GroupSpec(id=group_id, messages=tuple(refs)))
    if not groups:
        raise ValueError("registry contains no groups")
    return Registry(batch_id=batch_id, groups=tuple(groups), registry_path=base_dir)


def load_registry(path: str | Path) -> Registry:
    registry_path = Path(path).resolve()
    with open(registry_path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    registry = registry_from_dict(data, registry_path.parent)
    object.__setattr__(registry, "registry_path", registry_path)
    return registry


@dataclass
class Batch:
    """A resolved registry: every pointer maps to a scanned MessageInfo."""

    registry: Registry
    messages: dict[tuple[str, int], MessageInfo]
    source_infos: dict[str, list[MessageInfo]]

    def message_for(self, ref: MessageRef) -> MessageInfo:
        key = (ref.source, ref.number)
        if key not in self.messages:
            raise KeyError(f"registry points at unknown message {ref.source}#{ref.number}")
        return self.messages[key]

    def group_messages(self, group: GroupSpec) -> list[MessageInfo]:
        return [self.message_for(ref) for ref in group.messages]

    @property
    def all_messages(self) -> list[MessageInfo]:
        return [info for infos in self.source_infos.values() for info in infos]


def resolve_registry(registry: Registry) -> Batch:
    """Scan every referenced source and bind registry pointers to messages."""
    base_dir = registry.registry_path.parent if registry.registry_path else Path.cwd()
    source_infos: dict[str, list[MessageInfo]] = {}
    messages: dict[tuple[str, int], MessageInfo] = {}
    for label in registry.source_labels():
        source_path = Path(label)
        if not source_path.is_absolute():
            source_path = base_dir / source_path
        infos = scan_source(source_path, label=label)
        source_infos[label] = infos
        for info in infos:
            messages[(label, info.number)] = info
    for group in registry.groups:
        for ref in group.messages:
            if (ref.source, ref.number) not in messages:
                raise ValueError(
                    f"group {group.id!r} references {ref.source} message #{ref.number}, "
                    f"but the source has "
                    f"{len(source_infos.get(ref.source, []))} message(s)"
                )
    return Batch(registry=registry, messages=messages, source_infos=source_infos)


def registry_to_dict(registry: Registry) -> dict[str, Any]:
    return {
        "batch_id": registry.batch_id,
        "groups": [group.as_dict() for group in registry.groups],
    }
