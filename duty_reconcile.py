"""
Offline reconciliation for the legacy duty-desk dual RFC3339 labels.

The old duty desk signed every sampling instant twice with the frozen
``strict_rfc3339`` formatter: a UTC label (``...Z``) and a local-offset
label (``...+HH:MM``).  The frozen formatting rounds the source binary
float to the nearest microsecond and the registered local offset is
selected by half-open whole-second intervals of the *rounded bucket
second*, so sub-microsecond moments that lie on opposite sides of a
handover can collapse onto one identical label pair.

This module is the offline determination instrument.  It replays the
exact frozen signing (reusing ``strict_rfc3339``'s rounding and string
builders) with offset rules supplied as pure data -- no ``TZ`` change
and no clock access -- reads frozen labels back through the same
semantics, intersects the resulting rounding cells with the
device-allowed original-time domains (plain binary-float intervals or
short equidistant-step formulas for large rolls) and with the
verification receipts (certified originals and pairwise separation
windows), and classifies every signing group as:

* ``confirmed`` (确认): every source-time assignment that satisfies all
  labels, allowed domains and receipts puts the group on one common
  handover side;
* ``pending_review`` (待核): admissible evidence exists but the shift
  side or the rule version is not unique, or a frozen-format anomaly
  blocks the local substitute;
* ``cannot_sign_together`` (无法一起签收): no joint assignment satisfies
  all evidence, and the receipts that drive the contradiction are
  named.

The two original entry points in :mod:`strict_rfc3339` are not modified.
"""

from __future__ import annotations

import argparse
import calendar
import itertools
import json
import math
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import strict_rfc3339 as frozen

STATUS_CONFIRMED = "confirmed"
STATUS_PENDING = "pending_review"
STATUS_CONFLICT = "cannot_sign_together"

STATUS_ZH = {
    STATUS_CONFIRMED: "确认",
    STATUS_PENDING: "待核",
    STATUS_CONFLICT: "无法一起签收",
}

SIDE_BEFORE = "before_handover"
SIDE_AFTER = "after_handover"

SIDE_ZH = {SIDE_BEFORE: "交班UTC之前", SIDE_AFTER: "交班UTC之后"}

ANOMALY_NON_WHOLE_MINUTE = "local_offset_not_whole_minute"
ANOMALY_NO_RULE_SEGMENT = "rule_has_no_interval_for_bucket"
ANOMALY_LABEL_UNREADABLE = "frozen_label_unreadable"
ANOMALY_LABEL_PAIR_MISMATCH = "utc_local_bucket_mismatch"


class DutyReconcileError(ValueError):
    """Base class for offline reconciliation input problems."""


class CaseFormatError(DutyReconcileError):
    """A case document is missing required structure."""


class LocalFormatAnomaly(DutyReconcileError):
    """
    The frozen local entry path cannot produce a label for a rule.

    This mirrors the ``ValueError`` raised by
    ``strict_rfc3339.timestamp_to_rfc3339_localoffset`` when the local
    offset is not a whole minute.  The sampled record still exists; the
    anomaly is evidence about the rule version, never a reason to drop
    the sample.
    """

    def __init__(self, code: str, rule_id: str, bucket_second: int | None,
                 offset_seconds: int | None, message: str):
        super().__init__(message)
        self.code = code
        self.rule_id = rule_id
        self.bucket_second = bucket_second
        self.offset_seconds = offset_seconds
        self.message = message

    def to_dict(self, sample_id: str | None = None) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "rule_id": self.rule_id,
            "sample_id": sample_id,
            "bucket_second": self.bucket_second,
            "offset_seconds": self.offset_seconds,
        }


@dataclass(frozen=True)
class OffsetSegment:
    """
    A half-open integer-second interval ``[start, end)`` with one offset.

    ``start=None`` means negative infinity and ``end=None`` means positive
    infinity.  Interval keys are the rounded UTC bucket seconds used by
    the frozen formatter, not the unrounded source instant.
    """

    start: int | None
    end: int | None
    offset_seconds: int

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "OffsetSegment":
        return cls(
            start=None if raw.get("start") is None else int(raw["start"]),
            end=None if raw.get("end") is None else int(raw["end"]),
            offset_seconds=int(raw["offset_seconds"]),
        )

    def contains_bucket(self, bucket_second: int) -> bool:
        if self.start is not None and bucket_second < self.start:
            return False
        if self.end is not None and bucket_second >= self.end:
            return False
        return True


@dataclass(frozen=True)
class OffsetRule:
    """A registered local-offset rule version: piecewise constant offsets."""

    rule_id: str
    segments: tuple[OffsetSegment, ...]
    description: str = ""

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "OffsetRule":
        segments = tuple(OffsetSegment.from_dict(item) for item in raw.get("segments", []))
        if not segments:
            raise CaseFormatError(f"rule {raw.get('id')!r} has no segments")
        return cls(
            rule_id=str(raw["id"]),
            segments=segments,
            description=str(raw.get("description", "")),
        )

    def offset_at(self, bucket_second: int) -> int:
        for segment in self.segments:
            if segment.contains_bucket(bucket_second):
                return segment.offset_seconds
        raise LocalFormatAnomaly(
            ANOMALY_NON_WHOLE_MINUTE,
            self.rule_id,
            bucket_second,
            None,
            f"偏移规则 {self.rule_id} 覆盖桶秒 {bucket_second} 的半开区间未定义",
        )

    def sign_local(self, timestamp: float) -> str:
        return sign_local_with_rule(timestamp, self)


@dataclass(frozen=True)
class LabelReading:
    """The exact bucket encoded by one frozen RFC3339 label."""

    label: str
    kind: str
    bucket_second: int
    microsecond: int
    bucket_index: int
    offset_seconds: int
    wall_second: int | None
    valid: bool = True
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "kind": self.kind,
            "bucket_second": self.bucket_second,
            "microsecond": self.microsecond,
            "bucket_index_microseconds": self.bucket_index,
            "offset_seconds": self.offset_seconds,
            "wall_second": self.wall_second,
            "valid": self.valid,
            "error": self.error,
        }


@dataclass(frozen=True)
class FloatInterval:
    """A closed interval over actual binary-float source seconds."""

    lo: float
    hi: float

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "FloatInterval":
        return cls(lo=float(raw["lo"]), hi=float(raw["hi"]))

    def contains(self, value: float) -> bool:
        return self.lo <= value <= self.hi

    def intersects(self, other: "FloatInterval") -> bool:
        return self.lo <= other.hi and other.lo <= self.hi

    def intersection(self, other: "FloatInterval") -> "FloatInterval | None":
        lo = max(self.lo, other.lo)
        hi = min(self.hi, other.hi)
        return FloatInterval(lo, hi) if lo <= hi else None

    def distance_range(self, other: "FloatInterval") -> tuple[float, float]:
        """Achievable ``|x - y|`` range for ``x`` in self, ``y`` in other."""
        distance_max = max(abs(self.lo - other.hi), abs(self.hi - other.lo))
        if self.hi < other.lo:
            distance_min = other.lo - self.hi
        elif other.hi < self.lo:
            distance_min = self.lo - other.hi
        else:
            distance_min = 0.0
        return distance_min, distance_max

    def sides(self, handover_second: float) -> set[str]:
        sides: set[str] = set()
        if self.lo < handover_second:
            sides.add(SIDE_BEFORE)
        if self.hi >= handover_second:
            sides.add(SIDE_AFTER)
        if self.lo >= handover_second:
            sides.add(SIDE_AFTER)
        return sides

    def to_dict(self) -> list[float]:
        return [self.lo, self.hi]


