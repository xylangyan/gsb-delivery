"""Station-level daily Oudin reference evapotranspiration production.

The module is a deterministic orchestration layer around :func:`pyet.oudin`.
It keeps station identity, local observation days, signed latitude intervals,
batch confirmation state, and source measurement provenance explicit.
"""

from __future__ import annotations

import glob
import hashlib
import json
import math
import re
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from .radiation import oudin as _pyet_oudin
from .version import __version__ as PYET_VERSION


MISSING_TOKENS = frozenset(
    {
        "",
        "na",
        "n/a",
        "nan",
        "none",
        "null",
        "nil",
        "missing",
        "missing value",
        "缺测",
        "缺",
        "缺失",
        "无数据",
        "无",
        "--",
        "-",
        "/",
    }
)

STATION_ID_ALIASES = (
    "station_id",
    "station",
    "station_code",
    "station_no",
    "site_id",
    "site",
    "id",
    "站号",
    "站点编号",
    "站点",
    "测站编号",
    "测站",
)

TIME_ALIASES = (
    "source_time",
    "timestamp",
    "time",
    "datetime",
    "date_time",
    "observation_time",
    "obs_time",
    "观测时间",
    "观测时刻",
    "时间",
    "日期时间",
)

TEMPERATURE_ALIASES = (
    "tmean",
    "t_mean",
    "temperature",
    "temperature_c",
    "temp_c",
    "temp",
    "mean_temperature",
    "平均气温",
    "日平均气温",
    "温度",
    "气温",
)

SOURCE_ID_ALIASES = (
    "source_measurement_id",
    "measurement_id",
    "source_id",
    "record_id",
    "obs_id",
    "observation_id",
    "sensor_observation_id",
    "source_record_id",
    "测次号",
    "源测次身份",
    "源测次",
    "记录编号",
)

CHUNK_ALIASES = ("chunk_id", "block_id", "storage_block", "chunk", "分块号", "存储分块")
FILE_ALIASES = (
    "source_file",
    "file_name",
    "filename",
    "source_path",
    "path",
    "来源文件",
)
PRIORITY_ALIASES = (
    "source_priority",
    "sensor_priority",
    "quality_rank",
    "priority",
    "quality",
    "优先级",
    "质量等级",
)

LATITUDE_RAD_ALIASES = (
    "latitude_rad",
    "latitude_radians",
    "lat_rad",
    "lat_radians",
    "latitude",
    "lat",
    "纬度",
    "纬度弧度",
)
LATITUDE_DEG_ALIASES = ("latitude_deg", "lat_deg", "latitude_degrees", "纬度度")
LATITUDE_UNIT_ALIASES = ("latitude_unit", "lat_unit", "纬度单位")
LAT_FROM_ALIASES = (
    "valid_from",
    "effective_from",
    "latitude_valid_from",
    "start_date",
    "valid_start",
    "生效日期",
    "起算日期",
)
LAT_TO_ALIASES = (
    "valid_to",
    "effective_to",
    "latitude_valid_to",
    "end_date",
    "valid_end",
    "失效日期",
    "截止日期",
)
LAT_ID_ALIASES = (
    "latitude_interval_id",
    "interval_id",
    "coordinate_id",
    "latitude_id",
    "纬度区间号",
)
BATCH_ID_ALIASES = (
    "batch_id",
    "latitude_batch_id",
    "supplement_batch_id",
    "补签批号",
    "纬度补签批次号",
)
CONFIRMATION_ID_ALIASES = (
    "confirmation_id",
    "confirmation_no",
    "receipt_id",
    "签证号",
    "确认号",
    "批准确认号",
)
SIGNER_ALIASES = (
    "signed_by",
    "signer",
    "approved_by",
    "signature",
    "签认人",
    "签署人",
    "签名",
)
SIGNED_AT_ALIASES = ("signed_at", "signed_time", "approved_at", "签署时间", "签认时间")
TIMEZONE_ALIASES = ("timezone", "tz", "time_zone", "时区")
BOUNDARY_ALIASES = (
    "day_boundary",
    "observation_day_boundary",
    "day_boundary_time",
    "日界",
    "观测日界",
)
SOURCE_TIMEZONE_ALIASES = ("source_timezone", "source_tz", "原始时区", "源时间时区")

CONFIRM_BATCH_ALIASES = ("batch_id", "latitude_batch_id", "补签批号", "批次号")
CONFIRM_STATION_ALIASES = ("station_id", "station", "站号")
CONFIRM_DAY_ALIASES = (
    "observation_date",
    "observation_day",
    "day",
    "date",
    "观测日",
    "观测日期",
    "日期",
)

OUTPUT_COLUMNS = (
    "station_id",
    "observation_date",
    "observation_day",
    "timezone",
    "day_boundary",
    "local_timestamp",
    "source_time",
    "source_measurement_id",
    "source_measurement_ids",
    "source_record_count",
    "source_chunk",
    "temperature_c",
    "temperature_status",
    "missing_source_measurement_ids",
    "latitude_rad",
    "latitude_deg",
    "latitude_interval_id",
    "latitude_batch_id",
    "latitude_confirmation_id",
    "latitude_signature",
    "latitude_effective_from",
    "latitude_effective_to",
    "latitude_source_status",
    "et_oudin_mm_day",
    "et_mm_day",
    "et_status",
    "zero_basis",
    "calculation_basis",
    "is_valid_zero",
    "is_missing_report",
    "method",
    "approval_version_id",
    "receipt_id",
)


class StationOudinError(ValueError):
    """Base class for station Oudin production errors."""


class StationAlignmentError(StationOudinError):
    """Raised when station keys or observation times cannot be aligned."""


class LatitudeBatchError(StationOudinError):
    """Raised when a latitude batch is structurally invalid."""


class BatchConfirmationError(LatitudeBatchError):
    """Raised when a batch operation requires complete station-day confirmation."""


def normalize_station_id(value: Any, *, allow_missing: bool = False) -> str | None:
    if (
        value is None
        or (isinstance(value, float) and np.isnan(value))
        or pd.isna(value)
    ):
        if allow_missing:
            return None
        raise StationAlignmentError("Station identifier is missing.")
    station_id = str(value).strip()
    if not station_id or station_id.lower() == "nan":
        if allow_missing:
            return None
        raise StationAlignmentError("Station identifier is empty.")
    return station_id


def parse_date_value(value: Any) -> date | None:
    if (
        value is None
        or (isinstance(value, float) and np.isnan(value))
        or pd.isna(value)
    ):
        return None
    if isinstance(value, pd.Timestamp):
        return value.date()
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text or text.lower() in MISSING_TOKENS:
        return None
    return pd.Timestamp(text).date()


