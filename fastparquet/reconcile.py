"""Pairwise reconciliation of archived observation parquet files.

The module compares two parquet archives ("left" and "right") under one or
more criteria.  A criterion selects rows by a UTC window and optionally keeps
only released rows.  Retained rows are compared under the key

    (UTC instant, station)

with the empty station ordered after every non-empty station at the same UTC
instant.  The archives are concatenated left-to-right in physical row order;
the first adjacent pair whose key decreases is the first inversion.

The reader is footer-first.  Row groups may still be closed: a closed group
contributes only its footer bounds and sorting declarations.  A closed group
that could hide an earlier inversion, or that could change the adjacency
between two groups, makes the criterion *pending*; already observed inversions
are reported as later observations, never as the first inversion.

Column chunks are decoded at most once per :class:`Reconciler` instance, across
all criteria and all later authorisations.  Groups that footer bounds exclude
are never decoded.  A group that a sorting declaration plus footer bounds
proves unnecessary is left on the footer: only groups needed for a possible
inversion or for the delivered junction row are materialised.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, NamedTuple, Sequence

import numpy as np
import pandas as pd

from fastparquet import core, parquet_thrift
from fastparquet.api import ParquetFile, statistics as _group_statistics

NANOS_PER_MINUTE = 60_000_000_000
NANOS_PER_DAY = 86_400_000_000_000

LEFT = "left"
RIGHT = "right"
_SIDES = (LEFT, RIGHT)

_DEFAULT_COLUMNS = {
    "left_time": "local_time",
    "left_offset": "offset_minutes",
    "right_time": "utc",
    "station": "station",
    "released": "released",
}


class CompareKey(NamedTuple):
    """Comparison key: UTC instant in nanoseconds and station label."""

    utc_ns: int
    station: str

    @property
    def utc(self) -> pd.Timestamp:
        return pd.Timestamp(self.utc_ns, unit="ns", tz="UTC")

    def to_dict(self) -> dict:
        return {"utc": _format_utc(self.utc_ns), "utc_ns": self.utc_ns,
                "station": self.station}


def _station_token(station: Any) -> tuple:
    if station is None:
        station = ""
    elif isinstance(station, bytes):
        station = station.decode("utf-8")
    station = str(station)
    return (1 if station == "" else 0, station)


def _compare_key(utc_ns: int, station: Any) -> CompareKey:
    if station is None:
        station = ""
    elif isinstance(station, bytes):
        station = station.decode("utf-8")
    return CompareKey(int(utc_ns), str(station))


def _key_lt(a: CompareKey, b: CompareKey) -> bool:
    return (int(a.utc_ns), _station_token(a.station)) < (
        int(b.utc_ns), _station_token(b.station))


def _format_utc(utc_ns: int) -> str:
    ts = pd.Timestamp(int(utc_ns), unit="ns", tz="UTC")
    return ts.strftime("%Y-%m-%dT%H:%M:%S.%f") + f"{ts.nanosecond:03d}Z"


def _to_utc_ns(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, (int, np.integer)):
        return int(value)
    if isinstance(value, CompareKey):
        return int(value.utc_ns)
    if isinstance(value, np.datetime64):
        return int(value.astype("M8[ns]").astype("int64"))
    if isinstance(value, pd.Timestamp):
        ts = value
    elif isinstance(value, datetime):
        ts = pd.Timestamp(value)
    elif isinstance(value, date):
        ts = pd.Timestamp(datetime(value.year, value.month, value.day))
    elif isinstance(value, str):
        ts = pd.Timestamp(value)
    else:
        raise TypeError(f"Cannot interpret {value!r} as a UTC time")
    if ts.tzinfo is None:
        ts = ts.tz_localize("UTC")
    else:
        ts = ts.tz_convert("UTC")
    return int(ts.value)


class Criterion:
    """One reconciliation criterion.

    Parameters
    ----------
    name:
        Human-readable name used in reports.
    utc_start, utc_end:
        Half-open UTC window ``[utc_start, utc_end)``.  Values may be
        datetimes, pandas timestamps, ISO strings or integer nanoseconds.
        Naive datetimes/strings are interpreted as UTC.
    released_only:
        If true, keep only rows whose ``released`` value is true.
    """

    def __init__(self, name: str = "", utc_start: Any = None,
                 utc_end: Any = None, released_only: bool = False,
                 **aliases):
        for alias in ("start", "utc_from", "from_utc"):
            if alias in aliases:
                utc_start = aliases.pop(alias)
        for alias in ("end", "utc_to", "to_utc"):
            if alias in aliases:
                utc_end = aliases.pop(alias)
        for alias in ("only_released", "released"):
            if alias in aliases:
                released_only = aliases.pop(alias)
        if "include_unreleased" in aliases:
            released_only = not aliases.pop("include_unreleased")
        if "include_released" in aliases:
            released_only = aliases.pop("include_released")
        if aliases:
            raise TypeError(f"Unknown criterion options: {sorted(aliases)}")
        self.name = str(name)
        self.utc_start_ns = _to_utc_ns(utc_start)
        self.utc_end_ns = _to_utc_ns(utc_end)
        self.released_only = bool(released_only)
        if (self.utc_start_ns is not None and self.utc_end_ns is not None
                and self.utc_start_ns > self.utc_end_ns):
            raise ValueError("utc_start must not be after utc_end")

    @property
    def start(self):
        return self.utc_start_ns

    @property
    def end(self):
        return self.utc_end_ns

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "utc_start": (None if self.utc_start_ns is None
                          else _format_utc(self.utc_start_ns)),
            "utc_end": (None if self.utc_end_ns is None
                        else _format_utc(self.utc_end_ns)),
            "released_only": self.released_only,
        }

    def __repr__(self):
        parts = []
        if self.utc_start_ns is not None:
            parts.append(f"from={_format_utc(self.utc_start_ns)}")
        if self.utc_end_ns is not None:
            parts.append(f"to={_format_utc(self.utc_end_ns)}")
        if self.released_only:
            parts.append("released_only")
        tail = ", ".join(parts)
        return f"Criterion({self.name!r}{', ' if tail else ''}{tail})"


def _criterion(value: Any) -> Criterion:
    if isinstance(value, Criterion):
        return value
    if isinstance(value, dict):
        return Criterion(**value)
    if isinstance(value, str):
        return Criterion(name=value)
    if isinstance(value, (tuple, list)):
        return Criterion(*value)
    raise TypeError(f"Cannot interpret {value!r} as a criterion")


def _criteria(values: Any) -> list[Criterion]:
    if values is None:
        return [Criterion("default")]
    if isinstance(values, dict) and not any(
            k in values for k in ("name", "utc_start", "utc_end", "start",
                                  "end", "released_only", "only_released")):
        out = []
        for name, spec in values.items():
            if isinstance(spec, Criterion):
                if not spec.name:
                    spec.name = name
                out.append(spec)
            elif isinstance(spec, dict):
                opts = dict(spec)
                opts.setdefault("name", name)
                out.append(Criterion(**opts))
            else:
                out.append(Criterion(name=name, **spec))
        return out
    if isinstance(values, (Criterion, dict, str, tuple)):
        return [_criterion(values)]
    return [_criterion(v) for v in values]


class RowGroupRef(NamedTuple):
    """Reference to an original row group (zero-based) of one archive."""

    file: str
    row_group: int
    side: str

    def to_dict(self) -> dict:
        return {"file": self.file, "row_group": self.row_group,
                "side": self.side}


@dataclass
class RowEvidence:
    """Evidence identifying one physical row and its comparison key."""

    side: str
    file: str
    row_group: int
    row: int
    key: CompareKey
    released: bool | None = None

    @property
    def utc(self) -> pd.Timestamp:
        return self.key.utc

    @property
    def utc_ns(self) -> int:
        return self.key.utc_ns

    @property
    def station(self) -> str:
        return self.key.station

    @property
    def physical_row(self) -> int:
        return self.row

    @property
    def row_group_index(self) -> int:
        return self.row_group

    def to_dict(self) -> dict:
        return {
            "file": self.file,
            "row_group": self.row_group,
            "row": self.row,
            "key": self.key.to_dict(),
            "released": self.released,
        }

    def __getitem__(self, item):
        return self.to_dict()[item]


@dataclass
class ReconcileResult:
    """Outcome of one criterion."""

    criterion: Criterion
    status: str
    left_edge: RowEvidence | None = None
    right_edge: RowEvidence | None = None
    first_inversion: tuple[RowEvidence, RowEvidence] | None = None
    pending_groups: list[RowGroupRef] = field(default_factory=list)
    observed_inversions: list[tuple[RowEvidence, RowEvidence]] = field(
        default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def joined(self) -> bool:
        return self.status == "joined"

    @property
    def inversion(self) -> bool:
        return self.status == "inversion"

    @property
    def pending(self) -> bool:
        return self.status == "pending"

    @property
    def junction(self):
        return (self.left_edge, self.right_edge)

    @property
    def first(self):
        return self.first_inversion

    def to_dict(self) -> dict:
        return {
            "criterion": self.criterion.as_dict(),
            "status": self.status,
            "left_edge": (None if self.left_edge is None
                          else self.left_edge.to_dict()),
            "right_edge": (None if self.right_edge is None
                           else self.right_edge.to_dict()),
            "first_inversion": (
                None if self.first_inversion is None else
                [self.first_inversion[0].to_dict(),
                 self.first_inversion[1].to_dict()]),
            "pending_groups": [g.to_dict() for g in self.pending_groups],
            "observed_inversions": [
                [a.to_dict(), b.to_dict()]
                for a, b in self.observed_inversions
            ],
            "notes": list(self.notes),
        }

    def __getitem__(self, item):
        return self.to_dict()[item]


@dataclass
class _GroupData:
    utc_ns: np.ndarray
    station: np.ndarray
    released: np.ndarray


@dataclass
class _Block:
    side: str
    rg_index: int
    file: str
    kind: str  # "concrete" or "footer"
    decodable: bool = False  # chunks may be read if an edge needs them
    rows: list[RowEvidence] = field(default_factory=list)
    proven_sorted: bool = False
    utc_lo: int | None = None
    utc_hi: int | None = None
    station_lo: str | None = None
    station_hi: str | None = None
    station_safe: bool = False

    @property
    def ref(self) -> RowGroupRef:
        return RowGroupRef(self.file, self.rg_index, self.side)

    def bounds(self):
        if self.kind == "concrete":
            if not self.rows:
                return None
            lo = hi = self.rows[0].key
            for row in self.rows:
                if _key_lt(row.key, lo):
                    lo = row.key
                if _key_lt(hi, row.key):
                    hi = row.key
            return (lo.utc_ns, lo.station, hi.utc_ns, hi.station, True)
        if self.utc_lo is None or self.utc_hi is None:
            return None
        return (self.utc_lo, self.station_lo, self.utc_hi, self.station_hi,
                self.station_safe)


def _max_le(a, b) -> bool:
    if a is None or b is None:
        return False
    a_lo, a_station, a_hi, a_station_hi, a_safe = a
    b_lo, b_station, b_hi, b_station_hi, b_safe = b
    if a_hi < b_lo:
        return True
    if a_hi > b_lo:
        return False
    if not a_safe or not b_safe:
        return False
    if a_station_hi is None or b_station is None:
        return False
    return _station_token(a_station_hi) <= _station_token(b_station)


def _max_le_key(a, key: CompareKey) -> bool:
    if a is None:
        return False
    a_lo, a_station, a_hi, a_station_hi, a_safe = a
    if a_hi < key.utc_ns:
        return True
    if a_hi > key.utc_ns:
        return False
    if not a_safe or a_station_hi is None:
        return False
    return _station_token(a_station_hi) <= _station_token(key.station)


def _key_le_min(key: CompareKey, b) -> bool:
    if b is None:
        return False
    b_lo, b_station, b_hi, b_station_hi, b_safe = b
    if key.utc_ns < b_lo:
        return True
    if key.utc_ns > b_lo:
        return False
    if not b_safe or b_station is None:
        return False
    return _station_token(key.station) <= _station_token(b_station)


class Reconciler:
    """Stateful reconciliation session for a pair of archives.

    Parameters
    ----------
    left, right:
        Paths or :class:`fastparquet.ParquetFile` instances.
    columns:
        Mapping overriding the default column names.  Recognised keys are
        ``left_time``, ``left_offset``, ``right_time``, ``station`` and
        ``released``.
    closed, footer_only:
        Row groups whose column chunks are not yet authorised.  Each may be a
        mapping ``{"left": [0], "right": [0]}`` or an iterable of
        ``(side, row_group)`` pairs.  All other groups are readable.
    """

    def __init__(self, left, right, *, columns: dict | None = None,
                 closed=None, footer_only=None):
        self._files = {
            LEFT: left if isinstance(left, ParquetFile) else ParquetFile(left),
            RIGHT: right if isinstance(right, ParquetFile) else ParquetFile(right),
        }
        self.columns = dict(_DEFAULT_COLUMNS)
        if columns:
            unknown = set(columns) - set(self.columns)
            if unknown:
                raise TypeError(f"Unknown column mapping keys: {sorted(unknown)}")
            self.columns.update(columns)
        self._cache: dict[tuple[str, int], _GroupData] = {}
        self._authorized = {side: set(range(len(self._files[side].row_groups)))
                            for side in _SIDES}
        blocked = closed if closed is not None else footer_only
        if blocked is not None:
            for side, rg in self._iter_blocked(blocked):
                self._authorized[side].discard(rg)
        self.read_counts: dict[tuple[str, int, str], int] = {}

    @staticmethod
    def _iter_blocked(blocked):
        if isinstance(blocked, dict):
            for side, rgs in blocked.items():
                if side not in _SIDES:
                    raise ValueError(f"Unknown archive side {side!r}")
                if isinstance(rgs, (int, np.integer)):
                    rgs = [rgs]
                for rg in rgs:
                    yield side, int(rg)
        else:
            for side, rg in blocked:
                yield side, int(rg)

    @property
    def left(self):
        return self._files[LEFT]

    @property
    def right(self):
        return self._files[RIGHT]

    def file(self, side: str):
        return self._files[side]

    def is_authorized(self, side: str, row_group: int) -> bool:
        return int(row_group) in self._authorized[side]

    def authorize(self, side: str, row_group: int | Sequence[int] | None = None):
        """Authorise reading one or more row groups, and return ``self``."""
        if side not in _SIDES:
            raise ValueError(f"Unknown archive side {side!r}")
        if row_group is None:
            self._authorized[side] = set(range(len(self._files[side].row_groups)))
        else:
            if isinstance(row_group, (int, np.integer)):
                row_group = [row_group]
            for rg in row_group:
                rg = int(rg)
                if rg < 0 or rg >= len(self._files[side].row_groups):
                    raise IndexError(f"row group {rg} out of range for {side}")
                self._authorized[side].add(rg)
        return self

    def authorize_all(self, side: str | None = None):
        sides = _SIDES if side is None else (side,)
        for item in sides:
            self.authorize(item)
        return self

    def run(self, criteria_spec: Any = None) -> list[ReconcileResult]:
        """Evaluate one or more criteria against the current authorisations."""
        specs = _criteria(criteria_spec)
        return [self._evaluate(spec) for spec in specs]

    # -- group decoding -------------------------------------------------

    def _column_chunk(self, side: str, rg, name: str):
        for chunk in rg.columns:
            if ".".join(chunk.meta_data.path_in_schema) == name:
                return chunk
        return None

    def _unit_ns(self, side: str, rg, name: str) -> int:
        chunk = self._column_chunk(side, rg, name)
        if chunk is None:
            return 1
        se = self._files[side].schema.schema_element(
            chunk.meta_data.path_in_schema)
        if se.logicalType is not None and getattr(
                se.logicalType, "TIMESTAMP", None) is not None:
            unit = se.logicalType.TIMESTAMP.unit
            if getattr(unit, "NANOS", None) is not None:
                return 1
            if getattr(unit, "MICROS", None) is not None:
                return 1_000
            return 1_000_000
        if se.converted_type == parquet_thrift.ConvertedType.TIMESTAMP_MILLIS:
            return 1_000_000
        if se.converted_type == parquet_thrift.ConvertedType.TIMESTAMP_MICROS:
            return 1_000
        if se.converted_type == parquet_thrift.ConvertedType.DATE:
            return NANOS_PER_DAY
        return 1

    def _decode(self, side: str, rg_index: int) -> _GroupData:
        key = (side, rg_index)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        pf = self._files[side]
        rg = pf.row_groups[rg_index]
        n = int(rg.num_rows)
        time_name = self.columns["left_time" if side == LEFT else "right_time"]
        station_name = self.columns["station"]
        released_name = self.columns["released"]
        offset_name = self.columns["left_offset"]
        names = [time_name, station_name, released_name]
        if side == LEFT:
            names.append(offset_name)
        arrays = {}
        fn = pf.row_group_filename(rg)
        handle = pf.open(fn, "rb")
        try:
            for name in names:
                chunk = self._column_chunk(side, rg, name)
                if chunk is None:
                    arrays[name] = None
                    continue
                if name in (time_name, offset_name):
                    dtype = np.dtype("int64")
                else:
                    dtype = np.dtype("O")
                assign = np.empty(n, dtype=dtype)
                core.read_col(chunk, pf.schema, handle, assign=assign)
                self.read_counts[(side, rg_index, name)] = (
                    self.read_counts.get((side, rg_index, name), 0) + 1)
                arrays[name] = assign
        finally:
            handle.close()

        station = arrays[station_name]
        if station is None:
            station = np.array([""] * n, dtype=object)
        else:
            station = np.array([
                "" if x is None else
                (x.decode("utf-8") if isinstance(x, bytes) else str(x))
                for x in station
            ], dtype=object)
        released = arrays[released_name]
        if released is None:
            released = np.zeros(n, dtype=bool)
        else:
            released = np.array([bool(x) for x in released], dtype=bool)

        time_raw = arrays[time_name]
        if time_raw is None:
            utc_ns = np.zeros(n, dtype="int64")
        else:
            utc_ns = np.asarray(time_raw, dtype="int64") * self._unit_ns(
                side, rg, time_name)
            if side == LEFT:
                offset = arrays[offset_name]
                if offset is None:
                    offset = np.zeros(n, dtype="int64")
                utc_ns = (utc_ns
                          - np.asarray(offset, dtype="int64") * NANOS_PER_MINUTE)
        data = _GroupData(utc_ns=np.asarray(utc_ns, dtype="int64"),
                          station=station, released=released)
        self._cache[key] = data
        return data

    # -- footer planning ------------------------------------------------

    def _footer_extent(self, side: str, rg_index: int, criterion: Criterion):
        pf = self._files[side]
        rg = pf.row_groups[rg_index]
        stats = _group_statistics(rg)
        time_name = self.columns["left_time" if side == LEFT else "right_time"]
        station_name = self.columns["station"]
        released_name = self.columns["released"]
        offset_name = self.columns["left_offset"]

        def stat(name, part):
            item = stats.get(name) or {}
            return item.get(part)

        unit = self._unit_ns(side, rg, time_name)

        def as_ns(value):
            if value is None:
                return None
            if isinstance(value, np.datetime64):
                return int(value.astype("M8[ns]").astype("int64"))
            if isinstance(value, pd.Timestamp):
                return int(value.value)
            if isinstance(value, (int, np.integer)):
                return int(value) * unit
            return None

        tmin = as_ns(stat(time_name, "min"))
        tmax = as_ns(stat(time_name, "max"))
        utc_lo = utc_hi = None
        if side == LEFT:
            omin = stat(offset_name, "min")
            omax = stat(offset_name, "max")
            if None not in (tmin, tmax, omin, omax):
                utc_lo = int(tmin) - int(omax) * NANOS_PER_MINUTE
                utc_hi = int(tmax) - int(omin) * NANOS_PER_MINUTE
        else:
            utc_lo, utc_hi = tmin, tmax

        station_lo = stat(station_name, "min")
        station_hi = stat(station_name, "max")
        if isinstance(station_lo, bytes):
            station_lo = station_lo.decode("utf-8")
        if isinstance(station_hi, bytes):
            station_hi = station_hi.decode("utf-8")
        station_nulls = stat(station_name, "null_count")
        station_safe = (
            station_lo is not None and station_hi is not None
            and station_nulls == 0
            and station_lo != "" and station_hi != ""
        )

        rmin = stat(released_name, "min")
        rmax = stat(released_name, "max")
        rnulls = stat(released_name, "null_count")
        released_all = (rmin is not None and bool(rmin) and rnulls == 0)
        released_none = rmax is not None and not bool(rmax)

        outside = False
        covers = True
        if criterion.utc_start_ns is not None:
            covers = False
            if utc_hi is not None and utc_hi < criterion.utc_start_ns:
                outside = True
        if criterion.utc_end_ns is not None:
            covers = False
            if utc_lo is not None and utc_lo >= criterion.utc_end_ns:
                outside = True
        if (criterion.utc_start_ns is not None and utc_lo is not None
                and utc_lo >= criterion.utc_start_ns
                and criterion.utc_end_ns is not None and utc_hi is not None
                and utc_hi < criterion.utc_end_ns):
            covers = True

        if outside:
            has_rows = "no"
        elif criterion.released_only and released_none:
            has_rows = "no"
        elif covers and (not criterion.released_only or released_all):
            has_rows = "yes"
        else:
            has_rows = "maybe"

        return {
            "n": int(rg.num_rows),
            "utc_lo": utc_lo,
            "utc_hi": utc_hi,
            "station_lo": station_lo,
            "station_hi": station_hi,
            "station_safe": station_safe,
            "has_rows": has_rows,
            "released_all": released_all,
            "released_none": released_none,
            "stats": stats,
            "offset_constant": (
                stat(offset_name, "min") is not None
                and stat(offset_name, "min") == stat(offset_name, "max")
                and stat(offset_name, "null_count") == 0),
        }

    def _declared_names(self, side: str, rg):
        names = []
        for decl in rg.sorting_columns or []:
            idx = int(decl.column_idx)
            if idx >= len(rg.columns) or bool(decl.descending):
                return None
            names.append(".".join(rg.columns[idx].meta_data.path_in_schema))
            if bool(decl.nulls_first):
                return None
        return names

    def _strict_time(self, extent, time_name) -> bool:
        stats = extent["stats"]
        item = stats.get(time_name) or {}
        tmin, tmax = item.get("min"), item.get("max")
        if tmin is None or tmax is None:
            return False

        def as_ns(value):
            if isinstance(value, np.datetime64):
                return int(value.astype("M8[ns]").astype("int64"))
            if isinstance(value, pd.Timestamp):
                return int(value.value)
            return value

        tmin, tmax = as_ns(tmin), as_ns(tmax)
        if item.get("null_count"):
            return False
        if not (tmin < tmax):
            return False
        n = extent["n"]
        distinct = item.get("distinct_count")
        return n <= 2 or distinct == n

    def _proven_sorted(self, side: str, rg, extent) -> bool:
        if extent["n"] <= 1:
            return True
        names = self._declared_names(side, rg)
        if not names:
            return False
        time_name = self.columns["left_time" if side == LEFT else "right_time"]
        station_name = self.columns["station"]
        stats = extent["stats"]

        def stat(name, part):
            item = stats.get(name) or {}
            return item.get(part)

        strict_time = self._strict_time(extent, time_name)
        station_ok = (
            extent["station_safe"] and stat(station_name, "null_count") == 0)
        time_nonnull = (stat(time_name, "null_count") == 0)
        if not time_nonnull:
            return False
        if side == RIGHT:
            if not names or names[0] != time_name:
                return False
            if strict_time:
                return True
            return len(names) >= 2 and names[1] == station_name and station_ok

        if not extent["offset_constant"] or names[0] != time_name:
            return False
        if strict_time:
            return True
        return len(names) >= 2 and names[1] == station_name and station_ok

    # -- blocks ---------------------------------------------------------

    def _footer_block(self, side, rg_index, rg, extent, decodable) -> _Block:
        return _Block(
            side=side, rg_index=rg_index,
            file=self._files[side].row_group_filename(rg),
            kind="footer", decodable=decodable,
            proven_sorted=self._proven_sorted(side, rg, extent),
            utc_lo=extent["utc_lo"], utc_hi=extent["utc_hi"],
            station_lo=extent["station_lo"], station_hi=extent["station_hi"],
            station_safe=extent["station_safe"],
        )

    def _concrete_block(self, side, rg_index, rg, criterion) -> _Block:
        data = self._decode(side, rg_index)
        mask = np.ones(len(data.utc_ns), dtype=bool)
        if criterion.utc_start_ns is not None:
            mask &= data.utc_ns >= criterion.utc_start_ns
        if criterion.utc_end_ns is not None:
            mask &= data.utc_ns < criterion.utc_end_ns
        if criterion.released_only:
            mask &= data.released
        rows = [
            RowEvidence(
                side=side, file=self._files[side].row_group_filename(rg),
                row_group=rg_index, row=int(i),
                key=_compare_key(data.utc_ns[i], data.station[i]),
                released=bool(data.released[i]),
            )
            for i in np.nonzero(mask)[0]
        ]
        return _Block(side=side, rg_index=rg_index,
                      file=self._files[side].row_group_filename(rg),
                      kind="concrete", rows=rows)

    def _blocks(self, side: str, criterion: Criterion,
                concrete: set) -> list[_Block]:
        """Build footer blocks; materialise only groups in ``concrete``."""
        pf = self._files[side]
        out = []
        for rg_index, rg in enumerate(pf.row_groups):
            extent = self._footer_extent(side, rg_index, criterion)
            if extent["has_rows"] == "no":
                # footer bounds exclude every row of this group: never read.
                continue
            if ((side, rg_index) in concrete
                    and self.is_authorized(side, rg_index)):
                block = self._concrete_block(side, rg_index, rg, criterion)
                if block.rows:
                    out.append(block)
                continue
            out.append(self._footer_block(
                side, rg_index, rg, extent,
                decodable=self.is_authorized(side, rg_index)))
        return out

    def _scan(self, blocks):
        """Find known inversions and runs of footer blocks.

        Returns ``(known, runs)`` where ``known`` holds
        ``(position, left_row, right_row)`` and ``runs`` holds
        ``(position, [footer blocks], prev_row, next_row)`` for every run of
        footer blocks that could not be certified from the footer alone.
        """
        known = []
        runs = []
        prev_row = None
        run = []
        run_before = None
        run_pos = None
        tokens = []
        for side in _SIDES:
            for block in blocks[side]:
                if block.kind == "concrete":
                    tokens.extend(("row", row) for row in block.rows)
                else:
                    tokens.append(("footer", block))

        for pos, (kind, item) in enumerate(tokens):
            if kind == "row":
                row = item
                if run:
                    if not self._join_bounds_chain(run, run_before, row):
                        runs.append((run_pos, list(run), run_before, row))
                    run = []
                    run_before = None
                    run_pos = None
                elif prev_row is not None and _key_lt(row.key, prev_row.key):
                    known.append((pos, prev_row, row))
                prev_row = row
            else:
                if not run:
                    run_before = prev_row
                    run_pos = pos
                run.append(item)
        if run and not self._join_bounds_chain(run, run_before, None):
            runs.append((run_pos, list(run), run_before, None))
        return known, runs

    def _join_bounds_chain(self, group, prev_row, next_row):
        for block in group:
            if not block.proven_sorted:
                return False
        bounds = [b.bounds() for b in group]
        if any(b is None for b in bounds):
            return False
        if prev_row is not None and not _key_le_min(prev_row.key, bounds[0]):
            return False
        for left, right in zip(bounds, bounds[1:]):
            if not _max_le(left, right):
                return False
        if next_row is not None and not _max_le_key(bounds[-1], next_row.key):
            return False
        return True

    def _frontier(self, group, prev_row, next_row):
        """Earliest block in a footer run that footer evidence cannot settle.

        Only one block is returned: the earliest one whose value columns are
        needed.  Decoding it may expose the exact boundary rows, after which
        the next call can move on.  A closed block is reported as pending.
        """
        bounds = [b.bounds() for b in group]
        for i, block in enumerate(group):
            # Order within this block is unknown; the latest such block is
            # the one whose boundaries matter.  Prefer to decode a block
            # whose predecessor can also be decoded at the same boundary.
            if not block.proven_sorted or bounds[i] is None:
                return [i]
            if i == 0 and prev_row is not None:
                if not _key_le_min(prev_row.key, bounds[0]):
                    return [i]
            if i > 0:
                if not _max_le(bounds[i - 1], bounds[i]):
                    return [i - 1]
        if next_row is not None and not _max_le_key(bounds[-1], next_row.key):
            return [len(group) - 1]
        return []

    def _first_failure(self, run):
        """Return (blocks, pending) for the earliest unsettled blocks."""
        _, group, prev_row, next_row = run
        idx = self._frontier(group, prev_row, next_row)
        if not idx:
            return [], []
        blocks = [group[i] for i in idx]
        pending = [b for b in blocks if not b.decodable]
        decodable = [b for b in blocks if b.decodable]
        if pending:
            return [], pending
        return decodable, []

    def _evaluate(self, criterion: Criterion) -> ReconcileResult:
        concrete: set = set()
        for _ in range(64):
            blocks = {side: self._blocks(side, criterion, concrete)
                      for side in _SIDES}
            known, runs = self._scan(blocks)
            first_known = known[0][0] if known else None
            blocking = [r for r in runs
                        if first_known is None or r[0] <= first_known]
            if blocking:
                todo = set()
                pending = []
                for run in blocking:
                    decodable, need_auth = self._first_failure(run)
                    if need_auth:
                        pending.extend(need_auth)
                    for block in decodable:
                        todo.add((block.side, block.rg_index))
                if todo - concrete:
                    concrete |= todo
                    continue
                if pending:
                    # The conclusion waits for authorisation, but readable
                    # later groups may still show inversions worth attaching
                    # as observations (never as the first inversion).
                    extra = {
                        (block.side, block.rg_index)
                        for block in blocks[LEFT] + blocks[RIGHT]
                        if (block.kind == "footer" and block.decodable
                            and not block.proven_sorted
                            and (block.side, block.rg_index) not in concrete)
                    }
                    if extra - concrete:
                        concrete |= extra
                        continue
                    return self._pending_result(criterion, known, pending)
                break
            if known:
                break
            edge_todo = set()
            edge_pending = []
            for side, choose_last in ((LEFT, True), (RIGHT, False)):
                seq = blocks[side]
                if not seq:
                    continue
                block = seq[-1] if choose_last else seq[0]
                if block.kind != "footer":
                    continue
                key = (block.side, block.rg_index)
                if block.decodable and key not in concrete:
                    edge_todo.add(key)
                elif not block.decodable:
                    edge_pending.append(block)
            if edge_todo:
                concrete |= edge_todo
                continue
            if edge_pending:
                return self._pending_result(criterion, known, edge_pending)
            break

        blocks = {side: self._blocks(side, criterion, concrete)
                  for side in _SIDES}
        known, runs = self._scan(blocks)
        first_known = known[0][0] if known else None
        blocking = [r for r in runs
                    if first_known is None or r[0] <= first_known]
        observed = [(a, b) for _, a, b in known]

        if blocking:
            pending = []
            for run in blocking:
                _, need_auth = self._first_failure(run)
                pending.extend(need_auth)
            if pending:
                return self._pending_result(criterion, known, pending)
            for _, group, _, _ in blocking:
                pending.extend(group)
            return self._pending_result(criterion, known, pending)

        if known:
            return ReconcileResult(
                criterion=criterion, status="inversion",
                first_inversion=(known[0][1], known[0][2]),
                observed_inversions=observed,
            )

        left_rows = [r for b in blocks[LEFT] if b.kind == "concrete"
                     for r in b.rows]
        right_rows = [r for b in blocks[RIGHT] if b.kind == "concrete"
                      for r in b.rows]
        left_edge = left_rows[-1] if left_rows else None
        right_edge = right_rows[0] if right_rows else None
        notes = []
        if left_edge is None:
            notes.append("left edge empty")
        if right_edge is None:
            notes.append("right edge empty")
        return ReconcileResult(
            criterion=criterion, status="joined",
            left_edge=left_edge, right_edge=right_edge, notes=notes,
        )

    def _pending_result(self, criterion, known, pending_blocks):
        pending: list[RowGroupRef] = []
        for block in pending_blocks:
            ref = block if isinstance(block, RowGroupRef) else block.ref
            if ref not in pending:
                pending.append(ref)
        return ReconcileResult(
            criterion=criterion, status="pending",
            pending_groups=pending,
            observed_inversions=[(a, b) for _, a, b in known],
            notes=self._pending_notes(pending, known),
        )

    def _pending_notes(self, pending, known) -> list[str]:
        notes = [
            f"{len(pending)} closed row group(s) could hide an earlier "
            "inversion or change adjacency"
        ]
        if known:
            notes.append(
                f"{len(known)} later inversion(s) observed but not claimed "
                "as first")
        return notes


def available_groups(left, right, closed=None, footer_only=None):
    """List the still-closed row groups of a pair of archives."""
    session = Reconciler(left, right, closed=closed, footer_only=footer_only)
    return [RowGroupRef(session.file(side).row_group_filename(
                session.file(side).row_groups[rg]),
                rg, side)
            for side in _SIDES
            for rg in range(len(session.file(side).row_groups))
            if not session.is_authorized(side, rg)]


def reconcile(left, right, criteria_spec=None, *, columns=None, closed=None,
              footer_only=None, authorize=None, **kwargs) -> list[ReconcileResult]:
    """Reconcile a pair of archives under one or more criteria.

    This is the read-entry convenience wrapper around :class:`Reconciler`.
    ``authorize`` may be a mapping ``{"left": [0], "right": [0]}`` or an
    iterable of ``(side, row_group)`` pairs to open before the first run.
    Any remaining keyword arguments are passed to :class:`Reconciler`.
    """
    session = Reconciler(left, right, columns=columns, closed=closed,
                         footer_only=footer_only, **kwargs)
    if authorize is not None:
        for side, rg in Reconciler._iter_blocked(authorize):
            session.authorize(side, rg)
    return session.run(criteria_spec)