@dataclass(frozen=True)
class EquidistantFormula:
    """
    Short formula for a large roll's allowed original times.

    Tiers are ``base + k * step`` for ``k = 0 .. count - 1``, evaluated
    with ordinary binary-float arithmetic exactly as the device formula
    would.  When ``half_width > 0`` each tier is an interval
    ``[tier - half_width, tier + half_width]`` (equal-step windows);
    otherwise each tier is a single allowed binary float.

    Only the index window that can intersect a query interval is computed
    analytically; the whole roll is never enumerated.
    """

    base: float
    step: float
    count: int
    half_width: float = 0.0

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "EquidistantFormula":
        count = int(raw["count"])
        if count <= 0:
            raise CaseFormatError("equidistant formula count must be positive")
        step = float(raw["step"])
        if step <= 0.0:
            raise CaseFormatError("equidistant formula step must be positive")
        return cls(
            base=float(raw["base"]),
            step=step,
            count=count,
            half_width=float(raw.get("half_width", 0.0)),
        )

    def tier_value(self, index: int) -> float:
        return self.base + index * self.step

    def contains(self, value: float) -> bool:
        nearest = int(round((value - self.base) / self.step))
        for index in (nearest - 1, nearest, nearest + 1):
            if 0 <= index < self.count:
                tier = self.tier_value(index)
                if abs(value - tier) <= self.half_width:
                    return True
        return False

    def matched_components(self, query: FloatInterval) -> list[tuple[int, FloatInterval]]:
        """
        Return ``(index, component)`` pairs whose tier/window intersects
        ``query``, using index arithmetic plus boundary verification.
        """
        width = self.half_width
        index_lo = math.ceil((query.lo - width - self.base) / self.step)
        index_hi = math.floor((query.hi + width - self.base) / self.step)
        index_lo = max(index_lo, 0)
        index_hi = min(index_hi, self.count - 1)

        candidates = list(range(max(index_lo - 1, 0), min(index_hi + 1, self.count - 1) + 1))
        matched: list[tuple[int, FloatInterval]] = []
        for index in candidates:
            tier = self.tier_value(index)
            component = (
                FloatInterval(tier - width, tier + width)
                if width > 0.0
                else FloatInterval(tier, tier)
            )
            if component.intersects(query):
                matched.append((index, component))
        return matched

    def matches_point(self, value: float) -> bool:
        return self.contains(value)


@dataclass
class Receipt:
    """A verification slip (回单/校验单) constraining one or two samples."""

    receipt_id: str
    kind: str
    sample_id: str | None = None
    other_sample_id: str | None = None
    value_seconds: float | None = None
    min_separation_seconds: float | None = None
    max_separation_seconds: float | None = None
    note: str = ""

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Receipt":
        kind = str(raw["kind"])
        return cls(
            receipt_id=str(raw["id"]),
            kind=kind,
            sample_id=raw.get("sample_id"),
            other_sample_id=raw.get("other_sample_id"),
            value_seconds=None if raw.get("value_seconds") is None else float(raw["value_seconds"]),
            min_separation_seconds=(
                None if raw.get("min_separation_seconds") is None
                else float(raw["min_separation_seconds"])
            ),
            max_separation_seconds=(
                None if raw.get("max_separation_seconds") is None
                else float(raw["max_separation_seconds"])
            ),
            note=str(raw.get("note", "")),
        )

    def referenced_samples(self) -> tuple[str, ...]:
        return tuple(sid for sid in (self.sample_id, self.other_sample_id) if sid)


def frozen_bucket(timestamp: float) -> tuple[int, int, int]:
    """Return ``(bucket_second, microsecond_remainder, total_microsecond_index)``."""
    seconds, microseconds = frozen._seconds_and_microseconds(float(timestamp))
    return seconds, microseconds, seconds * 1_000_000 + microseconds


def sign_utc(timestamp: float) -> str:
    """Sign a source float with the frozen UTC entry point."""
    return frozen.timestamp_to_rfc3339_utcoffset(float(timestamp))


def sign_local_with_rule(timestamp: float, rule: OffsetRule) -> str:
    """
    Sign a source float with the frozen local format but a registered
    offset rule instead of the process timezone.

    The rounding and wall-time construction are exactly those of
    ``strict_rfc3339.timestamp_to_rfc3339_localoffset``; only the offset
    source is replaced by the pure-data rule (the "local-time substitute"
    for old entry samples).
    """
    value = float(timestamp)
    seconds, microseconds = frozen._seconds_and_microseconds(value)
    offset_seconds = rule.offset_at(seconds)

    if abs(offset_seconds) % 60 != 0:
        raise LocalFormatAnomaly(
            ANOMALY_NON_WHOLE_MINUTE,
            rule.rule_id,
            seconds,
            offset_seconds,
            f"偏移规则 {rule.rule_id} 在桶秒 {seconds} 给出 {offset_seconds} 秒"
            f"（{offset_seconds // 3600:02d}:{abs(offset_seconds) % 3600 // 60:02d}:"
            f"{abs(offset_seconds) % 60:02d}），偏差不是整分钟，冻结的本地 RFC3339 标签无法生成",
        )

    wall_tuple = time.gmtime(seconds + offset_seconds)
    datestring = frozen._make_datestring_start(wall_tuple, microseconds)
    offset_minutes = abs(offset_seconds) // 60
    offset_hours = offset_minutes // 60
    offset_minutes %= 60
    datestring += "-" if offset_seconds < 0 else "+"
    datestring += f"{offset_hours:02d}:{offset_minutes:02d}"
    return datestring


def try_sign_local(timestamp: float, rule: OffsetRule) -> tuple[str | None, LocalFormatAnomaly | None]:
    try:
        return sign_local_with_rule(timestamp, rule), None
    except LocalFormatAnomaly as anomaly:
        return None, anomaly


def parse_label(datestring: str) -> LabelReading:
    """
    Read a frozen label back into its exact bucket.

    Fractional digits are the microsecond remainder with trailing zeros
    stripped by the formatter, so ``.4`` means 400000 microseconds and
    ``.999999`` means 999999.  For a local label the bucket second is the
    encoded wall second minus the printed offset, i.e. the same rounded
    UTC bucket the signer used.
    """
    if not frozen.validate_rfc3339(datestring):
        return LabelReading(
            label=datestring,
            kind="unknown",
            bucket_second=0,
            microsecond=0,
            bucket_index=0,
            offset_seconds=0,
            wall_second=None,
            valid=False,
            error="not a valid strict_rfc3339 label",
        )

    groups = frozen.rfc3339_regex.match(datestring).groups()
    year, month, day, hour, minute, second = (int(part) for part in groups[:6])
    wall_second = calendar.timegm((year, month, day, hour, minute, second, 0, 0, 0))

    microsecond = 0
    fractional = groups[6]
    if fractional:
        digits = fractional[1:]
        microsecond = int(digits.ljust(6, "0")[:6])

    if groups[7] == "Z":
        kind = "utc"
        offset_seconds = 0
        bucket_second = wall_second
    else:
        kind = "local"
        sign = 1 if groups[8] == "+" else -1
        offset_seconds = sign * (int(groups[9]) * 3600 + int(groups[10]) * 60)
        bucket_second = wall_second - offset_seconds

    return LabelReading(
        label=datestring,
        kind=kind,
        bucket_second=bucket_second,
        microsecond=microsecond,
        bucket_index=bucket_second * 1_000_000 + microsecond,
        offset_seconds=offset_seconds,
        wall_second=wall_second,
    )