def parse_boundary_value(value: Any) -> time:
    if isinstance(value, time):
        return value
    if isinstance(value, timedelta):
        total_seconds = int(value.total_seconds())
        return time(
            (total_seconds // 3600) % 24, (total_seconds // 60) % 60, total_seconds % 60
        )
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        hour = int(value) % 24
        minute = int(round((float(value) - int(value)) * 60))
        if minute == 60:
            hour = (hour + 1) % 24
            minute = 0
        return time(hour, minute)
    text = str(value).strip()
    match = re.fullmatch(r"(\d{1,2})[:：](\d{2})(?:[:：](\d{2}))?", text)
    if match:
        return time(int(match.group(1)), int(match.group(2)), int(match.group(3) or 0))
    match = re.fullmatch(r"(\d{1,2})\s*[时:：]?\s*(\d{1,2})?\s*分?", text)
    if match:
        return time(int(match.group(1)) % 24, int(match.group(2) or 0) % 60)
    match = re.fullmatch(r"(\d{1,2})", text)
    if match:
        return time(int(match.group(1)) % 24)
    raise StationAlignmentError(f"Invalid observation-day boundary: {value!r}")


def parse_timezone_value(value: Any) -> Any:
    if value is None:
        return timezone.utc
    if isinstance(value, timezone):
        return value
    if isinstance(value, (time, date)):
        raise StationAlignmentError(f"Invalid timezone value: {value!r}")
    if isinstance(value, tzinfo):
        return value
    text = str(value).strip()
    if text.upper() in ("Z", "UTC", "GMT"):
        return timezone.utc
    match = re.fullmatch(r"(?:UTC|GMT)?\s*([+-])\s*(\d{1,2})(?::?(\d{2}))?", text)
    if match:
        offset = timedelta(hours=int(match.group(2)), minutes=int(match.group(3) or 0))
        if match.group(1) == "-":
            offset = -offset
        return timezone(offset)
    try:
        return ZoneInfo(text)
    except Exception as exc:  # pragma: no cover - depends on system tz database
        raise StationAlignmentError(f"Unknown timezone: {value!r}") from exc


def _normalize_column_key(value: Any) -> str:
    return re.sub(r"[\s_\-\.\(\)（）/\[\]：:，,]+", "", str(value).strip().lower())


def find_column(
    frame: pd.DataFrame,
    aliases: Sequence[str],
    *,
    required: bool = True,
    label: str = "column",
) -> str | None:
    normalized_columns = {
        _normalize_column_key(column): column for column in frame.columns
    }
    for alias in aliases:
        key = _normalize_column_key(alias)
        if key in normalized_columns:
            return normalized_columns[key]
    if required:
        raise StationAlignmentError(
            f"Could not find {label}; tried aliases {', '.join(aliases)}. "
            f"Available columns: {list(frame.columns)}"
        )
    return None


def stable_identifier(*parts: Any, prefix: str = "ID") -> str:
    payload = "|".join(str(part) for part in parts)
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16].upper()
    return f"{prefix}-{digest}"


@dataclass(frozen=True)
class StationRegistration:
    station_id: str
    timezone: Any = "UTC"
    day_boundary: Any = time(0, 0)
    source_timezone: Any = None
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "station_id", normalize_station_id(self.station_id))
        object.__setattr__(self, "timezone", parse_timezone_value(self.timezone))
        object.__setattr__(
            self, "day_boundary", parse_boundary_value(self.day_boundary)
        )
        if self.source_timezone is not None:
            object.__setattr__(
                self, "source_timezone", parse_timezone_value(self.source_timezone)
            )

    def timezone_label(self) -> str:
        key = getattr(self.timezone, "key", None)
        return key or str(self.timezone)

    def to_dict(self) -> dict[str, Any]:
        return {
            "station_id": self.station_id,
            "timezone": self.timezone_label(),
            "day_boundary": self.day_boundary.isoformat(),
            "source_timezone": self.source_timezone_label()
            if self.source_timezone is not None
            else None,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class LatitudeInterval:
    station_id: str
    latitude_rad: float
    valid_from: Any = date(1900, 1, 1)
    valid_to: Any = None
    interval_id: str | None = None
    batch_id: str | None = None
    confirmation_id: str | None = None
    signed_by: str | None = None
    signed_at: Any = None
    status: str = "signed"
    replaces_interval_id: str | None = None
    revision: int = 0
    source: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "station_id", normalize_station_id(self.station_id))
        object.__setattr__(self, "latitude_rad", float(self.latitude_rad))
        object.__setattr__(
            self, "valid_from", parse_date_value(self.valid_from) or date(1900, 1, 1)
        )
        object.__setattr__(self, "valid_to", parse_date_value(self.valid_to))
        if self.signed_at is not None and not isinstance(
            self.signed_at, (datetime, pd.Timestamp)
        ):
            object.__setattr__(self, "signed_at", pd.Timestamp(self.signed_at))

    @property
    def latitude_deg(self) -> float:
        return math.degrees(self.latitude_rad)

    def covers(self, observation_day: date) -> bool:
        return self.valid_from <= observation_day and (
            self.valid_to is None or observation_day <= self.valid_to
        )

    def display_id(self) -> str:
        if self.interval_id:
            return self.interval_id
        suffix = self.batch_id or self.status or "original"
        return f"LAT:{self.station_id}:{self.valid_from.isoformat()}:{self.valid_to.isoformat() if self.valid_to else 'open'}:{suffix}"

    def provenance_dict(self) -> dict[str, Any]:
        return {
            "latitude_interval_id": self.display_id(),
            "latitude_batch_id": self.batch_id,
            "latitude_confirmation_id": self.confirmation_id,
            "latitude_signature": self.signed_by,
            "latitude_effective_from": self.valid_from.isoformat(),
            "latitude_effective_to": self.valid_to.isoformat()
            if self.valid_to
            else None,
            "latitude_source_status": self.status,
        }


@dataclass
class LatitudeBatch:
    batch_id: str
    intervals: Sequence[LatitudeInterval]
    confirmations: Iterable[Any] = field(default_factory=tuple)
    signed_by: str | None = None
    created_at: Any = None

    def __post_init__(self) -> None:
        self.batch_id = str(self.batch_id).strip()
        if not self.batch_id:
            raise LatitudeBatchError("Latitude batch id is required.")
        normalized_intervals: list[LatitudeInterval] = []
        for interval in self.intervals:
            if isinstance(interval, LatitudeInterval):
                normalized_intervals.append(interval)
            elif isinstance(interval, Mapping):
                normalized_intervals.append(LatitudeInterval(**dict(interval)))
            else:
                raise LatitudeBatchError(
                    "Batch intervals must be LatitudeInterval or mappings."
                )
        self.intervals = tuple(normalized_intervals)
        self._confirmations: set[tuple[str, date]] = set()
        self._state_cache: dict[str, dict[str, Any]] = {}
        for confirmation in self.confirmations or ():
            self.add_confirmation_record(confirmation)

    @property
    def confirmation_keys(self) -> set[tuple[str, date]]:
        return set(self._confirmations)

    def add_confirmation(
        self, station_id: str, observation_day: Any, confirmation_id: str | None = None
    ) -> None:
        day = parse_date_value(observation_day)
        if day is None:
            raise LatitudeBatchError("Confirmation observation day is required.")
        self._confirmations.add((normalize_station_id(station_id), day))
        self._state_cache.clear()

    def add_confirmation_record(self, confirmation: Any) -> None:
        if isinstance(confirmation, Mapping):
            station_id = (
                confirmation.get("station_id")
                or confirmation.get("station")
                or confirmation.get("站号")
            )
            day = (
                confirmation.get("observation_date")
                or confirmation.get("observation_day")
                or confirmation.get("day")
                or confirmation.get("date")
            )
            self.add_confirmation(station_id, day)
        elif isinstance(confirmation, (tuple, list)) and len(confirmation) >= 2:
            self.add_confirmation(confirmation[0], confirmation[1])
        else:
            raise LatitudeBatchError(
                f"Unsupported confirmation record: {confirmation!r}"
            )

    def covers_key(self, key: tuple[str, date]) -> bool:
        station_id, observation_day = key
        return any(
            interval.station_id == station_id and interval.covers(observation_day)
            for interval in self.intervals
        )

    def relevant_keys(self, keys: Iterable[tuple[str, date]]) -> list[tuple[str, date]]:
        return sorted(
            {key for key in keys if self.covers_key(key)},
            key=lambda item: (item[0], item[1]),
        )

    def covered_keys(self) -> set[tuple[str, date]]:
        covered: set[tuple[str, date]] = set()
        for interval in self.intervals:
            end = interval.valid_to or interval.valid_from
            current = interval.valid_from
            while current <= end:
                covered.add((interval.station_id, current))
                current += timedelta(days=1)
        return covered

    def state(
        self, scope_keys: Iterable[tuple[str, date]] | None = None
    ) -> dict[str, Any]:
        if scope_keys is None and "global" in self._state_cache:
            return dict(self._state_cache["global"])
        relevant = (
            self.relevant_keys(scope_keys)
            if scope_keys is not None
            else sorted(self.covered_keys())
        )
        confirmed = [key for key in relevant if key in self._confirmations]
        missing = [key for key in relevant if key not in self._confirmations]
        complete = bool(relevant) and not missing
        result = {
            "batch_id": self.batch_id,
            "state": "committed" if complete else "partial_confirmation",
            "applied": complete,
            "new_official_batch": complete,
            "required_station_days": len(relevant),
            "confirmed_station_days": len(confirmed),
            "missing_station_days": [
                f"{station_id}@{day.isoformat()}" for station_id, day in missing
            ],
            "confirmed_station_days_detail": [
                f"{station_id}@{day.isoformat()}" for station_id, day in confirmed
            ],
            "signed_by": self.signed_by,
        }
        if scope_keys is None:
            self._state_cache["global"] = result
        return dict(result)


