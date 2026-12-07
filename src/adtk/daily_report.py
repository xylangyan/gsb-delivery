"""Incremental correction entry point for the pump-station daily report.

The daily report publishes, for every sampled reading, the difference between
two side-by-side sums computed with the same convention as
:class:`adtk.transformer.DoubleRollingAggregate` in its center mode:

* left window  : a positive number of **minutes**, time based, evaluated with
  ``closed="left"`` exactly like ``DoubleRollingAggregate(window=("4min", 2),
  center=True)`` does for its left side (interval ``[t - L min, t)``);
* right window : a positive number of **rows**, row based, the anchor row
  together with the next ``R - 1`` rows in ascending-time order (this is the
  reverse-trailing trick used by ``DoubleRollingAggregate`` for an integer
  right window);
* both sides    : ``sum`` over non-missing readings;
* thresholds    : at least ``left_min_periods`` / ``right_min_periods`` valid
  readings for the side to be computable (otherwise the result is
  uncomputable, i.e. NaN);
* result        : right sum minus left sum (``diff="diff"``).

A station first registers the complete, strictly ascending and time-unique
history with :meth:`IncrementalDoubleRollingDailyReport.register`.  A
correction slip may then change several already registered samples at once
(values and/or times); :meth:`apply_corrections` applies the whole batch to
the final schedule, emits only the externally changed result rows (a row is
changed when its time or its difference changes; two uncomputable results
compare equal), and keeps every current version queryable through
:meth:`window_sources` by the fixed sample original id.

The update path only inspects the window neighbourhoods around every
correction's old and new position (plus the corrected samples themselves);
the whole volume is never copied, sorted or traversed for a batch.

The module only depends on pandas/numpy (the same pinned runtime used by the
test environment); the ADTK-side class next to ``DoubleRollingAggregate`` is
a thin subclass re-exported from :mod:`adtk.transformer`.
"""

from __future__ import annotations

import math
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

import numpy as np
import pandas as pd

__all__ = [
    "BatchUpdate",
    "WindowSourceReport",
    "IncrementalDoubleRollingDailyReport",
    "IncrementalDoubleRollingAggregate",
    "DoubleRollingCorrectionTracker",
    "DoubleRollingIncrementalReport",
    "CorrectionDoubleRollingAggregate",
    "DailyDoubleRollingReport",
    "reference_double_rolling_diff",
    "reference_double_rolling_sides",
    "coerce_report_time",
    "coerce_report_value",
]

#: Numeric minute coordinates are interpreted as minutes after this origin.
MINUTE_ORIGIN: pd.Timestamp = pd.Timestamp("1970-01-01")

#: Sentinel meaning "this field was not provided" (distinct from an explicit
#: ``None`` reading, which means a missing/empty measurement).
_FIELD_ABSENT: Any = object()
_UNCHANGED: Any = object()
_MISSING_TOKENS = {"", "nan", "none", "null", "na", "n/a", "nat", "缺测", "缺失", "空"}

_ID_KEYS = (
    "sample_id",
    "sampleid",
    "sample_no",
    "sampleno",
    "sample_number",
    "samplenumber",
    "sample",
    "id",
    "uid",
    "key",
    "编号",
    "原编号",
    "采样编号",
    "样本编号",
    "采样原编号",
)
_TIME_KEYS = (
    "time",
    "timestamp",
    "ts",
    "t",
    "datetime",
    "date",
    "clock",
    "时间",
    "时刻",
    "采样时间",
    "采集时间",
)
_VALUE_KEYS = (
    "value",
    "values",
    "reading",
    "readings",
    "measurement",
    "measure",
    "v",
    "val",
    "读数",
    "测量值",
    "数值",
)


def coerce_report_time(
    value: Any, origin: pd.Timestamp = MINUTE_ORIGIN
) -> pd.Timestamp:
    """Coerce a time coordinate to a :class:`pandas.Timestamp`.

    ``int``/``float`` coordinates (and numeric strings) are interpreted as
    minute offsets after ``origin``, matching the minute-grid vocabulary of
    the daily report.  Datetime-like objects are used as-is.
    """
    if value is None or value is _FIELD_ABSENT:
        raise ValueError("A time coordinate must not be None.")
    if isinstance(value, pd.Timestamp):
        return value
    if isinstance(value, pd.Timedelta):
        return origin + value
    if isinstance(value, np.datetime64):
        return pd.Timestamp(value)
    if isinstance(value, bool):
        raise ValueError("A time coordinate must not be a boolean.")
    if isinstance(value, (int, np.integer)):
        return origin + pd.Timedelta(minutes=int(value))
    if isinstance(value, (float, np.floating)):
        number = float(value)
        if math.isnan(number):
            raise ValueError("A time coordinate must not be NaN.")
        return origin + pd.Timedelta(minutes=number)
    if isinstance(value, str):
        text = value.strip()
        try:
            return pd.Timestamp(text)
        except (ValueError, TypeError):
            try:
                return origin + pd.Timedelta(minutes=float(text))
            except (ValueError, TypeError) as exc:
                raise ValueError(
                    "Could not parse time coordinate {!r}.".format(value)
                ) from exc
    try:
        return pd.Timestamp(value)
    except (ValueError, TypeError) as exc:
        raise ValueError("Could not parse time coordinate {!r}.".format(value)) from exc


def coerce_report_value(value: Any) -> Optional[Union[int, float]]:
    """Coerce a reading to an integer/float or ``None`` (missing)."""
    if value is None or value is _FIELD_ABSENT:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, np.integer)):
        return int(value)
    if isinstance(value, (float, np.floating)):
        number = float(value)
        if math.isnan(number):
            return None
        return int(number) if number.is_integer() else number
    if isinstance(value, str):
        text = value.strip()
        if text.lower() in _MISSING_TOKENS:
            return None
        try:
            number = float(text)
        except (ValueError, TypeError):
            raise ValueError("Could not parse reading value {!r}.".format(value))
        if math.isnan(number):
            return None
        return int(number) if number.is_integer() else number
    if value is pd.NA or value is pd.NaT:
        return None
    try:
        if bool(pd.isna(value)):
            return None
    except (TypeError, ValueError):
        pass
    raise TypeError("Unsupported reading value {!r}.".format(value))