def rounding_cell(reading: LabelReading) -> FloatInterval:
    """
    Ideal microsecond-rounding cell of a label's bucket index.

    The frozen formatter computes ``int(round(t * 1e6))`` on the actual
    binary float product; away from half-microsecond ties the admissible
    source seconds are the cell ``[n - 0.5, n + 0.5)`` microseconds
    around bucket index ``n``.  Exact candidate points are always checked
    by re-signing with the frozen entry points rather than by the cell.
    """
    center_microseconds = reading.bucket_index
    return FloatInterval(
        (center_microseconds - 0.5) / 1_000_000.0,
        (center_microseconds + 0.5) / 1_000_000.0,
    )


def format_source_seconds(value: float) -> str:
    """Render a source float in microseconds while keeping its binary repr."""
    return f"{value * 1_000_000:.12g}us（原二进制浮点 {value!r}s）"


def handover_side(value: float, handover_second: float) -> str:
    return SIDE_BEFORE if value < handover_second else SIDE_AFTER


def _dedupe_anomaly(anomalies: list[dict[str, Any]], anomaly: dict[str, Any]) -> None:
    key = (
        anomaly["code"],
        anomaly.get("rule_id"),
        anomaly.get("sample_id"),
        anomaly.get("bucket_second"),
        anomaly.get("offset_seconds"),
    )
    if not any(
        (
            item["code"],
            item.get("rule_id"),
            item.get("sample_id"),
            item.get("bucket_second"),
            item.get("offset_seconds"),
        )
        == key
        for item in anomalies
    ):
        anomalies.append(anomaly)


@dataclass
class ResolvedSample:
    sample_id: str
    readings: dict[str, LabelReading]
    warnings: list[str] = field(default_factory=list)
    domains_by_rule: dict[str, dict[str, Any]] = field(default_factory=dict)


def _load_rules(case: dict[str, Any]) -> dict[str, OffsetRule]:
    rules: dict[str, OffsetRule] = {}
    for raw_rule in case.get("rules", []):
        rule = OffsetRule.from_dict(raw_rule)
        if rule.rule_id in rules:
            raise CaseFormatError(f"duplicate rule id {rule.rule_id}")
        rules[rule.rule_id] = rule
    return rules


def _load_samples(case: dict[str, Any]) -> dict[str, dict[str, Any]]:
    samples: dict[str, dict[str, Any]] = {}
    for raw_sample in case.get("samples", []):
        sample_id = str(raw_sample["id"])
        if sample_id in samples:
            raise CaseFormatError(f"duplicate sample id {sample_id}")
        samples[sample_id] = raw_sample
    return samples


def _load_receipts(case: dict[str, Any]) -> dict[str, Receipt]:
    receipts: dict[str, Receipt] = {}
    for raw_receipt in case.get("receipts", []):
        receipt = Receipt.from_dict(raw_receipt)
        if receipt.receipt_id in receipts:
            raise CaseFormatError(f"duplicate receipt id {receipt.receipt_id}")
        receipts[receipt.receipt_id] = receipt
    return receipts


def _parse_sample_labels(sample: dict[str, Any], anomalies: list[dict[str, Any]],
                          sample_id: str) -> dict[str, LabelReading]:
    readings: dict[str, LabelReading] = {}
    for kind_key, field_name in (("utc", "utc_label"), ("local", "local_label")):
        label = sample.get(field_name)
        if label is None:
            continue
        reading = parse_label(str(label))
        readings[kind_key] = reading
        if not reading.valid:
            _dedupe_anomaly(anomalies, {
                "code": ANOMALY_LABEL_UNREADABLE,
                "message": f"sample {sample_id} has an unreadable frozen {kind_key} label: {label!r}",
                "rule_id": None,
                "sample_id": sample_id,
                "bucket_second": None,
                "offset_seconds": None,
                "label": label,
            })
    if "utc" in readings and "local" in readings:
        if readings["utc"].bucket_index != readings["local"].bucket_index:
            _dedupe_anomaly(anomalies, {
                "code": ANOMALY_LABEL_PAIR_MISMATCH,
                "message": (
                    f"sample {sample_id}: UTC bucket index "
                    f"{readings['utc'].bucket_index} differs from local label bucket "
                    f"{readings['local'].bucket_index}"
                ),
                "rule_id": None,
                "sample_id": sample_id,
                "bucket_second": readings["utc"].bucket_second,
                "offset_seconds": readings["local"].offset_seconds,
            })
    return readings


def _allowed_domain(sample: dict[str, Any]) -> FloatInterval | EquidistantFormula | None:
    if "allowed_interval" in sample and sample["allowed_interval"] is not None:
        return FloatInterval.from_dict(sample["allowed_interval"])
    if "allowed_formula" in sample and sample["allowed_formula"] is not None:
        return EquidistantFormula.from_dict(sample["allowed_formula"])
    return None


def _point_passes_allowed(value: float, allowed: FloatInterval | EquidistantFormula | None) -> bool:
    if allowed is None:
        return True
    return allowed.contains(value)


