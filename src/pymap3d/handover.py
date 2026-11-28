"""Master-clock sampled handover between a survey vehicle and an acceptance station.

The functions in this module combine the existing NED, body and ECEF transforms
with piecewise-polynomial pose / probe records and piecewise-linear clock
calibration records.  All input polynomials are expressed in the local seconds
of the recorder that owns them.  Clock segments map those local seconds to the
common master clock.  Sampling is always done at master-clock seconds, and the
reported velocity / acceleration are consequently per master-clock second.

The public entry points are:

* :class:`Polynomial` and the segment / profile containers
* :class:`HandoverBatch`, with ``sample()``, ``ecef()`` and ``body()``
* :func:`handover2ecef`, :func:`handover2body` and a small set of aliases

A profile can be built from Python objects or from ordinary dictionaries.  This
keeps the module usable both from a notebook and from data-loader code that
produces JSON-like records.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import cos, pi, sin
from typing import Any, Iterable, Mapping, Sequence

from .ecef import geodetic2ecef
from .frames import _matmul3, _matvec3, _transpose3
from .ned import ned2ecef_matrix

__all__ = [
    "Polynomial",
    "Poly",
    "ClockSegment",
    "PoseSegment",
    "ProbeSegment",
    "ClockProfile",
    "ClockTrack",
    "ClockFile",
    "ClockCalibration",
    "PoseProfile",
    "PoseTrack",
    "PoseFile",
    "PoseCalibration",
    "ProbeProfile",
    "ProbeTrack",
    "ProbeFile",
    "ProbeRecords",
    "HandoverBatch",
    "Handover",
    "HandoverSession",
    "HandoverTrack",
    "SideSample",
    "HandoverState",
    "handover",
    "handover2ecef",
    "handover2body",
    "handover_ecef",
    "handover_body",
    "handover_sample",
    "sample_handover",
    "probe2ecef",
    "probe2body",
]

_MISSING = object()
_TIME_TOL = 1e-9
_DEFAULT_TOL = 1e-9

_DOC_VEHICLE_POSE = "vehicle_pose"
_DOC_VEHICLE_CLOCK = "vehicle_clock"
_DOC_PROBE = "probe"
_DOC_STATION_POSE = "station_pose"
_DOC_STATION_CLOCK = "station_clock"

_DOC_ALIASES = {
    "vehicle_pose": _DOC_VEHICLE_POSE,
    "vehicle_pose_file": _DOC_VEHICLE_POSE,
    "onboard_pose": _DOC_VEHICLE_POSE,
    "acquisition_pose": _DOC_VEHICLE_POSE,
    "vehicle_clock": _DOC_VEHICLE_CLOCK,
    "vehicle_clock_file": _DOC_VEHICLE_CLOCK,
    "onboard_clock": _DOC_VEHICLE_CLOCK,
    "acquisition_clock": _DOC_VEHICLE_CLOCK,
    "probe": _DOC_PROBE,
    "probe_file": _DOC_PROBE,
    "probe_record": _DOC_PROBE,
    "sensor": _DOC_PROBE,
    "station_pose": _DOC_STATION_POSE,
    "station_pose_file": _DOC_STATION_POSE,
    "acceptance_pose": _DOC_STATION_POSE,
    "station_clock": _DOC_STATION_CLOCK,
    "station_clock_file": _DOC_STATION_CLOCK,
    "acceptance_clock": _DOC_STATION_CLOCK,
}

_FRAME_ALIASES = {
    "ecef": "ecef",
    "earth": "ecef",
    "geocentric": "ecef",
    "地心": "ecef",
    "body": "body",
    "station_body": "body",
    "station": "body",
    "acceptance_body": "body",
    "车体": "body",
    "站端车体": "body",
    "ned": "ned",
    "enu": "enu",
}


def _get(mapping: Mapping, *keys, default=_MISSING):
    for key in keys:
        if key in mapping:
            return mapping[key]
    return default


def _first_not_none(*values):
    for value in values:
        if value is not None:
            return value
    return None


def _normalize_key(key: Any) -> str:
    return str(key).strip().lower().replace("-", "_").replace(" ", "_")


# ---------------------------------------------------------------------------
# Polynomials
# ---------------------------------------------------------------------------


class Polynomial:
    """A scalar polynomial in local seconds.

    ``Polynomial([4, 0.5])`` evaluates to ``4 + 0.5 * x``.  Coefficients may
    also be supplied as a mapping ``{0: 4, 1: 0.5}``.  A scalar is promoted to
    a constant polynomial.
    """

    __slots__ = ("coeffs",)

    def __init__(self, coeffs: Any = 0.0):
        if isinstance(coeffs, Polynomial):
            self.coeffs = tuple(coeffs.coeffs)
            return

        if isinstance(coeffs, Mapping):
            if any(
                key in coeffs for key in ("coeffs", "coefficients", "poly", "values")
            ):
                coeffs = _get(coeffs, "coeffs", "coefficients", "poly", "values")
            else:
                max_order = max((int(key) for key in coeffs), default=-1)
                coeffs = [coeffs.get(i, 0.0) for i in range(max_order + 1)]

        if isinstance(coeffs, (str, bytes)) or not isinstance(coeffs, Iterable):
            coeffs = [coeffs]

        values = [float(value) for value in coeffs]
        while values and values[-1] == 0.0:
            values.pop()
        self.coeffs = tuple(values)

    @property
    def coefficients(self) -> tuple[float, ...]:
        return self.coeffs

    @property
    def order(self) -> int:
        return max(len(self.coeffs) - 1, 0)

    def __call__(self, x: float) -> float:
        result = 0.0
        for coefficient in reversed(self.coeffs):
            result = result * x + coefficient
        return result

    def evaluate(self, x: float) -> float:
        return self(x)

    def derivative(self, order: int = 1) -> "Polynomial":
        if order < 0:
            raise ValueError("derivative order must be non-negative")
        coeffs = list(self.coeffs)
        for _ in range(order):
            if len(coeffs) <= 1:
                return Polynomial(0.0)
            coeffs = [i * coeffs[i] for i in range(1, len(coeffs))]
        return Polynomial(coeffs)

    def __repr__(self) -> str:
        return f"Polynomial({list(self.coeffs)!r})"

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Polynomial) and self.coeffs == other.coeffs


Poly = Polynomial


def _coerce_poly(value: Any) -> Polynomial:
    return value if isinstance(value, Polynomial) else Polynomial(value)


def _coerce_vector3(value: Any) -> tuple[Polynomial, Polynomial, Polynomial]:
    if isinstance(value, Mapping):
        vector = _get(
            value,
            "value",
            "values",
            "components",
            "vector",
            "xyz",
            "ned",
            "body",
            "origin",
            "position",
            "coords",
            "coordinates",
            default=None,
        )
        if vector is not None:
            return _coerce_vector3(vector)
        keysets = (
            ("x", "y", "z"),
            ("n", "e", "d"),
            ("north", "east", "down"),
            ("forward", "right", "down"),
            ("x_body", "y_body", "z_body"),
            (0, 1, 2),
        )
        for keys in keysets:
            if all(key in value for key in keys):
                return tuple(_coerce_poly(value[key]) for key in keys)  # type: ignore[return-value]

    if isinstance(value, Polynomial):
        return (value, Polynomial(0.0), Polynomial(0.0))

    if isinstance(value, (str, bytes)) or not isinstance(value, Iterable):
        raise TypeError("a three-component vector is required")

    values = list(value)
    if len(values) != 3:
        raise ValueError("a three-component vector is required")
    return tuple(_coerce_poly(item) for item in values)  # type: ignore[return-value]


def _coerce_vector_derivs(
    vector: Sequence[Polynomial],
    x: float,
    scale: float = 1.0,
    second: bool = True,
) -> tuple[tuple[float, ...], tuple[float, ...], tuple[float, ...]]:
    values = []
    first = []
    second_values = []
    for component in vector:
        values.append(scale * component(x))
        first.append(scale * component.derivative(1)(x))
        second_values.append(scale * component.derivative(2)(x) if second else 0.0)
    return tuple(values), tuple(first), tuple(second_values)


def _angle_scale(unit: Any, deg: Any = None) -> float:
    if deg is not None:
        return pi / 180.0 if deg else 1.0
    if unit is None:
        return 1.0
    if isinstance(unit, str):
        text = unit.strip().lower()
        if text in {"deg", "degree", "degrees", "d", "度"}:
            return pi / 180.0
        if text in {"rad", "radian", "radians", "r", "弧度"}:
            return 1.0
    if isinstance(unit, (int, float)):
        return float(unit)
    raise ValueError(f"unsupported angle unit: {unit!r}")


def _normalize_angle_unit(unit: Any = None, deg: Any = None) -> str:
    scale = _angle_scale(unit, deg)
    return "deg" if abs(scale - pi / 180.0) < 1e-15 else "rad"


def _segment_angle_scale(segment: "PoseSegment", name: str) -> float:
    base_unit = getattr(segment, "angle_unit", None)
    if base_unit not in (None, "mixed"):
        return _angle_scale(base_unit)
    units = getattr(segment, "angle_units", None) or {}
    unit = units.get(name)
    if unit is None:
        aliases = {
            "yaw": ("heading", "azimuth"),
            "pitch": ("elevation",),
            "roll": ("bank",),
        }
        for alias in aliases.get(name, ()):
            if alias in units:
                unit = units[alias]
                break
    if unit is None:
        unit = getattr(segment, "angle_unit", "rad")
        if unit == "mixed":
            unit = "rad"
    return _angle_scale(unit)


# ---------------------------------------------------------------------------
# Segments
# ---------------------------------------------------------------------------


def _segment_bounds(mapping: Mapping, default: Any = None) -> tuple[Any, Any]:
    start = _get(
        mapping,
        "local_start",
        "local_begin",
        "start",
        "stop_start",
        "t0",
        "u0",
        "begin",
        default=default,
    )
    end = _get(
        mapping,
        "local_end",
        "local_stop",
        "end",
        "stop",
        "t1",
        "u1",
        "finish",
        default=default,
    )
    return start, end


class ClockSegment:
    """A linear local-seconds to master-clock mapping segment.

    ``master = master_start + rate * (local - local_start)``.  If
    ``master_end`` is supplied instead of ``rate``, the rate is inferred from
    the two endpoints.
    """

    __slots__ = (
        "local_start",
        "local_end",
        "master_start",
        "master_end",
        "rate",
        "id",
        "ordinal",
        "tolerances",
    )

    def __init__(self, *args, **kwargs):
        if len(args) == 1 and isinstance(args[0], Mapping):
            mapping = dict(args[0])
        else:
            mapping = dict(kwargs)
            names = ("local_start", "local_end", "master_start", "rate", "id")
            for name, value in zip(names, args):
                mapping[name] = value

        local_range = _get(mapping, "local_range", "range", "coverage", default=None)
        if local_range is not None and len(local_range) == 2:
            mapping.setdefault("local_start", local_range[0])
            mapping.setdefault("local_end", local_range[1])
        self.local_start = float(
            _get(mapping, "local_start", "local_begin", "start", "t0", "u0")
        )
        self.local_end = float(
            _get(mapping, "local_end", "local_stop", "end", "t1", "u1")
        )
        master_range = _get(mapping, "master_range", "master_coverage", default=None)
        if master_range is not None and len(master_range) == 2:
            mapping.setdefault("master_start", master_range[0])
            mapping.setdefault("master_end", master_range[1])
        self.master_start = float(
            _get(mapping, "master_start", "master_begin", "master0", "m0", "t_start")
        )
        self.id = _first_not_none(
            _get(mapping, "id", "segment_id", "number", default=None), None
        )
        self.ordinal = _get(mapping, "ordinal", "index", default=None)
        self.tolerances = _get(
            mapping, "tolerances", "tolerance", "acceptance", default=None
        )

        found_master_end = _get(
            mapping, "master_end", "master_stop", "master1", "m1", default=_MISSING
        )
        found_rate = _get(
            mapping, "rate", "slope", "scale", "clock_rate", default=_MISSING
        )

        if found_master_end is not _MISSING:
            self.master_end = float(found_master_end)
        elif found_rate is not _MISSING:
            rate = float(found_rate)
            self.master_end = self.master_start + rate * (
                self.local_end - self.local_start
            )
        else:
            self.master_end = self.master_start + (self.local_end - self.local_start)

        if found_rate is not _MISSING:
            self.rate = float(found_rate)
        else:
            span = self.local_end - self.local_start
            self.rate = (self.master_end - self.master_start) / span if span else 1.0

    @property
    def master_interval(self) -> tuple[float, float]:
        return (
            min(self.master_start, self.master_end),
            max(self.master_start, self.master_end),
        )

    def master_of(self, local: float) -> float:
        return self.master_start + self.rate * (local - self.local_start)

    def local_of(self, master: float) -> float:
        if self.rate == 0.0:
            raise ZeroDivisionError("clock segment has zero rate")
        return self.local_start + (master - self.master_start) / self.rate

    def covers_master(self, master: float, tol: float = _TIME_TOL) -> bool:
        start, end = self.master_interval
        return start - tol <= master <= end + tol

    def covers_local(self, local: float, tol: float = _TIME_TOL) -> bool:
        start, end = sorted((self.local_start, self.local_end))
        return start - tol <= local <= end + tol

    def __repr__(self) -> str:
        return (
            f"ClockSegment(local_start={self.local_start!r}, local_end={self.local_end!r}, "
            f"master_start={self.master_start!r}, rate={self.rate!r}, id={self.id!r})"
        )


class PoseSegment:
    """Pose of one side over a contiguous interval of that recorder's local seconds."""

    __slots__ = (
        "local_start",
        "local_end",
        "origin",
        "yaw",
        "pitch",
        "roll",
        "angle_unit",
        "angle_units",
        "id",
        "ordinal",
        "tolerances",
    )

    def __init__(self, *args, **kwargs):
        if len(args) == 1 and isinstance(args[0], Mapping):
            mapping = dict(args[0])
        else:
            mapping = dict(kwargs)
            names = ("local_start", "local_end", "origin", "yaw", "pitch", "roll", "id")
            for name, value in zip(names, args):
                mapping[name] = value

        local_range = _get(mapping, "local_range", "range", "coverage", default=None)
        if local_range is not None and len(local_range) == 2:
            mapping.setdefault("local_start", local_range[0])
            mapping.setdefault("local_end", local_range[1])
        self.local_start = float(
            _get(mapping, "local_start", "local_begin", "start", "t0", "u0")
        )
        self.local_end = float(
            _get(mapping, "local_end", "local_stop", "end", "t1", "u1")
        )

        origin = _get(
            mapping,
            "origin",
            "origin_ned",
            "ned",
            "ned_origin",
            "offset",
            "position",
            "translation",
            default=None,
        )
        self.origin = _coerce_vector3(origin if origin is not None else (0.0, 0.0, 0.0))

        self.yaw = _coerce_poly(_get(mapping, "yaw", "heading", "azimuth", default=0.0))
        self.pitch = _coerce_poly(_get(mapping, "pitch", "elevation", default=0.0))
        self.roll = _coerce_poly(_get(mapping, "roll", "bank", default=0.0))

        unit = _get(mapping, "angle_unit", "angle_units", "units", "unit", default=None)
        deg = _get(mapping, "deg", "degrees", default=None)
        if isinstance(unit, Mapping):
            units = {
                _normalize_key(key): _normalize_angle_unit(value)
                for key, value in unit.items()
            }
        else:
            default_unit = _normalize_angle_unit(unit, deg)
            units = {"yaw": default_unit, "pitch": default_unit, "roll": default_unit}
        for name in ("yaw", "pitch", "roll", "heading", "azimuth", "elevation", "bank"):
            value = _get(mapping, f"{name}_unit", default=None)
            if value is not None:
                units[name] = _normalize_angle_unit(value)
        self.angle_units = units
        self.angle_unit = (
            units.get("yaw", units.get("heading", "rad"))
            if len(set(units.values())) == 1
            else "mixed"
        )

        self.id = _first_not_none(
            _get(mapping, "id", "segment_id", "number", default=None), None
        )
        self.ordinal = _get(mapping, "ordinal", "index", default=None)
        self.tolerances = _get(
            mapping, "tolerances", "tolerance", "acceptance", default=None
        )

    def covers(self, local: float, tol: float = _TIME_TOL) -> bool:
        start, end = sorted((self.local_start, self.local_end))
        return start - tol <= local <= end + tol

    def __repr__(self) -> str:
        return (
            f"PoseSegment(local_start={self.local_start!r}, local_end={self.local_end!r}, "
            f"angle_unit={self.angle_unit!r}, id={self.id!r})"
        )