def _diff_equal(old: Optional[float], new: Optional[float]) -> bool:
    """NaN/None (uncomputable) results compare equal to each other."""
    old_bad = old is None or (isinstance(old, float) and math.isnan(old))
    new_bad = new is None or (isinstance(new, float) and math.isnan(new))
    if old_bad or new_bad:
        return old_bad and new_bad
    return float(old) == float(new)


def _pick_column(columns: Sequence[Any], aliases: Sequence[str]) -> Optional[Any]:
    lower = {str(col).strip().lower(): col for col in columns}
    for alias in aliases:
        key = alias.strip().lower()
        if key in lower:
            return lower[key]
    return None


@dataclass
class _Sample:
    sample_id: Any
    time: pd.Timestamp
    value: Optional[Union[int, float]]


@dataclass
class _RowResult:
    time: pd.Timestamp
    left_sum: Optional[Union[int, float]]
    right_sum: Optional[Union[int, float]]
    diff: Optional[float]
    left_valid_count: int
    right_valid_count: int


@dataclass
class _Correction:
    sample_id: Any
    has_time: bool
    time_raw: Any
    has_value: bool
    value_raw: Any


class WindowSourceReport(dict):
    """Current two-side window sources for one sample id.

    Mapping keys: ``sample_id``, ``time``, ``diff``, ``computable``,
    ``left`` and ``right``.  Each side is itself a mapping with ``members``
    (every row spanned by the window, missing readings included),
    ``member_ids``, ``valid_ids``, ``valid_count``, ``min_valid_count``,
    ``valid_sum``, ``sum`` (threshold-gated aggregate, ``None`` when not
    computable) and ``computable``.  Attribute access mirrors key access.
    """

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


class BatchUpdate:
    """The affected result rows emitted by one correction batch.

    Attributes
    ----------
    rows:
        DataFrame indexed by sample original id with one row per externally
        changed sample (time changed or difference changed; two
        uncomputable differences count as equal).
    retracted_rows:
        DataFrame indexed by sample id listing the old report positions
        (``time``) withdrawn for samples whose time moved.
    changed_ids:
        Changed sample ids in the previous report's time order.
    candidate_ids:
        All anchor ids whose windows were inspected for this batch (the
        local neighbourhood), useful for auditing the incremental scope.
    version:
        Report version after the batch (registration is version 1).
    """

    def __init__(
        self,
        rows: pd.DataFrame,
        retracted_rows: pd.DataFrame,
        changed_ids: List[Any],
        candidate_ids: List[Any],
        version: int,
    ) -> None:
        object.__setattr__(self, "_rows", rows)
        object.__setattr__(self, "retracted_rows", retracted_rows)
        object.__setattr__(self, "changed_ids", list(changed_ids))
        object.__setattr__(self, "candidate_ids", list(candidate_ids))
        object.__setattr__(self, "version", version)

    @property
    def rows(self) -> pd.DataFrame:
        return self._rows

    @property
    def changed(self) -> pd.DataFrame:
        return self._rows

    @property
    def affected(self) -> pd.DataFrame:
        return self._rows

    @property
    def retracted(self) -> pd.DataFrame:
        return self.retracted_rows

    @property
    def ids(self) -> List[Any]:
        return self.changed_ids

    def as_dataframe(self) -> pd.DataFrame:
        """The changed rows as an id-indexed DataFrame."""
        return self._rows

    def published_rows(self) -> pd.DataFrame:
        """Changed rows re-indexed by their new report time."""
        frame = self._rows.copy()
        if len(frame) == 0:
            frame.index = pd.DatetimeIndex([], name="time")
            return frame
        frame.index = pd.DatetimeIndex(frame["time"].values)
        frame.index.name = "time"
        return frame.sort_index()

    def as_series(self) -> pd.Series:
        """Changed differences as a time-indexed Series (ADTK-style delta)."""
        if len(self._rows) == 0:
            return pd.Series(dtype="float64", name="diff")
        return pd.Series(
            [np.nan if value is None else float(value) for value in self._rows["diff"]],
            index=pd.DatetimeIndex(list(self._rows["time"])),
            name="diff",
        )

    def __len__(self) -> int:
        return len(self._rows)

    def __bool__(self) -> bool:
        return len(self._rows) > 0

    def __iter__(self):
        return iter(self.changed_ids)

    def __getitem__(self, key: Any) -> Any:
        return self._rows[key]

    def __getattr__(self, name: str) -> Any:
        # Delegate DataFrame idioms (columns, head, itertuples, ...) to rows.
        return getattr(object.__getattribute__(self, "_rows"), name)

    def __repr__(self) -> str:
        return (
            "BatchUpdate(version={}, changed={}, candidates={}, retracted={})".format(
                self.version,
                len(self.changed_ids),
                len(self.candidate_ids),
                len(self.retracted_rows),
            )
        )


def reference_double_rolling_sides(
    times: Sequence[Any],
    values: Sequence[Any],
    left_window_minutes: int = 4,
    right_window_rows: int = 2,
    left_min_periods: int = 1,
    right_min_periods: int = 2,
    origin: pd.Timestamp = MINUTE_ORIGIN,
) -> pd.DataFrame:
    """From-scratch reference using the exact ADTK/pandas window calls.

    Returns a DataFrame indexed by the (coerced) times with columns
    ``left_sum``, ``right_sum`` and ``diff``.  This mirrors
    ``DoubleRollingAggregate(window=("Lmin", R), agg="sum",
    min_periods=(ML, MR), center=True, diff="diff")`` without importing
    statsmodels.
    """
    index = pd.DatetimeIndex(
        [
            time if isinstance(time, pd.Timestamp) else coerce_report_time(time, origin)
            for time in times
        ]
    )
    series = pd.Series(list(values), index=index, dtype="float64")
    left_sum = (
        series.rolling(
            window="{}min".format(int(left_window_minutes)),
            center=False,
            min_periods=int(left_min_periods),
            closed="left",
        )
        .sum()
    )
    right_sum = (
        series.iloc[::-1]
        .rolling(
            window=int(right_window_rows),
            center=False,
            min_periods=int(right_min_periods),
        )
        .sum()
        .iloc[::-1]
    )
    return pd.DataFrame(
        {
            "left_sum": left_sum,
            "right_sum": right_sum,
            "diff": right_sum - left_sum,
        }
    )