def _resolve_domain(sample: dict[str, Any], readings: dict[str, LabelReading],
                    rule: OffsetRule, anomalies: list[dict[str, Any]],
                    sample_id: str) -> dict[str, Any]:
    """
    Resolve the sample's admissible original moments under one rule.

    Explicit candidate floats (the named 小样 / device tiers) are checked
    by re-signing; label-only records are narrowed through the rounding
    cell and the short-form allowed domain using analytic index math.
    """
    allowed = _allowed_domain(sample)
    candidates_raw = sample.get("candidates_seconds")

    if candidates_raw is not None:
        candidates: list[dict[str, Any]] = []
        label_rejections: list[dict[str, Any]] = []
        for index, raw_value in enumerate(candidates_raw):
            value = float(raw_value)
            if not _point_passes_allowed(value, allowed):
                label_rejections.append({
                    "value": value, "origin": f"candidate[{index}]",
                    "reason": "outside_device_allowed_domain",
                })
                continue
            signed_utc: str | None = None
            signed_local: str | None = None
            label_ok = True
            rejection: dict[str, Any] = {
                "value": value, "origin": f"candidate[{index}]",
                "expected_utc": readings["utc"].label if "utc" in readings else None,
                "expected_local": readings["local"].label if "local" in readings else None,
            }

            if "utc" in readings and readings["utc"].valid:
                signed_utc = sign_utc(value)
                if signed_utc != readings["utc"].label:
                    label_ok = False
                    rejection["actual_utc"] = signed_utc
                    rejection["reason"] = "utc_label_mismatch"

            signed_local, anomaly = try_sign_local(value, rule)
            if anomaly is not None:
                _dedupe_anomaly(anomalies, anomaly.to_dict(sample_id))
                label_ok = False
                rejection["reason"] = anomaly.code
                rejection["anomaly"] = anomaly.message
            elif "local" in readings and readings["local"].valid:
                if signed_local != readings["local"].label:
                    label_ok = False
                    rejection["actual_local"] = signed_local
                    rejection["reason"] = "local_label_mismatch"

            if label_ok:
                candidates.append({
                    "value": value,
                    "origin": f"candidate[{index}]",
                    "signed_utc": signed_utc,
                    "signed_local": signed_local,
                })
            else:
                label_rejections.append(rejection)
        return {"kind": "points", "candidates": candidates,
                "label_rejections": label_rejections}

    anchor = readings.get("utc") or readings.get("local")
    if anchor is None or not anchor.valid:
        if isinstance(allowed, EquidistantFormula):
            components = allowed.matched_components(FloatInterval(
                allowed.base - allowed.half_width - 1.0,
                allowed.base + allowed.half_width + allowed.count * allowed.step + 1.0,
            ))
            return {
                "kind": "points",
                "candidates": [
                    {
                        "value": tier,
                        "origin": f"formula k={index}",
                        "signed_utc": None,
                        "signed_local": None,
                    }
                    for index, _component in components
                ],
            }
        if isinstance(allowed, FloatInterval):
            return {"kind": "intervals", "components": [allowed.to_dict()]}
        return {"kind": "intervals", "components": []}

    cell = rounding_cell(anchor)

    if isinstance(allowed, EquidistantFormula):
        matched = allowed.matched_components(cell)
        candidates = []
        for index, component in matched:
            tier = allowed.tier_value(index)
            signed_utc = sign_utc(tier)
            signed_local, anomaly = try_sign_local(tier, rule)
            if anomaly is not None:
                _dedupe_anomaly(anomalies, anomaly.to_dict(sample_id))
            utc_ok = signed_utc == readings["utc"].label if "utc" in readings else True
            local_ok = (
                signed_local == readings["local"].label
                if "local" in readings and readings["local"].valid
                else True
            )
            if utc_ok and local_ok:
                candidates.append({
                    "value": tier,
                    "origin": f"formula k={index}",
                    "signed_utc": signed_utc,
                    "signed_local": signed_local,
                })
        return {"kind": "points", "candidates": candidates}

    if isinstance(allowed, FloatInterval):
        clipped = cell.intersection(allowed)
        if clipped is None:
            return {"kind": "intervals", "components": []}
        return {"kind": "intervals", "components": [clipped.to_dict()]}

    return {"kind": "intervals", "components": [cell.to_dict()]}


def _check_receipt(receipt: Receipt, assignment: dict[str, dict[str, Any]]) -> dict[str, Any]:
    if receipt.kind == "verified_value":
        target = receipt.sample_id
        if target not in assignment:
            return {"receipt_id": receipt.receipt_id, "ok": False,
                    "detail": f"verified receipt names unknown sample {target}"}
        actual = assignment[target]["value"]
        expected = receipt.value_seconds
        ok = actual == expected
        return {
            "receipt_id": receipt.receipt_id,
            "kind": receipt.kind,
            "ok": ok,
            "detail": (
                f"{target} 原时刻 {format_source_seconds(actual)}；"
                f"回单核值 {format_source_seconds(expected)}"
            ),
        }

    if receipt.kind == "separation_window":
        first = receipt.sample_id
        second = receipt.other_sample_id
        if first not in assignment or second not in assignment:
            return {"receipt_id": receipt.receipt_id, "ok": False,
                    "detail": "separation receipt names unknown sample"}
        first_value = assignment[first]["value"]
        second_value = assignment[second]["value"]
        distance = abs(first_value - second_value)
        low = receipt.min_separation_seconds
        high = receipt.max_separation_seconds
        ok = True
        if low is not None and distance < low:
            ok = False
        if high is not None and distance > high:
            ok = False
        window = "[" + ", ".join(
            f"{bound * 1_000_000:g}us" if bound is not None else "-inf"
            for bound in (low, high)
        ) + "]"
        return {
            "receipt_id": receipt.receipt_id,
            "kind": receipt.kind,
            "ok": ok,
            "detail": (
                f"|{first} - {second}| = {distance * 1_000_000:.12g}us，"
                f"允许间隔窗口 {window}"
            ),
        }

    return {"receipt_id": receipt.receipt_id, "kind": receipt.kind, "ok": True,
            "detail": f"未识别的回单类型 {receipt.kind!r}，不参与约束"}


def _receipts_for_group(receipts: dict[str, Receipt], sample_ids: list[str]) -> list[Receipt]:
    group_set = set(sample_ids)
    active = []
    for receipt in receipts.values():
        referenced = set(receipt.referenced_samples())
        if not referenced or referenced <= group_set:
            active.append(receipt)
    return active


def _bundle_record(rule_id: str, sample_ids: list[str], combo: tuple[dict[str, Any], ...],
                    handover_second: float, checks: list[dict[str, Any]]) -> dict[str, Any]:
    assignment: dict[str, Any] = {}
    pattern: list[str] = []
    for sample_id, candidate in zip(sample_ids, combo):
        value = candidate["value"]
        side = handover_side(value, handover_second)
        pattern.append(side)
        assignment[sample_id] = {
            "value_seconds": value,
            "value_repr": repr(value),
            "origin": candidate.get("origin"),
            "side": side,
            "signed_utc": candidate.get("signed_utc"),
            "signed_local": candidate.get("signed_local"),
        }
    failed = [check["receipt_id"] for check in checks if not check["ok"]]
    return {
        "rule_id": rule_id,
        "assignments": assignment,
        "side_pattern": pattern,
        "all_same_side": len(set(pattern)) == 1,
        "common_side": pattern[0] if len(set(pattern)) == 1 else None,
        "receipt_checks": checks,
        "failed_receipts": failed,
        "satisfied": not failed,
    }


def _enumerate_point_bundles(rule: OffsetRule, sample_ids: list[str],
                             domains: dict[str, dict[str, Any]],
                             active_receipts: list[Receipt],
                             handover_second: float) -> list[dict[str, Any]]:
    domain_lists = [domains[sample_id]["candidates"] for sample_id in sample_ids]
    bundles: list[dict[str, Any]] = []
    for combo in itertools.product(*domain_lists):
        assignment_views = {
            sample_id: {"value": candidate["value"]}
            for sample_id, candidate in zip(sample_ids, combo)
        }
        checks = [_check_receipt(receipt, assignment_views) for receipt in active_receipts]
        bundles.append(_bundle_record(rule.rule_id, sample_ids, combo, handover_second, checks))
    return bundles