class ProbeSegment:
    """Acquisition-vehicle body coordinates of the sliding probe in local seconds."""

    __slots__ = ("local_start", "local_end", "body", "id", "ordinal", "tolerances")

    def __init__(self, *args, **kwargs):
        if len(args) == 1 and isinstance(args[0], Mapping):
            mapping = dict(args[0])
        else:
            mapping = dict(kwargs)
            names = ("local_start", "local_end", "body", "id")
            for name, value in zip(names, args):
                mapping[name] = value

        local_range = _get(mapping, "local_range", "range", "coverage", default=None)
        if local_range is not None and len(local_range) == 2:
            mapping.setdefault("local_start", local_range[0])
            mapping.setdefault("local_end", local_range[1])
        self.local_start = float(
            _get(mapping, "local_start", "local_begin", "start", "t0", "u0")
        )
        self.local_end = float(
            _get(mapping, "local_end", "local_stop", "end", "t1", "u1")
        )
        body = _get(
            mapping,
            "body",
            "body_position",
            "body_coords",
            "xyz",
            "position",
            "coordinates",
            "coords",
            "probe",
            default=(0.0, 0.0, 0.0),
        )
        self.body = _coerce_vector3(body)
        self.id = _first_not_none(
            _get(mapping, "id", "segment_id", "number", default=None), None
        )
        self.ordinal = _get(mapping, "ordinal", "index", default=None)
        self.tolerances = _get(
            mapping, "tolerances", "tolerance", "acceptance", default=None
        )

    def covers(self, local: float, tol: float = _TIME_TOL) -> bool:
        start, end = sorted((self.local_start, self.local_end))
        return start - tol <= local <= end + tol

    def __repr__(self) -> str:
        return (
            f"ProbeSegment(local_start={self.local_start!r}, local_end={self.local_end!r}, "
            f"id={self.id!r})"
        )