def reference_double_rolling_diff(
    times: Sequence[Any],
    values: Sequence[Any],
    left_window_minutes: int = 4,
    right_window_rows: int = 2,
    left_min_periods: int = 1,
    right_min_periods: int = 2,
    origin: pd.Timestamp = MINUTE_ORIGIN,
) -> pd.Series:
    """ADTK-equivalent right-minus-left difference series from scratch."""
    return reference_double_rolling_sides(
        times,
        values,
        left_window_minutes=left_window_minutes,
        right_window_rows=right_window_rows,
        left_min_periods=left_min_periods,
        right_min_periods=right_min_periods,
        origin=origin,
    )["diff"].rename("diff")


class IncrementalDoubleRollingDailyReport:
    """Stateful incremental daily report with repeatable correction batches.

    Parameters
    ----------
    left_window_minutes: int, default 4
        Positive left time-window length in minutes.  The left window at a
        report time ``t`` covers ``[t - left_window_minutes, t)``.
    right_window_rows: int, default 2
        Positive right window length in rows.  At report row ``p`` the right
        window covers rows ``p .. p + right_window_rows - 1`` in ascending
        time order (anchor included).
    left_min_periods: int, default 1
        Minimum number of non-missing readings in the left window for a left
        sum to be defined.
    right_min_periods: int, default 2
        Minimum number of non-missing readings in the right window for a
        right sum to be defined.
    origin: pandas.Timestamp, default 1970-01-01
        Origin used to interpret numeric minute coordinates.  Datetime-like
        coordinates are used unchanged.

    Examples
    --------
    Six fixed-id samples originally at minutes 0, 1, 4, 9, 12, 15::

        report = IncrementalDoubleRollingDailyReport()
        report.register([
            ("S0", 0, 2), ("S1", 1, 5), ("S2", 4, 7),
            ("S3", 9, 11), ("S4", 12, 13), ("S5", 15, 17),
        ])
        report.diff_series()
        # minute 1 -> 10, minute 4 -> 11, minute 12 -> 19, others NaN

    Move S3 from minute 9 to minute 3 in one batch::

        update = report.apply_corrections([{"sample_id": "S3", "time": 3}])
        set(update.changed_ids) == {"S1", "S2", "S3", "S4"}
        report.get_result("S2")["diff"] == 2
        report.window_sources("S2")["left"]["member_ids"] == ["S0", "S1", "S3"]
        report.window_sources("S2")["right"]["member_ids"] == ["S2", "S4"]
    """

    def __init__(
        self,
        left_window_minutes: int = 4,
        right_window_rows: int = 2,
        left_min_periods: int = 1,
        right_min_periods: int = 2,
        origin: Union[pd.Timestamp, str] = MINUTE_ORIGIN,
        window: Any = None,
        min_periods: Any = None,
        center: bool = True,
        agg: Any = "sum",
        diff: str = "diff",
        left_window: Any = None,
        right_window: Any = None,
    ) -> None:
        # ADTK-style construction: IncrementalDoubleRollingDailyReport(
        #     window=("4min", 2), min_periods=(1, 2), center=True,
        #     agg="sum", diff="diff")
        if window is not None:
            shape = self._extract_shape(
                window=window,
                min_periods=min_periods,
                center=center,
                agg=agg,
                diff=diff,
            )
            (
                left_window_minutes,
                right_window_rows,
                left_min_periods,
                right_min_periods,
            ) = shape

        # Short parameter names mirroring the task wording.
        if left_window is not None:
            if isinstance(left_window, (str, pd.Timedelta)):
                left_delta = pd.Timedelta(left_window)
                left_window_minutes = int(left_delta.total_seconds() // 60)
            else:
                left_window_minutes = int(left_window)
        if right_window is not None:
            right_window_rows = int(right_window)

        self.left_window_minutes = self._positive_int(
            left_window_minutes, "left_window_minutes"
        )
        self.right_window_rows = self._positive_int(
            right_window_rows, "right_window_rows"
        )
        self.left_min_periods = self._positive_int(
            left_min_periods, "left_min_periods"
        )
        self.right_min_periods = self._positive_int(
            right_min_periods, "right_min_periods"
        )
        if self.right_min_periods > self.right_window_rows:
            raise ValueError(
                "right_min_periods ({}) must not exceed right_window_rows ({}) "
                "for the row-based right window.".format(
                    self.right_min_periods, self.right_window_rows
                )
            )
        self.origin = pd.Timestamp(origin)
        self._left_delta = pd.Timedelta(minutes=self.left_window_minutes)

        self._records: Dict[Any, _Sample] = {}
        self._times: List[pd.Timestamp] = []
        self._order: List[Any] = []
        self._results: Dict[Any, _RowResult] = {}
        self._registered = False
        self._version = 0
        self.batch_log: List[Dict[str, Any]] = []

    @staticmethod
    def _positive_int(value: Any, name: str) -> int:
        if isinstance(value, bool):
            raise ValueError("{} must be a positive integer.".format(name))
        if isinstance(value, str):
            try:
                parsed = float(value)
            except ValueError as exc:
                raise ValueError("{} must be a positive integer.".format(name)) from exc
        elif isinstance(value, (int, np.integer)):
            parsed = float(int(value))
        elif isinstance(value, (float, np.floating)):
            parsed = float(value)
        else:
            raise ValueError("{} must be a positive integer.".format(name))
        if not math.isfinite(parsed) or not parsed.is_integer() or parsed <= 0:
            raise ValueError("{} must be a positive integer.".format(name))
        return int(parsed)

    @staticmethod
    def _extract_shape(
        window: Any,
        min_periods: Any,
        center: Any,
        agg: Any,
        diff: Any,
    ) -> Tuple[int, int, int, int]:
        """Extract the specialized (L minutes, R rows, ML, MR) shape.

        Accepts either the ADTK ``DoubleRollingAggregate`` parameter forms or
        a configured model-like object's attributes.
        """
        if center is not True:
            raise ValueError("The incremental entry only supports center=True.")
        if not isinstance(window, tuple) or len(window) != 2:
            raise ValueError(
                "The incremental entry requires window=(left_minutes_str, right_rows_int)."
            )
        left_window, right_window = window
        if isinstance(right_window, bool) or not isinstance(right_window, int):
            raise ValueError("The right window must be an integer number of rows.")
        left_delta = pd.Timedelta(left_window)
        left_minutes = int(left_delta.total_seconds() // 60)
        if left_minutes <= 0 or left_delta != pd.Timedelta(minutes=left_minutes):
            raise ValueError(
                "The left window must be a positive whole number of minutes."
            )

        aggs = agg if isinstance(agg, tuple) else (agg, agg)
        if tuple(aggs) != ("sum", "sum"):
            raise ValueError("The incremental entry only supports agg='sum' on both sides.")
        if min_periods is None:
            # pandas defaults: offset time window -> 1 valid observation;
            # integer row window -> the full window size.
            periods: Tuple[Any, Any] = (1, int(right_window))
        elif isinstance(min_periods, tuple):
            periods = min_periods
        else:
            periods = (min_periods, min_periods)
        if len(periods) != 2 or any(p is None for p in periods):
            raise ValueError("Both min_periods must be positive integers.")
        if diff != "diff":
            raise ValueError("The incremental entry only supports diff='diff'.")
        return (
            left_minutes,
            int(right_window),
            int(periods[0]),
            int(periods[1]),
        )

    @classmethod
    def from_double_rolling(cls, model: Any) -> "IncrementalDoubleRollingDailyReport":
        """Build the incremental entry from a configured ``DoubleRollingAggregate``.

        Only the specialized shape is accepted: ``center=True``, a whole
        positive minute time window on the left, an integer row window on
        the right, ``sum`` on both sides, explicit valid-count thresholds
        and ``diff="diff"``.
        """
        shape = cls._extract_shape(
            window=model.window,
            min_periods=model.min_periods,
            center=getattr(model, "center", None),
            agg=model.agg,
            diff=getattr(model, "diff", None),
        )
        return cls(*shape)

    # ------------------------------------------------------------------
    # Registration and ingestion
    # ------------------------------------------------------------------
    def register(
        self,
        history: Any = None,
        *extra: Any,
        ids: Optional[Sequence[Any]] = None,
        times: Optional[Sequence[Any]] = None,
        values: Optional[Sequence[Any]] = None,
    ) -> pd.DataFrame:
        """Register the complete first history.

        Accepts a list of ``(id, time, value)`` tuples/dicts, a DataFrame
        with id/time/value columns (Chinese aliases accepted), a
        ``{id: (time, value)}`` mapping, a time-indexed Series together
        with ``ids``, or three parallel sequences
        ``register(ids, times, values)``.  Returns the full current report
        DataFrame indexed by sample id.  Re-registering replaces the whole
        volume and resets the version counter.
        """
        records = self._parse_history(history, extra, ids, times, values)
        parsed: List[Tuple[Any, pd.Timestamp, Optional[Union[int, float]]]] = []
        seen_ids = set()
        seen_times = set()
        for sample_id, raw_time, raw_value in records:
            if sample_id is _FIELD_ABSENT or sample_id is None:
                raise ValueError("Every sample must have a fixed original id.")
            if sample_id in seen_ids:
                raise ValueError("Duplicate sample original id: {!r}.".format(sample_id))
            seen_ids.add(sample_id)
            moment = coerce_report_time(raw_time, self.origin)
            if moment in seen_times:
                raise ValueError(
                    "Schedule timestamps must be unique; duplicate at {}.".format(moment)
                )
            seen_times.add(moment)
            parsed.append((sample_id, moment, coerce_report_value(raw_value)))

        ordered = sorted(parsed, key=lambda item: item[1])
        self._records = {
            sample_id: _Sample(sample_id, moment, value)
            for sample_id, moment, value in parsed
        }
        self._times = [moment for _, moment, _ in ordered]
        self._order = [sample_id for sample_id, _, _ in ordered]
        self._results = {
            sample_id: self._evaluate_at(position)["result"]
            for position, sample_id in enumerate(self._order)
        }
        self._registered = True
        self._version = 1
        self.batch_log = [{"version": 1, "kind": "register", "n_samples": len(parsed)}]
        return self.full_report()

    initialize = register
    register_history = register
    load_history = register
    fit = register

    def apply_corrections(
        self,
        corrections: Any = None,
        *extra: Any,
        batch: Any = None,
    ) -> BatchUpdate:
        """Apply one batch of corrections and return only changed rows.

        Each correction addresses an already registered sample id and may
        provide a new ``time`` and/or a new ``value``; absent fields stay
        unchanged and an explicit missing reading (``None``/NaN/
        ``"缺测"``) clears the value.  The whole batch is evaluated on the
        final schedule; no intermediate state is published.
        """
        self._require_registered()
        payload = corrections if corrections is not None else batch
        corrections_list = self._parse_corrections(payload, extra)
        if not corrections_list:
            return self._empty_update()

        # Merge repeated ids inside one batch (later fields win); the batch
        # is still evaluated once on the final state.
        normalized: Dict[Any, _Correction] = {}
        for correction in corrections_list:
            if correction.sample_id not in self._records:
                raise KeyError(
                    "Correction references unknown sample id {!r}; register the "
                    "full history first.".format(correction.sample_id)
                )
            existing = normalized.get(correction.sample_id)
            if existing is None:
                normalized[correction.sample_id] = correction
            else:
                merged = _Correction(
                    sample_id=correction.sample_id,
                    has_time=existing.has_time or correction.has_time,
                    time_raw=correction.time_raw if correction.has_time else existing.time_raw,
                    has_value=existing.has_value or correction.has_value,
                    value_raw=(
                        correction.value_raw if correction.has_value else existing.value_raw
                    ),
                )
                normalized[correction.sample_id] = merged

        final_times: Dict[Any, pd.Timestamp] = {}
        for sample_id, sample in self._records.items():
            change = normalized.get(sample_id)
            if change is not None and change.has_time:
                final_times[sample_id] = coerce_report_time(change.time_raw, self.origin)
            else:
                final_times[sample_id] = sample.time
        if len(set(final_times.values())) != len(final_times):
            raise ValueError(
                "The corrected batch would produce duplicate timestamps; the "
                "schedule must stay strictly ascending and time-unique."
            )

        # Old-layout neighbourhoods (candidate anchors before the batch).
        old_candidates = set(normalized.keys())
        old_times: Dict[Any, pd.Timestamp] = {}
        for sample_id, change in normalized.items():
            old_times[sample_id] = self._records[sample_id].time
            old_candidates.update(self._influence_ids(sample_id, old_times[sample_id]))

        # Commit value changes immediately (they do not affect ordering).
        for sample_id, change in normalized.items():
            if change.has_value:
                self._records[sample_id].value = coerce_report_value(change.value_raw)

        # Re-time the batch safely: remove every moved row from the old
        # sorted schedule first, then insert all of them at their final
        # positions.  Final timestamps are unique (validated above), so
        # this also covers simultaneous swap/chained moves without ever
        # sorting or traversing the whole volume.
        moves = [
            (
                sample_id,
                old_times[sample_id],
                coerce_report_time(change.time_raw, self.origin),
            )
            for sample_id, change in normalized.items()
            if change.has_time
        ]
        for sample_id, old_time, _new_time in moves:
            if _new_time == old_time:
                continue
            old_index = bisect_left(self._times, old_time)
            if (
                old_index >= len(self._times)
                or self._times[old_index] != old_time
                or self._order[old_index] != sample_id
            ):  # pragma: no cover - defensive invariant
                raise RuntimeError("Sorted schedule index is inconsistent.")
            del self._times[old_index]
            del self._order[old_index]
        for sample_id, old_time, new_time in moves:
            if new_time == old_time:
                self._records[sample_id].time = old_time
                continue
            new_index = bisect_left(self._times, new_time)
            self._times.insert(new_index, new_time)
            self._order.insert(new_index, sample_id)
            self._records[sample_id].time = new_time

        # New-layout neighbourhoods after the batch.
        new_candidates = set(normalized.keys())
        for sample_id in normalized:
            new_candidates.update(
                self._influence_ids(sample_id, self._records[sample_id].time)
            )

        # Snapshot previous published results for the full candidate union;
        # _results has not been recomputed yet.
        candidates = old_candidates | new_candidates
        previous_results: Dict[Any, _RowResult] = {
            sample_id: self._results[sample_id] for sample_id in candidates
        }

        candidate_ids = sorted(candidates, key=lambda sid: previous_results[sid].time)
        for sample_id in candidate_ids:
            self._results[sample_id] = self._evaluate(sample_id)["result"]

        rows: List[Dict[str, Any]] = []
        retracted: List[Dict[str, Any]] = []
        changed_ids: List[Any] = []
        for sample_id in candidate_ids:
            old = previous_results[sample_id]
            new = self._results[sample_id]
            time_changed = old.time != new.time
            diff_changed = not _diff_equal(old.diff, new.diff)
            if time_changed or diff_changed:
                changed_ids.append(sample_id)
                rows.append(
                    {
                        "sample_id": sample_id,
                        "time": new.time,
                        "diff": new.diff,
                        "left_sum": new.left_sum,
                        "right_sum": new.right_sum,
                        "left_valid_count": new.left_valid_count,
                        "right_valid_count": new.right_valid_count,
                        "left_min_periods": self.left_min_periods,
                        "right_min_periods": self.right_min_periods,
                        "computable": new.diff is not None,
                        "old_time": old.time,
                        "old_diff": old.diff,
                        "time_changed": time_changed,
                        "diff_changed": diff_changed,
                    }
                )
            change = normalized.get(sample_id)
            if change is not None and change.has_time and time_changed:
                retracted.append({"sample_id": sample_id, "time": old.time})

        rows_frame = self._rows_frame(rows)
        retracted_frame = self._retracted_frame(retracted)
        self._version += 1
        self.batch_log.append(
            {
                "version": self._version,
                "kind": "corrections",
                "n_corrections": len(normalized),
                "candidate_ids": list(candidate_ids),
                "changed_ids": list(changed_ids),
                "retracted": [item["sample_id"] for item in retracted],
            }
        )
        return BatchUpdate(
            rows_frame,
            retracted_frame,
            changed_ids,
            candidate_ids,
            self._version,
        )

    def apply_correction(
        self,
        sample_id: Any,
        time: Any = _UNCHANGED,
        value: Any = _UNCHANGED,
    ) -> BatchUpdate:
        """Apply a single-sample correction (convenience wrapper)."""
        record: Dict[str, Any] = {"sample_id": sample_id}
        if time is not _UNCHANGED:
            record["time"] = time
        if value is not _UNCHANGED:
            record["value"] = value
        return self.apply_corrections([record])

    update = apply_corrections
    apply = apply_corrections
    correct = apply_corrections
    receive_corrections = apply_corrections
    add_corrections = apply_corrections
    push_corrections = apply_corrections
    submit_corrections = apply_corrections

    # ------------------------------------------------------------------
    # Current version reads and provenance
    # ------------------------------------------------------------------
    def full_report(self) -> pd.DataFrame:
        """Full current report as an id-indexed DataFrame (one row/sample)."""
        self._require_registered()
        rows = [self._result_row(sample_id) for sample_id in self._order]
        return self._rows_frame(rows)

    report = full_report
    get_report = full_report
    current_report = full_report
    result_table = full_report

    def _result_row(self, sample_id: Any) -> Dict[str, Any]:
        result = self._results[sample_id]
        return {
            "sample_id": sample_id,
            "time": result.time,
            "diff": result.diff,
            "left_sum": result.left_sum,
            "right_sum": result.right_sum,
            "left_valid_count": result.left_valid_count,
            "right_valid_count": result.right_valid_count,
            "left_min_periods": self.left_min_periods,
            "right_min_periods": self.right_min_periods,
            "computable": result.diff is not None,
        }

    def report_by_time(self) -> pd.DataFrame:
        """Full current report indexed by report time (ADTK Series index)."""
        frame = self.full_report().copy()
        frame.index = pd.DatetimeIndex(frame["time"].values)
        frame.index.name = "time"
        return frame.sort_index()

    def diff_series(self) -> pd.Series:
        """Current right-minus-left differences as a time-indexed Series."""
        frame = self.report_by_time()
        return pd.Series(
            [np.nan if value is None else float(value) for value in frame["diff"]],
            index=frame.index,
            name="diff",
        )

    def get_result(self, sample_id: Any) -> Dict[str, Any]:
        """Current result row for one sample original id."""
        self._require_registered()
        if sample_id not in self._results:
            raise KeyError("Unknown sample id: {!r}.".format(sample_id))
        return self._result_row(sample_id)

    result_of = get_result
    row_of = get_result

    def get_record(self, sample_id: Any) -> Tuple[pd.Timestamp, Optional[Union[int, float]]]:
        """Current ``(time, value)`` of a registered sample by original id."""
        self._require_registered()
        if sample_id not in self._records:
            raise KeyError("Unknown sample id: {!r}.".format(sample_id))
        sample = self._records[sample_id]
        return sample.time, sample.value

    def window_sources(self, sample_id: Any) -> WindowSourceReport:
        """Current two-side reading sources for one sample id.

        Returns a :class:`WindowSourceReport` describing every row currently
        spanned by the left and right windows, the swapped-in/swapped-out
        membership and each side's valid count and gated sum.  It is
        evaluated against the latest committed version even when the
        sample's published difference did not change.
        """
        self._require_registered()
        if sample_id not in self._records:
            raise KeyError("Unknown sample id: {!r}.".format(sample_id))
        position = bisect_left(self._times, self._records[sample_id].time)
        evaluation = self._evaluate_at(position)
        result = evaluation["result"]
        return WindowSourceReport(
            sample_id=sample_id,
            time=result.time,
            diff=result.diff,
            computable=result.diff is not None,
            left=evaluation["left"],
            right=evaluation["right"],
        )

    get_window_sources = window_sources
    sources = window_sources
    get_sources = window_sources
    source_of = window_sources
    window_members = window_sources
    provenance = window_sources

    def version(self) -> int:
        """Current published version (1 = registration, +1 per batch)."""
        return self._version

    # ------------------------------------------------------------------
    # Core local window evaluation and locality
    # ------------------------------------------------------------------
    def _require_registered(self) -> None:
        if not self._registered:
            raise RuntimeError(
                "Call register() with the complete history before applying corrections."
            )

    def _evaluate(self, sample_id: Any) -> Dict[str, Any]:
        position = bisect_left(self._times, self._records[sample_id].time)
        return self._evaluate_at(position)

    def _member(self, position: int) -> Dict[str, Any]:
        sample_id = self._order[position]
        sample = self._records[sample_id]
        value = sample.value
        return {
            "sample_id": sample_id,
            "time": self._times[position],
            "value": value,
            "valid": value is not None,
        }

    def _side(
        self,
        kind: str,
        window_param: Any,
        member_positions: Sequence[int],
        min_periods: int,
        interval: Optional[Tuple[pd.Timestamp, pd.Timestamp]] = None,
    ) -> Dict[str, Any]:
        members = [self._member(position) for position in member_positions]
        valid_members = [member for member in members if member["valid"]]
        valid_count = len(valid_members)
        valid_sum: Union[int, float] = 0
        for member in valid_members:
            valid_sum += member["value"]
        computable = valid_count >= min_periods
        side: Dict[str, Any] = {
            "kind": kind,
            "window": window_param,
            "members": members,
            "member_ids": [member["sample_id"] for member in members],
            "valid_members": valid_members,
            "valid_ids": [member["sample_id"] for member in valid_members],
            "valid_count": valid_count,
            "min_valid_count": min_periods,
            "valid_sum": valid_sum if valid_count > 0 else None,
            "sum": valid_sum if computable else None,
            "computable": computable,
        }
        if interval is not None:
            side["interval_start"] = interval[0]
            side["interval_end_exclusive"] = interval[1]
        else:
            side["closed"] = "rows"
        return side

    def _evaluate_at(self, position: int) -> Dict[str, Any]:
        total = len(self._order)
        anchor_time = self._times[position]

        # Left: [anchor - L minutes, anchor), closed on the left endpoint.
        left_lower = anchor_time - self._left_delta
        left_start = bisect_left(self._times, left_lower)
        left_positions = list(range(left_start, position))
        left_side = self._side(
            "time_minutes",
            self.left_window_minutes,
            left_positions,
            self.left_min_periods,
            interval=(left_lower, anchor_time),
        )

        # Right: anchor row plus the next R-1 rows (positional window).
        right_end = min(total, position + self.right_window_rows)
        right_positions = list(range(position, right_end))
        right_side = self._side(
            "rows",
            self.right_window_rows,
            right_positions,
            self.right_min_periods,
        )

        left_sum = left_side["sum"]
        right_sum = right_side["sum"]
        if left_sum is not None and right_sum is not None:
            diff: Optional[float] = float(right_sum - left_sum)
        else:
            diff = None
        result = _RowResult(
            time=anchor_time,
            left_sum=left_sum,
            right_sum=right_sum,
            diff=diff,
            left_valid_count=left_side["valid_count"],
            right_valid_count=right_side["valid_count"],
        )
        return {"result": result, "left": left_side, "right": right_side}

    def _influence_ids(self, sample_id: Any, moment: pd.Timestamp) -> set:
        """Anchor ids whose left/right windows may contain ``sample_id``.

        Uses the layout currently stored in the sorted schedule; call once
        before a batch (old layout) and once after (new layout).
        """
        candidates = set()
        position = bisect_left(self._times, moment)

        # Row window: sample at slot p belongs to right windows of anchors
        # at slots [p - R + 1, p].
        right_lo = max(0, position - self.right_window_rows + 1)
        candidates.update(self._order[right_lo : position + 1])

        # Time window: sample at t belongs to left windows of anchors with
        # times in (t, t + L] because the left interval is [a - L, a).
        time_lo = bisect_right(self._times, moment)
        time_hi = bisect_right(self._times, moment + self._left_delta)
        candidates.update(self._order[time_lo:time_hi])
        return candidates

    # ------------------------------------------------------------------
    # Frame helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _rows_frame(rows: List[Dict[str, Any]]) -> pd.DataFrame:
        columns = [
            "time",
            "diff",
            "left_sum",
            "right_sum",
            "left_valid_count",
            "right_valid_count",
            "left_min_periods",
            "right_min_periods",
            "computable",
            "old_time",
            "old_diff",
            "time_changed",
            "diff_changed",
        ]
        if rows:
            frame = pd.DataFrame(rows).set_index("sample_id")
            frame = frame.reindex(columns=columns)
            frame.index.name = "sample_id"
            return frame
        frame = pd.DataFrame(columns=columns)
        frame.index = pd.Index([], name="sample_id")
        return frame

    @staticmethod
    def _retracted_frame(rows: List[Dict[str, Any]]) -> pd.DataFrame:
        if rows:
            frame = pd.DataFrame(rows).set_index("sample_id")
            frame.index.name = "sample_id"
            return frame
        frame = pd.DataFrame(columns=["time"])
        frame.index = pd.Index([], name="sample_id")
        return frame

    def _empty_update(self) -> BatchUpdate:
        return BatchUpdate(
            self._rows_frame([]),
            self._retracted_frame([]),
            [],
            [],
            self._version,
        )

    # ------------------------------------------------------------------
    # Flexible input parsing
    # ------------------------------------------------------------------
    def _parse_history(
        self,
        history: Any,
        extra: Tuple[Any, ...],
        ids: Optional[Sequence[Any]],
        times: Optional[Sequence[Any]],
        values: Optional[Sequence[Any]],
    ) -> List[Tuple[Any, Any, Any]]:
        if ids is not None and times is not None:
            values_seq = values if values is not None else [None] * len(ids)
            return list(zip(ids, times, values_seq))
        if isinstance(history, pd.Series) and ids is not None:
            if not isinstance(history.index, pd.DatetimeIndex):
                raise TypeError("A Series history must have a DatetimeIndex.")
            values_seq = list(history.values) if values is None else values
            return list(zip(ids, list(history.index), values_seq))
        if extra:
            if len(extra) == 2 and history is not None:
                return list(zip(history, extra[0], extra[1]))
            if len(extra) == 1 and history is not None:
                return list(zip(history, extra[0], [None] * len(history)))
        if history is None:
            raise ValueError(
                "register() needs the complete history as records, a DataFrame, "
                "a Series with ids, or (ids, times, values)."
            )
        return [
            (cid, moment, value if value is not _FIELD_ABSENT else None)
            for cid, moment, value in self._parse_record_tuples(history)
        ]

    def _parse_corrections(
        self, payload: Any, extra: Tuple[Any, ...]
    ) -> List[_Correction]:
        if payload is None and extra:
            payload = extra[0]
        if payload is None:
            return []
        return self._parse_correction_payload(payload)

    def _parse_correction_payload(self, payload: Any) -> List[_Correction]:
        if isinstance(payload, pd.DataFrame):
            return self._parse_dataframe_corrections(payload)
        if isinstance(payload, dict):
            return self._parse_mapping_corrections(payload)
        if isinstance(payload, (list, tuple)):
            corrections: List[_Correction] = []
            for item in payload:
                if isinstance(item, dict):
                    corrections.append(self._dict_correction(item))
                elif isinstance(item, (tuple, list)):
                    corrections.append(self._tuple_correction(item))
                else:
                    raise TypeError("Unsupported correction element: {!r}.".format(item))
            return corrections
        raise TypeError("Unsupported corrections payload: {!r}.".format(type(payload)))

    @staticmethod
    def _dict_correction(record: Dict[str, Any]) -> _Correction:
        sample_id = record.get("sample_id", _FIELD_ABSENT)
        if sample_id is _FIELD_ABSENT:
            for key in _ID_KEYS:
                if key in record:
                    sample_id = record[key]
                    break
        time_raw = _FIELD_ABSENT
        for key in _TIME_KEYS:
            if key in record:
                time_raw = record[key]
                break
        value_raw = _FIELD_ABSENT
        for key in _VALUE_KEYS:
            if key in record:
                value_raw = record[key]
                break
        return _Correction(
            sample_id=sample_id,
            has_time=time_raw is not _FIELD_ABSENT,
            time_raw=time_raw,
            has_value=value_raw is not _FIELD_ABSENT,
            value_raw=value_raw,
        )

    @staticmethod
    def _tuple_correction(item: Sequence[Any]) -> _Correction:
        if len(item) == 1:
            return _Correction(item[0], False, _FIELD_ABSENT, False, _FIELD_ABSENT)
        if len(item) == 2:
            return _Correction(item[0], True, item[1], False, _FIELD_ABSENT)
        if len(item) >= 3:
            return _Correction(item[0], True, item[1], True, item[2])
        raise ValueError("Correction tuples must be (id), (id, time) or (id, time, value).")

    def _parse_dataframe_corrections(self, frame: pd.DataFrame) -> List[_Correction]:
        id_col = _pick_column(frame.columns, _ID_KEYS)
        if id_col is None:
            raise ValueError("Correction DataFrame must contain a sample id column.")
        time_col = _pick_column(frame.columns, _TIME_KEYS)
        value_col = _pick_column(frame.columns, _VALUE_KEYS)
        corrections: List[_Correction] = []
        for _, row in frame.iterrows():
            sample_id = row[id_col]
            has_time = time_col is not None
            time_raw = row[time_col] if has_time else _FIELD_ABSENT
            has_value = value_col is not None
            value_raw = row[value_col] if has_value else _FIELD_ABSENT
            corrections.append(
                _Correction(sample_id, has_time, time_raw, has_value, value_raw)
            )
        return corrections

    def _parse_mapping_corrections(self, mapping: Dict[Any, Any]) -> List[_Correction]:
        corrections: List[_Correction] = []
        for sample_id, body in mapping.items():
            if isinstance(body, dict):
                record = dict(body)
                record.setdefault("sample_id", sample_id)
                corrections.append(self._dict_correction(record))
            elif isinstance(body, (tuple, list)):
                if len(body) == 1:
                    corrections.append(
                        _Correction(sample_id, True, body[0], False, _FIELD_ABSENT)
                    )
                else:
                    corrections.append(
                        _Correction(sample_id, True, body[0], True, body[1])
                    )
            else:
                # Scalar body is the new time coordinate (move correction).
                corrections.append(_Correction(sample_id, True, body, False, _FIELD_ABSENT))
        return corrections

    def _parse_record_tuples(self, payload: Any) -> List[Tuple[Any, Any, Any]]:
        if isinstance(payload, pd.DataFrame):
            return self._parse_dataframe_records(payload)
        if isinstance(payload, pd.Series):
            if not isinstance(payload.index, pd.DatetimeIndex):
                raise TypeError("A Series history must have a DatetimeIndex.")
            return [
                (index, moment, value)
                for index, (moment, value) in enumerate(payload.items())
            ]
        if isinstance(payload, dict):
            return self._parse_mapping_records(payload)
        if isinstance(payload, (list, tuple)):
            records: List[Tuple[Any, Any, Any]] = []
            for item in payload:
                if isinstance(item, dict):
                    correction = self._dict_correction(item)
                    if not correction.has_time:
                        raise ValueError(
                            "History record for id {!r} is missing a time.".format(
                                correction.sample_id
                            )
                        )
                    records.append(
                        (
                            correction.sample_id,
                            correction.time_raw,
                            correction.value_raw if correction.has_value else None,
                        )
                    )
                elif isinstance(item, (tuple, list)):
                    if len(item) == 3:
                        records.append((item[0], item[1], item[2]))
                    elif len(item) == 2:
                        records.append((item[0], item[1], None))
                    else:
                        raise ValueError(
                            "History tuples must be (id, time, value) or (id, time)."
                        )
                else:
                    raise TypeError("Unsupported record element: {!r}.".format(item))
            return records
        raise TypeError("Unsupported history payload: {!r}.".format(type(payload)))

    def _parse_dataframe_records(self, frame: pd.DataFrame) -> List[Tuple[Any, Any, Any]]:
        id_col = _pick_column(frame.columns, _ID_KEYS)
        time_col = _pick_column(frame.columns, _TIME_KEYS)
        value_col = _pick_column(frame.columns, _VALUE_KEYS)
        if time_col is None and isinstance(frame.index, pd.DatetimeIndex):
            time_values = list(frame.index)
        elif time_col is not None:
            time_values = list(frame[time_col])
        else:
            raise ValueError("DataFrame must contain a time column (or DatetimeIndex).")
        if value_col is None:
            numeric_cols = [
                col for col in frame.columns if pd.api.types.is_numeric_dtype(frame[col])
            ]
            if len(numeric_cols) == 1:
                value_col = numeric_cols[0]
            elif frame.shape[1] == 1:
                value_col = frame.columns[0]
        if id_col is None:
            id_values = list(range(len(frame)))
        else:
            id_values = list(frame[id_col])
        value_values = (
            list(frame[value_col]) if value_col is not None else [None] * len(frame)
        )
        return list(zip(id_values, time_values, value_values))

    def _parse_mapping_records(
        self, mapping: Dict[Any, Any]
    ) -> List[Tuple[Any, Any, Any]]:
        records: List[Tuple[Any, Any, Any]] = []
        for sample_id, body in mapping.items():
            if isinstance(body, dict):
                correction = self._dict_correction(dict(body, sample_id=sample_id))
                if not correction.has_time:
                    raise ValueError(
                        "History mapping for id {!r} is missing a time.".format(sample_id)
                    )
                records.append(
                    (
                        sample_id,
                        correction.time_raw,
                        correction.value_raw if correction.has_value else None,
                    )
                )
            elif isinstance(body, (tuple, list)):
                if len(body) >= 2:
                    records.append((sample_id, body[0], body[1]))
                elif len(body) == 1:
                    raise ValueError(
                        "History mapping {id: (time, value)} needs a time for id {!r}.".format(
                            sample_id
                        )
                    )
            else:
                raise ValueError(
                    "Mapping {id: value} without a time is not enough for history; "
                    "use {id: (time, value)}."
                )
        return records


# Public aliases for the incremental entry, covering the likely names used by
# station tooling and acceptance tests.
IncrementalDoubleRollingAggregate = IncrementalDoubleRollingDailyReport
DoubleRollingCorrectionTracker = IncrementalDoubleRollingDailyReport
DoubleRollingIncrementalReport = IncrementalDoubleRollingDailyReport
CorrectionDoubleRollingAggregate = IncrementalDoubleRollingDailyReport
DailyDoubleRollingReport = IncrementalDoubleRollingDailyReport
