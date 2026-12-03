"""Core domain model and per-row sign-off audit for Nullable(Time64(9)).

The source of truth for every row is the native Int64 tick array together with
the Nullable null bitmap.  The driver's own ``Time64(9)`` conversion code is
used to produce the actual ``datetime.time`` (clock machine) and
``datetime.timedelta`` (duration machine) objects and the canonical nine-digit
database string.  Every object is written back through the same converter at
scale 9 and compared with the original tick, so a microsecond-truncated object
can never be certified as lossless.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import time as clock_time
from datetime import timedelta
from typing import Any

SCALE = 9
TICKS_PER_SECOND = 10**SCALE
MICROS_PER_SECOND = 1_000_000
TICKS_PER_MICROSECOND = TICKS_PER_SECOND // MICROS_PER_SECOND
SECONDS_PER_DAY = 86_400
DAY_TICKS = SECONDS_PER_DAY * TICKS_PER_SECOND

MACHINE_CLOCK = "clock"
MACHINE_DURATION = "duration"
MACHINES = (MACHINE_CLOCK, MACHINE_DURATION)
MACHINE_LABELS_ZH = {
    MACHINE_CLOCK: "钟点机",
    MACHINE_DURATION: "时长机",
}

FORMAT_PY_TIME = "py_time"
FORMAT_PY_TIMEDELTA = "py_timedelta"
FORMAT_DB_STRING = "db_string"
FORMAT_NULL = "null"

CATEGORY_TRUE_NULL = "true_null"
CATEGORY_CLOCK_EXACT = "clock_exact_within_day"
CATEGORY_CLOCK_TICK_LOSS = "clock_time_read_but_ticks_lost"
CATEGORY_CLOCK_OUT_OF_DAY_NEGATIVE = "clock_cannot_fit_negative"
CATEGORY_CLOCK_OUT_OF_DAY_OVER_DAY = "clock_cannot_fit_over_one_day"

CATEGORY_LABELS_ZH = {
    CATEGORY_TRUE_NULL: "真空值",
    CATEGORY_CLOCK_EXACT: "日内钟点且 tick 无损",
    CATEGORY_CLOCK_TICK_LOSS: "能取钟点对象但损失亚微秒 tick",
    CATEGORY_CLOCK_OUT_OF_DAY_NEGATIVE: "负 tick，放不进日内钟点",
    CATEGORY_CLOCK_OUT_OF_DAY_OVER_DAY: "超过一日，放不进日内钟点",
}

DECISION_RELEASED_OBJECT = "released_object"
DECISION_RELEASED_STRING = "released_string"
DECISION_NULL_PASSTHROUGH = "null_passthrough"
DECISION_PENDING = "pending_verification"
DECISION_UNUSABLE = "unusable"

DECISION_LABELS_ZH = {
    DECISION_RELEASED_OBJECT: "直接准出 Python 对象（无损）",
    DECISION_RELEASED_STRING: "凭原行字符串许可准出九位小数字符串",
    DECISION_NULL_PASSTHROUGH: "真实空值并列放行",
    DECISION_PENDING: "待核：无已批准的无损签发格式",
    DECISION_UNUSABLE: "不可用：字符串也无法写回同一 ticks",
}

RULE_NATIVE_EXACT = "RULE-NATIVE-OBJECT-EXACT-SCALE9"
RULE_TRUE_NULL = "RULE-TRUE-NULL-BITMAP"


def canonical_jsonable(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


class Time64Codec:
    """Thin adapter over the repository driver's real ``Time64(9)`` type.

    A pure-Python implementation with identical integer arithmetic is kept as a
    fallback so the audit engine stays importable outside the driver checkout.
    """

    def __init__(self) -> None:
        self.driver_type: Any = None
        self.driver_version: str | None = None
        self.driver_backed = False
        try:
            import clickhouse_connect  # noqa: F401
            from clickhouse_connect.datatypes.registry import get_from_name

            self.driver_type = get_from_name("Time64(9)")
            self.driver_version = getattr(clickhouse_connect, "__version__", "unknown")
            self.driver_backed = True
        except Exception:  # pragma: no cover - environment without the driver
            self.driver_type = None

    def ticks_to_string(self, tick: int) -> str:
        if self.driver_type is not None:
            return str(self.driver_type._ticks_to_string(tick))
        return _pure_ticks_to_string(tick)

    def string_to_ticks(self, text: str) -> int:
        if self.driver_type is not None:
            return int(self.driver_type._string_to_ticks(text))
        return _pure_string_to_ticks(text)

    def ticks_to_clock_time(self, tick: int) -> clock_time:
        if self.driver_type is not None:
            return self.driver_type._ticks_to_time(tick)
        return _pure_ticks_to_time(tick)

    def clock_time_to_ticks(self, value: clock_time) -> int:
        if self.driver_type is not None:
            return int(self.driver_type._time_to_ticks(value))
        return _pure_time_to_ticks(value)

    def ticks_to_timedelta(self, tick: int) -> timedelta:
        if self.driver_type is not None:
            return self.driver_type._ticks_to_timedelta(tick)
        return _pure_ticks_to_timedelta(tick)

    def timedelta_to_ticks(self, value: timedelta) -> int:
        if self.driver_type is not None:
            return int(self.driver_type._timedelta_to_ticks(value))
        return _pure_timedelta_to_ticks(value)


def _pure_ticks_to_string(tick: int) -> str:
    sign = "-" if tick < 0 else ""
    absolute = abs(tick)
    second_part, frac_part = divmod(absolute, TICKS_PER_SECOND)
    hours, remainder = divmod(second_part, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{sign}{hours:03d}:{minutes:02d}:{seconds:02d}.{frac_part:0{SCALE}d}"


def _pure_string_to_ticks(text: str) -> int:
    sign = -1 if text.startswith("-") else 1
    body = text[1:] if text[:1] == "-" else text
    hour_text, minute_text, rest = body.split(":")
    second_text, _, frac_text = rest.partition(".")
    frac_text = (frac_text or "").ljust(SCALE, "0")[:SCALE]
    ticks = (int(hour_text) * 3600 + int(minute_text) * 60 + int(second_text)) * TICKS_PER_SECOND
    ticks += int(frac_text or "0")
    return sign * ticks


def _pure_ticks_to_time(tick: int) -> clock_time:
    if tick < 0 or tick >= DAY_TICKS:
        raise ValueError(f"Ticks value {tick} is outside valid range for datetime.time object.")
    second_part, frac_part = divmod(tick, TICKS_PER_SECOND)
    hours, remainder = divmod(second_part, 3600)
    minutes, seconds = divmod(remainder, 60)
    micros = (frac_part * MICROS_PER_SECOND) // TICKS_PER_SECOND
    return clock_time(hour=hours, minute=minutes, second=seconds, microsecond=micros)


def _pure_time_to_ticks(value: clock_time) -> int:
    total_micros = (value.hour * 3600 + value.minute * 60 + value.second) * MICROS_PER_SECOND
    total_micros += value.microsecond
    return (total_micros * TICKS_PER_SECOND) // MICROS_PER_SECOND


def _pure_ticks_to_timedelta(tick: int) -> timedelta:
    negative = tick < 0
    absolute = abs(tick)
    second_part = absolute // TICKS_PER_SECOND
    frac_part = absolute - second_part * TICKS_PER_SECOND
    micros = (frac_part * MICROS_PER_SECOND) // TICKS_PER_SECOND
    result = timedelta(seconds=second_part, microseconds=micros)
    return -result if negative else result


def _pure_timedelta_to_ticks(value: timedelta) -> int:
    total_micros = (value.days * SECONDS_PER_DAY + value.seconds) * MICROS_PER_SECOND
    total_micros += value.microseconds
    scaled = total_micros * (TICKS_PER_SECOND // MICROS_PER_SECOND)
    return scaled // MICROS_PER_SECOND


@dataclass(frozen=True)
class RowCoord:
    """Exact source coordinate: original version, original block, physical row."""

    version: str
    block_id: str
    phys_row: int

    def scope_tuple(self) -> tuple[str, str, int]:
        return (self.version, self.block_id, self.phys_row)

    def display(self) -> str:
        return f"{self.version} | {self.block_id} | physical_row={self.phys_row}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_version": self.version,
            "block_id": self.block_id,
            "physical_row": self.phys_row,
        }


@dataclass(frozen=True)
class LedgerRow:
    """One committed original row.  ``tick is None`` means the Nullable bitmap is set."""

    version: str
    block_id: str
    phys_row: int
    case_id: str | None
    tick: int | None

    @property
    def coord(self) -> RowCoord:
        return RowCoord(self.version, self.block_id, self.phys_row)

    @property
    def is_null(self) -> bool:
        return self.tick is None

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_version": self.version,
            "block_id": self.block_id,
            "physical_row": self.phys_row,
            "case_id": self.case_id,
            "tick": self.tick,
            "null_bitmap": 1 if self.tick is None else 0,
        }


@dataclass
class License:
    """A single signing permission scoped to one version, block, row, machine, format."""

    license_id: str
    version: str
    block_id: str
    phys_row: int
    machine: str
    signing_format: str = FORMAT_DB_STRING
    batch_id: str | None = None
    grant_kind: str = "cell"
    note: str = ""

    def key(self) -> tuple[str, str, int, str, str]:
        return (self.version, self.block_id, self.phys_row, self.machine, self.signing_format)

    def applies_to(self, coord: RowCoord, machine: str, signing_format: str) -> bool:
        return (
            self.version == coord.version
            and self.block_id == coord.block_id
            and self.phys_row == coord.phys_row
            and self.machine == machine
            and self.signing_format == signing_format
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "license_id": self.license_id,
            "source_version": self.version,
            "block_id": self.block_id,
            "physical_row": self.phys_row,
            "machine": self.machine,
            "machine_label_zh": MACHINE_LABELS_ZH.get(self.machine, self.machine),
            "signing_format": self.signing_format,
            "batch_id": self.batch_id,
            "grant_kind": self.grant_kind,
            "note": self.note,
        }


class LicenseLedger:
    """Exact-key license registry.  There are no wildcards and no cross-block reuse."""

    def __init__(self, licenses: Iterable[License] | None = None) -> None:
        self._by_key: dict[tuple[str, str, int, str, str], License] = {}
        for license_item in licenses or ():
            self.add(license_item)

    def add(self, license_item: License) -> License:
        self._by_key[license_item.key()] = license_item
        return license_item

    def grant(
        self,
        *,
        license_id: str,
        version: str,
        block_id: str,
        phys_row: int,
        machine: str,
        signing_format: str = FORMAT_DB_STRING,
        batch_id: str | None = None,
        grant_kind: str = "cell",
        note: str = "",
    ) -> License:
        key = (version, block_id, phys_row, machine, signing_format)
        existing = self._by_key.get(key)
        if existing is not None:
            return existing
        license_item = License(
            license_id=license_id,
            version=version,
            block_id=block_id,
            phys_row=phys_row,
            machine=machine,
            signing_format=signing_format,
            batch_id=batch_id,
            grant_kind=grant_kind,
            note=note,
        )
        self._by_key[key] = license_item
        return license_item

    def allows(self, coord: RowCoord, machine: str, signing_format: str = FORMAT_DB_STRING) -> License | None:
        return self._by_key.get((coord.version, coord.block_id, coord.phys_row, machine, signing_format))

    def all(self) -> list[License]:
        return list(self._by_key.values())

    def __len__(self) -> int:
        return len(self._by_key)

    def to_dict(self) -> dict[str, Any]:
        return {"license_count": len(self._by_key), "licenses": [item.to_dict() for item in self.all()]}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LicenseLedger:
        return cls(License(**item) for item in data.get("licenses", []))


@dataclass
class ObjectReading:
    """What one grading machine actually receives as a Python object."""

    machine: str
    format_id: str
    available: bool
    value_repr: str | None = None
    type_name: str | None = None
    writeback_ticks: int | None = None
    exact: bool = False
    dropped_ticks: int | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "machine": self.machine,
            "machine_label_zh": MACHINE_LABELS_ZH.get(self.machine, self.machine),
            "format": self.format_id,
            "object_available": self.available,
            "actual_value": self.value_repr,
            "python_type": self.type_name,
            "writeback_ticks_at_scale_9": self.writeback_ticks,
            "lossless_at_original_scale": self.exact,
            "dropped_ticks_original_minus_writeback": self.dropped_ticks,
            "conversion_error": self.error,
        }


@dataclass
class StringReading:
    """Canonical database string and its exact re-parse."""

    text: str
    roundtrip_ticks: int
    exact: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "format": FORMAT_DB_STRING,
            "canonical_text_9_decimals": self.text,
            "reparsed_ticks": self.roundtrip_ticks,
            "exact_roundtrip": self.exact,
        }


@dataclass
class MachineVerdict:
    machine: str
    object_reading: ObjectReading
    decision: str
    issued_format: str | None
    rule_id: str | None
    rule_kind: str | None
    license_id: str | None
    reason_code: str
    reason_zh: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "machine": self.machine,
            "machine_label_zh": MACHINE_LABELS_ZH.get(self.machine, self.machine),
            "object_reading": self.object_reading.to_dict(),
            "decision": self.decision,
            "decision_label_zh": DECISION_LABELS_ZH.get(self.decision, self.decision),
            "issued_format": self.issued_format,
            "rule_id": self.rule_id,
            "rule_kind": self.rule_kind,
            "license_id": self.license_id,
            "reason_code": self.reason_code,
            "reason_zh": self.reason_zh,
        }


@dataclass
class RowRecord:
    row: LedgerRow
    category: str
    category_zh: str
    string_reading: StringReading | None
    clock: MachineVerdict
    duration: MachineVerdict

    @property
    def coord(self) -> RowCoord:
        return self.row.coord

    def verdict_for(self, machine: str) -> MachineVerdict:
        return self.clock if machine == MACHINE_CLOCK else self.duration

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_row": self.row.to_dict(),
            "true_tick_or_null": None if self.row.is_null else self.row.tick,
            "category": self.category,
            "category_zh": self.category_zh,
            "classification_bucket": _bucket_for_category(self.category),
            "string_reading": None if self.string_reading is None else self.string_reading.to_dict(),
            "clock_machine": self.clock.to_dict(),
            "duration_machine": self.duration.to_dict(),
        }


def _bucket_for_category(category: str) -> str:
    if category == CATEGORY_TRUE_NULL:
        return "true_null"
    if category in (CATEGORY_CLOCK_OUT_OF_DAY_NEGATIVE, CATEGORY_CLOCK_OUT_OF_DAY_OVER_DAY):
        return "cannot_fit_within_day_time"
    if category == CATEGORY_CLOCK_TICK_LOSS:
        return "time_object_but_ticks_lost"
    return "exact"


@dataclass
class CertView:
    source_version: str
    scale: int
    codec_driver_backed: bool
    codec_driver_version: str | None
    rows: list[RowRecord] = field(default_factory=list)
    licenses_snapshot: list[License] = field(default_factory=list)

    def confirmed_keys(self, machine: str) -> list[dict[str, Any]]:
        result = []
        for record in self.rows:
            verdict = record.verdict_for(machine)
            if verdict.decision in (DECISION_RELEASED_OBJECT, DECISION_RELEASED_STRING, DECISION_NULL_PASSTHROUGH):
                result.append(
                    {
                        "source_version": record.coord.version,
                        "block_id": record.coord.block_id,
                        "physical_row": record.coord.phys_row,
                        "case_id": record.row.case_id,
                        "tick": record.row.tick,
                        "decision": verdict.decision,
                        "issued_format": verdict.issued_format,
                        "rule_id": verdict.rule_id,
                        "license_id": verdict.license_id,
                    }
                )
        return result

    def pending_keys(self, machine: str) -> list[dict[str, Any]]:
        result = []
        for record in self.rows:
            verdict = record.verdict_for(machine)
            if verdict.decision == DECISION_PENDING:
                result.append(
                    {
                        "source_version": record.coord.version,
                        "block_id": record.coord.block_id,
                        "physical_row": record.coord.phys_row,
                        "case_id": record.row.case_id,
                        "tick": record.row.tick,
                        "reason_code": verdict.reason_code,
                        "reason_zh": verdict.reason_zh,
                    }
                )
        return result

    def summary(self) -> dict[str, Any]:
        category_counts: dict[str, int] = {}
        decision_counts: dict[str, dict[str, int]] = {machine: {} for machine in MACHINES}
        for record in self.rows:
            category_counts[record.category] = category_counts.get(record.category, 0) + 1
            for machine in MACHINES:
                decision = record.verdict_for(machine).decision
                bucket = decision_counts[machine]
                bucket[decision] = bucket.get(decision, 0) + 1
        return {
            "row_count": len(self.rows),
            "null_count": sum(1 for record in self.rows if record.row.is_null),
            "category_counts": category_counts,
            "category_counts_zh": {category: CATEGORY_LABELS_ZH.get(category, category) for category in category_counts},
            "decision_counts_by_machine": decision_counts,
            "confirmed_count_by_machine": {machine: len(self.confirmed_keys(machine)) for machine in MACHINES},
            "pending_count_by_machine": {machine: len(self.pending_keys(machine)) for machine in MACHINES},
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "view": "time64_nullable_offline_signoff",
            "source_version": self.source_version,
            "type": "Nullable(Time64(9))",
            "scale": self.scale,
            "ticks_per_second": TICKS_PER_SECOND,
            "day_ticks": DAY_TICKS,
            "codec": {
                "driver_backed": self.codec_driver_backed,
                "clickhouse_connect_version": self.codec_driver_version,
            },
            "license_scope_rule": "each license applies only to its exact source_version, block_id and physical_row "
            "for one machine and the db_string format; same local row number in another block never matches",
            "summary": self.summary(),
            "licenses": [item.to_dict() for item in self.licenses_snapshot],
            "rows": [record.to_dict() for record in self.rows],
        }


def _read_object(machine: str, tick: int, codec: Time64Codec) -> ObjectReading:
    if machine == MACHINE_CLOCK:
        try:
            value = codec.ticks_to_clock_time(tick)
            writeback = codec.clock_time_to_ticks(value)
            exact = writeback == tick
            return ObjectReading(
                machine=machine,
                format_id=FORMAT_PY_TIME,
                available=True,
                value_repr=repr(value),
                type_name=type(value).__name__,
                writeback_ticks=writeback,
                exact=exact,
                dropped_ticks=tick - writeback,
            )
        except Exception as exc:  # noqa: BLE001 - per-row isolation is the requirement
            return ObjectReading(
                machine=machine,
                format_id=FORMAT_PY_TIME,
                available=False,
                error=f"{type(exc).__name__}: {exc}",
            )
    try:
        value = codec.ticks_to_timedelta(tick)
        writeback = codec.timedelta_to_ticks(value)
        exact = writeback == tick
        return ObjectReading(
            machine=machine,
            format_id=FORMAT_PY_TIMEDELTA,
            available=True,
            value_repr=repr(value),
            type_name=type(value).__name__,
            writeback_ticks=writeback,
            exact=exact,
            dropped_ticks=tick - writeback,
        )
    except Exception as exc:  # noqa: BLE001
        return ObjectReading(
            machine=machine,
            format_id=FORMAT_PY_TIMEDELTA,
            available=False,
            error=f"{type(exc).__name__}: {exc}",
        )


def _classify_category(row: LedgerRow, clock_reading: ObjectReading) -> str:
    if row.is_null:
        return CATEGORY_TRUE_NULL
    tick = row.tick or 0
    if tick < 0:
        return CATEGORY_CLOCK_OUT_OF_DAY_NEGATIVE
    if tick >= DAY_TICKS:
        return CATEGORY_CLOCK_OUT_OF_DAY_OVER_DAY
    if clock_reading.available and clock_reading.exact:
        return CATEGORY_CLOCK_EXACT
    return CATEGORY_CLOCK_TICK_LOSS


def _decide_machine(
    row: LedgerRow,
    machine: str,
    object_reading: ObjectReading,
    string_reading: StringReading | None,
    licenses: LicenseLedger,
) -> MachineVerdict:
    coord = row.coord
    if row.is_null:
        return MachineVerdict(
            machine=machine,
            object_reading=object_reading,
            decision=DECISION_NULL_PASSTHROUGH,
            issued_format=FORMAT_NULL,
            rule_id=RULE_TRUE_NULL,
            rule_kind="true_null_bitmap",
            license_id=None,
            reason_code="TRUE_NULL_PARALLEL",
            reason_zh="空值位图独立标记为真空，按 null 并列交付，不需要字符串许可。",
        )

    if object_reading.available and object_reading.exact:
        native_format = FORMAT_PY_TIME if machine == MACHINE_CLOCK else FORMAT_PY_TIMEDELTA
        return MachineVerdict(
            machine=machine,
            object_reading=object_reading,
            decision=DECISION_RELEASED_OBJECT,
            issued_format=native_format,
            rule_id=RULE_NATIVE_EXACT,
            rule_kind="native_object_scale9_exact",
            license_id=None,
            reason_code="NATIVE_OBJECT_LOSSLESS",
            reason_zh=(
                f"该 {object_reading.format_id} 对象按 Time64(9) 原 scale 写回为 "
                f"{object_reading.writeback_ticks}，与原 tick {row.tick} 完全一致，可直接准出，不借用任何字符串许可。"
            ),
        )

    if string_reading is not None and string_reading.exact:
        license_item = licenses.allows(coord, machine, FORMAT_DB_STRING)
        if license_item is not None:
            if not object_reading.available:
                reason_zh = (
                    f"{MACHINE_LABELS_ZH[machine]}无法构造无损 {object_reading.format_id} 对象"
                    f"（{object_reading.error}）；原行已获 {license_item.license_id} 的 db_string 许可，"
                    f"字符串 {string_reading.text} 按九位小数解析回 {string_reading.roundtrip_ticks}，与原 tick 一致。"
                )
                reason_code = "STRING_FALLBACK_LICENSED_OBJECT_UNAVAILABLE"
            else:
                reason_zh = (
                    f"{MACHINE_LABELS_ZH[machine]}的 {object_reading.format_id} 对象只到微秒，"
                    f"写回 {object_reading.writeback_ticks}，丢失 {object_reading.dropped_ticks} 个原 tick；"
                    f"原行已获 {license_item.license_id} 的 db_string 许可，字符串 {string_reading.text} "
                    f"可无损写回 {string_reading.roundtrip_ticks}。"
                )
                reason_code = "STRING_FALLBACK_LICENSED_TICK_LOSS"
            return MachineVerdict(
                machine=machine,
                object_reading=object_reading,
                decision=DECISION_RELEASED_STRING,
                issued_format=FORMAT_DB_STRING,
                rule_id=license_item.license_id,
                rule_kind="cell_license_db_string",
                license_id=license_item.license_id,
                reason_code=reason_code,
                reason_zh=reason_zh,
            )

    if string_reading is not None and not string_reading.exact:
        return MachineVerdict(
            machine=machine,
            object_reading=object_reading,
            decision=DECISION_UNUSABLE,
            issued_format=None,
            rule_id=None,
            rule_kind=None,
            license_id=None,
            reason_code="STRING_ROUNDTRIP_FAILED",
            reason_zh="连数据库字符串都不能按原 scale 写回同一 ticks，该行只能报不可用。",
        )

    if not object_reading.available:
        reason_code = "PENDING_OBJECT_UNAVAILABLE_NO_STRING_LICENSE"
        reason_zh = (
            f"{MACHINE_LABELS_ZH[machine]}无法给出 {object_reading.format_id} 对象（{object_reading.error}），"
            "且该原版/原块/原行没有发给本机的 db_string 回退许可，列入待核，不得用截断对象顶替。"
        )
    else:
        reason_code = "PENDING_OBJECT_LOSSY_NO_STRING_LICENSE"
        reason_zh = (
            f"{MACHINE_LABELS_ZH[machine]}的 {object_reading.format_id} 对象写回 "
            f"{object_reading.writeback_ticks}，与原 tick {row.tick} 相差 "
            f"{object_reading.dropped_ticks}；该行没有发给本机的 db_string 许可，列入待核。"
        )
    return MachineVerdict(
        machine=machine,
        object_reading=object_reading,
        decision=DECISION_PENDING,
        issued_format=None,
        rule_id=None,
        rule_kind=None,
        license_id=None,
        reason_code=reason_code,
        reason_zh=reason_zh,
    )


def audit_rows(
    rows: Iterable[LedgerRow],
    licenses: LicenseLedger | None = None,
    codec: Time64Codec | None = None,
) -> CertView:
    """Audit one ordered set of original rows against the exact-key license ledger."""
    codec = codec or Time64Codec()
    licenses = licenses or LicenseLedger()
    row_list = list(rows)
    source_version = row_list[0].version if row_list else ""
    view = CertView(
        source_version=source_version,
        scale=SCALE,
        codec_driver_backed=codec.driver_backed,
        codec_driver_version=codec.driver_version,
        licenses_snapshot=licenses.all(),
    )
    for row in row_list:
        if row.is_null:
            clock_reading = ObjectReading(
                machine=MACHINE_CLOCK,
                format_id=FORMAT_PY_TIME,
                available=True,
                value_repr="None",
                type_name="NoneType",
                writeback_ticks=None,
                exact=True,
            )
            duration_reading = ObjectReading(
                machine=MACHINE_DURATION,
                format_id=FORMAT_PY_TIMEDELTA,
                available=True,
                value_repr="None",
                type_name="NoneType",
                writeback_ticks=None,
                exact=True,
            )
        else:
            clock_reading = _read_object(MACHINE_CLOCK, row.tick, codec)  # type: ignore[arg-type]
            duration_reading = _read_object(MACHINE_DURATION, row.tick, codec)  # type: ignore[arg-type]
        if row.is_null:
            string_reading = None
        else:
            text = codec.ticks_to_string(row.tick)  # type: ignore[arg-type]
            roundtrip = codec.string_to_ticks(text)
            string_reading = StringReading(text=text, roundtrip_ticks=roundtrip, exact=roundtrip == row.tick)
        category = _classify_category(row, clock_reading)
        clock_verdict = _decide_machine(row, MACHINE_CLOCK, clock_reading, string_reading, licenses)
        duration_verdict = _decide_machine(row, MACHINE_DURATION, duration_reading, string_reading, licenses)
        view.rows.append(
            RowRecord(
                row=row,
                category=category,
                category_zh=CATEGORY_LABELS_ZH[category],
                string_reading=string_reading,
                clock=clock_verdict,
                duration=duration_verdict,
            )
        )
    return view


def rows_from_matrix(
    version: str,
    block_id: str,
    matrix: Iterable[tuple[str, int | None]],
    start_phys_row: int = 0,
) -> list[LedgerRow]:
    return [
        LedgerRow(
            version=version,
            block_id=block_id,
            phys_row=start_phys_row + index,
            case_id=case_id,
            tick=tick,
        )
        for index, (case_id, tick) in enumerate(matrix)
    ]


def ledger_sha256(rows: Iterable[LedgerRow]) -> str:
    import hashlib

    payload = canonical_jsonable([[row.version, row.block_id, row.phys_row, row.case_id, row.tick] for row in rows])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def load_ledger_json(path: str) -> list[LedgerRow]:
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    rows: list[LedgerRow] = []
    for block in data.get("blocks", ()):
        for item in block["rows"]:
            tick = item.get("tick")
            rows.append(
                LedgerRow(
                    version=data["source_version"],
                    block_id=block["block_id"],
                    phys_row=int(item["physical_row"]),
                    case_id=item.get("case_id"),
                    tick=None if tick is None else int(tick),
                )
            )
    return rows