def _solve_interval_domains(rule: OffsetRule, sample_ids: list[str],
                            domains: dict[str, dict[str, Any]],
                            active_receipts: list[Receipt],
                            handover_second: float) -> dict[str, Any]:
    """
    Interval-level feasibility for label-cell domains without named
    candidate floats.  Uses interval distance ranges and point containment
    so large cells are never enumerated into binary floats.
    """
    components = {
        sample_id: [FloatInterval(lo, hi) for lo, hi in domains[sample_id]["components"]]
        for sample_id in sample_ids
    }

    for receipt in active_receipts:
        if receipt.kind == "verified_value" and receipt.sample_id in components:
            target = receipt.sample_id
            value = receipt.value_seconds
            kept = [interval for interval in components[target] if interval.contains(value)]
            if not kept:
                return {"feasible": False, "patterns": [], "reason":
                        f"回单核值 {value!r} 不在 {target} 的标签/允许域内"}
            components[target] = [FloatInterval(value, value)]
        elif receipt.kind == "separation_window":
            first = receipt.sample_id
            second = receipt.other_sample_id
            if first not in components or second not in components:
                continue
            feasible_distance = False
            for left in components[first]:
                for right in components[second]:
                    distance_min, distance_max = left.distance_range(right)
                    low = receipt.min_separation_seconds
                    high = receipt.max_separation_seconds
                    if low is not None and distance_max < low:
                        continue
                    if high is not None and distance_min > high:
                        continue
                    feasible_distance = True
            if not feasible_distance:
                return {"feasible": False, "patterns": [], "reason":
                        f"间隔回单 {receipt.receipt_id} 的窗口在两样本的区间域之间不可达"}

    pattern_options: set[tuple[str, ...]] = set()
    side_sets = []
    for sample_id in sample_ids:
        sides: set[str] = set()
        for interval in components[sample_id]:
            sides |= interval.sides(handover_second)
        side_sets.append(sides or {SIDE_AFTER})
    for pattern in itertools.product(*sorted(side_sets)):
        pattern_options.add(tuple(pattern))

    return {
        "feasible": True,
        "patterns": sorted(pattern_options),
        "components": {sid: [interval.to_dict() for interval in intervals]
                       for sid, intervals in components.items()},
    }


def _classify_patterns(patterns: list[tuple[str, ...]]) -> tuple[str, str]:
    unique = sorted(set(patterns))
    if not unique:
        return STATUS_CONFLICT, "不存在满足全部证据的源时刻赋值"
    unanimous = all(len(set(pattern)) == 1 for pattern in unique)
    common_sides = {pattern[0] for pattern in unique if len(set(pattern)) == 1}
    if unanimous and len(common_sides) == 1:
        side_zh = SIDE_ZH[next(iter(common_sides))]
        return STATUS_CONFIRMED, (
            f"全部 {len(unique)} 个合格源时刻模式都把组内所有采样置于{side_zh}一侧，"
            "可按同一班签收"
        )
    if unanimous:
        sides_zh = "、".join(SIDE_ZH[side] for side in sorted(common_sides))
        return STATUS_PENDING, (
            "每个合格赋值都让整组保持同班，但幸存模式使整组在 "
            f"{sides_zh} 之间移动；仅凭标签不能确定实际班次，需要完整原时刻证据"
        )
    return STATUS_PENDING, (
        "合格赋值中存在把整组拆到交班两侧的模式；冻结标签不足以把这些采样归同一班"
    )


def reconcile_case(case: dict[str, Any]) -> dict[str, Any]:
    """
    Reconcile one offline case document.

    The case is a plain JSON-compatible mapping with keys:
    ``case_id``, ``handover_utc_second``, ``rules``, ``samples``,
    ``receipts`` and ``groups``.  Returns a JSON-serializable verdict.
    """
    if not isinstance(case, dict):
        raise CaseFormatError("case must be a JSON object")

    case_id = str(case.get("case_id", "unnamed-case"))
    handover_second = float(case.get("handover_utc_second", 0))
    rules = _load_rules(case)
    samples = _load_samples(case)
    receipts = _load_receipts(case)

    anomalies: list[dict[str, Any]] = []
    resolved: dict[str, ResolvedSample] = {}
    sample_summaries: list[dict[str, Any]] = []

    for sample_id, sample in samples.items():
        readings = _parse_sample_labels(sample, anomalies, sample_id)
        resolved_sample = ResolvedSample(sample_id=sample_id, readings=readings)
        for rule_id, rule in rules.items():
            resolved_sample.domains_by_rule[rule_id] = _resolve_domain(
                sample, readings, rule, anomalies, sample_id
            )
        resolved[sample_id] = resolved_sample

        possible_sides: set[str] = set()
        for domain in resolved_sample.domains_by_rule.values():
            if domain["kind"] == "points":
                for candidate in domain["candidates"]:
                    possible_sides.add(handover_side(candidate["value"], handover_second))
            else:
                for lo, hi in domain["components"]:
                    possible_sides |= FloatInterval(lo, hi).sides(handover_second)
        sample_summaries.append({
            "sample_id": sample_id,
            "labels": {kind: reading.to_dict() for kind, reading in readings.items()},
            "pair_consistent": (
                "utc" not in readings or "local" not in readings
                or readings["utc"].bucket_index == readings["local"].bucket_index
            ),
            "possible_sides": sorted(possible_sides),
            "declared_candidates_seconds": sample.get("candidates_seconds"),
            "allowed_domain": sample.get("allowed_interval") or sample.get("allowed_formula"),
            "label_rejections_by_rule": {
                rule_id: domain.get("label_rejections", [])
                for rule_id, domain in resolved_sample.domains_by_rule.items()
                if domain.get("label_rejections")
            },
        })

    groups_raw = case.get("groups", [])
    if not groups_raw:
        groups_raw = [{"id": "default-group", "sample_ids": list(samples.keys())}]

    group_verdicts: list[dict[str, Any]] = []
    for group_raw in groups_raw:
        group_id = str(group_raw.get("id", "group"))
        sample_ids = [str(sid) for sid in group_raw["sample_ids"]]
        unknown = [sid for sid in sample_ids if sid not in samples]
        if unknown:
            raise CaseFormatError(f"group {group_id} references unknown samples {unknown}")

        active_receipts = _receipts_for_group(receipts, sample_ids)
        eligible_rules: list[str] = []
        ineligible_rules: list[dict[str, Any]] = []
        feasible_bundles: list[dict[str, Any]] = []
        rejected_bundles: list[dict[str, Any]] = []
        feasible_patterns: list[tuple[str, ...]] = []
        symbolic_summaries: list[dict[str, Any]] = []
        format_blocker = False

        for rule_id, rule in rules.items():
            domains = {
                sid: resolved[sid].domains_by_rule[rule_id]
                for sid in sample_ids
            }
            rule_anomalies_here = [
                item for item in anomalies
                if item.get("rule_id") == rule_id and item.get("sample_id") in sample_ids
                and item["code"] in (ANOMALY_NON_WHOLE_MINUTE, ANOMALY_NO_RULE_SEGMENT)
            ]
            has_format_anomaly = bool(rule_anomalies_here)

            if any(domain["kind"] == "intervals" for domain in domains.values()):
                interval_result = _solve_interval_domains(
                    rule, sample_ids, domains, active_receipts, handover_second
                )
                if has_format_anomaly:
                    format_blocker = True
                    ineligible_rules.append({
                        "rule_id": rule_id,
                        "reason": ANOMALY_NON_WHOLE_MINUTE,
                        "anomalies": rule_anomalies_here,
                    })
                    continue
                if not interval_result["feasible"]:
                    rejected_bundles.append({
                        "rule_id": rule_id,
                        "symbolic": True,
                        "satisfied": False,
                        "reason": interval_result["reason"],
                        "failed_receipts": [
                            receipt.receipt_id for receipt in active_receipts
                        ],
                    })
                    continue
                eligible_rules.append(rule_id)
                feasible_patterns.extend(tuple(pattern) for pattern in interval_result["patterns"])
                symbolic_summaries.append({"rule_id": rule_id, **interval_result})
                continue

            bundles = _enumerate_point_bundles(
                rule, sample_ids, domains, active_receipts, handover_second
            )

            if has_format_anomaly:
                format_blocker = True
                ineligible_rules.append({
                    "rule_id": rule_id,
                    "reason": ANOMALY_NON_WHOLE_MINUTE,
                    "anomalies": rule_anomalies_here,
                })
                continue

            satisfied = [bundle for bundle in bundles if bundle["satisfied"]]
            rejected = [bundle for bundle in bundles if not bundle["satisfied"]]
            feasible_bundles.extend(satisfied)
            rejected_bundles.extend(rejected)
            if satisfied:
                eligible_rules.append(rule_id)
                feasible_patterns.extend(tuple(bundle["side_pattern"]) for bundle in satisfied)
            else:
                ineligible_rules.append({
                    "rule_id": rule_id,
                    "reason": "no_satisfying_assignment",
                    "failed_receipts": sorted({
                        failed for bundle in rejected for failed in bundle["failed_receipts"]
                    }),
                })

        evidence_issue = any(
            item["code"] in (ANOMALY_LABEL_UNREADABLE, ANOMALY_LABEL_PAIR_MISMATCH)
            and item.get("sample_id") in sample_ids
            for item in anomalies
        )

        conflicting_receipts = sorted({
            failed
            for bundle in rejected_bundles
            for failed in bundle.get("failed_receipts", [])
            if failed in receipts
        })

        if feasible_patterns:
            status, rationale = _classify_patterns(feasible_patterns)
            if evidence_issue:
                status = STATUS_PENDING
                rationale += "；且存在冻结标签不可读/双标签桶不一致问题，降为待核"
        elif format_blocker or evidence_issue:
            status = STATUS_PENDING
            rationale = (
                "登记规则触发冻结格式异常（如偏移不是整分钟），无法产出完整双标签证据；"
                "样件仍在案、不得按无样件处理，需补充完整原时刻证据或换用可签的规则版本"
            )
        else:
            status = STATUS_CONFLICT
            rationale = (
                "不存在既能重现冻结标签、又同时满足全部有效回条的联合原时刻赋值，"
                "该组无法一起签收"
            )
            drivers = _conflict_drivers(
                samples, sample_ids, rules, active_receipts, handover_second
            )
            if drivers:
                conflicting_receipts = sorted(set(conflicting_receipts) | set(drivers))
            rationale += f"；造成冲突的回条: {', '.join(conflicting_receipts) or '无'}"

        sample_verdicts: list[dict[str, Any]] = []
        for sample_id in sample_ids:
            sides = sorted({
                bundle["assignments"][sample_id]["side"]
                for bundle in feasible_bundles
                if sample_id in bundle.get("assignments", {})
            })
            if status == STATUS_CONFLICT:
                item_status = STATUS_CONFLICT
            elif status == STATUS_PENDING and not feasible_patterns:
                item_status = STATUS_PENDING
            elif len(sides) == 1:
                item_status = STATUS_CONFIRMED
            else:
                item_status = STATUS_PENDING
            sample_verdicts.append({
                "sample_id": sample_id,
                "status": item_status,
                "status_zh": STATUS_ZH[item_status],
                "possible_sides": sides,
            })

        group_verdicts.append({
            "group_id": group_id,
            "sample_ids": sample_ids,
            "verdict": status,
            "verdict_zh": STATUS_ZH[status],
            "sample_verdicts": sample_verdicts,
            "handover_utc_second": handover_second,
            "eligible_rules": eligible_rules,
            "selected_rule": eligible_rules[0] if len(eligible_rules) == 1 else None,
            "ineligible_rules": ineligible_rules,
            "feasible_bundles": feasible_bundles,
            "rejected_bundles": rejected_bundles,
            "symbolic_domains": symbolic_summaries,
            "possible_side_patterns": sorted(set(tuple(p) for p in feasible_patterns)),
            "conflicting_receipts": conflicting_receipts,
            "active_receipt_ids": [receipt.receipt_id for receipt in active_receipts],
            "rationale": rationale,
        })

    counts = {status: 0 for status in STATUS_ZH}
    for verdict in group_verdicts:
        counts[verdict["verdict"]] += 1

    return {
        "case_id": case_id,
        "handover_utc_second": handover_second,
        "rules": [
            {
                "rule_id": rule.rule_id,
                "description": rule.description,
                "segments": [
                    {"start": segment.start, "end": segment.end,
                     "offset_seconds": segment.offset_seconds,
                     "whole_minute": abs(segment.offset_seconds) % 60 == 0}
                    for segment in rule.segments
                ],
            }
            for rule in rules.values()
        ],
        "samples": sample_summaries,
        "anomalies": anomalies,
        "groups": group_verdicts,
        "counts": counts,
    }


