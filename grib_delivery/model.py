"""Data model for registered GRIB source groups and volume checks."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional


@dataclass(frozen=True)
class MessageRef:
    """Pointer to one complete GRIB message inside a source file."""

    source: str
    number: int

    def as_dict(self) -> dict[str, Any]:
        return {"source": self.source, "number": self.number}


@dataclass(frozen=True)
class GroupSpec:
    """An indivisible registered source group: its messages stay in one volume."""

    id: str
    messages: tuple[MessageRef, ...]

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "messages": [m.as_dict() for m in self.messages]}


@dataclass(frozen=True)
class Registry:
    """Group registration loaded from a JSON document."""

    batch_id: str
    groups: tuple[GroupSpec, ...]
    registry_path: Optional[Path] = None

    def source_labels(self) -> tuple[str, ...]:
        seen: list[str] = []
        for group in self.groups:
            for ref in group.messages:
                if ref.source not in seen:
                    seen.append(ref.source)
        return tuple(seen)


@dataclass
class MessageInfo:
    """Header facts for one original GRIB message.

    Time coordinates use the exact same conversion as cfgrib's computed
    ``time`` / ``step`` / ``valid_time`` keys so scheduling matches what the
    downstream readers see, without decoding field values.
    """

    source_path: Path
    source_label: str
    source_name: str
    number: int
    offset: int
    length: int
    sha256: str
    edition: int
    param_id: int
    short_name: str
    long_name: str
    grid_type: str
    grid_md5: Optional[str]
    grid_summary: str
    type_of_level: str
    level: float
    data_date: int
    data_time: int
    end_step: int
    step_units: int
    step_type: Optional[str]
    time_s: int
    step_s: int
    step_hours: float
    valid_s: int
    native_valid_s: Optional[int]
    number_of_points: Optional[int]
    number_of_missing: Optional[int]
    all_missing: bool

    @property
    def coord_key(self) -> tuple[int, int]:
        return (self.time_s, self.step_s)

    def ref_descriptor(self) -> dict[str, Any]:
        return {
            "source": self.source_label,
            "source_file": self.source_name,
            "original_message_number": self.number,
            "sha256": self.sha256,
            "group_id": None,
        }


@dataclass
class Violation:
    """One rule violation found while evaluating a candidate volume."""

    kind: str
    message: str
    refs: list[dict[str, Any]] = field(default_factory=list)
    detail: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "message": self.message,
            "refs": self.refs,
            "detail": self.detail,
        }


@dataclass
class VolumeCheck:
    """Result of applying both stations' rules to a candidate message set."""

    messages: list[MessageInfo]
    times_sorted: list[int]
    steps_sorted: list[int]
    pair_messages: dict[tuple[int, int], list[MessageInfo]]
    valid_messages: dict[int, list[MessageInfo]]
    phantom_cells: list[tuple[int, int]]
    violations: list[Violation]

    @property
    def ok(self) -> bool:
        return not self.violations

    def violation_kinds(self) -> list[str]:
        return [v.kind for v in self.violations]


class DeliveryError(RuntimeError):
    """Base class for delivery planning failures."""


class BatchScopeError(DeliveryError):
    """The batch contains fields outside the single-family processing scope."""


class IndivisibleGroupConflict(DeliveryError):
    """A whole group already violates a uniqueness rule internally.

    The group cannot be split, so no valid volume can contain it; the two (or
    more) offending original messages must be reported and no partial batch
    may be shipped.
    """

    def __init__(self, group_id: str, violations: list[Violation]):
        self.group_id = group_id
        self.violations = violations
        details = "; ".join(v.message for v in violations)
        super().__init__(
            f"不可拆分组 {group_id!r} 自身存在无法通过分册消除的冲突，"
            f"请核对原件后再发批：{details}"
        )