class StationRegistry:
    def __init__(self, stations: Any = None) -> None:
        self.registrations: dict[str, StationRegistration] = {}
        if stations is not None:
            self.update(stations)

    def register(self, registration: StationRegistration) -> None:
        self.registrations[registration.station_id] = registration

    def update(self, stations: Any) -> None:
        if isinstance(stations, StationRegistry):
            self.registrations.update(stations.registrations)
        elif isinstance(stations, pd.DataFrame):
            for record in station_registry_records(stations):
                self.register(record)
        elif isinstance(stations, Mapping):
            for station_id, registration in stations.items():
                if isinstance(registration, StationRegistration):
                    self.register(registration)
                elif isinstance(registration, Mapping):
                    payload = dict(registration)
                    payload.setdefault("station_id", station_id)
                    self.register(StationRegistration(**payload))
                else:
                    self.register(
                        StationRegistration(
                            station_id=station_id, timezone=registration
                        )
                    )
        elif isinstance(stations, Iterable):
            for registration in stations:
                if isinstance(registration, StationRegistration):
                    self.register(registration)
                elif isinstance(registration, Mapping):
                    self.register(StationRegistration(**dict(registration)))
                else:
                    raise StationAlignmentError(
                        f"Unsupported station registration: {registration!r}"
                    )
        else:
            raise StationAlignmentError(
                f"Unsupported station registry: {type(stations)!r}"
            )

    def get(self, station_id: str) -> StationRegistration:
        normalized = normalize_station_id(station_id)
        return self.registrations.get(normalized) or StationRegistration(
            station_id=normalized
        )


class LatitudeRegistry:
    def __init__(
        self,
        intervals: Iterable[LatitudeInterval] | None = None,
        batches: Iterable[LatitudeBatch] | None = None,
    ) -> None:
        self.intervals: list[LatitudeInterval] = []
        self.batches: dict[str, LatitudeBatch] = {}
        if intervals:
            for interval in intervals:
                self.add_interval(interval)
        if batches:
            for batch in batches:
                self.add_batch(batch)

    def add_interval(
        self, interval: LatitudeInterval | Mapping[str, Any]
    ) -> LatitudeInterval:
        if isinstance(interval, Mapping):
            interval = LatitudeInterval(**dict(interval))
        self.intervals.append(interval)
        if interval.batch_id and interval.batch_id not in self.batches:
            group = [
                item for item in self.intervals if item.batch_id == interval.batch_id
            ]
            self.batches[interval.batch_id] = LatitudeBatch(interval.batch_id, group)
        return interval

    def add_batch(self, batch: LatitudeBatch | Mapping[str, Any]) -> LatitudeBatch:
        if isinstance(batch, Mapping):
            batch = LatitudeBatch(**dict(batch))
        self.batches[batch.batch_id] = batch
        for interval in batch.intervals:
            if interval not in self.intervals:
                self.intervals.append(interval)
        return batch

    def confirm(
        self,
        batch_id: str,
        station_id: str,
        observation_day: Any,
        confirmation_id: str | None = None,
    ) -> None:
        if batch_id not in self.batches:
            raise LatitudeBatchError(f"Unknown latitude batch: {batch_id}")
        self.batches[batch_id].add_confirmation(station_id, observation_day)

    def ensure_batches_from_intervals(self) -> None:
        grouped: dict[str, list[LatitudeInterval]] = {}
        for interval in self.intervals:
            if interval.batch_id:
                grouped.setdefault(interval.batch_id, []).append(interval)
        for batch_id, intervals in grouped.items():
            if batch_id not in self.batches:
                self.batches[batch_id] = LatitudeBatch(batch_id, intervals)

    def receipt_states(
        self, keys: Iterable[tuple[str, date]], policy: str
    ) -> list[dict[str, Any]]:
        key_set = set(keys)
        states: list[dict[str, Any]] = []
        for batch in self.batches.values():
            state = batch.state()
            if not batch.relevant_keys(key_set):
                continue
            state["product_relevant_station_days"] = len(batch.relevant_keys(key_set))
            state["policy"] = policy
            states.append(state)
        return sorted(states, key=lambda item: item["batch_id"])

    def resolve(
        self,
        station_id: str,
        observation_day: date,
        *,
        policy: str = "confirmed_batches",
    ) -> tuple[LatitudeInterval | None, float | None, str, dict[str, dict[str, Any]]]:
        key = (normalize_station_id(station_id), observation_day)
        candidates = [
            interval
            for interval in self.intervals
            if interval.station_id == key[0] and interval.covers(key[1])
        ]
        batch_states: dict[str, dict[str, Any]] = {}

        if policy == "original":
            chosen_candidates = [
                interval for interval in candidates if not interval.batch_id
            ]
            chosen = choose_interval(chosen_candidates)
            status = "reopened_original_latitude" if chosen else "missing_latitude"
            return chosen, chosen.latitude_rad if chosen else None, status, batch_states

        if policy != "confirmed_batches":
            raise StationOudinError(f"Unknown latitude policy: {policy!r}")

        active_batch_ids: set[str] = set()
        for batch in self.batches.values():
            if any(interval.batch_id == batch.batch_id for interval in candidates):
                state = batch.state()
                batch_states[batch.batch_id] = state
                if state["applied"]:
                    active_batch_ids.add(batch.batch_id)

        batch_candidates = [
            interval for interval in candidates if interval.batch_id in active_batch_ids
        ]
        original_candidates = [
            interval for interval in candidates if not interval.batch_id
        ]
        chosen = choose_interval(batch_candidates) or choose_interval(
            original_candidates
        )
        if chosen is None:
            status = "missing_latitude"
        elif chosen.batch_id in active_batch_ids:
            status = "confirmed_latitude_batch"
        else:
            status = "approved_original_latitude"
        return chosen, chosen.latitude_rad if chosen else None, status, batch_states


@dataclass
class ProductionReceipt:
    receipt_id: str
    version_id: str
    created_at: str
    status: str
    method: str
    pyet_version: str
    input_fingerprint: str
    row_count: int
    station_count: int
    observation_day_count: int
    chunk_count: int
    source_name: str | None
    latitude_policy: str
    applied_latitude_batches: list[dict[str, Any]] = field(default_factory=list)
    pending_latitude_batches: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "ProductionReceipt":
        return cls(**dict(payload))


