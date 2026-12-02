"""Station wind tables from separately encoded U and V GRIB fields.

The module solves a deliberately narrow problem: build a station wind table
from fields that each carry only one wind component, while respecting a
handover list of approved U/V *pairs*.

Two phases are kept strictly apart:

``WindPlanner.plan()``
    Uses only field headers, the approved pair list, the station roster and
    the missing-value bitmaps.  It never touches ``field["values"]``.  The
    result is a coverage plan that maximises the number of stations with
    evidence, then minimises the number of distinct source fields that have
    to be decoded.

``WindPlanner.read(plan)``
    Decodes exactly the source fields in the plan, once per distinct source
    id, and reads the two raw values needed by each station.  A U or V value
    is only ever taken from a pair of components that both come from the same
    approved pair.

Bitmaps are stored as sorted, inclusive runs of *storage sequence* numbers.
No full two-dimensional array is materialised for either a bitmap or a
potential pair: station positions are mapped to their raw storage offset and
bitmap membership is a binary search over the runs.
"""

from __future__ import annotations

import bisect
import dataclasses
import math
import typing as T

import numpy as np

from .messages import MISSING_VAUE_INDICATOR


class WindTableError(ValueError):
    """Base error for invalid station wind inputs."""


class WindGridError(WindTableError):
    """A station or a field does not fit the declared regular grid."""


# ---------------------------------------------------------------------------
# Missing-value bitmaps
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class MissingBitmap:
    """Missing positions of one original field, as inclusive storage runs."""

    source_id: str
    runs: T.Tuple[T.Tuple[int, int], ...] = ()
    complete: bool = True
    origin: str = ""

    def __post_init__(self) -> None:
        cleaned: T.List[T.Tuple[int, int]] = []
        for start, stop in sorted(self.runs):
            start, stop = int(start), int(stop)
            if start < 0 or stop < start:
                raise WindTableError(
                    f"invalid missing run ({start}, {stop}) for {self.source_id!r}"
                )
            if cleaned and start <= cleaned[-1][1] + 1:
                cleaned[-1] = (cleaned[-1][0], max(cleaned[-1][1], stop))
            else:
                cleaned.append((start, stop))
        object.__setattr__(self, "runs", tuple(cleaned))
        object.__setattr__(self, "_starts", tuple(r[0] for r in cleaned))

    @classmethod
    def from_compact(cls, source_id: str, text: str) -> "MissingBitmap":
        """Parse ``"0-3,8,10-12"`` (inclusive runs) into a bitmap."""
        runs = []
        for token in text.replace(" ", "").split(","):
            if not token:
                continue
            first, sep, last = token.partition("-")
            start = int(first)
            stop = int(last) if sep else start
            runs.append((start, stop))
        return cls(source_id=source_id, runs=tuple(runs))

    def is_missing(self, sequence: int) -> bool:
        i = bisect.bisect_right(getattr(self, "_starts"), int(sequence)) - 1
        if i < 0:
            return False
        return self.runs[i][0] <= sequence <= self.runs[i][1]

    def asserts_present(self, sequence: int) -> bool:
        """A complete bitmap claims every position outside its runs is present.

        A partial bitmap only contributes its missing runs and says nothing
        about the rest, so several partial bitmaps can be summed without
        inventing contradictions.
        """
        return self.complete and not self.is_missing(sequence)

    def to_compact(self) -> str:
        return ",".join(f"{a}-{b}" if a != b else str(a) for a, b in self.runs)

    def union(self, other: "MissingBitmap") -> "MissingBitmap":
        if self.source_id != other.source_id:
            raise WindTableError(
                f"cannot union bitmaps of {self.source_id!r} and {other.source_id!r}"
            )
        origin = " + ".join(x for x in (self.origin, other.origin) if x)
        return MissingBitmap(self.source_id, self.runs + other.runs, origin=origin)

    def intersect(self, other: "MissingBitmap") -> "MissingBitmap":
        if self.source_id != other.source_id:
            raise WindTableError(
                f"cannot intersect bitmaps of {self.source_id!r} and {other.source_id!r}"
            )
        runs = []
        i = j = 0
        while i < len(self.runs) and j < len(other.runs):
            a0, a1 = self.runs[i]
            b0, b1 = other.runs[j]
            lo, hi = max(a0, b0), min(a1, b1)
            if lo <= hi:
                runs.append((lo, hi))
            if a1 < b1:
                i += 1
            else:
                j += 1
        origin = " & ".join(x for x in (self.origin, other.origin) if x)
        return MissingBitmap(self.source_id, tuple(runs), origin=origin)

    def disagrees_with(self, other: "MissingBitmap") -> bool:
        """True when the two bitmaps claim disjoint states for some position.

        Summing bitmaps of the same *forecast* is allowed and simply unions
        their runs.  Two bitmaps of the same original field that describe
        different sets, however, are contradictory evidence: the union is
        precisely what must not be handed over, because it hides the
        disagreement behind allegedly-missing points.
        """
        if self.source_id != other.source_id:
            raise WindTableError(
                f"cannot compare bitmaps of {self.source_id!r} and {other.source_id!r}"
            )
        return self.runs != other.runs

    def differing_runs(self, other: "MissingBitmap") -> T.Tuple[T.Tuple[int, int], ...]:
        """Inclusive runs where the two bitmaps disagree (symmetric difference)."""
        if self.source_id != other.source_id:
            raise WindTableError(
                f"cannot compare bitmaps of {self.source_id!r} and {other.source_id!r}"
            )
        a_only = self.difference(other)
        b_only = other.difference(self)
        return MissingBitmap(self.source_id, a_only.runs + b_only.runs).runs

    def difference(self, other: "MissingBitmap") -> "MissingBitmap":
        """Runs missing in ``self`` but not in ``other``."""
        if self.source_id != other.source_id:
            raise WindTableError(
                f"cannot subtract bitmaps of {self.source_id!r} and {other.source_id!r}"
            )
        runs = []
        j = 0
        for start, stop in self.runs:
            cursor = start
            while j < len(other.runs) and other.runs[j][1] < cursor:
                j += 1
            k = j
            while k < len(other.runs) and other.runs[k][0] <= stop:
                o_start, o_stop = other.runs[k]
                if o_start > cursor:
                    runs.append((cursor, min(stop, o_start - 1)))
                cursor = max(cursor, o_stop + 1)
                if cursor > stop:
                    break
                k += 1
            if cursor <= stop:
                runs.append((cursor, stop))
        return MissingBitmap(self.source_id, tuple(runs))


