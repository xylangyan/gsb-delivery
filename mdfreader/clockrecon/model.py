"""Shared constants and small data helpers for clock-segment reconciliation."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

# Classification of a compared sample pair / merged interval.
CLASS_MATCH = "match"
CLASS_MISMATCH = "mismatch"
CLASS_INCOMPARABLE = "incomparable"

# Machine-readable reason codes attached to intervals and sample points.
REASON_MATCH = "within_tolerance"
REASON_BOUNDARY = "exact_tolerance_boundary"
REASON_MISMATCH = "beyond_tolerance"
REASON_WITHDRAWN = "withdrawn_sampling"
REASON_INCOMPARABLE_INVALID = "mdf_invalid_samples"
REASON_INCOMPARABLE_MISSING = "missing_raster_samples"
REASON_INCOMPARABLE_UNANCHORED = "segment_not_anchored"
REASON_RESET_COLLISION = "local_second_reset_collision"
REASON_BATCH_SWITCH = "batch_switch"
REASON_SEGMENT_CROSSING = "signed_segment_boundary"
REASON_LATE_CALIBRATION = "late_calibration_segment"
REASON_LOCAL_RESIGN = "local_re_sign"

# Default numeric tolerance comparison is inclusive: a delta exactly equal to
# the tolerance is a match (the brief calls out boundaries "刚好压在容差上").
DEFAULT_BOUNDARY_EPS = 1e-12


@dataclass(frozen=True)
class Tolerance:
    """Tolerance specification.

    ``value_s`` is the allowed absolute clock difference in seconds.
    Comparison uses ``abs(delta) <= value_s`` when ``inclusive`` is true.
    ``boundary_eps_s`` only drives the *at boundary* flag; it never relaxes the
    classification itself.
    """

    value_s: float = 1.0
    inclusive: bool = True
    boundary_eps_s: float = DEFAULT_BOUNDARY_EPS

    def classify(self, delta_s: float) -> tuple[str, bool, float]:
        """Return ``(class, at_boundary, margin_s)`` for one signed delta."""
        magnitude = abs(float(delta_s))
        margin = float(self.value_s) - magnitude
        if self.inclusive:
            within = magnitude <= float(self.value_s)
        else:
            within = magnitude < float(self.value_s)
        at_boundary = abs(magnitude - float(self.value_s)) <= float(
            self.boundary_eps_s
        )
        if within:
            return CLASS_MATCH, at_boundary, margin
        return CLASS_MISMATCH, at_boundary, margin

    def to_dict(self) -> dict[str, Any]:
        return {
            "value_s": self.value_s,
            "inclusive": self.inclusive,
            "boundary_eps_s": self.boundary_eps_s,
            "comparison": "abs(delta_s) <= tolerance_s"
            if self.inclusive
            else "abs(delta_s) < tolerance_s",
        }


def is_finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def interval_dict(
    kind: str,
    start: float,
    end: float,
    reason: str,
    *,
    samples: int = 0,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    interval: dict[str, Any] = {
        "kind": kind,
        "start_s": round(float(start), 9),
        "end_s": round(float(end), 9),
        "reason": reason,
        "sample_count": int(samples),
    }
    if extra:
        interval.update(extra)
    return interval


def provenance_ref(
    *,
    file: str,
    volume_id: str | None = None,
    batch_id: str | None = None,
    dg: int | None = None,
    cg: int | None = None,
    channel: str | None = None,
    record_start: int | None = None,
    record_end: int | None = None,
    byte_start: int | None = None,
    byte_end: int | None = None,
    segment_id: str | None = None,
    signed_by: str | None = None,
) -> dict[str, Any]:
    """Build a JSON-serializable original-sampling provenance reference."""
    ref: dict[str, Any] = {"file": file}
    for name, value in (
        ("volume_id", volume_id),
        ("batch_id", batch_id),
        ("dg", dg),
        ("cg", cg),
        ("channel", channel),
        ("record_start", record_start),
        ("record_end", record_end),
        ("byte_start", byte_start),
        ("byte_end", byte_end),
        ("segment_id", segment_id),
        ("signed_by", signed_by),
    ):
        if value is not None:
            ref[name] = value
    return ref


def to_jsonable(obj: Any) -> Any:
    """Recursively convert numpy scalars/arrays and dataclasses to JSON data."""
    if hasattr(obj, "to_dict") and not isinstance(obj, type):
        return to_jsonable(obj.to_dict())
    if isinstance(obj, dict):
        return {str(k): to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_jsonable(v) for v in obj]
    if isinstance(obj, (str, bool)) or obj is None:
        return obj
    if isinstance(obj, int):
        return int(obj)
    if isinstance(obj, float):
        if math.isnan(obj):
            return None
        if math.isinf(obj):
            return float(obj)
        return float(obj)
    try:
        import numpy as np

        if isinstance(obj, np.generic):
            return to_jsonable(obj.item())
        if isinstance(obj, np.ndarray):
            return to_jsonable(obj.tolist())
    except ImportError:  # pragma: no cover
        pass
    return str(obj)