@dataclass
class ProductionResult:
    frame: pd.DataFrame
    receipt: ProductionReceipt

    def to_csv(self, path: str | Path, **kwargs: Any) -> None:
        self.frame.to_csv(path, index=False, **kwargs)

    def write_release(self, directory: str | Path) -> Path:
        directory_path = Path(directory)
        directory_path.mkdir(parents=True, exist_ok=True)
        product_path = directory_path / "product.csv"
        receipt_path = directory_path / "receipt.json"
        self.to_csv(product_path)
        receipt_path.write_text(
            json.dumps(
                self.receipt.to_dict(), ensure_ascii=False, indent=2, default=str
            ),
            encoding="utf-8",
        )
        return directory_path

    @classmethod
    def read_release(cls, directory: str | Path) -> "ProductionResult":
        directory_path = Path(directory)
        frame = pd.read_csv(
            directory_path / "product.csv",
            parse_dates=["observation_date"],
            keep_default_na=False,
        )
        numeric_columns = (
            "temperature_c",
            "latitude_rad",
            "latitude_deg",
            "et_oudin_mm_day",
            "et_mm_day",
            "source_record_count",
        )
        for column in numeric_columns:
            if column in frame.columns:
                frame[column] = pd.to_numeric(frame[column], errors="coerce")
        boolean_columns = ("is_valid_zero", "is_missing_report")
        for column in boolean_columns:
            if column in frame.columns:
                frame[column] = frame[column].map(
                    lambda value: True if str(value).lower() == "true" else False
                )
        receipt = ProductionReceipt.from_dict(
            json.loads((directory_path / "receipt.json").read_text(encoding="utf-8"))
        )
        return cls(frame=frame, receipt=receipt)


class ProductLedger:
    def __init__(self) -> None:
        self.releases: dict[str, ProductionResult] = {}

    def record(self, result: ProductionResult, release_id: str | None = None) -> str:
        version_id = release_id or result.receipt.version_id
        self.releases[version_id] = result
        return version_id

    def reopen(self, release_id: str) -> ProductionResult:
        if release_id not in self.releases:
            raise KeyError(f"Unknown product release: {release_id}")
        return self.releases[release_id]

    def release_ids(self) -> list[str]:
        return sorted(self.releases)


def station_registry_records(frame: pd.DataFrame) -> list[StationRegistration]:
    station_column = find_column(frame, STATION_ID_ALIASES, label="station id")
    timezone_column = find_column(
        frame, TIMEZONE_ALIASES, required=False, label="timezone"
    )
    boundary_column = find_column(
        frame, BOUNDARY_ALIASES, required=False, label="day boundary"
    )
    source_timezone_column = find_column(
        frame, SOURCE_TIMEZONE_ALIASES, required=False, label="source timezone"
    )
    records: list[StationRegistration] = []
    for _, row in frame.iterrows():
        payload: dict[str, Any] = {"station_id": row[station_column]}
        if timezone_column:
            payload["timezone"] = row[timezone_column]
        if boundary_column:
            payload["day_boundary"] = row[boundary_column]
        if source_timezone_column:
            payload["source_timezone"] = row[source_timezone_column]
        records.append(StationRegistration(**payload))
    return records


def latitude_registry_from_dataframe(
    frame: pd.DataFrame, latitude_unit: str = "rad"
) -> LatitudeRegistry:
    station_column = find_column(frame, STATION_ID_ALIASES, label="latitude station id")
    rad_column = find_column(
        frame, LATITUDE_RAD_ALIASES, required=False, label="latitude radians"
    )
    degree_column = find_column(
        frame, LATITUDE_DEG_ALIASES, required=False, label="latitude degrees"
    )
    unit_column = find_column(
        frame, LATITUDE_UNIT_ALIASES, required=False, label="latitude unit"
    )
    from_column = find_column(
        frame, LAT_FROM_ALIASES, required=False, label="latitude effective start"
    )
    to_column = find_column(
        frame, LAT_TO_ALIASES, required=False, label="latitude effective end"
    )
    id_column = find_column(
        frame, LAT_ID_ALIASES, required=False, label="latitude interval id"
    )
    batch_column = find_column(
        frame, BATCH_ID_ALIASES, required=False, label="latitude batch id"
    )
    confirmation_column = find_column(
        frame, CONFIRMATION_ID_ALIASES, required=False, label="confirmation id"
    )
    signer_column = find_column(
        frame, SIGNER_ALIASES, required=False, label="latitude signer"
    )
    signed_at_column = find_column(
        frame, SIGNED_AT_ALIASES, required=False, label="signed time"
    )

    if rad_column is None and degree_column is None:
        raise StationAlignmentError(
            "Latitude table must contain latitude radians or degrees."
        )

    intervals: list[LatitudeInterval] = []
    for row_index, row in frame.iterrows():
        unit = (
            str(row[unit_column]).strip().lower()
            if unit_column and pd.notna(row[unit_column])
            else latitude_unit.lower()
        )
        if degree_column is not None and (
            rad_column is None or unit in ("deg", "degree", "degrees", "度")
        ):
            latitude_rad = (
                float(pd.to_numeric(row[degree_column], errors="raise"))
                * math.pi
                / 180.0
            )
        else:
            latitude_value = pd.to_numeric(row[rad_column], errors="raise")
            latitude_rad = float(latitude_value)
            if unit in ("deg", "degree", "degrees", "度"):
                latitude_rad *= math.pi / 180.0
        interval_id = (
            str(row[id_column]).strip()
            if id_column and pd.notna(row[id_column])
            else None
        )
        batch_id = (
            str(row[batch_column]).strip()
            if batch_column and pd.notna(row[batch_column])
            else None
        )
        intervals.append(
            LatitudeInterval(
                station_id=row[station_column],
                latitude_rad=latitude_rad,
                valid_from=row[from_column] if from_column else date(1900, 1, 1),
                valid_to=row[to_column] if to_column else None,
                interval_id=interval_id or None,
                batch_id=batch_id or None,
                confirmation_id=str(row[confirmation_column]).strip()
                if confirmation_column and pd.notna(row[confirmation_column])
                else None,
                signed_by=str(row[signer_column]).strip()
                if signer_column and pd.notna(row[signer_column])
                else None,
                signed_at=row[signed_at_column] if signed_at_column else None,
                status="supplemental_batch" if batch_id else "signed",
                source=f"latitude-row-{row_index}",
            )
        )
    registry = LatitudeRegistry(intervals=intervals)
    registry.ensure_batches_from_intervals()
    return registry


def coerce_latitude_registry(
    latitude: Any, latitude_unit: str = "rad"
) -> LatitudeRegistry:
    if latitude is None:
        return LatitudeRegistry()
    if isinstance(latitude, LatitudeRegistry):
        return latitude
    if isinstance(latitude, pd.DataFrame):
        return latitude_registry_from_dataframe(latitude, latitude_unit=latitude_unit)
    if isinstance(latitude, LatitudeInterval):
        return LatitudeRegistry(intervals=[latitude])
    if isinstance(latitude, Iterable) and not isinstance(
        latitude, (str, bytes, Mapping)
    ):
        intervals = [
            item
            if isinstance(item, LatitudeInterval)
            else LatitudeInterval(**dict(item))
            for item in latitude
        ]
        return LatitudeRegistry(intervals=intervals)
    raise StationAlignmentError(f"Unsupported latitude registry: {type(latitude)!r}")