# ---------------------------------------------------------------------------
# Grid definition
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class RegularGrid:
    """Regular lat/lon grid including the raw storage order.

    ``longitudes`` and ``latitudes`` are the axis values in *storage order*,
    i.e. the order in which the first row and the rows themselves are laid
    out.  ``j_scans_positively`` is already folded into the latitude order.
    A field with ``alternative_row_scanning`` stores every second row in the
    opposite direction, which :meth:`storage_sequence` undoes.
    """

    lon_start: float
    lon_step: float
    nx: int
    lat_start: float
    lat_step: float
    ny: int
    alternative_row_scanning: bool = False
    j_points_are_consecutive: bool = False

    def __post_init__(self) -> None:
        if self.nx <= 0 or self.ny <= 0:
            raise WindGridError("grid must have at least one longitude and latitude")
        if self.nx > 1 and self.lon_step == 0:
            raise WindGridError("longitude step must be non-zero for a multi-column grid")
        if self.ny > 1 and self.lat_step == 0:
            raise WindGridError("latitude step must be non-zero for a multi-row grid")

    @property
    def shape(self) -> T.Tuple[int, int]:
        return self.ny, self.nx

    @property
    def longitudes(self) -> T.Tuple[float, ...]:
        """Axis values in storage order, generated on demand."""
        return tuple((self.lon_start + k * self.lon_step) % 360.0 for k in range(self.nx))

    @property
    def latitudes(self) -> T.Tuple[float, ...]:
        """Axis values in storage order, generated on demand."""
        return tuple(self.lat_start + k * self.lat_step for k in range(self.ny))

    def _axis_index(
        self, target: float, start: float, step: float, size: int, name: str
    ) -> int:
        if size == 1:
            if abs(target - start) > 1e-6:
                raise WindGridError(f"{name}={target!r} is not on the regular grid")
            return 0
        if name == "longitude":
            delta = (target - start + 180.0) % 360.0 - 180.0
        else:
            delta = target - start
        k = int(round(delta / step))
        if k < 0 or k >= size:
            raise WindGridError(f"{name}={target!r} is not on the regular grid")
        if abs(delta - k * step) > abs(step) * 0.5 + 1e-6:
            raise WindGridError(f"{name}={target!r} is not on the regular grid")
        return k

    def logical_position(self, latitude: float, longitude: float) -> T.Tuple[int, int]:
        """Return the ``(row, column)`` position in the stored grid."""
        row = self._axis_index(latitude, self.lat_start, self.lat_step, self.ny, "latitude")
        column = self._axis_index(
            longitude, self.lon_start, self.lon_step, self.nx, "longitude"
        )
        return row, column

    def storage_sequence(self, row: int, column: int) -> int:
        """Map a stored logical position to the raw 0-based sequence number."""
        physical_column = column
        if self.alternative_row_scanning and row % 2 == 1:
            physical_column = self.nx - 1 - column
        if self.j_points_are_consecutive:
            return physical_column * self.ny + row
        return row * self.nx + physical_column

    def raw_position(self, latitude: float, longitude: float) -> T.Tuple[int, int]:
        """Return the raw storage ``(row, column)`` for a station."""
        row, column = self.logical_position(latitude, longitude)
        if self.alternative_row_scanning and row % 2:
            physical_column = self.nx - 1 - column
        else:
            physical_column = column
        if self.j_points_are_consecutive:
            return physical_column, row
        return row, physical_column

    def storage_sequence_of(self, latitude: float, longitude: float) -> int:
        return self.storage_sequence(*self.logical_position(latitude, longitude))

    @classmethod
    def from_header(cls, header: T.Mapping[str, T.Any]) -> "RegularGrid":
        nx = int(header["Nx"])
        ny = int(header["Ny"])
        first_lon = float(header["longitudeOfFirstGridPointInDegrees"])
        last_lon = float(header["longitudeOfLastGridPointInDegrees"])
        first_lat = float(header["latitudeOfFirstGridPointInDegrees"])
        last_lat = float(header["latitudeOfLastGridPointInDegrees"])

        if "iDirectionIncrementInDegrees" in header:
            dlon = abs(float(header["iDirectionIncrementInDegrees"]))
        elif nx > 1:
            dlon = abs((last_lon - first_lon + 180.0) % 360.0 - 180.0) / (nx - 1)
        else:
            dlon = 0.0
        if "jDirectionIncrementInDegrees" in header:
            dlat = abs(float(header["jDirectionIncrementInDegrees"]))
        elif ny > 1:
            dlat = abs(last_lat - first_lat) / (ny - 1)
        else:
            dlat = 0.0

        i_negative = bool(header.get("iScansNegatively", False))
        j_positive = bool(header.get("jScansPositively", False))
        return cls(
            lon_start=first_lon % 360.0,
            lon_step=-dlon if i_negative else dlon,
            nx=nx,
            lat_start=first_lat,
            lat_step=dlat if j_positive else -dlat,
            ny=ny,
            alternative_row_scanning=bool(header.get("alternativeRowScanning", False)),
            j_points_are_consecutive=bool(header.get("jPointsAreConsecutive", False)),
        )

    @classmethod
    def from_axes(
        cls,
        longitudes: T.Sequence[float],
        latitudes: T.Sequence[float],
        *,
        alternative_row_scanning: bool = False,
        j_points_are_consecutive: bool = False,
    ) -> "RegularGrid":
        """Build a compact grid from explicit axis values in storage order."""
        lons = tuple(float(x) for x in longitudes)
        lats = tuple(float(x) for x in latitudes)
        if not lons or not lats:
            raise WindGridError("grid must have at least one longitude and latitude")
        if len(lons) > 1:
            lon_step = (lons[1] - lons[0] + 180.0) % 360.0 - 180.0
        else:
            lon_step = 0.0
        lat_step = (lats[1] - lats[0]) if len(lats) > 1 else 0.0
        return cls(
            lon_start=lons[0],
            lon_step=lon_step,
            nx=len(lons),
            lat_start=lats[0],
            lat_step=lat_step,
            ny=len(lats),
            alternative_row_scanning=alternative_row_scanning,
            j_points_are_consecutive=j_points_are_consecutive,
        )