def _conflict_drivers(samples: dict[str, dict[str, Any]],
                      sample_ids: list[str], rules: dict[str, OffsetRule],
                      active_receipts: list[Receipt],
                      handover_second: float) -> list[str]:
    """
    Name receipts whose removal makes a feasible assignment appear.

    This is the offline conflict diagnosis: a receipt is a driver when the
    label/allowed evidence alone admits a bundle once that slip is set aside.
    """
    drivers: list[str] = []
    resolved_cache: dict[str, ResolvedSample] = {}
    anomalies: list[dict[str, Any]] = []
    for sample_id in sample_ids:
        sample = samples[sample_id]
        readings = _parse_sample_labels(sample, anomalies, sample_id)
        resolved = ResolvedSample(sample_id=sample_id, readings=readings)
        for rule_id, rule in rules.items():
            resolved.domains_by_rule[rule_id] = _resolve_domain(
                sample, readings, rule, anomalies, sample_id
            )
        resolved_cache[sample_id] = resolved

    for receipt in active_receipts:
        remaining = [item for item in active_receipts if item.receipt_id != receipt.receipt_id]
        for rule_id, rule in rules.items():
            domains = {sid: resolved_cache[sid].domains_by_rule[rule_id] for sid in sample_ids}
            if any(domain["kind"] == "intervals" for domain in domains.values()):
                result = _solve_interval_domains(
                    rule, sample_ids, domains, remaining, handover_second
                )
                if result["feasible"]:
                    drivers.append(receipt.receipt_id)
                    break
            else:
                bundles = _enumerate_point_bundles(
                    rule, sample_ids, domains, remaining, handover_second
                )
                if any(bundle["satisfied"] for bundle in bundles):
                    drivers.append(receipt.receipt_id)
                    break
    return sorted(set(drivers))


def reconcile_file(path: str | Path) -> dict[str, Any]:
    with Path(path).open("r", encoding="utf-8") as handle:
        case = json.load(handle)
    return reconcile_case(case)