def apply_confirmations(registry: LatitudeRegistry, confirmations: Any) -> None:
    if confirmations is None:
        return
    if isinstance(confirmations, pd.DataFrame):
        batch_column = find_column(
            confirmations, CONFIRM_BATCH_ALIASES, label="confirmation batch"
        )
        station_column = find_column(
            confirmations, CONFIRM_STATION_ALIASES, label="confirmation station"
        )
        day_column = find_column(
            confirmations, CONFIRM_DAY_ALIASES, label="confirmation day"
        )
        for _, row in confirmations.iterrows():
            registry.confirm(
                str(row[batch_column]).strip(), row[station_column], row[day_column]
            )
        return
    if isinstance(confirmations, Mapping):
        confirmations = [confirmations]
    if isinstance(confirmations, Iterable):
        for confirmation in confirmations:
            if isinstance(confirmation, LatitudeBatch):
                registry.add_batch(confirmation)
            elif (
                isinstance(confirmation, Mapping)
                and "batch_id" in confirmation
                and "intervals" in confirmation
            ):
                registry.add_batch(LatitudeBatch(**dict(confirmation)))
            elif isinstance(confirmation, Mapping):
                registry.confirm(
                    confirmation["batch_id"],
                    confirmation.get("station_id") or confirmation.get("station"),
                    confirmation.get("observation_date")
                    or confirmation.get("day")
                    or confirmation.get("date"),
                )
            elif isinstance(confirmation, (tuple, list)) and len(confirmation) >= 3:
                registry.confirm(confirmation[0], confirmation[1], confirmation[2])
            else:
                raise LatitudeBatchError(
                    f"Unsupported confirmation input: {confirmation!r}"
                )
    else:
        raise LatitudeBatchError(f"Unsupported confirmations: {type(confirmations)!r}")


def build_registry(
    latitude: Any,
    batches: Iterable[LatitudeBatch] | None,
    confirmations: Any,
    latitude_unit: str,
) -> LatitudeRegistry:
    registry = coerce_latitude_registry(latitude, latitude_unit=latitude_unit)
    if batches:
        for batch in batches:
            registry.add_batch(batch)
    apply_confirmations(registry, confirmations)
    registry.ensure_batches_from_intervals()
    return registry


def choose_interval(candidates: Sequence[LatitudeInterval]) -> LatitudeInterval | None:
    if not candidates:
        return None

    def rank(interval: LatitudeInterval) -> tuple[Any, ...]:
        signed_timestamp = 0.0
        if interval.signed_at is not None:
            signed_timestamp = pd.Timestamp(interval.signed_at).timestamp()
        return (
            interval.revision,
            signed_timestamp,
            interval.valid_from.toordinal(),
            interval.valid_to.toordinal()
            if interval.valid_to
            else date(9999, 12, 31).toordinal(),
            interval.display_id(),
        )

    return max(candidates, key=rank)


def map_temperature_frame(
    frame: pd.DataFrame,
    station_registry: StationRegistry,
    *,
    source_timezone: str | None = None,
    station_ids: Iterable[str] | None = None,
    start_date: Any = None,
    end_date: Any = None,
    chunk_label: str = "",
    raise_on_empty: bool = True,
) -> pd.DataFrame:
    if not isinstance(frame, pd.DataFrame):
        raise StationAlignmentError(
            f"Temperature source must be a DataFrame, got {type(frame)!r}"
        )

    station_column = find_column(
        frame, STATION_ID_ALIASES, label="temperature station id"
    )
    time_column = find_column(frame, TIME_ALIASES, label="temperature observation time")
    temperature_column = find_column(
        frame, TEMPERATURE_ALIASES, label="mean temperature"
    )
    source_column = find_column(
        frame, SOURCE_ID_ALIASES, required=False, label="source measurement id"
    )
    chunk_column = find_column(frame, CHUNK_ALIASES, required=False, label="chunk id")
    file_column = find_column(frame, FILE_ALIASES, required=False, label="source file")
    priority_column = find_column(
        frame, PRIORITY_ALIASES, required=False, label="source priority"
    )

    mapped = pd.DataFrame(index=frame.index)
    mapped["station_id"] = frame[station_column].map(
        lambda value: normalize_station_id(value, allow_missing=True)
    )
    if mapped["station_id"].isna().any():
        bad_rows = mapped.index[mapped["station_id"].isna()].tolist()[:10]
        raise StationAlignmentError(
            f"Temperature rows have missing station ids at index {bad_rows}"
        )

    parsed_time = pd.to_datetime(frame[time_column], errors="coerce")
    if parsed_time.isna().any():
        bad_rows = frame.index[parsed_time.isna()].tolist()[:10]
        raise StationAlignmentError(
            f"Temperature rows have unparseable observation times at index {bad_rows}"
        )

    raw_temperature = frame[temperature_column]
    if pd.api.types.is_numeric_dtype(raw_temperature):
        temperature = pd.to_numeric(raw_temperature, errors="coerce").astype(float)
    else:
        text_temperature = raw_temperature.astype("string").str.strip()
        missing_mask = text_temperature.isna() | text_temperature.str.lower().isin(
            MISSING_TOKENS
        )
        cleaned_temperature = text_temperature.mask(missing_mask, pd.NA)
        temperature = pd.to_numeric(cleaned_temperature, errors="coerce").astype(float)

    mapped["temperature_c"] = temperature
    mapped["temperature_valid"] = temperature.notna()
    mapped["source_time"] = frame[time_column]
    mapped["_parsed_time"] = parsed_time

    if source_column is not None:
        mapped["source_measurement_id"] = frame[source_column].map(
            lambda value: "" if pd.isna(value) else str(value).strip()
        )
    else:
        mapped["source_measurement_id"] = ""

    chunk_values: list[str] = []
    for position, index_value in enumerate(frame.index):
        parts = [chunk_label]
        if chunk_column is not None and pd.notna(frame.loc[index_value, chunk_column]):
            parts.append(str(frame.loc[index_value, chunk_column]))
        if file_column is not None and pd.notna(frame.loc[index_value, file_column]):
            parts.append(str(frame.loc[index_value, file_column]))
        chunk_values.append("|".join(part for part in parts if part))
    mapped["source_chunk"] = chunk_values

    if priority_column is not None:
        mapped["source_priority"] = (
            pd.to_numeric(frame[priority_column], errors="coerce")
            .fillna(1_000_000)
            .astype(float)
        )
    else:
        mapped["source_priority"] = 1_000_000.0

    local_wall = pd.Series(pd.NaT, index=frame.index, dtype="datetime64[ns]")
    local_timestamp = pd.Series("", index=frame.index, dtype=object)
    observation_days = pd.Series([None] * len(frame), index=frame.index, dtype=object)
    timezone_labels = pd.Series("", index=frame.index, dtype=object)
    boundary_labels = pd.Series("", index=frame.index, dtype=object)

    for station_id, group_index in mapped.groupby(
        "station_id", sort=False
    ).groups.items():
        registration = station_registry.get(str(station_id))
        station_tz = registration.timezone
        timestamps = parsed_time.loc[group_index]
        if getattr(timestamps.dt, "tz", None) is not None:
            local_timestamps = timestamps.dt.tz_convert(station_tz)
        else:
            effective_source_tz = source_timezone or registration.source_timezone
            if effective_source_tz is not None:
                source_tz = parse_timezone_value(effective_source_tz)
                local_timestamps = timestamps.dt.tz_localize(source_tz).dt.tz_convert(
                    station_tz
                )
            else:
                local_timestamps = timestamps.dt.tz_localize(station_tz)

        wall_time = local_timestamps.dt.tz_localize(None)
        boundary = registration.day_boundary
        boundary_seconds = boundary.hour * 3600 + boundary.minute * 60 + boundary.second
        seconds_of_day = (
            wall_time.dt.hour * 3600 + wall_time.dt.minute * 60 + wall_time.dt.second
        )
        before_boundary = seconds_of_day < boundary_seconds
        observation_day = (
            wall_time.dt.normalize()
            - pd.to_timedelta(before_boundary.astype("int64"), unit="D")
        ).dt.date

        local_wall.loc[group_index] = wall_time
        local_timestamp.loc[group_index] = local_timestamps.map(
            lambda value: value.isoformat()
        )
        observation_days.loc[group_index] = observation_day
        timezone_labels.loc[group_index] = registration.timezone_label()
        boundary_labels.loc[group_index] = boundary.isoformat()

    mapped["local_timestamp"] = local_timestamp
    mapped["observation_date"] = observation_days
    mapped["timezone"] = timezone_labels
    mapped["day_boundary"] = boundary_labels

    generated_mask = mapped["source_measurement_id"].eq("")
    if generated_mask.any():
        generated_ids = [
            stable_identifier(
                station_id,
                source_time,
                temperature_value,
                frame_index,
                chunk_value,
                prefix="SRC",
            )
            for station_id, source_time, temperature_value, frame_index, chunk_value in zip(
                mapped.loc[generated_mask, "station_id"],
                mapped.loc[generated_mask, "source_time"],
                mapped.loc[generated_mask, "temperature_c"],
                mapped.loc[generated_mask, "source_time"].index,
                mapped.loc[generated_mask, "source_chunk"],
            )
        ]
        mapped.loc[generated_mask, "source_measurement_id"] = generated_ids
        mapped["source_identity_status"] = np.where(
            generated_mask, "generated", "provided"
        )
    else:
        mapped["source_identity_status"] = "provided"

    if station_ids is not None:
        wanted = {normalize_station_id(value) for value in station_ids}
        mapped = mapped[mapped["station_id"].isin(wanted)]

    start = parse_date_value(start_date) if start_date is not None else None
    end = parse_date_value(end_date) if end_date is not None else None
    if start is not None:
        mapped = mapped[
            mapped["observation_date"].map(lambda day: day is not None and day >= start)
        ]
    if end is not None:
        mapped = mapped[
            mapped["observation_date"].map(lambda day: day is not None and day <= end)
        ]

    if mapped.empty and raise_on_empty:
        raise StationAlignmentError(
            "No temperature rows remain after station/date filters."
        )
    return mapped.reset_index(drop=True)