# ---------------------------------------------------------------------------
# Inputs: sources, stations, approved pairs and handover evidence
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class SourceField:
    """One original field, identified by the handover source id."""

    source_id: str
    component: str
    field: T.Any
    role: str = "paired"

    def __post_init__(self) -> None:
        comp = self.component.upper()
        if comp not in ("U", "V"):
            raise WindTableError(f"component must be U or V, got {self.component!r}")
        object.__setattr__(self, "component", comp)

    @property
    def header(self) -> T.Mapping[str, T.Any]:
        return self.field

    @classmethod
    def from_index(
        cls,
        index: T.Any,
        field_id: T.Any,
        component: str,
        source_id: T.Optional[str] = None,
        role: str = "paired",
    ) -> "SourceField":
        """Look a field up through an ``abc.Index``-compatible entry point.

        This keeps the station-wind code on the very same ``Field``/``Index``
        path used by the rest of cfgrib, so a test double that records
        ``field["values"]`` access observes exactly the fields that were
        decoded here.
        """
        if hasattr(index, "get_field"):
            field = index.get_field(field_id)
        else:
            field = index[field_id]
        if source_id is None:
            source_id = str(field_id)
        return cls(source_id=source_id, component=component, field=field, role=role)

    @property
    def grid(self) -> RegularGrid:
        return RegularGrid.from_header(self.header)