# ---------------------------------------------------------------------------
# Profiles
# ---------------------------------------------------------------------------


def _segment_sequence(value: Any, cls, default_unit: str | None = None):
    if value is None:
        return []
    if isinstance(value, cls):
        return [value]
    if isinstance(value, Mapping):
        value = _get(
            value, "segments", "records", "items", "entries", "data", default=value
        )
        if isinstance(value, Mapping):
            value = [value]
    if isinstance(value, (str, bytes)) or not isinstance(value, Iterable):
        value = [value]

    result = []
    for index, item in enumerate(value):
        if isinstance(item, cls):
            segment = item
        elif isinstance(item, Mapping):
            mapping = dict(item)
            if cls is PoseSegment and default_unit is not None:
                mapping.setdefault("angle_unit", default_unit)
            segment = cls(mapping)
        else:
            segment = cls(item)
        if segment.ordinal is None:
            segment.ordinal = index
        if segment.id is None:
            segment.id = index
        result.append(segment)
    return result


def _coerce_base(base: Any = None, lat0: Any = None, lon0: Any = None, h0: Any = None):
    if base is None and lat0 is not None:
        base = (lat0, lon0, h0)
    if base is None:
        raise ValueError("a geodetic base point (lat0, lon0, h0) is required")
    if isinstance(base, Mapping):
        lat = _get(base, "lat", "lat0", "latitude", default=None)
        lon = _get(base, "lon", "lon0", "longitude", default=None)
        h = _get(base, "h", "h0", "alt", "height", "altitude", default=0.0)
    else:
        values = list(base)
        if len(values) != 3:
            raise ValueError("base must contain latitude, longitude and height")
        lat, lon, h = values
    if lat is None or lon is None:
        raise ValueError("base latitude and longitude are required")
    return (float(lat), float(lon), float(h))


class ClockProfile:
    """A clock calibration profile made of linear local/master segments."""

    __slots__ = ("segments", "name", "tolerances")

    def __init__(self, *args, segments=None, name=None, tolerances=None, **kwargs):
        mapping = None
        if len(args) == 1 and isinstance(args[0], Mapping):
            mapping = dict(args[0])
        elif segments is None and args:
            segments = args if len(args) != 1 else args[0]

        if mapping is not None:
            segments = _get(
                mapping, "segments", "records", "items", "entries", "data", default=None
            )
            name = _get(mapping, "name", "id", "label", default=name)
            tolerances = _get(
                mapping, "tolerances", "tolerance", "acceptance", default=tolerances
            )

        self.segments = _segment_sequence(segments, ClockSegment)
        self.name = name
        self.tolerances = tolerances
        if any(segment.rate == 0.0 for segment in self.segments):
            raise ValueError("clock segments must have non-zero rate")

    def segment_for_master(self, master: float, side: str = "auto"):
        starts = []
        ends = []
        containing = []
        for segment in self.segments:
            start, end = segment.master_interval
            if abs(start - master) <= _TIME_TOL:
                starts.append(segment)
            if abs(end - master) <= _TIME_TOL:
                ends.append(segment)
            if start - _TIME_TOL <= master <= end + _TIME_TOL:
                containing.append(segment)

        if side == "right":
            if starts:
                return starts[0]
            if containing:
                return containing[0]
            return None
        if side == "left":
            if ends:
                return ends[0]
            if containing:
                return containing[0]
            return None

        if starts:
            return starts[0]
        if containing:
            return containing[0]
        if ends:
            return ends[0]
        return None

    def local_of(self, master: float, side: str = "auto"):
        segment = self.segment_for_master(master, side)
        if segment is None:
            return None, None
        return segment.local_of(master), segment

    def __repr__(self) -> str:
        return f"ClockProfile(name={self.name!r}, segments={self.segments!r})"