def canonicalize_station_days(
    mapped: pd.DataFrame, *, dedupe: bool = True
) -> pd.DataFrame:
    keys = ["station_id", "observation_date"]
    if not dedupe:
        result = mapped.copy()
        result["source_measurement_ids"] = result["source_measurement_id"]
        result["source_record_count"] = 1
        result["missing_source_measurement_ids"] = np.where(
            result["temperature_valid"], "", result["source_measurement_id"]
        )
        return result

    ranked = mapped.copy()
    ranked["_valid_rank"] = (~ranked["temperature_valid"]).astype(int)
    ranked["_time_rank"] = pd.to_datetime(ranked["_parsed_time"], errors="coerce")
    ranked = ranked.sort_values(
        [
            "station_id",
            "observation_date",
            "_valid_rank",
            "source_priority",
            "_time_rank",
            "source_measurement_id",
        ],
        ascending=[True, True, True, True, False, True],
        kind="stable",
    )
    canonical = ranked.drop_duplicates(keys, keep="first").copy()

    source_ids = (
        mapped.groupby(keys, sort=True)["source_measurement_id"]
        .agg(lambda values: "|".join(sorted(set(str(value) for value in values))))
        .rename("source_measurement_ids")
        .reset_index()
    )
    missing_ids = (
        mapped.loc[~mapped["temperature_valid"]]
        .groupby(keys, sort=True)["source_measurement_id"]
        .agg(lambda values: "|".join(sorted(set(str(value) for value in values))))
        .rename("missing_source_measurement_ids")
        .reset_index()
    )
    record_counts = (
        mapped.groupby(keys, sort=True)
        .size()
        .rename("source_record_count")
        .reset_index()
    )

    canonical = canonical.merge(source_ids, on=keys, how="left")
    canonical = canonical.merge(missing_ids, on=keys, how="left")
    canonical = canonical.merge(record_counts, on=keys, how="left")
    canonical["missing_source_measurement_ids"] = canonical[
        "missing_source_measurement_ids"
    ].fillna("")
    canonical["source_record_count"] = canonical["source_record_count"].astype(int)
    return canonical


def attach_latitude(
    product: pd.DataFrame,
    registry: LatitudeRegistry,
    *,
    policy: str,
) -> pd.DataFrame:
    resolved_cache: dict[
        tuple[str, date], tuple[LatitudeInterval | None, float | None, str]
    ] = {}
    latitude_values: list[float | None] = []
    latitude_degrees: list[float | None] = []
    interval_ids: list[str | None] = []
    batch_ids: list[str | None] = []
    confirmation_ids: list[str | None] = []
    signatures: list[str | None] = []
    effective_from: list[str | None] = []
    effective_to: list[str | None] = []
    statuses: list[str] = []

    for station_id, observation_day in zip(
        product["station_id"], product["observation_date"]
    ):
        key = (str(station_id), observation_day)
        if key not in resolved_cache:
            interval, latitude_rad, status, _ = registry.resolve(
                key[0], key[1], policy=policy
            )
            resolved_cache[key] = (interval, latitude_rad, status)
        interval, latitude_rad, status = resolved_cache[key]
        latitude_values.append(latitude_rad)
        latitude_degrees.append(interval.latitude_deg if interval is not None else None)
        interval_ids.append(interval.display_id() if interval is not None else None)
        batch_ids.append(interval.batch_id if interval is not None else None)
        confirmation_ids.append(
            interval.confirmation_id if interval is not None else None
        )
        signatures.append(interval.signed_by if interval is not None else None)
        effective_from.append(
            interval.valid_from.isoformat() if interval is not None else None
        )
        effective_to.append(
            interval.valid_to.isoformat()
            if interval is not None and interval.valid_to
            else None
        )
        statuses.append(status)

    product["latitude_rad"] = latitude_values
    product["latitude_deg"] = latitude_degrees
    product["latitude_interval_id"] = interval_ids
    product["latitude_batch_id"] = batch_ids
    product["latitude_confirmation_id"] = confirmation_ids
    product["latitude_signature"] = signatures
    product["latitude_effective_from"] = effective_from
    product["latitude_effective_to"] = effective_to
    product["latitude_source_status"] = statuses
    return product


def calculate_oudin(
    product: pd.DataFrame, *, k1: float, k2: float, clip_zero: bool
) -> pd.DataFrame:
    et_values = pd.Series(np.nan, index=product.index, dtype=float)
    for (station_id, interval_id), group_index in product.groupby(
        ["station_id", "latitude_interval_id"], dropna=False, sort=False
    ).groups.items():
        group = product.loc[group_index]
        latitude = group["latitude_rad"].iloc[0]
        if pd.isna(latitude):
            continue
        dates = pd.DatetimeIndex(
            pd.to_datetime(group["observation_date"].astype(str), errors="raise")
        )
        temperatures = pd.Series(
            group["temperature_c"].to_numpy(dtype=float),
            index=dates,
            name="tmean",
        )
        calculated = _pyet_oudin(
            temperatures, float(latitude), k1=k1, k2=k2, clip_zero=clip_zero
        )
        et_values.loc[group.index] = np.asarray(
            calculated.to_numpy(dtype=float), dtype=float
        )

    product["et_oudin_mm_day"] = et_values
    product["et_mm_day"] = et_values
    return product