@dataclasses.dataclass(frozen=True)
class Station:
    index: int
    name: str
    latitude: float
    longitude: float
    priority: T.Tuple[str, ...] = ()

    def preferred_rank(self, pair_id: str) -> int:
        try:
            return self.priority.index(pair_id)
        except ValueError:
            return len(self.priority)


@dataclasses.dataclass(frozen=True)
class ApprovedPair:
    pair_id: str
    u_id: str
    v_id: str


@dataclasses.dataclass(frozen=True)
class ComponentValue:
    source_id: str
    sequence: int
    raw_value: T.Any


@dataclasses.dataclass(frozen=True)
class StationRecord:
    station: Station
    pair_id: T.Optional[str] = None
    u_id: T.Optional[str] = None
    v_id: T.Optional[str] = None
    u_sequence: T.Optional[int] = None
    v_sequence: T.Optional[int] = None
    u_raw: T.Any = None
    v_raw: T.Any = None
    reason: str = ""

    @property
    def complete(self) -> bool:
        return (
            self.pair_id is not None
            and self.u_raw is not None
            and self.v_raw is not None
            and not self.reason
        )

    @property
    def u(self) -> T.Optional[ComponentValue]:
        if self.u_id is None:
            return None
        return ComponentValue(self.u_id, self.u_sequence, self.u_raw)  # type: ignore[arg-type]

    @property
    def v(self) -> T.Optional[ComponentValue]:
        if self.v_id is None:
            return None
        return ComponentValue(self.v_id, self.v_sequence, self.v_raw)  # type: ignore[arg-type]


@dataclasses.dataclass(frozen=True)
class PairCoverage:
    """What the headers and bitmaps alone say about one approved pair."""

    pair_id: str
    u_id: str
    v_id: str
    usable_stations: T.Tuple[int, ...] = ()
    conflicting_stations: T.Dict[int, str] = dataclasses.field(default_factory=dict)

    @property
    def coverage(self) -> int:
        return len(self.usable_stations)


@dataclasses.dataclass(frozen=True)
class Plan:
    """Result of the header/bitmap-only stage."""

    pairs: T.Tuple[PairCoverage, ...]
    chosen_pairs: T.Tuple[str, ...]
    chosen_sources: T.Tuple[str, ...]
    assignments: T.Dict[int, str]
    covered: T.Tuple[int, ...]
    unobservable: T.Dict[int, str]
    undecodable: T.Dict[str, str] = dataclasses.field(default_factory=dict)
    bitmap_conflicts: T.Dict[str, str] = dataclasses.field(default_factory=dict)

    @property
    def covered_count(self) -> int:
        return len(self.covered)

    @property
    def decode_count(self) -> int:
        return len(self.chosen_sources)

    def summary(self) -> T.Dict[str, T.Any]:
        return {
            "covered": list(self.covered),
            "unobservable": dict(self.unobservable),
            "chosen_pairs": list(self.chosen_pairs),
            "chosen_sources": list(self.chosen_sources),
            "decode_count": self.decode_count,
        }


