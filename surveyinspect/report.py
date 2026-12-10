"""JSON / text rendering for inspection and route products."""

from __future__ import annotations

import dataclasses
import json
from fractions import Fraction
from pathlib import Path
from typing import Any

from .geometry import Rect


def jsonable(value: Any) -> Any:
    """Convert domain objects to JSON-safe data while keeping rationals exact."""
    if isinstance(value, Fraction):
        return str(value)
    if isinstance(value, Rect):
        return value.to_json()
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: jsonable(getattr(value, field.name))
            for field in dataclasses.fields(value)
        }
    if isinstance(value, dict):
        return {str(key): jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [jsonable(item) for item in value]
    if isinstance(value, Path):
        return str(value)
    return value


def dump_json(payload: Any, path: str | Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(jsonable(payload), ensure_ascii=False, indent=2, sort_keys=False)
        + "\n",
        encoding="utf-8",
    )
    return path


def render_area_table(area_by_groups: dict[Fraction, Fraction]) -> str:
    lines = ["独立组数 | 面积(精确) | 面积(小数)"]
    for groups in sorted(area_by_groups):
        area = area_by_groups[groups]
        lines.append(f"   {groups}    | {str(area):>10} | {float(area):.6f}")
    return "\n".join(lines)