def classify_result(product: pd.DataFrame, *, k2: float) -> pd.DataFrame:
    et_statuses: list[str] = []
    zero_bases: list[str] = []
    calculation_bases: list[str] = []
    valid_zero: list[bool] = []
    missing_report: list[bool] = []

    for row in product.itertuples(index=False):
        temperature_valid = (
            bool(row.temperature_valid)
            if hasattr(row, "temperature_valid")
            else pd.notna(row.temperature_c)
        )
        latitude_valid = pd.notna(row.latitude_rad)
        et_value = row.et_oudin_mm_day
        is_missing_temperature = not temperature_valid
        is_missing_latitude = not latitude_valid

        missing_report.append(is_missing_temperature)
        if is_missing_temperature:
            et_statuses.append("missing_temperature")
            zero_bases.append("missing_temperature_not_a_zero")
            calculation_bases.append(
                "Temperature report is missing; Oudin ET is not calculable."
            )
            valid_zero.append(False)
            continue
        if is_missing_latitude:
            et_statuses.append("missing_latitude")
            zero_bases.append("missing_latitude_not_a_zero")
            calculation_bases.append(
                "No signed effective latitude interval covers this station-day."
            )
            valid_zero.append(False)
            continue
        if pd.isna(et_value):
            et_statuses.append("calculation_unavailable")
            zero_bases.append("calculation_unavailable")
            calculation_bases.append("PyEt Oudin returned no finite result.")
            valid_zero.append(False)
            continue

        temperature = float(row.temperature_c)
        if temperature + k2 < 0:
            et_statuses.append("zero_oudin_low_temperature")
            zero_bases.append("valid_zero:oudin_low_temperature_rule")
            calculation_bases.append(f"Oudin sets PET=0 when Tmean+{k2} < 0.")
            valid_zero.append(bool(et_value == 0.0))
        elif temperature + k2 == 0:
            et_statuses.append("zero_oudin_threshold")
            zero_bases.append("valid_zero:oudin_threshold_factor_zero")
            calculation_bases.append(
                f"Oudin factor Tmean+{k2}=0 gives a calculated zero."
            )
            valid_zero.append(bool(et_value == 0.0))
        elif et_value == 0.0:
            et_statuses.append("zero_clipped")
            zero_bases.append("valid_zero:zero_clip")
            calculation_bases.append("Oudin result was clipped to zero.")
            valid_zero.append(True)
        else:
            et_statuses.append("calculated")
            zero_bases.append("positive_oudin_calculation")
            calculation_bases.append(
                "PyEt Oudin equation with effective signed latitude."
            )
            valid_zero.append(False)

    product["et_status"] = et_statuses
    product["temperature_status"] = np.where(
        product["temperature_valid"], "valid", "missing"
    )
    product["zero_basis"] = zero_bases
    product["calculation_basis"] = calculation_bases
    product["is_valid_zero"] = valid_zero
    product["is_missing_report"] = missing_report
    product["method"] = f"Oudin (PyEt {PYET_VERSION})"
    return product


def finalize_output(
    product: pd.DataFrame, *, receipt_id: str, version_id: str
) -> pd.DataFrame:
    output = product.copy()
    output["observation_date"] = pd.to_datetime(
        output["observation_date"], errors="raise"
    )
    output["observation_day"] = output["observation_date"].dt.strftime("%Y-%m-%d")
    output["approval_version_id"] = version_id
    output["receipt_id"] = receipt_id
    output = output.sort_values(
        ["station_id", "observation_date", "source_measurement_id"], kind="stable"
    )
    output = output.reset_index(drop=True)
    existing_columns = [column for column in OUTPUT_COLUMNS if column in output.columns]
    other_columns = [
        column
        for column in output.columns
        if column not in OUTPUT_COLUMNS and not column.startswith("_")
    ]
    return output[existing_columns + other_columns]


def fingerprint_frame(frame: pd.DataFrame) -> str:
    columns = [
        "station_id",
        "observation_day",
        "source_measurement_id",
        "source_measurement_ids",
        "temperature_c",
        "latitude_rad",
        "latitude_batch_id",
        "et_oudin_mm_day",
        "et_status",
    ]
    available = [column for column in columns if column in frame.columns]
    payload = frame[available].to_csv(index=False, lineterminator="\n", na_rep="<NA>")
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def build_receipt(
    frame: pd.DataFrame,
    registry: LatitudeRegistry,
    *,
    policy: str,
    chunk_count: int,
    source_name: str | None,
    notes: Sequence[str] = (),
) -> ProductionReceipt:
    fingerprint = fingerprint_frame(frame)
    version_id = f"OUDIN-VER-{fingerprint[:16].upper()}"
    receipt_id = stable_identifier(fingerprint, policy, prefix="RCP")
    keys = list(
        zip(
            frame["station_id"].astype(str),
            pd.to_datetime(frame["observation_date"]).dt.date,
        )
    )
    states = registry.receipt_states(keys, policy)
    applied = [
        state
        for state in states
        if state.get("applied") and policy == "confirmed_batches"
    ]
    pending = [state for state in states if not state.get("applied")]
    status = "complete" if not pending else "complete_with_pending_latitude_batches"
    return ProductionReceipt(
        receipt_id=receipt_id,
        version_id=version_id,
        created_at=datetime.now(timezone.utc).isoformat(),
        status=status,
        method="Oudin",
        pyet_version=PYET_VERSION,
        input_fingerprint=fingerprint,
        row_count=int(len(frame)),
        station_count=int(frame["station_id"].nunique()),
        observation_day_count=int(
            frame[["station_id", "observation_day"]].drop_duplicates().shape[0]
        ),
        chunk_count=int(chunk_count),
        source_name=source_name,
        latitude_policy=policy,
        applied_latitude_batches=applied,
        pending_latitude_batches=pending,
        notes=list(notes),
    )


def process_mapped_frame(
    mapped: pd.DataFrame,
    registry: LatitudeRegistry,
    *,
    policy: str,
    dedupe: bool,
    k1: float,
    k2: float,
    clip_zero: bool,
) -> pd.DataFrame:
    canonical = canonicalize_station_days(mapped, dedupe=dedupe)
    canonical = attach_latitude(canonical, registry, policy=policy)
    canonical = calculate_oudin(canonical, k1=k1, k2=k2, clip_zero=clip_zero)
    canonical = classify_result(canonical, k2=k2)
    canonical["observation_day"] = pd.to_datetime(
        canonical["observation_date"].astype(str), errors="raise"
    ).dt.strftime("%Y-%m-%d")
    return canonical