@dataclasses.dataclass
class WindTable:
    records: T.List[StationRecord]
    plan: Plan
    decoded_sources: T.List[str]
    undecodable: T.Dict[int, str] = dataclasses.field(default_factory=dict)
    bitmap_conflicts: T.Dict[str, str] = dataclasses.field(default_factory=dict)

    @property
    def covered(self) -> T.List[StationRecord]:
        return [r for r in self.records if r.complete]

    @property
    def uncovered(self) -> T.List[StationRecord]:
        return [r for r in self.records if not r.complete]

    def by_name(self, name: str) -> StationRecord:
        for record in self.records:
            if record.station.name == name:
                return record
        raise KeyError(name)

    def provenance(self, name: str) -> T.Dict[str, T.Any]:
        record = self.by_name(name)
        return {
            "station": record.station.name,
            "pair": record.pair_id,
            "u_source": record.u_id,
            "v_source": record.v_id,
            "u_sequence": record.u_sequence,
            "v_sequence": record.v_sequence,
            "u_raw": record.u_raw,
            "v_raw": record.v_raw,
            "complete": record.complete,
            "reason": record.reason,
        }

    def report(self) -> T.Dict[str, T.Any]:
        """Machine-readable coverage report for a handover."""
        return {
            "covered": [r.station.name for r in self.covered],
            "uncovered": {
                r.station.name: self.undecodable.get(r.station.index, r.reason)
                for r in self.uncovered
            },
            "decoded_sources": list(self.decoded_sources),
            "bitmap_conflicts": dict(self.bitmap_conflicts),
            "stations": [self.provenance(r.station.name) for r in self.records],
        }


# ---------------------------------------------------------------------------
# Value access, lazy by construction
# ---------------------------------------------------------------------------


def _decode_values(field: T.Any) -> T.Any:
    return field["values"]


def _is_missing(raw: T.Any, field: T.Any) -> bool:
    if raw is None:
        return True
    if isinstance(raw, (float, np.floating)) and math.isnan(float(raw)):
        return True
    missing = MISSING_VAUE_INDICATOR
    try:
        missing = field["missingValue"]
    except Exception:
        pass
    try:
        return bool(raw == missing)
    except Exception:
        return False


class _DecodedSource:
    """One decoded source, shared by every pair that uses it."""

    def __init__(self, source: SourceField):
        self.source = source
        self.values = np.asarray(_decode_values(source.field)).reshape(-1)

    def raw(self, sequence: int) -> T.Any:
        if sequence < 0 or sequence >= self.values.size:
            raise WindGridError(
                f"sequence {sequence} outside {self.source.source_id!r} "
                f"with {self.values.size} values"
            )
        return self.values[sequence].item()

    def present(self, sequence: int) -> bool:
        return not _is_missing(self.raw(sequence), self.source.field)


# ---------------------------------------------------------------------------
# Planner / reader
# ---------------------------------------------------------------------------


