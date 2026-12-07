"""Write output volumes by concatenating original GRIB message bytes."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .inventory import copy_message_block
from .planner import PlannedVolume

_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


def volume_filename(volume: PlannedVolume) -> str:
    groups = "-".join(_SAFE_NAME.sub("_", gid) for gid in volume.group_ids)
    return f"vol-{volume.index:02d}_{groups}.grib"


def write_volume(volume: PlannedVolume, output_dir: str | Path) -> Path:
    """Create one volume file with the selected messages copied byte-for-byte."""
    output_directory = Path(output_dir)
    output_directory.mkdir(parents=True, exist_ok=True)
    output_path = output_directory / volume_filename(volume)
    with open(output_path, "wb") as handle:
        for message in volume.messages:
            copied_hash = copy_message_block(message, handle)
            if copied_hash != message.sha256:
                raise IOError(
                    f"byte copy mismatch for {message.source_name}#{message.number}: "
                    f"expected {message.sha256}, got {copied_hash}"
                )
    return output_path


def write_json(path: str | Path, payload: dict[str, Any]) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=False)
        handle.write("\n")
    return path