def reconcile_chunk_outputs(
    parts: Sequence[pd.DataFrame], *, dedupe: bool
) -> pd.DataFrame:
    combined = pd.concat(parts, ignore_index=True, sort=False)
    if not dedupe:
        return combined.sort_values(
            ["station_id", "observation_date", "source_measurement_id"], kind="stable"
        ).reset_index(drop=True)

    combined["_valid_temperature_rank"] = (~combined["temperature_c"].notna()).astype(
        int
    )
    combined = combined.sort_values(
        [
            "station_id",
            "observation_date",
            "_valid_temperature_rank",
            "source_measurement_id",
        ],
        ascending=[True, True, True, True],
        kind="stable",
    )
    representative = combined.drop_duplicates(
        ["station_id", "observation_date"], keep="first"
    ).copy()

    def union_ids(values: pd.Series) -> str:
        identifiers: set[str] = set()
        for value in values.dropna().astype(str):
            identifiers.update(part for part in value.split("|") if part)
        return "|".join(sorted(identifiers))

    id_union = (
        combined.groupby(["station_id", "observation_date"], sort=True)[
            "source_measurement_ids"
        ]
        .agg(union_ids)
        .rename("source_measurement_ids")
        .reset_index()
    )
    missing_union = (
        combined.groupby(["station_id", "observation_date"], sort=True)[
            "missing_source_measurement_ids"
        ]
        .agg(union_ids)
        .rename("missing_source_measurement_ids")
        .reset_index()
    )
    count_sum = (
        combined.groupby(["station_id", "observation_date"], sort=True)[
            "source_record_count"
        ]
        .sum()
        .rename("source_record_count")
        .reset_index()
    )

    representative = representative.drop(
        columns=[
            "source_measurement_ids",
            "missing_source_measurement_ids",
            "source_record_count",
        ],
        errors="ignore",
    )
    representative = representative.merge(
        id_union, on=["station_id", "observation_date"], how="left"
    )
    representative = representative.merge(
        missing_union, on=["station_id", "observation_date"], how="left"
    )
    representative = representative.merge(
        count_sum, on=["station_id", "observation_date"], how="left"
    )
    representative["missing_source_measurement_ids"] = representative[
        "missing_source_measurement_ids"
    ].fillna("")
    representative["source_record_count"] = representative[
        "source_record_count"
    ].astype(int)
    representative = representative.drop(
        columns=["_valid_temperature_rank"], errors="ignore"
    )
    return representative.sort_values(
        ["station_id", "observation_date", "source_measurement_id"], kind="stable"
    ).reset_index(drop=True)


def iter_path_chunks(source: str | Path, chunksize: int) -> Iterable[pd.DataFrame]:
    source_path = Path(source)
    text = str(source)
    if any(character in text for character in "*?["):
        files = sorted(Path(path) for path in glob.glob(text))
    elif source_path.is_dir():
        files = sorted(source_path.rglob("*.csv"))
    elif source_path.is_file():
        files = [source_path]
    else:
        raise StationAlignmentError(f"Temperature source path does not exist: {source}")

    if not files:
        raise StationAlignmentError(
            f"No CSV temperature files found for source: {source}"
        )
    for file_path in files:
        for chunk in pd.read_csv(file_path, chunksize=chunksize):
            yield chunk


def iter_temperature_frames(source: Any, chunksize: int) -> Iterable[pd.DataFrame]:
    if isinstance(source, pd.DataFrame):
        yield source
        return
    if isinstance(source, (str, Path)):
        yield from iter_path_chunks(source, chunksize)
        return
    if isinstance(source, Iterable) and not isinstance(source, (bytes, Mapping)):
        for item in source:
            yield from iter_temperature_frames(item, chunksize)
        return
    raise StationAlignmentError(
        "temperature must be a DataFrame, DataFrame/path iterable, CSV path, or glob."
    )


def produce_station_oudin(
    temperature: Any,
    latitude: Any = None,
    stations: Any = None,
    *,
    batches: Iterable[LatitudeBatch] | None = None,
    confirmations: Any = None,
    source_timezone: str | None = None,
    latitude_policy: str = "confirmed_batches",
    latitude_unit: str = "rad",
    station_ids: Iterable[str] | None = None,
    start_date: Any = None,
    end_date: Any = None,
    k1: float = 100,
    k2: float = 5,
    clip_zero: bool = True,
    dedupe: bool = True,
    chunksize: int = 100_000,
    source_name: str | None = None,
) -> ProductionResult:
    registry = build_registry(latitude, batches, confirmations, latitude_unit)
    station_registry = StationRegistry(stations)

    source_label = source_name or (
        str(temperature)
        if isinstance(temperature, (str, Path))
        else "temperature-chunks"
    )
    chunk_iter = iter_temperature_frames(temperature, chunksize)

    output_parts: list[pd.DataFrame] = []
    chunk_count = 0
    for chunk_index, chunk in enumerate(chunk_iter, start=1):
        chunk_count += 1
        chunk_label = f"chunk-{chunk_index:04d}"
        mapped = map_temperature_frame(
            chunk,
            station_registry,
            source_timezone=source_timezone,
            station_ids=station_ids,
            start_date=start_date,
            end_date=end_date,
            chunk_label=chunk_label,
            raise_on_empty=False,
        )
        if mapped.empty:
            continue
        processed = process_mapped_frame(
            mapped,
            registry,
            policy=latitude_policy,
            dedupe=dedupe,
            k1=k1,
            k2=k2,
            clip_zero=clip_zero,
        )
        output_parts.append(processed)

    if not output_parts:
        raise StationAlignmentError("No temperature chunks were processed.")

    if chunk_count == 1:
        product = output_parts[0]
    else:
        product = reconcile_chunk_outputs(output_parts, dedupe=dedupe)

    preliminary_receipt = build_receipt(
        product,
        registry,
        policy=latitude_policy,
        chunk_count=chunk_count,
        source_name=source_label,
    )
    final_frame = finalize_output(
        product,
        receipt_id=preliminary_receipt.receipt_id,
        version_id=preliminary_receipt.version_id,
    )
    receipt = build_receipt(
        final_frame,
        registry,
        policy=latitude_policy,
        chunk_count=chunk_count,
        source_name=source_label,
    )
    return ProductionResult(frame=final_frame, receipt=receipt)


def process_station_oudin_frame(
    temperature: Any,
    latitude: Any = None,
    stations: Any = None,
    **kwargs: Any,
) -> pd.DataFrame:
    return produce_station_oudin(temperature, latitude, stations, **kwargs).frame


def main(argv: Sequence[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        description="Build station daily Oudin reference ET products."
    )
    parser.add_argument(
        "--temperature", required=True, help="Temperature CSV, directory, or glob."
    )
    parser.add_argument(
        "--latitude", required=True, help="Signed latitude interval CSV."
    )
    parser.add_argument(
        "--stations", required=True, help="Station timezone and day-boundary CSV."
    )
    parser.add_argument("--output", required=True, help="Output product CSV path.")
    parser.add_argument("--receipt", help="Output receipt JSON path.")
    parser.add_argument("--confirmations", help="Optional batch confirmation CSV.")
    parser.add_argument("--source-timezone", default=None)
    parser.add_argument(
        "--latitude-policy",
        choices=("confirmed_batches", "original"),
        default="confirmed_batches",
    )
    parser.add_argument("--latitude-unit", choices=("rad", "deg"), default="rad")
    parser.add_argument("--chunksize", type=int, default=100_000)
    parser.add_argument("--no-dedupe", action="store_true")
    args = parser.parse_args(argv)

    confirmations = pd.read_csv(args.confirmations) if args.confirmations else None
    result = produce_station_oudin(
        args.temperature,
        pd.read_csv(args.latitude),
        pd.read_csv(args.stations),
        confirmations=confirmations,
        source_timezone=args.source_timezone,
        latitude_policy=args.latitude_policy,
        latitude_unit=args.latitude_unit,
        chunksize=args.chunksize,
        dedupe=not args.no_dedupe,
        source_name=args.temperature,
    )
    result.frame.to_csv(args.output, index=False)
    receipt_path = (
        Path(args.receipt)
        if args.receipt
        else Path(args.output).with_suffix(".receipt.json")
    )
    receipt_path.write_text(
        json.dumps(result.receipt.to_dict(), ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    print(
        json.dumps(result.receipt.to_dict(), ensure_ascii=False, indent=2, default=str)
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