def render_text(result: dict[str, Any], title: str | None = None,
                max_rejected_bundles: int = 6) -> str:
    lines: list[str] = []
    if title:
        lines.append(f"== {title} ==")
    lines.append(f"case {result['case_id']} | 交班 UTC 秒 {result['handover_utc_second']:g}")
    if result["anomalies"]:
        lines.append("格式异常/证据告警:")
        for anomaly in result["anomalies"]:
            lines.append(
                f"  - [{anomaly['code']}] rule={anomaly.get('rule_id')} "
                f"sample={anomaly.get('sample_id')} bucket={anomaly.get('bucket_second')} "
                f"offset={anomaly.get('offset_seconds')} :: {anomaly['message']}"
            )

    rejections_by_sample: dict[str, list[dict[str, Any]]] = {}
    for sample in result.get("samples", []):
        for rule_id, rejections in sample.get("label_rejections_by_rule", {}).items():
            for rejection in rejections:
                rejections_by_sample.setdefault(sample["sample_id"], []).append(
                    (rule_id, rejection)
                )

    for group in result["groups"]:
        lines.append(
            f"组 {group['group_id']} {group['sample_ids']} -> "
            f"{group['verdict_zh']} ({group['verdict']})"
        )
        lines.append(f"  选用规则: {group['eligible_rules'] or '无'}；"
                     f"可能侧模式: {group['possible_side_patterns']}")
        for item in group.get("sample_verdicts", []):
            sides = "、".join(SIDE_ZH[side] for side in item["possible_sides"]) or "无存活套"
            lines.append(f"  每条裁定 {item['sample_id']}: {item['status_zh']}"
                         f"（证据侧: {sides}）")
        for blocked in group["ineligible_rules"]:
            lines.append(f"  不可用规则: {blocked['rule_id']} :: {blocked['reason']} "
                         f"{blocked.get('failed_receipts', '')}")
        lines.append(f"  判定理由: {group['rationale']}")

        for sample_id in group["sample_ids"]:
            for rule_id, rejection in rejections_by_sample.get(sample_id, []):
                actual = rejection.get("actual_utc") or rejection.get("actual_local") or ""
                lines.append(
                    f"  标签读法排除 {sample_id} 候选 t={format_source_seconds(rejection['value'])} "
                    f"under {rule_id}: {rejection.get('reason')} {actual}"
                )

        for bundle in group["feasible_bundles"]:
            lines.append(f"  存活完整证据套 (rule={bundle['rule_id']}):")
            for sample_id, assignment in bundle["assignments"].items():
                lines.append(
                    f"    {sample_id}: t={format_source_seconds(assignment['value_seconds'])} "
                    f"-> {SIDE_ZH[assignment['side']]} | "
                    f"UTC签 {assignment.get('signed_utc')} | 本地签 {assignment.get('signed_local')}"
                )
            for check in bundle["receipt_checks"]:
                lines.append(f"    回单 {check['receipt_id']}: {'OK' if check['ok'] else 'FAIL'} "
                             f"({check['detail']})")

        rejected = group["rejected_bundles"]
        shown = rejected[:max_rejected_bundles]
        for bundle in shown:
            if bundle.get("symbolic"):
                lines.append(f"  区间无解 (rule={bundle['rule_id']}): {bundle.get('reason')} "
                             f"failed={bundle.get('failed_receipts')}")
                continue
            lines.append(f"  否决证据套 (rule={bundle['rule_id']}, failed={bundle['failed_receipts']}):")
            for sample_id, assignment in bundle["assignments"].items():
                lines.append(
                    f"    {sample_id}: t={format_source_seconds(assignment['value_seconds'])} "
                    f"-> {SIDE_ZH[assignment['side']]}"
                )
            for check in bundle["receipt_checks"]:
                lines.append(f"    回单 {check['receipt_id']}: {'OK' if check['ok'] else 'FAIL'} "
                             f"({check['detail']})")
        if len(rejected) > len(shown):
            lines.append(f"  …其余 {len(rejected) - len(shown)} 个否决证据套见 JSON 结果")
        if group["conflicting_receipts"]:
            lines.append(f"  点名冲突回条: {', '.join(group['conflicting_receipts'])}")
    counts = result["counts"]
    lines.append(
        f"汇总: 确认 {counts[STATUS_CONFIRMED]} / 待核 {counts[STATUS_PENDING]} "
        f"/ 无法一起签收 {counts[STATUS_CONFLICT]}"
    )
    return "\n".join(lines)


RULE_LEGAL = {
    "id": "R-LEGAL-01",
    "description": "合法替身：整秒桶 <0 offset 0；>=0 offset +00:30（半开整秒区间，整分钟）",
    "segments": [
        {"start": None, "end": 0, "offset_seconds": 0},
        {"start": 0, "end": None, "offset_seconds": 1800},
    ],
}

RULE_WACKY_MINUTE = {
    "id": "R-WACKY-02",
    "description": "登记的另一版规则：桶秒 >=0 偏差 +00:29:30，不是整分钟，冻结本地格式会抛异常",
    "segments": [
        {"start": None, "end": 0, "offset_seconds": 0},
        {"start": 0, "end": None, "offset_seconds": 1770},
    ],
}

COLLISION_UTC = "1970-01-01T00:00:00Z"
COLLISION_LOCAL = "1970-01-01T00:30:00+00:30"


def demo_scenario_label_only() -> dict[str, Any]:
    return {
        "case_id": "GSB1109-PERSONAL-60146-A-label-collision",
        "handover_utc_second": 0,
        "rules": [RULE_LEGAL],
        "samples": [
            {
                "id": "S-COLLIDE",
                "utc_label": COLLISION_UTC,
                "local_label": COLLISION_LOCAL,
                "candidates_seconds": [-0.4e-6, 0.4e-6],
                "allowed_interval": {"lo": -1.0e-5, "hi": 1.0e-5},
            }
        ],
        "receipts": [],
        "groups": [{"id": "G-LABEL-ONLY", "sample_ids": ["S-COLLIDE"]}],
    }


def demo_scenario_full_evidence() -> dict[str, Any]:
    return {
        "case_id": "GSB1109-PERSONAL-60146-B-full-receipts",
        "handover_utc_second": 0,
        "rules": [RULE_LEGAL, RULE_WACKY_MINUTE],
        "samples": [
            {
                "id": "S-COLLIDE",
                "utc_label": COLLISION_UTC,
                "local_label": COLLISION_LOCAL,
                "candidates_seconds": [-0.4e-6, 0.4e-6],
                "allowed_interval": {"lo": -1.0e-5, "hi": 1.0e-5},
            },
            {
                "id": "S-CHECK",
                "utc_label": COLLISION_UTC,
                "local_label": COLLISION_LOCAL,
                "candidates_seconds": [0.2e-6],
                "allowed_interval": {"lo": -1.0e-5, "hi": 1.0e-5},
            },
        ],
        "receipts": [
            {
                "id": "R-VERIFY-02",
                "kind": "verified_value",
                "sample_id": "S-CHECK",
                "value_seconds": 0.2e-6,
                "note": "同批另一条回单：原值已核为 +0.2 微秒",
            },
            {
                "id": "R-GAP-01",
                "kind": "separation_window",
                "sample_id": "S-COLLIDE",
                "other_sample_id": "S-CHECK",
                "min_separation_seconds": 0.1e-6,
                "max_separation_seconds": 0.3e-6,
                "note": "两条真采样相隔只许 0.1 至 0.3 微秒",
            },
        ],
        "groups": [{"id": "G-BATCH", "sample_ids": ["S-COLLIDE", "S-CHECK"]}],
    }


def demo_scenario_negative_06() -> dict[str, Any]:
    return {
        "case_id": "GSB1109-PERSONAL-60146-C-negative-0p6us",
        "handover_utc_second": 0,
        "rules": [RULE_LEGAL],
        "samples": [
            {
                "id": "S-COLLIDE-06",
                "utc_label": COLLISION_UTC,
                "local_label": COLLISION_LOCAL,
                "candidates_seconds": [-0.6e-6, 0.4e-6],
                "allowed_interval": {"lo": -1.0e-5, "hi": 1.0e-5},
            },
            {
                "id": "S-CHECK",
                "utc_label": COLLISION_UTC,
                "local_label": COLLISION_LOCAL,
                "candidates_seconds": [0.2e-6],
                "allowed_interval": {"lo": -1.0e-5, "hi": 1.0e-5},
            },
        ],
        "receipts": [
            {"id": "R-VERIFY-02", "kind": "verified_value", "sample_id": "S-CHECK",
             "value_seconds": 0.2e-6},
            {"id": "R-GAP-01", "kind": "separation_window", "sample_id": "S-COLLIDE-06",
             "other_sample_id": "S-CHECK",
             "min_separation_seconds": 0.1e-6, "max_separation_seconds": 0.3e-6},
        ],
        "groups": [{"id": "G-VARIANT-06", "sample_ids": ["S-COLLIDE-06", "S-CHECK"]}],
    }