class WindPlanner:
    """Plan station coverage and then decode only the planned sources."""

    def __init__(
        self,
        sources: T.Iterable[SourceField],
        stations: T.Iterable[Station],
        pairs: T.Iterable[ApprovedPair],
        bitmaps: T.Iterable[MissingBitmap] = (),
        *,
        allow_bitmap_sum: bool = True,
    ) -> None:
        self.sources = {s.source_id: s for s in sources}
        self.stations = {s.index: s for s in stations}
        self.pairs = {p.pair_id: p for p in pairs}
        self.allow_bitmap_sum = allow_bitmap_sum
        self.bitmap_list: T.Dict[str, T.List[MissingBitmap]] = {}
        self.bitmaps = self._collect_bitmaps(bitmaps)
        self._validate()

    # -- input validation -------------------------------------------------

    def _collect_bitmaps(self, bitmaps: T.Iterable[MissingBitmap]) -> T.Dict[str, MissingBitmap]:
        merged: T.Dict[str, MissingBitmap] = {}
        for bitmap in bitmaps:
            self.bitmap_list.setdefault(bitmap.source_id, []).append(bitmap)
            if bitmap.source_id in merged:
                if not self.allow_bitmap_sum:
                    raise WindTableError(
                        f"two bitmaps for {bitmap.source_id!r} and bitmap summation is disabled"
                    )
                merged[bitmap.source_id] = merged[bitmap.source_id].union(bitmap)
            else:
                merged[bitmap.source_id] = bitmap
        return merged

    def _validate(self) -> None:
        for pair in self.pairs.values():
            for source_id in (pair.u_id, pair.v_id):
                if source_id not in self.sources:
                    raise WindTableError(
                        f"approved pair {pair.pair_id!r} references unknown source {source_id!r}"
                    )
                comp = self.sources[source_id].component
                expected = "U" if source_id == pair.u_id else "V"
                if comp != expected:
                    raise WindTableError(
                        f"pair {pair.pair_id!r} expects {expected} for {source_id!r}, got {comp}"
                    )
                # The same original field may be shared by several pairs; that is
                # exactly why decoding is keyed by source id and not by pair.
        for source_id in self.bitmaps:
            if source_id not in self.sources:
                raise WindTableError(f"bitmap references unknown source {source_id!r}")

    # -- evidence ---------------------------------------------------------

    def _bitmap_status(self, source_id: str, sequence: int) -> T.Tuple[bool, str]:
        """Return ``(is_missing, reason)`` for one position of one source.

        Several bitmaps for the same original field are allowed only when
        they agree at the position.  If one says missing and another says
        present there is no honest answer: the source reading cannot be
        handed over at that position.
        """
        entries = self.bitmap_list.get(source_id, [])
        if not entries:
            return False, ""
        states = [bitmap.is_missing(sequence) for bitmap in entries]
        if any(states):
            origins = ", ".join(b.origin or "bitmap" for b in entries)
            claimants = [b for b, state in zip(entries, states) if state]
            present = [b for b in entries if b.asserts_present(sequence)]
            if present:
                return False, (
                    f"bitmaps for {source_id!r} disagree at sequence {sequence}: "
                    f"{', '.join(b.origin or 'bitmap' for b in claimants)} say missing while "
                    f"{', '.join(b.origin or 'bitmap' for b in present)} say present; "
                    f"{source_id} cannot be handed over there"
                )
            return True, f"bitmap ({origins}) marks {source_id} missing at sequence {sequence}"
        return False, ""

    def _header_evidence(self, source_id: str, station: Station) -> T.Tuple[bool, str]:
        source = self.sources[source_id]
        try:
            sequence = source.grid.storage_sequence_of(station.latitude, station.longitude)
        except WindGridError as ex:
            return False, str(ex)
        missing, reason = self._bitmap_status(source_id, sequence)
        if missing or reason:
            return False, reason
        return True, ""

    def _pair_coverages(self) -> T.List[PairCoverage]:
        coverages = []
        self._bitmap_conflicts: T.Dict[str, str] = {}
        for pair in self.pairs.values():
            usable: T.List[int] = []
            conflicts: T.Dict[int, str] = {}
            for index, station in sorted(self.stations.items()):
                u_ok, u_reason = self._header_evidence(pair.u_id, station)
                v_ok, v_reason = self._header_evidence(pair.v_id, station)
                if u_ok and v_ok:
                    usable.append(index)
                elif not u_ok or not v_ok:
                    reason = u_reason or v_reason
                    conflicts[index] = reason
                    if "disagree at sequence" in reason:
                        for source_id in (pair.u_id, pair.v_id):
                            seq_reason = self._header_evidence(source_id, station)[1]
                            if "disagree at sequence" in seq_reason:
                                self._bitmap_conflicts[source_id] = seq_reason
            coverages.append(
                PairCoverage(
                    pair_id=pair.pair_id,
                    u_id=pair.u_id,
                    v_id=pair.v_id,
                    usable_stations=tuple(usable),
                    conflicting_stations=conflicts,
                )
            )
        return coverages

    # -- planning ---------------------------------------------------------

    def plan(self, required_pairs: T.Sequence[str] = ()) -> Plan:
        """Maximise covered stations, then minimise distinct decoded fields.

        ``required_pairs`` forces pairs into the selection, which is useful to
        price the handover's greedy first choice.  Forced pairs that add no
        station still count towards the decoded fields.
        """
        missing = [p for p in required_pairs if p not in self.pairs]
        if missing:
            raise WindTableError(f"unknown required pair(s): {missing!r}")
        coverages = self._pair_coverages()
        by_pair = {c.pair_id: c for c in coverages}
        pair_order = [c.pair_id for c in coverages]

        # Stations that no approved pair can serve, even before decoding.
        pickable: T.Dict[int, T.List[str]] = {}
        for index in sorted(self.stations):
            candidates = [p for p in pair_order if index in by_pair[p].usable_stations]
            if candidates:
                pickable[index] = candidates

        best = _search_best(
            pickable=pickable,
            by_pair=by_pair,
            pair_order=pair_order,
            station_priority=self.stations,
            required_pairs=tuple(required_pairs),
        )

        chosen_pairs = tuple(sorted(best.pairs, key=pair_order.index))
        chosen_sources = tuple(
            sorted({sid for p in chosen_pairs for sid in (by_pair[p].u_id, by_pair[p].v_id)})
        )
        assignments = best.assignments
        covered = tuple(sorted(assignments))
        unobservable: T.Dict[int, str] = {}
        for index, station in sorted(self.stations.items()):
            if index in assignments:
                continue
            reasons = []
            for pair_id in pair_order:
                reason = by_pair[pair_id].conflicting_stations.get(index)
                if reason:
                    reasons.append(reason)
            unobservable[index] = (
                "; ".join(sorted(set(reasons)))
                if reasons
                else f"no approved U/V pair covers station {station.name!r}"
            )
        return Plan(
            pairs=tuple(coverages),
            chosen_pairs=chosen_pairs,
            chosen_sources=chosen_sources,
            assignments=assignments,
            covered=covered,
            unobservable=unobservable,
            bitmap_conflicts=dict(getattr(self, "_bitmap_conflicts", {})),
        )

    # -- reading ----------------------------------------------------------

    def read(self, plan: T.Optional[Plan] = None) -> WindTable:
        if plan is None:
            plan = self.plan()
        decoded: T.Dict[str, _DecodedSource] = {}
        # Only the sources named by the plan are ever decoded.  The same
        # source is decoded once even when several chosen pairs share it.
        for source_id in plan.chosen_sources:
            decoded[source_id] = _DecodedSource(self.sources[source_id])
        records: T.List[StationRecord] = []
        contradictions: T.Dict[str, str] = {}

        for index, station in sorted(self.stations.items()):
            pair_id = plan.assignments.get(index)
            if pair_id is None:
                records.append(
                    StationRecord(
                        station=station,
                        reason=plan.unobservable.get(index, "no approved pair"),
                    )
                )
                continue
            pair = self.pairs[pair_id]
            u_seq = self.sources[pair.u_id].grid.storage_sequence_of(
                station.latitude, station.longitude
            )
            v_seq = self.sources[pair.v_id].grid.storage_sequence_of(
                station.latitude, station.longitude
            )
            for source_id in (pair.u_id, pair.v_id):
                if source_id not in decoded:
                    decoded[source_id] = _DecodedSource(self.sources[source_id])
            u = decoded[pair.u_id]
            v = decoded[pair.v_id]
            u_raw, v_raw = u.raw(u_seq), v.raw(v_seq)
            problems: T.Dict[str, str] = {}
            for source_id, sequence, decoded_present in (
                (pair.u_id, u_seq, u.present(u_seq)),
                (pair.v_id, v_seq, v.present(v_seq)),
            ):
                bitmap_missing, bitmap_reason = self._bitmap_status(source_id, sequence)
                if decoded_present and bitmap_missing:
                    problems[source_id] = (
                        f"bitmap of {source_id!r} marks station {station.name!r} "
                        f"at sequence {sequence} missing, but the decoded raw value is present"
                    )
                elif not decoded_present and not bitmap_missing:
                    problems[source_id] = (
                        f"bitmap of {source_id!r} does not mark station {station.name!r} "
                        f"at sequence {sequence} missing, but the decoded raw value is missing"
                    )
                elif not decoded_present and bitmap_missing and bitmap_reason:
                    # Both agree it is missing; this is a normal no-data station,
                    # not a bitmap contradiction.
                    problems[source_id] = bitmap_reason
            if problems:
                for source_id, reason in problems.items():
                    contradictions[source_id] = reason
                reason = "; ".join(problems.values())
                records.append(
                    StationRecord(
                        station=station,
                        pair_id=pair_id,
                        u_id=pair.u_id,
                        v_id=pair.v_id,
                        u_sequence=u_seq,
                        v_sequence=v_seq,
                        u_raw=u_raw if u.present(u_seq) and pair.u_id not in problems else None,
                        v_raw=v_raw if v.present(v_seq) and pair.v_id not in problems else None,
                        reason=reason,
                    )
                )
                continue
            records.append(
                StationRecord(
                    station=station,
                    pair_id=pair_id,
                    u_id=pair.u_id,
                    v_id=pair.v_id,
                    u_sequence=u_seq,
                    v_sequence=v_seq,
                    u_raw=u_raw,
                    v_raw=v_raw,
                )
            )
        bitmap_conflicts = dict(plan.bitmap_conflicts)
        bitmap_conflicts.update(contradictions)
        return WindTable(
            records=records,
            plan=dataclasses.replace(
                plan, undecodable=contradictions, bitmap_conflicts=bitmap_conflicts
            ),
            decoded_sources=sorted(decoded),
            undecodable=contradictions,
            bitmap_conflicts=bitmap_conflicts,
        )