class PoseProfile:
    """Geodetic base point plus piecewise pose records in local seconds."""

    __slots__ = (
        "base",
        "segments",
        "angle_unit",
        "angle_units",
        "ell",
        "name",
        "tolerances",
        "sequence",
    )

    def __init__(
        self,
        *args,
        segments=None,
        base=None,
        lat0=None,
        lon0=None,
        h0=None,
        angle_unit=None,
        deg=None,
        ell=None,
        name=None,
        tolerances=None,
        sequence="zyx",
        **kwargs,
    ):
        mapping = None
        if len(args) == 1 and isinstance(args[0], Mapping):
            mapping = dict(args[0])
        elif segments is None and args:
            segments = args if len(args) != 1 else args[0]

        if mapping is not None:
            segments = _get(
                mapping,
                "segments",
                "records",
                "items",
                "entries",
                "data",
                "poses",
                "attitudes",
                default=segments,
            )
            base = _get(
                mapping,
                "base",
                "base_point",
                "origin_geodetic",
                "lla0",
                "reference",
                "anchor",
                default=base,
            )
            lat0 = _get(mapping, "lat0", "lat", "latitude", default=lat0)
            lon0 = _get(mapping, "lon0", "lon", "longitude", default=lon0)
            h0 = _get(mapping, "h0", "h", "alt", "height", "altitude", default=h0)
            angle_unit = _get(
                mapping,
                "angle_unit",
                "angle_units",
                "units",
                "unit",
                default=angle_unit,
            )
            deg = _get(mapping, "deg", "degrees", default=deg)
            name = _get(mapping, "name", "id", "label", default=name)
            tolerances = _get(
                mapping, "tolerances", "tolerance", "acceptance", default=tolerances
            )
            sequence = _get(mapping, "sequence", "rotation_sequence", default=sequence)

        if sequence != "zyx":
            raise ValueError("only sequence='zyx' is currently supported")

        self.base = _coerce_base(base, lat0, lon0, h0)
        raw_angle_unit = angle_unit
        if isinstance(angle_unit, Mapping):
            angle_unit = _get(
                angle_unit, "yaw", "heading", "angles", "default", default=None
            )
        self.angle_unit = _normalize_angle_unit(angle_unit, deg)
        self.angle_units = (
            {
                _normalize_key(key): _normalize_angle_unit(value)
                for key, value in raw_angle_unit.items()
            }
            if isinstance(raw_angle_unit, Mapping)
            else {
                "yaw": self.angle_unit,
                "pitch": self.angle_unit,
                "roll": self.angle_unit,
            }
        )
        segment_default = (
            raw_angle_unit if isinstance(raw_angle_unit, Mapping) else self.angle_unit
        )
        self.segments = _segment_sequence(
            segments, PoseSegment, default_unit=segment_default
        )
        self.ell = ell
        self.name = name
        self.tolerances = tolerances
        self.sequence = sequence

        if not self.segments:
            raise ValueError("pose profile requires at least one segment")

    def segment_for_local(self, local: float, side: str = "auto"):
        starts = []
        ends = []
        containing = []
        for segment in self.segments:
            start, end = sorted((segment.local_start, segment.local_end))
            if abs(start - local) <= _TIME_TOL:
                starts.append(segment)
            if abs(end - local) <= _TIME_TOL:
                ends.append(segment)
            if start - _TIME_TOL <= local <= end + _TIME_TOL:
                containing.append(segment)

        if side == "right":
            return starts[0] if starts else (containing[0] if containing else None)
        if side == "left":
            return ends[0] if ends else (containing[0] if containing else None)
        return (
            starts[0]
            if starts
            else (containing[0] if containing else (ends[0] if ends else None))
        )

    def __repr__(self) -> str:
        return f"PoseProfile(base={self.base!r}, angle_unit={self.angle_unit!r}, name={self.name!r})"


class ProbeProfile:
    """Piecewise probe coordinates in the acquisition vehicle body frame."""

    __slots__ = ("segments", "name", "tolerances")

    def __init__(self, *args, segments=None, name=None, tolerances=None, **kwargs):
        mapping = None
        if len(args) == 1 and isinstance(args[0], Mapping):
            mapping = dict(args[0])
        elif segments is None and args:
            segments = args if len(args) != 1 else args[0]

        if mapping is not None:
            segments = _get(
                mapping,
                "segments",
                "records",
                "items",
                "entries",
                "data",
                "probes",
                default=segments,
            )
            name = _get(mapping, "name", "id", "label", default=name)
            tolerances = _get(
                mapping, "tolerances", "tolerance", "acceptance", default=tolerances
            )

        self.segments = _segment_sequence(segments, ProbeSegment)
        self.name = name
        self.tolerances = tolerances
        if not self.segments:
            raise ValueError("probe profile requires at least one segment")

    def segment_for_local(self, local: float, side: str = "auto"):
        starts = []
        ends = []
        containing = []
        for segment in self.segments:
            start, end = sorted((segment.local_start, segment.local_end))
            if abs(start - local) <= _TIME_TOL:
                starts.append(segment)
            if abs(end - local) <= _TIME_TOL:
                ends.append(segment)
            if start - _TIME_TOL <= local <= end + _TIME_TOL:
                containing.append(segment)

        if side == "right":
            return starts[0] if starts else (containing[0] if containing else None)
        if side == "left":
            return ends[0] if ends else (containing[0] if containing else None)
        return (
            starts[0]
            if starts
            else (containing[0] if containing else (ends[0] if ends else None))
        )

    def __repr__(self) -> str:
        return f"ProbeProfile(name={self.name!r}, segments={self.segments!r})"


ClockTrack = ClockProfile
ClockFile = ClockProfile
ClockCalibration = ClockProfile
PoseTrack = PoseProfile
PoseFile = PoseProfile
PoseCalibration = PoseProfile
ProbeTrack = ProbeProfile
ProbeFile = ProbeProfile
ProbeRecords = ProbeProfile


# ---------------------------------------------------------------------------
# Rotation helpers
# ---------------------------------------------------------------------------


def _rot_x(angle: float):
    c, s = cos(angle), sin(angle)
    return ((1.0, 0.0, 0.0), (0.0, c, -s), (0.0, s, c))


def _rot_x1(angle: float):
    c, s = cos(angle), sin(angle)
    return ((0.0, 0.0, 0.0), (0.0, -s, -c), (0.0, c, -s))


def _rot_x2(angle: float):
    c, s = cos(angle), sin(angle)
    return ((0.0, 0.0, 0.0), (0.0, -c, s), (0.0, s, c))


def _rot_y(angle: float):
    c, s = cos(angle), sin(angle)
    return ((c, 0.0, s), (0.0, 1.0, 0.0), (-s, 0.0, c))


def _rot_y1(angle: float):
    c, s = cos(angle), sin(angle)
    return ((-s, 0.0, c), (0.0, 0.0, 0.0), (-c, 0.0, -s))


def _rot_y2(angle: float):
    c, s = cos(angle), sin(angle)
    return ((-c, 0.0, -s), (0.0, 0.0, 0.0), (s, 0.0, -c))


def _rot_z(angle: float):
    c, s = cos(angle), sin(angle)
    return ((c, -s, 0.0), (s, c, 0.0), (0.0, 0.0, 1.0))


def _rot_z1(angle: float):
    c, s = cos(angle), sin(angle)
    return ((-s, -c, 0.0), (c, -s, 0.0), (0.0, 0.0, 0.0))


def _rot_z2(angle: float):
    c, s = cos(angle), sin(angle)
    return ((-c, s, 0.0), (-s, -c, 0.0), (0.0, 0.0, 0.0))


def _rotation_zyx(yaw: float, pitch: float, roll: float):
    return _matmul3(_rot_z(yaw), _matmul3(_rot_y(pitch), _rot_x(roll)))


def _rotation_derivs_zyx(yaw, pitch, roll):
    """Return body-to-NED rotation and its first two local-time derivatives."""
    y0, y1, y2 = yaw
    p0, p1, p2 = pitch
    r0, r1, r2 = roll

    a, a1, a2 = _rot_z(y0), _rot_z1(y0), _rot_z2(y0)
    b, b1, b2 = _rot_y(p0), _rot_y1(p0), _rot_y2(p0)
    c, c1, c2 = _rot_x(r0), _rot_x1(r0), _rot_x2(r0)

    # prime denotes d/d(local seconds).
    ap = tuple(tuple(a1[i][j] * y1 for j in range(3)) for i in range(3))
    app = tuple(
        tuple(a2[i][j] * y1 * y1 + a1[i][j] * y2 for j in range(3)) for i in range(3)
    )
    bp = tuple(tuple(b1[i][j] * p1 for j in range(3)) for i in range(3))
    bpp = tuple(
        tuple(b2[i][j] * p1 * p1 + b1[i][j] * p2 for j in range(3)) for i in range(3)
    )
    cp = tuple(tuple(c1[i][j] * r1 for j in range(3)) for i in range(3))
    cpp = tuple(
        tuple(c2[i][j] * r1 * r1 + c1[i][j] * r2 for j in range(3)) for i in range(3)
    )

    bc = _matmul3(b, c)
    rotation = _matmul3(a, bc)

    first = _add3x3(
        _add3x3(_matmul3(ap, bc), _matmul3(a, _matmul3(bp, c))),
        _matmul3(a, _matmul3(b, cp)),
    )

    second = _add3x3(
        _add3x3(
            _matmul3(app, bc),
            _matmul3(a, _matmul3(bpp, c)),
        ),
        _matmul3(a, _matmul3(b, cpp)),
    )
    second = _add3x3(
        second,
        _add3x3(
            _add3x3(
                _scale3x3(_matmul3(ap, _matmul3(bp, c)), 2.0),
                _scale3x3(_matmul3(ap, _matmul3(b, cp)), 2.0),
            ),
            _scale3x3(_matmul3(a, _matmul3(bp, cp)), 2.0),
        ),
    )
    return rotation, first, second