def demo_scenario_rule_anomaly() -> dict[str, Any]:
    return {
        "case_id": "GSB1109-PERSONAL-60146-D-rule-non-whole-minute",
        "handover_utc_second": 0,
        "rules": [RULE_WACKY_MINUTE],
        "samples": [
            {
                "id": "S-WACKY-REC",
                "utc_label": COLLISION_UTC,
                "candidates_seconds": [0.4e-6],
                "allowed_interval": {"lo": -1.0e-5, "hi": 1.0e-5},
            }
        ],
        "receipts": [],
        "groups": [{"id": "G-ANOMALY", "sample_ids": ["S-WACKY-REC"]}],
    }


def demo_scenario_big_roll() -> dict[str, Any]:
    formula = {"base": -0.4e-6, "step": 0.2e-6, "count": 100000}
    verified_tier = EquidistantFormula.from_dict(formula).tier_value(3)
    return {
        "case_id": "GSB1109-PERSONAL-60146-E-big-roll-formula",
        "handover_utc_second": 0,
        "rules": [RULE_LEGAL],
        "samples": [
            {
                "id": "S-ROLL-A",
                "utc_label": COLLISION_UTC,
                "local_label": COLLISION_LOCAL,
                "allowed_formula": formula,
            },
            {
                "id": "S-ROLL-B",
                "utc_label": COLLISION_UTC,
                "local_label": COLLISION_LOCAL,
                "allowed_formula": formula,
            },
        ],
        "receipts": [
            {"id": "R-VERIFY-BIG", "kind": "verified_value", "sample_id": "S-ROLL-B",
             "value_seconds": verified_tier,
             "note": "回单核到公式 k=3 的实际二进制档位 +0.2us"},
            {"id": "R-GAP-BIG", "kind": "separation_window", "sample_id": "S-ROLL-A",
             "other_sample_id": "S-ROLL-B",
             "min_separation_seconds": 0.1e-6, "max_separation_seconds": 0.3e-6},
        ],
        "groups": [{"id": "G-BIG-ROLL", "sample_ids": ["S-ROLL-A", "S-ROLL-B"]}],
    }


def demo_scenario_conflict() -> dict[str, Any]:
    return {
        "case_id": "GSB1109-PERSONAL-60146-F-receipt-conflict",
        "handover_utc_second": 0,
        "rules": [RULE_LEGAL],
        "samples": [
            {
                "id": "S-COLLIDE",
                "utc_label": COLLISION_UTC,
                "local_label": COLLISION_LOCAL,
                "candidates_seconds": [-0.4e-6, 0.4e-6],
            },
            {
                "id": "S-CHECK-PIN",
                "utc_label": COLLISION_UTC,
                "local_label": COLLISION_LOCAL,
                "candidates_seconds": [0.4e-6],
            },
        ],
        "receipts": [
            {"id": "R-VERIFY-04", "kind": "verified_value", "sample_id": "S-CHECK-PIN",
             "value_seconds": 0.4e-6,
             "note": "回单核到另一条原值为 +0.4 微秒"},
            {"id": "R-GAP-IMPOSSIBLE", "kind": "separation_window",
             "sample_id": "S-COLLIDE", "other_sample_id": "S-CHECK-PIN",
             "min_separation_seconds": 0.1e-6, "max_separation_seconds": 0.3e-6,
             "note": "间隔窗口与两个标签候选都不相容：0.8us 超上限，0us 低于下限"},
        ],
        "groups": [{"id": "G-CONFLICT", "sample_ids": ["S-COLLIDE", "S-CHECK-PIN"]}],
    }


def demo_scenarios() -> list[tuple[str, dict[str, Any]]]:
    return [
        ("场景 A：只剩两种冻结标签，-0.4/+0.4 两小样同签（无回单）", demo_scenario_label_only()),
        ("场景 B：同批回单 R-VERIFY-02(+0.2us) + R-GAP-01(0.1~0.3us) 全部约束",
         demo_scenario_full_evidence()),
        ("场景 C：负候选换成 -0.6us，冻结记入前一整秒 .999999 并读回原偏移",
         demo_scenario_negative_06()),
        ("场景 D：登记规则在某整秒偏差非整分钟，格式异常不得当成没有样件",
         demo_scenario_rule_anomaly()),
        ("场景 E：大卷短公式等步长区间（100000 档）解析同一标签单元",
         demo_scenario_big_roll()),
        ("场景 F：回单间隔窗口与全部标签候选冲突，点名驱动回条", demo_scenario_conflict()),
    ]


def build_demo_report() -> str:
    header = [
        "旧值班台双标签离线归班核验 — GSB1109-PERSONAL-60146",
        "交班 UTC 秒 H=0（1970-01-01T00:00:00Z）；合法替身 R-LEGAL-01：桶秒<0 offset +00:00，"
        "桶秒>=0 offset +00:30（半开整秒区间）",
        "",
        "冻结格式实测（严格按 strict_rfc3339 的微秒四舍五入与去零打印）：",
    ]
    for label_name, value, rule in (
        ("-0.4 us", -0.4e-6, RULE_LEGAL),
        ("+0.4 us", 0.4e-6, RULE_LEGAL),
        ("+0.2 us", 0.2e-6, RULE_LEGAL),
        ("-0.6 us", -0.6e-6, RULE_LEGAL),
    ):
        rule_obj = OffsetRule.from_dict(rule)
        header.append(
            f"  t={label_name:>8}: UTC={sign_utc(value)}  "
            f"本地(替身)={sign_local_with_rule(value, rule_obj)}"
        )
    reading = parse_label("1969-12-31T23:59:59.999999+00:00")
    header.append(
        f"  读回 1969-12-31T23:59:59.999999+00:00 -> 桶秒={reading.bucket_second}, "
        f"微秒余数={reading.microsecond}, offset={reading.offset_seconds}s "
        f"(即前一整秒 -1 + 999999 us 与原偏移一起读回)"
    )
    header.append("")
    sections = ["\n".join(header)]
    for title, case in demo_scenarios():
        result = reconcile_case(case)
        sections.append(render_text(result, title=title))
    return "\n\n".join(sections)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="duty_reconcile",
        description="Offline reconciliation of legacy duty-desk strict_rfc3339 dual labels.",
    )
    parser.add_argument("case_file", nargs="?", help="JSON case document; omitted with --demo")
    parser.add_argument("--demo", action="store_true", help="run the embedded GSB1109 narrative scenarios")
    parser.add_argument("--text", action="store_true", help="render a Chinese text report for a case file")
    args = parser.parse_args(argv)

    if args.demo or args.case_file is None:
        print(build_demo_report())
        return 0

    result = reconcile_file(args.case_file)
    if args.text:
        print(render_text(result))
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