# ---------------------------------------------------------------------------
# Coverage search
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class _Candidate:
    pairs: T.Tuple[str, ...]
    assignments: T.Dict[int, str]
    coverage: int
    decode_count: int


def _priority_key(
    pair_id: str,
    index: int,
    station_priority: T.Mapping[int, Station],
) -> T.Tuple[int, str]:
    return station_priority[index].preferred_rank(pair_id), pair_id


def _search_best(
    pickable: T.Mapping[int, T.List[str]],
    by_pair: T.Mapping[str, PairCoverage],
    pair_order: T.Sequence[str],
    station_priority: T.Mapping[int, Station],
    required_pairs: T.Sequence[str] = (),
) -> _Candidate:
    """Exhaustive branch and bound over pairs, not over per-pair arrays.

    Each branch stores only the chosen pair ids.  Coverage is unioned on the
    fly and source count is derived from the pair set, so the search stays
    small even when the roster and the missing runs are large.
    """
    pair_sources = {p: {by_pair[p].u_id, by_pair[p].v_id} for p in pair_order}
    pair_cover = {p: set(by_pair[p].usable_stations) for p in pair_order}

    best: T.Optional[_Candidate] = None

    def score(candidate: _Candidate) -> T.Tuple[int, int]:
        return candidate.coverage, -candidate.decode_count

    def visit(position: int, chosen: T.List[str], covered: T.Set[int]) -> None:
        nonlocal best
        if position == len(pair_order):
            full_choice = list(dict.fromkeys([*chosen, *required_pairs]))
            assignments = _assign_by_priority(full_choice, pickable, station_priority)
            candidate = _Candidate(
                pairs=tuple(sorted(set(full_choice), key=pair_order.index)),
                assignments=assignments,
                coverage=len(assignments),
                decode_count=len(set().union(*(pair_sources[p] for p in full_choice)))
                if full_choice
                else 0,
            )
            if best is None or score(candidate) > score(best):
                best = candidate
            return

        pair_id = pair_order[position]
        # Prune when even all remaining pairs cannot beat the incumbent.
        remaining = set().union(*(pair_cover[p] for p in pair_order[position:]))
        if best is not None and len(covered | remaining) < best.coverage:
            return
        visit(position + 1, chosen, covered)
        visit(position + 1, chosen + [pair_id], covered | pair_cover[pair_id])

    if pair_order:
        visit(0, [], set())
    else:
        return _Candidate((), {}, 0, 0)
    assert best is not None
    return best