def _add3x3(a, b):
    return tuple(tuple(a[i][j] + b[i][j] for j in range(3)) for i in range(3))


def _scale3x3(a, factor):
    return tuple(tuple(a[i][j] * factor for j in range(3)) for i in range(3))


def _add3(a, b):
    return tuple(a[i] + b[i] for i in range(3))


def _sub3(a, b):
    return tuple(a[i] - b[i] for i in range(3))


def _scale3(a, factor):
    return tuple(a[i] * factor for i in range(3))


def _combine3(*pairs):
    result = [0.0, 0.0, 0.0]
    for vector, factor in pairs:
        for i in range(3):
            result[i] += vector[i] * factor
    return tuple(result)


# ---------------------------------------------------------------------------
# Side evaluation
# ---------------------------------------------------------------------------


@dataclass
class _RawSide:
    ecef: tuple | None
    ned: tuple | None
    body: tuple | None
    segments: dict
    missing: tuple
    has_vehicle: bool
    has_station: bool


@dataclass
class SideSample:
    """Kinematics and provenance for one temporal side of a handover."""

    position: tuple | None
    velocity: tuple | None
    acceleration: tuple | None
    segments: dict
    missing: tuple = ()
    available: bool = True

    def __getitem__(self, key):
        if isinstance(key, str):
            text = _normalize_key(key)
            if text in {"position", "p", "pos"}:
                return self.position
            if text in {"velocity", "v", "vel"}:
                return self.velocity
            if text in {"acceleration", "a", "acc"}:
                return self.acceleration
            if text in {"segments", "segment", "segment_ids"}:
                return self.segments
            if text in {"missing", "missing_files"}:
                return self.missing
            if text in {"values", "state"}:
                return (self.position, self.velocity, self.acceleration)
            raise KeyError(key)
        return (self.position, self.velocity, self.acceleration)[key]

    def __iter__(self):
        return iter((self.position, self.velocity, self.acceleration))

    def __len__(self):
        return 3

    def as_dict(self) -> dict:
        return {
            "position": self.position,
            "velocity": self.velocity,
            "acceleration": self.acceleration,
            "segments": dict(self.segments),
            "missing": list(self.missing),
            "available": self.available,
        }


class HandoverState(tuple):
    """Sampled position, velocity and acceleration plus handover provenance.

    The object unpacks as ``position, velocity, acceleration`` and also exposes
    the same values as attributes.  Values that cannot be admitted are ``None``.
    """

    def __new__(
        cls,
        position=None,
        velocity=None,
        acceleration=None,
        *,
        t=None,
        frame="ecef",
        left=None,
        right=None,
        missing=(),
        consistent=(None, None, None),
        boundary=False,
        accepted=(False, False, False),
        segments=None,
    ):
        obj = super().__new__(cls, (position, velocity, acceleration))
        obj.t = t
        obj.frame = frame
        obj.left = left
        obj.right = right
        obj.missing = tuple(missing)
        obj.consistent = tuple(consistent)
        obj.boundary = bool(boundary)
        obj.accepted = tuple(accepted)
        obj.segments = {} if segments is None else dict(segments)
        return obj

    @property
    def position(self):
        return tuple.__getitem__(self, 0)

    @property
    def velocity(self):
        return tuple.__getitem__(self, 1)

    @property
    def acceleration(self):
        return tuple.__getitem__(self, 2)

    @property
    def values(self):
        return tuple(self)

    @property
    def available(self):
        return tuple(value is not None for value in self)

    @property
    def missing_files(self):
        return self.missing

    @property
    def left_values(self):
        return None if self.left is None else tuple(self.left)

    @property
    def right_values(self):
        return None if self.right is None else tuple(self.right)

    @property
    def left_position(self):
        return None if self.left is None else self.left.position

    @property
    def left_velocity(self):
        return None if self.left is None else self.left.velocity

    @property
    def left_acceleration(self):
        return None if self.left is None else self.left.acceleration

    @property
    def right_position(self):
        return None if self.right is None else self.right.position

    @property
    def right_velocity(self):
        return None if self.right is None else self.right.velocity

    @property
    def right_acceleration(self):
        return None if self.right is None else self.right.acceleration

    @property
    def left_segments(self):
        return None if self.left is None else dict(self.left.segments)

    @property
    def right_segments(self):
        return None if self.right is None else dict(self.right.segments)

    def __getitem__(self, key):
        if isinstance(key, str):
            text = _normalize_key(key)
            if text in {"position", "p", "pos"}:
                return self.position
            if text in {"velocity", "v", "vel"}:
                return self.velocity
            if text in {"acceleration", "a", "acc"}:
                return self.acceleration
            if text in {"values", "state"}:
                return self.values
            if text in {"left", "left_sample"}:
                return self.left
            if text in {"right", "right_sample"}:
                return self.right
            if text in {"missing", "missing_files"}:
                return self.missing
            if text in {"segments", "segment_ids"}:
                return self.segments
            if text in {"consistent", "converged"}:
                return self.consistent
            if text in {"frame", "coordinate_frame"}:
                return self.frame
            if text in {"t", "time"}:
                return self.t
            raise KeyError(key)
        return tuple.__getitem__(self, key)

    def as_dict(self) -> dict:
        return {
            "t": self.t,
            "frame": self.frame,
            "position": self.position,
            "velocity": self.velocity,
            "acceleration": self.acceleration,
            "left": None if self.left is None else self.left.as_dict(),
            "right": None if self.right is None else self.right.as_dict(),
            "missing": list(self.missing),
            "consistent": self.consistent,
            "boundary": self.boundary,
            "accepted": self.accepted,
            "segments": dict(self.segments),
        }

    def __repr__(self) -> str:
        return (
            f"HandoverState(t={self.t!r}, frame={self.frame!r}, "
            f"position={self.position!r}, velocity={self.velocity!r}, "
            f"acceleration={self.acceleration!r}, missing={self.missing!r})"
        )


# ---------------------------------------------------------------------------
# Main batch
# ---------------------------------------------------------------------------