def _assign_by_priority(
    chosen: T.Sequence[str],
    pickable: T.Mapping[int, T.List[str]],
    station_priority: T.Mapping[int, Station],
) -> T.Dict[int, str]:
    """Assign each station to its preferred selected pair."""
    chosen_set = set(chosen)
    assignments: T.Dict[int, str] = {}
    for index, candidates in pickable.items():
        usable = [p for p in candidates if p in chosen_set]
        if usable:
            assignments[index] = min(
                usable, key=lambda p: _priority_key(p, index, station_priority)
            )
    return assignments


def minimal_sources_for_full_coverage(
    sources: T.Iterable[SourceField],
    stations: T.Iterable[Station],
    pairs: T.Iterable[ApprovedPair],
    bitmaps: T.Iterable[MissingBitmap] = (),
) -> T.List[str]:
    """Convenience helper returning the minimal source set, greedy by station."""
    planner = WindPlanner(sources, stations, pairs, bitmaps)
    return list(planner.plan().chosen_sources)


__all__ = [
    "ApprovedPair",
    "ComponentValue",
    "MissingBitmap",
    "PairCoverage",
    "Plan",
    "RegularGrid",
    "SourceField",
    "Station",
    "StationRecord",
    "WindGridError",
    "WindPlanner",
    "WindTable",
    "WindTableError",
    "minimal_sources_for_full_coverage",
]