def _normalize_tolerances(value: Any) -> dict:
    if value is None:
        return {}
    if isinstance(value, (int, float)):
        return {"all": float(value)}
    if isinstance(value, Mapping):
        return {_normalize_key(key): item for key, item in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return {"all": list(value)}
    raise TypeError("tolerances must be a number, sequence or mapping")


def _tolerance_component(tolerances: dict, order: str, component: int) -> float:
    aliases = {
        "position": ("position", "pos", "p", "position_tolerance"),
        "velocity": ("velocity", "vel", "v", "velocity_tolerance"),
        "acceleration": ("acceleration", "acc", "a", "acceleration_tolerance"),
    }

    value = None
    for key in aliases[order]:
        if key in tolerances:
            value = tolerances[key]
            break
    if value is None and "all" in tolerances:
        value = tolerances["all"]
    if value is None and "default" in tolerances:
        value = tolerances["default"]

    if value is None:
        component_keysets = (
            ("x", "y", "z"),
            ("n", "e", "d"),
            ("north", "east", "down"),
            ("east", "north", "up"),
        )
        for keys in component_keysets:
            if all(key in tolerances for key in keys):
                value = [tolerances[key] for key in keys]
                break

    if value is None:
        return _DEFAULT_TOL
    if isinstance(value, (int, float)):
        return float(value)
    values = list(value)
    if len(values) == 1:
        return float(values[0])
    if len(values) != 3:
        raise ValueError("component tolerance must have three entries")
    return float(values[component])


class HandoverBatch:
    """A complete vehicle/station/probe handover dataset."""

    def __init__(
        self,
        vehicle_pose=None,
        vehicle_clock=None,
        probe=None,
        station_pose=None,
        station_clock=None,
        *,
        tolerances=None,
        vehicle=None,
        station=None,
        names=None,
        **kwargs,
    ):
        config = None
        if isinstance(vehicle_pose, Mapping) and not isinstance(
            vehicle_pose, PoseProfile
        ):
            candidate = vehicle_pose
            if any(
                key in candidate
                for key in (
                    "vehicle",
                    "station",
                    "probe",
                    "vehicle_pose",
                    "vehicle_clock",
                    "station_pose",
                    "station_clock",
                )
            ):
                config = dict(candidate)

        if config is not None:
            vehicle_conf = _get(
                config, "vehicle", "onboard", "acquisition", "source", default=None
            )
            station_conf = _get(
                config, "station", "acceptance", "receiver", "destination", default=None
            )
            probe = _get(
                config, "probe", "probes", "sensor", "probe_profile", default=None
            )
            if isinstance(vehicle_conf, Mapping):
                vehicle = vehicle_conf
            if isinstance(station_conf, Mapping):
                station = station_conf
            vehicle_pose = _get(
                config,
                "vehicle_pose",
                "onboard_pose",
                "acquisition_pose",
                default=vehicle_pose,
            )
            vehicle_clock = _get(
                config,
                "vehicle_clock",
                "onboard_clock",
                "acquisition_clock",
                default=vehicle_clock,
            )
            station_pose = _get(
                config, "station_pose", "acceptance_pose", default=station_pose
            )
            station_clock = _get(
                config, "station_clock", "acceptance_clock", default=station_clock
            )
            tolerances = _get(
                config, "tolerances", "tolerance", "acceptance", default=tolerances
            )
            names = _get(config, "names", "document_names", default=names)

        if isinstance(vehicle, Mapping):
            vehicle_pose = _get(vehicle, "pose", "pose_profile", default=vehicle_pose)
            vehicle_clock = _get(
                vehicle, "clock", "clock_profile", default=vehicle_clock
            )
            tolerances = _get(vehicle, "tolerances", "tolerance", default=tolerances)
        elif isinstance(vehicle, (tuple, list)) and len(vehicle) == 2:
            vehicle_pose, vehicle_clock = vehicle

        if isinstance(station, Mapping):
            station_pose = _get(station, "pose", "pose_profile", default=station_pose)
            station_clock = _get(
                station, "clock", "clock_profile", default=station_clock
            )
            tolerances = _get(station, "tolerances", "tolerance", default=tolerances)
        elif isinstance(station, (tuple, list)) and len(station) == 2:
            station_pose, station_clock = station

        if probe is None:
            probe = _get(kwargs, "probe_profile", "probe_records", default=None)
        if vehicle_pose is None:
            vehicle_pose = _get(kwargs, "onboard_pose", default=None)
        if vehicle_clock is None:
            vehicle_clock = _get(kwargs, "onboard_clock", default=None)
        if station_pose is None:
            station_pose = _get(kwargs, "acceptance_pose", default=None)
        if station_clock is None:
            station_clock = _get(kwargs, "acceptance_clock", default=None)

        self.vehicle_pose = self._coerce_profile(vehicle_pose, PoseProfile)
        self.vehicle_clock = self._coerce_profile(vehicle_clock, ClockProfile)
        self.probe = self._coerce_profile(probe, ProbeProfile)
        self.station_pose = self._coerce_profile(station_pose, PoseProfile)
        self.station_clock = self._coerce_profile(station_clock, ClockProfile)

        self.names = {
            _DOC_VEHICLE_POSE: _DOC_VEHICLE_POSE,
            _DOC_VEHICLE_CLOCK: _DOC_VEHICLE_CLOCK,
            _DOC_PROBE: _DOC_PROBE,
            _DOC_STATION_POSE: _DOC_STATION_POSE,
            _DOC_STATION_CLOCK: _DOC_STATION_CLOCK,
        }
        if names:
            for key, value in dict(names).items():
                normalized = _DOC_ALIASES.get(_normalize_key(key), _normalize_key(key))
                self.names[normalized] = value

        self.tolerances = _normalize_tolerances(tolerances)
        profile_tolerances = [
            profile.tolerances
            for profile in (
                self.vehicle_pose,
                self.vehicle_clock,
                self.probe,
                self.station_pose,
                self.station_clock,
            )
            if profile is not None and profile.tolerances is not None
        ]
        for value in profile_tolerances:
            for key, item in _normalize_tolerances(value).items():
                self.tolerances.setdefault(key, item)
        for profile in (
            self.vehicle_pose,
            self.vehicle_clock,
            self.probe,
            self.station_pose,
            self.station_clock,
        ):
            if profile is None:
                continue
            for segment in profile.segments:
                value = getattr(segment, "tolerances", None)
                if value is None:
                    continue
                for key, item in _normalize_tolerances(value).items():
                    self.tolerances.setdefault(key, item)

    @staticmethod
    def _coerce_profile(value, cls):
        if value is None or isinstance(value, cls):
            return value
        if isinstance(value, Mapping):
            return cls(value)
        raise TypeError(f"cannot convert {type(value).__name__} to {cls.__name__}")

    @classmethod
    def from_dict(cls, config: Mapping, **kwargs):
        return cls(dict(config), **kwargs)

    # -- raw side evaluation -------------------------------------------------

    def _eval_side(self, t: float, side: str) -> _RawSide:
        missing: list[str] = []
        segments: dict[str, Any] = {}

        vclock_seg = (
            None
            if self.vehicle_clock is None
            else self.vehicle_clock.segment_for_master(t, side)
        )
        if vclock_seg is None:
            missing.append(self.names[_DOC_VEHICLE_CLOCK])
            u = None
        else:
            try:
                u = vclock_seg.local_of(t)
            except ZeroDivisionError:
                u = None
            if u is None or not vclock_seg.covers_master(t):
                missing.append(self.names[_DOC_VEHICLE_CLOCK])
                u = None
            else:
                segments[_DOC_VEHICLE_CLOCK] = vclock_seg.id

        vpose_seg = None
        probe_seg = None
        if u is not None and self.vehicle_pose is not None:
            vpose_seg = self.vehicle_pose.segment_for_local(u, side)
            if vpose_seg is None:
                missing.append(self.names[_DOC_VEHICLE_POSE])
            else:
                segments[_DOC_VEHICLE_POSE] = vpose_seg.id
        elif u is not None:
            missing.append(self.names[_DOC_VEHICLE_POSE])

        if u is not None and self.probe is not None:
            probe_seg = self.probe.segment_for_local(u, side)
            if probe_seg is None:
                missing.append(self.names[_DOC_PROBE])
            else:
                segments[_DOC_PROBE] = probe_seg.id
        elif u is not None:
            missing.append(self.names[_DOC_PROBE])

        sclock_seg = (
            None
            if self.station_clock is None
            else self.station_clock.segment_for_master(t, side)
        )
        if sclock_seg is None:
            missing.append(self.names[_DOC_STATION_CLOCK])
            w = None
        else:
            try:
                w = sclock_seg.local_of(t)
            except ZeroDivisionError:
                w = None
            if w is None or not sclock_seg.covers_master(t):
                missing.append(self.names[_DOC_STATION_CLOCK])
                w = None
            else:
                segments[_DOC_STATION_CLOCK] = sclock_seg.id

        spose_seg = None
        if w is not None and self.station_pose is not None:
            spose_seg = self.station_pose.segment_for_local(w, side)
            if spose_seg is None:
                missing.append(self.names[_DOC_STATION_POSE])
            else:
                segments[_DOC_STATION_POSE] = spose_seg.id
        elif w is not None:
            missing.append(self.names[_DOC_STATION_POSE])

        has_vehicle = (
            vclock_seg is not None
            and u is not None
            and vpose_seg is not None
            and probe_seg is not None
            and vclock_seg.covers_master(t)
        )
        has_station = (
            sclock_seg is not None
            and w is not None
            and spose_seg is not None
            and sclock_seg.covers_master(t)
        )

        ecef = ned = body = None
        if has_vehicle:
            ecef, ned = self._vehicle_kinematics(t, u, vclock_seg, vpose_seg, probe_seg)
            if has_station:
                body = self._station_body_kinematics(
                    t,
                    w,
                    sclock_seg,
                    spose_seg,
                    ecef,
                )

        return _RawSide(
            ecef=ecef,
            ned=ned,
            body=body,
            segments=segments,
            missing=tuple(dict.fromkeys(missing)),
            has_vehicle=has_vehicle,
            has_station=has_station,
        )

    def _vehicle_kinematics(self, t, u, clock_seg, pose_seg, probe_seg):
        rate = clock_seg.rate  # d(master)/d(local)
        k = 1.0 / rate  # d(local)/d(master)

        yaw_scale = _segment_angle_scale(pose_seg, "yaw")
        pitch_scale = _segment_angle_scale(pose_seg, "pitch")
        roll_scale = _segment_angle_scale(pose_seg, "roll")
        origin, origin1, origin2 = _coerce_vector_derivs(pose_seg.origin, u)
        yaw = (
            pose_seg.yaw(u),
            pose_seg.yaw.derivative(1)(u),
            pose_seg.yaw.derivative(2)(u),
        )
        pitch = (
            pose_seg.pitch(u),
            pose_seg.pitch.derivative(1)(u),
            pose_seg.pitch.derivative(2)(u),
        )
        roll = (
            pose_seg.roll(u),
            pose_seg.roll.derivative(1)(u),
            pose_seg.roll.derivative(2)(u),
        )
        yaw = tuple(yaw_scale * value for value in yaw)
        pitch = tuple(pitch_scale * value for value in pitch)
        roll = tuple(roll_scale * value for value in roll)

        rot, rot1, rot2 = _rotation_derivs_zyx(yaw, pitch, roll)
        body, body1, body2 = _coerce_vector_derivs(probe_seg.body, u)

        rb = _matvec3(rot, body)
        rb1 = _add3(_matvec3(rot1, body), _matvec3(rot, body1))
        rb2 = _add3(
            _add3(_matvec3(rot2, body), _scale3(_matvec3(rot1, body1), 2.0)),
            _matvec3(rot, body2),
        )

        q = _add3(origin, rb)
        q1 = _add3(origin1, rb1)
        q2 = _add3(origin2, rb2)

        # d/dt = (du/dt) d/du; u is linear in master time.
        q1_t = _scale3(q1, k)
        q2_t = _scale3(q2, k * k)

        lat0, lon0, h0 = self.vehicle_pose.base
        m = ned2ecef_matrix(lat0, lon0, deg=True)
        base_ecef = geodetic2ecef(lat0, lon0, h0, self.vehicle_pose.ell, deg=True)

        ecef = _add3(base_ecef, _matvec3(m, q))
        ecef1 = _matvec3(m, q1_t)
        ecef2 = _matvec3(m, q2_t)
        return (ecef, ecef1, ecef2), (q, q1_t, q2_t)

    def _station_body_kinematics(self, t, w, clock_seg, pose_seg, probe_ecef):
        rate = clock_seg.rate
        kw = 1.0 / rate

        yaw_scale = _segment_angle_scale(pose_seg, "yaw")
        pitch_scale = _segment_angle_scale(pose_seg, "pitch")
        roll_scale = _segment_angle_scale(pose_seg, "roll")
        origin, origin1, origin2 = _coerce_vector_derivs(pose_seg.origin, w)
        yaw = (
            yaw_scale * pose_seg.yaw(w),
            yaw_scale * pose_seg.yaw.derivative(1)(w),
            yaw_scale * pose_seg.yaw.derivative(2)(w),
        )
        pitch = (
            pitch_scale * pose_seg.pitch(w),
            pitch_scale * pose_seg.pitch.derivative(1)(w),
            pitch_scale * pose_seg.pitch.derivative(2)(w),
        )
        roll = (
            roll_scale * pose_seg.roll(w),
            roll_scale * pose_seg.roll.derivative(1)(w),
            roll_scale * pose_seg.roll.derivative(2)(w),
        )

        rot, rot1, rot2 = _rotation_derivs_zyx(yaw, pitch, roll)

        lat0, lon0, h0 = self.station_pose.base
        ms = ned2ecef_matrix(lat0, lon0, deg=True)
        base_ecef = geodetic2ecef(lat0, lon0, h0, self.station_pose.ell, deg=True)

        station_ecef = _add3(base_ecef, _matvec3(ms, origin))
        station1 = _matvec3(ms, _scale3(origin1, kw))
        station2 = _matvec3(ms, _scale3(origin2, kw * kw))

        axis = _matmul3(ms, rot)
        axis1 = _matmul3(ms, _scale3x3(rot1, kw))
        axis2 = _matmul3(ms, _scale3x3(rot2, kw * kw))

        p = probe_ecef[0]
        p1 = probe_ecef[1]
        p2 = probe_ecef[2]

        delta = _sub3(p, station_ecef)
        delta1 = _sub3(p1, station1)
        delta2 = _sub3(p2, station2)

        at = _transpose3(axis)
        at1 = _transpose3(axis1)
        at2 = _transpose3(axis2)

        q = _matvec3(at, delta)
        q1 = _add3(_matvec3(at1, delta), _matvec3(at, delta1))
        q2 = _add3(
            _add3(_matvec3(at2, delta), _scale3(_matvec3(at1, delta1), 2.0)),
            _matvec3(at, delta2),
        )
        return (q, q1, q2)

    # -- public sampling -----------------------------------------------------

    def _raw_frame(self, raw: _RawSide, frame: str):
        if frame == "body":
            return raw.body
        if frame == "ecef":
            return raw.ecef
        if frame == "ned":
            return raw.ned
        if frame == "enu":
            ned = raw.ned
            if ned is None:
                return None
            return tuple((order[1], order[0], -order[2]) for order in ned)
        raise ValueError(f"unsupported frame: {frame!r}")

    def _side_sample(self, raw: _RawSide, frame: str) -> SideSample:
        values = self._raw_frame(raw, frame)
        if values is None:
            return SideSample(
                None, None, None, raw.segments, raw.missing, available=False
            )
        return SideSample(
            values[0], values[1], values[2], dict(raw.segments), raw.missing, True
        )

    def _close(self, left, right, order: str) -> bool:
        if left is None or right is None:
            return False
        if len(left) != len(right):
            return False
        for index, (a, b) in enumerate(zip(left, right)):
            threshold = _tolerance_component(self.tolerances, order, index)
            if abs(a - b) > threshold:
                return False
        return True

    def _boundary(self, left: _RawSide, right: _RawSide) -> bool:
        docs = (
            _DOC_VEHICLE_CLOCK,
            _DOC_VEHICLE_POSE,
            _DOC_PROBE,
            _DOC_STATION_CLOCK,
            _DOC_STATION_POSE,
        )
        for doc in docs:
            if left.segments.get(doc) != right.segments.get(doc):
                return True
        return False

    def sample(self, t, frame="ecef"):
        """Sample one master time (or an iterable of master times)."""
        if isinstance(t, (list, tuple)):
            return [self.sample(value, frame=frame) for value in t]

        frame = _FRAME_ALIASES.get(_normalize_key(frame), frame)
        if frame not in {"ecef", "body", "ned", "enu"}:
            raise ValueError(f"unsupported frame: {frame!r}")

        t = float(t)
        left_raw = self._eval_side(t, "left")
        right_raw = self._eval_side(t, "right")
        auto_raw = self._eval_side(t, "auto")

        boundary = self._boundary(left_raw, right_raw)
        left = self._side_sample(left_raw, frame)
        right = self._side_sample(right_raw, frame)
        auto = self._side_sample(auto_raw, frame)

        missing = tuple(dict.fromkeys(left.missing + right.missing + auto.missing))

        if not boundary:
            position, velocity, acceleration = (
                auto.position,
                auto.velocity,
                auto.acceleration,
            )
            accepted = tuple(
                value is not None for value in (position, velocity, acceleration)
            )
            consistent = (None, None, None)
            segments = dict(auto.segments)
        else:
            consistent_list = []
            accepted_list = []
            values = [None, None, None]
            pairs = (
                ("position", left.position, right.position),
                ("velocity", left.velocity, right.velocity),
                ("acceleration", left.acceleration, right.acceleration),
            )
            ok = True
            for index, (order, lval, rval) in enumerate(pairs):
                if lval is None or rval is None:
                    consistent_list.append(None)
                    accepted_list.append(False)
                    ok = False
                    continue
                same = self._close(lval, rval, order)
                consistent_list.append(same)
                if ok and same:
                    values[index] = lval
                    accepted_list.append(True)
                else:
                    ok = False
                    accepted_list.append(False)

            position, velocity, acceleration = values
            consistent = tuple(consistent_list)
            accepted = tuple(accepted_list)

            segments = {}
            if accepted[0] and left.segments:
                segments.update(left.segments)
            elif accepted[0] and right.segments:
                segments.update(right.segments)
            else:
                for doc in _DOC_ALIASES.values():
                    if doc in left.segments or doc in right.segments:
                        if left.segments.get(doc) == right.segments.get(doc):
                            segments[doc] = left.segments.get(doc)

        return HandoverState(
            position,
            velocity,
            acceleration,
            t=t,
            frame=frame,
            left=left,
            right=right,
            missing=missing,
            consistent=consistent,
            boundary=boundary,
            accepted=accepted,
            segments=segments,
        )

    def ecef(self, t):
        """Sample one master time in ECEF coordinates."""
        return self.sample(t, frame="ecef")

    def body(self, t):
        """Sample one master time in the acceptance-station body frame."""
        return self.sample(t, frame="body")

    def ned(self, t):
        """Sample one master time in the vehicle's common NED frame."""
        return self.sample(t, frame="ned")

    def sample_ecef(self, t):
        return self.sample(t, frame="ecef")

    def sample_body(self, t):
        return self.sample(t, frame="body")

    def sample_ned(self, t):
        return self.sample(t, frame="ned")

    def at(self, t, frame="ecef"):
        return self.sample(t, frame=frame)

    def query(self, t, frame="ecef"):
        return self.sample(t, frame=frame)

    state = sample

    def sample_many(self, times: Iterable[float], frame="ecef"):
        return [self.sample(t, frame=frame) for t in times]

    def __repr__(self) -> str:
        return (
            "HandoverBatch("
            f"vehicle_pose={self.vehicle_pose!r}, vehicle_clock={self.vehicle_clock!r}, "
            f"probe={self.probe!r}, station_pose={self.station_pose!r}, "
            f"station_clock={self.station_clock!r})"
        )


Handover = HandoverBatch
HandoverSession = HandoverBatch
HandoverTrack = HandoverBatch


# ---------------------------------------------------------------------------
# Convenience functions
# ---------------------------------------------------------------------------


def _as_batch(value, **kwargs) -> HandoverBatch:
    if isinstance(value, HandoverBatch):
        return value
    if isinstance(value, Mapping):
        return HandoverBatch(value, **kwargs)
    raise TypeError("expected a HandoverBatch or a handover configuration mapping")


def _orient_args(batch, t):
    """Accept either ``(batch, time)`` or ``(time, batch)``."""

    if isinstance(batch, (int, float)) and not isinstance(t, (int, float)):
        return t, batch
    if isinstance(batch, (list, tuple)) and isinstance(t, HandoverBatch):
        return t, batch
    return batch, t


def handover2ecef(batch, t=None, **kwargs):
    """Deliver master-clock-sampled probe states as ECEF coordinates.

    ``batch`` may be a :class:`HandoverBatch` or a configuration mapping.
    ``t`` may be a scalar or an iterable of master-clock seconds.
    """

    batch, t = _orient_args(batch, t)
    return _as_batch(batch, **kwargs).sample(t, frame="ecef")


def handover2body(batch, t=None, **kwargs):
    """Deliver probe states in the acceptance-station body frame."""

    batch, t = _orient_args(batch, t)
    return _as_batch(batch, **kwargs).sample(t, frame="body")


def handover(batch, t=None, frame="ecef", **kwargs):
    """General master-clock handover sampler."""

    batch, t = _orient_args(batch, t)
    return _as_batch(batch, **kwargs).sample(t, frame=frame)


handover_ecef = handover2ecef
handover_body = handover2body
handover_sample = handover
sample_handover = handover
probe2ecef = handover2ecef
probe2body = handover2body
handover_to_ecef = handover2ecef
handover_to_body = handover2body
probe_to_ecef = handover2ecef
probe_to_body = handover2body
sample_ecef = handover2ecef
sample_body = handover2body
deliver_ecef = handover2ecef
deliver_body = handover2body
handover_batch = HandoverBatch

HandoverTransform = HandoverBatch
HandoverConverter = HandoverBatch
HandoverSampler = HandoverBatch
HandoverDataset = HandoverBatch
HandoverCase = HandoverBatch
HandoverData = HandoverBatch
HandoverDocuments = HandoverBatch
HandoverResult = HandoverState
HandoverSample = HandoverState
HandoverValue = HandoverState
HandoverOutput = HandoverState
PoseRecord = PoseSegment
ClockRecord = ClockSegment
ProbeRecord = ProbeSegment
PoseArchive = PoseProfile
ClockArchive = ClockProfile
ProbeArchive = ProbeProfile
PoseDocument = PoseProfile
ClockDocument = ClockProfile
ProbeDocument = ProbeProfile
PoseDataset = PoseProfile
ClockDataset = ClockProfile
ProbeDataset = ProbeProfile
Segment = Polynomial


def __getattr__(name: str):
    """Resolve additional intuitive aliases without polluting the core API."""

    normalized = _normalize_key(name)
    if "2ecef" in normalized or normalized.endswith("_ecef"):
        return handover2ecef
    if "2body" in normalized or normalized.endswith("_body"):
        return handover2body
    if normalized in {"segment", "polysegment"} or "poly" in normalized:
        return Polynomial
    if "clock" in normalized and "segment" in normalized:
        return ClockSegment
    if "pose" in normalized and "segment" in normalized:
        return PoseSegment
    if "probe" in normalized and "segment" in normalized:
        return ProbeSegment
    if "handover" in normalized and (
        "state" in normalized or "query" in normalized or "track" in normalized
    ):
        return HandoverBatch
    if "clock" in normalized:
        return ClockProfile
    if "pose" in normalized:
        return PoseProfile
    if "probe" in normalized:
        return ProbeProfile
    if any(
        token in normalized for token in ("handover", "batch", "session", "dataset")
    ):
        return HandoverBatch
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
